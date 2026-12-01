"""Exercise the released Live card from a menu choice through automatic card publication."""
import argparse
import hashlib
import io
import json
import struct
import sys
from dataclasses import replace
from fractions import Fraction
from pathlib import Path, PureWindowsPath


def simulate(args):
    sys.path.insert(0, str(args.sd_checkout.resolve()/'src'))
    from z30_extensions import card, live_preferences
    from z30_extensions.build import build
    from z30_extensions.container import extract_eg
    from z30_extensions.features import live_capture as live, live_movie_worker as w
    from z30_extensions.features.card.ready_banner import VIEW_KIND, UI_SERVICE_PHASE, OVERLAY_BUSY
    from z30_extensions.features.card import loader as cl, ready_banner
    from native_runtime import Context, RAM, STACK, STOP
    from live_button_card import MOVIE, PHOTO, ShutterSensor, scan_body_key, compare_playback_key, verify_cover_edit, recorder_key
    from native_live_auto import CoverCardService
    from native_live_playback import PlaybackCard
    from simulate_live_capture import FRAME_SIZES, VirtualCamera
    from live_media_checks import check_android, media_fingerprint, verify_pair
    from live_photo_export import read_clip, match_camera_cover
    from unicorn import UC_HOOK_CODE
    from unicorn.arm_const import (UC_ARM_REG_R0, UC_ARM_REG_R1, UC_ARM_REG_R4, UC_ARM_REG_R5,
                                   UC_ARM_REG_R6, UC_ARM_REG_LR, UC_ARM_REG_PC, UC_ARM_REG_SP)
    # The preference store is provided by the SD branch, whose menu layout is different.
    sys.path.insert(0, str(args.sd_checkout.resolve()/'tools'))
    from verify_sound_settings import Fixture
    from live_settings_menu import LiveSettingsMenu
    sys.path.insert(0, str(args.sd_checkout.resolve()/'tests'))
    from test_card_loader import Camera, POOL
    stock = extract_eg(args.stock.read_bytes())
    resident = card.build_resident(stock)
    blob = args.patch.read_bytes()
    package = card.parse(blob)
    rebuilt, _ = card.build_card(stock, 'live-photo', resident, build_tag=args.build_tag)
    if card.pack(rebuilt) != blob:
        raise ValueError('Firmware source and build tag do not reproduce this card')
    base = POOL+card.ALIGN
    _, report = build(stock, 'live-photo', card=True, tail_base=base, resident=resident.symbols,
                      resident_id=resident.identity, build_tag=args.build_tag)
    loader_functions = {k:int(v,16) for k,v in resident.report['features']['card_loader']['functions'].items()}
    boots = []

    def fresh_menu(settings):
        guest = Fixture(stock,resident.image,report,settings,initialize=False)
        # Keep camera state separate from the simulated filesystem's descriptors.
        guest.alloc = 0x53000000
        guest.map(guest.alloc,0x100000)
        guest.detach_file_services()
        for edit in package.edits:
            if card.RAM_LO<=edit.address<card.RAM_HI:
                guest.map(edit.address,len(edit.expected))
        guest.seed(ready_banner.LANGUAGE_KEY)
        machine = Camera(resident.image,loader_functions,settings,guest=guest)
        try:
            for _ in range(cl.START):
                if not machine.tick():
                    raise ValueError('The resident loader did not return to its normal sensor task')
            if machine.cell()!=(base|cl.DONE|(1<<8)) or machine.open_files or machine.freed:
                raise ValueError(f'The resident loader failed to mount the Live card: {machine.cell():#x}')
            banner_state = int(report['features']['ready_banner']['state'],16)
            if int.from_bytes(machine.read_mem(banner_state,4),'little')!=ready_banner.ARMED:
                raise ValueError('The ready banner did not initialize during the resident load')
            for edit in package.edits:
                expected = card.relocate(edit.replacement,edit.relocs,base-package.link_base)
                if guest.u.mem_read(edit.address,len(expected))!=expected:
                    raise ValueError(f'Card edit at {edit.address:#x} is not visible to the guest')
            boots.append(dict(ticks=cl.START,log=settings[r'A:\Z30\WL.LOG'].decode('ascii').strip(),
                              applied_edits=len(package.edits)))
        finally:
            machine.detach()
        guest.attach_file_services()
        def register(cpu,address,*_):
            arg = cpu.reg_read(UC_ARM_REG_R0)
            if address in (0x10199d78,0x10219876):
                cpu.mem_write(arg,struct.pack('<I',1 if address==0x10199d78 else 2))
            guest.ret(0)
        for address in (0x10199d78,0x10219876,0x10199cd6):
            guest.u.hook_add(UC_HOOK_CODE,register,begin=address,end=address)
        guest.seed(w.MOVIE_FILE_TYPE)
        Context.set(guest,w.MOVIE_FILE_TYPE,w.MP4)
        Context.set(guest,ready_banner.LANGUAGE_KEY,ready_banner.SIMPLIFIED)
        guest.settings = LiveSettingsMenu(guest,report)
        guest.settings.open()
        return guest

    g = fresh_menu({r'A:\Z30\WL.PATCH':blob})
    u = g.u
    args.output.mkdir(parents=True, exist_ok=False)
    frame_size = FRAME_SIZES[args.video_size]
    media = VirtualCamera(args.output, fps=Fraction(30000,1001) if args.video_size == '1080p' else 30,
                          frame_size=frame_size)
    active_media = media
    sensor = ShutterSensor(g)
    slot_table, = g.stock.words(0x1006143c,1)
    recorder_slot = slot_table+0x45*4
    g.map(recorder_slot,8)
    sensor.reset()
    def word(addr):
        return int.from_bytes(u.mem_read(addr,4),'little')
    def put(addr,value):
        u.mem_write(addr,struct.pack('<I',value))
    def hook(addr,fn):
        return u.hook_add(UC_HOOK_CODE,fn,begin=addr,end=addr)

    # Scheduling, physical selector, recorder and sensor are modeled services.
    # The card's own settings, scanner, worker and publishers share this guest's RAM.
    posts, modes = [], []
    selector = 0
    pending_scan = False
    start_allowed = True
    commands = []
    g.map(0xc1f87bfc,4)
    g.seed(w.SHUTTER_ROLE)
    Context.set(g,w.SHUTTER_ROLE,0)
    for address in (VIEW_KIND,UI_SERVICE_PHASE,*OVERLAY_BUSY):
        g.map(address,4)
        put(address,0)
    u.mem_write(UI_SERVICE_PHASE,b'\x01')
    u.mem_write(0xc18a6fe8,bytes(12))
    u.mem_write(0xc18a6fea,b'\x02')
    def service(cpu,address,*_):
        nonlocal selector,pending_scan
        arg = cpu.reg_read(UC_ARM_REG_R0)
        second = cpu.reg_read(UC_ARM_REG_R1)
        value = 0
        if address == 0x10199cdc:
            posts.append((arg,second))
        elif address == 0x10351876:
            value = selector
        elif address == 0x10594aa8:
            selector = int(word(arg)==2)
            modes.append(selector)
            u.mem_write(0xc18a6fea,bytes([2 if selector else 0]))
            value = 1
        elif address == 0x10209b42:
            commands.append(arg)
            if start_allowed:
                active_media.command(arg)
        elif address == 0x10199e4e:
            value = int(start_allowed)
        elif address == 0x101894b0:
            value = 1
        elif address == 0x101e38fc:
            pending_scan = True
        g.ret(value)
    native = (0x10199cdc,0x10351876,0x10348b18,0x10594aa8,0x10209b42,
              0x10199e4e,0x10199e0a,0x101894b0,0x101e38fc)
    capture_hooks = [hook(addr,service) for addr in native]
    state = g.state+report['features']['live_capture_trial']['state_offset']
    def red(guest):
        return [scan_body_key(guest, 0, 0, current, previous)
                for current, previous in ((live.REC, 0), (live.REC, live.REC), (0, live.REC))]

    stock_controls = Context(stock,stock)
    stock_press = red(stock_controls)
    suppressed_press = [scan_body_key(stock_controls, 0, 0, 0, 0)] * 3
    selected = live_preferences.FORMATS.index(args.format)
    g.settings.choose(selected+1,0x256,recording=False,selected=0)
    if red(g) != stock_press or posts:
        raise ValueError('Choosing a format changed the stock red button')
    g.settings.choose(0,0x27e,recording=False,selected=selected)
    g.settings.choose(0,0x256,recording=True,selected=selected)
    if red(g) != stock_press or posts:
        raise ValueError('Switching back to the stock button posted a recording')
    # Boot from only the saved card with the stock role explicitly selected.
    stock_restart = fresh_menu(dict(g.files))
    stock_restart.settings.choose(selected+1, 0x256, recording=False, selected=selected)
    if red(stock_restart) != stock_press:
        raise ValueError('The saved stock role changed the press, hold or release after restart')
    g.settings.choose(0,0x27e,recording=False,selected=selected)
    def request_capture():
        if red(g) != suppressed_press or posts != [(state+w.TASK,1)]:
            raise ValueError('Live red button failed to post exactly one capture')
        task,flags = posts.pop()
        handler = word(task+44)
        if handler != (g.f['live_task_dispatch']|1) or flags & word(task+48) != flags:
            raise ValueError('The registered task cannot accept this button event')
        return handler,flags

    preemptions = []
    if args.check_queued_playback or report['features']['live_capture_trial']['version'] >= 33:
        from z30_extensions.features.live_red_button import PLAY
        # Bound an unexpected start so an older card can reproduce the fault
        # without waiting on the modeled recorder. Even a mode request is a failure.
        start_allowed = False
        for reason,address,value in [('playback key',None,None),('playback screen',VIEW_KIND,b'\x03'),
                                     ('leaving live view',UI_SERVICE_PHASE,b'\x00'),
                                     *((f'overlay {i}',a,struct.pack('<I',1)) for i,a in enumerate(OVERLAY_BUSY))]:
            handler,flags = request_capture()
            if address is None:
                for now,prior in ((PLAY,0),(PLAY,PLAY),(0,PLAY)):
                    if scan_body_key(g,0,0,now,prior)!=scan_body_key(stock_controls,0,0,now,prior):
                        raise ValueError('A queued Live request altered a stock playback key event')
            else:
                prior = bytes(u.mem_read(address,len(value)))
                u.mem_write(address,value)
            g.call(handler,(flags,))
            if (modes or commands or posts or word(recorder_slot) or media.events or word(state+w.ACTIVE)
                    or word(state+w.READY)!=1 or word(state+live.TAKE)):
                raise ValueError(f'Queued Live request survived {reason}: modes={modes}, recorder={commands}')
            if address is not None:
                u.mem_write(address,prior)
            preemptions.append(reason)
        for now,prior in ((PLAY|live.REC,0),(PLAY,PLAY|live.REC),(PLAY|live.REC,PLAY),(0,PLAY|live.REC)):
            if scan_body_key(g,0,0,now,prior)!=scan_body_key(stock_controls,0,0,now,prior) or posts:
                raise ValueError('Pressing red with playback held intercepted an original button')
        start_allowed = True
    if args.timing != 'normal':
        start_allowed = False
        handler,flags = request_capture()
        g.call(handler,(flags,))
        if (commands != [4] or modes != [1,0] or word(recorder_slot) or word(state+w.RESULT)!=0x20 or
                word(state+w.ACTIVE) or word(state+w.READY)!=1 or word(state+live.TAKE) or media.events or posts):
            raise ValueError('Rejected recording interfered with the menu, recorder or card')
        compare_playback_key(g,stock_controls,state)
        commands.clear()
        modes.clear()
        u.mem_write(0xc18a6fea,b'\x02')  # recorder is ready for the retry
        start_allowed = True
    def recorder_finished():
        # C1.20's media notification releases slot 0x45, resets the recording
        # phase, and delivers the terminal event to the registered callback.
        if word(recorder_slot)!=(g.f['live_end']|1) or u.mem_read(0xc18a6fed,1)!=b'\x03':
            raise ValueError('Recorder completion has no matching stop')
        g.call(0x1020be74,(RAM+0xef300,))
        if word(recorder_slot) or u.mem_read(0xc18a6fed,1)!=b'\0' or word(state+w.END)!=1:
            raise ValueError('Stock recorder failed to release the slot and acknowledge completion')

    def run_capture(timing):
        nonlocal pending_scan
        handler,flags = request_capture()
        # Yield to the modeled scanner and recorder on their own stacks.
        u.reg_write(UC_ARM_REG_SP,STACK+0xb0000)
        u.reg_write(UC_ARM_REG_LR,STOP|1)
        u.reg_write(UC_ARM_REG_R0,flags)
        pc = handler
        contact_polls = 0
        stop_polls = 0
        for _ in range(650):
            u.emu_start(pc|1,STOP,count=1000000)
            pc = u.reg_read(UC_ARM_REG_PC)
            if pc == STOP:
                break
            if pc != w.SLEEP:
                raise ValueError(f'Worker did not reach a modeled sleep ({pc:#x})')
            active_media.advance(u.reg_read(UC_ARM_REG_R0))
            pc = u.reg_read(UC_ARM_REG_LR)
            saved = u.context_save()
            if preemptions and active_media.events and active_media.events[-1]['event']=='start' and not pending_scan:
                # Once recording actually started, a stock K gesture cannot
                # withdraw its worker or discard the pending take.
                compare_playback_key(g,stock_controls,state)
            if pending_scan:
                contact_polls += 1
            if pending_scan and (timing!='shutter-deadline' or contact_polls==25):
                pending_scan = False
                contact_polls = 0
                sensor.count_to(active_media.frames)
                current,previous,event = RAM+0xef000,RAM+0xef080,RAM+0xef100
                put(current,0)
                put(previous,0)
                for register,val in ((UC_ARM_REG_R4,current),(UC_ARM_REG_R5,previous),(UC_ARM_REG_R6,event)):
                    u.reg_write(register,val)
                g.block(0x101e338c,0x101e3396)
                if word(event+16) & w.SHUTTER:
                    sensor.allocate()
                    active_media.shutter()
            if commands[-1:] == [5] and word(recorder_slot):
                stop_polls += 1
                if timing!='stop-timeout' and (timing!='stop-deadline' or stop_polls==500):
                    recorder_finished()
            u.context_restore(saved)
            u.reg_write(UC_ARM_REG_R0,0)
        return pc,handler,stop_polls

    capture_hooks.append(hook(w.SLEEP,lambda cpu,*_:cpu.emu_stop()))
    pc,handler,stop_polls = run_capture(args.timing)
    if args.timing=='stop-timeout':
        if (pc!=STOP or stop_polls!=500 or modes!=[1] or commands!=[4,5] or
                word(state+w.ACTIVE) or word(state+w.READY)!=2 or word(state+live.TAKE) or
                any(u.mem_read(state+live.SHUTTER_FRAME,12)) or word(recorder_slot)!=(g.f['live_end']|1)):
            raise ValueError('Missing stop reply caused a forced mode change, publication or recorder handover')
        controls = compare_playback_key(g,stock_controls,state)
        # Let the recorder eventually release its slot and the user return to
        # photo mode. A disabled worker must pass the next red gesture to stock.
        recorder_finished()
        selector = 0
        gesture = red(g)
        if gesture != stock_press or posts:
            raise ValueError(f'Unavailable Live worker intercepted the next stock gesture: {gesture}')
        edges = gesture[0][3], gesture[-1][4]
        return dict(package_sha256=hashlib.sha256(blob).hexdigest(),timing=args.timing,
                    stop_polls=stop_polls,recorder_commands=commands,mode_transitions=modes,
                    stock_red_edges=edges,playback_button=controls,registered_take=False,resident_loads=boots,
                    queued_cancellations=preemptions)
    if pc != STOP or modes != [1,0] or commands != [4,5] or word(state+w.ACTIVE) or word(state+w.READY)!=1:
        raise ValueError(f'Capture failed to return to photo mode ({pc:#x}, {modes}, {media.events})')
    generation,photo,movie = struct.unpack('<3I',u.mem_read(state+live.SHUTTER_FRAME,12))
    if not generation or (photo,movie)!=(PHOTO.key,MOVIE.key) or g.opened:
        raise ValueError('The worker did not associate its new photo and movie')
    for h in capture_hooks+g.file_hooks:
        u.hook_del(h)
    card_io = PlaybackCard(stock,resident.image,report,[(MOVIE,io.BytesIO(media.movie.read_bytes())),
                           (PHOTO,io.BytesIO())],g)
    card_io.output_fds = (5,6)
    card_service = CoverCardService(card_io,report,g.state)
    def publish_take(source,photo_item):
        card_service.write_cover(photo_item.card_path,source.photo.read_bytes())
        names = [e[2] for e in card_io.card_events if e[0]=='rename']
        files = []
        for name in names:
            path = args.output.joinpath(*PureWindowsPath(name).parts[1:])
            path.parent.mkdir(parents=True,exist_ok=True)
            path.write_bytes(card_io.outputs[name].getvalue())
            files.append(path)
        extensions = {'both':['.JPG','.MOV','.JPG'],'android':['.JPG'],'iphone':['.MOV','.JPG']}
        if [p.suffix for p in files]!=extensions[args.format] or card_io.files or card_service.pending:
            raise ValueError(f'Automatic export did not finish the selected format: {names}')
        link = f'A:\\DCIM\\R{photo_item.key>>5:07X}.WLL'
        link_path = args.output.joinpath(*PureWindowsPath(link).parts[1:])
        link_path.write_bytes(card_io.outputs[link].getvalue())
        return names,files,link,link_path

    def verify_files(source,files):
        times,previews = read_clip(source.movie)
        index = match_camera_cover(source.photo,previews)
        if index!=source.shutter_frame or len(times)!=source.frames:
            raise ValueError('JPEG and movie do not show the same take')
        streams = media_fingerprint(source.movie)
        if args.format in ('android','both'):
            check_android(files[0].read_bytes(),source.photo.read_bytes(),source.movie.read_bytes(),'huawei')
        if args.format in ('iphone','both'):
            verify_pair(files[-1],files[-2],times[index])
            if match_camera_cover(files[-1],previews)!=index or media_fingerprint(files[-2])!=streams:
                raise ValueError('Published iPhone pair changed the recording or cover')
        return index,streams

    try:
        names,files,link,link_path = publish_take(media,PHOTO)
        controls = compare_playback_key(g,stock_controls,state)
        previous = {name:stream.getvalue() for name,stream in card_io.outputs.items()}
        second_movie = replace(MOVIE,number=MOVIE.number+2)
        second_photo = replace(PHOTO,number=PHOTO.number+2)
        second_dir = args.output/'second'
        second_dir.mkdir()
        active_media = VirtualCamera(second_dir, fps=24, frame_size=frame_size)
        sensor.reset()
        sensor.photo_key = second_photo.key
        recorder_key(g,second_movie.key)
        u.mem_write(0xc18a6fea,b'\x02')
        second_hooks = [hook(addr,service) for addr in native]
        second_hooks.append(hook(w.SLEEP,lambda cpu,*_:cpu.emu_stop()))
        try:
            repeat_pc,repeat_handler,_ = run_capture('normal')
        finally:
            for h in second_hooks:
                u.hook_del(h)
        next_gen,next_photo,next_movie = struct.unpack('<3I',u.mem_read(state+live.SHUTTER_FRAME,12))
        if (repeat_pc!=STOP or repeat_handler!=handler or commands!=[4,5,4,5] or modes!=[1,0,1,0] or
                not next_gen or next_gen==generation or (next_photo,next_movie)!=(second_photo.key,second_movie.key) or
                word(state+w.ACTIVE) or word(state+w.READY)!=1 or word(recorder_slot) or posts):
            raise ValueError(f'Second take failed at {repeat_pc:#x}: modes={modes}, commands={commands}, '
                             f'frame={(next_gen,next_photo,next_movie)}, first_generation={generation}, '
                             f'expected_keys={(second_photo.key,second_movie.key)}, active={word(state+w.ACTIVE)}, '
                             f'ready={word(state+w.READY)}, owner={word(recorder_slot):#x}, posts={posts}, '
                             f'events={active_media.events}')
        card_io.add_items([(second_movie,io.BytesIO(active_media.movie.read_bytes())),(second_photo,io.BytesIO())])
        next_names,next_files,_,_ = publish_take(active_media,second_photo)
        if set(names)&set(next_names) or any(card_io.outputs[n].getvalue()!=data for n,data in previous.items()):
            raise ValueError('Second take changed files already published for the first take')
        next_index,next_streams = verify_files(active_media,next_files)
        second = dict(files=next_names,cover_frame=next_index,decoded=next_streams)
        compare_playback_key(g,stock_controls,state)
        sensor.detach()
        u.mem_write(VIEW_KIND,b'\x03')
        for address in (0x10351876,0x10348b18):
            hook(address,service)
        selection = verify_cover_edit(card_io,card_service,report,state,media,args.output,args.format,
                                      existing_menu=g.state,return_to_shooting=lambda:u.mem_write(VIEW_KIND,b'\0'))
    finally:
        card_io.detach_services()
    index,streams = verify_files(media,files)
    # A new CPU and RAM receive only the saved card preferences and original
    # media/link. Change the next shooting format before opening the old photo.
    cold = fresh_menu(dict(g.files))
    offset = report['features']['live_capture_trial']['state_offset']
    if (cold.word(offset+w.ARM),cold.word(offset+live.FORMAT),cold.word(offset+live.TAKE))!=(2,selected,0):
        raise ValueError('Fresh startup did not recover menu settings with an empty take history')
    next_format = (selected+1)%len(live_preferences.FORMATS)
    cold.settings.choose(next_format+1,0x256,recording=True,selected=selected)
    if cold.word(offset+live.COMMITTED)!=256+next_format or cold.opened:
        raise ValueError('Could not change the next shooting format after restart')
    for h in cold.file_hooks:
        cold.u.hook_del(h)
    cold.u.mem_write(VIEW_KIND,b'\x03')
    cold_card = PlaybackCard(stock,resident.image,report,[(MOVIE,io.BytesIO(media.movie.read_bytes())),
                             (PHOTO,io.BytesIO(media.photo.read_bytes()))],cold)
    try:
        cold_card.output_fds = (5,6)
        cold_card.read_limit = cold_card.write_limit = 4096
        cold_card.transfers = 0
        cold_card.close_failure = cold_card.failure_at = None
        cold_service = CoverCardService(cold_card,report,cold.state)
        reopened = verify_cover_edit(cold_card,cold_service,report,cold.state+offset,media,args.output/'restart',
                                     args.format,cold=(link,link_path.read_bytes()),existing_menu=cold.state)
        if cold.word(offset+live.COMMITTED)!=256+next_format:
            raise ValueError('Editing the old photo overwrote the new shooting preference')
    finally:
        cold_card.detach_services()
    reopened['next_capture_format'] = live_preferences.FORMATS[next_format]
    return dict(package_sha256=hashlib.sha256(blob).hexdigest(),format=args.format,timing=args.timing,
                stop_polls=stop_polls,retried_rejected_start=args.timing!='normal',events=media.events,
                registered_task=hex(handler),mode_transitions=modes,elapsed_ms=media.elapsed_ms,
                cover_frame=index,decoded=streams,files=names,second_take=second,playback_button=controls,
                cover_edit=selection,restart=reopened,resident_loads=boots,
                settings_choices=g.settings.choices,restart_choices=cold.settings.choices,
                stock_role_restart=stock_restart.settings.choices,queued_cancellations=preemptions)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ('sd-checkout','stock','patch','output'):
        parser.add_argument('--'+name,type=Path,required=True)
    parser.add_argument('--build-tag',required=True)
    parser.add_argument('--check-queued-playback',action='store_true',
                        help='Also require older cards to yield a queued capture to playback')
    parser.add_argument('--format',choices=('android','iphone','both'),default='both')
    parser.add_argument('--video-size', choices=('360p','1080p'), default='360p',
                        help='Run both takes at this resolution (1080p uses 30000/1001 fps for the first take)')
    parser.add_argument('--timing',choices=('normal','shutter-deadline','stop-deadline','stop-timeout'),
                        default='normal',help='Exercise recorder or shutter timing and retry a rejected start')
    args = parser.parse_args()
    result = simulate(args)
    (args.output/'capture.json').write_text(json.dumps(result,indent=2)+'\n',encoding='utf-8')
    print(json.dumps(result,indent=2))
