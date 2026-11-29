"""Execute the built Huawei writer; model only C1.20 descriptor read/write/seek."""
import io
import struct

from unicorn import UC_HOOK_CODE
from unicorn.arm_const import UC_ARM_REG_R0, UC_ARM_REG_R1, UC_ARM_REG_R2, UC_ARM_REG_R3, UC_ARM_REG_LR, UC_ARM_REG_PC
from native_runtime import Context, RAM
from z30_extensions.features.live_huawei import BUFFER_SIZE, FS_READ, FS_WRITE, FS_SEEK


class Writer:
    def __init__(self, stock, image, report, guest=None):
        self.guest = guest or Context(stock, image)
        self.entry = int(report['features']['live_capture_trial']['huawei_writer'], 16)
        self.scratch = RAM + 0x20000
        self.stock_cover_io = False
        self.output_fds = (5,)
        self.service_hooks = [self.guest.u.hook_add(UC_HOOK_CODE, self.service, begin=a, end=a)
                              for a in (FS_READ, FS_WRITE, FS_SEEK)]

    def detach_services(self):
        for handle in self.service_hooks:
            self.guest.u.hook_del(handle)
        self.service_hooks.clear()

    def service(self, cpu, address, size, unused):
        if self.stock_cover_io:
            return
        fd, arg, count, result = (cpu.reg_read(r) for r in
                                  (UC_ARM_REG_R0, UC_ARM_REG_R1, UC_ARM_REG_R2, UC_ARM_REG_R3))
        stream = self.files[fd]
        status = 0
        if address == FS_SEEK:
            transferred = stream.seek(arg, count)
            status = 1
        else:
            if not 0 < count <= BUFFER_SIZE or not self.scratch <= arg <= self.scratch+BUFFER_SIZE-count:
                raise ValueError('Guest transfer outside its bounded workspace')
            pos = stream.tell()
            if (pos^arg)&3:
                length=min(count,self.read_limit if address==FS_READ else self.write_limit)
                if address==FS_READ:
                    length=min(length,stream.seek(0,io.SEEK_END)-pos)
                    stream.seek(pos)
                if length>=(-pos % 512)+512:
                    raise ValueError(f'Unaligned sector I/O at {address:#x}: fd={fd}, pos={pos}, '
                                     f'buffer={arg:#x}, count={length}, caller={cpu.reg_read(UC_ARM_REG_LR):#x}')
            self.transfers += 1
            if address == FS_READ:
                assert fd in (3,4)
                data = stream.read(min(count, self.read_limit))
                transferred = len(data)
                if data:
                    cpu.mem_write(arg, data)
            else:
                assert fd in self.output_fds
                transferred = stream.write(bytes(cpu.mem_read(arg, min(count, self.write_limit))))
            if self.failure_at == self.transfers:
                status = 1
        cpu.mem_write(result, struct.pack('<I', transferred))
        cpu.reg_write(UC_ARM_REG_R0, status)
        cpu.reg_write(UC_ARM_REG_PC, cpu.reg_read(UC_ARM_REG_LR))

    def run(self, cover, movie, destination, *, read_limit=BUFFER_SIZE, write_limit=BUFFER_SIZE, failure_at=None,
            limit=3000000):
        self.files = {3:cover, 4:movie, 5:destination}
        self.read_limit, self.write_limit = read_limit, write_limit
        self.failure_at, self.transfers = failure_at, 0
        return self.guest.call(self.entry, (3,4,5,self.scratch),limit=limit)


def export_huawei(stock, image, report, photo, clip, output, *, guest=None):
    writer = Writer(stock, image, report, guest=guest)
    # The owning simulation publishes its entire staging directory only
    # after the native writer, modelled destination close and validation pass.
    with photo.open('rb') as jpeg, clip.open('rb') as movie, output.open('xb') as destination:
        size=photo.stat().st_size+clip.stat().st_size
        if writer.run(jpeg, movie, destination,limit=3000000+size) != 1:
            raise ValueError('Firmware Huawei export failed')
    return writer.transfers


def verify_writer(stock, image, report):
    writer = Writer(stock, image, report)
    movie = b'\0\0\0\x18ftypmp42' + bytes(8977)
    jpeg = b'\xff\xd8' + bytes(4093) + b'\xff\xd9'  # EOI spans buffers
    footer = b'v2_f15'.ljust(20) + b'0:500'.ljust(20) + f'LIVE_{len(movie)+20}'.encode().ljust(20)
    samples = []
    for name, cover, video, contents, options, success in (
        ('partial reads and writes', jpeg, movie, b'', dict(read_limit=171, write_limit=93), True),
        ('empty JPEG', b'', movie, b'', {}, False),
        ('truncated JPEG', jpeg[:-1], movie, b'', {}, False),
        ('not an MP4', jpeg, jpeg, b'', {}, False),
        ('nonempty destination', jpeg, movie, b'keep', {}, False),
        ('I/O error', jpeg, movie, b'', dict(failure_at=3), False),
        ('zero output progress', jpeg, movie, b'', dict(write_limit=0), False),
    ):
        output = io.BytesIO(contents)
        result = writer.run(io.BytesIO(cover), io.BytesIO(video), output, **options)
        if result != int(success) or (success and output.getvalue() != jpeg+movie+footer):
            raise ValueError(f'Huawei writer failed {name}')
        if contents and output.getvalue() != contents:
            raise ValueError('Writer altered an existing file')
        samples.append(name)
    if 'google_writer' in report['features']['live_capture_trial']:
        from simulate_live_capture import check_android
        writer.entry = int(report['features']['live_capture_trial']['google_writer'],16)
        for label, options, success in (
                ('Google short transfers', dict(read_limit=37, write_limit=13), True),
                ('Google stalled output', dict(write_limit=0), False),
                ('Google failed transfer', dict(failure_at=2), False)):
            output = io.BytesIO()
            result = writer.run(io.BytesIO(jpeg), io.BytesIO(movie), output, **options)
            if result != int(success):
                raise ValueError(label)
            if success:
                check_android(output.getvalue(),jpeg,movie,'google')
            samples.append(label)
    return samples
