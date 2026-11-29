"""Exercise stock movie command guards, with synthetic RAM and OS/media boundaries."""
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
from unicorn import UC_HOOK_CODE
from unicorn.arm_const import UC_ARM_REG_R0, UC_ARM_REG_R1, UC_ARM_REG_PC, UC_ARM_REG_LR
from native_runtime import Context, RAM
from z30_extensions.container import extract_eg

START, STOP = 0x1020A56A, 0x1020A5D6
STATE = 0xC18A6FE8
CALLBACK = 0x10593BF5


def verify(stock):
    ctx = Context(stock, stock)
    u = ctx.u
    calls = []
    answers = {0x10199BB0: 0, 0x10209B42: 0, 0x10199E4E: 1, 0x10199E0A: 0,
               0x10061034: 0, 0x101894B0: 1}

    def boundary(cpu, address, size, data):
        calls.append((address, cpu.reg_read(UC_ARM_REG_R0), cpu.reg_read(UC_ARM_REG_R1)))
        cpu.reg_write(UC_ARM_REG_R0, answers[address])
        cpu.reg_write(UC_ARM_REG_PC, cpu.reg_read(UC_ARM_REG_LR))

    for address in answers:
        u.hook_add(UC_HOOK_CODE, boundary, begin=address, end=address)
    def scenario(name, mode, phase, entry, result, final, request, *, pending=0, reply=0):
        calls.clear()
        u.mem_write(STATE+2,bytes([mode]))
        u.mem_write(STATE+5,bytes([phase,reply,reply]))
        got = ctx.call(entry, (CALLBACK,))
        observed = [a for target,a,b in calls if target == 0x10209B42]
        notifications = [(a,b) for target,a,b in calls if target == 0x10061034]
        actual = (got, u.mem_read(STATE+5,1)[0], observed, notifications)
        expected = (result, final, request, [(0x45,CALLBACK)] if pending else [])
        if actual != expected:
            raise ValueError(f'{name}: {actual} != {expected}')
        print(name, 'passed')

    scenario('start accepted by modeled services',2,0,START,0,2,[4],pending=1)
    for phase in (1,2,3):
        scenario(f'start during phase {phase}',2,phase,START,0x20,phase,[])
    for mode in (0,1):
        scenario(f'non-recording mode {mode} rejected before media dispatch',mode,0,START,0x20,0,[])
    answers[0x10199E4E] = 0
    scenario('start wait failure',2,0,START,0x20,0,[4])
    answers[0x10199E4E] = 1
    scenario('negative start reply',2,0,START,0x20,0,[4],reply=0x20)
    answers[0x101894B0] = 0
    scenario('stop rejected',2,2,STOP,0x20,2,[])
    answers[0x101894B0] = 1
    scenario('stop accepted by modeled services',2,2,STOP,0,3,[5])


def verify_live_view_request(stock):
    """An accepted StartCameraLiveView request is asynchronous, distinct from movie start."""
    ctx = Context(stock,stock)
    u = ctx.u
    queued = []
    def service(cpu, address, size, data):
        if address == 0x10209b42:
            queued.append(cpu.reg_read(UC_ARM_REG_R0))
        cpu.reg_write(UC_ARM_REG_R0,0)
        cpu.reg_write(UC_ARM_REG_PC,cpu.reg_read(UC_ARM_REG_LR))
    for address in (0x10199bb0,0x10062a08,0x101f0f7c,0x10061034,0x10209b42):
        u.hook_add(UC_HOOK_CODE,service,begin=address,end=address)
    for state,request in ((0,0),(1,3)):
        queued.clear()
        u.mem_write(STATE+2,bytes([state]))
        result = ctx.call(0x1020a47a,(0x10593231,))
        if result or queued != [request] or ctx.call(START,(CALLBACK,)) != 0x20 or queued != [request]:
            raise ValueError('Unexpected Live View request or recording before media confirmation')
        print(f'Live View state {state}: request {request} submitted, recording awaits a media reply')


def verify_completion(stock):
    """Execute the native callback and its consumer with a modeled event service."""
    import struct
    from unicorn.arm_const import UC_ARM_REG_R2

    ctx = Context(stock, stock)
    u = ctx.u
    command_state = 0xC1819E04
    payload, detail = RAM, RAM + 16
    posted = []
    stops = []
    waits = []

    def boundary(cpu, address, size, data):
        r0 = cpu.reg_read(UC_ARM_REG_R0)
        value = 0
        if address == 0x10211C8E:
            value = 175
        elif address == 0x1039C3DC:
            posted.append(r0)
        elif address == STOP:
            stops.append(True)
        elif address == 0x1039C3F6:
            waits.append((r0, cpu.reg_read(UC_ARM_REG_R2)))
            cpu.mem_write(cpu.reg_read(UC_ARM_REG_R1), struct.pack('<I', sum(posted)))
            value = int(bool(posted))
        cpu.reg_write(UC_ARM_REG_R0, value)
        cpu.reg_write(UC_ARM_REG_PC, cpu.reg_read(UC_ARM_REG_LR))

    for address in (0x10211C8E, 0x1039C3DC, STOP, 0x1039C3F6,
                    0x1033C88C, 0x105956D0, 0x10595704, 0x1033C872):
        u.hook_add(UC_HOOK_CODE, boundary, begin=address, end=address)

    for name, armed, event, reason, signal, expected in (
        ('normal terminal notification', 1, 0x04100045, 0, [0x1000], (1, 0)),
        ('nonzero termination reason', 1, 0x04100045, 3, [0x2000], (3, 4)),
        ('unrelated notification and timeout', 1, 0x04100044, 0, [], (3, 5)),
        ('stop without matching start', 0, None, 0, [], (3, 2)),
    ):
        posted.clear()
        stops.clear()
        waits.clear()
        u.mem_write(command_state, struct.pack('<7I', 0, armed, armed, 100, 0, 0, 0))
        if event is not None:
            u.mem_write(payload, bytes([reason]))
            ctx.call(CALLBACK, (event, payload))
        result = ctx.call(0x10593C94, (0, 0, detail))
        why, = struct.unpack('<I', u.mem_read(detail, 4))
        if ((result, why) != expected or posted != signal
                or len(stops) != int(bool(armed) and not signal)
                or waits != ([(0x3000, 10000)] if armed else [])):
            raise ValueError(f'{name}: unexpected stop/notification handling')
        print(name, 'passed')


if __name__ == '__main__':
    stock = extract_eg(Path('Z_30_0120.bin').read_bytes())
    verify(stock)
    verify_live_view_request(stock)
    verify_completion(stock)
