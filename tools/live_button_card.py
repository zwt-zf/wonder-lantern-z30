"""Stock capture and storage services for the red-button integration test."""
import io
import struct
from pathlib import PureWindowsPath

from PIL import Image, ImageChops, ImageStat
from unicorn import UC_HOOK_CODE
from unicorn.arm_const import (UC_ARM_REG_R0, UC_ARM_REG_R1, UC_ARM_REG_R2, UC_ARM_REG_R4,
                               UC_ARM_REG_R5, UC_ARM_REG_LR, UC_ARM_REG_PC)
from native_runtime import Context, RAM
from native_live_playback import CardItem, PlaybackCard
from native_live_auto import CoverCardService
from z30_extensions.features import live_capture as cap, live_shutter as still, live_movie_worker as worker


MOVIE = CardItem(107, 'NIKON', 379, 'VID_', 6)
PHOTO = CardItem(107, 'NIKON', 380, 'DSC_', 0)


def select_format(stock,image,report,output):
    from verify_sound_settings import Fixture
    from z30_extensions import live_preferences
    files = {}
    menu = Fixture(stock,image,report,files)
    offset = report['features']['live_capture_trial']['state_offset']
    command = RAM+0x6000
    for addr in (menu.f['bitrate_labels']&~1,menu.f['page_return']&~1,0x1045f732,0x1045d54c):
        menu.u.hook_add(UC_HOOK_CODE,lambda *_:menu.ret(0),begin=addr,end=addr)
    # Menu row 2 cycles Android -> iPhone -> both -> Android. Exercise
    # saving the default too, so all three reads come from persisted choices.
    red = report['features']['live_capture_trial'].get('red_button')
    if red:
        Context.set(menu,worker.MOVIE_FILE_TYPE,worker.MP4)
        menu.set(offset+worker.READY,1)
    row = {'android':1,'iphone':2,'both':3}[output] if red else 2
    for _ in range(1 if red else {'iphone':1,'both':2,'android':3}[output]):
        menu.u.mem_write(command+22,struct.pack('<HH',0,row))
        menu.call(menu.f['bitrate_action'],(command,))
    if live_preferences.decode(files['A:\\'+live_preferences.FILENAME]) != (output,'huawei') or menu.opened:
        raise ValueError('Format menu did not commit the requested preference')
    committed = menu.word(offset+cap.COMMITTED)
    if red:
        if menu.word(offset+worker.ARM)!=2:
            raise ValueError('Format selection did not enable repeated red-button shooting')
        menu.u.mem_write(command+22,bytes(4))
        menu.call(menu.f['bitrate_action'],(command,))
        if menu.word(offset+worker.ARM):
            raise ValueError('Off left the red button armed')
    return committed


def recorder_key(ctx, key):
    table = ctx.stock.words(0x1029016c,1)[0] + 0x2c
    selected = ctx.stock.words(0x1029019c,1)[0] + 0x10
    ctx.map(table, 208)
    ctx.map(selected, 4)
    ctx.u.mem_write(selected, struct.pack('<I',1))
    ctx.u.mem_write(table+104,struct.pack('<II',1,key))


class ShutterSensor:
    def __init__(self, ctx, body=None):
        self.ctx = ctx
        self.body = body
        self.photo_key = PHOTO.key
        module = ctx.stock.words(0x102a1fc0,1)[0]+4
        backend = ctx.stock.words(0x102a1668,1)[0]
        self.counters = ctx.stock.words(0x102ace00,1)[0]
        for addr, length in ((module,4),(backend,1),(self.counters,256),
                             (ctx.stock.words(0x10153590,1)[0],256),(ctx.stock.words(0x10153580,1)[0],256)):
            ctx.map(addr,length)
        ctx.u.mem_write(module,struct.pack('<I',1))
        ctx.u.mem_write(backend,b'\x01')
        recorder_key(ctx,MOVIE.key)
        self.request = RAM+0x71000
        self.result = self.request+64
        ctx.u.mem_write(self.request+8,struct.pack('<III',self.request+128,self.request+160,self.request+256))
        ctx.u.mem_write(self.request+128,struct.pack('<H5B',2026,11,29,12,0,0))
        services = [still.ALLOCATE,0x10199bb0,0x10199baa]
        if body is not None:
            services.append(worker.SLOT)
        self.hooks = [ctx.u.hook_add(UC_HOOK_CODE,self.service,begin=address,end=address)
                      for address in services]

    def detach(self):
        for handle in self.hooks:
            self.ctx.u.hook_del(handle)
        self.hooks.clear()

    def service(self, cpu, address, size, data):
        if address == worker.SLOT:
            value = self.body['owner'] if cpu.reg_read(UC_ARM_REG_R0) == 0x45 else self.body.get('still_owner',0)
        elif address == still.ALLOCATE:
            cpu.mem_write(self.result,struct.pack('<3I',1,1,self.photo_key))
            value = 0x04370080
        else:
            value = 0
        cpu.reg_write(UC_ARM_REG_R0,value)
        cpu.reg_write(UC_ARM_REG_PC,cpu.reg_read(UC_ARM_REG_LR))

    def reset(self):
        self.ctx.u.mem_write(self.counters,bytes(256))
        self.frames = 0

    def count_to(self,frames):
        while self.frames < frames:
            self.ctx.call(0x102abe60)
            self.frames += 1

    def allocate(self):
        self.ctx.call(0x10153292,(self.request,self.result,0))


def mounted_card(stock,image,report,source,state,movie,jpeg):
    # Move the firmware-owned state into a separate OS/card-service fixture.
    # No cover/movie association, frame number or export entry is supplied.
    guest = Context(stock,image)
    guest.u.mem_write(state,bytes(source.u.mem_read(state,cap.APPLE_OWNER+36)))
    at = int(report['features']['shutter_sound']['functions']['live_state'],16)&~1
    def current(cpu,*_):
        cpu.reg_write(UC_ARM_REG_R0,state)
        cpu.reg_write(UC_ARM_REG_PC,cpu.reg_read(UC_ARM_REG_LR))
    guest.u.hook_add(UC_HOOK_CODE,current,begin=at,end=at)
    card = PlaybackCard(stock,image,report,[(MOVIE,io.BytesIO(movie)),(PHOTO,io.BytesIO(jpeg))],guest)
    card.output_fds=(5,6)
    return card,CoverCardService(card,report)


def close_before_stop(stock,image,report,source,state,jpeg):
    card,service = mounted_card(stock,image,report,source,state,b'',b'')
    try:
        if service.write_cover(PHOTO.card_path,jpeg) or service.events or card.outputs:
            raise ValueError('Card published the JPEG while the original recording was open')
        # The card and movie tasks share these firmware words on the body.
        # Resume the movie worker with the card task's actual close record.
        source.u.mem_write(state,bytes(card.guest.u.mem_read(state,cap.APPLE_OWNER+36)))
    finally:
        card.detach_services()


def publish(stock,image,report,source,state,media,destination,expected_format,early=False,wakes=0,
            playback_control=None,next_preference=None):
    """Deliver the actual indexed JPEG write or a queued post-stop wake."""
    jpeg=media.photo.read_bytes()
    card,service = mounted_card(stock,image,report,source,state,media.movie.read_bytes(),jpeg if early else b'')
    try:
        if early:
            if wakes!=2:
                raise ValueError('Movie completion did not wake the pending card export')
            service.pending=wakes
            service.drain()
        else:
            write_after_stop(card,service,jpeg)
        names=[e[2] for e in card.card_events if e[0]=='rename']
        exts = [PureWindowsPath(name).suffix for name in names]
        expected = {'android':['.JPG'],'iphone':['.MOV','.JPG'],'both':['.JPG','.MOV','.JPG']}
        if exts != expected[expected_format] or card.files or not service.events or service.pending:
            raise ValueError(f'Unexpected automatic card export: {names}, events={service.events}')
        persistent = report['features']['live_capture_trial'].get('persistent_link',False)
        reads = (2 if expected_format=='both' else 1) + int(persistent)
        if card.opened_paths != [PHOTO.card_path,MOVIE.card_path]*reads:
            raise ValueError('Writers did not open the cover and movie from this take')
        link_name = f'A:\\DCIM\\R{PHOTO.key>>5:07X}.WLL'
        expected_files = set(names)
        if persistent:
            expected_files.add(link_name)
            record = card.outputs[link_name].getvalue()
            if len(record)!=56 or struct.unpack_from('<3I',record,4)!=(PHOTO.key,MOVIE.key,
                    256+['android','iphone','both'].index(expected_format)):
                raise ValueError('Card record does not identify this take and format')
        service.pending = 2
        service.drain()
        if card.card_events or set(card.outputs)!=expected_files or card.opened_paths:
            raise ValueError('Repeated worker wake changed the card outputs')
        playback = None
        if playback_control:
            with_events = list(service.events)
            playback = compare_playback_key(card.guest,playback_control,state)
            if service.events!=with_events or service.pending or card.files or card.card_events:
                raise ValueError('Post-export playback key interfered with the card worker')
        files = []
        for name in names:
            path = destination.joinpath(*PureWindowsPath(name).parts[1:])
            path.parent.mkdir(parents=True,exist_ok=True)
            path.write_bytes(card.outputs[name].getvalue())
            files.append(path)
        if persistent:
            destination.joinpath(*PureWindowsPath(link_name).parts[1:]).write_bytes(record)
        selection = None
        if report['features']['live_capture_trial'].get('red_button') and not early:
            if next_preference is not None:
                # The independent menu fixture executed the UI and saved the
                # preference. Carry only those three settings into this task.
                for offset,value in ((cap.FORMAT,next_preference&255),(cap.LAYOUT,next_preference>>8),
                                     (cap.COMMITTED,next_preference)):
                    card.guest.u.mem_write(state+offset,struct.pack('<I',value))
            selection = verify_cover_edit(card,service,report,state,media,destination,expected_format)
            if next_preference is not None:
                if struct.unpack('<I',card.guest.u.mem_read(state+cap.AT_TRIGGER,4))[0]!=next_preference:
                    raise ValueError('The next red-button capture lost the new menu preference')
                selection['next_capture_format']=('Android','iPhone','Both')[next_preference&255]
            if persistent:
                selection['after_restart'] = cold_edit(stock,image,report,state,media,destination,
                                                        link_name,record,card,expected_format)
        return files,selection,playback
    finally:
        card.detach_services()


def write_after_stop(card,service,jpeg):
    fd=service.operation(5,path=PHOTO.card_path.replace('0380','0381'))
    service.operation(9,fd=fd,data=b'unrelated')
    service.operation(6,fd=fd)
    fd=service.operation(5,path=PHOTO.card_path)
    service.operation(9,fd=fd,data=b'incomplete',max_write=1)
    service.operation(6,fd=fd)
    if service.pending or service.events or card.outputs:
        raise ValueError('An unrelated or incomplete JPEG triggered publication')
    service.write_cover(PHOTO.card_path,jpeg)


def scan_body_key(guest,current_sw0,previous_sw0,current_sw1,previous_sw1):
    """Drive the normal switch hook, then read the stock SW1 event it produced."""
    current,previous,out = RAM+0xef000,RAM+0xef080,RAM+0xef100
    guest.u.mem_write(current,struct.pack('<2I',current_sw0,current_sw1))
    guest.u.mem_write(previous,struct.pack('<3I',previous_sw0,previous_sw1,0))
    for reg,value in ((UC_ARM_REG_R0,out),(UC_ARM_REG_R2,previous_sw1),
                      (UC_ARM_REG_R4,current),(UC_ARM_REG_R5,previous)):
        guest.u.reg_write(reg,value)
    guest.block(cap.SITE,cap.SITE+8)
    return struct.unpack('<5I',guest.u.mem_read(out,20))


def compare_playback_key(guest,control,state):
    """Compare press, hold and release against the unmodified C1.20 code."""
    from z30_extensions.features.live_red_button import PLAY
    before = bytes(guest.u.mem_read(state,cap.HISTORY))
    events = []
    for current,previous in ((PLAY,0),(PLAY,PLAY),(0,PLAY)):
        observed = scan_body_key(guest,0,0,current,previous)
        original = scan_body_key(control,0,0,current,previous)
        if observed!=original or observed[:2]!=(current,previous):
            raise ValueError('Live trial changed the original playback switch event')
        events.append(original)
    if bytes(guest.u.mem_read(state,cap.HISTORY))!=before:
        raise ValueError('Playback key modified capture state')
    return events


def cold_edit(stock,image,report,state,media,destination,name,record,running,expected_format):
    guest=Context(stock,image)
    card=PlaybackCard(stock,image,report,[(PHOTO,io.BytesIO(media.photo.read_bytes())),
                                         (MOVIE,io.BytesIO(media.movie.read_bytes()))],guest)
    try:
        service=CoverCardService(card,report)
        # Model a freshly initialized OS worker. Transfer only the scheduling
        # object. No take, live setting or association survives this restart.
        guest.u.mem_write(state+worker.TASK,bytes(running.guest.u.mem_read(state+worker.TASK,worker.CONFIG-worker.TASK)))
        guest.u.mem_write(state+worker.READY,struct.pack('<I',1))
        card.output_fds=(5,6)
        card.read_limit=card.write_limit=4096
        card.transfers=0
        card.failure_at=card.close_failure=None
        return verify_cover_edit(card,service,report,state,media,destination/'restart',expected_format,(name,record))
    finally:
        card.detach_services()


def verify_cover_edit(card,service,report,state,media,destination,expected_format,cold=None,existing_menu=None,
                      return_to_shooting=None):
    """Open this capture's original photo and resave a later frame as its cover."""
    import av
    from live_photo_export import read_clip, match_camera_cover
    from native_live_frame_save import FrameSave
    from simulate_live_capture import camera_jpeg, check_android, media_fingerprint, verify_pair

    guest = card.guest
    editor = report['features']['live_capture_trial']['photo_editor']
    action = int(editor['action'],16)
    selected = int(editor['selected_property'],16)
    guest.seed(selected)
    Context.set(guest,selected,PHOTO.key)
    playback_route = {}
    if existing_menu is not None:
        from live_retouch_menu import enter_retouch
        action, route = enter_retouch(guest,PHOTO.key,action)
        playback_route['playback_route'] = route
    player = FrameSave(guest,report,existing_menu=existing_menu)
    menu = report['features'].get('menu_framework') or report['features']['shutter_sound']
    preview = []
    returned = []
    page = int(editor['fallback_page'],16)
    saving_from_menu = False
    def ui_result(value):
        guest.u.reg_write(UC_ARM_REG_R0,value)
        guest.u.reg_write(UC_ARM_REG_PC,guest.u.reg_read(UC_ARM_REG_LR))
    def select(cpu,*_):
        key = cpu.reg_read(UC_ARM_REG_R0)
        if saving_from_menu and key == 0x3d19:
            address, size = guest.properties[key]
            cpu.mem_write(address, cpu.reg_read(UC_ARM_REG_R1).to_bytes(size,'little'))
            ui_result(1)
            return
        if key!=selected:
            raise ValueError('Unexpected playback property')
        Context.set(guest,selected,cpu.reg_read(UC_ARM_REG_R1))
        ui_result(1)
    def refresh(*_):
        if saving_from_menu:
            return  # let the stock refresh choose the file and playback page
        address,length = guest.properties[selected]
        preview.append(int.from_bytes(guest.u.mem_read(address,length),'little'))
        ui_result(0)
    def return_to_menu(cpu,*_):
        nonlocal page
        family, number = cpu.reg_read(UC_ARM_REG_R0), cpu.reg_read(UC_ARM_REG_R1)
        returned.append((family, number))
        if saving_from_menu and family == 3:
            page = FULL_SCREEN + 44 * (number - 1)
        ui_result(1)
    guest.u.mem_write(int(editor['busy_callback_slot'],16),bytes(4))
    for address,callback in ((0x10465990,select),(0x1051d0d4,refresh),
                             (0x1046109a,lambda *_:ui_result(page)),(0x1045f732,return_to_menu)):
        guest.u.hook_add(UC_HOOK_CODE,callback,begin=address,end=address)
    def armed():
        return int.from_bytes(guest.u.mem_read(state+worker.ARM,4),'little')
    start_mode = 0 if cold and existing_menu is None else 2
    def open_editor():
        previous = card.scratch
        live = report['features']['live_capture_trial']
        card.scratch=state+live.get('link_gui_buffer_offset',cap.LINK_STATE+40)
        try:
            guest.call(action,limit=25_000_000+256*media.movie.stat().st_size)
        finally:
            card.scratch=previous
    if cold:
        name,record = cold
        for fault in ('missing','truncated','checksum','replaced JPEG','replaced MP4'):
            if fault=='truncated':
                card.outputs[name]=io.BytesIO(record[:-1])
            elif fault=='checksum':
                card.outputs[name]=io.BytesIO(record[:-1]+bytes([record[-1]^1]))
            elif fault.startswith('replaced'):
                card.outputs[name]=io.BytesIO(record)
                item=PHOTO if fault.endswith('JPEG') else MOVIE
                original=card.paths[item.card_path]
                data=bytearray(original[1].getvalue())
                data[-5]^=1
                card.paths[item.card_path]=(original[0],io.BytesIO(data))
            open_editor()
            if preview or armed()!=start_mode or card.files or service.pending:
                raise ValueError(f'Cold edit accepted {fault} or left files open')
            if fault.startswith('replaced'):
                card.paths[item.card_path]=original
        card.outputs[name]=io.BytesIO(record)
    if armed()!=start_mode:
        raise ValueError('Capture did not leave repeat shooting enabled')
    open_editor()
    address,length = guest.properties[selected]
    if (armed()!=start_mode or preview!=[MOVIE.key] or returned!=[(3,49)] or
            int.from_bytes(guest.u.mem_read(address,length),'little')!=PHOTO.key):
        raise ValueError('Rejected playback did not restore the photo, Retouch and repeat shooting')
    preview.clear()
    page = 0
    if editor.get('checks_full_screen_rejection'):
        from z30_extensions.features.live_photo_editor import FULL_SCREEN
        page=FULL_SCREEN
        metadata=0xc2014930  # player-owned buffer observed in the system emulator
        guest.map(metadata,12)
        guest.u.hook_add(UC_HOOK_CODE,lambda *_:ui_result(metadata),begin=0x1043f00c,end=0x1043f00c)
        for key in (MOVIE.key, MOVIE.key+32):
            guest.u.mem_write(metadata,struct.pack('<I6xH',key,0x108))
            returned.clear()
            open_editor()
            if key==MOVIE.key:
                if (armed()!=start_mode or returned[-1:]!=[(3,49)] or
                        int.from_bytes(guest.u.mem_read(address,length),'little')!=PHOTO.key):
                    raise ValueError('Full-screen rejection did not restore the original photo and mode')
            else:
                if returned or armed()!=3 or int.from_bytes(guest.u.mem_read(address,length),'little')!=MOVIE.key:
                    raise ValueError('Unrelated cached player verdict cancelled a valid edit')
                scan_body_key(guest,worker.HALF,0,0,0)
                scan_body_key(guest,0,worker.HALF,0,0)
                Context.set(guest,selected,PHOTO.key)
        guest.u.mem_write(metadata,struct.pack('<I6xH',MOVIE.key,4))
        preview.clear()
    open_editor()
    if preview!=[MOVIE.key] or armed()!=3:
        raise ValueError(f'Photo editor did not open this capture: {preview}, {armed()}')
    event = int(menu['functions']['live_event'],16)
    if existing_menu is None:
        guest.call(event,(state,0,0,worker.MOVIE))
    else:
        if scan_body_key(guest,0,0,worker.MOVIE,0)[3]!=worker.MOVIE:
            raise ValueError('The Live handler consumed the stock red button in playback')
        scan_body_key(guest,0,0,0,worker.MOVIE)
    if armed()!=3 or any(guest.u.mem_read(state+worker.ACTIVE,4)):
        raise ValueError('Red button started another recording during cover selection')

    cancelled = []
    if not cold and report['features']['live_capture_trial'].get('cover_cancel_inputs'):
        from z30_extensions.features.live_red_button import PLAY
        prior_files = set(card.outputs)
        notifications = len(service.events)
        for before,gesture in ((2,'playback'),(0,'half-press'),(0,'playback'),(2,'half-press')):
            if cancelled:
                # The user selects the format/Off, then browses back to the photo.
                live_arm = int(menu['functions']['live_arm'],16)
                guest.call(live_arm,(state,before))
                Context.set(guest,selected,PHOTO.key)
                guest.call(action)
            # A held switch or another control must not spend the edit.
            scan_body_key(guest,worker.HALF,worker.HALF,PLAY,PLAY)
            if armed()!=3:
                raise ValueError('Already-held controls ended cover selection')
            sw0,sw1 = (0,PLAY) if gesture=='playback' else (worker.HALF,0)
            words = scan_body_key(guest,sw0,0,sw1,0)
            if words!=(sw1,0,sw1,sw1,0):
                raise ValueError(f'Cancel altered original button event: {words}')
            scan_body_key(guest,0,sw0,0,sw1)
            if before==0:
                scan_body_key(guest,0,0,worker.MOVIE,0)
            if (armed()!=before or any(guest.u.mem_read(state+worker.ACTIVE,4)) or
                    set(card.outputs)!=prior_files or service.pending or len(service.events)!=notifications):
                raise ValueError('Cancelled edit started a capture, exported a file or lost the prior setting')
            cancelled.append(dict(input=gesture,restored=before))
        # Model selecting the original photo in playback again; its take is
        # still the one recorded before cancellation.
        Context.set(guest,selected,PHOTO.key)
        guest.call(action)
        if armed()!=3 or preview[-1]!=MOVIE.key:
            raise ValueError('Returning to the original photo could not reopen its movie')

    times,previews = read_clip(media.movie)
    if existing_menu is not None:
        before = bytes(guest.u.mem_read(player.record,12))
        denied = player.save(MOVIE.key,0,ordinal=1,player_state=0)
        if (denied['status'] != 5 or denied['player_state'] != 0 or denied['jobs'] or
                denied['decode_ordinals'] or bytes(guest.u.mem_read(player.record,12)) != before or armed()!=3):
            raise ValueError('Inactive player changed the cover or left the edit')
        playback_route['inactive_player_refused_save'] = True
    def save_checked(cover,index, *, delayed_write=False):
        nonlocal page, saving_from_menu
        card.add_items([(cover,io.BytesIO())])
        jpeg = io.BytesIO()
        def decode(ordinal):
            with av.open(str(media.movie)) as stream:
                frame = next(f for i,f in enumerate(stream.decode(video=0),1) if i==ordinal)
                jpeg.write(camera_jpeg(frame.to_image()))
        if existing_menu is not None:
            from live_player_navigation import select_cover_frame
            steps = playback_route.setdefault('frame_steps', [])
            steps.append(select_cover_frame(player, preview[-1], times, index, visit_end=not steps))
        activate = None
        if existing_menu is not None:
            from live_cover_confirmation import confirm_cover, verify_return_guards
            save_action = int(editor.get('saved_cover_action','0x10520ba3'),16)
            page = FULL_SCREEN + 44 * 22
            original_page_count = len(returned)
            original_previews = len(preview)
            if 'saved_cover_action' in editor and 'return_guards' not in playback_route:
                playback_route['return_guards'] = verify_return_guards(guest, state, save_action, MOVIE.key, cover)
                if len(preview) != original_previews or len(returned) != original_page_count:
                    raise ValueError('A rejected cover return changed the displayed page')
            def activate():
                def card_task():
                    if not delayed_write:
                        service.write_cover(cover.card_path,jpeg.getvalue())
                def describe_cover(key):
                    if key != cover.key:
                        raise ValueError('Stock playback requested a different file after saving the cover')
                    data = card.paths[cover.card_path][1].getvalue()
                    with Image.open(io.BytesIO(data)) as image:
                        image.load()
                        if image.format != 'JPEG':
                            raise ValueError('Stock playback requested a file with no JPEG image')
                        thumb_dir = image.getexif().get_ifd(-1)  # Exif IFD1
                        start = 6 + thumb_dir[513]  # TIFF starts after the Exif identifier
                        embedded = image.info['exif'][start:start + thumb_dir[514]]
                        image.thumbnail((160,120))
                        with Image.open(io.BytesIO(embedded)) as thumb:
                            if (thumb.size != image.size or
                                    max(ImageStat.Stat(ImageChops.difference(thumb, image)).rms) > 12):
                                raise ValueError('The embedded cover thumbnail differs from its selected frame')
                    preview.append(key)
                confirm_cover(guest, MOVIE.key, save_action, lambda:page, card_task, card.items, describe_cover)
        saving_from_menu = activate is not None
        try:
            job = player.save(MOVIE.key,cover.key,ordinal=index+1,next_ordinal=len(times),decode_frame=decode,
                              queued=existing_menu is not None, use_player_position=existing_menu is not None,
                              activate=activate)
        finally:
            saving_from_menu = False
        if existing_menu is not None:
            if job['player_state'] != 3 or len(job['jobs']) != 1 or job['decode_ordinals'] != [index+1]:
                raise ValueError('Queued player command did not save the selected frame exactly once')
            playback_route.setdefault('queued_save_ordinals', []).append(index+1)
            picked = guest.call(0x10465984,(selected,))
            new_preview = preview[original_previews:]
            show_cover = 'saved_cover_action' in editor and not delayed_write
            visits = returned[original_page_count:]
            if (visits != [(3,57),(3,23)] + ([(3,1)] if show_cover else []) or
                    picked != (cover.key if show_cover else MOVIE.key) or
                    new_preview != ([cover.key] if show_cover else [])):
                raise ValueError(f'Incorrect selection after closing Edit video: {picked:#x}, {new_preview}, {visits}')
            playback_route.setdefault('save_return', []).append(dict(selected=picked, refresh=new_preview,
                                                                     delayed_write=delayed_write, pages=visits))
        if job['status'] or job['record'][1:]!=(cover.key,MOVIE.key) or armed()!=start_mode:
            raise ValueError(f'Cover save failed to restore red-button shooting: {job}, {armed()}')
        if activate is None or delayed_write:
            service.write_cover(cover.card_path,jpeg.getvalue())
            if delayed_write and (guest.call(0x10465984,(selected,)) != MOVIE.key or len(preview) != original_previews):
                raise ValueError('Late card completion moved playback after the menu returned')
        names = [e[2] for e in card.card_events if e[0]=='rename']
        expected_exts={'android':['.JPG'],'iphone':['.MOV','.JPG'],'both':['.JPG','.MOV','.JPG']}
        if [PureWindowsPath(n).suffix for n in names]!=expected_exts[expected_format]:
            raise ValueError(f'Cover edit did not publish the selected {expected_format} format: {names}')
        paths = []
        for name in names:
            path = destination.joinpath('reselected',*PureWindowsPath(name).parts[1:])
            path.parent.mkdir(parents=True,exist_ok=True)
            path.write_bytes(card.outputs[name].getvalue())
            paths.append(path)
        formats=[]
        if expected_format in ('android','both'):
            android=paths[0]
            check_android(android.read_bytes(),jpeg.getvalue(),media.movie.read_bytes(),'huawei')
            if match_camera_cover(android,previews)!=index:
                raise ValueError('The Android cover does not show the selected frame')
            formats.append('Android')
        if expected_format in ('iphone','both'):
            mov,jpg=paths[-2:]
            verify_pair(jpg,mov,times[index])
            if match_camera_cover(jpg,previews)!=index or media_fingerprint(mov)!=media_fingerprint(media.movie):
                raise ValueError('Reselection changed the source movie or exported the wrong cover')
            formats.append('iPhone')
        return jpeg.getvalue(),paths,formats

    cover = CardItem(108,'NIKON',12,'DSC_',0)
    index = 31
    jpeg,paths,formats = save_checked(cover,index)
    # Re-enter through the newly saved DCF photo, including after a cold
    # lookup. The original shutter history never contains this JPEG key.
    reopened = None
    if report['features']['live_capture_trial'].get('edited_cover_link'):
        edited_link = f'A:\\DCIM\\R{cover.key>>5:07X}.WLL'
        if edited_link not in card.outputs:
            raise ValueError('The newly saved cover has no playback association')
        previous_refreshes=len(preview)
        if existing_menu is None or 'saved_cover_action' not in editor:
            Context.set(guest,selected,cover.key)
        open_editor()
        expected_packed = 256+['android','iphone','both'].index(expected_format)
        if (preview[previous_refreshes:]!=[MOVIE.key] or armed()!=3 or
                int.from_bytes(guest.u.mem_read(state+cap.EDIT_PREF,4),'little')!=expected_packed):
            raise ValueError('The newly saved cover could not reopen its own movie and format')
        second = CardItem(108,'NIKON',13,'DSC_',0)
        second_index=5
        second_jpeg,second_paths,_ = save_checked(second,second_index)
        second_link=f'A:\\DCIM\\R{second.key>>5:07X}.WLL'
        if second_link not in card.outputs:
            raise ValueError('The second edit did not create a link for its own cover')
        if not cold and existing_menu is not None and 'saved_cover_action' in editor and expected_format == 'both':
            open_editor()
            if preview[-1] != MOVIE.key or armed() != 3:
                raise ValueError('The second saved photo did not reopen its movie')
            delayed = CardItem(108,'NIKON',14,'DSC_',0)
            save_checked(delayed, 0, delayed_write=True)
        reopened = dict(selected_frame=second_index,seconds=float(times[second_index]),
                        files=[p.relative_to(destination).as_posix() for p in second_paths])
        for key,name,data in [('photo',cover.card_path,jpeg),
                              ('second_photo',second.card_path,second_jpeg),
                              ('link',edited_link,card.outputs[edited_link].getvalue())]:
            path = destination.joinpath('reselected',*PureWindowsPath(name).parts[1:])
            path.parent.mkdir(parents=True,exist_ok=True)
            path.write_bytes(data)
            reopened[key]=path.relative_to(destination).as_posix()
    if cold:
        return dict(**playback_route,selected_frame=index,frames=len(times),complete_audio_and_video=True,
                    restored_off=start_mode==0,formats=formats,reopened_cover=reopened,
                    rejected=['missing record','short record','bad checksum','replaced JPEG','replaced MP4'])
    # Exercise the ordinary entry immediately after the edit. The scheduler
    # receives a fresh capture request in this same firmware state.
    posted = []
    def post(cpu,*_):
        posted.append(cpu.reg_read(UC_ARM_REG_R1))
        ui_result(0)
    guest.u.hook_add(UC_HOOK_CODE,post,begin=0x10199cdc,end=0x10199cdc)
    if cancelled:
        Context.set(guest,selected,PHOTO.key)
        guest.call(action)
        if armed()!=3:
            raise ValueError('Could not reopen the edit after saving its first replacement')
        scan_body_key(guest,0,0,PLAY,0)
        scan_body_key(guest,0,0,0,PLAY)
    if return_to_shooting is not None:
        return_to_shooting()
    scan_body_key(guest,0,0,worker.MOVIE,0)
    if not any(guest.u.mem_read(state+worker.ACTIVE,4)) or posted!=[1]:
        raise ValueError('Red button failed to queue another take after the saved cover')
    return dict(**playback_route,selected_frame=index, original_frame=media.shutter_frame, seconds=float(times[index]),
                frames=len(times), complete_audio_and_video=True, repeat_shooting_restored=True,
                next_capture_queued=True, rejected_playback_returned_to_retouch=True,
                cancelled_without_writing=cancelled,
                capture_queued_after_cancel=bool(cancelled),reopened_cover=reopened,
                files=[p.relative_to(destination).as_posix() for p in paths])
