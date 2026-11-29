"""Validate exported Live media independently of the camera model."""
import hashlib
import xml.etree.ElementTree as ET

import av
from PIL import Image


def media_fingerprint(path):
    result = {}
    for kind in ('video', 'audio'):
        with av.open(str(path)) as container:
            streams = getattr(container.streams, kind)
            if kind == 'audio' and not streams:
                continue
            stream, = streams
            digest = hashlib.sha256()
            count = 0
            for frame in container.decode(stream):
                if kind == 'video':
                    digest.update(frame.to_image().tobytes())
                    count += 1
                else:
                    channels_per_plane = 1 if frame.format.is_planar else len(frame.layout.channels)
                    length = frame.samples * frame.format.bytes * channels_per_plane
                    for plane in frame.planes:
                        digest.update(bytes(plane)[:length])
                    count += frame.samples
            if not count:
                raise ValueError(f'Empty {kind} stream')
            result[kind] = dict(count=count, sha256=digest.hexdigest())
    return result


def verify_pair(photo_path, movie_path, timestamp):
    with av.open(str(movie_path)) as movie:
        identifier = movie.metadata['com.apple.quicktime.content.identifier'].encode('ascii')
        marker_time = [packet.pts * packet.time_base for packet in movie.demux()
                       if packet.stream.type == 'data' and packet.size]
    with Image.open(photo_path) as photo:
        note = photo.getexif().get_ifd(0x8769)[37500]
    if identifier not in note or marker_time != [timestamp]:
        raise ValueError('The pair identifier or the cover timing is inconsistent')
    return identifier.decode('ascii')


def check_android(data, cover, movie, layout):
    if layout == 'huawei':
        footer = b'v2_f15'.ljust(20) + b'0:500'.ljust(20) + f'LIVE_{len(movie)+20}'.encode().ljust(20)
        if data != cover + movie + footer:
            raise ValueError('Huawei picture differs from its JPEG, movie or footer')
        return
    if data[:4] != bytes.fromhex('ffd8ffe1'):
        raise ValueError('Missing Google JPEG application segment')
    end = 4 + int.from_bytes(data[4:6], 'big')
    ns, packet = data[6:end].split(bytes(1), 1)
    xmp = ET.fromstring(packet)
    item = 'http://ns.google.com/photos/1.0/container/item/'
    entries = xmp.findall('.//{http://ns.google.com/photos/1.0/container/}Item')
    description = xmp.find('.//{http://www.w3.org/1999/02/22-rdf-syntax-ns#}Description')
    if (ns != b'http://ns.adobe.com/xap/1.0/' or len(entries) != 2
            or description.get('{http://ns.google.com/photos/1.0/camera/}MotionPhoto') != '1'
            or [entry.get(f'{{{item}}}Semantic') for entry in entries] != ['Primary','MotionPhoto']
            or int(entries[1].get(f'{{{item}}}Length')) != len(movie)
            or data[end:] != cover[2:] + movie):
        raise ValueError('Google XMP, original JPEG bytes or appended recording differ')
