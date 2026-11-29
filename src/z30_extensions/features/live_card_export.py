"""Publish one Huawei Live JPEG using C1.20 card services.

The worker owns an exclusive workspace and a pinned mounted card for the
entire call. Files in DCIM are separate from the indexed source directories.
"""
from ..assembly import assemble, constant, invoke, jump
from .live_huawei import FS_OPEN, FS_CLOSE, PLAYBACK_WORK_SIZE

FS_RENAME, FS_REMOVE = 0x102C8B24, 0x102C8B4A
FLAGS, FD, TEMP, FINAL, MOUNT, OWNER_SIZE = 0, 4, 8, 32, 56, 60
WORK_SIZE = PLAYBACK_WORK_SIZE + OWNER_SIZE
CARD_DISPATCH = 0x1005F4FC
CARD_EVENTS = ('CardInsert', 'CardRemove', 'CardMountComplete', 'CardMountError', 'CardUnmountComplete',
               'CardUnmountError', 'CardFormatSyncStart', 'CardFormatSyncEnd', 'CardFormatAsyncStart',
               'CardFormatAsyncEnd', 'CardFirstMountReqested')


def observe_mount(plan, get_state, epoch):
    """Advance the mount generation before stock dispatch to card controllers."""
    for command, name in enumerate(CARD_EVENTS, 0x14):
        event, text = plan.image.words(0x114A2688 + command*28, 2)
        label = ('eSyscCommandId_' + name).encode() + b'\0'
        if event != command or plan.image.read(text, len(label)) != label:
            raise ValueError('Unexpected card command table')
    addr = plan.alloc(bytes(128))
    source = f'''
        ldr r0,[r0,#16]; cmp r0,#20; blo resume; cmp r0,#30; bhi resume;
        push {{r0-r3,r12,lr}}; {invoke(get_state)} cmp r0,#0; beq restore;
        add r0,#{epoch};
        retry: ldrex r1,[r0]; adds r1,#1; strex r2,r1,[r0]; cmp r2,#0; bne retry; dmb ish;
        restore: pop {{r0-r3,r12,lr}};
        resume: movs r4,#0; mov r6,r1; cmp r0,#80; ldr.w pc,={CARD_DISPATCH+9};
    '''
    plan.put(addr, assemble(source, addr, 128))
    plan.edit(CARD_DISPATCH, jump(CARD_DISPATCH, addr), 'Track card change during Live capture and export',
              bytes.fromhex('006900240e465028'))


def install(plan, address, get_state, frame_offset, take_offset, captured_export, epoch, take_epoch, auto, workspace, google_export):
    """r0/r1: frame and take generations. r2: aligned WORK_SIZE bytes.

    Initialize both input descriptor slots and owner.FD to -1, owner.FLAGS
    to zero. Nonzero flags on failure identify owned/potentially owned names
    needing recovery on that same mount. Bit 4 means rename was ambiguous.
    """
    from .live_auto_export import CLOSED, GEN, TICKET, RUN_TICKET
    prefix = plan.alloc(b'A:\\DCIM\\')
    source = f'''
        push {{r4-r11,r12,lr}}; mov r4,r0; mov r5,r1; mov r6,r2;
        cmp r6,#0; beq fail; tst r6,#3; bne fail;
        add.w r7,r6,#4096; ldr r0,[r7]; adds r0,#1; bne fail;
        ldr r0,[r7,#4]; adds r0,#1; bne fail; adds r7,#8;
        ldr r0,[r7,#{FLAGS}]; cmp r0,#0; bne fail;
        ldr r0,[r7,#{FD}]; adds r0,#1; bne fail;
        {invoke(get_state)} cmp r0,#0; beq fail; ldr r11,[r0,#{epoch}];
        bl eligible_cover; cmp r0,#0; beq fail; str r11,[r7,#{MOUNT}]; lsr r8,r0,#5;
        add r9,r7,#{TEMP}; add r10,r7,#{FINAL};
        {constant('r0', prefix)} ldm r0,{{r1,r2}}; strd r1,r2,[r9]; strd r1,r2,[r10];
        {invoke(get_state)} cmp r0,#0; beq fail; ldr r1,[r0,#{take_offset+8}]; tst r1,#256; beq google_name;
        movs r1,#76; strb r1,[r9,#8]; strb r1,[r10,#8]; movs r2,#15;
        hex_digit: and r1,r8,#15; cmp r1,#10; it hs; addhs r1,#7; add r1,#48;
        strb r1,[r9,r2]; strb r1,[r10,r2]; lsr r8,#4; subs r2,#1; cmp r2,#8; bhi hex_digit;
        {constant('r8',captured_export|1)} b extensions;
        google_name: movs r2,#13;
        base32_digit: and r1,r8,#31; cmp r1,#10; it hs; addhs r1,#7; add r1,#48;
        strb r1,[r9,r2]; strb r1,[r10,r2]; lsr r8,#5; subs r2,#1; cmp r2,#8; bhs base32_digit;
        movw r1,#0x504d; strh r1,[r9,#14]; strh r1,[r10,#14]; {constant('r8',google_export|1)}
        extensions: {constant('r1', int.from_bytes(b'.TMP','little'))} str r1,[r9,#16];
        {constant('r1', int.from_bytes(b'.JPG','little'))} str r1,[r10,#16];
        movs r1,#0; strb r1,[r9,#20]; strb r1,[r10,#20];
        mov r0,r9; bl reserve; cmp r0,#0; blt fail; movs r1,#1; str r1,[r7];
        bl same_mount; cmp r0,#0; beq fail; ldr r2,[r7,#{FD}];
        mov r0,r4; mov r1,r5; mov r3,r6; blx r8;
        mov r8,r0; bl same_mount; cmp r0,#0; beq fail; bl close_owned; cmp r0,#0; bne fail;
        cmp r8,#1; bne discard_stage; bl eligible_cover; cmp r0,#0; beq discard_stage;
        mov r0,r10; bl reserve; cmp r0,#0; blt discard_stage;
        movs r0,#3; str r0,[r7]; bl same_mount; cmp r0,#0; beq fail; bl close_owned; cmp r0,#0; bne fail;
        bl eligible_cover; cmp r0,#0; beq discard_both;
        mov r0,r9; mov r1,r10; {invoke(FS_RENAME)} cmp r0,#0; blt uncertain;
        movs r0,#0; str r0,[r7]; movs r0,#1; b done;
        uncertain: movs r0,#7; str r0,[r7]; b fail;
        discard_both: bl same_mount; cmp r0,#0; beq fail; mov r0,r10; {invoke(FS_REMOVE)} cmp r0,#0; blt discard_stage;
        movs r0,#1; str r0,[r7];
        discard_stage: bl same_mount; cmp r0,#0; beq fail; mov r0,r9; {invoke(FS_REMOVE)} cmp r0,#0; blt fail;
        ldr r0,[r7]; bic r0,r0,#1; str r0,[r7];
        fail: movs r0,#0; done: pop {{r4-r11,r12,pc}};

        same_mount: push {{r3,lr}}; {invoke(get_state)} cmp r0,#0; beq mount_done;
        ldr r0,[r0,#{epoch}]; cmp r0,r11; mov.w r0,#0; it eq; moveq r0,#1;
        mount_done: pop {{r3,pc}};

        reserve: push {{r3,lr}}; movw r1,#257; movs r2,#0; {invoke(FS_OPEN)}
        cmp r0,#0; it ge; strge r0,[r7,#{FD}]; pop {{r3,pc}};
        close_owned: push {{r3,lr}}; ldr r0,[r7,#{FD}]; {invoke(FS_CLOSE)}
        cmp r0,#0; bne closed; mvn r1,#0; str r1,[r7,#{FD}]; closed: pop {{r3,pc}};

        eligible_cover: push {{r3,lr}}; cmp r4,#0; beq invalid; cmp r5,#0; beq invalid;
        orr r0,r4,r5; tst r0,#1; bne invalid;
        {invoke(get_state)} cmp r0,#0; beq invalid;
        mov r12,r0; addw r1,r0,#{workspace}; cmp r1,r6; bne check_frame;
        ldr r1,[r0,#{auto+GEN}]; cmp r1,r4; bne invalid; ldr r1,[r0,#{auto+CLOSED}]; cmp r1,r4; bne invalid;
        ldr r1,[r0,#{auto+TICKET}]; ldr r2,[r0,#{auto+RUN_TICKET}]; cmp r1,r2; bne invalid;
        check_frame: add r1,r0,#{frame_offset}; add r2,r0,#{take_offset};
        ldr r0,[r1]; cmp r0,r4; bne invalid; ldr r0,[r2]; cmp r0,r5; bne invalid; dmb ish;
        ldr r0,[r2,#8]; bic r0,r0,#256; cmp r0,#2; beq formats_ok; cmp r0,#0; bne invalid;
        formats_ok: ldr r0,[r12,#{take_epoch}]; cmp r0,r11; bne invalid;
        ldr r0,[r2,#4]; cmp r0,#0; beq invalid; ldr r3,[r1,#8]; cmp r0,r3; bne invalid;
        ldr r0,[r1,#4]; dmb ish; ldr r3,[r1]; cmp r3,r4; bne invalid;
        ldr r3,[r2]; cmp r3,r5; bne invalid; ldr r3,[r12,#{epoch}]; cmp r3,r11; beq checked;
        invalid: movs r0,#0; checked: pop {{r3,pc}};
    '''
    plan.put(address, assemble(source, address, 896))
    return address | 1
