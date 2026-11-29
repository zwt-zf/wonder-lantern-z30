"""Model a mounted DCF index and card for the C1.20 Live playback export."""
import io
import struct
from dataclasses import dataclass

from unicorn import UC_HOOK_CODE
from unicorn.arm_const import (
    UC_ARM_REG_R0, UC_ARM_REG_R1, UC_ARM_REG_R2, UC_ARM_REG_R4, UC_ARM_REG_R5,
    UC_ARM_REG_R7, UC_ARM_REG_PC, UC_ARM_REG_LR,
)

from native_live_export import Writer
from native_runtime import Context, RAM, STACK
from z30_extensions.features.live_huawei import BUFFER_SIZE, FS_OPEN, FS_CLOSE, PLAYBACK_WORK_SIZE
from z30_extensions.features import live_card_export as publication


@dataclass(frozen=True)
class CardItem:
    folder: int
    dirname: str
    number: int
    prefix: str
    kind: int

    @property
    def key(self):
        return self.folder << 19 | self.number << 5 | self.kind

    @property
    def card_path(self):
        extension = {0: 'JPG', 6: 'MP4'}[self.kind]
        return f'A:\\DCIM\\{self.folder:03}{self.dirname}\\{self.prefix}{self.number:04}.{extension}'


class PlaybackCard(Writer):
    def __init__(self, stock, image, report, items, guest=None):
        super().__init__(stock, image, report, guest)
        self.entry = int(report['features']['live_capture_trial']['huawei_playback_export'], 16)
        self.items = {}
        self.paths = {}
        self.opened_paths = []
        self.closes = []
        self.files = {}
        self.outputs = {}
        self.card_events = []
        self.card_entry = report['features']['live_capture_trial'].get('card_huawei_publish')
        self.owner = self.scratch + PLAYBACK_WORK_SIZE
        ctx = self.guest
        volume = 0x51000000
        u = ctx.u
        u.mem_write(self.scratch + BUFFER_SIZE, b'\xff' * (PLAYBACK_WORK_SIZE - BUFFER_SIZE))
        u.mem_write(self.owner + publication.FD, b'\xff' * 4)

        def word(address, value):
            u.mem_write(address, struct.pack('<I', value))

        # Volume zero, a mounted A: drive, and a normal DCIM root.
        db_slot = ctx.stock.words(0x103643fc, 1)[0] - 16
        ctx.map(db_slot, 4)
        word(db_slot, volume)
        root = volume + ctx.stock.words(0x102a4398, 1)[0]
        ctx.map(root, 0x40000)
        word(root + 0x18, RAM + 0x1100)
        u.mem_write(RAM + 0x1100, b'DCIM\0')
        drive_slot = ctx.stock.words(0x102a10c4, 1)[0]
        ctx.map(drive_slot, 4)
        word(drive_slot, RAM + 0x1200)
        word(RAM + 0x1204, RAM + 0x1300)
        u.mem_write(RAM + 0x1300, b'A:\0')

        self.root = root
        self.add_items(items)
        # The stock resolver runs. Only mounted state, cached descriptor lookup,
        # missing directory reads and read-only file ownership are modeled.
        for address in (0x102a446c, 0x102ba4b8, 0x102a30f8, 0x102bb72a, 0x102bb772, FS_OPEN, FS_CLOSE,
                        publication.FS_RENAME, publication.FS_REMOVE):
            self.service_hooks.append(u.hook_add(UC_HOOK_CODE, self.card_service, begin=address, end=address))

    def add_items(self,items):
        u = self.guest.u
        def word(address, value):
            u.mem_write(address,struct.pack('<I',value))
        for item, stream in items:
            folder = self.root + 0xc0 + item.folder * 264 - 0x66a8
            word(folder, item.folder << 19)
            word(folder + 4, folder + 0xf8)
            u.mem_write(folder + 0xf8, item.dirname.encode('ascii') + b'\x09')
            descriptor = self.items.get(item.key, RAM + 0x2000 + len(self.items) * 0x100)
            word(descriptor, item.key)
            u.mem_write(descriptor + 0x18, item.prefix.encode('ascii'))
            self.items[item.key] = descriptor
            self.paths[item.card_path] = (3 if item.kind == 0 else 4, stream)

    def card_service(self, cpu, address, size, unused):
        if self.stock_cover_io and address in (FS_OPEN, FS_CLOSE):
            return
        arg, second, third = (cpu.reg_read(reg) for reg in (UC_ARM_REG_R0, UC_ARM_REG_R1, UC_ARM_REG_R2))
        result = 0
        if address == 0x102a446c:
            result = 1
        elif address == 0x102ba4b8:
            result = self.items.get(second, 0)
        elif address == FS_OPEN and second == 0x101:
            path = self.string(arg)
            free = next((n for n in self.output_fds if n not in self.files),None)
            if third or path in self.paths or free is None:
                raise ValueError('Invalid exclusive create request')
            self.card_events.append(('create', path))
            result = -1
            if path not in self.outputs:
                self.files[free] = self.outputs[path] = io.BytesIO()
                result = free
                if self.on_create:
                    self.on_create(path)
        elif address == publication.FS_RENAME:
            source, target = self.string(arg), self.string(second)
            self.card_events.append(('rename', source, target))
            if source not in self.outputs or target not in self.outputs or self.outputs[target].getvalue() or self.files:
                raise ValueError('Attempt to replace an unreserved or open file')
            result = -1 if self.rename_failure else 0
            if not result:
                self.outputs[target] = self.outputs.pop(source)
        elif address == publication.FS_REMOVE:
            path = self.string(arg)
            self.card_events.append(('remove', path))
            if path not in self.outputs or self.outputs[path] in self.files.values():
                raise ValueError('Attempt to remove an unknown or open file')
            self.outputs.pop(path)
        elif address == FS_OPEN:
            if second or third:
                raise ValueError('Playback source opened with write flags')
            path = bytes(cpu.mem_read(arg, 32)).split(b'\0', 1)[0].decode('ascii')
            self.opened_paths.append(path)
            result = -1
            if path in self.paths:
                result, stream = self.paths[path]
                if result in self.files:
                    raise ValueError('Input descriptor still open')
                self.files[result] = stream
                stream.seek(0)
            elif path in self.outputs and 3 not in self.files:
                self.files[3] = self.outputs[path]
                self.files[3].seek(0)
                result = 3
        elif address == FS_CLOSE:
            self.closes.append(arg)
            result = int(self.close_failure == arg)
            if not result:
                self.files.pop(arg)
        cpu.reg_write(UC_ARM_REG_R0, result & 0xffffffff)
        cpu.reg_write(UC_ARM_REG_PC, cpu.reg_read(UC_ARM_REG_LR))

    def export(self, cover, movie, destination, *, close_failure=None, selection_entry=None):
        self.files[5] = destination
        self.read_limit = self.write_limit = BUFFER_SIZE
        self.failure_at = None
        self.transfers = 0
        self.close_failure = close_failure
        self.opened_paths.clear()
        self.closes.clear()
        result = self.guest.call(selection_entry or self.entry, (cover, movie, 5, self.scratch))
        recorded = struct.unpack('<ii', self.guest.u.mem_read(self.scratch + BUFFER_SIZE, 8))
        if set(self.files) != {5, *(fd for fd in recorded if fd >= 0)}:
            raise ValueError('Playback export lost descriptor ownership')
        del self.files[5]
        return result

    def string(self, address):
        return bytes(self.guest.u.mem_read(address, 24)).split(b'\0', 1)[0].decode('ascii')

    def publish(self, selection, take, *, close_failure=None, failure_at=None, rename_failure=False, on_create=None):
        self.read_limit = self.write_limit = BUFFER_SIZE
        self.close_failure, self.failure_at, self.rename_failure = close_failure, failure_at, rename_failure
        self.on_create = on_create
        self.transfers = 0
        self.opened_paths.clear()
        self.closes.clear()
        self.card_events.clear()
        result = self.guest.call(int(self.card_entry, 16), (selection, take, self.scratch))
        flags, pending = struct.unpack('<Ii', self.guest.u.mem_read(self.owner, 8))
        inputs = struct.unpack('<ii', self.guest.u.mem_read(self.scratch + BUFFER_SIZE, 8))
        if set(self.files) != {fd for fd in (*inputs, pending) if fd >= 0}:
            raise ValueError('Card publisher lost descriptor ownership')
        if result and (flags or self.files):
            raise ValueError('Published with outstanding files')
        return self.string(self.owner + publication.FINAL) if result else None


def verify_exclusive_creation(stock, image):
    """Check the stock C1.20 open-mode conversion and directory lookup branches.

    Stop before any FAT allocation or directory writes. The modeled directory
    lookup returns either an existing entry or the stock missing-entry status.
    """
    ctx = Context(stock, image)
    u = ctx.u
    descriptor, volume = RAM + 0x3000, RAM + 0x4000
    u.mem_write(STACK + 0xf0014, struct.pack('<I', descriptor))
    cleanup = 0x102a9792
    u.hook_add(UC_HOOK_CODE, lambda cpu, *_: cpu.reg_write(UC_ARM_REG_PC, cpu.reg_read(UC_ARM_REG_LR)),
               begin=cleanup, end=cleanup)
    for flags, expected in ((0x301, 0x26), (0x109, 0x2a), (0x101, 0x12)):
        u.reg_write(UC_ARM_REG_R5, flags)
        ctx.block(0x10296f24, 0x10296f80)
        if u.mem_read(descriptor + 2, 1)[0] != expected:
            raise ValueError(f'Unexpected stock file access mode for {flags:#x}')
        u.reg_write(UC_ARM_REG_R4, descriptor)
        u.reg_write(UC_ARM_REG_R5, 0)
        exclusive = flags == 0x101
        ctx.block(0x1029c5ca, 0x1029c1d2 if exclusive else 0x1029c5e4)
        if exclusive and u.reg_read(UC_ARM_REG_R0) != 0x80000002:
            raise ValueError('Exclusive creation did not reject the existing directory entry')
    for filesystem, allocate in ((3, 0x1029b21a), (4, 0x1029aa62)):
        u.mem_write(volume + 0x3a, bytes([filesystem]))
        u.reg_write(UC_ARM_REG_R7, volume)
        u.reg_write(UC_ARM_REG_R4, descriptor)
        u.reg_write(UC_ARM_REG_R5, 0x80000010)
        ctx.block(0x1029c500, allocate)
    return dict(flags='0x101', existing_entry='0x80000002', missing_entry=['FAT create', 'exFAT create'])


def verify_playback_export(stock, image, report):
    cover = CardItem(126, 'CAM01', 9991, 'EDIT', 0)
    movie = CardItem(117, 'CARD5', 70, 'TAKE', 6)
    jpeg = b'\xff\xd8cover\xff\xd9'
    mp4 = b'\0\0\0\x10ftypmp42film'
    card = PlaybackCard(stock, image, report, [(cover, io.BytesIO(jpeg)), (movie, io.BytesIO(mp4))])
    cases = []
    for name, first, second, fault, opens, closes, ok in (
        ('unrelated numbering and custom names', cover.key, movie.key, None, 2, [4,3], True),
        ('wrong source type', movie.key, cover.key, None, 0, [], False),
        ('missing indexed movie', cover.key, movie.key + 32, None, 1, [3], False),
        ('invalid directory', 32, movie.key, None, 0, [], False),
        ('movie close error', cover.key, movie.key, 4, 2, [4,3], False),
        ('cover close error', cover.key, movie.key, 3, 2, [4,3], False),
    ):
        out = io.BytesIO()
        if card.export(first, second, out, close_failure=fault) != int(ok):
            raise ValueError(f'Incorrect playback result: {name}')
        if card.opened_paths != [cover.card_path, movie.card_path][:opens] or card.closes != closes:
            raise ValueError(f'Unexpected files opened or closed: {name}')
        if ok and out.getvalue() != jpeg + mp4 + b'v2_f15'.ljust(20) + b'0:500'.ljust(20) + f'LIVE_{len(mp4)+20}'.encode().ljust(20):
            raise ValueError('Incorrect playback export')
        if opens < 2 and out.getvalue():
            raise ValueError('Missing source modified staging')
        if fault:
            if card.export(first, second, io.BytesIO()) or card.opened_paths:
                raise ValueError('Export reused workspace with outstanding input')
            pending = card.scratch + BUFFER_SIZE + (4 if fault == 4 else 0)
            if bytes(card.guest.u.mem_read(pending, 4)) != struct.pack('<I', fault):
                raise ValueError('Incorrect descriptor retained after close error')
            if card.guest.call(FS_CLOSE, (fault,)):
                raise ValueError('Owner cleanup failed')
            card.guest.u.mem_write(pending, b'\xff' * 4)
        cases.append(name)
    return cases
