"""Check the first decoded pictures in C1.20's H.264 playback input ring."""
import hashlib
import json
import re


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


def inspect_avc_input(session, reference, *, check_output=False):
    log = session.out / 'devices.log'
    offset = log.stat().st_size
    try:
        session.input(0x103ce96e, [0x25b], seconds=45)
    except RuntimeError:
        # The stock playback call can still be waiting for decoded output.
        # Only inspect that stopped call if playback actually submitted data.
        if not session.audit or session.audit[-1].get('completed') is not False:
            raise
    with log.open('rb') as events:
        events.seek(offset)
        base = capacity = None
        for attempt in range(31):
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
                if check_output:
                    inspect_picture_buffers(session, reference, offset, data)
                return
            if attempt < 30:
                session.run_for(.5)
    raise ValueError('The player did not transfer compressed pictures into the configured AVC ring')
