"""Per-mount capture records used by the movie player in the same boot."""
from ..assembly import assemble, constant, invoke

# Revision, movie key, output preference, mount and associated shutter JPEG.
INDEX_BITS = 6
COUNT = 1 << INDEX_BITS
ENTRY_SIZE = 32


def install(plan, f, latest, latest_mount, mount, selected, history):
    change = history + COUNT * ENTRY_SIZE
    # Only the recording worker owns this revision. An odd value covers the
    # entire update, including invalidating a previous playback projection.
    remember = f'''
        push {{r4-r7,lr}}; mov r4,r0; ldr r5,[r4,#{latest}]; adds r5,#1;
        str r5,[r4,#{latest}]; dmb ish; movs r0,#0; str r0,[r4,#{selected}];
        adds r5,#1; ubfx r6,r5,#1,#{INDEX_BITS}; addw r7,r4,#{history};
        add r7,r7,r6,lsl #5; str r0,[r7,#16]; str r5,[r7]; strd r1,r2,[r7,#4]; str r3,[r7,#12];
        strd r1,r2,[r4,#{latest+4}]; str r3,[r4,#{latest_mount}];
        dmb ish; str r5,[r4,#{latest}]; mov r0,r5; pop {{r4-r7,pc}};
    '''
    # r1 is the *latest revision at decode request*, even when the user
    # selected an older movie. Publish only while the same card and revision
    # still apply. The caller has already invalidated the old frame selection.
    select = f'''
        push {{r4-r10,lr}}; mov r4,r0; mov r5,r1; mov r6,r2;
        movs r0,#0; str r0,[r4,#{selected}]; dmb ish;
        cmp r5,#0; beq done; tst r5,#1; bne done; cmp r6,#0; beq done;
        ldr r9,[r4,#{change}]; tst r9,#1; bne done;
        ldr r1,[r4,#{latest}]; cmp r1,r5; bne done; dmb ish;
        ldr r7,[r4,#{mount}]; ldr r1,[r4,#{latest+4}]; cmp r1,r6; bne older;
        ldr r2,[r4,#{latest+8}]; ldr r3,[r4,#{latest_mount}]; b found;
        older: mov r0,r5; movs r8,#{COUNT-1};
        scan: subs r0,#2; beq done; ubfx r1,r0,#1,#{INDEX_BITS}; addw r2,r4,#{history};
        add r2,r2,r1,lsl #5; ldr r1,[r2]; cmp r1,r0; bne next;
        ldr r1,[r2,#4]; cmp r1,r6; bne next; ldrd r2,r3,[r2,#8]; b found;
        next: subs r8,#1; bne scan; b done;
        found: cmp r3,r7; bne done; bic r1,r2,#256; cmp r1,#2; bhi done;
        str r6,[r4,#{selected+4}]; strd r2,r7,[r4,#{selected+8}]; dmb ish;
        str r5,[r4,#{selected}]; dmb ish; ldr r1,[r4,#{latest}]; cmp r1,r5; bne invalidate;
        ldr r1,[r4,#{mount}]; cmp r1,r7; bne invalidate;
        ldr r1,[r4,#{change}]; cmp r1,r9; bne invalidate; mov r0,r5; pop {{r4-r10,pc}};
        invalidate: movs r0,#0; str r0,[r4,#{selected}]; dmb ish;
        done: movs r0,#0; pop {{r4-r10,pc}};
    '''
    # The card-service task is the only writer of the change counter. The
    # paths remain owned by the original request until its completion signal.
    # Invalidate by folder/file number, including alternate DCF flag bits.
    prefix = plan.alloc(b'A:\\DCIM\\')
    suffix = plan.alloc(b'.MP4')
    forget = f'''
        push {{r4-r10,lr}}; mov r5,r0; ldrb r0,[r5,#156];
        cmp r0,#5; beq opened; cmp r0,#13; beq one; cmp r0,#28; beq one; cmp r0,#15; beq removed;
        cmp r0,#14; bne end; ldr r0,[r5,#160]; cmp r0,#0; bne end;
        ldr r0,[r5,#76]; bl path; ldr r0,[r5,#80]; b last;
        opened: ldr r0,[r5,#20]; tst r0,#3; beq end;
        one: ldr r0,[r5,#160]; cmp r0,#0; blt end; b single;
        removed: ldr r0,[r5,#160]; cmp r0,#0; bne end;
        single: ldr r0,[r5,#16];
        last: bl path; end: pop {{r4-r10,pc}};
        path: push {{r5,lr}}; cmp r0,#0; beq leave; mov r4,r0; movs r1,#0;
        length: ldrb r2,[r4,r1]; cmp r2,#0; beq measured; adds r1,#1; cmp r1,#30; blo length; b leave;
        measured: cmp r1,#29; bne leave; mov r0,r4; {constant('r1',prefix)} movs r2,#8;
        bl match; cmp r0,#0; beq leave; ldrb r1,[r4,#16]; cmp r1,#92; beq ext; cmp r1,#47; bne leave;
        ext: add r0,r4,#25; {constant('r1',suffix)} movs r2,#4; bl match; cmp r0,#0; beq leave;
        add r0,r4,#8; movs r1,#3; bl decimal; cmp r0,#100; blo leave; mov r6,r0;
        add r0,r4,#21; movs r1,#4; bl decimal; cmp r0,#0; beq leave; orr r6,r0,r6,lsl #14;
        {invoke(f['live_state'])} cmp r0,#0; beq leave; mov r4,r0;
        ldr r0,[r4,#{change}]; adds r0,#1; str r0,[r4,#{change}]; dmb ish;
        addw r0,r4,#{latest+4}; bl erase; addw r0,r4,#{selected+4}; bl erase;
        addw r7,r4,#{history+4}; movs r8,#{COUNT};
        slots: mov r0,r7; bl erase; adds r7,#{ENTRY_SIZE}; subs r8,#1; bne slots;
        dmb ish; ldr r0,[r4,#{change}]; adds r0,#1; str r0,[r4,#{change}];
        leave: pop {{r5,pc}};
        match: ldrb r3,[r0],#1; cmp r3,#47; it eq; moveq r3,#92;
        sub r12,r3,#97; cmp r12,#25; it ls; subls r3,#32;
        ldrb r12,[r1],#1; cmp r3,r12; bne bad; subs r2,#1; bne match; movs r0,#1; bx lr;
        decimal: movs r2,#0;
        digit: ldrb r3,[r0],#1; subs r3,#48; cmp r3,#9; bhi bad;
        add r2,r2,r2,lsl #2; add r2,r3,r2,lsl #1; subs r1,#1; bne digit; mov r0,r2; bx lr;
        bad: movs r0,#0; bx lr;
        erase: ldrex r1,[r0]; ubfx r1,r1,#5,#24; cmp r1,r6; bne keep;
        movs r1,#0; strex r2,r1,[r0]; cmp r2,#0; bne erase; bx lr;
        keep: clrex; bx lr;
    '''
    for name,source,size in [('remember_take',remember,128),('select_take',select,256),('history_io',forget,448)]:
        plan.put(f[name],assemble(source,f[name],size))
