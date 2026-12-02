"""C 1.20 playback i-menu, Retouch for the displayed picture (type 3, page 49)."""
import struct

from ..assembly import assemble, constant, invoke
from . import live_history, live_movie_index, ui_text

PAGE = 0xC183FCD4
PLAYBACK_FALLBACK = 0xC183FBF8  # C 1.20 display request rejected, page (3, 44)
FULL_SCREEN = 0xC183F494  # page (3, 1) also renders "Cannot display this file"
META = 0xC1878020
SELECTED_FILE = 0x3D10  # also read by the stock Retouch actions on this page
PLAYER_BUSY_CALLBACK = 0xC1821BA4  # stock player checks this before commands 0x0f and 0x1a
ACCEPT = (0x256, 0x25B, 0x27E)


def install(plan, functions, label, identifier, red_button=False):
    from . import live_capture as cap

    im = plan.image
    page = im.words(PAGE, 11)
    header = im.words(META, 7)
    if (page[0], page[4], page[10], *header[3:6]) != (
            0x00310003, 0x107637A8, META, 0x1148BA18, 0x114A0338, 0x7000A):
        raise ValueError('Unexpected Z30 picture Retouch page')
    count = header[5] & 0xffff
    controls, dispatch = header[3:5]
    original = im.read(controls, count * 28)
    if identifier in [im.words(controls + 28*i + 24, 1)[0] for i in range(count)]:
        raise ValueError('Live cover control already exists in Retouch')
    # Use the native text-only row and its original navigation/touch behavior.
    row = list(im.words(controls + 28, 7))
    row[0], row[6] = cap.EDITOR_SLOT, identifier
    def table(flags):
        row[4] = flags
        return plan.alloc(original + struct.pack('<7I', *row))
    ascii_controls, unicode_controls = table(0x1201), table(0x3001)
    ui_text.configure_entry(plan, functions, ascii_controls, unicode_controls, 'editor_select')
    init = plan.alloc(bytes(96))
    original_init, = im.words(page[4], 1)
    seed = f"""{constant('r0',label)} movs r1,#{cap.EDITOR_SLOT}; movs r2,#0;
        {constant('r12',functions['text']|1)} bx r12;"""
    plan.put(functions['editor_label'], assemble(seed, functions['editor_label'], 48))
    wrapper = f'''push {{r4,lr}}; mov r4,r0; {invoke(functions['editor_select'])}
        {invoke(functions['editor_label'])}
        mov r0,r4; pop {{r4,lr}}; {constant('r12',original_init)} bx r12;'''
    plan.put(init, assemble(wrapper, init, 96))
    if im.words(PLAYBACK_FALLBACK, 1)[0] != (44 << 16 | 3):
        raise ValueError('Unexpected Z30 playback fallback page')
    action_size = 672 if red_button else 512
    action = plan.alloc(bytes(action_size))
    prior = f'ldrb r0,[r4,#{cap.worker.PRE_EDIT_ARM}];' if red_button else 'movs r0,#0;'
    remember_arm = f'strb r0,[r4,#{cap.worker.PRE_EDIT_ARM}];' if red_button else ''
    reserve = 'sub sp,#8;' if red_button else ''
    release = 'add sp,#8;' if red_button else ''
    missing = 'on_card' if red_button else 'done'
    on_card = ''
    history_pref = ''
    edit_pref = f'ldr r0,[r4,#{cap.FORMAT}]; ldr r1,[r4,#{cap.LAYOUT}]; orr r0,r0,r1,lsl #8;'
    check_page = f"{constant('r1',PLAYBACK_FALLBACK)} cmp r0,r1; bne done;"
    if red_button:
        if im.words(FULL_SCREEN, 1)[0] != (1 << 16 | 3):
            raise ValueError('Unexpected stock full-screen playback page')
        # The original refresh can open page (3,1) for both playable and
        # rejected items. Check the player's cached verdict for this exact
        # file. Never interpret another selection's metadata as a rejection.
        check_page = f'''{constant('r1',PLAYBACK_FALLBACK)} cmp r0,r1; beq rejected;
            {constant('r1',FULL_SCREEN)} cmp r0,r1; bne done;
            {invoke(0x1043f00c)} cmp r0,#0; beq done;
            mov r1,r0; ldr r0,[r1]; cmp r0,r9; bne done;
            movs r0,#1; {invoke(0x1054b528)} cmp r0,#0; bne done; rejected:'''
        on_card = f'''on_card: mov r0,r4;mov r1,r5;mov r2,sp;{invoke(functions['live_read_link'])}
            cmp r0,#0;beq done;mov r9,r0;
            movw r0,#{SELECTED_FILE};{invoke(0x10465984)}cmp r0,r5;bne done;
            ldr r0,[r4,#{cap.worker.ACTIVE}];cmp r0,#0;bne done;'''
        # Both lookup paths supply the preference of the original exposure.
        # The recording worker independently keeps the current menu setting.
        history_pref = 'ldr r0,[r3,#8]; str r0,[sp];'
        edit_pref = 'ldr r0,[sp];'
    # Only the photo whose actual JPEG allocation was observed may arm its
    # movie. A mounted card or reused movie number cannot inherit the edit.
    code = f'''push {{r4-r10,lr}}; {reserve}{invoke(functions['ensure'])} cmp r0,#0; beq done;
        {invoke(functions['live_state'])} mov r4,r0; cmp r4,#0; beq done;
        ldr r0,[r4,#{cap.worker.ACTIVE}]; cmp r0,#0; bne done;
        movw r0,#{SELECTED_FILE}; {invoke(0x10465984)} mov r5,r0;
        cmp r5,#0; beq done; tst r5,#15; bne done;
        ldr r6,[r4,#{cap.CARD_EPOCH}]; ldr r7,[r4,#{cap.HISTORY_CHANGE}]; tst r7,#1; bne done;
        ldr r8,[r4,#{cap.TAKE}]; tst r8,#1; bne done; mov r1,r8; movs r2,#{live_history.COUNT};
        scan: cmp r1,#0; beq {missing}; ubfx r0,r1,#1,#{live_history.INDEX_BITS};
        addw r3,r4,#{cap.HISTORY}; add r3,r3,r0,lsl #5; ldr r0,[r3]; cmp r0,r1; bne next;
        ldr r0,[r3,#16]; cmp r0,r5; bne next; ldr r0,[r3,#12]; cmp r0,r6; bne {missing};
        ldr r9,[r3,#4]; cmp r9,#0; beq {missing}; {history_pref} b found;
        next: subs r1,#2; subs r2,#1; bne scan; b {missing};{on_card}
        found: {constant('r0',PLAYER_BUSY_CALLBACK)} ldr r0,[r0]; cbz r0,ready;
        blx r0; cmp r0,#0; bne done;
        ready: dmb ish; ldr r0,[r4,#{cap.TAKE}]; cmp r0,r8; bne done;
        ldr r0,[r4,#{cap.HISTORY_CHANGE}]; cmp r0,r7; bne done;
        ldr r0,[r4,#{cap.CARD_EPOCH}]; cmp r0,r6; bne done;
        ldr r0,[r4]; cmp r0,#3; bne remember; {prior} str r0,[r4]; dmb ish;
        remember: {remember_arm} str r9,[r4,#{cap.EDIT_MOVIE}]; str r7,[r4,#{cap.EDIT_CHANGE}]; str r6,[r4,#{cap.EDIT_MOUNT}];
        ldr r0,[r4,#{cap.EDIT_SERIAL}]; adds r0,#1; it eq; moveq r0,#1; str r0,[r4,#{cap.EDIT_SERIAL}]; mov r10,r0;
        {edit_pref}str r0,[r4,#{cap.EDIT_PREF}];
        mov r0,r4; movs r1,#3; {invoke(functions['live_arm'])}
        ldr r0,[r4]; cmp r0,#3; bne done;
        movw r0,#{SELECTED_FILE}; mov r1,r9; {invoke(0x10465990)}
        movw r0,#{SELECTED_FILE}; {invoke(0x10465984)} cmp r0,r9; bne cancel;
        {invoke(0x1051D0D4)} {invoke(0x1046109A)}
        {check_page}
        ldr r0,[r4,#{cap.EDIT_SERIAL}]; cmp r0,r10; bne done;
        ldr r0,[r4]; cmp r0,#3; bne done;
        {prior} str r0,[r4]; dmb ish;
        ldr r0,[r4,#{cap.CARD_EPOCH}]; cmp r0,r6; bne done;
        ldr r0,[r4,#{cap.HISTORY_CHANGE}]; cmp r0,r7; bne done;
        movw r0,#{SELECTED_FILE}; {invoke(0x10465984)} cmp r0,r9; bne done;
        movw r0,#{SELECTED_FILE}; mov r1,r5; {invoke(0x10465990)}
        movw r0,#{SELECTED_FILE}; {invoke(0x10465984)} cmp r0,r5; bne done;
        movs r0,#3; movs r1,#49; {invoke(0x1045F732)} b done;
        cancel: {prior} str r0,[r4]; dmb ish;
        done: movs r0,#0; {release}pop {{r4-r10,pc}};'''
    plan.put(action, assemble(code, action, action_size))
    template, = im.words(dispatch + 4, 1)
    events = bytearray()
    for i in range(100):
        event, handler, predicate, dest = im.words(template + i*16, 4)
        if event in ACCEPT:
            if handler != 0x1051FA51 or dest != 0x4a:
                raise ValueError('Unexpected picture Retouch selection handler')
            handler = action | 1
        events.extend(struct.pack('<4I', event, handler, predicate, dest))
        if event == 0x31e:
            break
    else:
        raise ValueError('Missing picture Retouch event terminator')
    event_table = plan.alloc(events)
    new_dispatch = plan.alloc(im.read(dispatch, count*4) + struct.pack('<I', event_table))
    plan.edit(im.rom(META+12), struct.pack('<3I', ascii_controls, new_dispatch, header[5]+1),
              'Add Live cover selection to photo preview Retouch')
    plan.edit(page[4], struct.pack('<I', init|1), 'Prepare playback Live cover label',
              struct.pack('<I', original_init))
    boundary = dict(final_picture_order=hex(live_movie_index.install(plan, functions, cap))) if red_button else {}
    return dict(**boundary, page=hex(PAGE), row=count, action=hex(action), selected_property=hex(SELECTED_FILE),
                edit_movie_offset=cap.EDIT_MOVIE, edit_preference_offset=cap.EDIT_PREF,
                history_entry_size=live_history.ENTRY_SIZE,
                fallback_page=hex(PLAYBACK_FALLBACK), busy_callback_slot=hex(PLAYER_BUSY_CALLBACK),
                checks_full_screen_rejection=red_button)
