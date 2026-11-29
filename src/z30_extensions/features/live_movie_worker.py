"""Movie command worker for the offline Z30 Live capture trial.

The input producer latches FULL/CANCEL/MANUAL, the callback latches END,
and the worker consumes a one-shot arm only when it attempts recording.
A failed/uncertain completion inhibits subsequent arms until reboot.
"""
from ..assembly import constant as c, invoke as n

ARM, READY, ACTIVE, FULL, CANCEL, MANUAL, END, RESULT = 0, 8, 12, 16, 20, 24, 28, 32
TASK, CONFIG, TOTAL = 40, 92, 120
PRE_EDIT_ARM = 39  # red-button trial only, after the contact and stage bytes
START_MOVIE, STOP_MOVIE, SLOT, SLEEP = 0x1020A56A, 0x1020A5D6, 0x10061064, 0x1021994A
RECORDER_FILE_KEY = 0x10290132
SHUTTER_ROLE, READ_SETTING = 0x117A, 0x101990A0
MOVIE_FILE_TYPE, MP4 = 0x0C06, 1
HALF, SHUTTER, MOVIE = 0x80000000, 0x40000000, 0x2000
SIZES = dict(live_state=64, live_prepare=320, live_arm=128, live_event=288, live_worker=1088, live_end=128,
             live_entry=80)


def finish_take(f, take, at_trigger, card_epoch, trigger_epoch, shutter_auto, shutter_frame, history):
    """Finalize one owned take after stop. r4=state, r7=movie, r8=stop accepted,
    r9=closed shutter generation, r10=shutter control. Exit through idle.
    """
    from . import live_auto_export as a, live_shutter as shutter, live_history
    call = lambda key: n(f[key])
    return f"""release:cmp r8,#1;bne idle;ldr r0,[r4,#{END}];cmp r0,#1;bne idle;
        ldr r0,[r4,#{MANUAL}];ldr r1,[r4,#{CANCEL}];orrs r0,r1;bne idle;
        and r0,r7,#15;cmp r0,#6;bne idle;ubfx r0,r7,#29,#2;cmp r0,#0;bne idle;
        ubfx r0,r7,#19,#10;subs r0,#100;cmp r0,#900;bhs idle;
        ubfx r0,r7,#5,#14;cmp r0,#0;beq idle;movw r1,#9999;cmp r0,r1;bhi idle;
        ldr r2,[r4,#{trigger_epoch}];ldr r0,[r4,#{card_epoch}];cmp r0,r2;bne idle;
        mov r3,r2;ldr r2,[r4,#{at_trigger}];mov r1,r7;mov r0,r4;{call('remember_take')}
        cmp r9,#0;beq idle;ldr r1,[r4,#{shutter_auto+a.TAKE}];cmp r1,r0;bne idle;
        ldr r1,[r10,#{shutter.MOVIE}];cmp r1,r7;bne idle;
        addw r2,r4,#{shutter_frame};sub r0,r9,#1;str r0,[r2];dmb ish;
        ldr r1,[r4,#{shutter_auto+a.COVER}];str r1,[r2,#4];str r7,[r2,#8];dmb ish;str r9,[r2];
        ldr r0,[r4,#{take}];ubfx r0,r0,#1,#{live_history.INDEX_BITS};
        addw r2,r4,#{history};add r2,r2,r0,lsl #5;str r1,[r2,#16];dmb ish;
        ldr r0,[r10,#{shutter.POSITION_SESSION}];adds r0,#1;cmp r0,r9;bne shutter_wake;
        dmb ish;ldr r2,[r10,#{shutter.NEXT_FRAME}];ldr r1,[r4,#{take}];mov r0,r9;
        {call('shutter_pair_mark')}cmp r0,#1;beq idle;
        shutter_wake:mov r0,r4;{call('shutter_wake')}"""


def routines(f, offset, take, committed, at_trigger, card_epoch, trigger_epoch,
             shutter_control, shutter_auto, shutter_frame, history):
    from . import live_auto_export as a, live_shutter as shutter
    call = lambda key: n(f[key])
    terminal = c('r1', f['live_end'] | 1)
    state = f"""push {{r4,lr}};{call('get')}cmp r0,#0;beq done;
        {c('r1',offset)}add r0,r1;done:pop {{r4,pc}};"""
    # Register the worker without enabling capture. A failed or uncertain
    # registration stays unavailable until reboot to avoid creating two tasks.
    prepare = f"""push {{r4-r6,lr}};mov r4,r0;
        ldr r2,[r4,#{READY}];cmp r2,#1;beq prepared;cmp r2,#0;bne failed;
        ldr r2,[r4,#{ACTIVE}];cmp r2,#0;bne failed;
        movs r2,#2;str r2,[r4,#{READY}];
        add r5,r4,#{CONFIG};movs r1,#1;str r1,[r5];movs r1,#32;str r1,[r5,#4];
        movw r1,#16384;str r1,[r5,#8];{c('r1',0x494c4c57)}str r1,[r5,#16];
        add r6,r4,#{TASK};add r0,r6,#32;add r1,r5,#16;{n(0x10199D78)}
        ldr r0,[r6,#32];cmp r0,#0;ble failed;
        {c('r0',f['live_task_dispatch']|1)}str r0,[r6,#44];movs r0,#3;str r0,[r6,#48];
        mov r0,r6;{c('r1',f['live_entry']|1)}mov r2,r5;{n(0x10219876)}
        cmp r0,#0;bne failed;ldr r0,[r6];cmp r0,#0;ble failed;
        mov r0,r6;{n(0x10199CD6)}cmp r0,#0;bne failed;
        movs r0,#1;str r0,[r4,#{READY}];
        prepared:movs r0,#1;pop {{r4-r6,pc}};
        failed:movs r0,#0;pop {{r4-r6,pc}};"""
    arm = f"""push {{r4-r8,lr}};mov r4,r0;mov r8,r1;
        ldr r2,[r4,#{ACTIVE}];cmp r2,#0;bne busy;cmp r8,#0;beq arm_done;
        {call('live_prepare')}cmp r0,#1;bne done;
        arm_done:dmb ish;str r8,[r4,#{ARM}];b done;
        busy:cmp r8,#0;bne done;str r8,[r4,#{ARM}];movs r0,#1;str r0,[r4,#{CANCEL}];
        done:pop {{r4-r8,pc}};"""
    entry = f"""push {{r4-r6,lr}};{call('live_state')}cmp r0,#0;beq done;
        add r0,#{TASK};{n(0x10199C90)}done:pop {{r4-r6,pc}};"""
    # r0=state, r1=current SW0, r2=previous SW0, r3=current or previous SW1.
    event = f"""push {{r4-r6,lr}};mov r4,r0;
        ldr r5,[r4,#{ACTIVE}];cmp r5,#0;bne track;
        ldr r5,[r4,#{ARM}];subs r5,#1;cmp r5,#1;bhi done;
        ldr r6,[r4,#{READY}];cmp r6,#1;bne done;
        tst r1,#{HALF};beq done;tst r2,#{HALF};bne done;
        tst r3,#{MOVIE};bne done;
        tst r1,#{SHUTTER};bne done;
        movs r5,#0;
        str r5,[r4,#{FULL}];str r5,[r4,#{CANCEL}];str r5,[r4,#{MANUAL}];str r5,[r4,#{END}];
        ldr r6,[r4,#{committed}];str r6,[r4,#{at_trigger}];
        ldr r6,[r4,#{card_epoch}];str r6,[r4,#{trigger_epoch}];
        movs r5,#1;dmb ish;str r5,[r4,#{ACTIVE}];
        add r0,r4,#{TASK};movs r1,#1;{n(0x10199CDC)}cmp r0,#0;beq done;
        str r0,[r4,#{RESULT}];movs r5,#0;str r5,[r4,#{ACTIVE}];b done;
        track:movs r5,#1;tst r3,#{MOVIE};it ne;strne r5,[r4,#{MANUAL}];
        tst r1,#{SHUTTER};beq check_half;ldr r6,[r4,#{FULL}];cmp r6,#0;bne check_half;
        push {{r0-r3}};addw r0,r4,#{shutter_control};{call('shutter_position')}pop {{r0-r3}};
        dmb ish;str r5,[r4,#{FULL}];
        check_half:
        tst r1,#{HALF};bne done;ldr r6,[r4,#{FULL}];cmp r6,#0;bne done;
        str r5,[r4,#{CANCEL}];done:dmb ish;pop {{r4-r6,pc}};"""
    complete = f"""push {{r4,lr}};{c('r2',0x04100045)}cmp r0,r2;bne done;
        ldrb r4,[r1];adds r4,#1;{call('live_state')}cmp r0,#0;beq done;
        dmb ish;str r4,[r0,#{END}];done:movs r0,#0;pop {{r4,pc}};"""
    worker = f"""push {{r4-r10,lr}};tst r0,#1;beq done;
        {call('live_state')}cmp r0,#0;beq done;mov r4,r0;
        ldr r0,[r4,#{ACTIVE}];cmp r0,#1;bne done;
        movs r7,#0;movs r8,#0;movs r9,#0;addw r10,r4,#{shutter_control};
        ldr r0,[r4,#{FULL}];cmp r0,#0;bne release;
        ldr r0,[r4,#{CANCEL}];cmp r0,#0;bne release;
        ldr r0,[r4,#{MANUAL}];cmp r0,#0;bne release;
        movs r0,#0x45;{n(SLOT)}cmp r0,#0;bne release;
        movs r0,#0x10;{n(0x101894b0)}cmp r0,#0;bne release;
        movw r0,#{SHUTTER_ROLE};{n(READ_SETTING)}cmp r0,#0;bne release;
        movw r0,#{MOVIE_FILE_TYPE};{n(READ_SETTING)}cmp r0,#{MP4};beq start;
        movs r0,#0;str r0,[r4,#{ARM}];b release;start:
        dmb ish;ldr r0,[r4,#{FULL}];ldr r1,[r4,#{CANCEL}];orrs r0,r1;
        ldr r1,[r4,#{MANUAL}];orrs r0,r1;bne release;
        ldr r0,[r4,#{ARM}];cmp r0,#2;beq submit;cmp r0,#1;bne release;
        movs r0,#0;str r0,[r4,#{ARM}];submit:
        {c('r0',f['live_end']|1)}{n(START_MOVIE)}str r0,[r4,#{RESULT}];cmp r0,#0;bne release;
        ldr r0,[r10,#{shutter.BUSY}];cmp r0,#0;bne polling;
        ldr r0,[r10];adds r0,#1;beq polling;dmb ish;str r0,[r10];
        polling:movw r5,#500;movs r6,#75;
        poll:dmb ish;ldr r0,[r4,#{END}];cmp r0,#0;bne release;
        ldr r0,[r4,#{MANUAL}];cmp r0,#0;bne await_end;
        ldr r0,[r4,#{CANCEL}];cmp r0,#0;bne stop;
        ldr r0,[r4,#{FULL}];cmp r0,#0;beq before_full;
        cmp r6,#75;bne tail;{n(RECORDER_FILE_KEY)}mov r7,r0;
        tail:cmp r6,#0;beq stop;subs r6,#1;b nap;
        before_full:subs r5,#1;beq stop;
        nap:movs r0,#20;{n(SLEEP)}b poll;
        stop:ldr r1,[r10];tst r1,#1;beq check_key;adds r1,#1;str r1,[r10];dmb ish;
        ldr r0,[r10,#{shutter.BUSY}];cmp r0,#0;bne check_key;
        ldr r0,[r4,#{shutter_auto+a.GEN}];cmp r0,r1;it eq;moveq r9,r1;
        check_key:cmp r7,#0;beq owner;{n(RECORDER_FILE_KEY)}cmp r0,r7;beq owner;movs r7,#0;
        owner:movs r0,#0x45;{n(SLOT)}{terminal}cmp r0,r1;bne await_end;
        ldr r0,[r4,#{MANUAL}];cmp r0,#0;bne await_end;
        ldr r0,[r4,#{END}];cmp r0,#0;bne release;
        {n(STOP_MOVIE)}str r0,[r4,#{RESULT}];cmp r0,#0;bne await_end;movs r8,#1;
        await_end:movw r5,#500;
        wait_loop:ldr r0,[r4,#{END}];cmp r0,#0;bne release;
        movs r0,#20;{n(SLEEP)}subs r5,#1;bne wait_loop;
        movs r0,#2;str r0,[r4,#{READY}];movs r0,#0;str r0,[r4,#{ARM}];
        {finish_take(f, take, at_trigger, card_epoch, trigger_epoch, shutter_auto, shutter_frame, history)}
        idle:ldr r0,[r10];tst r0,#1;it ne;addne r0,#1;str r0,[r10];dmb ish;movs r0,#0;dmb ish;str r0,[r4,#{ACTIVE}];
        done:movs r0,#0;pop {{r4-r10,pc}};"""
    return dict(live_state=state, live_prepare=prepare, live_arm=arm, live_event=event, live_worker=worker,
                live_entry=entry, live_end=complete)
