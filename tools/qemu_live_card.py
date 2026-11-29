"""Check both firmware exporters using the mounted guest FAT filesystem."""
import hashlib
import json
import struct
import time
from contextlib import ExitStack, contextmanager


@contextmanager
def card_file(session,name,flags=0):
    reply=session.input(0x102c89c4,[('scratch',0),flags,0],payload=name.encode('ascii')+b'\0')
    fd=int(reply['registers']['r0'],16)
    if fd>=0x80000000:
        raise RuntimeError(f'Guest open failed for {name} ({fd:#x})')
    try:
        yield fd
    finally:
        if int(session.input(0x102c89ee,[fd])['registers']['r0'],16)!=0:
            raise RuntimeError(f'Guest close failed for {name}')


def readback(session,name,buf,prior):
    digest=hashlib.sha256()
    size=0
    local=session.out/prior.name
    with card_file(session,name) as fd, local.open('xb') as output:
        while size<=prior.stat().st_size:
            read=session.input(0x102c8a3a,[fd,buf,4096,('scratch',0)],payload=bytes(4))
            count=int.from_bytes(bytes.fromhex(read['scratch']['result']),'little')
            if int(read['registers']['r0'],16)!=0 or count>4096:
                raise RuntimeError(f'Guest read failed for {name}')
            if not count:
                break
            block=session.remote.memory(buf,count)
            output.write(block)
            digest.update(block)
            size+=count
    matches=size==prior.stat().st_size and digest.digest()==hashlib.sha256(prior.read_bytes()).digest()
    return dict(path=name,file=local.name,bytes=size,sha256=digest.hexdigest(),matches=matches)


def verify_publication(session,report,photo,worker_report,write):
    """Resume a red-button capture before JPEG write, using the stock card and OS."""
    take=json.loads(worker_report.read_text())['completed']
    handoff=take['before_jpeg_write']
    live=report['features']['live_capture_trial']
    if live['version']>=26 and 'history_photo' not in handoff:
        raise ValueError('Regenerate the worker report to include the shutter photo from recording history')
    f=report['features']['shutter_sound']['functions']
    def call(fn,args):
        return int(session.input(int(f[fn],16)&~1,list(args))['registers']['r0'],16)
    def word(addr):
        return int.from_bytes(session.remote.memory(addr,4),'little')
    if not call('ensure',[]):
        raise RuntimeError('Live state allocation failed')
    state=call('live_state',[])
    if not state or word(state+live['take_record_offset']):
        raise RuntimeError('Expected a fresh camera with no take')
    call('live_arm',[state,2])
    if (word(state),word(state+8))!=(2,1):
        raise RuntimeError('The camera worker did not start')
    gen,movie,fmt=handoff['take']
    sel,cover,clip=handoff['frame']
    if (clip!=movie or handoff['marker'][:2]!=[sel,gen] or
            [handoff['watched_take'],handoff['watched_frame'],handoff['watched_photo']]!=[gen,sel,cover]):
        raise ValueError('Capture and JPEG allocation disagree')
    if call('remember_take',[state,movie,fmt,word(state+live['card_epoch_offset'])])!=gen:
        raise RuntimeError('Capture sequence did not match')
    # The still allocator and sensor were exercised in the worker model.
    # No file handles, close flag, completed-export flag or queue events cross over.
    watch_offset=word(live['pair_slots']['shutter']+4+5*4)
    watch=state+watch_offset
    write(state+live['shutter_frame_offset'],struct.pack('<3I',*handoff['frame']))
    if 'history_photo' in handoff:
        if handoff['history_photo']!=cover:
            raise ValueError('Shutter frame and recording history identify different photos')
        slot=(gen>>1)%live['history_count']
        history=state+live['history_offset']+slot*live['photo_editor']['history_entry_size']
        write(history+16,struct.pack('<I',handoff['history_photo']))
    write(watch,struct.pack('<2I',sel,gen))
    write(watch+68,struct.pack('<I',cover))
    if call('shutter_pair_mark',handoff['marker'])!=1:
        raise RuntimeError('Camera did not accept the shutter frame')
    output_paths=[worker_report.parent/p for p in take['writer_check']['files']]
    record=worker_report.parent/'DCIM'/f'R{cover>>5:07X}.WLL'
    output_paths.append(record)
    summary=session.out/'publication.json'
    result=dict(input='modeled shutter allocation and movie completion before card write',
                photo=photo,format=fmt,close_before=word(watch+56),exports=[])
    try:
        for ref in output_paths:
            path='A:\\DCIM\\'+ref.name
            fd=session.input(0x102c89c4,[('scratch',0),0,0],payload=path.encode()+bytes(1))
            if int(fd['registers']['r0'],16)<0x80000000:
                session.input(0x102c89ee,[int(fd['registers']['r0'],16)])
                raise ValueError(f'Expected unused output {path}')
        jpeg=(worker_report.parent/take['modeled_media']['photo']).read_bytes()
        buf=state+live['auto_workspace_offset']
        with card_file(session,photo,0x301) as fd:
            for start in range(0,len(jpeg),4096):
                chunk=jpeg[start:start+4096]
                write(buf,chunk)
                io=session.input(0x102c8a6a,[fd,buf,len(chunk),('scratch',0)],payload=bytes(4))
                if int(io['registers']['r0'],16) or int.from_bytes(bytes.fromhex(io['scratch']['result']),'little')!=len(chunk):
                    raise RuntimeError('Stock JPEG write failed')
            if word(watch+56) or word(watch+60):
                raise RuntimeError('Publication began before JPEG close')
        # The JPEG close itself must wake the registered OS task.
        # Wait on its completion markers before using the shared export buffer.
        marker=state+live['history_offset']-20
        link_book=state+word(live['pair_slots']['shutter']+32)+36
        start=time.monotonic()
        last=None
        result['worker_transitions']=[]
        while time.monotonic()-start<240:
            session.run_for(1)
            completed=word(watch+60)
            pair=word(marker+12)
            owner=struct.unpack('<3I',session.remote.memory(link_book-36,12))
            status=(completed,pair,*owner)
            if status!=last:
                result['worker_transitions'].append(dict(seconds=round(time.monotonic()-start,1),
                        android=completed,pair=pair,busy=owner[0],names=owner[1],descriptors=owner[2]))
                summary.write_text(json.dumps(result,indent=2))
                last=status
            if word(link_book)==sel and word(link_book+4)==gen:
                result['link_committed_seconds']=round(time.monotonic()-start,1)
                break
        result.update(closed=word(watch+56),android_done=completed,iphone_done=pair,
                      link_committed=word(link_book)==sel and word(link_book+4)==gen,
                      take_after=word(state+live['take_record_offset']))
        if not result['link_committed']:
            for name,addr,count in (('capture_watch',watch,19),('pair_marker',marker,5),
                                    ('file_ownership',link_book-36,9),('link_state',link_book,10)):
                result[name]=list(struct.unpack(f'<{count}I',session.remote.memory(addr,count*4)))
            raise RuntimeError('The worker did not finish writing the on-card link')
        # The link is the last output and the worker uses its buffer to hash it.
        # Allocate a separate buffer for independent readback.
        buf=int(session.input(0x10211f4c,[4096+31,0])['registers']['r0'],16)
        if not buf:
            raise RuntimeError('Readback allocation failed')
        buf=(buf+31)&~31
        for ref in output_paths:
            result['exports'].append(readback(session,'A:\\DCIM\\'+ref.name,buf,ref))
        if (result['closed']!=sel or not result['link_committed'] or
                not all(entry['matches'] for entry in result['exports'])):
            raise RuntimeError('Published files differ from the capture')
    finally:
        summary.write_text(json.dumps(result,indent=2))
    return state,cover,movie,fmt


def verify_menu_change(session, report, capture, key):
    """Choose a new shooting format, then open the old capture in Retouch in this boot."""
    state,photo,movie,captured=capture
    live=report['features']['live_capture_trial']
    editor=live['photo_editor']
    sound=report['features']['shutter_sound']
    def call(fn,*args):
        return int(session.input(fn,list(args))['registers']['r0'],16)
    def word(addr):
        return int.from_bytes(session.remote.memory(addr,4),'little')
    def choose(page,row,points=()):
        for _ in range(16):
            if call(0x1046109a)!=page:
                raise RuntimeError(f'Unexpected page while selecting row {row} on {page:#x}')
            top,scroll=struct.unpack('<HH',session.remote.memory(page+22,4))
            if top+scroll==row:
                if points:
                    hits=[]
                    def observed(remote,regs):
                        hits.append(int(regs['r15'],16))
                        return {}
                    for fn,args in ((0x103ce96e,[0x256]),(0x1046109a,[])):
                        session.input(fn,args,observe=points,capture=observed)
                    return hits
                key(0x256)
                return
            key(0x254 if top+scroll<row else 0x253)
        raise RuntimeError('Menu row did not receive focus')
    if call(0x101990a0,int(live['movie_file_type_setting'],16))!=1:
        call(0x1045f732,2,live['movie_file_type_page'])
        session.run_for(1)
        choose(call(0x1046109a),1)
    if call(0x101990a0,int(live['movie_file_type_setting'],16))!=1:
        raise RuntimeError('The original file type menu did not select MP4')
    base=word(int(sound['state_anchor'],16))
    page=base+sound['page_offsets']['960']
    # Keep the new setting different from both the capture and the factory
    # Android default, so a failed reload cannot look like persistence.
    changed=2 if (captured&255)==1 else 1
    for choice in (captured&255,changed):
        call(int(sound['functions']['open'],16)&~1)
        session.run_for(.5)
        call(int(sound['functions']['bitrate_open'],16)&~1)
        session.run_for(.5)
        choose(page,choice+1)
        if word(state)!=2 or word(state+live['committed_offset'])!=(256|choice):
            raise RuntimeError(f'Live menu did not save format {choice}')
    # Let the action resolve the exposure through its own warm history.
    prop=int(editor['selected_property'],16)
    call(0x10465990,prop,photo)
    call(0x1045f732,3,49)
    session.run_for(.5)
    action=int(editor['action'],16)
    disk_lookup=int(sound['functions']['live_read_link'],16)&~1
    hits=choose(int(editor['page'],16),editor['row'],(action,disk_lookup))
    # The fixture clip is rejected by stock, which should restore the enabled
    # mode and original photo after preparing the correct edit preference.
    result=dict(capture=captured,edit=word(state+editor['edit_preference_offset']),
                shooting=word(state+live['committed_offset']),armed=word(state),
                target_movie=word(state+editor['edit_movie_offset']),original_movie=movie,
                selected=call(0x10465984,prop),original_photo=photo,page=hex(call(0x1046109a)),
                used_warm_history=action in hits and disk_lookup not in hits)
    (session.out/'menu-change.json').write_text(json.dumps(result,indent=2))
    if (not result['used_warm_history'] or result['edit']!=captured or result['shooting']!=(256|changed) or result['armed']!=2 or
            result['target_movie']!=movie or result['selected']!=photo or result['page']!=editor['page']):
        raise RuntimeError('Editing the previous capture lost its format or the current shooting setting')


def verify_writers(session, report, state, photo, movie, worker_report):
    live = report['features']['live_capture_trial']
    take = json.loads(worker_report.read_text())['completed']
    expected = take['writer_check']
    if expected['format']!='both':
        raise ValueError('Expected the dual-format capture used to prepare this card')
    reference = [worker_report.parent/p for p in expected['files']]
    index = take['modeled_media']['cover_frame']
    buf = state+live['auto_workspace_offset']
    result = dict(frame=index,source=[photo,movie],exports=[])
    summary = session.out/'card-writers.json'

    def call(addr, args, **options):
        return session.input(addr,args,**options)

    android = r'A:\DCIM\TSTANDR.JPG'
    apple_photo = r'A:\DCIM\TSTAPPLE.JPG'
    apple_movie = r'A:\DCIM\TSTAPPLE.MOV'
    try:
        with card_file(session,photo) as jpg, card_file(session,movie) as mp4, card_file(session,android,0x101) as dest:
            rc = call(int(live['huawei_writer'],16)&~1,[jpg,mp4,dest,buf],seconds=120)
            result['android_return']=int(rc['registers']['r0'],16)
        if result['android_return']!=1:
            raise RuntimeError('Android card writer rejected the mounted files')
        with ExitStack() as stack:
            fds = [stack.enter_context(card_file(session,name,flags)) for name,flags in
                   ((photo,0),(movie,0),(apple_photo,0x101),(apple_movie,0x101))]
            job = struct.pack('<4iI',*fds,index)+bytes(40)
            pair = int(live['apple_descriptor_writers']['live_pair'],16)&~1
            rc = call(pair,[('scratch',0),buf],payload=job,seconds=150)
            result['iphone_return']=int(rc['registers']['r0'],16)
        if result['iphone_return']!=1:
            raise RuntimeError('iPhone card writer rejected the mounted files')
        for name,prior in zip((android,apple_movie,apple_photo),reference,strict=True):
            result['exports'].append(readback(session,name,buf,prior))
        if not all(entry['matches'] for entry in result['exports']):
            raise RuntimeError('Guest export differs from the decoded reference, see card-writers.json')
    finally:
        summary.write_text(json.dumps(result,indent=2))
