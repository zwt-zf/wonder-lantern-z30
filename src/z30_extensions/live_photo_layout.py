"""JPEG and QuickTime structures shared by the on-camera and desktop Live Photo writers."""
import struct


def words(*values):
    return struct.pack('>' + 'I' * len(values), *values)


def box(kind, payload):
    return words(8 + len(payload)) + kind + payload


def children(data):
    offset = 0
    while offset < len(data):
        length, kind = struct.unpack_from('>I4s', data, offset)
        if length < 8 or offset + length > len(data):
            raise ValueError('Unexpected box size in temporary QuickTime movie')
        yield kind, data[offset+8:offset+length]
        offset += length


def one(data, kind):
    values = [value for name, value in children(data) if name == kind]
    if len(values) != 1:
        raise ValueError(f'Expected one {kind!r} box')
    return values[0]


def apple_cover(jpeg, identifier):
    # MakerApple tag 17, ASCII, relative to the start of the Apple maker note.
    note = b'Apple iOS\0\x00\x01MM' + struct.pack('>HHHII', 1, 17, 2, 37, 32)
    note += words(0) + identifier + b'\0'
    from PIL import Image
    exif = Image.Exif()
    exif[271] = 'Apple'
    exif[34665] = {37500: note}
    segment = exif.tobytes()
    return jpeg[:2] + b'\xff\xe1' + struct.pack('>H', len(segment)+2) + segment + jpeg[2:]


def identity_box(identifier):
    key = box(b'mdta', b'com.apple.quicktime.content.identifier')
    handler = box(b'hdlr', words(0, 0) + b'mdta' + bytes(14))
    keys = box(b'keys', words(0, 1) + key)
    value = box(b'data', words(1, 0) + identifier)
    return box(b'meta', handler + keys + box(b'ilst', box(words(1), value)))


def timing_track(track_id, video_id, scale, start, sample_offset):
    matrix = words(65536, 0, 0, 0, 65536, 0, 0, 0, 1 << 30)
    tkhd = box(b'tkhd', words(15, 0, 0, track_id, 0, start+1) + bytes(16) + matrix + bytes(8))
    edits = [(start, 0xffffffff)] if start else []
    edits.append((1, 0))
    elst = box(b'elst', words(0, len(edits)) + b''.join(words(d, t, 65536) for d,t in edits))
    key = box(b'keyd', b'mdtacom.apple.quicktime.still-image-time')
    dtype = box(b'dtyp', words(0, 65))
    entry = box(b'mebx', bytes(6) + b'\0\1' + box(b'keys', box(words(1), key + dtype)))
    tables = (box(b'stsd', words(0, 1) + entry) + box(b'stts', words(0, 1, 1, 1))
              + box(b'stsc', words(0, 1, 1, 1, 1)) + box(b'stsz', words(0, 9, 1))
              + box(b'stco', words(0, 1, sample_offset)))
    gmin = box(b'gmin', words(0) + struct.pack('>6H', 64, 32768, 32768, 32768, 0, 0))
    dinf = box(b'dinf', box(b'dref', words(0, 1) + box(b'url ', words(1))))
    minf = box(b'minf', box(b'gmhd', gmin) + dinf + box(b'stbl', tables))
    mdhd = box(b'mdhd', words(0, 0, 0, scale, 1) + bytes.fromhex('55c40000'))
    handler = box(b'hdlr', words(0) + b'mhlrmetaappl' + bytes(9))
    return box(b'trak', tkhd + box(b'edts', elst) + box(b'tref', box(b'cdsc', words(video_id)))
               + box(b'mdia', mdhd + handler + minf))
