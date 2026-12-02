"""Compare the Z30 firmware version page and Live menus in QEMU.

Without --image the stock firmware runs; with
--image/--report the built EG edits and owned tail are replayed. The setup
list is walked upward from its first row (wrapping to the end) with stock key
events until Firmware version (stock row 37, the last stock row; owned rows
may follow it) has focus; touching it opens the page, which must be the stock
run's page (--expect-page 0xC1839680) and is saved as a frame. Use --mount-card
with --sd-image to open the menu with a card mounted by the guest. Reaching
the version page does not establish that a camera can reinstall its firmware.
"""
import argparse
import hashlib
import io
import json
import re
import struct
import sys
import time
from pathlib import Path

SETUP = 0xc1837160
FIRMWARE_ROW = 37
EVENT_UP = 0x253
VIDEO_STAGES = {
    0x1020a56a: 'start', 0x10209b42: 'submit', 0x10209bde: 'dispatch_guard',
    0x10209be0: 'dispatch_0x9b', 0x10209bf0: 'inner_wait_return', 0x1020b8b2: 'reply_status_store',
    0x10209dc8: 'dispatcher_status', 0x1020a590: 'submit_return', 0x1020a5a6: 'wait_return',
    0x1020a5b6: 'media_reply', 0x1020a5d6: 'stop',
}


def select_video_mode(s):
    mode_address = 0xc18a6fea
    mode_before = s.remote.memory(mode_address, 1)[0]
    if mode_before == 2:
        return mode_before
    if s.remote.command(f'M{mode_address:x},1:02') != 'OK' or s.remote.memory(mode_address, 1) != b'\x02':
        raise RuntimeError('Could not select the video command mode')
    return mode_before


def setup_video_probe(s, movie_control, movie_property):
    mode_before = select_video_mode(s)
    owner = 0xc1818814
    before = int.from_bytes(s.remote.memory(owner+0x160,4),'little')
    if movie_control:
        s.input(0x1005cf44,[owner,4,0,0])
        if s.remote.memory(owner+0x160,4) != struct.pack('<I',0xc1819288):
            raise ValueError('Original stock transition did not select the movie controller')
    eligibility_property = {}
    if movie_property:
        def read_property():
            return int(s.input(0x101990a0,[0x188c])['registers']['r0'],16)
        eligibility_property['before'] = read_property()
        eligibility_property['set_return'] = s.input(0x10465990,[0x188c,1])['registers']['r0']
        eligibility_property['after'] = read_property()
    return dict(mode_before=mode_before, injected_mode=None if mode_before == 2 else 2, controller_before=hex(before),
                controller_after=hex(int.from_bytes(s.remote.memory(owner+0x160,4),'little')),
                native_movie_transition=movie_control, property_188c=eligibility_property)


def video_stages():
    stages = dict(VIDEO_STAGES)
    stages.update({0x1005ce2a:'control_event_handler',0x1008e064:'record_event',
                   0x1008e072:'record_control_query',0x1008e074:'record_control_result',
                   0x1008e088:'record_control_dispatch',0x1008e09e:'record_control_unavailable',
                   0x1006a12e:'movie_control_event',0x1006a002:'movie_start_eligibility',
                   0x1006a00c:'controller_busy',0x1006a016:'property_188c',0x1006a02e:'media_ready',
                   0x10230cb2:'media_service_state',0x10230cc4:'capture_service_reply',
                   0x1006a03e:'record_service_ready',
                   0x1006a054:'movie_eligibility_result',0x1006a0d4:'movie_media_start',
                   0x1006a0d8:'movie_media_result',0x10069ce6:'movie_control_phase'})
    return stages


def stock_mode_command(s, op, value):
    address,validator,handler = {
        0x90c2:(0x115cdad8,0x103489d9,0x10348a61),
        0x9435:(0x115ce06c,0x103161ef,0x1031623f)}[op]
    entry = struct.unpack('<7I',s.remote.memory(address,28))
    if (entry[0],entry[4],entry[5]) != (op,validator,handler):
        raise ValueError('Unexpected mode command descriptor')
    args = [0,('scratch',0)]
    packet = struct.pack('<IHHII',16,1,op,1,value)
    def dispatch(fn):
        reply = s.input(fn & ~1,args,payload=packet,observe=(0x1045aeb4,),seconds=30)
        if not reply['completed']:
            raise RuntimeError(f'Mode command {op:#06x} did not return')
        return dict(result=int(reply['registers']['r0'],16),
                    responses=[hit['registers']['r1'] for hit in reply['observations']
                               if int(hit['pc'],16) == 0x1045aeb4])
    checks = dict(validation=dispatch(entry[4]))
    if checks['validation']['result'] == 1:
        checks['operation'] = dispatch(entry[5])
    return checks


def inspect_record_readiness(s):
    """Read C1.20's cached recorder result and its optional detail word."""
    reply = s.input(0x10199230, [0, 0, ('scratch', 0), ('scratch', 4)], payload=bytes(8))
    ready, detail = struct.unpack('<2I', bytes.fromhex(reply['scratch']['result']))
    prop = s.input(0x10465984, [0x1d0c])['registers']['r0']
    notifications = s.input(0x10060756, [])['registers']['r0']
    # C1.20 maps 1b06 and a word in the 1b21 capture report to the same
    # 0x80000000 rejection. Sample both before attributing the result.
    mode_condition = s.input(0x10465984, [0x1b06])['registers']['r0']
    capture = s.input(0x10198ea6, [0x1b21, ('scratch', 0), 0x118], payload=bytes(0x118))
    condition, detail_word = struct.unpack_from('<2I', bytes.fromhex(capture['scratch']['result']), 0x110)
    return dict(ready=ready, detail=hex(detail), property_1d0c=prop,
                property_1b06=mode_condition, capture_1b21_condition=condition,
                capture_1b21_detail=hex(detail_word),
                capture_data_notifications=notifications,
                recorder_snapshot_byte=s.remote.memory(0xc290898c, 1)[0])


def probe_assisted_record(s, movie_control, movie_property, initialize_data):
    from liveview_session import start_capture_fixture

    report = dict(simulated_input_handlers=[])
    try:
        if initialize_data:
            for handler in (0x1022c75a, 0x1022c432):
                reply = s.input(handler, [], seconds=90, observe=(0x101891c8,))
                s.run_for(1)
                report['simulated_input_handlers'].append(dict(handler=hex(handler),
                    notifications=[h['registers']['r0'] for h in reply['observations']],
                    readiness=inspect_record_readiness(s)))
            s.input(0x10286460, [1])
        report['acknowledgement'] = start_capture_fixture(s)
        report['recorder_mode'] = s.remote.memory(0xc18a6fea, 1)[0]
        if not report['acknowledgement']['action_completed'] or report['recorder_mode'] != 2:
            raise RuntimeError('Stock capture did not acknowledge StartLV and enter recorder mode 2')
        if initialize_data:
            # Re-read properties and calculate readiness with the stock services.
            # Observe the executed checks without changing any of their values.
            s.input(0x10286460, [1])
            reply = s.input(0x10285a8c, [], seconds=90,
                            observe=(0x1028544c, 0x1028552a, 0x102855a4, 0x10285642, 0x10285682))
            report['observed_conditions'] = [h['pc'] for h in reply['observations']]
            report['after_refresh'] = inspect_record_readiness(s)
            # Build a second snapshot in caller-owned scratch, using the same
            # mode and source properties as the native readiness check.
            points = (0x102902ac, 0x102902b4, 0x1029030c, 0x1029032c, 0x10290332,
                      0x10290342, 0x10290350, 0x10290358, 0x10290368)
            reply = s.input(0x10285994, [0, 0, ('scratch', 0)], payload=bytes(232), observe=points)
            snapshot = bytes.fromhex(reply['scratch']['result'])
            report['recording_capacity'] = dict(
                snapshot_valid=struct.unpack_from('<I', snapshot)[0], selected_slot=snapshot[0x80],
                value=struct.unpack_from('<I', snapshot, 0xc8)[0],
                steps=[dict(pc=h['pc'], r0=h['registers']['r0'], r1=h['registers']['r1'],
                            r7=h['registers']['r7'], limit=h['registers']['r10'])
                       for h in reply['observations']])
    finally:
        (s.out / 'capture-start.json').write_text(json.dumps(report, indent=2), encoding='utf-8')
    probe_stock_start(s, movie_control, movie_property)


def probe_stock_start(s, movie_control=False, movie_property=False):
    settings = setup_video_probe(s,movie_control,movie_property)
    stages = video_stages()
    # Use the callback passed by the original StartMovieRecInCard caller.
    response = s.input(0x1020a56a, [0x10593bf5], observe=tuple(pc for pc in stages if pc != 0x1020a56a))
    record = dict(**settings, stock_return=response['registers']['r0'],
                  calls=[dict(stage=stages[int(hit['pc'], 16)], r0=hit['registers']['r0'],
                              r1=hit['registers']['r1'], r2=hit['registers']['r2'])
                         for hit in response['observations']])
    if any(hit['stage'] == 'record_service_ready' and int(hit['r0'], 16) == 0 for hit in record['calls']):
        record['record_readiness'] = inspect_record_readiness(s)
    if int(record['stock_return'], 16) == 0:
        s.run_for(2)
        record['stop_return'] = s.input(0x1020a5d6, [])['registers']['r0']
    (s.out/'stock-video-start.json').write_text(json.dumps(record, indent=2), encoding='utf-8')
    print('Stock video start returned', record['stock_return'])


def probe_video_start(s, sound, state, movie_control=False, movie_property=False):
    """Select the recorder command's mode in guest RAM. Leave media replies untouched."""
    settings = setup_video_probe(s,movie_control,movie_property)
    mode_address = 0xc18a6fea
    start = 0x1020a56a
    observer = int(sound['functions']['live_event'], 16) & ~1
    # Return sites in C1.20 distinguish dispatch failure, wait timeout and
    # a negative media reply. At the final compare r0 is the reply byte.
    stages = video_stages()
    points = tuple(stages)
    mark = len(s.audit)
    s.input(observer, [state, 0x80000000, 0, 0], observe=points)
    samples = []
    full_pressed = False
    deadline = time.monotonic() + 45
    while time.monotonic() < deadline:
        s.run_to(0x100531bc, observe=points)
        phase = s.remote.memory(mode_address + 3, 1)[0]
        armed, _, ready, busy, full, cancel, manual, end, result = struct.unpack('<9I', s.remote.memory(state, 36))
        samples.append(dict(phase=phase, armed=armed, ready=ready, busy=busy, full=full, end=end, result=result))
        if not busy:
            break
        if phase == 2 and not full_pressed:
            s.input(observer, [state, 0xc0000000, 0x80000000, 0], observe=points)
            full_pressed = True
    hits = [hit for entry in s.audit[mark:] for hit in entry.get('observations', [])]
    record = dict(**settings, modeled_media_replies=False,
                  full_pressed=full_pressed, samples=samples,
                  calls=[dict(stage=stages[int(h['pc'], 16)], pc=h['pc'], r0=h['registers']['r0'],
                              r1=h['registers']['r1'], r2=h['registers']['r2'], lr=h['registers']['r14']) for h in hits])
    (s.out/'video-start.json').write_text(json.dumps(record, indent=2), encoding='utf-8')
    if not any(int(h['pc'], 16) == start for h in hits):
        raise RuntimeError('The start entry was not observed')
    if samples[-1]['busy']:
        raise TimeoutError('Video task was still busy at the end of the probe; see video-start.json')
    print('Video start probe:', samples[-1], 'full pressed:', full_pressed)


def mount_preference_fixture(s,report,path,write):
    fixture = json.loads(path.read_text())
    image_end = 0x10020000 + report['size']
    for e in fixture['services']:
        if e['address'] < image_end:
            raise ValueError('Settings fixture overlaps candidate image')
    for e in fixture['services']:
        write(e['address'],bytes.fromhex(e['code']))
        write(e['site'],bytes.fromhex(e['jump']))
    write(fixture['config'],bytes(16))
    s.audit.append(dict(settings_card_model=True,services=[hex(e['site']) for e in fixture['services']]))
    return fixture


def check_preference_rows(s, report, root, page, state, active, key, half, fixture):
    """Use actual guest menu keys. Model only storage for the 16-byte setting."""
    live = report['features']['live_capture_trial']
    functions = report['features']['shutter_sound']['functions']
    def word(offset):
        return int.from_bytes(s.remote.memory(state+live[offset],4),'little')
    def focus(row):
        for _ in range(4):
            selected = half(page+22)+half(page+24)
            if selected == row:
                return
            key(0x254 if selected<row else EVENT_UP)
        raise ValueError('Direction keys did not select the requested Live row')
    def open_live():
        if active()!=root:
            raise ValueError('Expected the Extensions root before opening Live')
        key(0x256)
        if active()!=page:
            raise ValueError('Live page did not open')
    formats, layouts = ('android','iphone','both'), ('google','huawei')
    magic = int.from_bytes(b'WLL1','little')
    cases = ((2,1,0),(2,2,0),(3,2,1),(2,0,1),(2,1,1),(3,1,0),(2,2,0),(2,0,0))
    if 'photo_editor' in live:
        gallery = word('layout_offset')
        cases = tuple((2, output, gallery) for output in (1, 2, 0))
    for step,(row,output,gallery) in enumerate(cases,1):
        open_live()
        focus(row)
        key(0x256)
        if active()!=page or half(page+22)+half(page+24)!=row:
            raise ValueError('Preference action lost its menu page or focus')
        packed = output | gallery<<8
        actual = word('format_offset'),word('layout_offset'),word('committed_offset')
        record = s.remote.memory(fixture['config'],16)
        if actual != (output,gallery,packed) or record != struct.pack('<4I',magic,gallery,output,~(magic^gallery^output)&0xffffffff):
            raise ValueError(f'Preference differs between UI, capture state and modeled SD: {actual}, {record.hex()}')
        s.frame(f'pref-{step:02}-{formats[output]}-{layouts[gallery]}')
        (s.out/f'{formats[output]}-{layouts[gallery]}.cfg').write_bytes(record)
        focus(1)
        key(0x256)
        if active()!=root:
            raise ValueError('Arming did not return to Extensions')
        observer = int(functions['live_event'],16)&~1
        s.input(observer,[state,0x80000000,0,0])
        if word('trigger_preferences_offset')!=packed:
            raise ValueError('The half-press snapshot differs from the menu selection')
        for _ in range(30):
            if not int.from_bytes(s.remote.memory(state+12,4),'little'):
                break
            # Advance guest time so the queued worker can actually run.
            s.run_for(.4)
        else:
            raise ValueError('Expected the non-video worker to return to idle')
        s.audit.append(dict(output=formats[output],gallery=layouts[gallery],record=record.hex(),
                            focused_row=row,half_press_preferences=packed))
        s.write_audit()
    print('Live output menu and half-press preference checks passed.')


def verify_live_menu(s, report, rows, active, key, touch, half, video_start=False,
                     movie_control=False, movie_property=False, settings_fixture=None):
    """Walk Setup -> Extensions -> Live with guest inputs and read back the task state."""
    sound = report['features']['shutter_sound']
    live = report['features']['live_capture_trial']
    def word(address):
        return int.from_bytes(s.remote.memory(address, 4), 'little')

    if 'shutter_role_setting' in live and not settings_fixture:
        setting = int(live['shutter_role_setting'],16)
        for action, expected in ((0x103da7d4,1),(0x103da7ca,0)):
            s.input(action,[])
            readback = s.input(0x101990a0,[setting])
            if int(readback['registers']['r0'],16) != expected:
                raise ValueError('Original g2 shutter action did not change the setting read by the worker')
        s.audit.append(dict(g2_shutter_actions=['Record videos','Take photos'], readback=[1,0]))

    def tap_row(page, row):
        if active() != page:
            raise ValueError('Unexpected parent page before touch')
        screen_row = row - half(page + 24)
        if not 0 <= screen_row < 8:
            raise ValueError(f'Row {row} is outside the visible list')
        touch(250, 86 + screen_row * 52)
        s.run_for(.7)

    if settings_fixture:
        # The ordinary menu regression covers Setup navigation. Start this
        # longer preference matrix with the same Extensions entry action.
        s.input(int(sound['functions']['open'],16)&~1,[])
        s.run_for(1)
    else:
        key(EVENT_UP)
        if half(SETUP + 22) + half(SETUP + 24) != rows - 1:
            raise ValueError('Last setup row did not receive focus')
        s.frame('01-extensions-entry')
        tap_row(SETUP, rows - 1)
    for _ in range(10):
        base = word(int(sound['state_anchor'], 16))
        root = base + sound['page_offsets']['955']
        if base and active() == root:
            break
        s.run_for(.5)
    else:
        raise ValueError(f'Extensions did not open: expected={root:#x}, active={active():#x}')
    page = base + sound['page_offsets']['960']
    state = base + live['state_offset']
    s.frame('02-extensions')
    if settings_fixture and 'old_movie_row' in live:
        # At cold boot the camera still uses MOV for new recordings. Old
        # MP4 playback must be usable without arming or changing that setting.
        key(0x256)
        key(EVENT_UP)
        if active() != page or half(page+22)+half(page+24) != live['old_movie_row']:
            raise ValueError('The old movie option did not receive focus on a fresh boot')
        s.frame('cold-00-replay-choice')
        key(0x256)
        if active() != root or word(state) != 3 or word(state+8) != 1 or word(state+12):
            raise ValueError('The old movie action did not prepare a fresh playback worker')
        s.frame('cold-01-replay-enabled')
        s.input(int(sound['functions']['live_event'],16) & ~1, [state, 0x80000000, 0, 0])
        if word(state) != 3 or word(state+12):
            raise ValueError('Half press started recording in old movie mode')
        key(0x256)
        if half(page+22)+half(page+24) != 0:
            raise ValueError('Off did not receive focus on reentering Live capture')
        key(0x256)
        if active() != root or word(state) or word(state+12):
            raise ValueError('Off did not cancel the old movie selection')
        s.audit.append(dict(cold_playback_menu=True, task_ready=1, cancelled=True))
    if 'movie_file_type_setting' in live:
        setting = int(live['movie_file_type_setting'], 16)
        def read_type():
            return int(s.input(0x101990a0, [setting])['registers']['r0'], 16)
        stock_page = SETUP + (live['movie_file_type_page'] - 397) * 44
        if read_type() != 0:
            raise ValueError('Expected the factory MOV setting at boot')
        key(0x256)
        if active() != page:
            raise ValueError('Could not open Live capture with the factory settings')
        s.frame('source-00-live-mov')
        if half(page + 22) + half(page + 24) == 0:
            key(0x254)
        if half(page + 22) + half(page + 24) != 1:
            raise ValueError('One-shot Live capture did not receive focus')
        key(0x256)
        observed = (active(), read_type(), word(state), word(state + 8))
        initial_ready = int(bool(settings_fixture and 'old_movie_row' in live))
        if observed != (stock_page, 0, 0, initial_ready):
            raise ValueError(f'Source chooser expected {stock_page:#x}, got page={observed[0]:#x}, type/arm/ready={observed[1:]}')
        s.frame('source-01-stock-chooser')
        key(0x254)
        key(0x256)
        if read_type() != 1:
            raise ValueError('Original MP4 menu selection did not reach the recording property')
        s.input(int(sound['functions']['open'], 16) & ~1, [])
        s.run_for(1)
        if active() != root:
            raise ValueError('Could not return to Extensions after selecting MP4')
        s.audit.append(dict(original_video_type='MOV', opened_stock_page=hex(stock_page), user_selected='MP4'))
        s.write_audit()
    if live.get('red_button'):
        evidence = []
        for row in (1,2,3,0):
            key(0x256)
            if active()!=page:
                raise ValueError('Could not open red-button format menu')
            for _ in range(4):
                focus=half(page+22)+half(page+24)
                if focus==row:
                    break
                key(0x254 if focus<row else EVENT_UP)
            if half(page+22)+half(page+24)!=row:
                raise ValueError('Requested format did not receive focus')
            s.frame(f'live-format-{row}')
            key(0x256)
            armed, fmt = word(state),word(state+live['format_offset'])
            if active()!=root or armed!=(2 if row else 0) or (row and fmt!=row-1):
                raise ValueError(f'Red-button menu row {row} left arm={armed}, format={fmt}')
            item=dict(row=row, choice=live['menu_rows'][row], armed=armed,format=fmt)
            if row and settings_fixture:
                record=s.remote.memory(settings_fixture['config'],16)
                magic,layout,selected,checksum=struct.unpack('<4I',record)
                if selected!=row-1 or layout!=1 or checksum!=(~(magic^layout^selected)&0xffffffff):
                    raise ValueError('Setting selected on the body did not reach the card')
                item['settings_record']=record.hex()
            evidence.append(item)
        (s.out/'red-button-menu.json').write_text(json.dumps(evidence,indent=2))
        return
    if settings_fixture:
        check_preference_rows(s,report,root,page,state,active,key,half,settings_fixture)
        return
    previous_task = None
    choices = [('arm', 1), ('rearm', 1)]
    if 'repeat_row' in live:
        choices.append(('repeat',live['repeat_row']))
    if 'old_movie_row' in live:
        choices.append(('old-movie', live['old_movie_row']))
    for name, choice in [*choices,('off',0)]:
        if name == 'old-movie':
            s.input(0x104875d0, [])  # Stock MOV selection for new recordings
        if active() != root or half(root + 22) + half(root + 24) != 0:
            raise ValueError('Live capture row did not receive focus')
        key(0x256)  # OK
        if active() != page:
            raise ValueError('Live capture did not open')
        if name == 'arm' and any(word(state + off) for off in (0, 8, 12)):
            raise ValueError('Expected initially disabled Live capture')
        s.frame(f'03-{name}-choices')
        for _ in range(len(live.get('preference_controls', []))+1):
            focus = half(page + 22) + half(page + 24)
            if focus==choice:
                break
            key(0x254 if focus<choice else EVENT_UP)
        if half(page + 22) + half(page + 24) != choice:
            raise ValueError(f'{name}: choice did not receive focus')
        key(0x256)
        armed, ready, busy, task = (word(state + off) for off in (0, 8, 12, 40))
        returned = active()
        s.audit.append(dict(choice=name, armed=armed, ready=ready, busy=busy, task=task,
                            returned_to_extensions=returned == root))
        s.write_audit()
        expected_mode = {'repeat': 2, 'old-movie': 3}.get(name, choice)
        if (returned, armed, ready, busy) != (root, expected_mode, 1, 0) or not task:
            raise ValueError(f'{name}: page={returned:#x}, arm={armed}, ready={ready}, busy={busy}, task={task}')
        if previous_task is not None and task != previous_task:
            raise ValueError('Repeat selection replaced the recording task')
        previous_task = task
        s.frame(f'04-{name}-returned')
        if name == 'old-movie':
            observer = int(sound['functions']['live_event'], 16) & ~1
            s.input(observer, [state, 0x80000000, 0, 0])
            if read_type() != 0 or word(state) != 3 or word(state+12):
                raise ValueError('Editing an existing movie changed the recording format or started capture')
        if name == 'arm' and live.get('one_shot_consumed_on') == 'recording attempt':
            observer = int(sound['functions']['live_event'], 16) & ~1
            queue = 0x10199cdc
            for label, switches, movie in [('direct full press', 0xc0000000, 0),
                                           ('manual movie and half press', 0x80000000, 0x2000)]:
                mark = len(s.audit)
                s.input(observer, [state, switches, 0, movie], observe=(queue,))
                s.input(observer, [state, 0, switches, movie], observe=(queue,))
                hits = [hit for entry in s.audit[mark:] for hit in entry.get('observations', [])
                        if int(hit['pc'], 16) == queue and int(hit['registers']['r0'], 16) == state + 40
                        and int(hit['registers']['r1'], 16) & 1]
                if hits or word(state) != 1 or word(state + 12):
                    raise ValueError(f'{label}: recording was queued or the one-shot was spent')
                s.audit.append(dict(input=label, recording_queued=False, still_armed=True))
        if name == 'arm' and 'auto_export_offset' in live:
            # No media has been selected. Wake just the export bit using the
            # guest RTOS and check that the recording callback stays idle.
            points = tuple(int(sound['functions'][key],16) & ~1
                           for key in ('live_task_dispatch','live_export_worker','live_worker'))
            mark = len(s.audit)
            s.input(0x10199cdc,[state+40,2],observe=points)
            def trace():
                return [h for e in s.audit[mark:] for h in e.get('observations', [])]
            hits = trace()
            calls = [int(h['pc'],16) for h in hits]
            if points[1] not in calls:
                s.run_to(points[1], seconds=25, observe=(points[0], points[2]))
                hits = trace()
                calls = [int(h['pc'],16) for h in hits] + [points[1]]
            if calls != list(points[:2]) or int(hits[0]['registers']['r0'],16)!=2 or word(state)!=1:
                raise ValueError(f'Export-only task wake failed: {calls}')
            s.audit.append(dict(export_only_notification=2, export_worker_calls=1, recording_worker_calls=0))
        if name in ('rearm','repeat'):
            if video_start:
                probe_video_start(s, sound, state, movie_control, movie_property)
                return
            # Submit one synthetic half-press to the real observer, with the
            # stock recorder in its non-video mode. Observe guest scheduling.
            mode = s.remote.memory(0xc18a6fea, 1)[0]
            if mode == 2:
                raise ValueError('This no-recording check requires a non-video mode')
            observer = int(sound['functions']['live_event'], 16) & ~1
            worker = int(sound['functions']['live_worker'], 16) & ~1
            for press in range(2 if name=='repeat' else 1):
                if press:
                    s.input(observer,[state,0,0x80000000,0])
                mark = len(s.audit)
                s.input(observer, [state, 0x80000000, 0, 0], observe=(worker,))
                calls = [hit for entry in s.audit[mark:] for hit in entry.get('observations', [])
                         if int(hit['pc'], 16) == worker]
                # An idle-loop breakpoint can fire repeatedly before this
                # task is scheduled. Wait for its own entry/return instead.
                if not calls and word(state+12):
                    s.run_to(worker,seconds=30)
                    calls.append(dict(pc=hex(worker), registers=s.remote.registers()))
                if calls and word(state+12):
                    s.run_to(int(calls[0]['registers']['r14'],16)&~1,seconds=30)
                remaining = 2 if name=='repeat' else 0
                if (len(calls) != 1 or int(calls[0]['registers']['r0'], 16) != 1
                        or word(state)!=remaining or word(state + 12) or word(state + 8) != 1):
                    raise ValueError(f'Half press: worker calls={len(calls)}, arm={word(state)}, busy={word(state+12)}')
                s.audit.append(dict(synthetic_half_press=True, worker_calls=1, recorder_mode=mode,
                                    result=word(state+32), armed_after=remaining, busy_after=0))
    touch(675, 28)
    s.run_for(.7)
    current = active()
    if current != SETUP and not (current == int(sound['root_parent'], 16) and word(current + 8) == SETUP):
        raise ValueError(f'Back did not return to Setup: {current:#x}')
    s.frame('05-back-to-setup')
    print('Live menu arm, rearm, off, and return to Setup passed.')


def read_playback_file(session, path, reference=None):
    """Read through the guest's stock filesystem after the playback screenshot."""
    folder, name = path.split('\\')[-2:]
    photo_id = (int(folder[:3]) << 19) | (int(name[4:8]) << 5)
    resolved = session.input(0x10362026, [photo_id, ('scratch',0)], payload=bytes(36))
    path_data = bytes.fromhex(resolved['scratch']['result'])
    path_length = int.from_bytes(path_data[32:], 'little')
    dcf_matches = (int(resolved['registers']['r0'],16) == 0x04370080 and
                   path_length == len(path) and path_data[:path_length+1] == path.encode('ascii') + b'\0')
    opened = session.input(0x102c89c4, [('scratch', 0), 0, 0],
                           payload=path.encode('ascii') + b'\0')
    fd = int(opened['registers']['r0'], 16)
    result = dict(path=path, photo_id=hex(photo_id), dcf_result=resolved['registers']['r0'],
                  dcf_path_matches=dcf_matches, open_result=hex(fd))
    if fd >= 0x80000000:
        return result
    try:
        hasher = hashlib.sha256()
        chunk_size = 508 if reference else 32
        expected_size = reference.stat().st_size if reference else None
        total = 0
        while True:
            read = session.input(0x102c8a3a, [fd, ('scratch', 4), chunk_size, ('scratch', 0)],
                                 payload=bytes(chunk_size+4))
            scratch = bytes.fromhex(read['scratch']['result'])
            size = int.from_bytes(scratch[:4], 'little')
            result['read_result'] = read['registers']['r0']
            if size > chunk_size or int(result['read_result'], 16) != 0:
                break
            block = scratch[4:4+size]
            if total == 0:
                result['prefix_hex'] = block[:32].hex()
            total += size
            hasher.update(block)
            if reference is None or size == 0 or total > expected_size:
                break
        result['bytes_read'] = total
        if reference:
            with reference.open('rb') as source:
                expected = hashlib.sha256(source.read()).hexdigest()
            result.update(sha256=hasher.hexdigest(), reference_sha256=expected,
                          matches_reference=(int(result['read_result'],16) == 0 and
                                             size == 0 and total == expected_size and hasher.hexdigest() == expected))
    finally:
        result['close_result'] = session.input(0x102c89ee, [fd])['registers']['r0']
    return result


def player_observer(events):
    stages = {0x1051cb14: 'player_available', 0x1051cb2e: 'metadata_request',
              0x1054b528: 'metadata_flags_check', 0x1051cb4e: 'display_allowed',
              0x1045f732: 'open_page', 0x1054abce: 'enter_page_init',
              0x103f16d0: 'enter_page_layout', 0x103f1710: 'layout_branch',
              0x1054ac14: 'layout_result', 0x10366250: 'player_request',
              0x10366506: 'wait_for_player', 0x1036650a: 'player_event_received',
              0x10366086: 'player_callback'}
    def observe(remote, registers):
        point = int(registers['r15'], 16)
        hit = dict(stage=stages[point], r0=registers['r0'], r1=registers['r1'])
        if point in (0x10366506, 0x1036650a):
            hit['command'] = registers['r5']
        if point == 0x1054b528:
            metadata = remote.memory(int(registers['r1'], 16), 12)
            hit.update(file=hex(int.from_bytes(metadata[:4], 'little')),
                       flags=hex(int.from_bytes(metadata[10:12], 'little')))
        events.append(hit)
        return {}
    return tuple(stages),observe


def display_verdict(stages, item):
    checked=None
    for hit in stages:
        if hit['stage']=='metadata_flags_check':
            checked=hit['file']
        elif hit['stage']=='display_allowed' and checked==hex(item):
            return bool(int(hit['r0'],16))
    return None


def inspect_jpeg_input(remote, trace, reference):
    """Compare the JPEG submitted by stock playback to a codestream in the card file."""
    from PIL import Image

    inputs = re.findall(rb'^Z30_JPEG_SETUP W 440 ([0-9a-f]{8})$', trace, re.M)
    if not inputs:
        raise ValueError('Stock playback did not supply a JPEG input address')
    address = int(inputs[-1], 16)
    prefix = remote.memory(address, 128)
    if not prefix.startswith(b'\xff\xd8\xff\xdb'):
        raise ValueError('Expected the stock playback stream to begin with SOI and DQT')
    data = reference.read_bytes()
    offset = data.find(prefix[2:])
    if offset < 0 or data.find(prefix[2:], offset + 1) >= 0:
        raise ValueError('Could not identify a unique coding-table prefix in the reference')
    # Skip length-delimited headers. An EOI-like byte pair inside a table
    # cannot end the image. Entropy data escapes FF and permits restart markers.
    pos = offset
    while pos < len(data) - 1:
        if data[pos] != 0xff:
            raise ValueError('Malformed JPEG marker in card reference')
        marker = data[pos + 1]
        if marker == 0xd9:
            break
        if marker == 0xff:
            pos += 1
            continue
        length = int.from_bytes(data[pos + 2:pos + 4], 'big')
        if length < 2:
            raise ValueError('Invalid JPEG marker length')
        pos += 2 + length
        if marker == 0xda:
            boundary = re.search(rb'\xff+(?![\x00\xd0-\xd7\xff])', memoryview(data)[pos:])
            if boundary is None:
                raise ValueError('Unterminated JPEG scan')
            pos += boundary.start()
    else:
        raise ValueError('Missing JPEG end marker')
    expected = b'\xff\xd8' + data[offset:pos + 2]
    submitted = remote.memory(address, len(expected))
    if submitted != expected:
        first = next(i for i,(actual,wanted) in enumerate(zip(submitted,expected)) if actual != wanted)
        raise ValueError(f'JPEG input differs at byte {first}/{len(expected)}: '
                         f'guest {submitted[first:first+12].hex()}, card {expected[first:first+12].hex()}')
    with Image.open(io.BytesIO(submitted)) as stream, Image.open(io.BytesIO(data)) as photo:
        rgb = stream.convert('RGB')
        same = rgb.size == photo.size and rgb.tobytes() == photo.convert('RGB').tobytes()
        return dict(address=hex(address), file_table_offset=offset, bytes=len(submitted),
                    jpeg_sha256=hashlib.sha256(submitted).hexdigest(), decoded_size=rgb.size,
                    photo_size=photo.size, same_pixels_as_primary=same,
                    reference_sha256=hashlib.sha256(data).hexdigest())


def inspect_jpeg_planes(remote, trace, reference, source):
    """Compare the two guest output buffers with an independent FFmpeg decode."""
    import av
    from PIL import Image, ImageChops

    jobs = re.findall(rb'^Z30_JPEG_PIXELS source=(\w+) bytes=(\d+) y=(\w+) cbcr=(\w+) '
                      rb'size=(\d+)x(\d+) stride=(\d+)$', trace, re.M)
    if len(jobs) != 1:
        raise ValueError('Expected one JPEG pixel transfer for the requested photo')
    addr, size, yaddr, caddr, width, height, stride = jobs[0]
    w, h, stride = int(width), int(height), int(stride)
    yaddr, caddr = int(yaddr, 16), int(caddr, 16)
    if (int(addr, 16) != int(source['address'], 16) or int(size) != source['bytes']
            or (w, h) != tuple(source['decoded_size']) or w % 2 or not w <= stride <= 8192):
        raise ValueError('Pixel transfer does not match the selected JPEG input')
    offset = source['file_table_offset']
    compressed = b'\xff\xd8' + reference.read_bytes()[offset:offset + int(size) - 2]
    decoder = av.CodecContext.create('mjpeg', 'r')
    frames = decoder.decode(av.Packet(compressed))
    if len(frames) != 1 or frames[0].format.name not in ('yuvj422p', 'yuv422p'):
        raise ValueError('Independent decoder did not return a 4:2:2 frame')

    def unpad(data, pitch, row):
        return b''.join(data[i*pitch:i*pitch+row] for i in range(h))

    y = unpad(remote.memory(yaddr, stride*h), stride, w)
    uv = unpad(remote.memory(caddr, stride*h), stride, w)
    planes = {}
    for name, actual, row, plane in zip(('Y', 'Cb', 'Cr'), (y, uv[::2], uv[1::2]),
                                        (w, w//2, w//2), frames[0].planes):
        expected = unpad(bytes(plane), plane.line_size, row)
        err = ImageChops.difference(Image.frombytes('L', (row, h), actual),
                                    Image.frombytes('L', (row, h), expected)).getextrema()[1]
        if err > 2:
            raise ValueError(f'{name} plane differs from independent decode by {err}/255')
        planes[name] = dict(samples=len(actual), max_error=err, sha256=hashlib.sha256(actual).hexdigest())
    return dict(y_address=hex(yaddr), cbcr_address=hex(caddr), stride=stride, planes=planes)


def inspect_playback_scanout(session, device_log, start_offset):
    """Read visible picture rows from the LCD buffers beneath the separate UI overlay."""
    with device_log.open('rb') as log:
        log.seek(start_offset)
        displays = re.findall(rb'^Z30_LCD_SCANOUT frame=(\d+) y=(0x\w+) uv=(0x\w+).*?'
                              rb'size=(\d+)x(\d+) input=(NV12|NV16) y_stride=(\d+) uv_stride=(\d+)',
                              log.read(), re.M)
    if not displays:
        raise ValueError('The LCD model did not report a scanout during playback')
    frame, ya, ca, width, height, layout, ys, cs = displays[-1]
    w, h = int(width), int(height)
    if w % 2 or w < 8 or h < 8 or not w <= int(ys) <= 8192 or not w <= int(cs) <= 8192:
        raise ValueError('Unexpected LCD geometry')
    bands = []
    for row in (h//4, h//2, 3*h//4):
        uvrow = row//2 if layout == b'NV12' else row
        y = session.remote.memory(int(ya, 16) + row*int(ys), w)
        uv = session.remote.memory(int(ca, 16) + uvrow*int(cs), w)
        bands.append(dict(row=row, y_range=[min(y), max(y)],
                          cb_range=[min(uv[::2]), max(uv[::2])],
                          cr_range=[min(uv[1::2]), max(uv[1::2])]))
    return dict(last_logged_frame=int(frame), y_address=ya.decode(), cbcr_address=ca.decode(),
                size=[w, h], layout=layout.decode(), rows=bands)


def compare_playback_screen(screen, reference, *, movie_preview=False):
    """Compare unobstructed LCD pixels to the independently decoded image."""
    from PIL import Image, ImageChops, ImageDraw, ImageStat

    with Image.open(screen) as lcd, Image.open(reference) as photo:
        width, height = lcd.size
        scale = min(width/photo.width, height/photo.height)
        size = round(photo.width*scale), round(photo.height*scale)
        left, top = round((width-size[0])/2), round((height-size[1])/2)
        first, last = max(36, top), min(height-66, top+size[1])
        if last <= first:
            raise ValueError('No unobstructed photo area on the LCD')
        expected = photo.convert('RGB').resize(size, Image.Resampling.NEAREST)
        expected = expected.crop((0, first-top, size[0], last-top))
        visible = lcd.convert('RGB').crop((left, first, left+size[0], last))
        difference = ImageChops.difference(visible, expected)
        mask = None
        if movie_preview:
            if lcd.size != (720, 480):
                raise ValueError('Unknown layout for the stock movie playback controls')
            # Full-screen C1.20 overlays a central play button and an OK hint.
            mask = Image.new('L', difference.size, 255)
            draw = ImageDraw.Draw(mask)
            for x0, y0, x1, y1 in ((288, 168, 432, 312), (291, 366, 428, 418)):
                draw.rectangle((x0 - left, y0 - first, x1 - left, y1 - first), fill=0)
        stats = ImageStat.Stat(difference, mask)
        mean = stats.mean
        if max(mean) > 4:
            raise ValueError(f'LCD picture differs from the selected cover: mean RGB errors {mean}')
        return dict(reference_sha256=hashlib.sha256(reference.read_bytes()).hexdigest(),
                    compared_pixels=stats.count[0], mean_rgb_error=mean)


def compare_cover_to_movie_frame(output, reference_movie, number):
    """Check the selected still against a one-based frame in presentation order."""
    import av

    with av.open(str(reference_movie)) as movie:
        for index, frame in enumerate(movie.decode(video=0), 1):
            if index == number:
                reference = output / 'cover-frame-reference.png'
                frame.to_image().save(reference)
                comparison = compare_playback_screen(output / 'stock-photo-result.png', reference)
                comparison.update(frame=number, pts=frame.pts, time_base=str(frame.time_base))
                (output / 'cover-frame.json').write_text(json.dumps(comparison, indent=2), encoding='utf-8')
                return
    raise ValueError(f'The reference movie has no frame {number}')


def check_playback_navigation(session, initial_id, initial_reference, next_path, next_reference):
    """Use the full-screen player's direction keys without reassigning the selected file."""
    neighbor = read_playback_file(session, next_path)
    if (not neighbor['dcf_path_matches'] or int(neighbor['open_result'], 16) >= 0x80000000
            or int(neighbor['read_result'], 16) or int(neighbor['close_result'], 16)):
        raise ValueError('The adjacent photo could not be resolved and opened by stock playback')
    next_id = int(neighbor['photo_id'], 16)
    if next_id == initial_id:
        raise ValueError('The navigation test requires two distinct photo IDs')
    steps = []
    for name, event, photo, reference in [('next', 0x256, next_id, next_reference),
                                          ('previous', 0x255, initial_id, initial_reference)]:
        session.input(0x103ce96e, [event])
        session.run_for(1.3)
        page = int(session.input(0x1046109a, [])['registers']['r0'], 16)
        picked = int(session.input(0x10465984, [0x3d10])['registers']['r0'], 16)
        frame = 'playback-' + name
        session.frame(frame)
        if page != 0xc183f494 or picked != photo:
            raise ValueError(f'Playback {name} expected photo {photo:#x}, got {picked:#x} on page {page:#x}')
        screen = compare_playback_screen(session.out / (frame + '.png'), reference)
        steps.append(dict(event=hex(event), selected=hex(picked), screen=screen))
    (session.out/'playback-navigation.json').write_text(json.dumps(steps, indent=2), encoding='utf-8')


def check_playback_i_menu(session, expected_photo, *, open_retouch=False):
    """Open the stock full-screen photo's i menu with the normal player event."""
    session.input(0x103ce96e, [0x251])
    session.run_for(2)
    page = int(session.input(0x1046109a, [])['registers']['r0'], 16)
    photo = int(session.input(0x10465984, [0x3d10])['registers']['r0'], 16)
    session.frame('playback-i-menu')
    result = dict(page=hex(page), selected=hex(photo), expected=hex(expected_photo))
    if page != 0xc183fc24 or photo != expected_photo:
        raise ValueError(f'The playback i menu did not open for the selected photo: {result}')
    def word(address):
        return int.from_bytes(session.remote.memory(address, 4), 'little')
    header = word(page + 40)
    rows = word(header + 12)
    count = word(header + 20) & 0xffff
    for _ in range(count):
        cursor, top = struct.unpack('<HH', session.remote.memory(page + 22, 4))
        row = top + cursor
        if row >= count:
            raise ValueError('The i menu cursor is outside its row table')
        if word(rows + row * 28 + 24) == 0x2513:
            result['retouch_focused_row'] = row
            session.frame('playback-retouch-focus')
            break
        session.input(0x103ce96e, [0x254])
        session.run_for(1)
    else:
        raise ValueError('Could not focus Retouch with the stock i menu direction key')
    if open_retouch:
        session.input(0x103ce96e, [0x25b])
        session.run_for(2)
        result['page_after_ok'] = session.input(0x1046109a, [])['registers']['r0']
        result['photo_after_ok'] = session.input(0x10465984, [0x3d10])['registers']['r0']
        session.frame('playback-retouch-result')
    (session.out / 'playback-i-menu.json').write_text(json.dumps(result, indent=2), encoding='utf-8')
    if open_retouch and (int(result['page_after_ok'], 16) != 0xc183fcd4
                         or int(result['photo_after_ok'], 16) != expected_photo):
        raise ValueError(f'Retouch did not open for the displayed photo: {result}')


def inspect_stock_photo(session, photo_id,asset='photo', jpeg_reference=None, inspect_planes=False,
                        screen_reference=None):
    """Request the indexed item from stock Retouch and record what the player accepted."""
    def call(address, args=()):
        return int(session.input(address, list(args))['registers']['r0'], 16)

    call(0x1045f732, [3, 49])
    session.run_for(1)
    if call(0x1046109a) != 0xc183fcd4:
        raise ValueError('Stock picture Retouch page did not open')
    call(0x10465990, [0x3d10, photo_id])
    if call(0x10465984, [0x3d10]) != photo_id:
        raise ValueError('Stock Retouch did not select the requested picture')
    evidence = dict(requested=hex(photo_id), refresh_returned=False, stages=[])
    report = session.out / f'stock-{asset}.json'
    stages,observe=player_observer(evidence['stages'])
    device_log=session.out/'devices.log'
    start_offset=device_log.stat().st_size

    try:
        session.input(0x1051d0d4, [], seconds=90, observe=stages, capture=observe)
        evidence['refresh_returned'] = True
    except Exception as exc:
        # If the stock call timed out, leave the guest paused and preserve the
        # last completed stage. Issuing another GUI call would change that state.
        with device_log.open('rb') as log:
            log.seek(start_offset)
            trace = log.read()
        stop = next((line for line in trace.splitlines() if b'Z30_LAB_UNMODELED' in line), b'')
        if stop:
            evidence['emulator_stop'] = stop.decode('ascii',errors='replace')
        signature = b'write addr=0x24072004 size=4 value=0x00000001 pc=0x101a0650'
        if inspect_planes:
            signature = b'read addr=0x24072470 size=4 value=0x00000000 pc=0x1019ff86'
        if not isinstance(exc, RuntimeError) or not jpeg_reference or signature not in stop:
            raise
        if display_verdict(evidence['stages'], photo_id) is not True:
            raise ValueError('The stock player did not accept the requested JPEG before submission') from exc
        evidence['jpeg_input'] = inspect_jpeg_input(session.remote, trace, jpeg_reference)
        if inspect_planes:
            evidence['jpeg_output'] = inspect_jpeg_planes(session.remote, trace, jpeg_reference,
                                                         evidence['jpeg_input'])
        return
    finally:
        if asset=='movie':
            evidence['display_allowed']=display_verdict(evidence['stages'],photo_id)
        report.write_text(json.dumps(evidence, indent=2), encoding='utf-8')
    if jpeg_reference:
        raise ValueError('Stock refresh returned without the expected JPEG submission stop')
    session.run_for(2)
    evidence.update(selected=hex(call(0x10465984, [0x3d10])), page=hex(call(0x1046109a)))
    if (asset == 'photo' and session.device_options.get('Z30_LCD_SCANOUT_TEST') == '1'
            and session.device_options.get('Z30_JPEG_TRANSFER_ROWS_TEST') == '1'):
        evidence['lcd_picture'] = inspect_playback_scanout(session, device_log, start_offset)
    report.write_text(json.dumps(evidence, indent=2), encoding='utf-8')
    session.frame(f'stock-{asset}-result')
    if screen_reference:
        if evidence['selected'] != hex(photo_id) or 'lcd_picture' not in evidence:
            raise ValueError('Expected the selected photo on the modeled LCD')
        evidence['screen_comparison'] = compare_playback_screen(
            session.out / f'stock-{asset}-result.png', screen_reference)
        report.write_text(json.dumps(evidence, indent=2), encoding='utf-8')


def prepare_playback_card(session):
    """Exercise the C1.20 driver and volume services on the QEMU SD overlay."""
    driver = session.input(0x102aadda, [])
    init = session.input(0x102ab254, [])
    mount = session.input(0x102ab268, [0], seconds=90, observe=(0x102aafde,0x102ab002))
    return dict(driver=driver['registers']['r0'], init=init['registers']['r0'],
                mount=mount['registers']['r0'], steps=[
                    dict(pc=h['pc'], result=h['registers']['r0']) for h in mount['observations']])


def observe_card_loader(s, loader, image, stock_size, resident_id, volume):
    """Observe the unmodified resident and the guest filesystem on a mounted card."""
    cell = int(loader['cell'], 16)
    def read_prefix(path, length):
        # Use the same file service and immutable path as the resident.
        # The lower-level FAT service has different long-name behavior.
        pointer = 0x10020000 + image.index(path.encode('ascii') + b'\0', stock_size-2)
        obj = struct.pack('<3I', pointer, 0, 0xffffffff) + bytes(36)
        opened = s.input(0x103382a2, [('scratch', 0), 0, 0], payload=obj)
        if int(opened['registers']['r0'], 16) != 0x04370080:
            return b''
        fd, = struct.unpack_from('<I', bytes.fromhex(opened['scratch']['result']), 8)
        try:
            raw = s.input(0x102c8a3a, [fd, ('scratch', 4), length, ('scratch', 0)],
                          payload=bytes(length+4))
            data = bytes.fromhex(raw['scratch']['result'])
            count = int.from_bytes(data[:4], 'little')
            if int(raw['registers']['r0'], 16) != 0 or count > length:
                raise RuntimeError(f'Guest could not read {path}')
            return data[4:4+count]
        finally:
            if int(s.input(0x102c89ee, [fd])['registers']['r0'], 16) != 0:
                raise RuntimeError(f'Guest could not close {path}')
    prefix = read_prefix(loader['path'], 32)
    readings = []
    result = dict(resident=resident_id, cell=readings, mount=volume, header=prefix.hex())
    if not prefix:
        inserted = s.input(0x103615cc, [('scratch', 0)], payload=struct.pack('<4I',0,1,1,0), seconds=90)
        result['album_insert'] = inserted['registers']['r0']
        prefix = read_prefix(loader['path'], 32)
        result['header_after_insert'] = prefix.hex()
    outcome = s.out/'card-loader.json'
    outcome.write_text(json.dumps(result,indent=2),encoding='utf-8')
    for _ in range(12):
        value = int.from_bytes(s.remote.memory(cell, 4), 'little')
        readings.append(hex(value))
        if value & 0x8000:
            break
        if len(readings) == 4 and not any(int(item,16) for item in readings):
            from liveview_session import start
            result['photo_live_view_start'] = True
            outcome.write_text(json.dumps(result,indent=2),encoding='utf-8')
            start(s)
        s.run_for(1)
    if value & 0x8000:
        result['log'] = read_prefix(loader['log'], 128).decode('ascii')
    outcome.write_text(json.dumps(result,indent=2),encoding='utf-8')
    if (value & 0xffff) != 0x8100 or 'S=01' not in result.get('log', ''):
        raise RuntimeError(f'Resident load not confirmed: {result}')


def indexed_movie(s,movie_path):
    folder, name = movie_path.split('\\')[-2:]
    movie_id = (int(folder[:3]) << 19) | (int(name[4:8]) << 5) | {'.MP4':6,'.MOV':5}[name[-4:]]
    # The asynchronous card worker can still be indexing a mounted volume.
    # C 1.20 returns 0x04370084 before it can query the album for a path.
    for attempt in range(11):
        lookup = s.input(0x10362026, [movie_id, ('scratch',0)], payload=bytes(36))
        status = int(lookup['registers']['r0'], 16)
        if status != 0x04370084 or attempt == 10:
            break
        s.run_for(0.5)
    actual = bytes.fromhex(lookup['scratch']['result']).split(b'\0',1)[0]
    if status != 0x04370080 or actual != movie_path.encode('ascii'):
        raise ValueError(f'Guest album lookup for {movie_path} returned {status:#010x}, path {actual!r}')
    return movie_id


def verify_editor_retry(s, report, photo_id, movie_path, *, from_card=False,writer_reference=None,
                        expected_format=258,observe_player=False,from_preview=False):
    """Use the guest's Retouch control with a seeded take or a cold card."""
    live = report['features']['live_capture_trial']
    features = report['features']
    menu = features['menu_framework'] if 'menu_framework' in features else features['shutter_sound']
    functions = menu['functions']
    editor = live['photo_editor']
    def call(fn, args=()):
        return int(s.input(fn, list(args))['registers']['r0'],16)
    def word(address):
        return int.from_bytes(s.remote.memory(address,4),'little')
    movie_id=indexed_movie(s,movie_path)
    if not call(int(functions['ensure'],16)):
        raise ValueError('Live state could not be initialized')
    state = call(int(functions['live_state'],16))
    if not state:
        raise ValueError('Missing Live state')
    if writer_reference:
        from qemu_live_card import verify_writers
        photo_path=json.loads((s.out/'card-file.json').read_text())['path']
        verify_writers(s,report,state,photo_path,movie_path,writer_reference)
    epoch = word(state+live['card_epoch_offset'])
    if not from_card:
        seq = call(int(functions['remember_take'],16),[state,movie_id,0,epoch])
        slot = (seq >> 1) % live['history_count']
        photo_slot = state+live['history_offset']+slot*editor['history_entry_size']+16
        assert s.remote.command(f'M{photo_slot:x},4:'+struct.pack('<I',photo_id).hex()) == 'OK'
    prop = int(editor['selected_property'],16)
    if not from_preview:
        call(0x10465990,[prop,photo_id])
    if call(0x10465984,[prop]) != photo_id:
        raise ValueError('Starting photo selection failed')
    action = int(editor['action'],16)
    if observe_player:
        evidence=dict(association='modeled warm capture',photo=hex(photo_id),movie=hex(movie_id),
                      row_invoked=False,selected_movie=False,refresh_requested=False,stages=[])
        stages,player_event=player_observer(evidence['stages'])
        def observe(remote,regs):
            pc=int(regs['r15'],16)
            if pc==action:
                evidence['row_invoked']=True
            elif pc==0x10465990 and int(regs['r0'],16)==prop and int(regs['r1'],16)==movie_id:
                evidence['selected_movie']=True
            elif pc==0x1051d0d4:
                evidence['refresh_requested']=True
            elif pc in stages:
                return player_event(remote,regs)
            return {}
        points=(action,0x10465990,0x1051d0d4,*stages)
        log=s.out/'devices.log'
        start=log.stat().st_size
        try:
            for pc,args in ((0x103ce96e,[0x256]),(0x1046109a,[])):
                s.input(pc,args,seconds=90,observe=points,capture=observe)
            evidence['page_after']=hex(call(0x1046109a))
        finally:
            with log.open('rb') as stream:
                stream.seek(start)
                stop=next((line for line in stream if b'Z30_LAB_UNMODELED' in line),None)
            if stop:
                evidence['emulator_stop']=stop.decode('ascii',errors='replace').strip()
            evidence['display_allowed']=display_verdict(evidence['stages'],movie_id)
            (s.out/'editor-player.json').write_text(json.dumps(evidence,indent=2))
        if not all(evidence[key] for key in ('row_invoked','selected_movie','refresh_requested')):
            raise RuntimeError('The cover row did not send this movie to the player')
        return evidence
    if from_card:
        take = word(state+live['take_record_offset'])
        if take or not live.get('persistent_link'):
            raise ValueError('Expected a cold Live editor with no recorded take')
        read_link = int(functions['live_read_link'],16)&~1
        io_steps = []
        operations = {0x102c89c4:'open',0x102c89ee:'close',0x102c8a98:'seek',
                      0x102c8a3a:'read',0x10362026:'resolve'}
        def file_io(remote,regs):
            op = operations[int(regs['r15'],16)]
            entry = dict(op=op,a=regs['r0'],b=regs['r1'],c=regs['r2'])
            if op=='open':
                entry['name']=remote.memory(int(regs['r0'],16),32).split(b'\0',1)[0].decode('ascii','replace')
            io_steps.append(entry)
            return {}
        # The cold lookup checks both media files in 4 KiB reads. Tracing each
        # read of an HD take can exceed the default single-call time budget.
        lookup = s.input(read_link,[state,photo_id,('scratch',0)],seconds=180,payload=b'\xff'*4,
                         observe=tuple(operations),capture=file_io)
        found = int(lookup['registers']['r0'],16)
        fmt = int.from_bytes(bytes.fromhex(lookup['scratch']['result']),'little')
        evidence = dict(take_before=take,photo=hex(photo_id),expected_movie=hex(movie_id),
                        card_lookup_movie=hex(found),packed_format=fmt,io=io_steps)
        evidence['shooting_format']=word(state+live['format_offset']) | (word(state+live['layout_offset'])<<8)
        dest = s.out/'editor-from-card.json'
        dest.write_text(json.dumps(evidence,indent=2))
        if found!=movie_id or fmt!=expected_format:
            raise RuntimeError(f'Card lookup returned movie {found:#x}, format {fmt}; expected {movie_id:#x}, {expected_format}')
        evidence['player_stages']=[]
        native_points,player_event=player_observer(evidence['player_stages'])
        points = (action,read_link,0x10465990,0x1051d0d4,*native_points)
        hits = []
        def observe(remote,regs):
            if int(regs['r15'],16) in native_points:
                player_event(remote,regs)
            hits.append(dict(pc=regs['r15'],r0=regs['r0'],r1=regs['r1']))
            return {}
        device_log=s.out/'devices.log'
        start_offset=device_log.stat().st_size
        try:
            s.input(0x103ce96e,[0x256],seconds=180,observe=points,capture=observe)
            s.input(0x1046109a,[],seconds=180,observe=points,capture=observe)
        finally:
            evidence['events']=hits
            evidence['movie_display_allowed']=display_verdict(evidence['player_stages'],movie_id)
            with device_log.open('rb') as log:
                log.seek(start_offset)
                stop=next((line for line in log if b'Z30_LAB_UNMODELED' in line),None)
            if stop:
                evidence['emulator_stop']=stop.decode('ascii',errors='replace').strip()
            dest.write_text(json.dumps(evidence,indent=2))
        if not all(any(int(hit['pc'],16)==point for hit in hits) for point in (action,read_link)):
            raise RuntimeError('The Retouch row did not request its on-card link')
        evidence.update(selected_after=hex(call(0x10465984,[prop])),page_after=hex(call(0x1046109a)),
                        arm_after=word(state))
        if editor.get('checks_full_screen_rejection'):
            # Match the stock predicate's result to the movie that was checked,
            # excluding later metadata checks performed when the GUI returns.
            inspected=None
            rejected=False
            for hit in evidence['player_stages']:
                if hit['stage']=='metadata_flags_check':
                    inspected=hit['file']
                elif hit['stage']=='display_allowed' and inspected==hex(movie_id):
                    rejected |= int(hit['r0'],16)==0
            evidence['movie_display_rejected']=rejected
        dest.write_text(json.dumps(evidence,indent=2))
        s.frame('03-cold-editor')
        if evidence.get('movie_display_rejected') and (
                evidence['selected_after']!=hex(photo_id) or evidence['page_after']!=editor['page'] or
                evidence['arm_after']!=0):
            raise RuntimeError('The rejected movie did not return to the original photo and shooting setting')
        selected_movie = any(int(hit['pc'],16)==0x10465990 and int(hit['r0'],16)==prop
                             and int(hit['r1'],16)==movie_id for hit in hits)
        if not selected_movie or not any(int(hit['pc'],16)==0x1051d0d4 for hit in hits):
            raise RuntimeError('Retouch did not select the recovered movie and request its display')
        if evidence.get('movie_display_rejected'):
            # Press OK again on the visible Retouch row, with the menu focus
            # and selection left exactly as the first rejection restored them.
            retry=[]
            def record_retry(remote,regs):
                retry.append(dict(pc=regs['r15'],r0=regs['r0'],r1=regs['r1']))
                return {}
            for fn,args in ((0x103ce96e,[0x256]),(0x1046109a,[])):
                s.input(fn,args,observe=(action,read_link,0x10465990,0x1051d0d4),capture=record_retry)
            selections=[int(hit['r1'],16) for hit in retry if int(hit['pc'],16)==0x10465990
                        and int(hit['r0'],16)==prop]
            after=dict(selected=hex(call(0x10465984,[prop])),page=hex(call(0x1046109a)),armed=word(state))
            evidence['second_press']=dict(selections=[hex(key) for key in selections],after=after)
            dest.write_text(json.dumps(evidence,indent=2))
            if (not all(any(int(hit['pc'],16)==pc for hit in retry) for pc in (action,read_link,0x1051d0d4))
                    or movie_id not in selections or selections[-1]!=photo_id
                    or after!=dict(selected=hex(photo_id),page=editor['page'],armed=0)):
                raise RuntimeError('The restored Retouch row could not reopen the same capture without a reboot')
        return evidence
    # GuiWcEv1 can clear between the diagnostic call and the queued OK event.
    # Hold only the callback's busy reply constant during this simulated press.
    callback_slot = 0xc1821ba4
    held_busy = 0x102aae36
    original = s.remote.memory(callback_slot,4)
    if (int.from_bytes(original,'little') != 0x10565247 or
            s.remote.memory(held_busy,4) != bytes.fromhex('01207047')):
        raise ValueError('Unexpected playback callback or simulated busy reply')
    points = (action,held_busy,0x1051d0d4,0x1051d2bc,0x1045f732)
    assert s.remote.command(f'M{callback_slot:x},4:'+struct.pack('<I',held_busy|1).hex()) == 'OK'
    try:
        dispatch = s.input(0x103ce96e,[0x256],observe=points)
        after = s.input(0x1046109a,[],observe=points)
        s.run_for(1)
    finally:
        assert s.remote.command(f'M{callback_slot:x},4:'+original.hex()) == 'OK'
    events = dispatch['observations']+after['observations']
    evidence = dict(association='simulated capture', simulated_busy_reply=1,
                    movie=hex(movie_id), photo=hex(photo_id),
                    events=[dict(pc=h['pc'],r0=h['registers']['r0'],r1=h['registers']['r1']) for h in events],
                    selected_after=hex(call(0x10465984,[prop])), page_after=hex(call(0x1046109a)), arm_after=word(state))
    (s.out/'editor-retry.json').write_text(json.dumps(evidence,indent=2),encoding='utf-8')
    s.frame('03-after-edit')
    if (not any(int(h['pc'],16)==action for h in events) or
        not any(int(h['pc'],16)==held_busy for h in events)):
        raise RuntimeError('The Retouch action did not consult the playback busy callback')
    if (evidence['selected_after'],evidence['page_after'],evidence['arm_after']) != (hex(photo_id),editor['page'],0):
        raise RuntimeError('Retouch did not return to the original photo after the stock playback rejection')


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--qemu-root', type=Path, required=True)
    p.add_argument('--output-dir', type=Path, required=True)
    p.add_argument('--image', type=Path)
    p.add_argument('--report', type=Path)
    p.add_argument('--observe-card-loader', action='store_true',
                   help='Mount the SD image and observe the resident loader and its own on-card log')
    p.add_argument('--live-menu', action='store_true', help='Exercise the Live trial menu instead of the update row')
    p.add_argument('--photo-editor', action='store_true', help='Open the original picture Retouch page and focus the Live row')
    p.add_argument('--editor-exit-inputs', action='store_true', help='Deliver the two body exit controls with a pending edit')
    p.add_argument('--photo-button-fixture', type=Path, help='Exercise the QEMU-only red-button worker with physical switch samples')
    p.add_argument('--editor-retry-movie', help='Verify a rejected Retouch edit using an indexed MP4 on the simulated card')
    p.add_argument('--editor-from-card', action='store_true', help='Use the capture record on the SD snapshot with no in-memory history')
    p.add_argument('--editor-packed-format', type=int, choices=(0,1,2,256,257,258), help='Expected capture format including the layout bit for cold-card verification (default 258)')
    p.add_argument('--card-writer-reference', type=Path, help='Compare guest FAT exports with a decoded dual-format worker.json capture')
    p.add_argument('--publication-reference', type=Path, help='Resume a modeled capture before the JPEG write and check automatic guest card publication')
    p.add_argument('--photo-record-probe', action='store_true', help='Exercise the stock live-view transition without changing the mode in RAM')
    p.add_argument('--remote-control', action='store_true', help='Test the stock ChangeCameraMode operation and restore body control in the simulated session')
    p.add_argument('--playback-key-probe', action='store_true',
                   help='Trace a physical playback press on stock or with repeated Live shooting enabled')
    p.add_argument('--playback-file', help='After the key probe, try a stock read of the specified DCIM JPEG on the simulated card')
    p.add_argument('--playback-reference', type=Path, help='Compare the full stock file read with this local JPEG')
    p.add_argument('--inspect-stock-photo', action='store_true',
                   help='Select an indexed JPEG from stock Retouch and capture the result; optionally run the physical key test first')
    p.add_argument('--inspect-jpeg-input', type=Path, help='Compare the stopped stock JPEG input to this local DCF photo')
    p.add_argument('--inspect-jpeg-planes', action='store_true',
                   help='Also compare the guest Y/Cb/Cr output at the decoder completion interrupt')
    p.add_argument('--playback-screen-reference', type=Path, help='Compare the visible stock LCD photo with this JPEG')
    p.add_argument('--playback-cover-frame', type=int, help='Check the LCD cover against this one-based frame of --avc-input-reference')
    p.add_argument('--playback-neighbor', nargs=2, metavar=('CARD_PATH', 'LOCAL_JPEG'),
                   help='Check the next indexed photo and return to the first with stock playback keys')
    p.add_argument('--check-playback-i-menu', action='store_true',
                   help="Index with the stock card worker and open the displayed photo's i menu")
    p.add_argument('--open-playback-retouch', action='store_true',
                   help='Also press OK on Retouch and require its submenu for the same photo')
    p.add_argument('--editor-movie-screen-reference',type=Path,
                   help='Compare the linked movie preview on the LCD to its independently decoded first frame')
    p.add_argument('--start-editor-movie', action='store_true',
                   help='Press OK on the verified linked preview and require the stock playback page')
    p.add_argument('--inspect-player-movie',help='Observe the indexed movie in stock playback, or open it through the Live row with --photo-editor and a modeled capture association')
    p.add_argument('--avc-input-reference', type=Path,
                   help='Open the indexed short film and compare two pictures decoded from guest RAM with the local MP4')
    p.add_argument('--check-avc-output', action='store_true',
                   help='Read decoded 1080p pictures from the registered output buffers and compare them with the movie')
    p.add_argument('--check-avc-ready', action='store_true',
                   help='Also verify delivery of every decoded picture to the original playback callback')
    p.add_argument('--check-avc-batch', action='store_true',
                   help='Verify the first batch stored by the stock player against decoded picture buffers')
    p.add_argument('--check-movie-scale', action='store_true',
                   help='Compare the 720x400 scaled video picture in guest RAM with the original movie')
    p.add_argument('--check-movie-screen', action='store_true',
                   help='Compare the visible video on the composited 720x480 panel with the original movie')
    p.add_argument('--check-movie-clock', action='store_true',
                   help='Verify that native timer notifications release the movie player startup wait')
    p.add_argument('--check-movie-advance', action='store_true',
                   help='Require two distinct, ordered reference pictures on the movie panel')
    p.add_argument('--check-movie-pause', action='store_true',
                   help='Press Pause immediately after Play and compare the held LCD image with the reported source frame')
    p.add_argument('--check-movie-step', action='store_true',
                   help='Pause and verify that Right and Left each display the adjacent source frame')
    p.add_argument('--check-movie-save-input', action='store_true',
                   help='Verify the full-resolution frame accepted for JPEG encoding from Edit > Save current frame')
    p.add_argument('--check-movie-save-preview', action='store_true',
                   help='Verify both full-size image transfers and the 640x360 JPEG preview from the selected frame')
    p.add_argument('--check-movie-save-thumbnail', action='store_true',
                   help='Also verify the 160x120 letterboxed thumbnail of the selected cover')
    p.add_argument('--check-movie-save-jpeg', action='store_true',
                   help='Decode the full-size JPEG from camera memory and compare it with the selected movie frame')
    p.add_argument('--finish-movie-save', action='store_true',
                   help='Verify the selected JPEG and allow the original Save current frame key to finish')
    p.add_argument('--check-movie-codec-boot', action='store_true',
                   help='Model the audio processor boot response and verify that C1.20 accepted it')
    p.add_argument('--check-movie-audio-output', action='store_true',
                   help='Compare the first two native PCM groups with independently decoded card audio')
    p.add_argument('--check-movie-buffer-fill', action='store_true',
                   help='Check a native fixed-source buffer fill and its bounds before the playback clock test')
    p.add_argument('--check-movie-audio-input', nargs='?', const=3, type=int, choices=(2, 3),
                   metavar='GROUPS', help='Verify 2 or 3 consecutive native AAC transfers (default 3 when enabled)')
    p.add_argument('--playback-from-liveview', action='store_true',
                   help='Start the stock playback test from the emulator shooting UI fixture instead of My Menu')
    p.add_argument('--prepare-playback-card','--mount-card', action='store_true',
                   help='Run the stock card initialization on the SD snapshot before opening a menu')
    p.add_argument('--index-playback-card', action='store_true',
                   help='Send a simulated insertion notification to the stock album service and require the JPEG to resolve by number')
    p.add_argument('--settings-fixture', type=Path, help='Exercise Live preference keys using the settings SD model in this guest')
    p.add_argument('--video-start', action='store_true', help='Probe the stock video start command after arming')
    p.add_argument('--stock-video-start', action='store_true', help='Test the same start command on stock firmware')
    p.add_argument('--assisted-capture-start', action='store_true',
                   help='Require native StartLV acknowledgement and recorder mode 2 before requesting stock recording')
    p.add_argument('--capture-data-init', action='store_true',
                   help='In a separate assisted trial, exercise two original startup handlers before StartLV and refresh the recorder snapshot')
    p.add_argument('--movie-control', action='store_true', help='Select the original movie input controller in the video probe')
    p.add_argument('--movie-property', action='store_true', help='Request 0x188c=1 through the stock property service and record readback')
    p.add_argument('--sd-image', type=Path, help='Attach a local SD image through the simulator snapshot layer and trace card accesses')
    p.add_argument('--language', choices=('en', 'zh-Hans', 'zh-Hant'), default='zh-Hans')
    p.add_argument('--update-y', type=int, help='screen row of the update action on the firmware page')
    p.add_argument('--expect-page', type=lambda x: int(x, 0), help='firmware page address of the stock run')
    a = p.parse_args(argv)
    if a.editor_exit_inputs and not a.photo_editor:
        p.error('--editor-exit-inputs requires --photo-editor')
    if a.inspect_player_movie and (a.editor_retry_movie or a.editor_exit_inputs):
        p.error('Run the player observation separately from editor retry and exit tests')
    if a.inspect_player_movie and (not a.index_playback_card or not re.fullmatch(
            r'A:\\DCIM\\[0-9]{3}[A-Z0-9_]{5}\\[A-Z0-9_]{4}[0-9]{4}\.(MP4|MOV)',a.inspect_player_movie)):
        p.error('--inspect-player-movie requires --index-playback-card and a DCF movie path')
    if a.editor_from_card and not a.editor_retry_movie:
        p.error('--editor-from-card needs the expected --editor-retry-movie path')
    if a.editor_packed_format is not None and not a.editor_from_card:
        p.error('--editor-packed-format requires --editor-from-card')
    if a.card_writer_reference and (not a.editor_from_card or not a.card_writer_reference.is_file()):
        p.error('--card-writer-reference requires --editor-from-card and a worker.json file')
    if a.publication_reference and (not a.publication_reference.is_file() or not a.image or not a.index_playback_card):
        p.error('--publication-reference requires a capture report, trial image and indexed card')
    if a.photo_button_fixture and (not a.image or not a.report or a.live_menu or a.photo_editor or a.stock_video_start or a.photo_record_probe):
        p.error('--photo-button-fixture requires a standalone trial image and report')
    if a.capture_data_init and not a.assisted_capture_start:
        p.error('--capture-data-init requires --assisted-capture-start')
    if a.assisted_capture_start and not (a.index_playback_card and
            ((a.stock_video_start and a.movie_control) or a.photo_button_fixture)):
        p.error('--assisted-capture-start requires an indexed card and a stock movie or photo button experiment')
    if a.playback_from_liveview and not (a.inspect_stock_photo or a.playback_key_probe):
        p.error('--playback-from-liveview requires a playback test')
    if a.inspect_jpeg_input and (not a.inspect_stock_photo or a.image or not a.inspect_jpeg_input.is_file()):
        p.error('--inspect-jpeg-input requires a local JPEG reference and a stock photo inspection')
    if a.inspect_jpeg_planes and not a.inspect_jpeg_input:
        p.error('--inspect-jpeg-planes requires --inspect-jpeg-input')
    if a.playback_screen_reference and (not a.inspect_stock_photo or a.inspect_jpeg_input
                                        or not a.playback_screen_reference.is_file()):
        p.error('--playback-screen-reference requires an uninterrupted stock photo inspection and a local JPEG')
    if a.playback_neighbor and (not a.playback_screen_reference or a.playback_key_probe or
                                not Path(a.playback_neighbor[1]).is_file()):
        p.error('--playback-neighbor requires a standalone screen comparison and a second local JPEG')
    editor_from_preview = a.photo_editor and a.open_playback_retouch
    if a.finish_movie_save:
        a.check_movie_save_jpeg = True
    if a.check_movie_save_jpeg:
        a.check_movie_save_thumbnail = True
    if a.check_movie_save_thumbnail:
        a.check_movie_save_preview = True
    if a.check_movie_save_preview:
        a.check_movie_save_input = True
    if a.check_movie_step or a.check_movie_save_input:
        a.check_movie_pause = True
    if a.check_movie_save_input and (a.editor_exit_inputs or a.start_editor_movie):
        p.error('The JPEG input check ends at submission and cannot be followed by another player action')
    if a.check_movie_pause:
        if not a.avc_input_reference:
            p.error('--check-movie-pause needs --avc-input-reference')
        if any((a.check_avc_output, a.check_avc_ready, a.check_avc_batch, a.check_movie_scale,
                a.check_movie_screen, a.check_movie_clock, a.check_movie_advance, a.check_movie_codec_boot,
                a.check_movie_audio_output, a.check_movie_buffer_fill, a.check_movie_audio_input)):
            p.error('Run the immediate pause test separately from checks that let playback continue')
    if a.check_movie_audio_output:
        a.check_movie_codec_boot = True
    if a.check_movie_buffer_fill or a.check_movie_audio_input or a.check_movie_codec_boot or a.check_movie_advance:
        a.check_movie_clock = True
    if a.check_movie_screen or a.check_movie_clock:
        a.check_movie_scale = True
    if a.check_movie_scale:
        a.check_avc_batch = True
    if a.check_avc_ready or a.check_avc_batch:
        a.check_avc_output = True
    if a.check_avc_output and not a.avc_input_reference:
        p.error('--check-avc-output requires --avc-input-reference')
    if a.playback_cover_frame is not None and not (a.playback_cover_frame > 0 and editor_from_preview
                                                  and a.avc_input_reference and a.playback_screen_reference):
        p.error('--playback-cover-frame needs a positive frame number and both photo and movie references in the editor test')
    if a.avc_input_reference and not (a.avc_input_reference.is_file() and (
            (a.inspect_player_movie and not a.photo_editor)
            or (editor_from_preview and a.editor_movie_screen_reference and not a.start_editor_movie))):
        p.error('--avc-input-reference needs a local movie and either standalone --inspect-player-movie or a verified editor preview')
    if a.editor_movie_screen_reference and not (editor_from_preview and a.editor_from_card
                                               and a.editor_movie_screen_reference.is_file()):
        p.error('--editor-movie-screen-reference needs a local reference and the on-card editor from photo preview')
    if a.start_editor_movie and not a.editor_movie_screen_reference:
        p.error('--start-editor-movie needs --editor-movie-screen-reference')
    if a.check_playback_i_menu and (not a.playback_screen_reference or a.playback_key_probe
                                    or (a.inspect_player_movie and not editor_from_preview)):
        p.error('--check-playback-i-menu requires a standalone stock photo screen comparison')
    if a.open_playback_retouch and not a.check_playback_i_menu:
        p.error('--open-playback-retouch requires --check-playback-i-menu')
    if a.inspect_stock_photo and (not a.index_playback_card or not a.playback_file
                                  or (a.image and not editor_from_preview) or a.stock_video_start
                                  or (a.photo_record_probe and not a.playback_key_probe)):
        p.error('--inspect-stock-photo requires a standalone indexed stock JPEG or a stock playback key test')
    if a.editor_retry_movie and (not a.index_playback_card or not a.photo_editor or
                                 not re.fullmatch(r'A:\\DCIM\\[0-9]{3}[A-Z0-9_]{5}\\[A-Z0-9_]{4}[0-9]{4}\.MP4', a.editor_retry_movie)):
        p.error('--editor-retry-movie requires an indexed DCF MP4 path, --photo-editor and --index-playback-card')
    if a.playback_reference and (not a.playback_file or not a.playback_reference.is_file()):
        p.error('--playback-reference requires a readable local file and --playback-file')
    if a.prepare_playback_card and not a.sd_image:
        p.error('--mount-card requires --sd-image')
    if a.index_playback_card and not (a.prepare_playback_card and (a.playback_file or a.avc_input_reference)):
        p.error('--index-playback-card requires --mount-card with a photo or decoder input to inspect')
    if a.playback_file and (not a.sd_image or not (a.playback_key_probe or a.inspect_stock_photo or a.stock_video_start or a.editor_retry_movie or a.photo_button_fixture or a.publication_reference or a.inspect_player_movie) or
                            not re.fullmatch(r'A:\\DCIM\\[0-9]{3}[A-Z0-9_]{5}\\[A-Z0-9_]{4}[0-9]{4}\.JPG', a.playback_file)):
        p.error('--playback-file requires a DCF JPEG path, --sd-image, and a playback, editor retry or stock video start probe')
    if a.stock_video_start and a.playback_key_probe:
        p.error('Use separate runs for the stock video start and playback key probes')
    if a.playback_key_probe and (a.live_menu or a.photo_editor or a.photo_button_fixture or
                                 (a.photo_record_probe and (a.image or not a.remote_control))):
        p.error('Use a standalone playback test or the stock remote recording comparison')
    if a.remote_control and (not a.photo_record_probe or a.image):
        p.error('--remote-control requires a stock --photo-record-probe')
    if a.stock_video_start and (a.image or a.live_menu):
        p.error('--stock-video-start requires unmodified stock firmware')
    if a.movie_control and not (a.stock_video_start or a.video_start):
        p.error('--movie-control requires a video start probe')
    if a.movie_property and not a.movie_control:
        p.error('--movie-property requires --movie-control')
    if a.video_start and not a.live_menu:
        p.error('--video-start requires --live-menu')
    if a.settings_fixture and (not a.live_menu or a.video_start or a.sd_image):
        p.error('--settings-fixture requires the standalone Live menu check')
    if bool(a.image) != bool(a.report) or ((a.live_menu or a.photo_editor) and not a.image):
        p.error('The trial requires both --image and --report')
    if a.observe_card_loader and not (a.image and a.sd_image and a.prepare_playback_card):
        p.error('--observe-card-loader needs --image, --report, --sd-image and --mount-card')
    sys.path.insert(0, str(a.qemu_root.resolve() / 'tools'))
    from display_session import Session

    device_options = None
    if a.avc_input_reference or a.playback_screen_reference:
        device_options = {k: '1' for k in ('Z30_PLAYBACK_SCALE_TEST', 'Z30_ISP_BOUNDARY_TEST',
                          'Z30_JPEG_TRANSFER_ROWS_TEST', 'Z30_LCD_SCANOUT_TEST')}
        if a.avc_input_reference:
            device_options['Z30_AVC_PLAYBACK_TEST'] = '1'
        if a.check_avc_output or a.check_movie_pause:
            device_options['Z30_AVC_OUTPUT_TEST'] = '1'
        if a.check_avc_ready or a.check_avc_batch or a.check_movie_pause:
            device_options['Z30_AVC_NOTIFY_TEST'] = '1'
        if a.check_avc_batch or a.check_movie_pause:
            device_options['Z30_AVC_COMMAND_TEST'] = '1'
        if a.check_movie_clock or a.check_movie_pause:
            device_options['Z30_MOVIE_CLOCK_TEST'] = '1'
        if a.check_movie_codec_boot or a.check_movie_pause:
            device_options['Z30_MOVIE_CODEC_TEST'] = '1'
        if a.check_movie_audio_output or a.check_movie_pause:
            device_options['Z30_MOVIE_AUDIO_TEST'] = '1'
        if a.check_movie_advance:
            device_options['Z30_MOVIE_ADVANCE_TEST'] = '1'
    if a.assisted_capture_start:
        # The no-lens sensor peer and timing inputs from the emulator's capture_start.py.
        device_options = {name: '1' for name in (
            'Z30_LCD_SCANOUT_TEST', 'Z30_EXMCU_TEST_DEVICE', 'Z30_EXMCU_NO_LENS',
            'Z30_EXMCU_IMAGE_CONTROL_TEST', 'Z30_EXMCU_CAPTURE_SYNC_TEST',
            'Z30_SERIAL_IDLE_TEST', 'Z30_SERIAL_SILENT_SAMPLE_TEST', 'Z30_TG_TEST_PULSE',
            'Z30_TG_PERIODIC_TEST', 'Z30_TG_PAIRED_TEST', 'Z30_ISP_BOUNDARY_TEST')}
        device_options['Z30_PREVIEW_PATTERN'] = '0'
    s = Session(str(a.output_dir.resolve()), sd_image=a.sd_image, sd_trace=bool(a.sd_image),
                device_env=device_options)
    def write(address, data):
        for off in range(0, len(data), 1024):
            v = data[off:off + 1024]
            assert s.remote.command(f'M{address + off:x},{len(v):x}:' + v.hex()) == 'OK'
    def half(address): return int.from_bytes(s.remote.memory(address, 2), 'little')
    def active(): return int(s.input(0x1046109a, [])['registers']['r0'], 16)
    def key(event):
        s.input(0x103ce96e, [event], seconds=45); s.run_for(.7)
    def touch(x, y):
        for contact in (1, 0):
            packet = bytearray(60); struct.pack_into('<I', packet, 0, 1)
            packet[8], packet[9] = contact, 1; struct.pack_into('<2H', packet, 0x12, x, y)
            s.input(0x103ce7e6, [('scratch', 0)], payload=packet); s.run_for(.5)
    try:
        if a.image:
            report = json.loads(a.report.read_text(encoding='utf-8'))
            image = a.image.read_bytes()
            if hashlib.sha256(image).hexdigest() != report['sha256']:
                raise ValueError('Image does not match report')
            scatter = []
            for e in report['edits']:
                address = 0x10020000 + int(e['offset'], 16)
                old, new = bytes.fromhex(e['expected_hex']), bytes.fromhex(e['replacement_hex'])
                assert s.remote.memory(address, len(old)) == old
                write(address, new)
                if 0x11f81c94 <= address and address + len(old) <= 0x12079eec:
                    scatter.append((0xc1800000 + address - 0x11f81c94, new))
            size = (a.qemu_root / '.local/firmware/eg2090_0120a0.bi').stat().st_size
            write(0x10020000 + size - 2, image[size - 2:])
            if a.observe_card_loader:
                loader = report['features']['card_loader']
                stub = int(loader['functions']['stub'], 16)
                if s.remote.memory(stub, 32) != image[stub-0x10020000:stub-0x10020000+32]:
                    raise RuntimeError('The emulator does not map the resident loader code')
        s.input(0x102355ee, [0xc182e688, 1]); s.run_for(2)
        if a.image:
            for address, new in scatter:
                write(address, new)
        settings_fixture = mount_preference_fixture(s,report,a.settings_fixture,write) if a.settings_fixture else None
        lang, font = {'en': (3, 1), 'zh-Hans': (26, 8), 'zh-Hant': (27, 9)}[a.language]
        s.input(0x10465990, [0x1400, lang]); s.input(0x10452cc0, [font])
        if a.prepare_playback_card:
            volume = prepare_playback_card(s)
            if a.index_playback_card:
                # C 1.20 volume zero, refresh the catalog and inspect DCIM.
                # The stock service receives no filenames or prebuilt index.
                if a.check_playback_i_menu or a.avc_input_reference:
                    # The card worker owns the volume lock. Calling its indexing
                    # routine directly leaves the upload-list query in the i menu waiting.
                    s.input(0x1026f476, [1])
                    s.run_for(3)
                    volume['album_notification_route'] = 'stock-card-worker'
                else:
                    insert = s.input(0x103615cc, [('scratch', 0)], payload=struct.pack('<4I',0,1,1,0),
                                     seconds=90)
                    volume['album_notification_result'] = insert['registers']['r0']
            (s.out/'card-volume.json').write_text(json.dumps(volume,indent=2),encoding='utf-8')
        if a.observe_card_loader:
            observe_card_loader(s, loader, image, size, report['resident_id'], volume)
            return
        def verify_card_file():
            file_result = read_playback_file(s, a.playback_file, a.playback_reference)
            (s.out/'card-file.json').write_text(json.dumps(file_result,indent=2),encoding='utf-8')
            if a.playback_reference and (not file_result.get('matches_reference') or
                                         int(file_result['close_result'],16) != 0):
                raise RuntimeError('Stock filesystem could not read and close the expected JPEG')
            if a.index_playback_card:
                notification = volume.get('album_notification_result')
                if ((notification is not None and int(notification, 16) != 0x04370080)
                        or not file_result['dcf_path_matches']):
                    raise RuntimeError('Stock album could not index and resolve the expected JPEG')
            return file_result
        if a.inspect_player_movie and not a.photo_editor:
            if a.playback_file:
                verify_card_file()
            movie = indexed_movie(s, a.inspect_player_movie)
            inspect_stock_photo(s, movie, 'movie')
            if a.avc_input_reference:
                from verify_avc_playback_input import inspect_avc_input
                if active() != 0xc183f494 or int(s.input(0x10465984, [0x3d10])['registers']['r0'], 16) != movie:
                    raise ValueError('The stock player did not select the requested short film')
                inspect_avc_input(s, a.avc_input_reference, check_output=a.check_avc_output,
                                  check_ready=a.check_avc_ready, check_batch=a.check_avc_batch,
                                  check_scale=a.check_movie_scale, check_screen=a.check_movie_screen,
                                  check_clock=a.check_movie_clock, check_fill=a.check_movie_buffer_fill,
                                  check_audio=a.check_movie_audio_input, check_advance=a.check_movie_advance,
                                  check_codec_boot=a.check_movie_codec_boot, check_pcm=a.check_movie_audio_output,
                                  check_pause=a.check_movie_pause, check_step=a.check_movie_step,
                                  check_save_input=a.check_movie_save_input, check_save_preview=a.check_movie_save_preview,
                                  check_save_thumbnail=a.check_movie_save_thumbnail, check_save_jpeg=a.check_movie_save_jpeg,
                                  finish_save=a.finish_movie_save)
            return
        if a.publication_reference:
            from qemu_live_card import verify_publication,verify_menu_change
            verify_card_file()
            capture=verify_publication(s,report,a.playback_file,a.publication_reference,write)
            if report['features']['live_capture_trial']['version']>=26:
                verify_menu_change(s,report,capture,key)
            return
        if a.photo_button_fixture:
            from live_button_probe import exercise
            if a.playback_file:
                verify_card_file()
            exercise(s, report, json.loads(a.photo_button_fixture.read_text()), write,
                     a.assisted_capture_start, a.capture_data_init)
            return
        if a.playback_from_liveview:
            # Use the same initialized card and index as the menu baseline
            # before switching UI. The shooting fixture also touches card state.
            if a.index_playback_card:
                verify_card_file()
            from liveview_session import start
            start(s)
            s.audit.append(dict(kind='playback startup', source='emulator shooting UI fixture'))
            s.write_audit()
        if a.inspect_stock_photo and not a.playback_key_probe:
            photo = verify_card_file()
            inspect_stock_photo(s, int(photo['photo_id'], 16), jpeg_reference=a.inspect_jpeg_input,
                                inspect_planes=a.inspect_jpeg_planes, screen_reference=a.playback_screen_reference)
            if a.playback_cover_frame is not None:
                compare_cover_to_movie_frame(s.out, a.avc_input_reference, a.playback_cover_frame)
            if a.playback_neighbor:
                check_playback_navigation(s, int(photo['photo_id'], 16), a.playback_screen_reference,
                                          a.playback_neighbor[0], Path(a.playback_neighbor[1]))
            if a.check_playback_i_menu:
                check_playback_i_menu(s, int(photo['photo_id'], 16), open_retouch=a.open_playback_retouch)
            if not editor_from_preview:
                return
        if a.stock_video_start and a.playback_file:
            verify_card_file()
            if a.assisted_capture_start:
                probe_assisted_record(s, a.movie_control, a.movie_property, a.capture_data_init)
                return
        def playback_press():
            # Supply only the input sample. The factory scanner computes the
            # edges, copies the previous sample and calls its registered consumer.
            if s.remote.memory(0x1072e9a0,12) != b'ID_SW1_PLAY\0':
                raise ValueError('Unexpected playback switch definition')
            def word(addr):
                return int.from_bytes(s.remote.memory(addr,4),'little')
            mask = word(0x1072e9a0+36)
            sample = word(0x101e36f0)-0x74-0x3c+4
            callback = word(word(0x101e36f4)) & ~1
            current = word(sample)
            if mask != 2 or current & mask:
                raise ValueError('Expected a released playback button')
            def selected_photo():
                return s.input(0x10465984, [0x3d10])['registers']['r0']
            state = None
            if a.image:
                if not report['features']['live_capture_trial'].get('red_button'):
                    raise ValueError('The playback comparison needs a photo-mode red-button image')
                f = report['features']['shutter_sound']['functions']
                def live_call(name,args=()):
                    return int(s.input(int(f[name],16)&~1,list(args))['registers']['r0'],16)
                if not live_call('ensure'):
                    raise RuntimeError('Could not initialize the Live menu state')
                state = live_call('live_state')
                if not state:
                    raise RuntimeError('Missing Live shooting state')
                live_call('live_arm',(state,2))
                if word(state)!=2 or word(state+12):
                    raise RuntimeError('Live shooting did not reach its idle, enabled state')
            receiver = 0x1005dcb0
            def capture(remote, regs):
                if int(regs['r15'],16)!=receiver:
                    return {}
                event = int(regs['r1'],16)
                return dict(words=list(struct.unpack('<5I',remote.memory(event+24,20))))
            data = dict(callback=hex(callback), page_before=hex(active()), selected_before=selected_photo(), edges=[],
                        media_playback='unverified')
            s.frame('playback-key-before')
            for pressed in (True,False):
                value = current | mask if pressed else current
                write(sample,struct.pack('<I',value))
                reply = s.input(0x101e35d4,[1],observe=(callback,receiver),capture=capture)
                if not reply['completed']:
                    raise RuntimeError('Playback switch scan did not return')
                hits = reply['observations']
                expected = [mask,0,mask,mask,0] if pressed else [0,mask,mask,0,mask]
                sample_seen = any([v & mask for v in h.get('words',[])]==expected for h in hits)
                routed = any(int(h['pc'],16)==callback for h in hits)
                data['edges'].append(dict(pressed=pressed,observations=[
                    dict(pc=hit['pc'], words=hit.get('words'),recipient=hit['registers']['r2'])
                    for hit in hits], sample_seen=sample_seen, routed=routed))
                s.run_for(.5)
            data['page_after'] = hex(active())
            data['selected_after'] = selected_photo()
            if state:
                data.update(live_mode_after=word(state),capture_active_after=word(state+12))
                if (word(state),word(state+12))!=(2,0):
                    raise RuntimeError('Playback changed Live mode or started a capture')
            s.frame('playback-key-result')
            (s.out/'playback-key.json').write_text(json.dumps(data,indent=2),encoding='utf-8')
            if not all(edge['sample_seen'] and edge['routed'] for edge in data['edges']):
                raise RuntimeError('Playback switch edges did not reach the registered callback')
            if a.playback_file:
                photo = verify_card_file()
                if a.inspect_stock_photo:
                    inspect_stock_photo(s, int(photo['photo_id'], 16), jpeg_reference=a.inspect_jpeg_input,
                                        inspect_planes=a.inspect_jpeg_planes, screen_reference=a.playback_screen_reference)
        if a.playback_key_probe and not a.photo_record_probe:
            playback_press()
            return
        if a.photo_record_probe:
            def mode():
                return s.remote.memory(0xc18a6fea, 1)[0]
            def call(address, args=()):
                return int(s.input(address, list(args))['registers']['r0'],16)
            def select(value):
                return int(s.input(0x10351e06, [('scratch',0)], payload=bytes([value]))['registers']['r0'],16)
            # Stock PTP property 0xd1a6. Check the actual descriptor's
            # GetSet bit before attempting to use its value setter.
            descriptor = s.remote.memory(0x115d62e8,28)
            if struct.unpack('<7I',descriptor) != (0xd1a6,0x10351d67,0x10351d53,
                    0x10351e49,0x10351d79,0x10351dbd,0x10351e07):
                raise ValueError('Unexpected Live View selector descriptor')
            before = mode()
            selector = call(0x10351876)
            writable = call(0x1035210c)
            record = dict(initial_mode=before, direct_return=hex(call(0x1020a56a,[0x10593bf5])),
                          selector_before=selector, selector_writable=writable)
            body_control = call(0x10348b18)
            try:
                if a.remote_control and body_control == 0:
                    record['remote_request'] = stock_mode_command(s, 0x90c2,1)
                    record['remote_active'] = call(0x10348b18)
                    writable = call(0x1035210c)
                    record['selector_writable_after_request'] = writable
                if writable and selector == 0:
                    record['set_video_selector'] = hex(select(1))
                record['selector_readback'] = call(0x10351876)
                if a.playback_key_probe and record['selector_readback'] == 1:
                    record['application_request'] = stock_mode_command(s, 0x9435,1)
                result = s.input(0x1034be1a, [], observe=(0x10209b42, 0x10209808, 0x1020befe), seconds=45)
                record.update(transition_return=result['registers']['r0'], after_mode=mode(),
                              transition_observations=result['observations'])
                if mode() == 2:
                    record['record_return'] = hex(call(0x1020a56a,[0x10593bf5]))
                    if int(record['record_return'],16) == 0:
                        record['stop_return'] = hex(call(0x1020a5d6))
                    record['exit_return'] = hex(call(0x1034be8c))
                    record['restored_mode'] = mode()
            finally:
                if 'application_request' in record:
                    record['application_release'] = stock_mode_command(s, 0x9435,0)
                if 'set_video_selector' in record:
                    record['restore_selector'] = hex(select(selector))
                    record['selector_restored'] = call(0x10351876) == selector
                if a.remote_control and body_control == 0 and call(0x10348b18):
                    record['release_remote'] = stock_mode_command(s, 0x90c2,0)
                    record['remote_mode_flag_cleared'] = call(0x10348b18) == 0
            (s.out/'photo-record.json').write_text(json.dumps(record, indent=2), encoding='utf-8')
            if a.playback_key_probe:
                playback_press()
            print('Observed recorder modes', before, record['after_mode'], 'and stock transition result', record['transition_return'])
            return
        if a.photo_editor:
            editor = report['features']['live_capture_trial']['photo_editor']
            if not editor_from_preview:
                s.input(0x1045f732, [3, 49]); s.run_for(1)
            page = active()
            if page != int(editor['page'], 16):
                raise ValueError(f'Picture Retouch did not open: {page:#x}')
            s.frame('01-retouch')
            for _ in range(editor['row']+2):
                if half(page+22) + half(page+24) == editor['row']:
                    break
                key(0x254)
            else:
                raise ValueError('Live cover did not receive focus')
            if editor_from_preview:
                selected = s.input(0x10465984, [0x3d10])['registers']['r0']
                if int(selected,16) != int(photo['photo_id'],16):
                    raise ValueError('Focusing the Live row lost the previewed photo')
                (s.out/'live-row-from-preview.json').write_text(json.dumps(dict(
                    photo=selected, page=hex(page), focused_row=editor['row'])),encoding='utf-8')
            s.frame('02-live-cover')
            if a.editor_retry_movie or a.inspect_player_movie:
                photo = verify_card_file()
                edit_result=verify_editor_retry(s,report,int(photo['photo_id'],16),a.editor_retry_movie or a.inspect_player_movie,
                                    from_card=a.editor_from_card,writer_reference=a.card_writer_reference,
                                    expected_format=258 if a.editor_packed_format is None else a.editor_packed_format,
                                    observe_player=bool(a.inspect_player_movie),from_preview=editor_from_preview)
                if a.editor_movie_screen_reference:
                    if edit_result['movie_display_allowed'] is not True or edit_result['selected_after']!=edit_result['expected_movie']:
                        raise ValueError('Editor did not select a displayable linked movie')
                    s.run_for(2)
                    selected=int(s.input(0x10465984,[0x3d10])['registers']['r0'],16)
                    if active()!=0xc183f494 or selected!=int(edit_result['expected_movie'],16):
                        raise ValueError('The full-screen player lost the linked movie before scanout')
                    s.frame('linked-movie-preview')
                    comparison=compare_playback_screen(s.out/'linked-movie-preview.png',a.editor_movie_screen_reference,
                                                       movie_preview=True)
                    (s.out/'linked-movie-preview.json').write_text(json.dumps(comparison,indent=2),encoding='utf-8')
                    if a.avc_input_reference:
                        from verify_avc_playback_input import inspect_avc_input
                        inspect_avc_input(s, a.avc_input_reference, check_output=a.check_avc_output,
                                          check_ready=a.check_avc_ready, check_batch=a.check_avc_batch,
                                          check_scale=a.check_movie_scale, check_screen=a.check_movie_screen,
                                          check_clock=a.check_movie_clock, check_fill=a.check_movie_buffer_fill,
                                          check_audio=a.check_movie_audio_input, check_advance=a.check_movie_advance,
                                          check_codec_boot=a.check_movie_codec_boot, check_pcm=a.check_movie_audio_output,
                                          check_pause=a.check_movie_pause, check_step=a.check_movie_step,
                                          check_save_input=a.check_movie_save_input, check_save_preview=a.check_movie_save_preview,
                                          check_save_thumbnail=a.check_movie_save_thumbnail, check_save_jpeg=a.check_movie_save_jpeg,
                                          finish_save=a.finish_movie_save)
                    if a.start_editor_movie:
                        s.input(0x103ce96e, [0x25b])
                        s.run_for(0.35)
                        page = active()
                        movie_id = int(s.input(0x10465984, [0x3d10])['registers']['r0'], 16)
                        s.frame('linked-movie-playback')
                        playback = dict(page=hex(page), selected=hex(movie_id), expected=hex(selected))
                        (s.out / 'linked-movie-playback.json').write_text(
                            json.dumps(playback, indent=2), encoding='utf-8')
                        if page != 0xc183f830 or movie_id != selected:
                            raise ValueError('The stock playback page did not open for the linked movie')
            if a.editor_exit_inputs:
                if not report['features']['live_capture_trial'].get('cover_cancel_inputs'):
                    raise ValueError('This image does not implement cancellation via the body controls')
                from trace_live_body_shutter import trace_editor_exit
                trace_editor_exit(s,report,write,from_card=a.editor_from_card,
                                  rejected=a.editor_from_card and edit_result.get('movie_display_rejected',False))
            print('Focused Live cover on the picture Retouch page.')
            return
        s.input(0x1045f732, [2, 397]); s.run_for(1)
        assert active() == SETUP, hex(active())
        rows = half(int.from_bytes(s.remote.memory(SETUP + 40, 4), 'little') + 20)
        s.audit.append({'setup_rows': rows})
        s.frame('00-setup')
        if a.stock_video_start:
            probe_stock_start(s,a.movie_control,a.movie_property)
            return
        if a.live_menu:
            verify_live_menu(s, report, rows, active, key, touch, half, a.video_start, a.movie_control,
                             a.movie_property, settings_fixture)
            return
        for step in range(1, rows + 1):
            key(EVENT_UP)
            focus = half(SETUP + 24) + half(SETUP + 22)
            s.audit.append({'up': step, 'focused_row': focus})
            s.frame(f'01-up-{step}-row-{focus}')
            if focus == FIRMWARE_ROW:
                break
        assert focus == FIRMWARE_ROW, focus
        touch(250, 86 + half(SETUP + 22) * 52); s.run_for(1)
        page = active()
        assert page != SETUP, 'Firmware version did not open'
        if a.expect_page is not None:
            assert page == a.expect_page, (hex(page), hex(a.expect_page))
        s.frame('02-firmware-version')
        after = None
        if a.update_y is not None:
            touch(250, a.update_y); s.run_for(2)
            after = active()
            s.frame('03-update')
        s.audit.append({'firmware_page': hex(page), 'after_update_action': after and hex(after)})
        # The UI must still answer stock calls after starting the update action.
        s.input(0x10465984, [0x1400])
        s.write_audit()
        print(f'firmware page {page:#x} after {step} up; update page {after and hex(after)}; check the frames', flush=True)
    finally:
        s.close()


if __name__ == '__main__':
    main()
