"""Run the built Live worker with one synthetic camera and export its selected cover."""
import argparse
from array import array
from fractions import Fraction
import io
import json
import math
from pathlib import Path, PureWindowsPath
import struct
import subprocess
import sys
import tempfile

import av
from PIL import Image, ImageDraw, ImageFont, TiffImagePlugin, TiffTags

from live_photo_export import match_camera_cover, read_clip
from live_media_checks import check_android, media_fingerprint, verify_pair
from native_live_export import export_huawei
from native_live_playback import CardItem, PlaybackCard
from native_runtime import Context, read_live_image
from z30_extensions import live_preferences
from z30_extensions.live_photo_layout import box, children, one, words
from z30_extensions.platform.z30_120 import StockImage

FPS = 30
RATE = 48000
FRAME_SIZES = {'360p': (640, 360), '1080p': (1920, 1080), '2160p': (3840, 2160)}


def camera_jpeg(image):
    """Encode a synthetic camera frame and its own embedded playback thumbnail."""
    full = io.BytesIO()
    # The Z30 playback driver configures its output planes for a 4:2:2 preview.
    image.save(full, format='JPEG', quality=95, subsampling='4:2:2')
    preview = io.BytesIO()
    with Image.open(full) as thumbnail:
        thumbnail.thumbnail((160, 120))
        thumbnail.save(preview, format='JPEG', quality=85)
    thumbnail_bytes = preview.getvalue()
    primary = TiffImagePlugin.ImageFileDirectory_v2()
    primary[271], primary[272] = 'NIKON CORPORATION', 'NIKON Z 30'
    primary[305], primary[306] = 'Ver.01.20', '2026:01:01 00:00:00'
    primary[274], primary[34665] = 1, 0  # orientation, Exif directory offset
    primary[34665] = 8 + len(primary.tobytes())
    details = TiffImagePlugin.ImageFileDirectory_v2(group=34665)
    for tag, value in ((0x9000, b'0232'), (0x9101, bytes([1,2,3,0])), (0xa000, b'0100')):
        details[tag] = value
        details.tagtype[tag] = TiffTags.UNDEFINED
    details[0xa001] = 1  # sRGB
    for tag, size in ((0xa002, image.width), (0xa003, image.height)):
        details[tag] = size
        details.tagtype[tag] = TiffTags.LONG
    fields = details.tobytes()
    thumb_offset = primary[34665] + len(fields)
    thumb_dir = TiffImagePlugin.ImageFileDirectory_v2()
    thumb_dir[259], thumb_dir[513], thumb_dir[514] = 6, 0, len(thumbnail_bytes)
    thumb_dir[513] = thumb_offset + len(thumb_dir.tobytes())
    root = bytearray(primary.tobytes(offset=8))
    struct.pack_into('<I', root, 2 + 12 * len(primary), thumb_offset)
    directories = root + fields + thumb_dir.tobytes()
    exif = b'Exif\0\0II' + struct.pack('<HI', 42, 8) + directories + thumbnail_bytes
    data = full.getvalue()
    # In the stock playback test only the word-aligned header length
    # preserved every byte through EOI. Padding follows the thumbnail,
    # outside its recorded length, and leaves the main scan intact.
    tables = 2
    while data[tables] == 0xff and 0xe0 <= data[tables + 1] <= 0xef:
        tables += 2 + int.from_bytes(data[tables + 2:tables + 4], 'big')
    if data[tables:tables + 2] != b'\xff\xdb':
        raise ValueError('Expected coding tables after the JPEG application segments')
    exif += bytes(-(tables - 2 + 4 + len(exif)) % 4)
    # Reserve the same writable XMP packet space as the stock camera JPEG.
    packet = (b'http://ns.adobe.com/xap/1.0/\0'
              b'<?xpacket begin="\xef\xbb\xbf" id="W5M0MpCehiHzreSzNTczkc9d"?>'
              b'<x:xmpmeta xmlns:x="adobe:ns:meta/"><rdf:RDF '
              b'xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#">'
              b'<rdf:Description rdf:about=""/></rdf:RDF></x:xmpmeta>')
    end = b'<?xpacket end="w"?>'
    xmp = packet.ljust(33792 - 4 - len(end)) + end
    return (data[:2] + b'\xff\xe1' + struct.pack('>H', len(exif) + 2) + exif
            + b'\xff\xe1' + struct.pack('>H', len(xmp) + 2) + xmp + data[2:])


def read_live_build(path, stock):
    from build_live_capture_trial import verify_format_menu
    image, report = read_live_image(path)
    if report['features']['live_capture_trial'].get('red_button'):
        raise ValueError('Use tools/verify_live_button_worker.py for a photo-mode red-button image')
    # A normal build contains no simulated menu records. Obtain them by
    # executing the image's settings handlers on a modeled card.
    if 'offline_format_preferences' not in report:
        report['offline_format_preferences'] = verify_format_menu(stock,image,report)
    return image, report


def camera_movie_chunks(path, header, file_type):
    """Group encoded samples into contiguous chunks and index their new positions."""
    payload = bytearray()
    tables = {}
    # The C1.20 decoder reads a group of pictures on its first transfer.
    # Keep both the original decode order and the sample timing tables.
    for handler, stream_type, per_chunk in ((b'vide', 'video', 15), (b'soun', 'audio', 24)):
        offsets, runs = [], []
        with av.open(str(path)) as movie:
            stream = next(s for s in movie.streams if s.type == stream_type)
            count = 0
            for packet in movie.demux(stream):
                if not packet.size:
                    continue
                if count % per_chunk == 0:
                    offsets.append(len(payload))
                payload.extend(bytes(packet))
                count += 1
        if not count:
            raise ValueError(f'Empty virtual camera {stream_type} track')
        runs.append((1, min(per_chunk, count), 1))
        if count > per_chunk and count % per_chunk:
            runs.append((len(offsets), count % per_chunk, 1))
        tables[handler] = offsets, runs

    def rebuild(data, handler, base):
        parts = []
        for kind, value in children(data):
            if kind == b'trak':
                track_type = one(one(value, b'mdia'), b'hdlr')[8:12]
                value = rebuild(value, track_type, base)
            elif kind in (b'mdia', b'minf', b'stbl'):
                value = rebuild(value, handler, base)
            elif kind == b'stsc':
                _, runs = tables[handler]
                value = words(0, len(runs)) + b''.join(words(*run) for run in runs)
            elif kind in (b'stco', b'co64'):
                offsets, _ = tables[handler]
                kind = b'co64'
                value = words(0, len(offsets)) + b''.join(struct.pack('>Q', base + n) for n in offsets)
            parts.append(box(kind, value))
        return b''.join(parts)

    base = len(file_type) + len(rebuild(header, None, 0)) + 16  # moov and mdat headers
    return file_type + box(b'moov', rebuild(header, None, base)) + box(b'mdat', payload)


def add_camera_movie_preview(path):
    """Add the Z30 playback metadata to a movie closed by the virtual sensor."""
    with av.open(str(path)) as movie:
        video = movie.streams.video[0]
        rate, frames = video.average_rate, video.frames
        audio = movie.streams.audio[0]
        channels, sample_rate = len(audio.layout.channels), audio.rate
        frame = next(movie.decode(video=0)).to_image()

    def preview(size):
        image = frame.copy()
        image.thumbnail(size, Image.Resampling.LANCZOS)
        stream = io.BytesIO()
        image.save(stream, format='JPEG', quality=92, subsampling='4:2:2')
        jpeg = stream.getvalue()
        # The Nikon preview starts with JPEG coding tables after SOI.
        if jpeg[2:4] != b'\xff\xe0':
            raise ValueError('Expected a JFIF header on the simulated preview')
        return image.size, jpeg[:2] + jpeg[4 + int.from_bytes(jpeg[4:6], 'big'):]

    tags = bytearray()
    # The player checks the model-qualified software string when opening
    # a movie. The factory recorder reserves 32 bytes for this ASCII tag.
    software = b'NIKON Z 30 Ver.01.20'.ljust(32, b'\0')
    for tag, value in enumerate((b'NIKON CORPORATION\0', b'NIKON Z 30\0', software), 1):
        tags.extend(struct.pack('>IHH', tag, 2, len(value)) + value)
    def add_field(tag, kind, count, encoding, *values):
        tags.extend(struct.pack('>IHH' + encoding, tag, kind, count, *values))

    thumb_size, thumb = preview((160, 90))
    preview_size, large = preview((640, 360))
    for tag, count in ((0x13, frames), (0x14, 0), (0x15, 0)):
        add_field(tag, 4, 2, 'II', count, 0)
    for tag in (0x16, 0x17):
        add_field(tag, 5, 1, 'II', rate.numerator, rate.denominator)
    for tag, value in ((0x18, 1), (0x21, 2), (0x22, frame.width), (0x23, frame.height),
                       (0x24, 1), (0x31, 2), (0x32, channels), (0x33, 16), (0x34, sample_rate)):
        add_field(tag, 3, 1, 'H', value)
    add_field(0x101, 3, 4, '4H', *thumb_size, *preview_size)
    add_field(0x102, 3, 8, '8H', *preview_size, 0, 0, 0, 0, 0, 0)
    directory = (box(b'NCHD', b'Nikon\0\x02\0\0\0') + box(b'NCTG', tags)
                 + box(b'NCTH', thumb) + box(b'NCVW', large)
                 + box(b'NCM1', large) + box(b'NCM2', b'') + box(b'NCDB', b''))
    atoms = list(children(path.read_bytes()))
    if [kind for kind, _ in atoms] != [b'ftyp', b'free', b'mdat', b'moov']:
        raise ValueError('Expected the virtual recorder to write the movie header after its samples')
    header = atoms[-1][1]
    file_type = box(b'ftyp', b'mp42\0\0\0\x01mp42avc1niko')
    header = b''.join(box(k, v) for k, v in children(header) if k != b'udta')
    header += box(b'udta', box(b'NCDT', directory))
    path.write_bytes(camera_movie_chunks(path, header, file_type))


class VirtualCamera:
    """Only this modeled media service fabricates sensor, shutter and audio data."""
    def __init__(self, directory, press_ms=500, fps=FPS, frame_size=FRAME_SIZES['360p']):
        self.directory = directory
        self.movie = directory / 'DSC_0001.MP4'
        self.photo = directory / 'DSC_0002.JPG'
        self.container = None
        self.elapsed_ms = 0
        self.frames = 0
        self.shutter_frame = None
        self.press_ms = press_ms
        self.fps = Fraction(fps)
        self.frame_size = frame_size
        self.pending_photo = False
        self.events = []

    def scene(self, index):
        image = Image.new('RGB', (640, 360), '#172b39')
        pen = ImageDraw.Draw(image)
        # A moving chart gives each frame identifiable content for cover matching.
        for n in range(-2, 13):
            x = n * 76 + (index * 9) % 76
            pen.polygon([(x,94), (x+35,94), (x-20,283), (x-55,283)], fill='#32777d')
        x = 48 + (index * 8) % 540
        y = 178 + round(38 * math.sin(index/9))
        pen.ellipse((x-27,y-27,x+27,y+27), fill='#f6a959')
        pen.text((22,16), 'Z30  /  SIMULATED CAPTURE', font=ImageFont.load_default(size=24), fill='white')
        pen.text((22,53), f'SYNTHETIC SENSOR     {float(self.fps):g} FPS', font=ImageFont.load_default(size=16), fill='#abd8ce')
        pen.text((22,300), f'FRAME {index:03d}     {float(index/self.fps):.3f} s', font=ImageFont.load_default(size=28), fill='white')
        if image.size != self.frame_size:
            return image.resize(self.frame_size, Image.Resampling.BILINEAR)
        return image

    def command(self, request):
        if request == 4 and self.container is None and not self.events:
            self.container = av.open(str(self.movie), 'w')
            self.video = self.container.add_stream('libx264', rate=self.fps)
            self.video.width, self.video.height = self.frame_size
            self.video.pix_fmt = 'yuv420p'
            # Each Z30 sample starts with an access-unit delimiter followed by
            # one picture slice. The virtual encoder also emits a build-info SEI.
            self.video.options = {'x264-params': 'aud=1:slices=1:bframes=2:b-pyramid=none'}
            self.video.codec_context.thread_count = 1
            self.picture_units = av.bitstream.BitStreamFilterContext('filter_units=remove_types=6', 'h264')
            self.audio = self.container.add_stream('aac', rate=RATE)
            self.audio.layout = 'stereo'
            self.audio.bit_rate = 256000
            self.events.append(dict(event='start', time_ms=0))
        elif request == 5 and self.container is not None:
            self.write_video(None)
            for packet in self.audio.encode():
                self.container.mux(packet)
            self.container.close()
            self.container = None
            add_camera_movie_preview(self.movie)
            self.events.append(dict(event='stop', time_ms=self.elapsed_ms))
        else:
            raise ValueError(f'Unexpected recording request {request}')

    def write_video(self, frame):
        for packet in self.video.encode(frame):
            for picture in self.picture_units.filter(packet):
                picture.stream = self.video
                self.container.mux(picture)

    def advance(self, milliseconds):
        if self.container is None:
            return
        first_sample = self.elapsed_ms * RATE // 1000
        self.elapsed_ms += milliseconds
        while self.frames * 1000 < self.elapsed_ms * self.fps:
            exposure = self.scene(self.frames)
            if self.pending_photo:
                self.photo.write_bytes(camera_jpeg(exposure))
                self.pending_photo = False
                self.shutter_frame = self.frames
                self.events.append(dict(event='photo exposure',frame=self.frames,time_ms=float(self.frames*1000/self.fps)))
            frame = av.VideoFrame.from_image(exposure)
            frame.pts, frame.time_base = self.frames, 1/self.fps
            self.write_video(frame)
            self.frames += 1
        count = self.elapsed_ms * RATE // 1000 - first_sample
        # Distinct left and right tones expose a lost or swapped channel on export.
        wave = array('h')
        for i in range(first_sample, first_sample + count):
            phase = 2 * math.pi * i / RATE
            wave.extend((round(1600 * math.sin(330 * phase)), round(1600 * math.sin(550 * phase))))
        audio = av.AudioFrame(format='s16', layout='stereo', samples=count)
        audio.sample_rate, audio.time_base, audio.pts = RATE, Fraction(1,RATE), first_sample
        audio.planes[0].update(wave.tobytes())
        for packet in self.audio.encode(audio):
            self.container.mux(packet)

    def shutter(self):
        if self.container is None or self.shutter_frame is not None or self.pending_photo:
            raise ValueError('Expected one shutter press during recording')
        self.pending_photo = True
        self.events.append(dict(event='shutter', time_ms=self.elapsed_ms))


def simulate(stock, image, report, output, cover_index, previous_cover_index=None, layout="huawei", early_close=False, shutter_only=False, press_ms=500, fps=FPS, settings_record=None, frame_size=FRAME_SIZES['360p']):
    from build_live_capture_trial import verify_worker
    from native_live_frame_save import FrameSave
    camera = VirtualCamera(output, press_ms, fps, frame_size)
    live = report['features']['live_capture_trial']
    restored_settings = settings_record is not None
    output_format = 'both'
    if settings_record is not None:
        output_format, layout = live_preferences.decode(settings_record)
        if 'shutter_position_source' not in live:
            raise ValueError('Menu-driven simulation requires a build with native shutter and playback export')
    want_android = output_format != 'iphone'
    want_iphone = output_format != 'android'
    if layout == 'google' and 'google_writer' not in live:
        raise ValueError('Build has no native Google Motion Photo writer')
    if settings_record is not None:
        from verify_sound_settings import Fixture
        shared_guest = Fixture(stock,image,report,{'A:\\'+live_preferences.FILENAME:settings_record},initialize=False)
    else:
        shared_guest = Context(stock, image) if 'take_record_offset' in live else None
    indexed = 'huawei_playback_export' in report['features']['live_capture_trial']
    if previous_cover_index is not None and 'captured_huawei_export' not in live.get('frame_save', {}):
        raise ValueError('Reselecting a cover requires a build that remembers the recorded movie')
    cover = output / 'DSC_0003.JPG'
    if indexed:
        movie_item = CardItem(107, 'NIKON', 379, 'VID_', 6)
        camera.movie_item = movie_item
        photo_item = CardItem(107, 'NIKON', 380, 'DSC_', 0)
        camera.photo_item = photo_item
        cover_item = CardItem(108, 'NIKON', 12, 'DSC_', 0)
        def card_file(item):
            path = output.joinpath(*PureWindowsPath(item.card_path).parts[1:])
            path.parent.mkdir(parents=True, exist_ok=True)
            return path
        camera.movie, camera.photo, cover = map(card_file, (movie_item, photo_item, cover_item))
    early_card = None
    early_storage = None
    if early_close:
        from native_live_auto import CoverCardService
        def write_shutter_during_recording():
            nonlocal early_card, early_storage
            early_card = PlaybackCard(stock, image, report, [(movie_item,io.BytesIO()),
                                     (photo_item,io.BytesIO())],guest=shared_guest)
            early_storage = CoverCardService(early_card, report)
            if early_storage.write_cover(photo_item.card_path,camera.photo.read_bytes()) or early_storage.events:
                raise ValueError('Export ran before the original recording was finalized')
        camera.write_shutter_during_recording = write_shutter_during_recording
    try:
        verify_worker(stock, image, report, media=camera, guest=shared_guest, layout=layout, settings_record=settings_record)
    finally:
        if camera.container is not None:
            camera.container.close()
    times, previews = read_clip(camera.movie)
    if match_camera_cover(camera.photo, previews) != camera.shutter_frame:
        raise ValueError('Shutter JPEG does not match its recorded frame')
    def save_frame(frame_index, path):
        if not 0 <= frame_index < len(times):
            raise ValueError(f'Choose a cover in frames 0..{len(times)-1}')
        with av.open(str(camera.movie)) as container:
            chosen = next(frame for i,frame in enumerate(container.decode(video=0)) if i == frame_index)
            path.write_bytes(camera_jpeg(chosen.to_image()))
        if match_camera_cover(path, previews) != frame_index:
            raise ValueError('Playback cover does not match its selected frame')
    use_decode_request = 'decode_request_site' in live.get('frame_save',{}) and not shutter_only
    if previous_cover_index is not None:
        previous_item = CardItem(108, 'NIKON', 11, 'DSC_', 0)
        previous_path = card_file(previous_item)
        if not use_decode_request:
            save_frame(previous_cover_index, previous_path)
    if shutter_only:
        if previous_cover_index is not None or 'shutter_frame_offset' not in live:
            raise ValueError('Shutter-only capture requires a default-cover build and no playback selection')
        cover_index, cover_item, cover = camera.shutter_frame, photo_item, camera.photo
    elif not use_decode_request:
        save_frame(cover_index, cover)
    settings = output / live_preferences.FILENAME
    if settings_record is None:
        preference = next(case for case in report['offline_format_preferences']
                          if (case['output'],case['layout']) == (output_format,layout))
        settings_record = bytes.fromhex(preference['record'])
    settings.write_bytes(settings_record)
    exported = output / 'Live'
    native_writer = 'huawei_writer' in report['features']['live_capture_trial']
    if live_preferences.decode(settings.read_bytes()) != (output_format, layout):
        raise ValueError('Saved preference differs from the selected output')
    # Older builds send both formats to the host exporter. With the built-in
    # writer only the iPhone pair still needs that exporter.
    format_args = ['--format', 'iphone'] if native_writer else ['--camera-settings', str(settings)]
    apple_result = None
    card_pairs = []
    if 'pair_slots' in live:
        exported.mkdir()
    elif 'live_pair' in live.get('apple_descriptor_writers', {}):
        from native_live_apple import export_pair
        apple_result = export_pair(stock,image,report,cover,camera.movie,exported,times[cover_index],cover_index)
    else:
        subprocess.run([sys.executable, str(Path(__file__).with_name('live_photo_export.py')),
                        str(camera.movie), str(exported), *format_args,
                        '--camera-cover', str(cover)], check=True)
    transfers = None
    opened_paths = None
    frame_job = None
    cover_history = []
    published_paths = []
    storage_service = None
    if native_writer:
        packed = exported/('IMG_Z30_LIVE.jpg' if layout == 'huawei' else 'Z30MP.jpg')
        if indexed:
            with (io.BytesIO() if use_decode_request else cover.open('rb')) as jpeg, camera.movie.open('rb') as video, camera.photo.open('rb') as shutter:
                items = [(movie_item, video), (photo_item, shutter), (cover_item, jpeg)]
                if previous_cover_index is not None:
                    items.append((previous_item, io.BytesIO() if use_decode_request else io.BytesIO(previous_path.read_bytes())))
                if early_card:
                    card = early_card
                    card.add_items(items)
                else:
                    card = PlaybackCard(stock, image, report, items, guest=shared_guest)
                if 'auto_export_offset' in live:
                    from native_live_auto import CoverCardService
                    storage_service = early_storage or CoverCardService(card, report)
                def publish_on_card(selection, take, item, saved_cover):
                    firmware_marked = ('shutter_position_source' in live if item == photo_item
                                       else 'decode_request_site' in live.get('frame_save',{}))
                    if firmware_marked:
                        card.output_fds=(5,6)
                    if early_storage and item == photo_item:
                        name = early_storage.drain()
                    elif storage_service:
                        name = storage_service.write_cover(item.card_path, saved_cover.read_bytes())
                    else:
                        name = card.publish(selection, take)
                    if not name:
                        raise ValueError('Firmware did not publish the selected frame to the simulated card')
                    if want_android and layout == 'google' and not name.endswith('MP.JPG'):
                        raise ValueError('Google export missing MP filename suffix')
                    data = b''
                    if want_android:
                        data = card.outputs[name].getvalue()
                        with output.joinpath(*PureWindowsPath(name).parts[1:]).open('xb') as snapshot:
                            snapshot.write(data)
                        published_paths.append(name)
                    if firmware_marked:
                        renames = [e[2] for e in card.card_events if e[0]=='rename']
                        if len(renames)!=int(want_android)+2*int(want_iphone) or card.files:
                            raise ValueError(f'Unexpected card outputs for {output_format}: {renames}')
                    if want_iphone and 'pair_slots' in live:
                        source = 'shutter' if item == photo_item else 'playback'
                        index = (camera.shutter_frame if source=='shutter' else cover_index
                                 if item==cover_item else previous_cover_index)
                        seq = (report['modeled_video_capture']['shutter']['generation'] if source=='shutter'
                               else selection)
                        generation = report['modeled_video_capture']['take']['generation']
                        original_scratch,card.scratch = card.scratch,storage_service.workspace
                        card.output_fds=(5,6)
                        saved_opens = list(card.opened_paths)
                        card.opened_paths.clear()
                        try:
                            sources = [item.card_path,movie_item.card_path]
                            if firmware_marked:
                                if saved_opens != sources*(1+int(want_android)):
                                    raise ValueError('Native writers opened unexpected source files')
                                saved_opens = sources
                            else:
                                marker = report['features']['shutter_sound']['functions'][source+'_pair_mark']
                                if card.guest.call(int(marker,16),(seq,generation,index)) != 1 or not storage_service.pending:
                                    raise ValueError('Accepted display index did not notify the card task')
                                storage_service.drain()
                                if card.opened_paths!=sources:
                                    raise ValueError('iPhone writer opened different inputs')
                            if card.files:
                                raise ValueError('Firmware did not close and publish the matched iPhone pair')
                            names = [evt[2] for evt in card.card_events if evt[0]=='rename' and (not want_android or evt[2]!=name)]
                            if len(names)!=2 or not names[0].endswith('.MOV') or names[0][:-4]+'.JPG'!=names[1]:
                                raise ValueError('iPhone files did not commit as a matching pair')
                            for path in names:
                                payload = card.outputs[path].getvalue()
                                dest = output.joinpath(*PureWindowsPath(path).parts[1:])
                                with dest.open('xb') as handle:
                                    handle.write(payload)
                                if item==cover_item:
                                    (exported/('Z30'+dest.suffix.lower())).write_bytes(payload)
                            card_pairs.append(dict(source=source,frame=index,files=names,
                                frame_source=(live['shutter_position_source'] if firmware_marked and source=='shutter'
                                              else 'stock playback decode request' if firmware_marked else 'simulation')))
                        finally:
                            card.scratch,card.output_fds=original_scratch,(5,)
                            card.opened_paths[:]=saved_opens
                    return data
                if 'shutter_frame_offset' in live:
                    original = publish_on_card(None, None, photo_item, camera.photo)
                    if want_android:
                        check_android(original,camera.photo.read_bytes(),camera.movie.read_bytes(),layout)
                first_arg, second_arg, entry = cover_item.key, movie_item.key, None
                observation = report['features']['live_capture_trial'].get('frame_save')
                if observation and not shutter_only:
                    player = FrameSave(card.guest, report)
                    if previous_cover_index is not None:
                        first_job = player.save(movie_item.key, previous_item.key, ordinal=previous_cover_index+1,
                            decode_frame=(lambda n:save_frame(n-1,previous_path)) if use_decode_request else None)
                        if first_job['status'] or first_job['record'] != (2, previous_item.key, movie_item.key):
                            raise ValueError('Original cover did not refer to this recording')
                        take_generation = report['modeled_video_capture']['take']['generation']
                        capture_entry = int(observation['captured_huawei_export'], 16)
                        if card.card_entry:
                            original_photo = publish_on_card(2, take_generation, previous_item, previous_path)
                        else:
                            first_output = io.BytesIO()
                            if card.export(2, take_generation, first_output, selection_entry=capture_entry) != 1:
                                raise ValueError('Could not export the original cover before reselection')
                            original_photo = first_output.getvalue()
                        if want_android:
                            check_android(original_photo,previous_path.read_bytes(),camera.movie.read_bytes(),layout)
                        cover_history.append(dict(frame=previous_cover_index, source=previous_item.card_path, generation=2))
                    frame_job = player.save(movie_item.key, cover_item.key, ordinal=cover_index+1,
                                            next_ordinal=1 if cover_index else len(times),
                                            decode_frame=(lambda n:save_frame(n-1,cover)) if use_decode_request else None)
                    version, selected_cover, selected_movie = frame_job['record']
                    if frame_job['status'] or (version, selected_cover, selected_movie) != (2 + 2*len(cover_history), cover_item.key, movie_item.key):
                        raise ValueError('Frame submission did not identify the selected files')
                    if previous_cover_index is not None:
                        stale = io.BytesIO()
                        if card.export(2, take_generation, stale, selection_entry=capture_entry) or card.opened_paths or stale.getvalue():
                            raise ValueError('Previous cover was still eligible after reselection')
                    cover_history.append(dict(frame=cover_index, source=cover_item.card_path, generation=version))
                    if 'captured_huawei_export' in observation:
                        take = report['modeled_video_capture']['take']
                        first_arg, second_arg = version, take['generation']
                        entry = int(observation['captured_huawei_export'], 16)
                    elif 'huawei_export' in observation:
                        first_arg, entry = version, int(observation['huawei_export'], 16)
                    else:
                        first_arg = selected_cover
                with (packed.open('xb') if want_android else io.BytesIO()) as dest:
                    if shutter_only:
                        dest.write(original)
                    elif card.card_entry:
                        dest.write(publish_on_card(first_arg, second_arg, cover_item, cover))
                    elif card.export(first_arg, second_arg, dest, selection_entry=entry) != 1:
                        raise ValueError('Firmware could not export the selected playback entries')
                opened_paths = card.opened_paths
                if opened_paths != [cover_item.card_path, movie_item.card_path]:
                    raise ValueError('Firmware opened a different playback item')
                transfers = card.transfers
        else:
            transfers = export_huawei(stock, image, report, cover, camera.movie, packed)
    else:
        packed = exported/'IMG_Z30_LIVE.jpg'
    if want_android:
        check_android(packed.read_bytes(),cover.read_bytes(),camera.movie.read_bytes(),layout)
    original = media_fingerprint(camera.movie)
    if want_iphone:
        if original != media_fingerprint(exported/'Z30.mov'):
            raise ValueError('iPhone export changed decoded video or audio')
        identifier = verify_pair(exported/'Z30.jpg',exported/'Z30.mov',times[cover_index])
    if card_pairs:
        for pair in card_pairs:
            motion,photo = (output.joinpath(*PureWindowsPath(path).parts[1:]) for path in pair['files'])
            frame = pair['frame']
            pair['identifier'] = verify_pair(photo,motion,times[frame])
            if match_camera_cover(photo,previews)!=frame or original!=media_fingerprint(motion):
                raise ValueError('A published iPhone pair lost its selected picture or its full recording')
        apple_result=dict(identifier=identifier,marker_us=round(times[cover_index]*1000000),
                          frame_index_source=card_pairs[-1]['frame_source'],
                          marker_source='camera ARM over original movie timing tables',
                          file_writer='camera ARM card service',published_pairs=card_pairs)
    expected_files = ({packed} if want_android else set()) | ({exported/'Z30.jpg',exported/'Z30.mov'} if want_iphone else set())
    if 'pair_slots' in live and set(exported.iterdir()) != expected_files:
        raise ValueError('Final export contains a different set of formats from the menu selection')
    for path in (p for p in expected_files if p.suffix.lower()=='.jpg'):
        with Image.open(path) as photo:
            if photo.size != camera.frame_size:
                raise ValueError(f'{path.name} has dimensions {photo.size}, expected {camera.frame_size}')
        if match_camera_cover(path, previews) != cover_index:
            raise ValueError(f'Incorrect exported cover in {path.name}')
    result = dict(image_sha256=report['sha256'], synthetic_media=True, shutter_closed_before_stop=early_close,
                  fps=float(camera.fps), frame_rate=str(camera.fps), frame_size=camera.frame_size, events=camera.events,
                  cover_frame=cover_index, cover_seconds=float(times[cover_index]), fingerprint=original,
                  native_control=report['modeled_video_capture'], output_format=output_format, android_layout=layout,
                  restored_card_preferences=restored_settings, native_android_transfers=transfers if want_android else None,
                  apple_export=apple_result, playback_sources=opened_paths, playback_frame_job=frame_job, cover_history=cover_history,
                  published_card_photos=published_paths,
                  storage_task_events=storage_service.events if storage_service else [],
                  cover_file_requests=storage_service.source_requests if storage_service else [],
                  camera_verified=False)
    (output/'capture.json').write_text(json.dumps(result,indent=2), encoding='utf-8')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--stock-eg', type=Path, required=True)
    parser.add_argument('--build', type=Path, required=True, help='CLI firmware image or offline build directory')
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--shutter-only', action='store_true', help='Use the original shutter JPEG without opening playback')
    parser.add_argument('--close-before-stop', action='store_true', help='Write the shutter JPEG while the movie is still recording')
    parser.add_argument('--layout', choices=('huawei','google'), default='huawei')
    parser.add_argument('--camera-settings',type=Path,help='Use this card record from the Live menu for capture and export')
    parser.add_argument('--cover-frame', type=int, default=39)
    parser.add_argument('--resolution', choices=FRAME_SIZES, default='360p', help='Video and JPEG dimensions of the synthetic sensor')
    parser.add_argument('--fps', choices=('24','25','30','50','60','24000/1001','30000/1001','60000/1001'), default='30')
    parser.add_argument('--press-ms',type=int,default=500,help='Full-press time on the simulated 20 ms input schedule')
    parser.add_argument('--previous-cover-frame', type=int, help='Export this frame first, then replace the cover on the same take')
    args = parser.parse_args()
    if not 20 <= args.press_ms <= 9980 or args.press_ms % 20:
        parser.error('--press-ms must be a multiple of 20 from 20 to 9980')
    stock = StockImage(args.stock_eg.read_bytes()).data
    try:
        image,report = read_live_build(args.build,stock)
    except (OSError,ValueError) as error:
        parser.error(str(error))
    if args.output.exists():
        parser.error('Choose a new output directory')
    args.output.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=args.output.parent) as temp:
        stage = Path(temp)/'capture'
        stage.mkdir()
        record = args.camera_settings.read_bytes() if args.camera_settings else None
        simulate(stock, image, report, stage, args.cover_frame, args.previous_cover_frame, args.layout,
                 args.close_before_stop, args.shutter_only, args.press_ms, args.fps, record, FRAME_SIZES[args.resolution])
        stage.rename(args.output)
    print(f'Synthetic capture verified: {args.output}')


if __name__ == '__main__':
    main()
