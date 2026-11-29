"""Join a playback/shutter frame number with its finalized capture on the card task."""
from ..assembly import constant, invoke

SIZE = 20  # selection, take, displayed frame, committed selection, committed take
SIZES = dict(pair_mark=192,pair_dispatch=224)


def routines(f, marker, frame, take, wake, config_slot):
    # One producer per source. A repeated notification may wake a pending
    # export, but cannot change which displayed frame an accepted JPEG denotes.
    mark = f'''
        push {{r4-r8,lr}}; mov r4,r0; mov r5,r1; mov r6,r2;
        cmp r4,#0; beq failed; cmp r5,#0; beq failed; orr r0,r4,r5; tst r0,#1; bne failed;
        cmp r6,#1440; bhs failed; {invoke(f['live_state'])} cmp r0,#0; beq failed; mov r7,r0;
        ldr r1,[r7,#{frame}]; cmp r1,r4; bne failed; ldr r1,[r7,#{take}]; cmp r1,r5; bne failed;
        ldr r1,[r7,#{frame+8}]; ldr r2,[r7,#{take+4}]; cmp r1,r2; bne failed;
        addw r8,r7,#{marker}; ldr r0,[r8]; cmp r0,r4; bne latch;
        ldr r0,[r8,#4]; cmp r0,r5; bne latch; ldr r0,[r8,#8]; cmp r0,r6; bne failed; b signal;
        latch: movs r0,#0; str r0,[r8]; dmb ish; str r5,[r8,#4]; str r6,[r8,#8];
        dmb ish; str r4,[r8]; signal: mov r0,r7; {invoke(wake)} movs r0,#1; b done;
        failed: movs r0,#0; done: pop {{r4-r8,pc}};
    '''
    run = f'''
        push {{r4-r8,lr}}; {invoke(f['live_state'])} cmp r0,#0; beq done; addw r4,r0,#{marker};
        ldr r5,[r4]; cmp r5,#0; beq done; dmb ish; ldr r6,[r4,#4]; ldr r7,[r4,#8];
        ldr r1,[r4,#12]; cmp r1,r5; bne check; ldr r1,[r4,#16]; cmp r1,r6; beq done;
        check: ldr r1,[r0,#{frame}]; cmp r1,r5; bne done; ldr r1,[r0,#{take}]; cmp r1,r6; bne done;
        dmb ish; ldr r1,[r4]; cmp r1,r5; bne done;
        {constant('r0',config_slot)} ldr r12,[r0]; cmp r12,#0; beq done;
        adds r0,#4; mov r1,r5; mov r2,r6; mov r3,r7; blx r12;
        cmp r0,#1; bne done; str r6,[r4,#16]; dmb ish; str r5,[r4,#12];
        done: pop {{r4-r8,pc}};
    '''
    return mark,run
