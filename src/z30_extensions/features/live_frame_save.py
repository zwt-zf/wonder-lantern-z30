"""Observe one C1.20 movie-player still-frame job. Submission precedes card I/O."""
from ..assembly import assemble, constant, invoke, jump

SUBMIT_SITE = 0x103E7468
SUBMIT = 0x1021EF6A
MOVIE_KEY = 0x104E68A2
DECODE_ORDINAL = 0x104E6AE0
DECODE_SITE = 0x103E72FA
ACCEPTED, REJECTED = 0x103E7470, 0x103E7484
SLOT_SIZE = 12  # single playback-task writer: sequence, cover key, movie key


def install(plan, functions, offset, export, take_offset, epoch, take_epoch, latest,
            edit_serial, edit_mount, history_change, edit_pref, edit_movie, edit_change, red_button=False):
    from .live_movie_worker import PRE_EDIT_ARM
    restore_arm = f'ldrb r0,[r2,#{PRE_EDIT_ARM}];' if red_button else 'movs r0,#0;'
    state_getter = functions['live_state']
    # This function has a single stack epilogue, including its rejection paths.
    # Keep an activation-local snapshot beyond all 56 bytes owned by stock.
    for site,op,expected in ((0x103e72d2,'sub','8eb0'),(0x103e72f0,'add','0eb0')):
        plan.edit(site,assemble(f'{op} sp,#80',site,2),'Reserve the selected decode request on the player stack',
                  bytes.fromhex(expected))
    snapshot = plan.alloc(bytes(224))
    capture = f'''
        ldr.w r4,[r0,#0xd5c]; push {{r3,r12}}; {invoke(DECODE_ORDINAL)} pop {{r3,r12}};
        str r0,[sp,#56]; push {{r0-r3,r6,r7,r12,lr}}; mrs r7,apsr;
        {invoke(MOVIE_KEY)} str r0,[sp,#92];
        movs r1,#0; str r1,[sp,#100];
        {invoke(state_getter)} cmp r0,#0; beq store;
        ldr r1,[r0];cmp r1,#3;bne revision;
        ldr r1,[r0,#{edit_serial}];str r1,[sp,#100];
        ldr r1,[r0,#{epoch}];str r1,[sp,#104];
        ldr r1,[r0,#{history_change}];str r1,[sp,#108];
        revision:ldr r0,[r0,#{latest}]; store: str r0,[sp,#96];
        msr apsr_nzcvq,r7; pop {{r0-r3,r6,r7,r12,lr}}; {constant('lr',0x103e7303)}
        mov r1,r4; ldr.w pc,=0x103e7305;
    '''
    plan.put(snapshot,assemble(capture,snapshot,224))
    plan.edit(DECODE_SITE,jump(DECODE_SITE,snapshot,10),'Snapshot the original movie-player pixel request',
              bytes.fromhex('d0f85c4dfff0effb2146'))
    address = plan.alloc(bytes(640))
    # The stock caller already copied the allocation service's four words into
    # job+0x10. Its first allocated DCF key is the third word. Snapshot before
    # Submit because the media service can take ownership during that call.
    source = f'''
        add r0,sp,#20; push {{r4-r8,lr}}; push {{r0-r3,r12,lr}}; mrs r7,apsr;
        {invoke(MOVIE_KEY)} mov r5,r0; ldr r0,[sp];
        ldr r1,[r0,#4]; ldr r6,[r1,#24]; ldrd r2,r3,[r1,#16];
        cmp r2,#1; it eq; cmpeq r3,#1; it ne; movne r6,#0;
        {invoke(state_getter)} mov r4,r0; cmp r4,#0; beq submit_job;
        add r4,#{offset}; ldr r8,[r4]; add r8,#1; str r8,[r4]; dmb ish;
        ldr r1,[sp,#108]; cmp r1,r5; bne unmatched;
        sub r0,r4,#{offset}; mov r2,r5; ldr r1,[sp,#116]; cbz r1,ordinary;
        ldr r1,[sp,#104];subs r1,#1;cmp r1,#1440;bhs unmatched;
        mov r1,r6;movs r2,#0;bl valid_key;cmp r3,#0;beq unmatched;
        mov r1,r5;movs r2,#6;bl valid_key;cmp r3,#0;beq unmatched;
        add r1,sp,#112;mov r2,r5;{invoke(functions['select_old_movie'])}
        str r0,[sp,#112]; b selected;
        ordinary:ldr r1,[sp,#112];{invoke(functions['select_take'])} b selected;
        unmatched:movs r0,#0;str r0,[sp,#112];
        selected:mov r1,r0;
        sub sp,#8; str r1,[sp];
        sub r0,r4,#{offset}; add r1,r8,#1; mov r2,r6; mov r3,r5; {invoke(functions['live_watch'])}
        add sp,#8;
        submit_job: msr apsr_nzcvq,r7; pop {{r0-r3,r12,lr}};
        {invoke(SUBMIT)}
        push {{r0-r3,r12,lr}}; mrs r7,apsr;
        cmp r4,#0; beq resume;
        ldr r1,[sp]; cmp r1,#0; beq invalid;
        ldr r0,[sp,#116];cmp r0,#0;beq stock_keys;
        sub r2,r4,#{offset};ldr r1,[r2,#{edit_serial}];cmp r1,r0;bne invalid;
        ldr r0,[sp,#112];cmp r0,#0;beq invalid;ldr r1,[r2,#{take_offset}];cmp r1,r0;bne invalid;
        ldr r0,[sp,#120];ldr r1,[r2,#{epoch}];cmp r1,r0;bne invalid;
        ldr r0,[sp,#124];ldr r1,[r2,#{history_change}];cmp r1,r0;bne invalid;
        ldrex r1,[r2];cmp r1,#3;bne abandon;{restore_arm}strex r1,r0,[r2];cmp r1,#0;bne invalid;
        dmb ish;b stock_keys;abandon:clrex;b invalid;
        stock_keys:
        mov r1,r6; movs r2,#0; bl valid_key; cmp r3,#0; beq invalid;
        mov r1,r5; movs r2,#6; bl valid_key; cmp r3,#0; bne publish;
        invalid: movs r6,#0; movs r5,#0;
        publish: str r6,[r4,#4]; str r5,[r4,#8]; dmb ish; add r8,#1; str r8,[r4];
        cmp r6,#0; beq wake; ldr r1,[sp,#108]; cmp r1,r5; bne wake;
        ldr r2,[sp,#104]; subs r2,#1; ldr r1,[sp,#112]; mov r0,r8;
        {invoke(functions['playback_pair_mark'])} cmp r0,#1; beq resume;
        wake:
        sub r0,r4,#{offset}; {invoke(functions['live_wake'])}
        resume: msr apsr_nzcvq,r7; pop {{r0-r3,r12,lr}}; pop {{r4-r8,lr}};
        {constant('lr', SUBMIT_SITE + 7)}
        cbz r0, rejected; ldr.w pc,={ACCEPTED | 1};
        rejected: ldr.w pc,={REJECTED | 1};

        valid_key: movs r3,#0; and r12,r1,#15; cmp r12,r2; bne key_done;
        ubfx r12,r1,#29,#2; cmp r12,#0; bne key_done;
        ubfx r12,r1,#19,#10; sub r12,#100; cmp r12,#900; bhs key_done;
        ubfx r12,r1,#5,#14; cmp r12,#0; beq key_done;
        movw r2,#9999; cmp r12,r2; bhi key_done; movs r3,#1;
        key_done: bx lr;
    '''
    plan.put(address, assemble(source, address, 640))
    # Only the explicit menu action may bind a movie with no in-memory capture.
    # The player's JPEG job carries both DCF keys. Guard the interval from
    # requesting its pixels to submitting its write against remounts/rewrites.
    old = f'''
        push {{r4-r8,lr}};mov r4,r0; mov r5,r1;mov r6,r2;movs r0,#0;
        str r0,[r4,#{take_offset}];
        ldr r7,[r5,#4];cmp r7,#0;beq done;ldr r1,[r4,#{edit_serial}];cmp r1,r7;bne done;
        ldr r7,[r5,#8];ldr r1,[r4,#{edit_mount}];cmp r1,r7;bne done;
        ldr r8,[r5,#12];tst r8,#1;bne done;
        ldr r1,[r4,#{edit_movie}];cmp r6,r1;bne done;
        ldr r1,[r4,#{edit_change}];cmp r8,r1;bne done;
        ldr r1,[r4,#{history_change}];cmp r1,r8;bne done;
        ldr r1,[r4,#{epoch}];cmp r1,r7;bne done;
        ldr r2,[r4,#{edit_pref}];bic r1,r2,#256;cmp r1,#2;bhi done;
        ldr r1,[r4];cmp r1,#3;bne done;
        dmb ish;str r6,[r4,#{take_offset+4}];str r2,[r4,#{take_offset+8}];str r7,[r4,#{take_epoch}];
        ldr r3,[r4,#{offset}];adds r3,#1;beq done;dmb ish;str r3,[r4,#{take_offset}];dmb ish;
        ldr r1,[r4,#{epoch}];cmp r1,r7;bne invalid;
        ldr r1,[r4,#{history_change}];cmp r1,r8;bne invalid;
        ldr r1,[r4,#{latest}];ldr r2,[r5];cmp r1,r2;bne invalid;tst r1,#1;bne invalid;
        ldr r1,[r4,#{edit_serial}];ldr r2,[r5,#4];cmp r1,r2;bne invalid;
        mov r0,r3;b done;invalid:str r0,[r4,#{take_offset}];
        done:pop {{r4-r8,pc}};
    '''
    plan.put(functions['select_old_movie'], assemble(old, functions['select_old_movie'], 320))
    plan.edit(SUBMIT_SITE, jump(SUBMIT_SITE, address), 'Remember accepted movie-player still-frame file IDs',
              bytes.fromhex('05a837f67efd48b1'))
    readers = install_readers(plan, state_getter, offset, export, take_offset, epoch, take_epoch)
    return dict(site=hex(SUBMIT_SITE), decode_request_site=hex(DECODE_SITE), record_offset=offset,
                milestone='submitted', **readers)


def install_readers(plan, state_getter, offset, export, take_offset, epoch, take_epoch, *, google=False):
    # Worker supplies (observed generation, expected movie key, staging fd,
    # workspace) after a separate write-complete check on that card/session.
    # A new selection during streaming invalidates this staging result.
    consumer = plan.alloc(bytes(176))
    read_record = f'''
        push {{r4-r10,lr}}; mov r4,r0; mov r5,r1; mov r6,r2; mov r7,r3;
        cmp r4,#0; beq failed; tst r4,#1; bne failed; cmp r5,#0; beq failed;
        {invoke(state_getter)} cmp r0,#0; beq failed; add r8,r0,#{offset};
        ldr r1,[r8]; cmp r1,r4; bne failed; dmb ish;
        ldr r9,[r8,#4]; ldr r10,[r8,#8]; dmb ish;
        ldr r1,[r8]; cmp r1,r4; bne failed; cmp r10,r5; bne failed;
        cmp r9,#0; beq failed; mov r0,r9; mov r1,r10; mov r2,r6; mov r3,r7;
        {invoke(export)} cmp r0,#1; bne failed; dmb ish;
        ldr r1,[r8]; cmp r1,r4; beq done;
        failed: movs r0,#0; done: pop {{r4-r10,pc}};
    '''
    plan.put(consumer, assemble(read_record, consumer, 176))
    # r0 = frame generation, r1 = capture generation, r2/r3 = staging fd/workspace.
    # This entry only processes a Huawei selection for its own recorded MP4.
    captured = plan.alloc(bytes(176))
    eligible = f'''
        push {{r4-r8,lr}}; mov r4,r0; mov r5,r1; mov r6,r2; mov r7,r3;
        cmp r5,#0; beq failed; tst r5,#1; bne failed;
        {invoke(state_getter)} cmp r0,#0; beq failed; add r8,r0,#{take_offset};
        ldr r0,[r8]; cmp r0,r5; bne failed; dmb ish;
        ldr r1,[r8,#4]; ldr r2,[r8,#8]; ldr r3,[r8,#{take_epoch-take_offset}];
        ldr r0,[r8,#{epoch-take_offset}]; cmp r0,r3; bne failed; dmb ish;
        ldr r0,[r8]; cmp r0,r5; bne failed;
        {'' if google else 'sub.w r2,r2,#256;'} cmp r2,#0; beq pack; cmp r2,#2; bne failed;
        pack: mov r0,r4; mov r2,r6; mov r3,r7; {invoke(consumer)}
        cmp r0,#1; bne failed; dmb ish; ldr r1,[r8]; cmp r1,r5; bne failed;
        ldr r1,[r8,#{take_epoch-take_offset}]; ldr r2,[r8,#{epoch-take_offset}]; cmp r1,r2; beq done;
        failed: movs r0,#0; done: pop {{r4-r8,pc}};
    '''
    plan.put(captured, assemble(eligible, captured, 176))
    return dict(huawei_export=hex(consumer | 1), captured_huawei_export=hex(captured | 1))
