"""Exercise the paused C1.20 movie page with its original left and right events."""
import struct
from contextlib import ExitStack, contextmanager

from unicorn import UC_HOOK_CODE
from unicorn.arm_const import UC_ARM_REG_LR, UC_ARM_REG_PC, UC_ARM_REG_R0, UC_ARM_REG_R1

from z30_extensions.features.live_photo_editor import FULL_SCREEN


@contextmanager
def player_ui_events(guest, wake_sites, flag):
    """Schedule the stock player task and deliver its completion to the UI mailbox."""
    mailbox = guest.stock.words(0x1055ff9c, 1)[0] + 8
    wakes, notifications, waits = [], [], []

    def queue_worker(cpu, address, size, _):
        if cpu.reg_read(UC_ARM_REG_R1) != flag:
            raise ValueError('Unexpected wake from the movie command sender')
        wakes.append(flag)
        cpu.reg_write(UC_ARM_REG_R0, flag)
        cpu.reg_write(UC_ARM_REG_LR, (address + size) | 1)
        cpu.reg_write(UC_ARM_REG_PC, 0x103e853d)

    def ui_event(cpu, address, *_):
        if address == 0x104e532a:
            event = cpu.reg_read(UC_ARM_REG_R0)
            notifications.append(event)
            cpu.mem_write(mailbox, struct.pack('<I', event))
        elif address == 0x104628e0:
            event = int.from_bytes(cpu.mem_read(mailbox, 4), 'little')
            if cpu.reg_read(UC_ARM_REG_R1) != 0x10000 or not event or len(waits) >= len(notifications):
                raise ValueError('Movie UI waited without a new player completion')
            waits.append(event)
        cpu.reg_write(UC_ARM_REG_R0, 0)
        cpu.reg_write(UC_ARM_REG_PC, cpu.reg_read(UC_ARM_REG_LR))

    with ExitStack() as hooks:
        for address in (*wake_sites, 0x104e532a, 0x104628e0, 0x104628da):
            callback = queue_worker if address in wake_sites else ui_event
            handle = guest.u.hook_add(UC_HOOK_CODE, callback, begin=address, end=address)
            hooks.callback(guest.u.hook_del, handle)
        yield wakes, notifications, waits
        if any(guest.u.mem_read(mailbox, 4)) or len(wakes) != len(waits) or notifications != waits:
            raise ValueError('Original movie UI did not consume every command completion')


def select_cover_frame(player, movie, times, index, *, visit_end):
    guest = player.guest
    page = FULL_SCREEN + 44 * (23 - 1)
    backing = guest.stock.words(0x104e6d68, 1)[0] - 16
    event_base, mailbox = guest.stock.words(0x1055ff98, 2)

    def word(address):
        return int.from_bytes(guest.u.mem_read(address, 4), 'little')

    header = word(page + 40)
    if word(page) != (23 << 16 | 3) or word(word(header + 12) + 24) != 0x24bf:
        raise ValueError('Missing stock movie playback control')
    events = word(word(header + 16))
    guest.map(guest.stock.words(0x1040cc64, 1)[0], 0x180)
    guest.call(0x104e6890, (movie,))
    guest.call(0x103e8cec, (3,))
    player.word(backing + 0x120, len(times))
    guest.call(0x104e69f2)
    if (guest.call(0x104e6ae0), guest.call(0x104e6af4)) != (1, len(times)):
        raise ValueError('Stock player did not start at the first frame')

    requests, replies = [], []

    def read_position():
        return replies.pop() if replies else None

    def decoder_step(cpu, address, size, _):
        # The stock command includes the starting ordinal. The modeled decoder
        # supplies the adjacent frame from this clip in the requested direction.
        current = word(player.decode_request + 12)
        flag = cpu.reg_read(UC_ARM_REG_R1)
        if flag not in (0x80, 0x100) or replies:
            raise ValueError('Invalid or overlapping decoder step')
        ordinal = current + (1 if flag == 0x80 else -1)
        if not 1 <= ordinal <= len(times):
            raise ValueError('Movie page asked the decoder to step past an endpoint')
        requests.append((flag, current, ordinal))
        replies.append((ordinal, round(times[ordinal - 1] * 1000)))
        cpu.reg_write(UC_ARM_REG_R0, 0)
        cpu.reg_write(UC_ARM_REG_PC, (address + size) | 1)

    def deliver_frame(cpu, address, size, _):
        if len(replies) != 1 or cpu.reg_read(UC_ARM_REG_R1) != 0x100000:
            raise ValueError('Frame-step wait did not have a decoded frame')
        # During the device wait, run the stock frame receiver before the UI
        # gets its completion. The receiver updates the native cursor and time.
        cpu.reg_write(UC_ARM_REG_R0, 0)
        cpu.reg_write(UC_ARM_REG_R1, 0)
        cpu.reg_write(UC_ARM_REG_LR, (address + size) | 1)
        cpu.reg_write(UC_ARM_REG_PC, 0x105018b1)

    def current_page(cpu, address, size, _):
        cpu.reg_write(UC_ARM_REG_R0, page)
        cpu.reg_write(UC_ARM_REG_PC, (address + size) | 1)

    def display_service(cpu, *_):
        cpu.reg_write(UC_ARM_REG_R0, 0)
        cpu.reg_write(UC_ARM_REG_PC, cpu.reg_read(UC_ARM_REG_LR))

    with ExitStack() as hooks:
        released = hooks.enter_context(player.decoded_positions(read_position))
        _, notifications, waits = hooks.enter_context(player_ui_events(guest, (0x103e8a9e, 0x103e8abc), 0x10))

        def boundary(address, fn):
            handle = guest.u.hook_add(UC_HOOK_CODE, fn, begin=address, end=address)
            hooks.callback(guest.u.hook_del, handle)

        # Widget lookups, redraws, timers, display tasks and event services.
        for addr in (0x10454210, 0x1040ab9e, 0x1040ba0e, 0x10460d1c, 0x10460d56,
                     0x1040acc4, 0x103e6376, 0x103e62b4, 0x1050215e):
            boundary(addr, display_service)
        for addr in (0x1040c91e, 0x1040c960):
            boundary(addr, current_page)
        for addr in (0x10519b0c, 0x10519b22):
            boundary(addr, decoder_step)
        boundary(0x103e76e6, deliver_frame)

        def press(delta):
            event = 0x256 if delta == 1 else 0x255
            row = guest.call(0x1045c898, (events, event))
            key, action, predicate, dest = struct.unpack('<4I', guest.u.mem_read(events + 16 * row, 16))
            if key != event or not action or not predicate or dest != 74:
                raise ValueError('Missing directional event on the stock movie page')
            current = guest.call(0x104e6ae0)
            allowed = 1 <= current + delta <= len(times)
            if guest.call(predicate, (page,)) != int(allowed):
                raise ValueError('Movie page disagrees with the clip boundary')
            if not allowed:
                return
            count = len(requests)
            guest.call(action, (page,))
            new = current + delta
            expected_event = event_base + (2 if delta == 1 else 3)
            if (requests[count:] != [(0x80 if delta == 1 else 0x100, current, new)] or
                    released[count:] != [new] or notifications[count:] != [expected_event] or
                    waits[count:] != [expected_event] or word(mailbox + 8) != 0 or replies or
                    guest.call(0x104e6ae0) != new or word(backing + 0x1bc) != round(times[new-1]*1000)):
                raise ValueError('Directional key, decoder and player did not agree on the next frame')

        press(-1)
        furthest = len(times) if visit_end else min(index + 2, len(times))
        for _ in range(1, furthest):
            press(1)
        if furthest == len(times):
            press(1)
        for _ in range(furthest - (index + 1)):
            press(-1)
        if (guest.call(0x105018b0, (0, 0)) != 5 or guest.call(0x104e6ae0) != index + 1
                or word(backing + 0x1bc) != round(times[index]*1000)):
            raise ValueError('An empty decoder response displaced the chosen cover')
    return dict(forward=furthest-1, backward=furthest-index-1, first_blocked=True,
                last_blocked=furthest == len(times), saved_ordinal=index+1)
