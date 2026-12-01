"""Drive the installed C 1.20 settings rows, with screen services modeled."""
import struct
from contextlib import ExitStack, contextmanager

from unicorn import UC_HOOK_CODE
from unicorn.arm_const import UC_ARM_REG_R0, UC_ARM_REG_R1

from z30_extensions.features import live_capture as live
from z30_extensions.features.menu import layout, text


class LiveSettingsMenu:
    def __init__(self, guest, report):
        self.guest = guest
        self.menu = report['features']['menu_framework']
        self.path = self.menu['menu_paths']['live_photo']
        self.labels = {}
        self.pages = []
        self.choices = []
        slot_base, = guest.stock.words(0x104552c4, 1)
        guest.map(slot_base + 0xe10 + text.UNICODE_STYLE * 16, 1)

    def word(self, address):
        return int.from_bytes(self.guest.u.mem_read(address, 4), 'little')

    @contextmanager
    def screen(self):
        def boundary(cpu, address, *_):
            first = cpu.reg_read(UC_ARM_REG_R0)
            second = cpu.reg_read(UC_ARM_REG_R1)
            if address == 0x1045f732:
                if first != 2:
                    raise ValueError('Settings requested a non-menu destination')
                self.pages.append(second)
            elif address == 0x10454f5a:
                label = bytearray()
                for pos in range(25):
                    unit = cpu.mem_read(first + 2 * pos, 2)
                    if unit == bytes(2):
                        break
                    label.extend(unit)
                else:
                    raise ValueError('Unterminated camera label')
                self.labels[second] = label.decode('utf-16-le')
            self.guest.ret(0)

        with ExitStack() as hooks:
            for address in (0x1045f732, 0x10453fac, 0x10454f5a):
                handle = self.guest.u.hook_add(UC_HOOK_CODE, boundary, begin=address, end=address)
                hooks.callback(self.guest.u.hook_del, handle)
            yield

    def control(self, page, row):
        header = self.word(page + 40)
        if not 0 <= row < (self.word(header + 20) & 0xffff):
            raise ValueError(f'Settings row {row} is missing')
        return self.word(header + 12) + 28 * row

    def open(self):
        guest = self.guest
        setup = layout.SETUP_OBJECT
        row = self.menu['settings_count'] - 1
        control = self.control(setup, row)
        if self.word(control + 24) != layout.ENTRY_ID:
            raise ValueError('Missing extension entry in the installed Setup menu')
        # Resolve the focused control and event using Nikon's table lookup.
        # The outer Setup dispatcher also talks to the running widget/OS tasks.
        guest.call(0x1045d54c, (setup, layout.ENTRY_ID))
        cursor, first = struct.unpack('<2H', guest.u.mem_read(setup + 22, 4))
        if cursor + first != row:
            raise ValueError('Setup could not focus its extension entry')
        events = self.word(self.word(self.word(setup + 40) + 16) + 4 * row)
        position = guest.call(0x1045c898, (events, 0x256))
        event, handler, predicate, _ = struct.unpack('<4I', guest.u.mem_read(events + 16 * position, 16))
        if event != 0x256 or not handler or predicate:
            raise ValueError('The installed Setup entry has no confirmation action')
        with self.screen():
            guest.call(handler, (setup, event))
        if self.pages != [layout.PAGE_INDEX] or self.labels.get(self.word(control)) != '自定义菜单':
            raise ValueError('Setup did not open the extension root with its Chinese label')
        guest.state = guest.call(guest.f['get'])
        if guest.state != guest.alloc:
            raise ValueError('Opening Setup did not initialize the menu')

    def activate(self, page_id, row, control_id, event, destination):
        guest = self.guest
        page = guest.call(0x104571fe, (2, page_id))
        control = self.control(page, row)
        if self.word(control + 24) != control_id:
            raise ValueError(f'Unexpected control on page {page_id}, row {row}')
        guest.call(0x1045d54c, (page, control_id))
        cursor, first = struct.unpack('<2H', guest.u.mem_read(page + 22, 4))
        if cursor + first != row:
            raise ValueError('The stock menu focused a different row')
        count = len(self.pages)
        result = guest.call(0x103ce804, (page, event))
        if result != 0x3bb or self.pages[count:] != [destination]:
            raise ValueError(f'Page {page_id} row {row} did not navigate to {destination}: {self.pages[count:]}')

    def choose(self, row, event, *, recording, selected):
        with self.screen():
            for step in self.path:
                if self.pages[-1] != step['page']:
                    raise ValueError('The Live menu has the wrong parent')
                self.activate(step['page'], step['row'], step['control_id'], event, step['opens'])
            page = self.guest.call(0x104571fe, (2, live.PAGE_INDEX))
            if bytes(self.guest.u.mem_read(page + 22, 4)) != bytes(4):
                raise ValueError('Reopening Live settings left a stale selection')
            # Invoke the renderer registered on this page. The label writer
            # supplies the actual strings, even without a screen widget tree.
            self.labels.clear()
            self.guest.call(self.word(self.word(page + 16)), (page,))
            controls = [self.control(page, i) for i in range(4)]
            rows = [self.labels[self.word(control)] for control in controls]
            values = [self.labels[self.word(control + 20)] for control in controls]
            if rows != ['红键用途', 'Android', 'iPhone', '双格式']:
                raise ValueError(f'Unexpected Live settings in Chinese: {rows}')
            expected = ['录制实况' if recording else '显示/隐藏图标', '', '', '']
            expected[selected + 1] = '已选'
            if values != expected:
                raise ValueError(f'Unexpected Live settings values: {values}, expected {expected}')
            control_id = self.menu['control_identifiers'][str(live.PAGE_INDEX)][row]
            self.activate(live.PAGE_INDEX, row, control_id, event, self.path[-1]['page'])
            self.choices.append(dict(label=rows[row], before_role=values[0], before_format=rows[selected + 1],
                                     event=hex(event), returned_to=self.pages[-1]))
