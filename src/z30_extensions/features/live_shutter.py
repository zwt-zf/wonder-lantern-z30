"""Observe the ordinary still allocator during an owned C1.20 Live recording."""
from ..assembly import assemble, constant, invoke, jump
from . import live_auto_export as a, live_movie_worker as w
from .live_huawei import DCF_SUCCESS

SITE, ALLOCATE = 0x10153348, 0x1036297a
GROUP_SITE, GROUP_ALLOCATE = 0x10153314, 0x10362a94
SESSION, BUSY, SEEN, MOVIE, POSITION_SESSION, NEXT_FRAME, SIZE = 0, 4, 8, 12, 16, 20, 24
RECORDED_FRAMES, SEGMENT_FRAMES = 0x102acc80, 0x102acc88


def capture_position(plan, address):
    # These two recorder backends implement the public queries with word
    # loads. Backend 3 walks a file list and is unsuitable for a switch scan.
    backend, = plan.image.words(0x102a1668,1)
    module, = plan.image.words(0x102a1fc0,1)
    counters, = plan.image.words(0x102ace00,1)
    source = f'''
        push {{r4-r7,lr}}; sub sp,#12; mov r4,r0; ldr r5,[r4,#{SESSION}]; tst r5,#1; beq done;
        {constant('r1',module)} ldr r1,[r1,#4]; cmp r1,#1; bne done;
        {constant('r1',backend)} ldrb r7,[r1]; subs r1,r7,#1; cmp r1,#1; bhi done;
        mov r0,sp; {invoke(RECORDED_FRAMES)} ldr r6,[sp]; cmp r6,#1440; bhs done;
        movs r0,#0; mov r1,sp; {invoke(SEGMENT_FRAMES)} ldr r0,[sp]; cmp r0,r6; bne done;
        {constant('r0',counters)} ldrd r1,r2,[r0,#200]; orrs r1,r2; bne done;
        {constant('r1',backend)} ldrb r1,[r1]; cmp r1,r7; bne done;
        ldr r0,[r4,#{SESSION}]; cmp r0,r5; bne done;
        str r6,[r4,#{NEXT_FRAME}]; dmb ish; str r5,[r4,#{POSITION_SESSION}];
        done: add sp,#12; pop {{r4-r7,pc}};
    '''
    return assemble(source,address,160)


def install(plan, f, control, auto, take, epoch, trigger_epoch):
    # One producer owns the pending record across the stock allocation. An
    # overlapping request invalidates that shutter window without waiting in
    # CaptureService. The worker never opens a new window on a busy producer.
    settings, = plan.image.words(0x10153590, 1)
    addr = plan.alloc(bytes(768))
    # Both stock branches supply an output record in r5. Keep their distinct
    # arguments and resume at the original common continuation.
    for site, allocator, setup, return_lr, width, expected in (
        (SITE, ALLOCATE, f'add r2,sp,#8; ldrb r0,[r4,#20]; add r1,sp,#16; {constant("r3",settings)}',
         0x10153355, 8, '02aa207d04a9904b'),
        (GROUP_SITE, GROUP_ALLOCATE, 'ldrb r0,[r4,#21]; add r3,sp,#8; add r2,sp,#16;',
         0x1015331f, 12, '607d02ab04aa0ff2bbfb19e0'),
    ):
        entry = plan.alloc(bytes(80))
        wrapper = f'''{setup} push {{r11,lr}}; {constant('r11',allocator|1)}
            bl {addr:#x}; pop {{r11,lr}}; {constant('lr',return_lr)} ldr.w pc,=0x10153355;'''
        plan.put(entry,assemble(wrapper,entry,80))
        plan.edit(site,jump(site,entry,width),'Observe the still allocation in an owned recording',
                  bytes.fromhex(expected))
    source = f'''
        push {{r4-r10,lr}}; push {{r0-r3,r12,lr}}; mrs r10,apsr;
        movs r7,#0; {invoke(f['live_state'])} cmp r0,#0; beq allocate; mov r6,r0;
        ldr r0,[r6,#{w.FULL}]; cmp r0,#1; bne allocate;
        addw r8,r6,#{control}; ldr r9,[r8,#{SESSION}]; tst r9,#1; beq allocate;
        add r1,r8,#{BUSY};
        lock: ldrex r0,[r1]; cmp r0,#0; bne conflict;
        strex r0,r9,[r1]; cmp r0,#0; bne lock; dmb ish; movs r7,#1;
        ldr r0,[r8,#{SESSION}]; cmp r0,r9; bne allocate;
        ldr r0,[r8,#{SEEN}]; cmp r0,r9; beq conflict;
        str r9,[r8,#{SEEN}]; ldrb r0,[r4,#4]; cmp r0,#0; bne conflict;
        b allocate;
        conflict: clrex;
        invalidate: ldrex r0,[r8]; cmp r0,r9; bne cleared;
        add r2,r9,#1; strex r0,r2,[r8]; cmp r0,#0; bne invalidate;
        cleared: clrex; dmb ish;
        allocate: msr apsr_nzcvq,r10; pop {{r0-r3,r12,lr}};
        sub sp,#8; ldrd r12,lr,[sp,#48]; strd r12,lr,[sp]; blx r11;
        add sp,#8; push {{r0-r3,r12,lr}}; mrs r10,apsr;
        cmp r7,#0; beq restore; {constant('r1',DCF_SUCCESS)} cmp r0,r1; bne unlock;
        ldr r0,[r8,#{SESSION}]; cmp r0,r9; bne unlock; ldr r0,[r5]; cmp r0,#1; bne unlock;
        ldr r0,[r5,#4]; cmp r0,#1; bne unlock;
        ldr r7,[r5,#8]; tst r7,#15; bne unlock; ubfx r0,r7,#29,#2; cmp r0,#0; bne unlock;
        ubfx r0,r7,#19,#10; subs r0,#100; cmp r0,#900; bhs unlock;
        ubfx r0,r7,#5,#14; cmp r0,#0; beq unlock; movw r1,#9999; cmp r0,r1; bhi unlock;
        ldr r0,[r6,#{w.CANCEL}]; ldr r1,[r6,#{w.MANUAL}]; orrs r0,r1; bne unlock;
        ldr r0,[r6,#{w.END}]; cmp r0,#0; bne unlock;
        movs r0,#0x45; {invoke(w.SLOT)} {constant('r1',f['live_end']|1)} cmp r0,r1; bne unlock;
        {invoke(w.RECORDER_FILE_KEY)} cmp r0,#0; beq unlock; str r0,[r8,#{MOVIE}];
        ldr r0,[r6,#{epoch}]; ldr r1,[r6,#{trigger_epoch}]; cmp r0,r1; bne unlock;
        ldr r0,[r8,#{SESSION}]; cmp r0,r9; bne unlock;
        addw r1,r6,#{auto}; ldr r0,[r6,#{take}]; adds r0,#2; str r0,[r1,#{a.TAKE}];
        str r7,[r1,#{a.COVER}]; dmb ish; add r0,r9,#1; str r0,[r1,#{a.GEN}];
        unlock: dmb ish; movs r0,#0; str r0,[r8,#{BUSY}];
        restore: msr apsr_nzcvq,r10; pop {{r0-r3,r12,lr}}; pop {{r4-r10,pc}};
    '''
    plan.put(addr, assemble(source, addr, 768))
