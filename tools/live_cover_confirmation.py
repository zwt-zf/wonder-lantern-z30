"""Run the paused movie's Edit video menu and its Save current frame action."""
import struct
from contextlib import ExitStack

from unicorn import UC_HOOK_CODE
from unicorn.arm_const import UC_ARM_REG_LR, UC_ARM_REG_PC, UC_ARM_REG_R0, UC_ARM_REG_R1, UC_ARM_REG_R2, UC_ARM_REG_SP

from native_runtime import STACK, STOP
from z30_extensions.features.live_photo_editor import FULL_SCREEN


def verify_return_guards(guest, state, action, movie, cover):
    """Inject competing events at the stock save boundary in a loaded Live edit."""
    from native_runtime import Context
    from z30_extensions.features import live_auto_export as auto, live_capture as cap
    from z30_extensions.features.live_photo_editor import SELECTED_FILE

    def put(offset, value):
        guest.u.mem_write(state + offset, struct.pack('<I', value))

    def read(offset):
        return int.from_bytes(guest.u.mem_read(state + offset, 4), 'little')

    saved = bytes(guest.u.mem_read(state, cap.WORKSPACE))
    generation = read(cap.FRAME_SAVE) + 2
    cases = ('ordinary movie', 'JPEG still open', 'card changed', 'edit replaced',
             'history changed', 'different source', 'path mismatch', 'selection changed')
    try:
        for case in cases:
            guest.u.mem_write(state, saved)
            Context.set(guest, SELECTED_FILE, movie)
            if case == 'ordinary movie':
                put(cap.worker.ARM, 0)
            calls = []
            def finish(cpu, *_):
                calls.append(cpu.reg_read(UC_ARM_REG_R0))
                put(cap.FRAME_SAVE, generation)
                put(cap.FRAME_SAVE + 4, cover.key)
                put(cap.FRAME_SAVE + 8, movie + (32 if case == 'different source' else 0))
                put(cap.AUTO + auto.GEN, generation)
                put(cap.AUTO + auto.CLOSED, 0 if case == 'JPEG still open' else generation)
                name = cover.card_path.replace('DSC_', 'ABC_') if case == 'path mismatch' else cover.card_path
                cpu.mem_write(state + cap.AUTO + auto.PATH, name.encode() + bytes(1))
                for label, field in (('card changed', cap.CARD_EPOCH), ('edit replaced', cap.EDIT_SERIAL),
                                     ('history changed', cap.HISTORY_CHANGE)):
                    if case == label:
                        put(field, read(field) + 1)
                if case == 'selection changed':
                    Context.set(guest, SELECTED_FILE, movie + 32)
                guest.ret(17)

            page = FULL_SCREEN + 56 * 44
            with ExitStack() as hooks:
                for address, callback in ((0x10520ba2, finish), (0x1043f046, lambda *_: guest.ret(0))):
                    handle = guest.u.hook_add(UC_HOOK_CODE, callback, begin=address, end=address)
                    hooks.callback(guest.u.hook_del, handle)
                result = guest.call(action, (page,))
            selected = guest.call(0x10465984, (SELECTED_FILE,))
            if calls != [page] or result != 17 or selected != movie + (32 if case == 'selection changed' else 0):
                raise ValueError(f'Cover return changed the stock result or selection after {case}')
    finally:
        guest.u.mem_write(state, saved)
        Context.set(guest, SELECTED_FILE, movie)
    return list(cases)


def confirm_cover(guest, movie, action, current_page, finish_file, indexed_files, describe_cover):
    paused = FULL_SCREEN + 22 * 44
    edit_video = FULL_SCREEN + 56 * 44
    def word(address):
        return int.from_bytes(guest.u.mem_read(address, 4), 'little')

    def event(page, control, row, key):
        header = word(page + 40)
        if word(word(header + 12) + 28 * row + 24) != control:
            raise ValueError('Unexpected movie menu control')
        table = word(word(header + 16) + 4 * row)
        offset = guest.call(0x1045c898, (table, key))
        code, handler, predicate, target = struct.unpack('<4I', guest.u.mem_read(table + 16 * offset, 16))
        if code != key or not handler or target != 74 or (predicate and not guest.call(predicate, (page,))):
            raise ValueError('Movie menu declined the requested event')
        return handler

    with ExitStack() as hooks:
        def hook(address, callback):
            handle = guest.u.hook_add(UC_HOOK_CODE, callback, begin=address, end=address)
            hooks.callback(guest.u.hook_del, handle)

        described, verdicts = [], []
        def query(cpu, *_):
            request = cpu.reg_read(UC_ARM_REG_R2)
            code = cpu.reg_read(UC_ARM_REG_R0)
            reply = word(cpu.reg_read(UC_ARM_REG_SP))
            length = cpu.reg_read(UC_ARM_REG_R1)
            if (code, length) == (0x32, 0):
                guest.ret(1)
                return
            if (code, length) == (0x1a, 8):
                key = word(request)
                if key in indexed_files:
                    cpu.mem_write(reply, struct.pack('<3I', 0, key, 0))
                guest.ret(int(key in indexed_files))
                return
            if (code, length) == (3, 1):
                # Optional album-range hints are unavailable in this fixture.
                guest.ret(0)
                return
            if (code, length) == (0x0f, 12):
                key = word(request)
                describe_cover(key)
                described.append(key)
                # A camera JPEG in the unmodified system emulator returned
                # flags 0x001. A synthetic JPEG there returned 0x101.
                cpu.mem_write(reply, struct.pack('<I6xH', key, 1))
                guest.ret(1)
                return
            if (code, length, word(request),
                    word(request + 8), bytes(cpu.mem_read(request + 12, 2))) != (0x42, 0x30, movie, 2, bytes([18,19])):
                raise ValueError('Paused player did not query edit options for its own movie')
            cpu.mem_write(reply, bytes(4) + bytes([0,1]) + bytes(0x90))
            guest.ret(1)
        hook(0x103665ba, query)
        def verdict(cpu, *_):
            verdicts.append(cpu.reg_read(UC_ARM_REG_R0))
        hook(0x1051cb4e, verdict)
        for key in (0x577, 0x3d19):
            if key not in guest.properties:
                guest.seed(key)
        # Full-screen playback, a mounted volume and an idle widget stack.
        # Stock code looks up the chosen item, checks the returned metadata
        # and requests the full-screen photo page.
        for address in (0x10366774, 0x10462dd6, 0x104659da, 0x102f228c, 0x104610e6,
                        0x1043f0be, 0x10529a48, 0x10462d06):
            hook(address, lambda *_: guest.ret(0))
        # Display/timer services and the asynchronous stop/close of the decoder.
        # The stock exit routine owns the ordering and issues the final refresh.
        for address in (0x10450730, 0x10460350, 0x1045b654, 0x10463faa, 0x10451320,
                        0x104540ee, 0x1046024e, 0x10440486, 0x1043fbda, 0x10453fac,
                        0x1046499c, 0x1051ae80, 0x1045133a, 0x104409fa,
                        0x1040b6da, 0x1055f994, 0x1055f834, 0x1043f046):
            hook(address, lambda *_: guest.ret(0))
        if current_page() != paused:
            raise ValueError('Save current frame did not start on the paused movie page')
        guest.call(event(paused, 0x24bf, 0, 0x251), (paused,))
        if current_page() != edit_video or guest.call(0x10440100) != 2:
            raise ValueError('Paused movie did not open the Edit video menu')
        guest.call(0x1045d54c, (edit_video, 0x24fa))
        cursor, first = struct.unpack('<2H', guest.u.mem_read(edit_video + 22, 4))
        handler = event(edit_video, 0x24fa, cursor + first, 0x25b)
        if handler != action:
            raise ValueError('Save current frame did not reach its installed action')
        # Give the card task a turn after the native save has completed. Its
        # stack is separate from the suspended menu activation's stack.
        boundary = 0x10520bd0
        cpu = guest.u
        cpu.reg_write(UC_ARM_REG_R0, edit_video)
        cpu.reg_write(UC_ARM_REG_SP, STACK + 0xb0000)
        cpu.reg_write(UC_ARM_REG_LR, STOP | 1)
        pause = cpu.hook_add(UC_HOOK_CODE, lambda *_: cpu.emu_stop(), begin=boundary, end=boundary)
        try:
            cpu.emu_start(handler | 1, STOP, timeout=30000000, count=3000000)
        finally:
            cpu.hook_del(pause)
        if cpu.reg_read(UC_ARM_REG_PC) != boundary:
            raise ValueError('Save current frame did not finish its native player command')
        context = cpu.context_save()
        try:
            finish_file()
        finally:
            cpu.context_restore(context)
        cpu.emu_start(boundary | 1, STOP, timeout=30000000, count=3000000)
        if cpu.reg_read(UC_ARM_REG_PC) != STOP or cpu.reg_read(UC_ARM_REG_SP) != STACK + 0xb0000:
            raise ValueError('Save current frame did not return to the GUI with its stack restored')
        if verdicts != [1] * len(described):
            raise ValueError('Full-screen page did not accept every requested photo')
