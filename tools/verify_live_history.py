"""Record two synthetic movies on one guest, then edit their key photos out of order."""
import argparse
import io
import json
import shutil
import struct
import tempfile
from pathlib import Path, PureWindowsPath

import av
from unicorn.arm_const import UC_ARM_REG_R0, UC_ARM_REG_R1

from simulate_live_capture import (VirtualCamera, check_android, match_camera_cover,
                                   media_fingerprint, read_clip, read_live_build, verify_pair)
from build_live_capture_trial import verify_worker
from native_live_auto import CoverCardService
from native_live_frame_save import FrameSave, verify_history_records
from native_live_playback import CardItem, PlaybackCard
from verify_sound_settings import Fixture
from native_runtime import Context, RAM
from unicorn import UC_HOOK_CODE
from z30_extensions import live_preferences
from z30_extensions.platform.z30_120 import StockImage


def simulate_history(stock,image,report,out,prior_movie=None):
    prefs=report['offline_format_preferences']
    path='A:\\'+live_preferences.FILENAME
    files={}
    guest=Fixture(stock,image,report,files,initialize=False)
    def disk(item):
        p=out.joinpath(*PureWindowsPath(item.card_path).parts[1:])
        p.parent.mkdir(parents=True,exist_ok=True)
        return p
    movies=[]
    takes=[]
    def publish(card,service,movie,cover,index,fmt,layout):
        src=disk(movie)
        times,previews=read_clip(src)
        jpeg=disk(cover).read_bytes()
        if not service.write_cover(cover.card_path,jpeg):
            raise ValueError('Firmware did not publish the closed camera JPEG')
        has_android = fmt in ('android', 'both')
        has_apple = fmt in ('iphone', 'both')
        names=[e[2] for e in card.card_events if e[0]=='rename']
        if (card.opened_paths!=[cover.card_path,movie.card_path]*(int(has_apple)+int(has_android))
                or len(names)!=2*int(has_apple)+int(has_android) or card.files):
            raise ValueError('Wrong source capture, file count, or unclosed resource')
        for name in names:
            with out.joinpath(*PureWindowsPath(name).parts[1:]).open('xb') as dest:
                dest.write(card.outputs[name].getvalue())
        identifier = None
        if has_apple:
            mov,jpg=[out.joinpath(*PureWindowsPath(n).parts[1:]) for n in names[-2:]]
            if match_camera_cover(jpg,previews)!=index or media_fingerprint(mov)!=media_fingerprint(src):
                raise ValueError('Exported key photo or complete recording differs from its source')
            identifier=verify_pair(jpg,mov,times[index])
        if has_android:
            check_android(card.outputs[names[0]].getvalue(),jpeg,src.read_bytes(),layout)
            packed = out.joinpath(*PureWindowsPath(names[0]).parts[1:])
            if match_camera_cover(packed, previews) != index:
                raise ValueError('Android cover differs from the selected movie frame')
        return dict(movie=movie.card_path,frame=index,seconds=float(times[index]),
                    format=fmt,layout=layout,files=names,identifier=identifier)
    fixed_layout = 'photo_editor' in report['features']['live_capture_trial']
    for i,(fmt,layout,press,fps) in enumerate((('both','huawei',520,'30000/1001'),
                                              ('iphone','huawei' if fixed_layout else 'google',260,'24000/1001'))):
        camera=VirtualCamera(out,press,fps)
        movie=CardItem(107,'NIKON',379+2*i,'VID_',6)
        photo=CardItem(107,'NIKON',movie.number+1,'DSC_',0)
        camera.movie_item,camera.photo_item=movie,photo
        camera.movie,camera.photo=disk(movie),disk(photo)
        pref=next(p for p in prefs if (p['output'],p['layout'])==(fmt,layout))
        repeat='repeat_row' in report['features']['live_capture_trial']
        if i:
            guest.attach_file_services()
        if i and repeat:
            # Change only the output preferences between the two captures.
            # Execute the real menu handlers while modeling the UI redraw.
            handles=[guest.u.hook_add(UC_HOOK_CODE, lambda *args: guest.ret(0),begin=a,end=a)
                     for a in (guest.f['bitrate_labels']&~1,0x1045f732,0x1045d54c)]
            try:
                for row in ((2,2) if fixed_layout else (2,2,3)):
                    guest.u.mem_write(RAM+0x6000+22,struct.pack('<HH',0,row))
                    guest.call(guest.f['bitrate_action'],(RAM+0x6000,))
            finally:
                for h in handles:
                    guest.u.hook_del(h)
            if files[path]!=bytes.fromhex(pref['record']):
                raise ValueError('Menu did not persist the settings for the second take')
        else:
            files[path]=bytes.fromhex(pref['record'])
        try:
            verify_worker(stock,image,report,camera,guest,layout,files[path],reuse_task=bool(i),repeat_mode=repeat)
        finally:
            if camera.container is not None:
                camera.container.close()
        times,previews=read_clip(camera.movie)
        shutter_index=match_camera_cover(camera.photo,previews)
        captured=report['modeled_video_capture']
        if shutter_index!=camera.shutter_frame or shutter_index!=captured['shutter']['recorder_display_index']:
            raise ValueError('Shutter JPEG and recorder disagree about the exposure frame')
        card=PlaybackCard(stock,image,report,[(movie,io.BytesIO(camera.movie.read_bytes())),
                                              (photo,io.BytesIO())],guest=guest)
        card.output_fds=(5,6)
        try:
            default=publish(card,CoverCardService(card,report),movie,photo,shutter_index,fmt,layout)
        finally:
            card.detach_services()
        movies.append(movie)
        takes.append(dict(captured['take'],movie=movie.card_path,shutter_jpeg=photo.card_path,
                          shutter_frame=shutter_index,shutter_seconds=float(times[shutter_index]),default_export=default))
    expected_revision=takes[0]['generation']+2
    if takes[1]['generation']!=expected_revision:
        raise ValueError('Second capture did not immediately follow the first one')
    covers=[CardItem(108,'NIKON',i,'DSC_',0) for i in (11,12,13)]
    card=PlaybackCard(stock,image,report,[(m,io.BytesIO(disk(m).read_bytes())) for m in movies]
                      +[(c,io.BytesIO()) for c in covers],guest=guest)
    card.output_fds=(5,6)
    service=CoverCardService(card,report)
    player=FrameSave(guest,report)
    selections=[]
    live = report['features']['live_capture_trial']
    if fixed_layout:
        editor = live['photo_editor']
        guest.state = guest.call(guest.f['get'])
        prop = int(editor['selected_property'],16)
        guest.seed(prop)
        # Model the playback UI's property write and refresh. The getter,
        # photo-to-movie lookup, worker arming and frame job run in firmware.
        preview = []
        ui_page = 0
        reopened = []
        def refresh(*_):
            address, length = guest.properties[prop]
            preview.append(int.from_bytes(guest.u.mem_read(address,length),'little'))
            guest.ret(0)
        back = guest.u.hook_add(UC_HOOK_CODE, refresh, begin=0x1051d0d4,end=0x1051d0d4)
        def write_selection(cpu,*_):
            if cpu.reg_read(UC_ARM_REG_R0) != prop:
                raise ValueError('Editor attempted to change an unrelated property')
            Context.set(guest, prop, cpu.reg_read(UC_ARM_REG_R1))
            guest.ret(1)
        setter = guest.u.hook_add(UC_HOOK_CODE, write_selection, begin=0x10465990,end=0x10465990)
        def reopen(cpu,*_):
            reopened.append((cpu.reg_read(UC_ARM_REG_R0), cpu.reg_read(UC_ARM_REG_R1)))
            guest.ret(1)
        page_hook = guest.u.hook_add(UC_HOOK_CODE, lambda *_: guest.ret(ui_page), begin=0x1046109a,end=0x1046109a)
        reopen_hook = guest.u.hook_add(UC_HOOK_CODE, reopen, begin=0x1045f732,end=0x1045f732)
        busy = False
        busy_hook = None
        if 'busy_callback_slot' in editor:
            slot = int(editor['busy_callback_slot'],16)
            original_callback = bytes(guest.u.mem_read(slot,4))
            guest.u.mem_write(slot,struct.pack('<I',0x10565247))
            busy_hook = guest.u.hook_add(UC_HOOK_CODE, lambda *_: guest.ret(int(busy)), begin=0x10565246,end=0x10565246)
        try:
            def edit_photo(key):
                Context.set(guest,prop,key)
                guest.call(int(editor['action'],16))
                return guest.word(live['state_offset'])
            if edit_photo(covers[0].key) == 3:
                raise ValueError('An unrelated photo armed a cover edit')
            first_photo = CardItem(107,'NIKON',movies[0].number+1,'DSC_',0)
            if busy_hook is not None:
                busy = True
                initial_arm = guest.word(live['state_offset'])
                if edit_photo(first_photo.key) != initial_arm or preview or reopened:
                    raise ValueError('Busy playback changed the pending edit or left the picture editor')
                address, length = guest.properties[prop]
                if int.from_bytes(guest.u.mem_read(address,length),'little') != first_photo.key:
                    raise ValueError('Busy playback replaced the selected photo')
                busy = False
            if 'fallback_page' in editor:
                ui_page = int(editor['fallback_page'], 16)
                address, length = guest.properties[prop]
                if (edit_photo(first_photo.key) != 0 or
                    int.from_bytes(guest.u.mem_read(address,length),'little') != first_photo.key or
                    reopened != [(3,49)] or preview != [movies[0].key]):
                    raise ValueError('Rejected playback did not restore the photo and its Retouch menu')
                preview.clear()
                ui_page = 0
            if (edit_photo(first_photo.key) != 3 or
                guest.word(live['state_offset']+editor['edit_movie_offset']) != movies[0].key or
                preview != [movies[0].key]):
                raise ValueError(f'First JPEG {first_photo.key:#x} selected {preview}')
            player.save(movies[1].key,covers[0].key,ordinal=1)
            if guest.word(live['state_offset']) != 3 or service.pending:
                raise ValueError('Saving a frame from another movie spent the photo edit')
        finally:
            if busy_hook is not None:
                guest.u.hook_del(busy_hook)
                guest.u.mem_write(slot,original_callback)
            guest.u.hook_del(reopen_hook)
            guest.u.hook_del(page_hook)
            guest.u.hook_del(back)
            guest.u.hook_del(setter)
    for (which,index),cover in zip(((0,39),(1,0),(0,1)),covers):
        movie=movies[which]
        src=disk(movie)
        times,_=read_clip(src)
        def decode(ordinal):
            with av.open(str(src)) as stream:
                frame=next(f for n,f in enumerate(stream.decode(video=0),1) if n==ordinal)
                frame.to_image().save(disk(cover),quality=95)
        job=player.save(movie.key,cover.key,ordinal=index+1,next_ordinal=len(times),decode_frame=decode)
        if job['status'] or job['record'][1:]!=(cover.key,movie.key):
            raise ValueError('Native playback did not accept the requested JPEG')
        fmt = takes[1]['output'] if fixed_layout and not selections else takes[which]['output']
        selections.append(publish(card,service,movie,cover,index,fmt,takes[which]['layout']))
        if fixed_layout and len(selections)==1 and guest.word(live['state_offset']) != 0:
            raise ValueError('Saving the matching frame did not finish the explicit edit')
    # An ordinary movie reusing the first number must not inherit its Live output setting.
    replaced=movies[0]
    fd=service.operation(5,path=replaced.card_path,flags=0x301)
    service.operation(6,fd=fd)
    fresh=CardItem(108,'NIKON',14,'DSC_',0)
    card.add_items([(fresh,io.BytesIO())])
    player.save(replaced.key,fresh.key,ordinal=1)
    before=set(card.outputs)
    if service.write_cover(fresh.card_path,disk(covers[-1]).read_bytes()) or set(card.outputs)!=before:
        raise ValueError('Reusing an original movie path created a spurious Live photo')
    cold_selections = []
    live = report['features']['live_capture_trial']
    if 'old_movie_row' in live:
        # Restart with only the card's movie bytes and menu configuration.
        # No guest RAM, capture record, frame marker or task survives.
        cold = Fixture(stock, image, report, dict(files), initialize=False)
        cold.alloc = RAM
        cold.state = cold.call(cold.f['ensure'])
        if cold.state != RAM or cold.word(live['state_offset'] + live['take_record_offset']):
            raise ValueError('Expected a fresh camera with no capture history')
        def menu_service(cpu, address, size, data):
            if address in (0x10199d78, 0x10219876):
                cpu.mem_write(cpu.reg_read(UC_ARM_REG_R0), struct.pack('<I', 9))
            cold.ret(0)
        for addr in (0x10199d78, 0x10219876, 0x10199cd6, cold.f['page_return'] & ~1,
                     cold.f['bitrate_labels'] & ~1, 0x1045f732, 0x1045d54c):
            cold.u.hook_add(UC_HOOK_CODE, menu_service, begin=addr, end=addr)
        def choose(row):
            cold.u.mem_write(RAM+0x6000+22, struct.pack('<HH', 0, row))
            cold.call(cold.f['bitrate_action'], (RAM+0x6000,))
        old_movies = list(movies)
        if prior_movie is not None:
            old_movies[1] = CardItem(109, 'NIKON', 1, 'VID_', 6)
            shutil.copyfile(prior_movie, disk(old_movies[1]))
        movie = old_movies[1]
        if live_preferences.decode(cold.files[path]) != ('iphone','google'):
            raise ValueError('The previous boot did not leave the expected preference on the card')
        choose(2)  # iPhone -> both; use Google for the new Android file
        choose(live['old_movie_row'])
        if cold.word(live['state_offset']) != 3 or cold.word(live['state_offset']+8) != 1:
            raise ValueError('Old movie selection did not start the export task')
        cold.detach_file_services()
        cover = CardItem(108, 'NIKON', 15, 'DSC_', 0)
        cold_card = PlaybackCard(stock, image, report, [(movie, io.BytesIO(disk(movie).read_bytes())),
                                                         (cover, io.BytesIO())], guest=cold)
        cold_card.output_fds = (5, 6)
        cold_service = CoverCardService(cold_card, report)
        cold_player = FrameSave(cold, report)
        # The player may refuse to create a JPEG. A failed or undecodable
        # request must not spend the one-shot or publish another clip's bytes.
        for options in ({'ordinal': 1, 'accepted': False}, {'ordinal': 0}):
            cold_player.save(movie.key, cover.key, **options)
            if cold.word(live['state_offset']) != 3 or cold_card.outputs or cold_service.pending:
                raise ValueError('A rejected old movie frame consumed the edit or queued an export')
        mount = live['state_offset'] + live['card_epoch_offset']
        cold_player.save(movie.key, cover.key, ordinal=1, after_request=lambda: cold.set(mount, cold.word(mount)+1))
        if cold_service.write_cover(cover.card_path, disk(covers[-1]).read_bytes()):
            raise ValueError('An old-movie selection crossed a card change')
        choose(live['old_movie_row'])
        def decode_old(ordinal):
            with av.open(str(disk(movie))) as stream:
                pic = next(frame for n, frame in enumerate(stream.decode(video=0), 1) if n == ordinal)
                pic.to_image().save(disk(cover), quality=95)
        frame_index = min(11, len(read_clip(disk(movie))[0])-1)
        job = cold_player.save(movie.key, cover.key, ordinal=frame_index+1, decode_frame=decode_old)
        if job['status'] or cold.word(live['state_offset']) != 0:
            raise ValueError('Selecting a cover after reboot did not consume the explicit request')
        cold_selections.append(publish(cold_card, cold_service, movie, cover, frame_index, 'both', 'google'))
        ordinary = CardItem(108, 'NIKON', 16, 'DSC_', 0)
        cold_card.add_items([(ordinary, io.BytesIO())])
        cold_player.save(movie.key, ordinary.key, ordinal=1)
        if cold_service.write_cover(ordinary.card_path, disk(cover).read_bytes()):
            raise ValueError('Saving an ordinary JPEG after the edit issued another Live export')
        for changes, fmt, which, number, frame_index in (
                ((2, 3), 'android', 0, 17, 8), ((2,), 'iphone', 1, 18, 0)):
            cold_card.detach_services()
            cold.attach_file_services()
            for row in changes:
                choose(row)
            if live_preferences.decode(cold.files[path]) != (fmt, 'huawei'):
                raise ValueError('Edited movie settings differ from the stored menu selection')
            choose(live['old_movie_row'])
            cold.detach_file_services()
            movie = old_movies[which]
            cover = CardItem(108, 'NIKON', number, 'DSC_', 0)
            cold_card = PlaybackCard(stock, image, report, [(movie, io.BytesIO(disk(movie).read_bytes())),
                                                            (cover, io.BytesIO())], guest=cold)
            cold_card.output_fds = (5, 6)
            cold_service = CoverCardService(cold_card, report)
            job = cold_player.save(movie.key, cover.key, ordinal=frame_index+1, decode_frame=decode_old)
            if job['status'] or cold.word(live['state_offset']):
                raise ValueError('The old movie selection did not finish')
            cold_selections.append(publish(cold_card, cold_service, movie, cover, frame_index, fmt, 'huawei'))
    (out/'history.json').write_text(json.dumps(dict(firmware=report['sha256'],synthetic_media=True,
                      same_guest=True,continuous_capture=repeat,takes=takes,selections=selections,reused_path_rejected=True,
                      cold_boot_selections=cold_selections),indent=2),encoding='utf-8')


if __name__=='__main__':
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('--stock-eg',type=Path,required=True)
    p.add_argument('--build',type=Path,required=True,help='CLI firmware image or offline build directory')
    p.add_argument('--output',type=Path,required=True)
    p.add_argument('--prior-movie', type=Path, help='Copy an existing short MP4 onto the simulated card for the cold-boot test')
    a=p.parse_args()
    stock=StockImage(a.stock_eg.read_bytes()).data
    try:
        image,report=read_live_build(a.build,stock)
    except (OSError,ValueError) as error:
        p.error(str(error))
    if a.output.exists():
        p.error('Choose a new output directory')
    a.output.parent.mkdir(parents=True,exist_ok=True)
    with tempfile.TemporaryDirectory(dir=a.output.parent) as temp:
        out=Path(temp)/'card'
        out.mkdir()
        verify_history_records(stock,image,report)
        if a.prior_movie and ('old_movie_row' not in report['features']['live_capture_trial']
                              or not a.prior_movie.is_file() or a.prior_movie.suffix.lower() != '.mp4'):
            p.error('--prior-movie requires an existing MP4 and a build with old movie selection')
        simulate_history(stock,image,report,out,a.prior_movie)
        out.rename(a.output)
    print('Two captures and three same-session cover selections verified:',a.output)
    if 'old_movie_row' in report['features']['live_capture_trial']:
        print('Three additional cover selections verified after a cold boot.')
