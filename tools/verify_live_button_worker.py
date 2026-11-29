"""Run the QEMU button overlay with stock start/stop and modeled media replies."""
import argparse
import json
import struct
import sys
from pathlib import Path

sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'src'))
from native_runtime import Context, RAM, read_live_image
from unicorn import UC_HOOK_CODE
from unicorn.arm_const import (UC_ARM_REG_R0, UC_ARM_REG_R1, UC_ARM_REG_R4, UC_ARM_REG_R5,
                              UC_ARM_REG_R6, UC_ARM_REG_LR, UC_ARM_REG_PC)
from z30_extensions.features import live_movie_worker as worker


def verify(stock, build, fixture, sample_dir=None, output_format="both", next_format=None):
    data,report = read_live_image(build)
    image = bytearray(data)
    if fixture is None:
        if not report['features']['live_capture_trial'].get('red_button'):
            raise ValueError('Supply a switch fixture for a half-press trial image')
        fixture=dict(image_sha256=report['sha256'],edits=[],body_contacts=True,card_publish=True)
    if fixture['image_sha256'] != report['sha256']:
        raise ValueError('Switch experiment was built for another image')
    functions = {k:int(v,16)&~1 for k,v in report['features']['shutter_sound']['functions'].items()}
    for edit in fixture['edits']:
        off = edit['address']-0x10020000
        before = bytes.fromhex(edit['before'])
        if image[off:off+len(before)] != before:
            raise ValueError('Unexpected bytes in research build')
        image[off:off+len(before)] = bytes.fromhex(edit['after'])
    ctx = Context(stock,bytes(image))
    u = ctx.u
    def get(address):
        return int.from_bytes(u.mem_read(address,4),'little')
    def put(address,value):
        u.mem_write(address,struct.pack('<I',value))
    body = {}
    commands = []
    selectors = []
    media = None
    contacts = fixture.get('body_contacts',False)
    from z30_extensions.features import live_capture as cap
    publishing = fixture.get('card_publish',False)
    state = RAM + report['features']['live_capture_trial']['state_offset'] if publishing else RAM
    scanner = Context(stock,bytes(image))
    def scanner_state(cpu,address,size,data):
        cpu.reg_write(UC_ARM_REG_R0,state)
        cpu.reg_write(UC_ARM_REG_PC,cpu.reg_read(UC_ARM_REG_LR))
    scanner.u.hook_add(UC_HOOK_CODE, scanner_state, begin=functions['live_state'],end=functions['live_state'])
    if contacts:
        ctx.map(0xc1f87bfc,4)

    def notify_recorder(event,status):
        # Run the callback registered by the stock start routine. The worker
        # is asleep on the other CPU, so only the shared result is copied back.
        callback = body['owner']
        if callback != (functions['live_end'] | 1):
            raise ValueError('Recorder delivered a notification without its registered callback')
        payload = RAM+0xef400
        scanner.u.mem_write(payload,bytes([status]))
        previous = get(state+worker.END)
        scanner.u.mem_write(state+worker.END,struct.pack('<I',previous))
        scanner.call(callback,(event,payload))
        observed, = struct.unpack('<I',scanner.u.mem_read(state+worker.END,4))
        expected = status+1 if event==0x04100045 else previous
        if observed!=expected:
            raise ValueError('Unexpected terminal status from the registered callback')
        put(state+worker.END,observed)
        body['notifications'].append((event,status,observed))
        if event==0x04100045:
            body['owner']=0

    if publishing:
        from live_button_card import ShutterSensor, MOVIE, PHOTO, recorder_key, select_format
        sensor = ShutterSensor(scanner,body)
        recorder_key(ctx,MOVIE.key)
        committed_format = select_format(stock,bytes(image),report,output_format)
        if next_format is None and report['features']['live_capture_trial'].get('version',0)>=26:
            next_format={'android':'iphone','iphone':'both','both':'android'}[output_format]
        next_preference=select_format(stock,bytes(image),report,next_format) if next_format else None

    def scan(primary,physical,previous):
        # A separate emulated task executes the modified C1.20 switch scan.
        # Share only its request/ack words with the movie task.
        cpu = scanner.u
        sw, old, event = RAM+0x4000, RAM+0x4100, RAM+0x4200
        if publishing:
            cpu.mem_write(state,bytes(u.mem_read(state,cap.HISTORY)))
            if media is not None:
                sensor.count_to(media.frames)
        else:
            cpu.mem_write(state+worker.FULL,bytes(u.mem_read(state+worker.FULL,8)))
        if primary:
            cpu.mem_write(sw,struct.pack('<I',physical))
            cpu.mem_write(old,struct.pack('<I',previous))
            cpu.reg_write(UC_ARM_REG_R4,sw)
            cpu.reg_write(UC_ARM_REG_R5,old)
            cpu.reg_write(UC_ARM_REG_R6,event)
            scanner.block(0x101e338c,0x101e3396)
        else:
            cpu.mem_write(old,struct.pack('<I',previous))
            cpu.reg_write(UC_ARM_REG_R4,old)
            cpu.reg_write(UC_ARM_REG_R5,event)
            scanner.block(0x101e3486,0x101e3490)
        words = struct.unpack('<5I',cpu.mem_read(event+4,20))
        if publishing:
            if words[3] & worker.SHUTTER:
                sensor.allocate()
            u.mem_write(state,bytes(cpu.mem_read(state,cap.HISTORY)))
        else:
            put(state+worker.CANCEL,int.from_bytes(cpu.mem_read(state+worker.CANCEL,4),'little'))
        return words

    def service(cpu,address,size,data):
        arg = cpu.reg_read(UC_ARM_REG_R0)
        value = 0
        if address == functions['live_state']:
            value = state
        elif address == 0x10348b18:
            value = int(body['remote'])
        elif address == 0x10351876:
            value = body['selector']
        elif address == 0x10594aa8:
            body['selector'] = int(get(arg)==2)
            selectors.append(body['selector'])
            u.mem_write(0xc18a6fea,bytes([2 if body['selector'] else 0]))
            value = 1
        elif address == worker.SLOT:
            value = body['owner'] if arg == 0x45 else body['still_owner']
        elif address == 0x1020a630:
            if contacts:
                raise ValueError('Body shutter used the separate capture-command service')
            if commands != [4] or body['owner'] != (functions['live_end'] | 1):
                raise ValueError('Still request outside an owned recording')
            if struct.unpack('<5I',u.mem_read(arg,20)) != (0,0,0,0,1):
                raise ValueError('Expected one ordinary card photo')
            body['still_requests'] += 1
            value = body['still_reply']
            if media is not None and value == 0:
                media.shutter()
        elif address == 0x10061034:
            body['owner'] = cpu.reg_read(UC_ARM_REG_R1)
        elif address == 0x10209b42:
            commands.append(arg)
            if media is not None:
                media.command(arg)
        elif address == 0x10199e4e:
            value = int(body['complete_start'])
        elif address == 0x10199cdc and publishing:
            flag=cpu.reg_read(UC_ARM_REG_R1)
            if flag==2:
                body['wakes'] |= 2
            elif flag==1:
                body['posted']+=1
        elif address == 0x101894b0:
            value = 1
        elif address == worker.READ_SETTING:
            if arg == worker.MOVIE_FILE_TYPE and publishing:
                value = worker.MP4
            elif arg == worker.SHUTTER_ROLE:
                value = body['g2']
            else:
                raise ValueError('Unexpected setting read')
        elif address == 0x101e38fc:
            if arg != 1:
                raise ValueError('Expected the SW0/SW1 switch group')
            body['scan_pending'] = True
            if body['lose_release'] and (u.mem_read(state+36,1)[0] if publishing else get(state+worker.FULL))==0:
                body['stalled'] = True
        elif address == worker.SLEEP:
            if media is not None:
                media.advance(arg)
            if contacts and body['scan_pending'] and not body['stalled']:
                body['scan_pending'] = False
                # Hold an unrelated physical button across the whole shot.
                neutral = scan(False,8,8)
                result = scan(True,8,8)
                if neutral[2:] != (0,0,0) or result[0]&8 == 0 or result[1]&8 == 0:
                    raise ValueError('Virtual shutter altered unrelated body contacts')
                body['edges'].append(tuple(word & ~8 for word in result))
                if result[3] & worker.SHUTTER:
                    body['still_requests'] += 1
                    if media is not None:
                        media.shutter()
            if publishing and arg==500 and label in ('early_end','recorder_replaced','unrelated_notice'):
                notify_recorder(0x04100044 if label=='unrelated_notice' else 0x04100045,3)
                if label=='recorder_replaced':
                    body['owner']=0x10060001
            if commands[-1:] == [5] and body['complete_stop'] and not get(state+worker.END):
                notify_recorder(0x04100045,3 if label=='stop_error' else 0)
            if publishing and arg==1000:
                if label=='early_close' and media is not None:
                    from live_button_card import close_before_stop
                    close_before_stop(stock,bytes(image),report,ctx,state,media.photo.read_bytes())
                if label=='card_changed':
                    put(state+cap.CARD_EPOCH,5)
                if label=='movie_changed':
                    recorder_key(ctx,MOVIE.key+32)
                # Mid-take menu changes belong to the following take.
                put(state+cap.COMMITTED,(committed_format+1)%3)
        cpu.reg_write(UC_ARM_REG_R0,value)
        cpu.reg_write(UC_ARM_REG_PC,cpu.reg_read(UC_ARM_REG_LR))
    for address in (functions['live_state'],0x10348b18,0x10351876,0x10594aa8,
                    worker.SLOT,0x10199cdc,0x10199bb0,0x10199baa,0x10209b42,0x10199e4e,
                    0x10199e0a,0x10061034,0x101894b0,worker.SLEEP,0x1020a630,
                    0x101e38fc,worker.READ_SETTING):
        u.hook_add(UC_HOOK_CODE,service,begin=address,end=address)
    results = {}
    playback_control = Context(stock,stock) if report['features']['live_capture_trial'].get('red_button') else None
    cases = [('completed',True,True),('start_timeout',False,False),
             ('stop_timeout',True,False),('photo_busy',True,True)]
    cases.extend([('scan_timeout',True,True),('release_timeout',True,True),('physical_half',True,True),
                  ('g2_records',False,True)] if contacts else [('photo_rejected',True,True)])
    if publishing:
        cases.extend([('card_changed',True,True),('movie_changed',True,True),('early_close',True,True),
                      ('early_end',True,True),('stop_error',True,True),('unrelated_notice',True,True),
                      ('recorder_replaced',True,True),
                      ('already_video',False,False),('remote_control',False,False),
                      ('another_recording',False,False)])
    for label,started,ended in cases:
        media = None
        commands.clear()
        selectors.clear()
        initial_owner = 0x10060001 if label=='another_recording' else 0
        initial_selector = int(label=='already_video')
        body.update(selector=initial_selector,owner=initial_owner,remote=label=='remote_control',
                    complete_start=started,complete_stop=ended,
                    still_owner=int(label=='photo_busy'),still_reply=0x1d if label=='photo_rejected' else 0,
                    still_requests=0,scan_pending=False,edges=[],stalled=label=='scan_timeout',
                    lose_release=label=='release_timeout',g2=int(label=='g2_records'),wakes=0,posted=0,
                    notifications=[])
        if contacts:
            put(0xc1f87bfc,worker.HALF if label=='physical_half' else 8)
        u.mem_write(0xc18a6fe8,bytes(12))
        u.mem_write(0xc18a6fea,b'\x02')
        u.mem_write(state,bytes(cap.HISTORY if publishing else worker.TOTAL))
        if publishing:
            sensor.reset()
            recorder_key(ctx,MOVIE.key)
            put(state+cap.COMMITTED,committed_format)
            put(state+cap.FORMAT,committed_format & 255)
            put(state+cap.LAYOUT,committed_format >> 8)
            put(state+cap.CARD_EPOCH,4)
            put(state+worker.TASK+44,functions['live_task_dispatch']|1)
            put(state+worker.TASK+48,3)
        put(state+worker.ARM,2 if publishing else 1)
        put(state+worker.READY,1)
        posts_before = 0
        if publishing:
            from live_button_card import scan_body_key
            if label=='completed':
                body['complete_start']=False
                scan_body_key(ctx,0,0,worker.MOVIE,0)
                ctx.call(functions['live_worker'],(1,))
                scan_body_key(ctx,0,0,worker.MOVIE,worker.MOVIE)
                scan_body_key(ctx,0,0,0,worker.MOVIE)
                if (commands!=[4] or selectors!=[1,0] or body['posted']!=1
                        or body['owner'] or body['edges'] or body['still_requests'] or body['wakes']
                        or get(state+worker.RESULT)!=0x20 or get(state+worker.ACTIVE)
                        or get(state+worker.READY)!=1 or get(state+cap.TAKE)
                        or any(u.mem_read(state+cap.SHUTTER_FRAME,12))):
                    raise ValueError('Rejected start changed the capture, card or recorder state')
                results['retry_after_rejection']=dict(first_start_result=0x20,
                    first_selector_requests=selectors.copy(),first_card_wakes=body['wakes'])
                posts_before=body['posted']
                commands.clear()
                selectors.clear()
                # The modeled media service becomes ready in photo Live View.
                # Keep the same worker, owner slot, settings and capture history.
                u.mem_write(0xc18a6fea,b'\x02')
                body['complete_start']=True
            edge = scan_body_key(ctx,0,0,worker.MOVIE,0)
            if label in ('already_video','remote_control','another_recording') and edge!=(worker.MOVIE,0,worker.MOVIE,worker.MOVIE,0):
                raise ValueError('Red button input did not reach the stock switch record')
        else:
            ctx.call(functions['live_event'],(state,0,0,worker.MOVIE))
        if (body['posted'] if publishing else get(state+worker.MANUAL))!=posts_before+1 or get(state+worker.ACTIVE)!=1:
            raise ValueError('Input did not post work')
        if sample_dir is not None and label in ('completed','early_close'):
            from simulate_live_capture import VirtualCamera, media_fingerprint
            shot_dir=sample_dir/'early-close' if label=='early_close' else sample_dir
            shot_dir.mkdir(parents=True,exist_ok=False)
            media = VirtualCamera(shot_dir)
        ctx.call(functions['live_worker'],(1,))
        if label in ('g2_records','already_video','remote_control','another_recording'):
            if (commands or selectors or body['still_requests'] or get(state+worker.ACTIVE)
                    or body['selector']!=initial_selector or body['owner']!=initial_owner):
                raise ValueError(f'{label}: Live capture interfered with the camera controls')
            results[label] = dict(stock_movie_requests=[],selector_requests=[],modeled_still_requests=0)
            continue
        interrupted = label in ('early_end','recorder_replaced')
        expected_commands = [4,5] if started and not interrupted else [4]
        uncertain = (started and not ended) or label=='release_timeout'
        if label=='recorder_replaced' and body['owner']!=0x10060001:
            raise ValueError('Interrupted Live capture cleared another recording owner')
        if (commands != expected_commands or selectors != ([1] if uncertain or label=='recorder_replaced' else [1,0]) or
                get(state+worker.ACTIVE) or get(state+worker.READY)!=(2 if uncertain else 1) or
                get(state+worker.RESULT)!=(0 if started else 0x20)):
            raise ValueError(f'{label}: commands={commands}, selector={selectors}, ready={get(state+worker.READY)}')
        shot = started and not interrupted and not body['still_owner'] and label not in ('physical_half','scan_timeout')
        if body['still_requests'] != int(shot):
            raise ValueError(f'{label}: unexpected number of still requests')
        results[label] = dict(stock_movie_requests=commands.copy(), selector_requests=selectors.copy(),
                              modeled_still_requests=body['still_requests'],
                              worker_ready=get(state+worker.READY),recorder_events=body['notifications'])
        if contacts:
            masks = [worker.HALF,worker.HALF|worker.SHUTTER,worker.HALF,0] if shot else []
            if label == 'release_timeout':
                masks.pop()
            previous = 0
            expected = []
            for mask in masks:
                changed = mask ^ previous
                expected.append((mask,previous,changed,mask & changed,previous & changed))
                previous = mask
            request, applied = ((v << 24 for v in u.mem_read(state+36,2)) if publishing else
                                (get(state+worker.FULL),get(state+worker.CANCEL)))
            if body['edges'] != expected or request or applied != previous:
                raise ValueError(f'{label}: unexpected shutter contact transitions {body["edges"]}')
            results[label]['body_contact_words'] = body['edges']
        if playback_control:
            # Drive K through both builds' switch constructors, retaining the
            # actual post-capture worker state, including any timed-out state.
            from live_button_card import compare_playback_key
            posts = body['posted']
            playback = compare_playback_key(ctx,playback_control,state)
            if posts!=body['posted']:
                raise ValueError(f'{label}: playback key queued another capture')
            results[label]['playback_after_worker'] = dict(stock_switch_events=playback,
                returned_to_photo=body['selector']==0, extra_capture_requests=0)
        if publishing:
            generation, cover, movie = struct.unpack('<3I',u.mem_read(state+cap.SHUTTER_FRAME,12))
            if label in ('completed','early_close','unrelated_notice'):
                if (not generation or (cover,movie)!=(PHOTO.key,MOVIE.key)
                        or get(state+cap.TAKE+8)!=committed_format):
                    raise ValueError('Red shutter did not finalize its own cover, movie and format')
                if label=='completed':
                    results['retry_after_rejection'].update(second_selector_requests=selectors.copy(),
                        second_movie_requests=commands.copy(),second_cover_generation=generation)
            elif generation or cover or movie:
                raise ValueError(f'{label}: unexpectedly finalized an incomplete take')
            if label in ('early_end','stop_error','recorder_replaced') and (get(state+cap.TAKE) or body['wakes']):
                raise ValueError(f'{label}: published an incomplete recording')
        if media is not None:
            decoded = media_fingerprint(media.movie)
            elapsed = 1516 if contacts else 1500
            frames = 46 if contacts else 45
            if media.elapsed_ms != elapsed or media.frames != frames or decoded['video']['count'] != frames:
                raise ValueError('Recorded frames differ from the simulated capture timeline')
            from live_photo_export import read_clip, match_camera_cover
            times, previews = read_clip(media.movie)
            index = match_camera_cover(media.photo,previews)
            expected_index = 16 if contacts else 15
            if (index != expected_index or index != media.shutter_frame or times[index] != index/media.fps or
                    decoded['audio']['count'] != elapsed*48):
                raise ValueError('Recorded cover or audio does not match the capture timeline')
            from native_live_apple import export_pair
            from native_live_export import export_huawei
            from simulate_live_capture import check_android, verify_pair
            if publishing:
                from live_button_card import publish
                if label=='completed' and report['features']['live_capture_trial'].get('red_button'):
                    # Transfer only capture results to the whole-camera model.
                    # All card descriptors, queues, close replies and outputs
                    # are created anew by its own firmware.
                    results[label]['before_jpeg_write'] = dict(
                        take=list(struct.unpack('<3I',u.mem_read(state+cap.TAKE,12))),
                        history_photo=get(state+cap.HISTORY+((get(state+cap.TAKE)>>1)%cap.live_history.COUNT)
                                          *cap.live_history.ENTRY_SIZE+16),
                        frame=[generation,cover,movie],
                        watched_take=get(state+cap.SHUTTER_AUTO+4),
                        watched_frame=get(state+cap.SHUTTER_AUTO),
                        watched_photo=get(state+cap.SHUTTER_AUTO+68),
                        marker=list(struct.unpack('<3I',u.mem_read(state+cap.SHUTTER_MARK,12))))
                files,selection,card_playback = publish(stock,bytes(image),report,ctx,state,media,shot_dir,
                    output_format,early=label=='early_close',wakes=body['wakes'],playback_control=playback_control,
                    next_preference=next_preference)
                if card_playback:
                    results[label]['playback_after_publication'] = dict(stock_switch_events=card_playback,
                        open_files=0,pending_card_work=0)
                android = files[0] if output_format != 'iphone' else None
                ident = None
                if output_format != 'android':
                    mov, jpg = files[-2:]
                    ident = verify_pair(jpg,mov,times[index])
                    if match_camera_cover(jpg,previews)!=index or media_fingerprint(mov)!=decoded:
                        raise ValueError('Published iPhone media differs from this capture')
                if android:
                    check_android(android.read_bytes(),media.photo.read_bytes(),media.movie.read_bytes(),'huawei')
            else:
                iphone = sample_dir/'iPhone'
                android = sample_dir/'Android.jpg'
                # This harness hands the red-button capture to the two existing
                # firmware writers. Automatic on-camera publication is separate.
                export_huawei(stock,bytes(image),report,media.photo,media.movie,android)
                export_pair(stock,bytes(image),report,media.photo,media.movie,iphone,times[index],index)
                check_android(android.read_bytes(),media.photo.read_bytes(),media.movie.read_bytes(),'huawei')
                ident = verify_pair(iphone/'Z30.jpg',iphone/'Z30.mov',times[index])
                if match_camera_cover(iphone/'Z30.jpg',previews)!=index or media_fingerprint(iphone/'Z30.mov')!=decoded:
                    raise ValueError('iPhone pair differs from the chosen cover or the complete movie')
            results[label]['modeled_media'] = dict(file=media.movie.name, photo=media.photo.name, cover_frame=index,
                                                  cover_seconds=float(times[index]), events=media.events, decoded=decoded)
            results[label]['writer_check'] = dict(android=android.name if android else None, iphone_identifier=ident,
                                                  automatically_published=publishing)
            if publishing:
                if selection:
                    results[label]['cover_edit'] = selection
                results[label]['writer_check'].update(format=output_format,
                    files=[p.relative_to(sample_dir).as_posix() for p in files],generation=generation,
                    cover_key=hex(cover), movie_key=hex(movie), jpeg_closed_before_stop=label=='early_close',
                    ignored_unrelated_and_short_writes=label=='completed',
                    duplicate_wake_created_files=False)
    return results


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('stock',type=Path,help='Original Z30 C1.20 firmware or its unmodified EG module')
    parser.add_argument('build',type=Path,help='CLI module with adjacent JSON report, or research build directory')
    parser.add_argument('fixture',type=Path,nargs='?',help='Optional switch overlay for the old half-press build')
    parser.add_argument('--sample-dir',type=Path,help='Write and decode a clip with the simulated media service')
    parser.add_argument('--format', choices=('android','iphone','both'),default='both')
    parser.add_argument('--next-format', choices=('android','iphone','both'),
                        help='Choose a new shooting format before editing the completed capture')
    args = parser.parse_args()
    fixture = json.loads(args.fixture.read_text()) if args.fixture else None
    from z30_extensions.container import CONTAINER_SIZE, extract_eg
    from z30_extensions.platform.z30_120 import StockImage
    supplied = args.stock.read_bytes()
    stock = extract_eg(supplied) if len(supplied)==CONTAINER_SIZE else StockImage(supplied).data
    result = verify(stock,args.build,fixture,args.sample_dir,args.format,args.next_format)
    if args.sample_dir:
        (args.sample_dir/'worker.json').write_text(json.dumps(result,indent=2),encoding='utf-8')
    print(json.dumps(result,indent=2))
