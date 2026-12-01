"""Exercise the released Live card from a menu choice through automatic card publication."""
import argparse
import hashlib
import io
import json
import struct
import sys
from pathlib import Path, PureWindowsPath


def simulate(args):
    sys.path.insert(0, str(args.sd_checkout.resolve()/'src'))
    from z30_extensions import card, live_preferences
    from z30_extensions.build import build
    from z30_extensions.container import extract_eg
    from z30_extensions.features import live_capture as live, live_movie_worker as w
    from z30_extensions.features.card.ready_banner import VIEW_KIND, UI_SERVICE_PHASE, OVERLAY_BUSY
    from native_runtime import Context, RAM, STACK, STOP
    from live_button_card import MOVIE, PHOTO, ShutterSensor, scan_body_key, compare_playback_key, verify_cover_edit
    from native_live_auto import CoverCardService
    from native_live_playback import PlaybackCard
    from simulate_live_capture import VirtualCamera
    from live_media_checks import check_android, media_fingerprint, verify_pair
    from live_photo_export import read_clip, match_camera_cover
    from unicorn import UC_HOOK_CODE
    from unicorn.arm_const import (UC_ARM_REG_R0, UC_ARM_REG_R1, UC_ARM_REG_R4, UC_ARM_REG_R5,
                                   UC_ARM_REG_R6, UC_ARM_REG_LR, UC_ARM_REG_PC, UC_ARM_REG_SP)
    # The preference store is provided by the SD branch, whose menu layout is different.
    sys.path.insert(0, str(args.sd_checkout.resolve()/'tools'))
    from verify_sound_settings import Fixture
    stock = extract_eg(args.stock.read_bytes())
    resident = card.build_resident(stock)
    blob = args.patch.read_bytes()
    package = card.parse(blob)
    rebuilt, _ = card.build_card(stock, 'live-photo', resident, build_tag=args.build_tag)
    if card.pack(rebuilt) != blob:
        raise ValueError('Firmware source and build tag do not reproduce this card')
    base = 0xc2c70000
    _, report = build(stock, 'live-photo', card=True, tail_base=base, resident=resident.symbols,
                      resident_id=resident.identity, build_tag=args.build_tag)
    class GuestMemory:
        def __init__(self,guest):
            self.guest = guest

        def address(self, address):
            if card.BASE <= address-card.DRAM_ALIAS < card.DRAM_END:
                return address-card.DRAM_ALIAS
            return address

        def read(self, address, size):
            address = self.address(address)
            self.guest.map(address, size)
            return bytes(self.guest.u.mem_read(address,size))

        def write(self, address, data):
            self.guest.u.mem_write(self.address(address), bytes(data))

    def fresh_menu(settings):
        guest = Fixture(stock,resident.image,report,settings,initialize=False)
        # Keep camera state separate from the simulated filesystem's descriptors.
        guest.alloc = 0x53000000
        guest.map(guest.alloc,0x100000)
        guest.map(base,len(package.tail))
        card.load(package,GuestMemory(guest),base,resident.identity)
        def register(cpu,address,*_):
            arg = cpu.reg_read(UC_ARM_REG_R0)
            if address in (0x10199d78,0x10219876):
                cpu.mem_write(arg,struct.pack('<I',1 if address==0x10199d78 else 2))
            guest.ret(0)
        for address in (0x10199d78,0x10219876,0x10199cd6,guest.f['page_return']&~1):
            guest.u.hook_add(UC_HOOK_CODE,register,begin=address,end=address)
        guest.seed(w.MOVIE_FILE_TYPE)
        Context.set(guest,w.MOVIE_FILE_TYPE,w.MP4)
        guest.state = guest.call(guest.f['ensure'])
        if guest.state!=guest.alloc:
            raise ValueError('Menu failed to initialize')
        return guest

    def choose(guest,row):
        page = guest.state+report['features']['menu_framework']['page_offsets'][str(live.PAGE_INDEX)]
        guest.u.mem_write(page+22,struct.pack('<HH',row,0))
        guest.call(guest.f['bitrate_action'],(page,))

    g = fresh_menu({})
    u = g.u
    args.output.mkdir(parents=True, exist_ok=False)
    media = VirtualCamera(args.output)
    body = {'owner': 0}
    sensor = ShutterSensor(g,body)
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
        elif address == 0x10061034:
            body['owner'] = second
        elif address == w.SLOT:
            value = body['owner'] if arg==0x45 else 0
        elif address == 0x10209b42:
            media.command(arg)
        elif address in (0x10199e4e,0x101894b0):
            value = 1
        elif address == 0x101e38fc:
            pending_scan = True
        g.ret(value)
    native = (0x10199cdc,0x10351876,0x10348b18,0x10594aa8,0x10061034,0x10209b42,
              0x10199e4e,0x10199e0a,0x101894b0,0x101e38fc)
    capture_hooks = [hook(addr,service) for addr in native]
    state = g.state+report['features']['live_capture_trial']['state_offset']
    def red():
        down = scan_body_key(g,0,0,live.REC,0)
        up = scan_body_key(g,0,0,0,live.REC)
        return down[3],up[4]
    selected = live_preferences.FORMATS.index(args.format)
    choose(g,selected+1)
    if red() != (live.REC,live.REC) or posts:
        raise ValueError('Choosing a format changed the stock red button')
    choose(g,0)
    if red() != (0,0) or posts != [(state+w.TASK,1)]:
        raise ValueError('Live red button failed to post exactly one capture')
    task,flags = posts.pop()
    handler = word(task+44)
    if handler != (g.f['live_task_dispatch']|1) or flags & word(task+48) != flags:
        raise ValueError('The registered task cannot accept this button event')
    # Pause at native sleeps so the scanner and recorder interrupt can run on
    # their own stacks without re-entering Unicorn or changing the worker's stack.
    capture_hooks.append(hook(w.SLEEP,lambda cpu,*_:cpu.emu_stop()))
    u.reg_write(UC_ARM_REG_SP,STACK+0xb0000)
    u.reg_write(UC_ARM_REG_LR,STOP|1)
    u.reg_write(UC_ARM_REG_R0,flags)
    pc = handler
    for _ in range(60):
        u.emu_start(pc|1,STOP,count=1000000)
        pc = u.reg_read(UC_ARM_REG_PC)
        if pc == STOP:
            break
        if pc != w.SLEEP:
            raise ValueError(f'Worker did not reach a modeled sleep ({pc:#x})')
        media.advance(u.reg_read(UC_ARM_REG_R0))
        pc = u.reg_read(UC_ARM_REG_LR)
        saved = u.context_save()
        if pending_scan:
            pending_scan = False
            sensor.count_to(media.frames)
            current,previous,event = RAM+0xef000,RAM+0xef080,RAM+0xef100
            put(current,0)
            put(previous,0)
            for register,val in ((UC_ARM_REG_R4,current),(UC_ARM_REG_R5,previous),(UC_ARM_REG_R6,event)):
                u.reg_write(register,val)
            g.block(0x101e338c,0x101e3396)
            if word(event+16) & w.SHUTTER:
                sensor.allocate()
                media.shutter()
        if media.events and media.events[-1]['event']=='stop' and body['owner']:
            g.call(body['owner'],(0x04100045,RAM+0xef300))
            body['owner'] = 0
        u.context_restore(saved)
        u.reg_write(UC_ARM_REG_R0,0)
    if pc != STOP or modes != [1,0] or word(state+w.ACTIVE) or word(state+w.READY)!=1:
        raise ValueError(f'Capture failed to return to photo mode ({pc:#x}, {modes}, {media.events})')
    generation,photo,movie = struct.unpack('<3I',u.mem_read(state+live.SHUTTER_FRAME,12))
    if not generation or (photo,movie)!=(PHOTO.key,MOVIE.key) or g.opened:
        raise ValueError('The worker did not associate its new photo and movie')
    for h in capture_hooks+g.file_hooks:
        u.hook_del(h)
    card_io = PlaybackCard(stock,resident.image,report,[(MOVIE,io.BytesIO(media.movie.read_bytes())),
                           (PHOTO,io.BytesIO())],g)
    card_io.output_fds = (5,6)
    try:
        card_service = CoverCardService(card_io,report,g.state)
        card_service.write_cover(PHOTO.card_path,media.photo.read_bytes())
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
        link = f'A:\\DCIM\\R{PHOTO.key>>5:07X}.WLL'
        link_path = args.output.joinpath(*PureWindowsPath(link).parts[1:])
        link_path.write_bytes(card_io.outputs[link].getvalue())
        controls = compare_playback_key(g,Context(stock,stock),state)
        sensor.detach()
        u.mem_write(VIEW_KIND,b'\x03')
        for address in (0x10351876,0x10348b18,w.SLOT):
            hook(address,service)
        selection = verify_cover_edit(card_io,card_service,report,state,media,args.output,args.format,
                                      existing_menu=g.state,return_to_shooting=lambda:u.mem_write(VIEW_KIND,b'\0'))
    finally:
        card_io.detach_services()
    times,previews = read_clip(media.movie)
    index = match_camera_cover(media.photo,previews)
    if index!=media.shutter_frame or len(times)!=media.frames:
        raise ValueError('JPEG and movie do not show the same take')
    streams = media_fingerprint(media.movie)
    if args.format in ('android','both'):
        check_android(files[0].read_bytes(),media.photo.read_bytes(),media.movie.read_bytes(),'huawei')
    if args.format in ('iphone','both'):
        verify_pair(files[-1],files[-2],times[index])
        if match_camera_cover(files[-1],previews)!=index or media_fingerprint(files[-2])!=streams:
            raise ValueError('Published iPhone pair changed the recording or cover')
    # A new CPU and RAM receive only the saved card preferences and original
    # media/link. Change the next shooting format before opening the old photo.
    cold = fresh_menu(dict(g.files))
    offset = report['features']['live_capture_trial']['state_offset']
    if (cold.word(offset+w.ARM),cold.word(offset+live.FORMAT),cold.word(offset+live.TAKE))!=(2,selected,0):
        raise ValueError('Fresh startup did not recover menu settings with an empty take history')
    next_format = (selected+1)%len(live_preferences.FORMATS)
    choose(cold,next_format+1)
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
    return dict(package_sha256=hashlib.sha256(blob).hexdigest(),format=args.format,events=media.events,
                registered_task=hex(handler),mode_transitions=modes,elapsed_ms=media.elapsed_ms,
                cover_frame=index,decoded=streams,files=names,playback_button=controls,cover_edit=selection,restart=reopened)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ('sd-checkout','stock','patch','output'):
        parser.add_argument('--'+name,type=Path,required=True)
    parser.add_argument('--build-tag',required=True)
    parser.add_argument('--format',choices=('android','iphone','both'),default='both')
    args = parser.parse_args()
    result = simulate(args)
    (args.output/'capture.json').write_text(json.dumps(result,indent=2)+'\n',encoding='utf-8')
    print(json.dumps(result,indent=2))
