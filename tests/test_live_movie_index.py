import struct
import unittest
from importlib.util import find_spec
from unittest.mock import Mock

from z30_extensions.features import live_capture, live_movie_index


@unittest.skipUnless(find_spec('keystone') and find_spec('unicorn'), 'requires ARM simulation')
class LiveMovieIndexTests(unittest.TestCase):
    def test_only_the_active_linked_movie_keeps_its_final_single_picture(self):
        from unicorn import Uc, UC_ARCH_ARM, UC_MODE_THUMB, UC_HOOK_CODE
        from unicorn.arm_const import (UC_ARM_REG_R0, UC_ARM_REG_R1, UC_ARM_REG_R3,
                                       UC_ARM_REG_PC, UC_ARM_REG_SP)

        site, resume = 0x10541fb4, 0x10541fcc
        worker, getter, state, context, stack = 0x21000000, 0x21001000, 0x22000000, 0x22001000, 0x22002080
        player_movie = 0x104e68a2
        cpu = Uc(UC_ARCH_ARM, UC_MODE_THUMB)
        for start, size in ((site & ~4095, 4096), (player_movie & ~4095, 4096),
                            (worker, 8192), (state, 12288), (0xc1810000, 4096)):
            cpu.mem_map(start, size)
        def write(address, value):
            cpu.mem_write(address, struct.pack('<I', value))
        cpu.mem_write(site, bytes.fromhex('01fb1301012903d0022901d011b103e0401c00e0801e0290'))
        plan = Mock()
        plan.alloc.return_value = worker
        plan.put.side_effect = cpu.mem_write
        def edit(address, replacement, name, original):
            self.assertEqual(cpu.mem_read(address, len(original)), original)
            cpu.mem_write(address, replacement)
        plan.edit.side_effect = edit
        live_movie_index.install(plan, {'live_state': getter}, live_capture)
        movie = 0x3582f66
        values = {getter: state, player_movie: movie}
        def read_property(machine, address, size, data):
            machine.reg_write(UC_ARM_REG_R0, values[address])
        for address in values:
            cpu.mem_write(address, bytes.fromhex('7047'))
            cpu.hook_add(UC_HOOK_CODE, read_property, begin=address, end=address)
        write(0xc1810eb8, context)
        write(context + 0x938, 46)
        fields = {live_capture.worker.ARM: 3, live_capture.EDIT_MOVIE: movie,
                  live_capture.EDIT_CHANGE: 4, live_capture.HISTORY_CHANGE: 4,
                  live_capture.CARD_EPOCH: 8, live_capture.EDIT_MOUNT: 8}
        for offset, value in fields.items():
            write(state + offset, value)

        def request(number):
            cpu.reg_write(UC_ARM_REG_SP, stack)
            cpu.reg_write(UC_ARM_REG_R0, number)
            cpu.reg_write(UC_ARM_REG_R1, 3)
            cpu.reg_write(UC_ARM_REG_R3, number // 3)
            write(stack + 8, number)
            cpu.emu_start(site | 1, resume, count=160)
            self.assertEqual(cpu.reg_read(UC_ARM_REG_PC), resume)
            self.assertEqual(cpu.reg_read(UC_ARM_REG_SP), stack)
            return struct.unpack('<I', cpu.mem_read(stack + 8, 4))[0]

        self.assertEqual([request(n) for n in (43, 44, 45, 46)], [44, 45, 43, 46])
        for offset, different in ((live_capture.worker.ARM, 0), (live_capture.EDIT_MOVIE, movie + 16),
                                  (live_capture.CARD_EPOCH, 9), (live_capture.HISTORY_CHANGE, 6)):
            with self.subTest(offset=offset):
                write(state + offset, different)
                self.assertEqual(request(46), 47)
                write(state + offset, fields[offset])
        for address in (getter, player_movie):
            saved = values[address]
            values[address] = 0
            self.assertEqual(request(46), 47)
            values[address] = saved
        write(context + 0x938, 47)
        self.assertEqual(request(46), 47)
