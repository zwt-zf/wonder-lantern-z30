"""Execute the Live menu and record-button handler from a relocated card package."""
import importlib.util
import struct
import unittest
from pathlib import Path

from z30_extensions import card
from z30_extensions.container import extract_eg
from z30_extensions.features import live_capture as live


SOURCE = Path(__file__).resolve().parents[1] / 'Z_30_0120.bin'


@unittest.skipUnless(SOURCE.is_file() and all(importlib.util.find_spec(module)
                     for module in ('keystone', 'unicorn', 'PIL')), 'needs local C1.20 and Live build tools')
class LiveCardTests(unittest.TestCase):
    def test_relocated_card_menu(self):
        from unicorn import Uc, UC_ARCH_ARM, UC_MODE_THUMB, UC_HOOK_CODE
        from unicorn.arm_const import (UC_ARM_REG_LR, UC_ARM_REG_PC, UC_ARM_REG_SP,
                                       UC_ARM_REG_R0, UC_ARM_REG_R1, UC_ARM_REG_R2, UC_ARM_REG_R3)
        from test_card import Memory

        stock = extract_eg(SOURCE.read_bytes())
        resident = card.build_resident(stock)
        compiled, report = card.build_card(stock, 'live-photo', resident)
        package = card.parse(card.pack(compiled))
        base = 0xc2c70000
        memory = Memory(resident.image)
        memory.add(base, len(package.tail))
        card.load(package, memory, base, resident.identity)
        menu = report['features']['menu_framework']
        feature = report['features']['live_capture_trial']
        # The build report describes the last independent link.
        delta = base - card.CHECK_BASES[-1]
        functions = {k: (int(v,16) & ~1) + delta for k,v in menu['functions'].items()}
        cpu = Uc(UC_ARCH_ARM, UC_MODE_THUMB)
        cpu.mem_map(base, (len(package.tail)+4095) & ~4095)
        cpu.mem_write(base, bytes(memory.read(base, len(package.tail))))
        state, stop = 0x30000000, 0x3001f000
        cpu.mem_map(state, 0x20000)
        cpu.reg_write(UC_ARM_REG_SP, stop-16)
        labels = {}
        def callback(emu, address, size, data):
            if address == functions['get']:
                emu.reg_write(UC_ARM_REG_R0, state)
            else:
                descriptor = emu.reg_read(UC_ARM_REG_R0)
                ptr, = struct.unpack('<I', emu.mem_read(descriptor,4))
                labels[emu.reg_read(UC_ARM_REG_R1)] = bytes(emu.mem_read(ptr,48)).split(b'\0')[0].decode()
            emu.reg_write(UC_ARM_REG_PC,emu.reg_read(UC_ARM_REG_LR))
        for name in ('text','get'):
            target = functions[name]
            cpu.hook_add(UC_HOOK_CODE,callback,begin=target,end=target)
        def run(name):
            cpu.reg_write(UC_ARM_REG_LR,stop | 1)
            cpu.emu_start(functions[name] | 1, stop, count=3000)
            self.assertEqual(cpu.reg_read(UC_ARM_REG_PC), stop)
        choices = ['Off','Android','iPhone','Both']
        for i, expected in enumerate(choices):
            labels.clear()
            offset = state + feature['state_offset']
            cpu.mem_write(offset + live.worker.ARM, struct.pack('<I', 2 if i else 0))
            cpu.mem_write(offset + live.FORMAT, struct.pack('<I', max(0,i-1)))
            run('bitrate_labels')
            self.assertEqual([labels[live.LABEL_SLOT + row] for row in range(4)], choices)
            self.assertEqual(labels[live.CURRENT_SLOT], expected)
            self.assertNotIn(live.EDITOR_SLOT, labels)
            run('editor_label')
            self.assertEqual(labels[live.EDITOR_SLOT], 'Select Live cover')

        # Observe the scheduling boundary. The worker handles recording after
        # the stock task service accepts the event.
        queue = 0x10199cdc
        cpu.mem_map(queue & ~4095, 4096)
        posted = []
        def accept(emu, address, size, data):
            posted.append(emu.reg_read(UC_ARM_REG_R0))
            emu.reg_write(UC_ARM_REG_R0, 0)
            emu.reg_write(UC_ARM_REG_PC, emu.reg_read(UC_ARM_REG_LR))
        cpu.hook_add(UC_HOOK_CODE, accept, begin=queue, end=queue)
        def put(field, value):
            cpu.mem_write(offset + field, struct.pack('<I', value))
        def press(shutter, buttons):
            for reg, value in zip((UC_ARM_REG_R0, UC_ARM_REG_R1, UC_ARM_REG_R2, UC_ARM_REG_R3),
                                  (offset, shutter, 0, buttons)):
                cpu.reg_write(reg, value)
            run('live_event')
        put(live.worker.ARM, 0)
        put(live.worker.READY, 1)
        press(0, live.REC)
        self.assertEqual(posted, [])
        put(live.worker.ARM, 2)
        put(live.COMMITTED, 258)
        put(live.CARD_EPOCH, 17)
        press(live.HALF, 0)
        self.assertEqual(posted, [])
        press(0, live.REC)
        self.assertEqual(posted, [offset + live.worker.TASK])
        for field, expected in ((live.worker.ACTIVE, 1), (live.AT_TRIGGER, 258), (live.TRIGGER_EPOCH, 17)):
            self.assertEqual(struct.unpack('<I', cpu.mem_read(offset+field,4))[0], expected)
        press(0, live.REC)
        self.assertEqual(len(posted), 1)
