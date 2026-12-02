"""Check the first decoded pictures in C1.20's H.264 playback input ring."""
import hashlib
import json
import re
import struct


def picture_hash(frame):
    if frame.format.name not in ('yuv420p', 'yuvj420p'):
        raise ValueError(f'Unexpected playback pixel format {frame.format.name}')
    digest = hashlib.sha256()
    for plane in frame.planes:
        data = memoryview(plane)
        for row in range(plane.height):
            start = row * plane.line_size
            digest.update(data[start:start + plane.width])
    return digest.hexdigest()


def compare_pictures(data, reference):
    import av

    # A new decoder gets only bytes from guest RAM, including its SPS/PPS.
    decoder = av.CodecContext.create('h264', 'r')
    pictures = []
    for packet in (*decoder.parse(data), *decoder.parse(b'')):
        pictures.extend(decoder.decode(packet))
        if len(pictures) >= 2:
            break
    if len(pictures) < 2:
        pictures.extend(decoder.decode(None))
    if len(pictures) < 2 or not pictures[0].key_frame:
        raise ValueError('The guest input did not produce a key picture and its successor')
    with av.open(str(reference)) as movie:
        video = movie.streams.video[0]
        if video.codec_context.name != 'h264':
            raise ValueError('Expected an H.264 reference movie')
        frames = enumerate(movie.decode(video=0), 1)
        # Nikon can store leading B pictures before the first displayed IDR.
        first = next(((i, f) for i, f in frames if f.key_frame), None)
        second = next(frames, None)
        if first is None or second is None:
            raise ValueError('Missing the reference key picture or its successor')
        matches = []
        for got, (ordinal, expected) in zip(pictures, (first, second)):
            digest = picture_hash(got)
            if (got.is_corrupt or expected.is_corrupt or got.width != expected.width
                    or got.color_range != expected.color_range
                    or got.height != expected.height or digest != picture_hash(expected)):
                raise ValueError(f'Guest playback pixels differ at reference frame {ordinal}')
            matches.append(dict(frame=ordinal, pts=expected.pts, sha256=digest))
    return dict(width=pictures[0].width, height=pictures[0].height, pictures=matches)


def inspect_picture_buffers(session, reference, log_offset, submitted):
    """Read the model's linear NV12 output back from Nikon's registered slots."""
    import av

    with (session.out / 'devices.log').open('rb') as events:
        events.seek(log_offset)
        trace = events.read()
    slots = {}
    selected = None
    chroma_offset = None
    output = []
    for line in trace.splitlines():
        register = re.fullmatch(rb'Z30_AVC_SETUP W 240704(38|3c|d4) ([0-9a-f]{8})', line)
        if register:
            value = int(register[2], 16)
            if register[1] == b'38':
                selected = value
            elif register[1] == b'3c':
                slots[selected] = value
            else:
                chroma_offset = value
        write = re.fullmatch(rb'Z30_AVC_PICTURE slot=(\d+) base=([0-9a-f]+) width=1920 height=1080 layout=NV12', line)
        if write:
            slot, address = int(write[1]), int(write[2], 16)
            if slot != len(output) or slot >= 13 or slots.get(slot) != address:
                raise ValueError('Decoded output did not use the registered picture slot')
            output.append(address)
    if len(output) < 2 or chroma_offset != 1920 * 1088:
        raise ValueError('Missing consecutive 1080p decoder surfaces or original chroma offset')
    decoder = av.CodecContext.create('h264', 'r')
    decoder.thread_count = 1
    # More bytes can follow this DMA. Neither parser nor decoder is at EOF.
    complete = sum(len(decoder.decode(packet)) for packet in decoder.parse(submitted))
    if len(output) != min(complete, 13):
        raise ValueError(f'The first submission produced {complete} ready pictures but {len(output)} slots were written')

    matches = []
    with av.open(str(reference)) as movie:
        frames = enumerate(movie.decode(video=0), 1)
        expected = next(((n, f) for n, f in frames if f.key_frame), None)
        for slot, address in enumerate(output):
            if expected is None:
                raise ValueError('The decoder produced more pictures than the reference contains')
            number, frame = expected
            if frame.is_corrupt or (frame.width, frame.height) != (1920, 1080):
                raise ValueError('Invalid reference for the 1080p decoder output')
            surface = session.remote.memory(address, chroma_offset + 1920 * 540)
            chroma = surface[chroma_offset:]
            digest = hashlib.sha256(surface[:1920 * 1080])
            digest.update(chroma[::2])
            digest.update(chroma[1::2])
            if digest.hexdigest() != picture_hash(frame):
                raise ValueError(f'Picture slot {slot} differs from reference frame {number}')
            matches.append(dict(slot=slot, address=hex(address), frame=number, pts=frame.pts,
                                sha256=digest.hexdigest()))
            expected = next(frames, None)
    (session.out / 'avc-output.json').write_text(json.dumps(matches, indent=2), encoding='utf-8')
    return matches


def verify_picture_events(frames, notifications, next_event):
    expected = [dict(size=1920 * 1088 * 3 // 2, luma=f['address'],
                     chroma=hex(int(f['address'], 16) + 1920 * 1088)) for f in frames]
    # The native decoder can send an empty descriptor before its first picture.
    empty = dict(size=0, luma='0x0', chroma='0x0')
    for _ in range(len(frames) + 2):
        delivered = notifications[1:] if notifications[:1] == [empty] else notifications
        if delivered != expected[:len(delivered)]:
            raise ValueError('Native playback received an incorrect picture descriptor')
        if len(delivered) == len(expected):
            return
        next_event()
    raise ValueError('Native playback did not receive all verified pictures')


class PlayerBatch:
    """Observe the first nonempty batch that C 1.20 actually stores for playback."""
    store = 0x10542a80
    stored = 0x10542aa6
    finished = 0x10542ab2

    def __init__(self):
        self.entries = []
        self.complete = False

    def observe(self, remote, registers):
        if self.complete:
            return
        pc = int(registers['r15'], 16)
        if pc == self.store:
            descriptor = int(registers['r2'], 16) + 4
            size, luma, chroma = struct.unpack('<3I', remote.memory(descriptor, 12))
            self.entries.append(dict(size=size, luma=hex(luma), chroma=hex(chroma),
                                     record=int(registers['r3'], 16)))
        elif pc == self.stored:
            if not self.entries or self.entries[-1].get('stored'):
                raise ValueError('Unmatched native playback picture store')
            entry = self.entries[-1]
            record = int(registers['r2'], 16)
            # The player can reuse a record within this batch. Verify each
            # store before it advances to the next picture.
            luma = int.from_bytes(remote.memory(entry['record'] + 0x30, 4), 'little')
            size = int.from_bytes(remote.memory(record + 0x34, 4), 'little')
            if record != entry['record'] or (luma, size) != (int(entry['luma'], 16), entry['size']):
                raise ValueError(f'Native playback stored {luma:#x}, {size:#x} for {entry}')
            entry['stored'] = True
        elif pc == self.finished:
            count = int(registers['r6'], 16)
            if count != len(self.entries) or count > 13:
                raise ValueError('Incomplete native playback batch')
            if count:
                if remote.memory(0xc1811058, 1) != b'\x02':
                    raise ValueError('Player was outside the picture-consuming state')
                if not all(entry.get('stored') for entry in self.entries):
                    raise ValueError('Missing native playback picture store')
                self.complete = True

    def verify(self, frames):
        if not self.complete or len(self.entries) > len(frames):
            raise ValueError('No verified native playback batch')
        result = []
        for entry, frame in zip(self.entries, frames):
            base = int(frame['address'], 16)
            if (entry['luma'] != frame['address'] or entry['size'] != 1920 * 1088 * 3 // 2
                    or int(entry['chroma'], 16) != base + 1920 * 1088):
                raise ValueError('Native playback consumed an incorrect picture')
            result.append(dict(**frame, player_record=hex(entry['record'])))
        return result


def scaled_plane(plane, width, height):
    """Sample the centres of output pixels from an independently decoded plane."""
    data = memoryview(plane)
    columns = [(2 * x + 1) * plane.width // (2 * width) for x in range(width)]
    rows = [(2 * y + 1) * plane.height // (2 * height) for y in range(height)]
    return bytes(data[y * plane.line_size + x] for y in rows for x in columns)


def scaled_movie_pixels(frame):
    y, u, v = frame.planes
    uv = bytearray(720 * 200)
    uv[::2] = scaled_plane(u, 360, 200)
    uv[1::2] = scaled_plane(v, 360, 200)
    return scaled_plane(y, 720, 400) + uv


def inspect_movie_scale(session, reference, log_offset, frames):
    import av

    record = re.compile(rb'Z30_MOVIE_SCALE y=([0-9a-f]+) uv=([0-9a-f]+) out_y=([0-9a-f]+) '
                        rb'out_uv=([0-9a-f]+) stride=(\d+)/(\d+)')
    with (session.out / 'devices.log').open('rb') as events:
        events.seek(log_offset)
        for attempt in range(11):
            writes = record.findall(events.read())
            if writes:
                break
            if attempt < 10:
                session.run_for(0.5)
        else:
            raise ValueError('The player did not submit a scaled video picture')
    # Inspect the startup picture even when playback has already scaled a later batch.
    source, chroma, luma_out, chroma_out = (int(x, 16) for x in writes[0][:4])
    strides = [int(x) for x in writes[0][4:]]
    frame = next((f for f in frames if int(f['address'], 16) == source), None)
    if frame is None or chroma != source + 1920 * 1088 or not all(720 <= s <= 8192 for s in strides):
        raise ValueError('Scaler input does not match a verified player picture or output stride')
    with av.open(str(reference)) as movie:
        expected = next(f for i, f in enumerate(movie.decode(video=0), 1) if i == frame['frame'])
        pixels = scaled_movie_pixels(expected)
    digest = hashlib.sha256()
    for addr, stride, height in zip((luma_out, chroma_out), strides, (400, 200)):
        plane = session.remote.memory(addr, stride * height)
        for offset in range(0, len(plane), stride):
            digest.update(plane[offset:offset + 720])
    if digest.digest() != hashlib.sha256(pixels).digest():
        raise ValueError(f"Scaled video pixels differ at reference frame {frame['frame']}")
    report = dict(frame=frame['frame'], pts=frame['pts'], source=hex(source),
                  output=[hex(luma_out), hex(chroma_out)], strides=strides,
                  width=720, height=400, sha256=digest.hexdigest())
    (session.out / 'video-scale.json').write_text(json.dumps(report, indent=2), encoding='utf-8')
    return report, pixels


def movie_lcd_samples(nv12):
    """Reference RGB samples in the movie area between the player's controls."""
    result = bytearray()
    for y in range(24, 344, 4):
        for x in range(0, 720, 4):
            index = 720 * 400 + (y // 2) * 720 + x
            luma = 298 * max(0, nv12[y * 720 + x] - 16)
            u, v = nv12[index] - 128, nv12[index + 1] - 128
            for component in (luma + 409*v, luma - 100*u - 208*v, luma + 516*u):
                result.append(min(255, max(0, (component + 128) >> 8)))
    return bytes(result)


def screen_movie_samples(path):
    from PIL import Image

    with Image.open(path) as screen:
        if screen.size != (720, 480):
            raise ValueError('Unexpected movie panel dimensions')
        rgb = screen.convert('RGB').load()
        return bytes(c for y in range(64, 384, 4) for x in range(0, 720, 4) for c in rgb[x, y])


MOVIE_PANEL = re.compile(rb'Z30_MOVIE_PANEL name=(movie-panel-\d{2}\.ppm) y=([0-9a-f]{8}) uv=([0-9a-f]{8})\n')


def inspect_movie_lcd(session, log_offset, scale, pixels):
    from PIL import Image

    expected = movie_lcd_samples(pixels)
    luma, chroma = (int(x, 16) for x in scale['output'])
    descriptor = (f'y={luma:08x} uv={chroma:08x} top=40 height=400 overlay=1').encode()
    with (session.out / 'devices.log').open('rb') as events:
        events.seek(log_offset)
        active = False
        for attempt in range(16):
            path = None
            for line in events:
                if line.startswith(b'Z30_MOVIE_LCD '):
                    active = descriptor in line
                panel = MOVIE_PANEL.fullmatch(line)
                if panel and (int(panel[2], 16), int(panel[3], 16)) == (luma, chroma):
                    recorded = session.graphics / panel[1].decode('ascii')
                    if screen_movie_samples(recorded) == expected:
                        path = session.out / 'movie-lcd.png'
                        with Image.open(recorded) as capture:
                            capture.save(path)
                        break
            if path is None and active:
                live = session.frame('movie-lcd')
                if screen_movie_samples(live) == expected:
                    path = live
            if path is not None:
                report = dict(frame=scale['frame'], pts=scale['pts'], top=40,
                              matched_samples=len(expected) // 3, screenshot=path.name)
                (session.out / 'movie-lcd.json').write_text(json.dumps(report, indent=2), encoding='utf-8')
                return
            if attempt < 15:
                session.run_for(0.5)
    raise ValueError('The composited LCD did not show the verified movie frame')


MOVIE_CLOCK_POINTS = (0x105020d2, 0x10502034, 0x103e6862)


def check_movie_buffer_fill(session):
    """Exercise the native byte-fill API on its own allocation before starting playback."""
    length, guard = 0x1005, 64
    capacity = length + 2 * guard
    result = session.input(0x10211f4c, [capacity, 0])
    ptr = int(result['registers']['r0'], 16)
    if not 0xc0000000 <= ptr <= 0xffffffff - capacity:
        raise ValueError('Could not allocate the native buffer-fill fixture')
    try:
        session.input(0x1021b290, [ptr, capacity, 0x3c])
        with (session.out / 'devices.log').open('rb') as events:
            events.seek(0, 2)
            session.input(0x10483e7a, [ptr + guard, 0xa5, length])
            expected = f'dst={ptr + guard:08x} len={length:x} pattern=a5a5a5a5a5a5a5a5'.encode()
            if not any(line.startswith(b'Z30_COPY_PATTERN ') and expected in line for line in events):
                raise ValueError('Native buffer fill did not use the expected DMA transfer')
        edge = bytes([0x3c]) * guard
        if session.remote.memory(ptr, capacity) != edge + bytes([0xa5]) * length + edge:
            raise ValueError('Buffer fill changed guard bytes or omitted part of the destination')
    finally:
        session.input(0x10211f5e, [ptr])
    report = dict(length=length, pattern=0xa5, guard_bytes=2 * guard)
    (session.out / 'movie-buffer-fill.json').write_text(json.dumps(report, indent=2), encoding='utf-8')


def movie_clock_report(events):
    notify, complete, resume = MOVIE_CLOCK_POINTS
    ticks = 0
    released = False
    for pc, value in events:
        if pc == notify and value == 0x43040403:
            ticks += 1
        elif pc == complete and ticks:
            released = True
        elif pc == resume and released:
            return dict(notifications=ticks, event='0x43040403', queue_completed=True,
                        player_resumed_at=hex(pc))
    raise ValueError('Missing stock clock notification, queue completion or player return')


def read_first_transfer(session, reference, offset, check_output):
    with (session.out / 'devices.log').open('rb') as events:
        events.seek(offset)
        base = capacity = None
        for line in events:
            setup = re.search(rb'Z30_AVC_SETUP W 240704(90|94) ([0-9a-f]{8})', line)
            if setup:
                if setup[1] == b'90':
                    base = int(setup[2], 16)
                    capacity = None
                else:
                    capacity = int(setup[2], 16)
            copy = re.search(rb'Z30_COPY_COMPLETE ch=\d+ src=0x[0-9a-f]+ dst=0x([0-9a-f]+) len=0x([0-9a-f]+)', line)
            if not copy or base is None or not capacity:
                continue
            destination, count = (int(x, 16) for x in copy.groups())
            used = destination + count - base
            if not (base <= destination < base + 4096 and 0 < count and used <= capacity):
                continue
            # This check uses just the beginning of the first transfer.
            data = session.remote.memory(base, min(used, 8 * 1024 * 1024))
            result = compare_pictures(data, reference)
            result.update(ring=hex(base), transfer_bytes=count, inspected_bytes=len(data))
            (session.out / 'avc-input.json').write_text(json.dumps(result, indent=2), encoding='utf-8')
            return inspect_picture_buffers(session, reference, offset, data) if check_output else []
    return None


def inspect_movie_audio_input(session, reference, offset, required_groups):
    """Match native audio transfers after the poster frame with consecutive AAC packets."""
    import av

    packets = []
    with av.open(str(reference)) as movie:
        if not movie.streams.audio or movie.streams.audio[0].codec_context.name != 'aac':
            raise ValueError('Expected a movie with an AAC audio track')
        for packet in movie.demux(movie.streams.audio[0]):
            if packet.size and packet.pts is not None and packet.pts >= 0:
                packets.append((packet.pts, bytes(packet)))
                if len(packets) == 512:
                    break
    setup = b'Z30_AVC_SETUP W 24070490 '
    transfer = re.compile(rb'Z30_COPY_COMPLETE ch=1 src=0x[0-9a-f]+ dst=0x([0-9a-f]+) len=0x([0-9a-f]+)')
    phase = 0
    groups = []
    index = 0
    with (session.out / 'devices.log').open('rb') as events:
        events.seek(offset)
        for attempt in range(21):
            for line in events:
                if line.startswith(setup):
                    phase += 1
                match = transfer.match(line) if phase == 2 else None
                if not match or index >= len(packets):
                    continue
                address, size = (int(x, 16) for x in match.groups())
                first_packet = packets[index][1]
                if not len(first_packet) <= size <= 1024 * 1024:
                    continue
                if session.remote.memory(address, len(first_packet)) != first_packet:
                    continue
                data = session.remote.memory(address, size)
                start, used = index, 0
                while index < len(packets) and data.startswith(packets[index][1], used):
                    used += len(packets[index][1])
                    index += 1
                if used != size:
                    raise ValueError('Native AAC transfer differs from the reference at a packet boundary')
                groups.append(dict(address=hex(address), size=size, packets=index - start,
                                   first_pts=packets[start][0], last_pts=packets[index - 1][0],
                                   sha256=hashlib.sha256(data).hexdigest()))
                if len(groups) == required_groups:
                    report = dict(packets=index, bytes=sum(g['size'] for g in groups), transfers=groups)
                    (session.out / 'movie-audio-input.json').write_text(json.dumps(report, indent=2), encoding='utf-8')
                    return
            if attempt < 20:
                session.run_for(.5)
    raise ValueError(f'Found {len(groups)} of {required_groups} consecutive native AAC transfers during playback startup')


def inspect_movie_advance(session, reference, start_offset):
    """Require two ordered reference pictures on the LCD, even if startup was behind an overlay."""
    import av

    timeline = {}
    with av.open(str(reference)) as movie:
        for ordinal, picture in enumerate(movie.decode(video=0), 1):
            samples = movie_lcd_samples(scaled_movie_pixels(picture))
            timeline.setdefault(hashlib.sha256(samples).digest(), []).append(ordinal)

    observations = []
    report = dict(first_visible_candidates=[], advanced=False, observations=observations)
    def compare(path):
        matches = timeline.get(hashlib.sha256(screen_movie_samples(path)).digest(), [])
        observations.append(dict(screenshot=str(path.relative_to(session.out)), reference_frames=matches))
        if not matches:
            return False
        first = report['first_visible_candidates']
        if not first:
            report['first_visible_candidates'] = matches
            return False
        # A repeated scene must not count as progress if both scans could show the same frame.
        return matches[0] > first[-1]

    with (session.out / 'devices.log').open('rb') as events:
        events.seek(start_offset)
        for index in range(24):
            session.run_for(0.15)
            for line in events:
                panel = MOVIE_PANEL.fullmatch(line)
                if panel and compare(session.graphics / panel[1].decode('ascii')):
                    report['advanced'] = True
            if report['advanced'] or compare(session.frame(f'movie-advance-{index:02d}')):
                report['advanced'] = True
                break
    (session.out / 'movie-advance.json').write_text(json.dumps(report, indent=2), encoding='utf-8')
    if not report['advanced']:
        raise ValueError('No later reference picture was observed on the movie panel')


def verify_movie_audio_groups(session, reference, groups):
    """Compare the PCM in Nikon's completed group buffers with raw AAC decoded from the card."""
    from array import array
    import av

    report = []
    with av.open(str(reference)) as movie:
        stream, = movie.streams.audio
        if stream.codec_context.name != 'aac' or stream.rate != 48000 or len(stream.layout.channels) not in (1, 2):
            raise ValueError('Expected a 48 kHz mono or stereo AAC reference')
        decoder = av.CodecContext.create('aac', 'r')
        decoder.extradata = stream.codec_context.extradata
        packets = (p for p in movie.demux(stream) if p.size and p.pts is not None and p.pts >= 0)
        for address, pcm in groups:
            expected = bytearray()
            for _ in range(len(pcm) // 4096):
                packet = next(packets, None)
                if packet is None:
                    raise ValueError('The player returned more audio than the original movie')
                frame, = decoder.decode(av.Packet(bytes(packet)))
                if frame.format.name != 'fltp' or frame.samples != 1024 or frame.layout != stream.layout:
                    raise ValueError('Unexpected decoded AAC frame format')
                planes = [array('f', bytes(p)[:4096]) for p in frame.planes]
                samples = [max(-32768, min(32767, round(value * 32768)))
                           for pair in zip(planes[0], planes[-1]) for value in pair]
                expected.extend(struct.pack('<2048h', *samples))
            if pcm != expected:
                raise ValueError(f'Native audio group {len(report) + 1} differs from decoded card samples')
            report.append(dict(address=hex(address), samples_per_channel=len(pcm) // 4,
                               sha256=hashlib.sha256(pcm).hexdigest()))
    (session.out / 'movie-audio-output.json').write_text(json.dumps(report, indent=2), encoding='utf-8')


def verify_encoded_cover(remote, events, full_size, output):
    """Read the encoder destination and compare its decoded planes with the selected cover."""
    import io
    import av
    from PIL import Image, ImageChops

    jobs = re.findall(rb'Z30_ENCODED_COVER y=(\w+) uv=(\w+) output=(\w+) bytes=(\d+) capacity=(\d+)', events)
    if len(jobs) != 1:
        raise ValueError('Expected one completed full-size JPEG transfer')
    ya, ca, dest, size, limit = jobs[0]
    if ((int(ya, 16), int(ca, 16)) != full_size['address'] or
            not 0 < int(size) <= int(limit) <= 16 * 1024 * 1024):
        raise ValueError('JPEG encoder used unexpected buffers')
    data = remote.memory(int(dest, 16), int(size))
    if not data.startswith(b'\xff\xd8') or not data.endswith(b'\xff\xd9'):
        raise ValueError('JPEG markers are missing from encoder output')
    words = {int(a, 16): bytes.fromhex(b.decode()) for a, b in
             re.findall(rb'Z30_JPEG_ENCODE_SETUP (1[0-9a-f]{2}) ([0-9a-f]{8})', events)}
    with Image.open(io.BytesIO(data)) as image:
        if image.size != (1920, 1080) or image.format != 'JPEG' or sorted(image.quantization) != [0, 1]:
            raise ValueError('Unexpected full-size cover JPEG dimensions or quantization tables')
        for t in (0, 1):
            native = b''.join(words[0x100 + 64*t + i] for i in range(0, 64, 4))
            if bytes(image.quantization[t]) != native:
                raise ValueError('JPEG quantization differs from the table uploaded by C1.20')
    with av.open(io.BytesIO(data), format='mjpeg') as media:
        frame, = media.decode(video=0)
        if frame.format.name not in ('yuv422p', 'yuvj422p') or (frame.width, frame.height) != (1920, 1080):
            raise ValueError('Unexpected full-size cover JPEG pixel format')
        errors = []
        for plane, expected in zip(frame.planes, (full_size['y'], full_size['uv'][::2], full_size['uv'][1::2])):
            pixels = memoryview(plane)
            raw = b''.join(pixels[y*plane.line_size:y*plane.line_size+plane.width] for y in range(plane.height))
            dims = (plane.width, plane.height)
            diff = ImageChops.difference(Image.frombytes('L', dims, raw), Image.frombytes('L', dims, expected))
            peak = diff.getextrema()[1]
            mean = sum(i*n for i, n in enumerate(diff.histogram())) / len(expected)
            if mean >= 2 or peak >= 20:
                raise ValueError(f'Compressed cover differs from the selected frame (mean {mean}, peak {peak})')
            errors.append(dict(samples=len(expected), mean_absolute_error=mean, maximum_error=peak))
    output.write_bytes(data)
    return dict(bytes=len(data), destination=hex(int(dest, 16)), capacity=int(limit),
                sha256=hashlib.sha256(data).hexdigest(), component_errors=errors)


def inspect_save_input(session, reference, target, *, check_preview=False, check_thumbnail=False, check_jpeg=False,
                       finish_save=False):
    """Check the saved frame at submission and through the requested preview or thumbnail transfer."""
    import av

    def call(address, *args):
        return int(session.input(address, list(args))['registers']['r0'], 16)

    def word(address):
        return int.from_bytes(session.remote.memory(address, 4), 'little')

    edit_page = 0xc183fe34
    if call(0x103ce96e, 0x251) or call(0x1046109a) != edit_page:
        raise ValueError('The paused movie did not open its Edit menu')
    for _ in range(8):
        cursor, first = struct.unpack('<2H', session.remote.memory(edit_page + 22, 4))
        row = word(word(edit_page + 40) + 12) + 28 * (first + cursor)
        if word(row + 24) == 0x24fa:
            break
        if call(0x103ce96e, 0x254):
            raise ValueError('The Edit menu did not move to the next item')
    else:
        raise ValueError('Save current frame was not selectable')
    session.frame('movie-save-menu')
    with av.open(str(reference)) as movie:
        expected = next(picture_hash(f) for n, f in enumerate(movie.decode(video=0), 1) if n == target)

    class Verified(Exception):
        pass

    result = {}
    source = {}
    full_size = {}
    encoded = {}
    verified = []
    accepted = False
    log_position = (session.out / 'devices.log').stat().st_size
    save_start = log_position
    sequence = [b'TRANSFER path=0', b'TRANSFER path=1', b'PREVIEW']
    if check_thumbnail:
        sequence.append(b'THUMBNAIL')
    transfers = re.compile(rb'Z30_COVER_(TRANSFER path=[01]|PREVIEW|THUMBNAIL) y=([0-9a-f]+) uv=([0-9a-f]+) '
                           rb'out_y=([0-9a-f]+) out_uv=([0-9a-f]+)')

    def observe(remote, regs):
        nonlocal accepted, log_position
        pc = int(regs['r15'], 16)
        if pc == 0x1021ef6a:
            descriptor, file_job = struct.unpack('<2I', remote.memory(int(regs['r0'], 16), 8))
            parameters = remote.memory(descriptor, 28)
            width, height = struct.unpack_from('<2H', parameters, 6)
            luma, chroma = struct.unpack_from('<2I', parameters, 20)
            if (width, height, chroma - luma) != (1920, 1080, 1920 * 1088):
                raise ValueError('Unexpected JPEG source dimensions or plane layout')
            pixels = remote.memory(luma, width * height)
            uv = remote.memory(chroma, width * height // 2)
            digest = hashlib.sha256(pixels)
            digest.update(uv[::2])
            digest.update(uv[1::2])
            if digest.hexdigest() != expected:
                raise ValueError('The full-resolution JPEG input differs from the selected movie frame')
            if check_preview:
                source.update(y=pixels, uv=uv, address=(luma, chroma))
            result.update(reference_frame=target, width=width, height=height, sha256=expected,
                          file_id=hex(int.from_bytes(remote.memory(file_job + 24, 4), 'little')))
        elif pc == 0x103e7470:
            if not result or not int(regs['r0'], 16):
                raise ValueError('The player did not accept the verified JPEG submission')
            accepted = True
        elif pc == 0x101a2b40 and source:
            # The driver has issued a whole group of image-unit starts. The CPU
            # is stopped here, before the next job can reuse these buffers.
            with (session.out / 'devices.log').open('rb') as log:
                log.seek(log_position)
                records = transfers.findall(log.read())
                log_position = log.tell()
            for tag, a, b, c, d in records:
                src = (int(a, 16), int(b, 16))
                dst = (int(c, 16), int(d, 16))
                if len(verified) >= len(sequence) or tag != sequence[len(verified)] or src != source['address']:
                    raise ValueError('Cover processor used unexpected image buffers or transfer order')
                y, uv = source['y'], source['uv']
                if not verified:
                    uv = b''.join(uv[i:i+1920] * 2 for i in range(0, len(uv), 1920))
                elif tag == b'PREVIEW':
                    # One centre sample per group of three pixels or chroma pairs.
                    y = b''.join(y[row*1920+1:(row+1)*1920:3] for row in range(1, 1080, 3))
                    uv = b''.join(uv[row*1920+x:row*1920+x+2]
                                  for row in range(1, 1080, 3) for x in range(2, 1920, 6))
                elif tag == b'THUMBNAIL':
                    # Independent construction of the 160x90 picture with 15 black rows on each side.
                    bars = 160 * 15
                    y = bytes(bars) + b''.join(y[r*640+2:(r+1)*640:4]
                                              for r in range(2, 360, 4)) + bytes(bars)
                    neutral = bytes([128]) * bars
                    uv = neutral + b''.join(uv[r*640+x:r*640+x+2] for r in range(2, 360, 4)
                                            for x in range(4, 640, 8)) + neutral
                if remote.memory(dst[0], len(y)) != y or remote.memory(dst[1], len(uv)) != uv:
                    raise ValueError(f'Cover pixels differ after {tag.decode()}')
                verified.append(dict(stage=tag.decode(), bytes_per_plane=len(y),
                                     luma_sha256=hashlib.sha256(y).hexdigest(),
                                     chroma_sha256=hashlib.sha256(uv).hexdigest()))
                source.update(y=y, uv=uv, address=dst)
                if check_jpeg and tag == b'TRANSFER path=0':
                    full_size.update(source)
        elif pc == 0x101a04b8 and check_jpeg and not encoded and len(verified) == len(sequence):
            with (session.out / 'devices.log').open('rb') as log:
                log.seek(save_start)
                events = log.read()
            # The camera may measure an oversized first encode, then adjust its
            # quantizers and resubmit the same picture into the same buffer.
            limited = re.findall(rb'Z30_ENCODE_LIMIT produced=(\d+) stored=(\d+) out=(\w+)', events)
            if limited and b'Z30_ENCODED_COVER ' not in events:
                if any(int(produced) <= int(stored) for produced, stored, _ in limited):
                    raise ValueError('Unexpected JPEG size-limit result')
                return {}
            encoded.update(verify_encoded_cover(remote, events, full_size, session.out / 'encoded-cover.jpg'))
            if limited:
                reads = re.findall(rb'Z30_ENCODE_RESULT (020|474) (\w+)', events)
                counts = {(reg, int(value, 16)) for reg, value in reads}
                retries = []
                for n, k, a in limited:
                    produced, stored = int(n), int(k)
                    if (hex(int(a, 16)) != encoded['destination'] or stored != encoded['capacity'] or
                            (b'020', produced) not in counts or (b'474', stored) not in counts):
                        raise ValueError('C1.20 did not receive the byte counts for this JPEG retry')
                    retries.append(dict(produced=produced, stored=stored))
                encoded['over_limit_attempts'] = retries
        if (not finish_save and accepted and (not check_preview or len(verified) == len(sequence))
                and (not check_jpeg or encoded)):
            raise Verified()
        return {}

    points = (0x1021ef6a, 0x103e7470, 0x101a2b40) if check_preview else (0x1021ef6a, 0x103e7470)
    if check_jpeg:
        points += (0x101a04b8,)
    try:
        reply = session.input(0x103ce96e, [0x25b], observe=points, capture=observe, seconds=120)
    except Verified:
        pass
    else:
        if not (finish_save and accepted and encoded and reply['completed'] and
                int(reply['registers']['r0'], 16) == 0):
            raise ValueError('The Save key returned before the requested image transfers were verified')
        # This proves only that the UI call returned. The two-boot card check
        # verifies the physical file and stock playback in a fresh guest.
        result['save_key_returned'] = True
    (session.out / 'movie-save-input.json').write_text(json.dumps(result, indent=2), encoding='utf-8')
    if check_preview:
        name = 'movie-save-thumbnail.json' if check_thumbnail else 'movie-save-preview.json'
        (session.out / name).write_text(json.dumps(verified, indent=2), encoding='utf-8')
    if check_jpeg:
        encoded.update(reference_frame=target, file_id=result['file_id'])
        (session.out / 'encoded-cover.json').write_text(json.dumps(encoded, indent=2), encoding='utf-8')


def inspect_movie_pause(session, reference, *, step=False, save_input=False, save_preview=False, save_thumbnail=False,
                        save_jpeg=False, finish_save=False):
    """Pause with the normal page key and match the player's position to actual LCD pixels."""
    import av

    def call(address, *args):
        result = session.input(address, list(args), seconds=45)
        return int(result['registers']['r0'], 16)

    if call(0x1046109a) != 0xc183f494 or call(0x103ce96e, 0x25b):
        raise ValueError('The Play key did not open the playing movie page')
    sent = False
    for _ in range(24):
        page = call(0x1046109a)
        if page == 0xc183f85c and sent:
            break
        # Use the same availability predicate as the playing page's Down key.
        if not sent and page == 0xc183f830 and call(0x1040c796, page):
            if call(0x103ce96e, 0x254) == 0:
                sent = True
                continue
        session.run_for(.025)
    else:
        raise ValueError('The player did not accept Pause and enter the paused movie page')
    # Let the native player finish presenting the picture selected by the key.
    observations = []
    previous = None
    with av.open(str(reference)) as movie:
        frames = enumerate(movie.decode(video=0), 1)
        # As in compare_pictures(), Nikon playback starts on its first IDR.
        # Some reference movies contain leading B pictures before that image.
        first = next(((index, picture) for index, picture in frames if picture.key_frame), None)
        if first is None:
            raise ValueError('The reference movie has no random-access picture')
        first_index, picture = first
        expected = [None, hashlib.sha256(movie_lcd_samples(scaled_movie_pixels(picture))).digest()]
        for attempt in range(24):
            session.run_for(.12)
            ordinal = call(0x104e6ae0)
            if call(0x1046109a) != 0xc183f85c:
                raise ValueError('The paused movie page closed while checking the held frame')
            while len(expected) <= ordinal:
                decoded = next(frames, None)
                if decoded is None:
                    raise ValueError(f'Paused position {ordinal} exceeds the reference movie')
                samples = movie_lcd_samples(scaled_movie_pixels(decoded[1]))
                expected.append(hashlib.sha256(samples).digest())
            path = session.frame(f'movie-pause-{attempt:02d}')
            matches = ordinal > 0 and expected[ordinal] == hashlib.sha256(screen_movie_samples(path)).digest()
            observations.append(dict(frame=ordinal, screenshot=path.name, matched=matches))
            if matches and previous == ordinal:
                break
            previous = ordinal if matches else None
        else:
            raise ValueError(f'The paused LCD did not hold the reported reference frame: {observations}')
        if step or save_input:
            decoded = next(frames, None) if len(expected) <= ordinal + 1 else None
            if decoded is not None:
                expected.append(hashlib.sha256(movie_lcd_samples(scaled_movie_pixels(decoded[1]))).digest())
            if len(expected) <= ordinal + 1 or expected[ordinal] == expected[ordinal + 1]:
                raise ValueError('The step test requires a visually distinct next frame')
            moves = []
            keys = [('right', 0x256, ordinal + 1)]
            if step:
                keys.append(('left', 0x255, ordinal))
            for direction, key, target in keys:
                if direction == 'right':
                    # Poll memory while the guest finishes presenting the paused
                    # frame. Calling page functions in a tight loop can interrupt
                    # the same firmware tasks that release these busy flags.
                    for _ in range(60):
                        current, last = struct.unpack('<2I', session.remote.memory(0xc206a6b4, 8))
                        worker = int.from_bytes(session.remote.memory(0xc1821afc, 4), 'little')
                        page_busy = session.remote.memory(0xc183e818, 1)[0]
                        if current < last and not worker and not page_busy:
                            break
                        session.run_for(.08)
                    else:
                        raise ValueError(f'Right stayed unavailable: position={current}/{last}, '
                                         f'worker={worker:#x}, page_busy={page_busy:#x}')
                    if call(0x1046109a) != 0xc183f85c or call(0x104e6ae0) != target - 1:
                        raise ValueError('The paused position changed while waiting for the Right key')
                if call(0x103ce96e, key):
                    raise ValueError(f'The paused movie page declined the {direction} key')
                for attempt in range(24):
                    session.run_for(.12)
                    position = call(0x104e6ae0)
                    if call(0x1046109a) != 0xc183f85c:
                        raise ValueError(f'The {direction} key left the paused movie page')
                    image = session.frame(f'movie-step-{direction}-{attempt:02d}')
                    if position == target and hashlib.sha256(screen_movie_samples(image)).digest() == expected[target]:
                        break
                else:
                    raise ValueError(f'The {direction} key did not display reference frame {first_index + target - 1}')
                moves.append(dict(key=direction, player_frame=target, reference_frame=first_index + target - 1,
                                  screenshot=image.name))
                (session.out / 'movie-step.json').write_text(json.dumps(dict(start=ordinal, moves=moves),
                                                                        indent=2), encoding='utf-8')
    report = dict(playing_page='0xc183f830', paused_page='0xc183f85c', player_frame=ordinal,
                  reference_frame=first_index + ordinal - 1, observations=observations)
    (session.out / 'movie-pause.json').write_text(json.dumps(report, indent=2), encoding='utf-8')
    if save_input:
        inspect_save_input(session, reference, first_index + target - 1, check_preview=save_preview,
                           check_thumbnail=save_thumbnail, check_jpeg=save_jpeg, finish_save=finish_save)


def inspect_avc_input(session, reference, *, check_output=False, check_ready=False, check_batch=False,
                      check_scale=False, check_screen=False, check_clock=False, check_fill=False,
                      check_audio=None, check_advance=False, check_codec_boot=False, check_pcm=False,
                      check_pause=False, check_step=False, check_save_input=False, check_save_preview=False,
                      check_save_thumbnail=False, check_save_jpeg=False, finish_save=False):
    if check_pause:
        return inspect_movie_pause(session, reference, step=check_step, save_input=check_save_input,
                                   save_preview=check_save_preview, save_thumbnail=check_save_thumbnail,
                                   save_jpeg=check_save_jpeg, finish_save=finish_save)
    if check_codec_boot:
        signature = session.remote.memory(0x80180000, 4)
        flags = int.from_bytes(session.remote.memory(0xc18091ec, 4), 'little')
        event = b'Z30_MOVIE_CODEC boot local=04294000 bytes=16384 mailbox=80180000'
        with (session.out / 'devices.log').open('rb') as log:
            started = any(line.rstrip() == event for line in log)
        if not started or signature != b'SSSS' or flags & 0x80000007 != 0x80000007:
            raise ValueError(f'Firmware did not accept audio processor startup: {signature.hex()}, {flags:#x}')
        report = dict(signature=signature.hex(), firmware_flags=hex(flags), local_program_bytes=16384)
        (session.out / 'movie-codec-boot.json').write_text(json.dumps(report, indent=2), encoding='utf-8')
    if check_fill:
        check_movie_buffer_fill(session)
    log = session.out / 'devices.log'
    offset = log.stat().st_size
    notifications = []
    batch = PlayerBatch()
    frames = None
    clock_points = MOVIE_CLOCK_POINTS if check_clock else ()
    clock_events = []
    pcm_groups = []
    pcm_done = 0x104aab9c

    def picture_event(remote, registers):
        nonlocal frames
        pc = int(registers['r15'], 16)
        if check_pcm and pc == pcm_done:
            if len(pcm_groups) < 2:
                address, size = (int(registers[r], 16) for r in ('r1', 'r2'))
                if not 0 < size <= 24 * 4096 or size % 4096:
                    raise ValueError(f'Unexpected size for a completed audio group: {size}')
                pcm_groups.append((address, remote.memory(address, size)))
            return {}
        if pc in clock_points:
            clock_events.append((pc, int(registers['r0'], 16)))
            return {}
        if pc != 0x1055ec20:
            batch.observe(remote, registers)
            if batch.complete and frames is None:
                # Playback can register and overwrite these slots again before
                # the Play button handler returns. Read them while stopped here.
                frames = read_first_transfer(session, reference, offset, check_output)
            return {}
        event = int(registers['r1'], 16)
        kind, size, luma, chroma = struct.unpack('<4I', remote.memory(event, 16))
        if kind & 255 == 2:
            notifications.append(dict(size=size, luma=hex(luma), chroma=hex(chroma)))
        return {}

    def next_event():
        session.run_to(0x1055ec20, seconds=5)
        picture_event(session.remote, session.remote.registers())
        session.run_to(0x1055ec28, seconds=5)

    points = ((0x1055ec20,) if check_ready else ()) + ((batch.store, batch.stored, batch.finished) if check_batch else ())
    points += clock_points
    if check_pcm:
        points += (pcm_done,)
    observation = dict(observe=points, capture=picture_event) if points else {}

    def next_batch():
        other_points = tuple(point for point in points if point != batch.finished)
        session.run_to(batch.finished, seconds=15, observe=other_points, capture=picture_event)
        picture_event(session.remote, session.remote.registers())

    try:
        # A batch observation reads up to 13 complete 1080p surfaces through
        # the debugger while the guest is stopped. Allow for that host time.
        session.input(0x103ce96e, [0x25b], seconds=120 if check_batch else 45, **observation)
    except RuntimeError:
        # The stock playback call can still be waiting for decoded output.
        # Only inspect that stopped call if playback actually submitted data.
        if not session.audit or session.audit[-1].get('completed') is not False:
            raise
    for attempt in range(31):
        if check_batch:
            if batch.complete:
                break
            next_batch()
        else:
            frames = read_first_transfer(session, reference, offset, check_output)
            if frames is not None:
                break
            if attempt < 30:
                if check_ready:
                    next_event()
                else:
                    session.run_for(.5)
    if frames is None:
        raise ValueError('The player did not transfer compressed pictures into the configured AVC ring')
    if check_batch:
        result = batch.verify(frames)
        (session.out / 'avc-player-batch.json').write_text(json.dumps(result, indent=2), encoding='utf-8')
        if check_scale:
            if check_clock and not any(pc == clock_points[-1] for pc, _ in clock_events):
                session.run_to(clock_points[-1], seconds=30, observe=clock_points[:-1], capture=picture_event)
                picture_event(session.remote, session.remote.registers())
            scale, pixels = inspect_movie_scale(session, reference, offset, result)
            if check_screen:
                inspect_movie_lcd(session, offset, scale, pixels)
            if check_clock:
                report = movie_clock_report(clock_events)
                (session.out / 'movie-clock.json').write_text(json.dumps(report, indent=2), encoding='utf-8')
                if check_audio:
                    inspect_movie_audio_input(session, reference, offset, check_audio)
            if check_pcm:
                while len(pcm_groups) < 2:
                    session.run_to(pcm_done, seconds=30)
                    picture_event(session.remote, session.remote.registers())
                verify_movie_audio_groups(session, reference, pcm_groups)
            if check_advance:
                inspect_movie_advance(session, reference, offset)
    if check_ready:
        verify_picture_events(frames, notifications, next_event)
        (session.out / 'avc-ready.json').write_text(json.dumps(notifications, indent=2), encoding='utf-8')
