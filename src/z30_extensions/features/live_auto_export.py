"""Correlate the player's allocated JPEG with the card service writer's close."""
from ..assembly import assemble, constant, invoke, jump
from . import live_huawei as h, live_movie_worker as w

GEN, TAKE, PATH, OPEN_GEN, FD, WROTE, CLOSED, DONE, INIT = 0, 4, 8, 44, 48, 52, 56, 60, 64
OPEN_KIND = 40  # first aligned word after the 30-byte DCF path
COVER, TICKET, RUN_TICKET, WAIT_INDEX, WORK = 68, 72, 76, 80, 84
CARD_REPLY = 0x102C87DC
QUEUE = 0x10199CDC
SIZES = dict(live_watch=384, live_wake=160, live_card_reply=768, live_export_worker=352,
             live_task_dispatch=144, live_publish_entry=896)


def routines(f, auto, frame, take, epoch, take_epoch, workspace, init, *, store_link=False):
    call = lambda key: invoke(f[key])
    prefix = b'A:\\DCIM\\'
    def match_word(start, word):
        return (constant('r2', int.from_bytes(word, 'little')) + f'add r1,r7,#{start};'
                + 'bl matches; cmp r0,#0; beq done;')
    # Playback task, before handing the frame job to the media service.
    # r0=state, r1=next selection generation, r2=cover key, r3=movie key.
    # The fifth argument identifies the take at the original pixel request.
    # Resolve the path in the worker after close: an allocation may precede
    # insertion into the DCF index.
    watch = f'''
        push {{r4-r8,lr}}; mov r4,r0; mov r5,r1; mov r6,r2; mov r7,r3;
        addw r8,r4,#{auto}; movs r0,#0; str r0,[r8,#{GEN}]; dmb ish;
        cmp r6,#0; beq done; tst r6,#15; bne done; cmp r5,#0; beq done;
        ldr r0,[r4,#{w.READY}]; cmp r0,#1; bne done;
        ldr r0,[r4,#{take}]; ldr r1,[sp,#24]; cmp r0,r1; bne done;
        cmp r0,#0; beq done; tst r0,#1; bne done;
        str r0,[r8,#{TAKE}]; dmb ish; ldr r0,[r4,#{take+4}]; cmp r0,r7; bne done;
        ldr r0,[r4,#{take+8}]; bic r0,r0,#256; cmp r0,#2; bhi done;
        fmt: ldr r0,[r4,#{epoch}]; ldr r1,[r4,#{take_epoch}]; cmp r0,r1; bne done;
        str r6,[r8,#{COVER}];
        dmb ish; ldr r1,[r4,#{take}]; ldr r2,[r8,#{TAKE}]; cmp r1,r2; bne done;
        dmb ish; str r5,[r8,#{GEN}]; done: pop {{r4-r8,pc}};
    '''
    # Either the close or the submission acknowledgement can arrive first.
    wake = f'''
        push {{r4,lr}}; mov r4,r0; ldr r1,[r4,#{auto+CLOSED}]; cmp r1,#0; beq done;
        dmb ish; ldr r2,[r4,#{auto+GEN}]; cmp r1,r2; bne done;
        ldr r2,[r4,#{frame}]; cmp r1,r2; bne done; ldr r2,[r4,#{frame+4}]; cmp r2,#0; beq done;
        ldr r2,[r4,#{w.READY}]; cmp r2,#1; bne done;
        add r0,r4,#{w.TASK}; movs r1,#2; {invoke(QUEUE)}
        done: pop {{r4,pc}};
    '''
    # C1.20 uses ordinary opens (5/13), writes (9) and closes (6), or the
    # buffered camera writer (28/30/29). The two handle spaces can overlap.
    # Buffered close carries the final 64-bit length, including every segment.
    observe = f'''
        push {{r4-r8,lr}}; mov r4,r0; ldrb r7,[r4,#156];
        cmp r7,#5; beq service; cmp r7,#13; beq service; cmp r7,#6; beq service; cmp r7,#9; beq service;
        sub r0,r7,#28; cmp r0,#2; bhi done;
        service: {call('live_state')} cmp r0,#0; beq done; mov r8,r0;
        addw r5,r8,#{auto}; ldr r6,[r5,#{GEN}]; cmp r6,#0; beq done; dmb ish;
        cmp r7,#28; beq writable; cmp r7,#13; beq writable; cmp r7,#5; bne transfer;
        ldr r1,[r4,#20]; tst r1,#3; beq done; writable: ldr r0,[r4,#160]; cmp r0,#0; blt done;
        ldr r7,[r4,#16]; cmp r7,#0; beq done; mov r1,r7; movs r3,#29;
        length: ldrb r0,[r1],#1; cmp r0,#0; beq done; subs r3,#1; bne length;
        ldrb r0,[r1]; cmp r0,#0; bne done;
        {match_word(0,prefix[:4])}{match_word(4,prefix[4:])}
        ldrb r0,[r7,#16]; cmp r0,#92; bne done;
        {match_word(25,b'.JPG')}
        add r1,r7,#8; movs r2,#3; bl decimal; ldr r3,[r5,#{COVER}];
        ubfx r3,r3,#19,#10; cmp r0,r3; bne done;
        add r1,r7,#21; movs r2,#4; bl decimal; ldr r3,[r5,#{COVER}];
        ubfx r3,r3,#5,#14; cmp r0,r3; bne done;
        dmb ish; ldr r0,[r5,#{GEN}]; cmp r0,r6; bne done;
        movs r0,#0; str r0,[r5,#{CLOSED}]; dmb ish;
        ldr r1,[r5,#{TICKET}]; adds r1,#1; str r1,[r5,#{TICKET}];
        ldr r1,[r5,#{OPEN_GEN}]; cmp r1,r6; beq ambiguous;
        add r1,r5,#{PATH}; movs r2,#30;
        copy_path: ldrb r3,[r7],#1; strb r3,[r1],#1; subs r2,#1; bne copy_path;
        str r0,[r5,#{WROTE}]; ldrb r1,[r4,#156]; str r1,[r5,#{OPEN_KIND}];
        ldr r0,[r4,#160]; str r0,[r5,#{FD}]; str r6,[r5,#{OPEN_GEN}]; b done;
        ambiguous: mvn r0,#0; str r0,[r5,#{FD}]; b done;
        transfer: ldr r1,[r5,#{OPEN_GEN}]; cmp r1,r6; bne done;
        ldr r1,[r4,#28]; ldr r2,[r5,#{FD}]; cmp r1,r2; bne done; cmp r2,#0; blt done;
        ldr r0,[r5,#{OPEN_KIND}]; cmp r0,#28; beq buffered;
        cmp r7,#6; beq close; cmp r7,#9; bne done; b write;
        buffered: cmp r7,#29; beq close; cmp r7,#30; bne done;
        write:
        ldr r0,[r4,#160]; cmp r0,#0; bne broken; ldr r1,[r4,#48]; cmp r1,#0; beq broken;
        ldr r0,[r1]; ldr r1,[r4,#44]; cmp r0,r1; bne broken; cmp r0,#0; beq done;
        ldr r1,[r5,#{WROTE}]; cmp r1,#0; blt done; adds r0,r1,r0; bcs broken; bmi broken; b mark;
        broken: mvn r0,#0; mark: str r0,[r5,#{WROTE}]; b done;
        close: movs r1,#0; str r1,[r5,#{OPEN_GEN}]; ldr r1,[r4,#160]; cmp r1,#0; bne done;
        ldr r1,[r5,#{WROTE}]; cmp r1,#0; ble done; cmp r7,#29; bne complete;
        ldrd r2,r3,[r4,#32]; cmp r3,#0; bne done; cmp r2,r1; bne done;
        complete: dmb ish; str r6,[r5,#{CLOSED}];
        mov r0,r8; {call('live_wake')}
        done: pop {{r4-r8,pc}};
        decimal: movs r0,#0;
        digit: ldrb r3,[r1],#1; subs r3,#48; cmp r3,#9; bhi invalid;
        add r0,r0,r0,lsl #2; add r0,r3,r0,lsl #1; subs r2,#1; bne digit; bx lr;
        invalid: mvn r0,#0; bx lr;
        matches: ldrb r0,[r1],#1; uxtb r3,r2; cmp r0,r3; bne different;
        lsrs r2,r2,#8; bne matches; movs r0,#1; bx lr; different: movs r0,#0; bx lr;
    '''
    # Completing an earlier ready export must precede a coalesced new
    # recording, which can supersede its shutter/take records.
    save_link = call('live_state') + call('live_store_link') if store_link else ''
    dispatch = f'''push {{r4,lr}}; mov r4,r0; tst r4,#2; beq capture;
        {call('live_export_worker')} {call('shutter_export_worker')} {call('shutter_pair_dispatch')} {call('playback_pair_dispatch')}
        {save_link}capture: tst r4,#1; beq done; movs r0,#1; {call('live_worker')}
        done: movs r0,#0; pop {{r4,pc}};'''
    worker = f'''
        push {{r4-r8,lr}}; sub sp,#40; {call('live_state')} cmp r0,#0; beq done; mov r4,r0; addw r5,r4,#{auto};
        ldr r6,[r5,#{CLOSED}]; cmp r6,#0; beq done; dmb ish;
        ldr r0,[r5,#{GEN}]; cmp r0,r6; bne done; ldr r0,[r5,#{DONE}]; cmp r0,r6; beq done;
        ldr r0,[r4,#{frame}]; cmp r0,r6; bne done; ldr r0,[r4,#{frame+4}]; cmp r0,#0; beq done;
        ldr r0,[r5,#{TAKE}]; ldr r1,[r4,#{take}]; cmp r0,r1; bne done;
        ldr r0,[r4,#{take_epoch}]; ldr r1,[r4,#{epoch}]; cmp r0,r1; bne done;
        ldr r8,[r5,#{TICKET}]; str r8,[r5,#{RUN_TICKET}]; str r8,[r5,#{WAIT_INDEX}]; dmb ish;
        mov r0,sp; movs r1,#36; {invoke(0x10199C40)}
        ldr r0,[r5,#{COVER}]; mov r1,sp; {invoke(h.DCF_PATH)}
        {constant('r1',h.DCF_SUCCESS)} cmp r0,r1; bne done; ldr r0,[sp,#32]; cmp r0,#29; bne done;
        add r1,r5,#{PATH}; mov r2,sp; movs r3,#30;
        compare: ldrb r0,[r1],#1; ldrb r7,[r2],#1; cmp r0,r7; bne done; subs r3,#1; bne compare;
        movs r0,#0; str r0,[r5,#{WAIT_INDEX}];
        addw r7,r4,#{workspace}; ldr r0,[r4,#{init}]; cmp r0,#0; bne publish;
        add.w r0,r7,#4096; mvn r1,#0; str r1,[r0]; str r1,[r0,#4]; str r1,[r0,#12];
        movs r1,#1; str r1,[r4,#{init}];
        publish: mov r0,r6; ldr r1,[r5,#{TAKE}]; mov r2,r7; {call('live_publish_entry')}
        cmp r0,#1; bne done; str r6,[r5,#{DONE}]; done: add sp,#40; pop {{r4-r8,pc}};
    '''
    return dict(live_watch=watch, live_wake=wake, live_card_reply=observe,
                live_task_dispatch=dispatch, live_export_worker=worker)


def install(plan, f):
    # The service has finished updating request.result and still owns the
    # request. Preserve the original completion signal and the caller's stack.
    address = plan.alloc(bytes(144))
    literal, = plan.image.words(0x102C8B90, 1)
    source = f'''
        push {{r0-r3,r12,lr}}; {constant('r0',plan.image.words(0x102C8730, 1)[0])} {invoke(f['live_card_reply'])}
        {constant('r0',plan.image.words(0x102C8730, 1)[0])} {invoke(f['shutter_card_reply'])}
        {constant('r0',plan.image.words(0x102C8730, 1)[0])} {invoke(f['history_io'])}
        pop {{r0-r3,r12,lr}}; mov r1,r6; {constant('r0',literal)}
        pop.w {{r2-r8,lr}}; ldr.w pc,={CARD_REPLY+9};
    '''
    plan.put(address, assemble(source, address, 144))
    plan.edit(CARD_REPLY, jump(CARD_REPLY, address), 'Observe completed card requests for the selected Live cover',
              bytes.fromhex('3146ec48bde8fc41'))


def observe_index_close(plan, f, lanes):
    # C1.20's indexed file wrapper closes the descriptor, updates directory
    # information and resets its handle before returning the raw close status.
    # The worker may already have looked up the new ID between those steps.
    site = 0x10338364
    checks = []
    for auto, wake in lanes:
        helper = plan.alloc(bytes(160))
        source = f'''
        push {{r4,lr}}; {invoke(f['live_state'])}
        cmp r0,#0; beq restore; addw r1,r0,#{auto}; ldr r2,[r1,#{WAIT_INDEX}];
        cmp r2,#0; beq restore; ldr r3,[r1,#{TICKET}]; cmp r2,r3; bne restore; dmb ish;
        ldr r2,[r4]; cmp r2,#0; beq restore; add r1,#{PATH}; movs r3,#30;
        compare: ldrb r12,[r2],#1; ldrb lr,[r1],#1; cmp r12,lr; bne restore;
        subs r3,#1; bne compare; {invoke(wake)}
        restore: pop {{r4,pc}};
        '''
        plan.put(helper,assemble(source,helper,160))
        checks.append(invoke(helper))
    address = plan.alloc(bytes(96))
    source = f'''
        cmp r5,#0; bne resume; push {{r0-r3,r12,lr}}; {''.join(checks)}
        pop {{r0-r3,r12,lr}};
        resume: mov r0,r5; pop.w {{r2-r6,lr}}; ldr.w pc,=0x103380e1;
    '''
    plan.put(address,assemble(source,address,96))
    plan.edit(site,jump(site,address),'Retry a closed Live JPEG after the stock index update',
              bytes.fromhex('2846bde87c40b9e6'))
