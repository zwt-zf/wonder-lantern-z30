"""Build and verify the isolated Z30 C1.20 half-press recording trial."""
import argparse
import json
import struct
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
from z30_extensions.container import extract_eg
from z30_extensions.features.live_capture import HALF, REC, SITE
from z30_extensions.build import build
from z30_extensions.features.sound_layout import MAGIC, SETUP_OBJECT, STATE_ANCHOR
from z30_extensions.features.ui_text import LANGUAGE_KEY, SIMPLIFIED, TRADITIONAL
from native_runtime import Context, RAM, STACK, STOP
from unicorn import UC_HOOK_CODE
from z30_extensions.features import live_movie_worker as w
from z30_extensions.features import live_capture, live_shutter
from z30_extensions import live_preferences
from unicorn.arm_const import (UC_ARM_REG_R0, UC_ARM_REG_R1, UC_ARM_REG_R2, UC_ARM_REG_R3,
    UC_ARM_REG_R4, UC_ARM_REG_R5, UC_ARM_REG_R6, UC_ARM_REG_R7, UC_ARM_REG_R8,
    UC_ARM_REG_R9, UC_ARM_REG_R10, UC_ARM_REG_R11, UC_ARM_REG_R12, UC_ARM_REG_SP,
    UC_ARM_REG_LR, UC_ARM_REG_PC, UC_ARM_REG_CPSR)


def verify(stock, output, report):
    original, trial = Context(stock, stock), Context(stock, output)
    state = RAM + report['features']['live_capture_trial']['state_offset']
    raw = RAM+0x8000
    regs = (UC_ARM_REG_R0, UC_ARM_REG_R1, UC_ARM_REG_R2, UC_ARM_REG_R3, UC_ARM_REG_R4,
            UC_ARM_REG_R5, UC_ARM_REG_R6, UC_ARM_REG_R7, UC_ARM_REG_R8, UC_ARM_REG_R9,
            UC_ARM_REG_R10, UC_ARM_REG_R11, UC_ARM_REG_R12, UC_ARM_REG_SP, UC_ARM_REG_LR)
    def word(u, a, v):
        u.mem_write(a,struct.pack('<I',v))
    def run(ctx, sw, prev, keys, prev_keys):
        u=ctx.u
        word(u,raw,sw)
        word(u,raw+4,keys)
        word(u,raw+64,prev)
        word(u,raw+68,prev_keys)
        for i,reg in enumerate(regs):
            u.reg_write(reg,0x1000+i)
        for reg,val in zip((regs[0],regs[2],regs[4],regs[5],regs[13]),
                           (raw+128,prev_keys,raw,raw+64,STACK+0x10000)):
            u.reg_write(reg,val)
        u.reg_write(UC_ARM_REG_CPSR,(u.reg_read(UC_ARM_REG_CPSR)&0x0fffffff)|0xb0000000)
        u.emu_start(SITE|1,SITE+8,count=300)
        from unicorn.arm_const import UC_ARM_REG_PC
        if u.reg_read(UC_ARM_REG_PC)!=SITE+8:
            raise ValueError('Hook did not reach stock continuation')
        return (bytes(u.mem_read(raw+128,20)), tuple(u.reg_read(r) for r in regs),
                u.reg_read(UC_ARM_REG_CPSR))
    posted = []
    def post(cpu, address, size, data):
        posted.append(cpu.reg_read(UC_ARM_REG_R1))
        cpu.reg_write(UC_ARM_REG_R0,0)
        cpu.reg_write(UC_ARM_REG_PC,cpu.reg_read(UC_ARM_REG_LR))
    trial.u.hook_add(UC_HOOK_CODE,post,begin=0x10199CDC,end=0x10199CDC)
    cases = [('unopened',HALF,0,0),('off',HALF,0,0),('armed idle',0,0,0),
             ('half',HALF,0,0),('held',HALF,HALF,0),('full',HALF|w.SHUTTER,HALF,0),
             ('release',0,HALF|w.SHUTTER,0),('manual REC',0,0,REC)]
    for label,sw,prev,k in cases:
        if label=='off':
            word(trial.u,STATE_ANCHOR+16,RAM)
            word(trial.u,RAM+56,MAGIC)
        if label=='armed idle':
            word(trial.u,state,1)
            word(trial.u,state+w.READY,1)
        if run(original,sw,prev,k,0)!=run(trial,sw,prev,k,0):
            raise ValueError(f'Original input changed: {label}')
    if posted!=[1] or trial.u.mem_read(state+w.FULL,4)!=struct.pack('<I',1) or trial.u.mem_read(state+w.MANUAL,4)!=struct.pack('<I',1):
        raise ValueError('Incorrect worker event or shutter latch')
    return [row[0] for row in cases]


def verify_worker(stock, image, report, media=None, guest=None, layout="huawei", settings_record=None,
                  reuse_task=False, repeat_mode=False):
    """Run the patched worker and stock start/stop with modeled OS and SD responses."""
    ctx = guest or Context(stock,image)
    u = ctx.u
    page = RAM + report['features']['live_capture_trial']['state_offset']
    functions = {k:int(v,16) for k,v in report['features']['shutter_sound']['functions'].items()}
    def put(address, value):
        u.mem_write(address,struct.pack('<I',value))
    def get(address):
        return int.from_bytes(u.mem_read(address,4),'little')
    put(STATE_ANCHOR+16,RAM)
    put(RAM+56,MAGIC)
    recorder=0xC18A6FE8
    live = report['features']['live_capture_trial']
    tracks_take = 'take_record_offset' in live
    checks_role = 'shutter_role_setting' in live
    checks_type = 'movie_file_type_setting' in live
    deferred_arm = live.get('one_shot_consumed_on') == 'recording attempt'
    if checks_type and not reuse_task:
        ctx.seed(w.MOVIE_FILE_TYPE)
        Context.set(ctx,w.MOVIE_FILE_TYPE,w.MP4)
    if checks_role:
        ctx.seed(w.SHUTTER_ROLE)
        if ctx.call(w.READ_SETTING,(w.SHUTTER_ROLE,)) != 0:
            raise ValueError('Stock g2 shutter default differs from Take photos')
    # The mounted recorder table is synthetic. Execute the real file-key getter,
    # including its slot calculation, rather than returning a preselected key.
    table = ctx.stock.words(0x1029016c, 1)[0] + 0x2c
    index = ctx.stock.words(0x1029019c, 1)[0] + 0x10
    ctx.map(table, 3*104)
    ctx.map(index, 4)
    put(index, 1)
    movie_key = (107 << 19) | (379 << 5) | 6
    if media is not None and hasattr(media, 'movie_item'):
        movie_key = media.movie_item.key
    def recorder_file(selected, key, present=True):
        put(index, selected)
        put(table + selected*104, int(present))
        put(table + selected*104 + 4, key)
    recorder_file(0, movie_key + 32)
    recorder_file(1, movie_key)
    def take_record():
        return tuple(get(page + live['take_record_offset'] + off) for off in (0,4,8))
    slot_table = int.from_bytes(ctx.stock.read(0x1006143c,4),'little')
    slot = slot_table + 4*0x45
    ctx.map(slot,4)
    requests=[]
    delays=[]
    capture_trace = []
    check_sequence = False
    full_delay = media.press_ms//20 if media is not None else 1
    # During a modeled media take run both samples through the real input
    # instruction window. The interrupted worker resumes after the stock
    # input continuation, using its original registers and stack.
    raw = RAM + 0x78000
    tracks_shutter = 'shutter_frame_offset' in live
    photo_key = media.photo_item.key if media is not None and tracks_shutter else (108 << 19) | (912 << 5)
    stock_input = Context(stock, stock) if media is not None or tracks_shutter else None
    allocation_count = 0
    alloc_stack, alloc_request, alloc_result = raw+0xe000, raw+0x200, raw+0x300
    alloc_return = raw+0x700
    if tracks_shutter:
        ctx.map(ctx.stock.words(0x10153590,1)[0],0x100)
        ctx.map(ctx.stock.words(0x10153580,1)[0],0x100)
    def shutter_record():
        return tuple(get(page + live['shutter_frame_offset'] + off) for off in (0,4,8))
    interrupted = None
    hooks = []
    tracks_position = 'shutter_position_source' in live
    if tracks_position:
        module = ctx.stock.words(0x102a1fc0,1)[0] + 4
        backend = ctx.stock.words(0x102a1668,1)[0]
        counters = ctx.stock.words(0x102ace00,1)[0]
        for addr,length in ((module,4),(backend,1),(counters,256)):
            ctx.map(addr,length)
        put(module,1)
        u.mem_write(backend,b'\x01')
    # Each virtual video sample runs the original recorder accounting routine
    # on this CPU before the interrupted task receives the next button scan.
    returned_from_count = raw+0x710
    frame_returns = 0
    delay_context = None
    resumed_delay = False
    def counted(cpu,address,size,data):
        nonlocal frame_returns, resumed_delay, delay_context
        frame_returns -= 1
        if frame_returns:
            cpu.reg_write(UC_ARM_REG_PC,0x102abe61)
        else:
            cpu.context_restore(delay_context)
            delay_context = None
            resumed_delay = True
            cpu.reg_write(UC_ARM_REG_PC,w.SLEEP|1)
    if tracks_position:
        hooks.append(u.hook_add(UC_HOOK_CODE,counted,begin=returned_from_count,end=returned_from_count))
    def setup_scan(cpu, current, previous):
        cpu.mem_write(raw, struct.pack('<II', current, 0) + bytes(56)
                      + struct.pack('<II', previous, 0) + bytes(76))
        for reg, value in ((UC_ARM_REG_R0, raw+128), (UC_ARM_REG_R2, 0), (UC_ARM_REG_R4,raw),
                           (UC_ARM_REG_R5,raw+64), (UC_ARM_REG_SP,raw+0x10000)):
            cpu.reg_write(reg,value)
    def compare_scan(current, previous):
        setup_scan(stock_input.u, current, previous)
        stock_input.u.emu_start(SITE|1, SITE+8, count=500)
        if (stock_input.u.reg_read(UC_ARM_REG_PC) != SITE+8
                or u.mem_read(raw+128,20) != stock_input.u.mem_read(raw+128,20)):
            raise ValueError('Capture scan differs from the original shutter input packet')
    def restore_worker(cpu):
        nonlocal interrupted
        cpu.context_restore(interrupted)
        interrupted = None
        cpu.reg_write(UC_ARM_REG_R0, 0)
        cpu.reg_write(UC_ARM_REG_PC, cpu.reg_read(UC_ARM_REG_LR))
    def start_allocation(cpu):
        group_route = 'shutter_group_allocation_site' in live and (check_sequence or label.startswith('group '))
        if group_route:
            # Resume CaptureService at its own request builder. Stock writes
            # type 2, selects the destination card and dispatches the request.
            job, metadata, context = alloc_result-16, raw+0x1000, raw+0x5000
            cpu.mem_write(metadata,bytes(0x3000))
            cpu.mem_write(alloc_result,bytes(32))
            put(job+0x3a4,metadata)
            put(context+0x7c,raw+0x5200)
            cpu.mem_write(metadata+0x2624,struct.pack('<H5B',2026,11,28,12,34,56))
            for reg,val in ((UC_ARM_REG_R4,job+0x3a4),(UC_ARM_REG_R5,context),(UC_ARM_REG_R8,0),
                            (UC_ARM_REG_SP,alloc_stack+48),(UC_ARM_REG_PC,0x1015654d)):
                cpu.reg_write(reg,val)
            return
        cpu.mem_write(alloc_request, bytes(32))
        # Supply one ordinary still request. Stock builds the DCF options and
        # timestamp and selects its allocator from the request's actual fields.
        cpu.mem_write(alloc_request+8,struct.pack('<3I',raw+0x480,raw+0x500,raw+0x600))
        cpu.mem_write(raw+0x500,bytes(1))
        cpu.mem_write(raw+0x480,struct.pack('<H5B',2026,11,28,12,34,56))
        cpu.mem_write(alloc_result, bytes(32))
        for reg,val in ((UC_ARM_REG_R0,alloc_request),(UC_ARM_REG_R1,alloc_result),(UC_ARM_REG_R2,0),
                        (UC_ARM_REG_SP,alloc_stack+48),(UC_ARM_REG_LR,alloc_return|1)):
            cpu.reg_write(reg,val)
        cpu.reg_write(UC_ARM_REG_PC,0x10153293)
    def allocated_file(cpu,address,size,data):
        nonlocal allocation_count
        allocation_count += 1
        sp = cpu.reg_read(UC_ARM_REG_SP)
        args = tuple(cpu.reg_read(reg) for reg in (UC_ARM_REG_R1,UC_ARM_REG_R2,UC_ARM_REG_R3))
        if address == live_shutter.GROUP_ALLOCATE:
            if (args != (6,alloc_stack+16,alloc_stack+8) or get(sp+4)!=alloc_result
                    or get(sp)!=ctx.stock.words(0x10153590,1)[0]):
                raise ValueError('Grouped still allocator received different arguments from stock')
        elif (args!=(alloc_stack+16,alloc_stack+8,ctx.stock.words(0x10153590,1)[0]) or get(sp)!=alloc_result):
            raise ValueError('Ordinary still allocator received different arguments from stock')
        key = photo_key + (32 if allocation_count == 2 else 0)
        if label == 'allocated non-JPEG':
            key |= 6
        put(alloc_result, 2 if label == 'multi-file allocation' else 1)
        put(alloc_result+4,2 if label=='group contains two files' else 1)
        put(alloc_result+8, key)
        cpu.reg_write(UC_ARM_REG_R0, 0x04370082 if label == 'allocation failed' else 0x04370080)
        cpu.reg_write(UC_ARM_REG_PC,cpu.reg_read(UC_ARM_REG_LR))
    def finish_allocation(cpu,address,size,data):
        if interrupted is None:
            return
        if cpu.reg_read(UC_ARM_REG_SP) != alloc_stack+48:
            raise ValueError('CaptureService did not return with its original stack')
        if label == 'two shutter requests' and allocation_count == 1:
            start_allocation(cpu)
        else:
            restore_worker(cpu)
    def resume_after_full(cpu,address,size,data):
        nonlocal interrupted
        if interrupted is None:
            cpu.emu_stop()
            return
        compare_scan(HALF | w.SHUTTER, HALF)
        if get(page+w.FULL) != 1:
            raise ValueError('Full press did not latch before the original input continuation')
        if media is not None and check_sequence:
            media.shutter()
        if tracks_shutter:
            start_allocation(cpu)
        else:
            restore_worker(cpu)
    if stock_input is not None:
        hooks.append(u.hook_add(UC_HOOK_CODE, resume_after_full, begin=SITE+8, end=SITE+8))
    if tracks_shutter:
        for address, fn in ((live_shutter.ALLOCATE,allocated_file),(live_shutter.GROUP_ALLOCATE,allocated_file),
                            (alloc_return,finish_allocation),(0x10156624,finish_allocation)):
            hooks.append(u.hook_add(UC_HOOK_CODE,fn,begin=address,end=address))
    allocation_cases = ('two shutter requests','allocation failed','multi-file allocation','allocated non-JPEG')
    if 'shutter_group_allocation_site' in live:
        allocation_cases += ('group single JPEG','group contains two files')
    early_close = getattr(media, 'write_shutter_during_recording', None)
    card_closed = False
    def service(cpu,address,size,data):
        nonlocal interrupted, frame_returns, delay_context, resumed_delay
        value=0
        if address==0x10209B42:
            requests.append(cpu.reg_read(UC_ARM_REG_R0))
            if label=='stop rejected' and requests[-1]==5:
                value=0x20
            if check_sequence:
                capture_trace.append(dict(request=requests[-1], delay_calls=len(delays), full=get(page+w.FULL)))
                if media is not None:
                    media.command(requests[-1])
        elif address==0x10199E4E:
            value=int(label!='start timeout')
        elif address==0x101894B0:
            value=int(5 in requests or requests==[4] or label=='already recording')
            if deferred_arm and label == 'full during recorder checks':
                put(page+w.FULL, 1)
            if deferred_arm and label == 'off during recorder checks':
                put(page+w.ARM, 0)
                put(page+w.CANCEL, 1)
        elif address==w.SLEEP:
            if check_sequence and early_close and not card_closed and allocation_count and media.photo.is_file():
                cpu.emu_stop()
                return
            if not resumed_delay:
                delays.append(cpu.reg_read(UC_ARM_REG_R0))
                if check_sequence and media is not None:
                    before = media.frames
                    media.advance(delays[-1])
                    if tracks_position and media.frames>before:
                        frame_returns = media.frames-before
                        delay_context = cpu.context_save()
                        cpu.reg_write(UC_ARM_REG_LR,returned_from_count|1)
                        cpu.reg_write(UC_ARM_REG_PC,0x102abe61)
                        return
            resumed_delay = False
            if tracks_take and len(delays)==5:
                if label=='movie rolled over':
                    recorder_file(2, movie_key + 32)
                if label=='card changed during capture':
                    put(page+live['card_epoch_offset'], 1)
                if check_sequence and not repeat_mode:
                    put(page+live_capture.COMMITTED, 1)  # later menu preference: iPhone
            full_cases = ('full then tail','missing completion','no indexed file','wrong file type',
                          'movie rolled over','nonzero terminal reason','stop rejected','card changed during capture',*allocation_cases)
            if len(delays)==(full_delay if check_sequence else 1) and label in (*full_cases,'release before full','manual takeover'):
                if check_sequence:
                    if get(slot) != functions['live_end'] or u.mem_read(recorder+5,1) != b'\x02':
                        raise ValueError('Start did not reach the stock recording-command phase')
                    capture_trace.append(dict(input='full press', phase=2))
                if (media is not None and check_sequence) or (tracks_shutter and label in full_cases):
                    interrupted = cpu.context_save()
                    setup_scan(cpu, HALF | w.SHUTTER, HALF)
                    cpu.reg_write(UC_ARM_REG_PC, SITE|1)
                    return
                # Run the emitted event observer on this modeled input scan.
                current = HALF | w.SHUTTER if label in full_cases else 0
                for reg, v in zip((UC_ARM_REG_R0,UC_ARM_REG_R1,UC_ARM_REG_R2,UC_ARM_REG_R3),
                                  (page,current,HALF,REC if label=='manual takeover' else 0)):
                    cpu.reg_write(reg,v)
                cpu.reg_write(UC_ARM_REG_PC, functions['live_event'])
                return
            if label=='callback replaced' and len(delays)==1:
                put(slot,0x10020001)
            if (5 in requests and label!='missing completion') or (label=='manual takeover' and len(delays)==3):
                cpu.reg_write(UC_ARM_REG_R0,0x04100045)
                cpu.reg_write(UC_ARM_REG_R1,RAM+0x7000)
                cpu.reg_write(UC_ARM_REG_PC,get(slot) if check_sequence else functions['live_end'])
                return
        cpu.reg_write(UC_ARM_REG_R0,value)
        cpu.reg_write(UC_ARM_REG_PC,cpu.reg_read(UC_ARM_REG_LR))
    for address in (0x10199BB0,0x10199BAA,0x10209B42,0x10199E4E,0x10199E0A,0x101894B0,w.SLEEP):
        hooks.append(u.hook_add(UC_HOOK_CODE,service,begin=address,end=address))
    scenarios=[
        ('full then tail',[4,5],1),('release before full',[4,5],1),
        ('manual takeover',[4],1),('missing completion',[4,5],2),
        ('start timeout',[4],1),('already recording',[],1),
        ('slot occupied',[],1),('wrong mode',[],1),('cancel before worker',[],1),('full before worker',[],1),
        ('callback replaced',[4],2),('half hold limit',[4,5],1)]
    if tracks_take:
        scenarios.extend((name,[4,5],1) for name in ('no indexed file','wrong file type','movie rolled over','nonzero terminal reason','stop rejected'))
    if 'card_epoch_offset' in live:
        scenarios.append(('card changed during capture',[4,5],1))
    if tracks_shutter:
        scenarios.extend((name,[4,5],1) for name in allocation_cases)
    if checks_role:
        scenarios.append(('g2 shutter set to Record videos',[],1))
    if checks_type:
        scenarios.append(('video type reverted to MOV',[],1))
    if deferred_arm:
        scenarios.extend((name, [], 1) for name in ('full during recorder checks', 'off during recorder checks'))
    if reuse_task:
        if media is None or guest is None or get(page+w.READY)!=1 or get(page+w.ACTIVE):
            raise ValueError('Expected an idle camera task before the next simulated take')
        scenarios = []
        if tracks_position:
            u.mem_write(counters,bytes(256))  # the modeled encoder starts a new movie
    for label,expected,ready in scenarios:
        if deferred_arm:
            put(page+w.ARM, 1)
        if checks_role:
            Context.set(ctx,w.SHUTTER_ROLE, int(label == 'g2 shutter set to Record videos'))
        if checks_type:
            Context.set(ctx,w.MOVIE_FILE_TYPE,int(label!='video type reverted to MOV'))
            if label=='video type reverted to MOV':
                put(page+w.ARM,2)
        allocation_count = 0
        if tracks_shutter:
            old_shutter = shutter_record()
        if tracks_take:
            previous = take_record()
        recorder_file(1, movie_key if label!='wrong file type' else movie_key & ~15, present=label!='no indexed file')
        u.mem_write(RAM+0x7000, bytes([int(label=='nonzero terminal reason')]))
        requests.clear()
        delays.clear()
        if tracks_shutter:
            put(page+live_capture.TRIGGER_EPOCH, get(page+live_capture.CARD_EPOCH))
        put(page+w.ACTIVE,1)
        put(page+w.READY,1)
        if label=='missing completion' and 'repeat_row' in live:
            put(page+w.ARM,2)
        for field in (w.FULL,w.MANUAL,w.END,w.CANCEL):
            put(page+field,int((label,field) in [('cancel before worker',w.CANCEL),('full before worker',w.FULL)]))
        put(slot,0x10020001 if label=='slot occupied' else 0)
        u.mem_write(recorder+2,bytes([1 if label=='wrong mode' else 2,0,0,0,0,0]))
        ctx.call(functions['live_worker'],(1,))
        if requests!=expected or get(page+w.READY)!=ready or get(page+w.ACTIVE)!=0:
            raise ValueError(f'{label}: requests={requests}, ready={get(page+w.READY)}')
        if label=='missing completion' and 'repeat_row' in live and get(page+w.ARM):
            raise ValueError('Ambiguous recording completion left continuous capture enabled')
        if label=='video type reverted to MOV' and get(page+w.ARM):
            raise ValueError('Recorder stayed armed after the format changed to MOV')
        if deferred_arm and label in ('full before worker', 'full during recorder checks') and get(page+w.ARM)!=1:
            raise ValueError('A shutter press before recording consumed the one-shot setting')
        if deferred_arm and label=='off during recorder checks' and get(page+w.ARM):
            raise ValueError('Cancelling a pending start restored the one-shot setting')
        if label=='full then tail' and delays!=[20]*77:
            raise ValueError(f'Tail delay mismatch: {len(delays)}')
        if tracks_take:
            expected_take = (previous[0]+2, movie_key, 0) if label in ('full then tail',*allocation_cases) else previous
            if take_record() != expected_take:
                raise ValueError(f'{label}: recorder captured incorrect take {take_record()}')
        if tracks_shutter:
            record = shutter_record()
            if label in ('full then tail','group single JPEG'):
                if not record[0] or record[0] % 2 or record[1:] != (photo_key,movie_key):
                    raise ValueError(f'Shutter allocation did not belong to this movie: {record}')
            elif record != old_shutter:
                raise ValueError(f'{label}: incorrect default cover association')
    # Exercise the actual native menu action twice; model only kernel creation and UI return.
    task_calls=[]
    command=RAM+0x6000
    def kernel(cpu,address,size,data):
        obj=cpu.reg_read(UC_ARM_REG_R0)
        task_calls.append(address)
        if address in (0x10199D78,0x10219876):
            put(obj,9)
        cpu.reg_write(UC_ARM_REG_R0,0)
        cpu.reg_write(UC_ARM_REG_PC,cpu.reg_read(UC_ARM_REG_LR))
    for address in (0x10199D78,0x10219876,0x10199CD6,functions['page_return']&~1):
        hooks.append(u.hook_add(UC_HOOK_CODE,kernel,begin=address,end=address))
    payload=RAM+0x7000
    if not reuse_task:
        if checks_type:
            Context.set(ctx,w.MOVIE_FILE_TYPE,w.MP4)
        put(page+w.READY,0)
        u.mem_write(command+22,struct.pack('<HH',0,1))
        ctx.call(functions['bitrate_action'],(command,))
        ctx.call(functions['bitrate_action'],(command,))
        if (get(page+w.ARM)!=1 or get(page+w.READY)!=1 or task_calls.count(0x10219876)!=1
                or get(page+w.TASK+44)!=functions.get('live_task_dispatch',functions['live_worker'])):
            raise ValueError('Arming from menu failed or duplicated worker')
        u.mem_write(command+22,bytes(4))
        ctx.call(functions['bitrate_action'],(command,))
        if get(page+w.ARM)!=0:
            raise ValueError('Off action failed')
        if 'repeat_row' in live:
            u.mem_write(command+22,struct.pack('<HH',0,live['repeat_row']))
            ctx.call(functions['bitrate_action'],(command,))
            put(page+w.ACTIVE,1)
            put(page+w.CANCEL,0)
            u.mem_write(command+22,bytes(4))
            ctx.call(functions['bitrate_action'],(command,))
            if get(page+w.ARM) or get(page+w.CANCEL)!=1:
                raise ValueError('Off during a continuous capture failed to cancel and disarm')
            put(page+w.ACTIVE,0)
            put(page+w.CANCEL,0)
        put(page+w.END,0)
        u.mem_write(payload,b'\x03')
        ctx.call(functions['live_end'],(0x04100044,payload))
        if get(page+w.END)!=0:
            raise ValueError('Ignored callback changed state')
        ctx.call(functions['live_end'],(0x04100045,payload))
        if get(page+w.END)!=4:
            raise ValueError('Terminal reason missing')
    # One complete transaction starting with the real menu action. Only the
    # task queue, OS waits and media replies are substitutes for hardware.
    label = 'full then tail'
    if checks_role:
        Context.set(ctx,w.SHUTTER_ROLE,0)
    check_sequence = True
    allocation_count = 0
    output_index = 2
    if tracks_take:
        previous = take_record()
        recorder_file(1, movie_key)
        if settings_record is None:
            put(page+live_capture.FORMAT, output_index)
            put(page+live_capture.LAYOUT, live_preferences.LAYOUTS.index(layout))
        else:
            output_type, layout = live_preferences.decode(settings_record)
            output_index = live_preferences.FORMATS.index(output_type)
            if not (repeat_mode and reuse_task):
                put(page+live_capture.FD,0xffffffff)
                put(page+live_capture.FORMAT,0xffffffff)
                put(page+live_capture.LAYOUT,0xffffffff)
                ctx.call(functions['bitrate_restore'])
            if ctx.opened or (get(page+live_capture.FORMAT),get(page+live_capture.LAYOUT)) != (
                    output_index,live_preferences.LAYOUTS.index(layout)):
                raise ValueError('Native restore failed to read the menu setting from the modeled card')
            ctx.detach_file_services()
    requests.clear()
    delays.clear()
    put(slot, 0)
    u.mem_write(recorder+2, bytes([2,0,0,0,0,0]))
    u.mem_write(payload, bytes(1))
    if not (repeat_mode and reuse_task):
        row = live['repeat_row'] if repeat_mode else 1
        u.mem_write(command+22, struct.pack('<HH',0,row))
        ctx.call(functions['bitrate_action'], (command,))
    if repeat_mode and get(page+w.ARM)!=2:
        raise ValueError('Continuous Live capture must remain enabled between presses')
    queued = []
    def enqueue(cpu,address,size,data):
        if early_close and cpu.reg_read(UC_ARM_REG_R1) == 2:
            return  # use the camera queue model installed during the persisted shutter write
        queued.append((cpu.reg_read(UC_ARM_REG_R0), cpu.reg_read(UC_ARM_REG_R1)))
        cpu.reg_write(UC_ARM_REG_R0, 0)
        cpu.reg_write(UC_ARM_REG_PC, cpu.reg_read(UC_ARM_REG_LR))
    hooks.append(u.hook_add(UC_HOOK_CODE, enqueue, begin=0x10199cdc, end=0x10199cdc))
    if deferred_arm and not repeat_mode:
        # Both shutter contacts can appear in the same switch scan. Also
        # exercise the separate scan that races the task before it runs.
        state_before = (take_record(), shutter_record())
        def quick_scan(current, previous):
            setup_scan(u, current, previous)
            u.emu_start(SITE | 1, SITE + 8, count=500)
            if u.reg_read(UC_ARM_REG_PC) != SITE + 8:
                raise ValueError('Fast shutter scan did not reach the stock input continuation')
            compare_scan(current, previous)
        quick_scan(HALF | w.SHUTTER, 0)
        quick_scan(0, HALF | w.SHUTTER)
        if queued or get(page+w.ARM) != 1:
            raise ValueError('Direct full press consumed a one-shot or queued a late recording')
        quick_scan(HALF, 0)
        quick_scan(HALF | w.SHUTTER, HALF)
        if queued != [(page+w.TASK, 1)]:
            raise ValueError('Fast shutter queued an unexpected number of tasks')
        ctx.call(get(page+w.TASK+44), (1,))
        if (requests or get(page+w.ACTIVE) or get(page+w.ARM) != 1
                or (take_record(), shutter_record()) != state_before):
            raise ValueError('Fast shutter spent the one-shot or associated an unrecorded movie')
        quick_scan(0, HALF | w.SHUTTER)
        queued.clear()
        capture_trace.append(dict(fast_shutter_skipped=True, one_shot_still_armed=True))
    if media is None:
        ctx.call(functions['live_event'], (page, HALF, 0, 0))
    else:
        setup_scan(u, HALF, 0)
        u.emu_start(SITE|1, SITE+8, count=500)
        if u.reg_read(UC_ARM_REG_PC) != SITE+8:
            raise ValueError('Half press did not return to the original input path')
        compare_scan(HALF, 0)
    queued_arm = 2 if repeat_mode else int(deferred_arm)
    if queued != [(page+w.TASK, 1)] or get(page+w.ARM)!=queued_arm or get(page+w.ACTIVE) != 1:
        raise ValueError('Half press failed to queue exactly one armed capture')
    capture_trace.append(dict(input='half press', queued=1))
    if early_close:
        u.reg_write(UC_ARM_REG_R0,queued[0][1])
        u.reg_write(UC_ARM_REG_SP,STACK+0x60000)
        u.reg_write(UC_ARM_REG_LR,STOP|1)
        u.emu_start(get(page+w.TASK+44)|1,STOP,count=3000000)
        if u.reg_read(UC_ARM_REG_PC) != w.SLEEP or requests != [4] or not allocation_count:
            raise ValueError('Could not suspend an active recording after its shutter allocation')
        suspended = u.context_save()
        early_close()
        card_closed = True
        u.context_restore(suspended)
        u.emu_start(w.SLEEP|1,STOP,count=3000000)
        if u.reg_read(UC_ARM_REG_PC) != STOP:
            raise ValueError('Capture failed to finish after writing the shutter JPEG')
    else:
        ctx.call(get(page+w.TASK+44), (queued[0][1],))
    if get(page+w.ARM) != (2 if repeat_mode else 0):
        raise ValueError('Successful recording left an incorrect arming mode')
    if (requests != [4,5] or len(delays) != full_delay+76 or any(d != 20 for d in delays)
            or get(page+w.RESULT) or get(page+w.END) != 1 or get(page+w.ACTIVE) or get(page+w.READY) != 1
            or capture_trace[-1] != dict(request=5, delay_calls=full_delay+75, full=1)):
        raise ValueError(f'Incomplete modeled capture sequence: {capture_trace}')
    report['modeled_video_capture'] = dict(trace=capture_trace, mode=2, terminal_reason=0,
                                           tail_delay_units=75*20, media_files_verified=False)
    if tracks_take:
        sequence, key, preference = take_record()
        if (sequence, key, preference) != (previous[0]+2, movie_key, output_index | live_preferences.LAYOUTS.index(layout) << 8):
            raise ValueError('Successful recording did not keep its selected output settings and movie key')
        report['modeled_video_capture']['take'] = dict(generation=sequence, movie_key=key,
            output=live_preferences.FORMATS[preference & 255], layout=live_preferences.LAYOUTS[preference >> 8])
    if tracks_shutter:
        seq, cover_key, paired_movie = shutter_record()
        if (cover_key,paired_movie) != (photo_key,movie_key) or seq % 2 or allocation_count != 1:
            raise ValueError('The recording did not commit exactly one ordinary shutter allocation')
        report['modeled_video_capture']['shutter'] = dict(generation=seq, cover_key=cover_key, movie_key=paired_movie)
        if tracks_position and media is not None:
            mark = page+live_capture.SHUTTER_MARK
            actual = (get(mark),get(mark+4),get(mark+8))
            if actual != (seq,sequence,media.shutter_frame) or get(counters+12)!=media.frames:
                raise ValueError(f'Original recorder count differs from the captured exposure: {actual}')
            report['modeled_video_capture']['shutter']['recorder_display_index'] = actual[2]
    if repeat_mode:
        before=len(queued)
        for current,previous in [(HALF, HALF),(0,HALF)]:
            ctx.call(functions['live_event'],(page,current,previous,0))
        if len(queued)!=before or get(page+w.ARM)!=2:
            raise ValueError('Held or released shutter repeated a recording')
        if reuse_task:
            u.mem_write(command+22,bytes(4))
            ctx.call(functions['bitrate_action'],(command,))
            ctx.call(functions['live_event'],(page,HALF,0,0))
            if len(queued)!=before or get(page+w.ARM):
                raise ValueError('Turning continuous capture off left a pending trigger')
    for handle in hooks:
        u.hook_del(handle)
    return [s[0] for s in scenarios]+['terminal callback filter and reason','native menu arm/rearm/off']


def verify_shutter_position(stock, image, report):
    ctx = Context(stock,image)
    entries = report['features']['shutter_sound']['functions']
    live = report['features']['live_capture_trial']
    page = RAM+live['state_offset']
    module = ctx.stock.words(0x102a1fc0,1)[0]+4
    backend = ctx.stock.words(0x102a1668,1)[0]
    counters = ctx.stock.words(0x102ace00,1)[0]
    def put(address,value):
        ctx.u.mem_write(address,struct.pack('<I',value))
    def get(address):
        return int.from_bytes(ctx.u.mem_read(address,4),'little')
    for addr,length in ((module,4),(backend,1),(counters,256)):
        ctx.map(addr,length)
    control = page+live_capture.SHUTTER_CONTROL
    cases = (('first exposure',1,1,0,False),('regular recording',1,1,30,False),
             ('second recorder backend',2,1,30,False),('inactive recorder',1,0,None,False),
             ('file-list backend',3,1,None,False),('switched segment',1,1,None,True),
             ('pending segment change',1,1,None,False))
    for name,mode,active,expected,split in cases:
        put(module,active)
        ctx.u.mem_write(backend,bytes([mode]))
        ctx.u.mem_write(counters,bytes(256))
        put(counters+0xcc,int(split))
        pulses = 0 if expected == 0 else 30
        for _ in range(pulses):
            ctx.call(0x102abe60)
        if name=='pending segment change':
            put(counters+0xcc,1)
        if active and mode in (1,2) and pulses==30:
            if ctx.call(0x102a1e5c)!=pulses:
                raise ValueError('Original recorder query lost sample notifications')
            ctx.call(0x10483d64,(get(counters+12),2,RAM+0x7000))
            if get(RAM+0x7000)!=1001:
                raise ValueError('Recorder count did not represent 30 frames at 30000/1001 fps')
        put(control+live_shutter.SESSION,11)
        put(control+live_shutter.POSITION_SESSION,0)
        put(page+w.ACTIVE,1)
        put(page+w.FULL,0)
        down = w.HALF|w.SHUTTER
        ctx.call(int(entries['live_event'],16),(page,down,w.HALF,0))
        # Another registered frame while the button stays down must not
        # replace the exposure latched by the first full-press scan.
        ctx.call(0x102abe60)
        ctx.call(int(entries['live_event'],16),(page,down,down,0))
        token = get(control+live_shutter.POSITION_SESSION)
        if not get(page+w.FULL) or token!=(11 if expected is not None else 0):
            raise ValueError(f'{name}: wrong full-press snapshot')
        if token and get(control+live_shutter.NEXT_FRAME)!=expected:
            raise ValueError(f'{name}: recorder frame changed while holding the shutter')
    return [row[0] for row in cases]


def verify_setup(stock, image, report):
    """Run the emitted language selector and follow the stock update row's event table."""
    ctx = Context(stock, image)
    read = ctx.u.mem_read
    header = ctx.stock.words(SETUP_OBJECT + 40, 1)[0]
    stock_controls, stock_dispatch, stock_count = ctx.stock.words(header + 12, 3)
    stock_rows = stock_count & 0xffff
    firmware_row = 37
    if stock_rows != firmware_row + 1:
        raise ValueError('Unexpected stock setup menu size')
    selector = int(report['features']['shutter_sound']['functions']['entry_select'], 16)
    expected_rows = ctx.stock.read(stock_controls, stock_rows * 28)
    expected_events = ctx.stock.read(stock_dispatch, stock_rows * 4)
    ctx.seed(LANGUAGE_KEY)
    checks = []
    for language, value in [('en', 3), ('zh-Hans', SIMPLIFIED), ('zh-Hant', TRADITIONAL)]:
        ctx.set(LANGUAGE_KEY, value)
        ctx.call(selector, (SETUP_OBJECT,))
        active_header, = struct.unpack('<I', read(SETUP_OBJECT + 40, 4))
        controls, dispatch, count = struct.unpack('<3I', read(active_header + 12, 12))
        if count != stock_count + 1 or read(controls, len(expected_rows)) != expected_rows:
            raise ValueError(f'{language}: original setup rows changed')
        if read(dispatch, len(expected_events)) != expected_events:
            raise ValueError(f'{language}: original setup navigation changed')
        flags, = struct.unpack('<I', read(controls + stock_rows * 28 + 16, 4))
        if flags != (0x1201 if language == 'en' else 0x3001):
            raise ValueError(f'{language}: wrong extended row language')
        table, = struct.unpack('<I', read(dispatch + firmware_row * 4, 4))
        destinations = {}
        for index in range(200):
            offset = table + index * 16
            record = read(offset, 16)
            if record != ctx.stock.read(offset, 16):
                raise ValueError(f'{language}: firmware row event changed')
            event, handler, predicate, destination = struct.unpack('<4I', record)
            if event in (0x256, 0x25b, 0x26f, 0x27e):
                destinations[event] = STATE_ANCHOR + destination * 44
            if event == 0x31e:
                break
        else:
            raise ValueError('Firmware row event table has no terminator')
        if len(destinations) != 4 or set(destinations.values()) != {0xc1839680}:
            raise ValueError(f'{language}: firmware row lost its stock page')
        checks.append(dict(language=language, stock_rows=stock_rows, firmware_page=hex(destinations[0x256])))
    return checks


def verify_format_menu(stock, image, report):
    """Drive menu actions and restore their records with a modeled card."""
    from verify_sound_settings import Fixture
    files = {}
    path = 'A:\\' + live_preferences.FILENAME
    fixture = Fixture(stock, image, report, files)
    offset = report['features']['live_capture_trial']['state_offset']
    command = RAM + 0x6000
    def select(ctx, row):
        ctx.u.mem_write(command + 22, struct.pack('<HH', 0, row))
        ctx.call(ctx.f['bitrate_action'], (command,))
    def finish_action(ctx):
        for address in (ctx.f['page_return'] & ~1, ctx.f['show_error'] & ~1, ctx.f['bitrate_labels'] & ~1,
                        0x1045f732,0x1045d54c):
            ctx.u.hook_add(UC_HOOK_CODE, lambda *args: ctx.ret(0), begin=address, end=address)
    finish_action(fixture)
    readings = []
    cases = [(2, ('iphone','google')), (2, ('both','google')), (3, ('both','huawei')),
             (2, ('android','huawei')), (3, ('android','google'))]
    fixed_layout = 'photo_editor' in report['features']['live_capture_trial']
    if fixed_layout:
        if fixture.word(offset+live_capture.LAYOUT) != 1:
            raise ValueError('A new card did not use the Huawei-compatible layout')
        cases = [(2,(fmt,layout)) for layout in ('huawei','google') for fmt in ('iphone','both','android')]
    for row, expected in cases:
        if fixed_layout and expected == ('iphone','google'):
            # A card configured by an older build retains its layout.
            magic = live_preferences.MAGIC
            files[path] = struct.pack('<4I', magic, 0, 0, ~magic & 0xffffffff)
            fixture = Fixture(stock, image, report, files)
            finish_action(fixture)
        select(fixture, row)
        if live_preferences.decode(files[path]) != expected or fixture.opened:
            raise ValueError('Menu did not save or close the format preference')
        if 'take_record_offset' in report['features']['live_capture_trial']:
            packed = live_preferences.FORMATS.index(expected[0]) | live_preferences.LAYOUTS.index(expected[1]) << 8
            if fixture.word(offset+live_capture.COMMITTED) != packed:
                raise ValueError('Menu did not update capture preferences after successful save')
        fresh = Fixture(stock, image, report, files)
        values = fresh.word(offset+live_capture.FORMAT), fresh.word(offset+live_capture.LAYOUT)
        if values != (live_preferences.FORMATS.index(expected[0]), live_preferences.LAYOUTS.index(expected[1])):
            raise ValueError('Menu preference did not survive fresh guest memory')
        readings.append(dict(output=expected[0], layout=expected[1], record=files[path].hex()))
    bad = Fixture(stock, image, report, {}, short_write=True)
    finish_action(bad)
    select(bad, 2)
    if bad.word(offset+live_capture.FORMAT) != 0 or bad.word(52) != 8:
        raise ValueError('Short write did not roll back the format selection')
    if 'take_record_offset' in report['features']['live_capture_trial'] and bad.word(offset+live_capture.COMMITTED):
        raise ValueError('Failed menu save changed subsequent capture preferences')
    return readings


def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('--source',type=Path,default=Path('Z_30_0120.bin'))
    p.add_argument('--output-dir',type=Path,required=True,help='New directory for offline artifacts')
    p.add_argument('--red-button',action='store_true',help='Build the integrated photo-mode red-button trial')
    args=p.parse_args()
    stock=extract_eg(args.source.read_bytes())
    image,report=build(stock,'live-photo',live_red_button=args.red_button)
    if args.red_button:
        from tempfile import TemporaryDirectory
        from verify_live_button_worker import verify as verify_red
        with TemporaryDirectory() as directory:
            trial = Path(directory)
            (trial/'EG209020.BIN').write_bytes(image)
            (trial/'report.json').write_text(json.dumps(report))
            checks = {fmt:verify_red(stock,trial,None,trial/fmt,fmt) for fmt in ('android','iphone','both')}
            report['red_button_checks']=checks
        args.output_dir.mkdir(parents=True,exist_ok=False)
        (args.output_dir/'EG209020.BIN').write_bytes(image)
        (args.output_dir/'report.json').write_text(json.dumps(report,indent=2),encoding='utf-8')
        print(f"Built the offline red-button trial. CRC {report['crc_residue']}. All three formats passed.")
        return
    report['offline_input_checks']=verify(stock,image,report)
    report['offline_worker_checks']=verify_worker(stock,image,report)
    report['native_shutter_position_checks']=verify_shutter_position(stock,image,report)
    report['offline_setup_checks']=verify_setup(stock,image,report)
    report['offline_format_preferences']=verify_format_menu(stock,image,report)
    from native_live_export import verify_writer
    report['native_huawei_writer_checks'] = verify_writer(stock, image, report)
    from native_live_playback import verify_exclusive_creation, verify_playback_export
    report['native_playback_export_checks'] = verify_playback_export(stock, image, report)
    report['native_exclusive_creation_checks'] = verify_exclusive_creation(stock, image)
    from native_live_frame_save import verify_card_commands, verify_card_publication, verify_frame_save, verify_history_records
    report['history_checks'] = verify_history_records(stock,image,report)
    report['native_frame_save_checks'] = verify_frame_save(stock, image, report)
    report['native_card_publication_checks'] = verify_card_publication(stock, image, report)
    report['native_card_command_checks'] = verify_card_commands(stock, image, report)
    from native_live_auto import verify_auto_export
    report['native_auto_export_checks'] = verify_auto_export(stock, image, report)
    from native_live_apple import verify_apple_writers, verify_card_task
    report['native_apple_writer_checks'] = verify_apple_writers(stock,image,report)
    report['native_pair_task_checks'] = verify_card_task(stock,image,report)
    args.output_dir.mkdir(parents=True,exist_ok=False)
    (args.output_dir/'EG209020.BIN').write_bytes(image)
    (args.output_dir/'report.json').write_text(json.dumps(report,indent=2),encoding='utf-8')
    print(f"Built {len(image)} bytes, CRC {report['crc_residue']}; {len(report['offline_input_checks'])} native input checks passed.")


if __name__=='__main__':
    main()
