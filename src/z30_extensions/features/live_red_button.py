"""Photo-mode red-button capture for the offline Z30 C1.20 trial."""

from ..assembly import assemble, constant, invoke, jump
from . import live_capture as cap, live_shutter as still, live_auto_export as auto, live_movie_worker as w

PLAY = 2  # ID_SW1_PLAY, K on the camera
QUEUED, CLAIMED, WITHDRAWN = 1, 2, 3  # values of worker.ACTIVE for a red-button take


def worker_edits(plan, fn, body_contacts):
    def read(address, size):
        if plan.tail_base <= address < plan.address:
            offset = address - plan.tail_base
            return bytes(plan.tail[offset:offset + size])
        return plan.image.read(address, size)

    call = invoke
    edits = []

    def add(pc, raw):
        before = read(pc, len(raw))
        if len(before) != len(raw):
            raise ValueError('Overlay outside trial image')
        if any(pc < e['address'] + len(e['after'])//2 and pc+len(raw) > e['address'] for e in edits):
            raise ValueError('Overlapping trial edits')
        edits.append(dict(address=pc, before=before.hex(), after=raw.hex()))

    edge = fn['live_keys'] + 28
    original = bytes.fromhex('43ea0603')
    if not body_contacts:
        if read(edge,4) != original:
            raise ValueError('Expected the trial switch combiner at the input hook')
        add(edge, assemble('bic.w r3,r3,r6;', edge, 4))

    # The scanner only posts work. All potentially blocking calls run in the
    # existing trial worker. The three shutter-latch words serve as counters
    # and readbacks in this exclusive experiment.
    begin = ''
    posted = f'ldr r1,[r4,#{w.MANUAL}];adds r1,#1;str r1,[r4,#{w.MANUAL}];'
    if body_contacts:
        begin = f'''str r1,[r4,#{w.FULL}];str r1,[r4,#{w.MANUAL}];str r1,[r4,#{w.CANCEL}];
            ldr r1,[r4,#{cap.COMMITTED}];str r1,[r4,#{cap.AT_TRIGGER}];
            ldr r1,[r4,#{cap.CARD_EPOCH}];str r1,[r4,#{cap.TRIGGER_EPOCH}];'''
        posted = ''
    leave_edit = ''
    if body_contacts:
        # The scanner also builds a no-edge snapshot on resynchronization.
        # A held Live press must stay invisible on that path as well.
        sync_site = 0x101e3490
        sync_resume = 0x101e349c
        sync = fn['live_sync_key']
        original_sync = assemble('ldr r1,[r4,#4];sub.w r0,r4,#0x1b0;mov r2,r1;bl 0x101dd502;',
                                 sync_site, sync_resume-sync_site)
        if read(sync_site,len(original_sync)) != original_sync:
            raise ValueError('Unexpected stock SW1 resynchronization')
        sync_code = f"""push {{r3,r7,r12,lr}};mrs r7,apsr;{call(fn['live_state'])}
            ldr r1,[r4,#4];cbz r0,construct;ldr r0,[r0,#{cap.BUTTON_HELD}];cbz r0,construct;
            bic r1,r1,#{w.MOVIE};construct:msr apsr_nzcvq,r7;pop {{r3,r7,r12,lr}};
            sub.w r0,r4,#0x1b0;mov r2,r1;{call(cap.CONSTRUCTOR)}
            {constant('lr',sync_resume|1)}ldr.w pc,={sync_resume|1};"""
        add(sync,assemble(sync_code,sync,96))
        add(sync_site,jump(sync_site,sync,sync_resume-sync_site))
        # Observe K and a fresh physical half-press. Leave the original switch
        # record untouched so the playback task still decides where to go.
        switch = 0x1072e9a0
        if (read(switch,12)!=b'ID_SW1_PLAY\0' or
                plan.image.words(switch+36,1)[0]!=PLAY):
            raise ValueError('Unexpected playback switch')
        leave_edit = f'''ldr r0,[r4];cmp r0,#3;bne red;
            tst r3,#{PLAY};bne cancel_edit;
            bic r0,r1,r2;tst r0,#{w.HALF};beq done;
            cancel_edit:ldrex r0,[r4];cmp r0,#3;bne no_edit;
            ldrb r1,[r4,#{w.PRE_EDIT_ARM}];strex r0,r1,[r4];cmp r0,#0;bne cancel_edit;
            dmb ish;b done;no_edit:clrex;b done;red:'''
    event = f"""push {{r4,lr}}; mov r4,r0; {leave_edit}tst r3,#{w.MOVIE}; beq done;
        ldr r1,[r4,#{w.ARM}]; subs r1,#1;cmp r1,#1;bhi done;
        ldr r1,[r4,#{w.READY}]; cmp r1,#1; bne done;
        ldr r1,[r4,#{w.ACTIVE}]; cmp r1,#0; bne done;
        {begin}movs r1,#1; str r1,[r4,#{w.ACTIVE}]; dmb ish;
        add r0,r4,#{w.TASK}; {call(0x10199cdc)} cmp r0,#0; bne failed;
        {posted}b done;
        failed:
        str r0,[r4,#{w.RESULT}]; movs r1,#0; str r1,[r4,#{w.ACTIVE}];
        done: pop {{r4,pc}};"""
    add(fn['live_event'], assemble(event, fn['live_event'], w.SIZES['live_event']))
    attempt = f'ldr r0,[r4,#{w.FULL}];adds r0,#1;str r0,[r4,#{w.FULL}];'
    selected = f'str r0,[r4,#{w.CANCEL}];'
    shutter = f"""movs r0,#0x46;{call(w.SLOT)}cmp r0,#0;bne tail;
        movs r0,#0;str r0,[sp];str r0,[sp,#4];str r0,[sp,#8];str r0,[sp,#12];
        movs r0,#1;str r0,[sp,#16];mov r0,sp;adr r1,photo_notice;orr r1,r1,#1;
        {call(0x1020a630)}"""
    contact_routine = ''
    released = ''
    setup = open_window = close_window = stopped = claim = ''
    finish = ''
    saved = 'r4-r6'
    stage_store = 'str r5,[r4,#36];'
    if body_contacts:
        # The stock switch task owns its physical snapshots. Queue a fresh
        # scan and merge only our two shutter bits when that task runs.
        attempt = f"""movw r0,#{w.SHUTTER_ROLE};{call(w.READ_SETTING)}cmp r0,#0;bne idle;
            movw r0,#{w.MOVIE_FILE_TYPE};{call(w.READ_SETTING)}cmp r0,#{w.MP4};bne idle;
            ldrb r0,[r4,#37];cmp r0,#0;bne idle;"""
        saved = 'r4-r10'
        stage_store = 'strb r5,[r4,#38];'
        setup = f'''addw r10,r4,#{cap.SHUTTER_CONTROL};
            ldr r0,[r4,#{w.ACTIVE}];cmp r0,#{WITHDRAWN};beq idle;cmp r0,#{QUEUED};bne done;
            movs r7,#0;movs r8,#0;movs r9,#0;
            ldr r0,[r4,#{w.ARM}];cmp r0,#0;beq idle;'''
        # Playback can win while the task waits or checks the recorder. Once
        # this claim succeeds, K remains a stock key and does not abort a take.
        claim = f'''{call(fn['live_photo_view'])}cmp r0,#0;beq idle;
            add r0,r4,#{w.ACTIVE};movs r1,#{QUEUED};movs r2,#{CLAIMED};{call(fn['cas'])}
            cmp r0,#1;bne idle;'''
        open_window = f'''ldr r0,[r10,#{still.BUSY}];cmp r0,#0;bne after_open;
            ldr r0,[r10];tst r0,#1;bne after_open;adds r0,#1;dmb ish;str r0,[r10];after_open:'''
        close_window = f'''ldr r1,[r10];tst r1,#1;beq check_movie;adds r1,#1;str r1,[r10];dmb ish;
            ldr r0,[r10,#{still.BUSY}];cmp r0,#0;bne check_movie;
            ldr r0,[r4,#{cap.SHUTTER_AUTO+auto.GEN}];cmp r0,r1;it eq;moveq r9,r1;
            check_movie:{call(w.RECORDER_FILE_KEY)}cmp r0,r7;it ne;movne r7,#0;'''
        stopped = 'movs r8,#1;'
        finish = w.finish_take(fn,cap.TAKE,cap.AT_TRIGGER,cap.CARD_EPOCH,cap.TRIGGER_EPOCH,
                               cap.SHUTTER_AUTO,cap.SHUTTER_FRAME,cap.HISTORY)
        selected = ''
        sample, = plan.image.words(0x101e36f0,1)
        physical_shutter = f"{constant('r0',sample-0x74-0x3c)}ldr r0,[r0];tst r0,#{w.HALF|w.SHUTTER};"
        shutter = f"""ldr r0,[r4,#{w.CANCEL}];cmp r0,#0;bne tail;
            movs r0,#0x46;{call(w.SLOT)}cmp r0,#0;bne tail;
            {physical_shutter}bne tail;
            mov.w r0,#{w.HALF};bl contact;cmp r0,#1;bne release_contact;
            ldr r0,[r4,#{w.END}];cmp r0,#0;bne release_contact;
            ldr r0,[r4,#{w.CANCEL}];cmp r0,#0;bne release_contact;
            movs r0,#0x45;{call(w.SLOT)}{constant('r1',fn['live_end']|1)}cmp r0,r1;bne release_contact;
            {physical_shutter}bne release_contact;
            {call(w.RECORDER_FILE_KEY)}mov r7,r0;
            mov.w r0,#{w.HALF|w.SHUTTER};bl contact;cmp r0,#1;bne release_contact;
            mov.w r0,#{w.HALF};bl contact;
            release_contact:movs r0,#0;bl contact;"""
        contact_routine = f"""contact:push {{r5,r6,r7,lr}};mov r7,r0;
            lsrs r7,#24;strb r7,[r4,#36];dmb ish;movs r0,#1;{call(0x101e38fc)}
            movs r5,#25;b check_contact;
            contact_wait:movs r0,#4;{call(w.SLEEP)}subs r5,#1;
            check_contact:ldrb r0,[r4,#37];cmp r0,r7;beq contact_seen;cmp r5,#0;bne contact_wait;
            movs r0,#0;pop {{r5,r6,r7,pc}};
            contact_seen:movs r0,#1;pop {{r5,r6,r7,pc}};"""
        # The recorder can signal completion, then hand the slot to another
        # operation while our worker sleeps. Leave that operation's mode alone.
        released = f'''ldrb r0,[r4,#37];cmp r0,#0;bne uncertain;
            movs r0,#0x45;{call(w.SLOT)}cmp r0,#0;beq restore_mode;
            {constant('r1',fn['live_end']|1)}cmp r0,r1;bne idle;restore_mode:'''
        for entry, site, resume, prefix, primary in (
            (fn['live_keys']+128,0x101e338c,0x101e3396,'ldr r2,[r5];adds r0,r6,#4;ldr r1,[r4];',True),
            (fn['live_event']+160,0x101e3486,0x101e3490,'adds r0,r5,#4;ldr r1,[r4];mov r2,r1;',False),
        ):
            original_call = assemble(prefix + 'bl 0x101dd502;', site, 10)
            if read(site,resume-site) != original_call:
                raise ValueError('Unexpected stock shutter contact constructor')
            mask_offset = 36 if primary else 37
            latch = ''
            if primary:
                latch = f'''cmp r5,#0xc0;bne merge;cmp r6,#0x80;bne merge;
                    orr r0,r1,r2;tst r0,#{w.SHUTTER};bne merge;
                    addw r0,r4,#{cap.SHUTTER_CONTROL};{call(fn['shutter_position'])}
                    movs r0,#1;dmb ish;str r0,[r4,#{w.FULL}];
                    ldr r0,[sp];ldr r1,[sp,#4];ldr r2,[sp,#8];merge:ldr r0,[sp];'''
            merge = f"""{prefix}push {{r0-r2,r4-r8,r12,lr}};mrs r8,apsr;{call(fn['live_state'])}
                mov r4,r0;ldr r0,[sp];ldr r1,[sp,#4];ldr r2,[sp,#8];cmp r4,#0;beq construct;
                ldrb r5,[r4,#{mask_offset}];ldrb r6,[r4,#37];{latch}
                orr r1,r1,r5,lsl #24;orr r2,r2,r6,lsl #24;
                construct:msr apsr_nzcvq,r8;{call(0x101dd502)}"""
            if primary:
                merge += 'cbz r4,exit_merge;dmb ish;strb r5,[r4,#37];'
            merge += f"""exit_merge:add sp,#12;pop {{r4-r8,r12,lr}};{constant('lr',resume|1)}
                ldr.w pc,={resume|1};"""
            add(entry,assemble(merge,entry,192 if primary else 128))
            add(site,jump(site,entry,10))
    close_on_idle = 'ldr r0,[r10];tst r0,#1;it ne;addne r0,#1;str r0,[r10];dmb ish;' if body_contacts else ''
    code = f"""push {{{saved},lr}};sub sp,#24;tst r0,#1;beq done;
        {call(fn['live_state'])}cmp r0,#0;beq done;mov r4,r0;
        {setup}
        {call(0x10348b18)}cmp r0,#0;bne idle;
        {call(0x10351876)}cmp r0,#0;bne idle;
        {call(0x1020b56c)}cmp r0,#2;bne idle;
        movs r0,#0x45;{call(w.SLOT)}cmp r0,#0;bne idle;
        {attempt}{claim}
        movs r5,#0;str r5,[r4,#{w.END}];movs r5,#1;{stage_store}
        movs r0,#2;bl select_mode;movs r5,#2;{stage_store}{call(0x10351876)}{selected}
        cmp r0,#1;bne restore;
        {constant('r0',fn['live_end']|1)}{call(w.START_MOVIE)}str r0,[r4,#{w.RESULT}];
        cmp r0,#0;bne restore;{open_window}movw r0,#500;{call(w.SLEEP)}
        ldr r0,[r4,#{w.END}];cmp r0,#0;bne restore;
        movs r0,#0x45;{call(w.SLOT)}{constant('r1',fn['live_end']|1)}cmp r0,r1;bne uncertain;
        {shutter}
        tail:movw r0,#1000;{call(w.SLEEP)}
        ldr r0,[r4,#{w.END}];cmp r0,#0;bne restore;
        movs r0,#0x45;{call(w.SLOT)}{constant('r1',fn['live_end']|1)}cmp r0,r1;bne uncertain;
        {close_window}{call(w.STOP_MOVIE)}cmp r0,#0;bne uncertain;{stopped}movw r6,#500;
        b check_stop;wait_stop:movs r0,#20;{call(w.SLEEP)}subs r6,#1;
        check_stop:ldr r0,[r4,#{w.END}];cmp r0,#0;bne restore;cmp r6,#0;bne wait_stop;
        uncertain:movs r0,#2;str r0,[r4,#{w.READY}];b idle;
        restore:{released}movs r5,#3;{stage_store}movs r0,#1;bl select_mode;{call(0x10351876)}
        cmp r0,#0;bne uncertain;
        movs r5,#4;{stage_store}{finish}
        idle:{close_on_idle}movs r0,#0;dmb ish;str r0,[r4,#{w.ACTIVE}];
        done:movs r0,#0;add sp,#24;pop {{{saved},pc}};
        select_mode:push {{r3,lr}};str r0,[sp,#8];movs r1,#0;
        add r0,sp,#8;add r2,sp,#12;{call(0x10594aa8)}pop {{r3,pc}};
        {contact_routine}.balign 4;photo_notice:movs r0,#0;bx lr;"""
    add(fn['live_worker'], assemble(code, fn['live_worker'], w.SIZES['live_worker']))
    return edits


def install(plan, functions):
    for edit in worker_edits(plan, functions, True):
        address = edit['address']
        replacement = bytes.fromhex(edit['after'])
        if plan.tail_base <= address < plan.address:
            plan.put(address,replacement)
        else:
            plan.edit(address,replacement,'Merge the Live shutter with the local switch scan',bytes.fromhex(edit['before']))
