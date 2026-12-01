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
                                       UC_ARM_REG_R0, UC_ARM_REG_R1, UC_ARM_REG_R2, UC_ARM_REG_R3,
                                       UC_ARM_REG_R4, UC_ARM_REG_R5)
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
        choices = ['Red button','Android','iPhone','Both']
        for i, expected in enumerate(['Show/hide icons','Record Live photo']):
            labels.clear()
            offset = state + feature['state_offset']
            cpu.mem_write(offset + live.worker.ARM, struct.pack('<I', 2 if i else 0))
            cpu.mem_write(offset + live.BUTTON_ROLE, struct.pack('<I', i))
            cpu.mem_write(offset + live.FORMAT, struct.pack('<I', i))
            run('bitrate_labels')
            self.assertEqual([labels[live.LABEL_SLOT + row] for row in range(4)], choices)
            self.assertEqual(labels[live.CURRENT_SLOT], expected)
            self.assertEqual(labels[live.MARK_SLOT], expected)
            self.assertEqual(labels[live.MARK_SLOT+1+i], 'Selected')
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

        # Run both real scanner entry points and the stock event constructor.
        # Each event contains current, previous, changed, pressed and released.
        from z30_extensions.features.card.ready_banner import VIEW_KIND, UI_SERVICE_PHASE, OVERLAY_BUSY
        sync_site = 0x101e3490
        selector = 0x10351876
        remote = 0x10348b18
        for page in {address & ~4095 for address in
                     (live.SITE,sync_site,live.CONSTRUCTOR,VIEW_KIND,UI_SERVICE_PHASE,*OVERLAY_BUSY,
                      selector,remote,live.worker.SLOT)}:
            cpu.mem_map(page,4096)
            if card.BASE <= page < card.DRAM_END:
                cpu.mem_write(page,memory.read(page+card.DRAM_ALIAS,4096))
        inputs = {selector: 0, remote: 0, live.worker.SLOT: 0}
        def read_input(emu, address, size, data):
            if address == live.worker.SLOT:
                self.assertEqual(emu.reg_read(UC_ARM_REG_R0), 0x45)
            emu.reg_write(UC_ARM_REG_R0,inputs[address])
            emu.reg_write(UC_ARM_REG_PC,emu.reg_read(UC_ARM_REG_LR))
        for address in inputs:
            cpu.hook_add(UC_HOOK_CODE,read_input,begin=address,end=address)
        current, previous, dest = state+0x10000,state+0x10100,state+0x10200
        def scan(now, prior, sync=False):
            cpu.mem_write(current,struct.pack('<3I',0,now,0))
            cpu.mem_write(previous,struct.pack('<3I',0,prior,0))
            for reg,val in ((UC_ARM_REG_R4,current),(UC_ARM_REG_R5,previous),
                            (UC_ARM_REG_R0,dest),(UC_ARM_REG_R2,prior)):
                cpu.reg_write(reg,val)
            start,end = (sync_site,sync_site+12) if sync else (live.SITE,live.SITE+8)
            cpu.emu_start(start|1,end,count=2000)
            self.assertEqual(cpu.reg_read(UC_ARM_REG_PC),end)
            return struct.unpack('<5I',cpu.mem_read(current-0x1b0 if sync else dest,20))
        rec, other = live.REC, 0x40
        def gesture(capture):
            posted.clear()
            put(live.worker.ACTIVE,0)
            mask = other if capture else rec|other
            self.assertEqual(scan(rec|other,0),(mask,0,mask,mask,0))
            self.assertEqual(scan(rec|other,rec|other,True),(mask,mask,0,0,0))
            self.assertEqual(scan(rec|other,rec|other),(mask,mask,0,0,0))
            self.assertEqual(scan(0,rec|other),(0,mask,mask,0,mask))
            self.assertEqual(len(posted),int(capture))
        cpu.mem_write(UI_SERVICE_PHASE,b'\x01')
        put(live.worker.ARM,0)
        gesture(False)
        put(live.worker.ARM,2)
        gesture(True)
        put(live.worker.READY,2)
        gesture(False)
        put(live.worker.READY,1)
        for input_address, value in ((selector, 1), (remote, 1), (live.worker.SLOT, 0x10060001)):
            with self.subTest(input_address=hex(input_address)):
                inputs[input_address] = value
                gesture(False)
                inputs[input_address] = 0
                gesture(True)
        cpu.mem_write(OVERLAY_BUSY[0],struct.pack('<I',1))
        gesture(False)
        cpu.mem_write(OVERLAY_BUSY[0],bytes(4))
        cpu.mem_write(VIEW_KIND,b'\x03')
        gesture(False)
        # Keep the initial owner's decision through a mode change while held.
        put(live.worker.ACTIVE,0)
        cpu.mem_write(VIEW_KIND,bytes(1))
        self.assertEqual(scan(rec,0),(0,0,0,0,0))
        inputs[selector] = 1
        self.assertEqual(scan(0,rec),(0,0,0,0,0))
        self.assertEqual(scan(rec,0),(rec,0,rec,rec,0))
        inputs[selector] = 0
        self.assertEqual(scan(rec,rec),(rec,rec,0,0,0))
        self.assertEqual(scan(0,rec),(0,rec,rec,0,rec))
