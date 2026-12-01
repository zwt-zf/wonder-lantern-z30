"""Card preference shared by the Live capture menu and the desktop exporter."""
import struct

FILENAME = 'WL-LIVE.CFG'
MAGIC = int.from_bytes(b'WLL1', 'little')
FORMATS = ('android', 'iphone', 'both')
LAYOUTS = ('google', 'huawei')


def decode(data):
    if len(data) != 16:
        raise ValueError('Live settings must contain exactly 16 bytes')
    magic, layout, output, checksum = struct.unpack('<4I', data)
    if (magic != MAGIC or checksum != (~(magic ^ layout ^ output) & 0xffffffff)
            or (layout & ~0x100) >= len(LAYOUTS) or output >= len(FORMATS)):
        raise ValueError('Invalid Live settings on the card')
    return FORMATS[output], LAYOUTS[layout & ~0x100]
