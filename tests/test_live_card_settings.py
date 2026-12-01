"""Run the SD menu, its preference writer and capture setup together."""
import importlib.util
import struct
import sys
import unittest
from pathlib import Path

from z30_extensions import live_preferences
from z30_extensions.features import live_capture as live


ROOT = Path(__file__).resolve().parents[1]
SOURCE = ROOT/'Z_30_0120.bin'


@unittest.skipUnless(SOURCE.exists() and all(importlib.util.find_spec(name) for name in
                     ('unicorn', 'keystone', 'PIL')), 'needs C1.20 and Live build tools')
class LiveSettingsTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from z30_extensions import card
        from z30_extensions.container import extract_eg
        cls.stock = extract_eg(SOURCE.read_bytes())
        resident = card.build_resident(cls.stock)
        cls.image = resident.image
        cls.base = 0xc2c70000
        package, cls.report = card.build_card(cls.stock, 'live-photo', resident)
        cls.body = card.relocate(package.tail, package.relocs, cls.base - package.link_base)
        cls.fn_delta = cls.base - card.CHECK_BASES[-1]

    def boot(self, files, *, short_write=False, fail_at=None):
        sys.path.insert(0, str(ROOT/'tools'))
        try:
            from verify_sound_settings import Fixture
        finally:
            sys.path.pop(0)
        from unicorn import UC_HOOK_CODE
        from unicorn.arm_const import UC_ARM_REG_R0

        self.g = g = Fixture(self.stock, self.image, self.report, files, initialize=False, short_write=short_write)
        g.f = {name: value + self.fn_delta for name, value in g.f.items()}
        g.map(self.base, len(self.body))
        g.u.mem_write(self.base, self.body)
        self.events = []
        def service(cpu, address, size, data):
            if address == 0x10199d78:
                cpu.mem_write(cpu.reg_read(UC_ARM_REG_R0), struct.pack('<I', int(fail_at != 'event')))
            elif address == 0x10219876:
                cpu.mem_write(cpu.reg_read(UC_ARM_REG_R0), struct.pack('<I', 2))
                return g.ret(int(fail_at == 'register'))
            elif address == 0x10199cd6:
                self.events.append('start')
                return g.ret(int(fail_at == 'start'))
            elif address == 0x1045f732:
                self.events.append('file type')
            elif address == (g.f['page_return'] & ~1):
                self.events.append('return')
            else:
                self.events.append('error')
            g.ret(0)
        for address in (0x10199d78, 0x10219876, 0x10199cd6, 0x1045f732,
                        g.f['page_return'] & ~1, g.f['show_error'] & ~1):
            g.u.hook_add(UC_HOOK_CODE, service, begin=address, end=address)
        g.seed(live.worker.MOVIE_FILE_TYPE)
        self.movie_type(live.worker.MP4)
        g.state = g.call(g.f['ensure'])
        self.assertTrue(g.state)
        menu = self.report['features']['menu_framework']
        self.page = g.state + menu['page_offsets'][str(live.PAGE_INDEX)]
        self.offset = self.report['features']['live_capture_trial']['state_offset']

    def movie_type(self, value):
        from native_runtime import Context
        Context.set(self.g, live.worker.MOVIE_FILE_TYPE, value)

    def choose(self, row):
        self.g.u.mem_write(self.page+22, struct.pack('<HH', row, 0))
        self.g.call(self.g.f['bitrate_action'], (self.page,))

    def setting(self, field):
        return self.g.word(self.offset+field)

    def test_menu_and_reboot(self):
        files = {}
        self.boot(files)
        self.assertEqual(self.setting(live.worker.ARM), 0)
        self.choose(0)
        for row, name in enumerate(live_preferences.FORMATS, 1):
            self.choose(row)
            self.assertEqual(self.events[-1], 'return')
            record, = files.values()
            self.assertEqual(live_preferences.decode(record), (name, 'huawei'))
            self.assertEqual(self.setting(live.worker.ARM), 2)
            self.assertEqual(self.setting(live.COMMITTED), 256+row-1)
        self.assertEqual(self.events.count('start'), 1)
        self.boot(files)
        self.assertEqual(self.setting(live.FORMAT), 2)
        self.assertEqual(self.setting(live.worker.ARM), 2)
        self.choose(0)
        self.boot(files)
        self.assertEqual(self.setting(live.worker.ARM), 0)
        self.assertEqual(self.setting(live.FORMAT), 2)
        self.assertFalse(self.g.opened)

    def test_short_write_retains_current_capture_choice(self):
        self.boot({})
        self.choose(0)
        self.choose(2)
        self.g.short_write = True
        self.choose(3)
        self.assertEqual(self.events[-1], 'error')
        self.assertEqual(self.setting(live.FORMAT), 1)
        self.assertEqual(self.setting(live.COMMITTED), 257)
        self.assertEqual(self.setting(live.worker.ARM), 2)
        self.assertFalse(self.g.opened)

    def test_non_mp4_redirects_without_saving(self):
        files = {}
        self.boot(files)
        self.movie_type(0)
        self.choose(0)
        self.assertEqual(self.events, ['file type'])
        self.assertEqual(files, {})
        self.assertEqual(self.setting(live.worker.ARM), 0)

    def test_old_card_keeps_format_and_stock_button(self):
        magic = live_preferences.MAGIC
        path = 'A:\\' + live_preferences.FILENAME
        files = {path: struct.pack('<4I',magic,1,2,~(magic ^ 1 ^ 2) & 0xffffffff)}
        self.boot(files)
        self.assertEqual(self.setting(live.FORMAT),2)
        self.assertEqual(self.setting(live.BUTTON_ROLE),0)
        self.choose(1)
        self.assertEqual(self.setting(live.worker.ARM),0)
        self.assertEqual(self.events,['return'])
        self.assertEqual(live_preferences.decode(files[path]),('android','huawei'))

    def test_first_start_failure_leaves_saved_format_untouched(self):
        files = {}
        self.boot(files)
        self.choose(2)
        saved = dict(files)
        for failure in ('event', 'register', 'start'):
            with self.subTest(failure=failure):
                self.boot(files, fail_at=failure)
                self.choose(0)
                self.assertEqual(self.events[-1], 'error')
                self.assertNotIn('return', self.events)
                self.assertEqual(files, saved)
                self.assertEqual(self.setting(live.worker.ARM), 0)
                self.assertEqual(self.setting(live.FORMAT), 1)
                self.assertEqual(self.setting(live.COMMITTED), 0)

    def test_retry_after_first_save_fails(self):
        files = {}
        self.boot(files, short_write=True)
        self.choose(0)
        self.assertEqual(self.events, ['start', 'error'])
        self.assertEqual(self.setting(live.worker.ARM), 0)
        self.g.short_write = False
        self.choose(0)
        self.choose(2)
        self.assertEqual(self.events, ['start', 'error', 'return', 'return'])
        self.assertEqual(self.setting(live.worker.ARM), 2)
        self.assertEqual(self.setting(live.COMMITTED), 257)
        record, = files.values()
        self.assertEqual(live_preferences.decode(record), ('iphone', 'huawei'))
