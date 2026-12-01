"""Walk C 1.20 picture playback menus in the resident-loaded component guest."""
import struct
from contextlib import ExitStack

from unicorn import UC_HOOK_CODE
from unicorn.arm_const import UC_ARM_REG_R0, UC_ARM_REG_R1, UC_ARM_REG_R2, UC_ARM_REG_SP

from native_runtime import Context
from z30_extensions.features import live_capture as live, live_photo_editor as editor


def enter_retouch(guest, photo, expected_action):
    stock = guest.stock
    page_base = editor.FULL_SCREEN - 44
    current = editor.FULL_SCREEN
    visits = [1]
    def word(addr):
        return int.from_bytes(guest.u.mem_read(addr, 4), 'little')

    def activate(control, event):
        header = word(current + 40)
        if current != editor.FULL_SCREEN:
            guest.call(0x1045d54c, (current, control))
        cursor, first = struct.unpack('<2H', guest.u.mem_read(current + 22, 4))
        row = (cursor + first) & 0xffff
        if row >= (word(header + 20) & 0xffff) or word(word(header + 12) + 28 * row + 24) != control:
            raise ValueError(f'Playback failed to focus control {control:#x}')
        events = word(word(header + 16) + 4 * row)
        offset = guest.call(0x1045c898, (events, event))
        code, handler, predicate, dest = struct.unpack('<4I', guest.u.mem_read(events + 16 * offset, 16))
        if code != event or not handler or dest != 74 or (predicate and not guest.call(predicate, (current,))):
            raise ValueError(f'Playback control {control:#x} rejected event {event:#x}')
        return handler

    def navigate(cpu, *_):
        nonlocal current
        if cpu.reg_read(UC_ARM_REG_R0) != 3:
            raise ValueError('Playback requested another menu family')
        page = cpu.reg_read(UC_ARM_REG_R1)
        current = page_base + 44 * page
        visits.append(page)
        guest.ret(1)

    # The playback UI owns its current page and the cached DCF selection.
    page_table = stock.words(0x10457360, 1)[0]
    guest.map(page_table, 32)
    guest.u.mem_write(page_table + 12, struct.pack('<I', page_base))
    metadata = stock.words(0x1036683c, 1)[0]
    guest.map(metadata, 0x1700)
    guest.u.mem_write(metadata, struct.pack('<I', photo))
    for key in (0x3800, 0x3d1a, 0x3100, 0x3d0c):
        guest.seed(key)
    if guest.call(0x10465984, (editor.SELECTED_FILE,)) != photo:
        raise ValueError('Playback must already display the original capture')
    request = stock.words(0x1041e7e4, 1)[0] + 0x3c
    guest.map(request, 20)
    # Backing storage for the stock busy checks, starting with no pending device operation.
    guest.map(stock.words(0x10162fe4, 1)[0] - 0xec, 0x24)
    guest.map(stock.words(0x10231414, 1)[0], 1)
    guest.map(stock.words(0x102243dc, 1)[0] - 0x48, 8)
    with ExitStack() as hooks:
        def boundary(address, callback):
            h = guest.u.hook_add(UC_HOOK_CODE, callback, begin=address, end=address)
            hooks.callback(guest.u.hook_del, h)
        boundary(0x1046109a, lambda *_: guest.ret(current))
        boundary(0x1045f732, navigate)
        boundary(0x104408fc, lambda *_: guest.ret(metadata))
        media_ready = False
        errors = []

        def card_query(cpu, *_):
            query = cpu.reg_read(UC_ARM_REG_R2)
            if (cpu.reg_read(UC_ARM_REG_R0) != 0x42 or cpu.reg_read(UC_ARM_REG_R1) != 0x30
                    or word(query) != photo or word(query + 8) != 11):
                raise ValueError('Unexpected picture Retouch availability request')
            reply = word(cpu.reg_read(UC_ARM_REG_SP))
            if media_ready:
                guest.u.mem_write(reply + 4, bytes([1]))
            guest.ret(int(media_ready))

        def display_error(cpu, *_):
            descriptor = cpu.reg_read(UC_ARM_REG_R0)
            errors.append(int.from_bytes(guest.u.mem_read(descriptor + 16, 2), 'little'))
            guest.ret(0)

        boundary(0x103665ba, card_query)
        boundary(0x1051dbea, display_error)
        # Display history for a single full-screen photograph.
        boundary(0x104610ac, lambda *_: guest.ret(0))
        boundary(0x1043fc6a, lambda *_: guest.ret(1))
        def write_setting(cpu, *_):
            key = cpu.reg_read(UC_ARM_REG_R0)
            if key != 0x3d0c:
                raise ValueError(f'Unexpected playback setting {key:#x}')
            Context.set(guest, key, cpu.reg_read(UC_ARM_REG_R1))
            guest.ret(1)
        boundary(0x10465990, write_setting)
        guest.call(activate(0x24ac, 0x251), (current,))
        if visits != [1, 45]:
            raise ValueError(f'The photo did not open its i menu: {visits}')
        retouch = activate(0x2513, 0x256)
        guest.call(retouch, (current,))
        if visits != [1, 45] or errors != [0x63] or guest.call(0x10465984, (editor.SELECTED_FILE,)) != photo:
            raise ValueError('Unavailable photo failed to stay selected in the playback i menu')
        media_ready = True
        guest.call(retouch, (current,))
        if visits != [1, 45, 49] or word(request + 8) != photo or current != editor.PAGE:
            raise ValueError(f'Retouch did not receive the displayed photo: {visits}, {word(request+8):#x}')
        # The card wraps stock widget construction to bind the translated row.
        stock_init = stock.words(stock.words(editor.PAGE + 16, 1)[0], 1)[0]
        boundary(stock_init & ~1, lambda *_: guest.ret(0))
        guest.settings.labels.pop(live.EDITOR_SLOT, None)
        with guest.settings.screen():
            guest.call(word(word(current + 16)), (current,))
        header = word(current + 40)
        row = (word(header + 20) & 0xffff) - 1
        control = word(header + 12) + 28 * row
        label = guest.settings.labels[word(control)]
        if word(control) != live.EDITOR_SLOT or label != '选择实况封面':
            raise ValueError(f'Incorrect Retouch label: {label}')
        handlers = [activate(word(control + 24), event) for event in editor.ACCEPT]
        if any(handler != (expected_action | 1) for handler in handlers):
            raise ValueError('A Retouch activation failed to reach the Live editor')
        cursor, first = struct.unpack('<2H', guest.u.mem_read(current + 22, 4))
        capacity = word(header + 20) >> 16
        if not first <= row < first + capacity or cursor != row - first:
            raise ValueError('The Live cover row is outside the selected Retouch list window')
    return handlers[0], dict(pages=visits, selected_photo=photo, label=label, row=row,
                             first_visible_row=first, visible_capacity=capacity, unavailable_media_message=errors[0])
