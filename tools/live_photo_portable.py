"""Write a QuickTime Live Photo pair from a short zero-based MP4 and JPEG cover."""
import struct
import uuid
from pathlib import Path
from tempfile import TemporaryDirectory

import av
from z30_extensions.live_photo_layout import apple_cover, box, children, identity_box, one, timing_track, words


def write_pair(source, jpeg, timestamp, directory):
    identifier = str(uuid.uuid4()).upper().encode('ascii')
    with TemporaryDirectory(dir=directory) as temp:
        movie = Path(temp) / 'media.mov'
        with av.open(str(source)) as src, av.open(str(movie), 'w', format='mov') as dst:
            tracks = {s.index: dst.add_stream_from_template(s) for s in src.streams}
            for packet in src.demux():
                if packet.dts is not None:
                    packet.stream = tracks[packet.stream.index]
                    dst.mux(packet)
        data = movie.read_bytes()
    top = list(children(data))
    if top[-1][0] != b'moov':
        raise ValueError('Expected trailing movie header')
    moov = top[-1][1]
    header = one(moov, b'mvhd')
    if header[0] != 0:
        raise ValueError('Expected short movie')
    scale, duration = struct.unpack_from('>II', header, 12)
    start = round(timestamp * scale)
    if not 0 <= start < duration:
        raise ValueError('Cover outside movie')
    track_id = int.from_bytes(header[-4:], 'big')
    video_tracks = [v for k,v in children(moov) if k == b'trak'
                    and one(one(v,b'mdia'),b'hdlr')[8:12] == b'vide']
    video_id = int.from_bytes(one(video_tracks[0], b'tkhd')[12:16], 'big')
    prefix = data[:len(data)-len(moov)-8]
    sample = box(b'mdat', box(words(1), b'\0'))
    body = b''.join(box(k, (v[:-4]+words(track_id+1)) if k == b'mvhd' else v)
                    for k,v in children(moov) if k != b'meta')
    body += timing_track(track_id, video_id, scale, start, len(prefix)+8) + identity_box(identifier)
    (directory/'Z30.mov').write_bytes(prefix + sample + box(b'moov', body))
    (directory/'Z30.jpg').write_bytes(apple_cover(jpeg, identifier))
