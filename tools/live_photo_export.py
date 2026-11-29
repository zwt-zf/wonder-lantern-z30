"""Preview a short Z30 MP4 and export its selected cover without trimming the clip."""
import argparse
import io
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

import av
from PIL import Image, ImageChops, ImageOps, ImageStat
from z30_extensions import live_preferences

# The trial can wait roughly ten seconds for the full press and keep a tail.
# Bound preview memory while covering a twelve-second clip at 120 fps.
MAX_CLIP_SECONDS = 12
MAX_CLIP_FRAMES = 1440

def read_clip(path):
    times = []
    previews = []
    with av.open(str(path)) as media:
        if 'mp4' not in media.format.name.split(',') or len(media.streams.video) != 1:
            raise ValueError('Choose an MP4 containing one video track.')
        track = media.streams.video[0]
        if track.codec_context.name != 'h264':
            raise ValueError('This prototype expects Z30 H.264 video.')
        if any(s.type not in ('audio', 'video') for s in media.streams):
            raise ValueError('Only original video and audio tracks are supported.')
        if len(media.streams.audio) > 1 or any(s.codec_context.name != 'aac' for s in media.streams.audio):
            raise ValueError('Use MP4 with AAC audio or no audio.')
        for frame in media.decode(track):
            if frame.pts is None:
                raise ValueError('Missing frame timestamp.')
            t = frame.pts * frame.time_base
            if (not times and t != 0) or (times and t <= times[-1]):
                raise ValueError('Expected a zero-based, increasing video timeline.')
            if len(times) >= MAX_CLIP_FRAMES or t >= MAX_CLIP_SECONDS:
                raise ValueError(f'Choose a clip up to {MAX_CLIP_SECONDS} seconds and {MAX_CLIP_FRAMES} frames.')
            times.append(t)
            img = frame.reformat(width=160, height=max(1, round(160*frame.height/frame.width)), format='rgb24').to_image()
            previews.append(img.rotate(frame.rotation, expand=True))
    if not times:
        raise ValueError('Empty clip.')
    return times, previews


def choose(times, previews):
    import tkinter as tk
    from PIL import ImageTk
    window = tk.Tk()
    window.title('实况照片 · 选择封面')
    display = tk.Label(window)
    display.pack()
    status = tk.StringVar()
    choice = []
    index = tk.IntVar(value=len(times)//2)

    def show(*_):
        i = index.get()
        photo = ImageTk.PhotoImage(previews[i].resize(tuple(2*x for x in previews[i].size)))
        display.configure(image=photo)
        display.image = photo
        status.set(f'第 {i+1} / {len(times)} 帧   {float(times[i]):.3f} 秒')

    tk.Scale(window, from_=0, to=len(times)-1, variable=index, orient='horizontal', length=360,
             showvalue=False, command=show).pack()
    tk.Label(window, textvariable=status).pack()

    def confirm():
        choice.append(index.get())
        window.destroy()

    tk.Button(window, text='使用这一帧作为封面', command=confirm).pack()
    show()
    window.mainloop()
    return choice[0] if choice else None


def match_camera_cover(path, previews):
    # Compare the displayed orientation at thumbnail resolution. Repeated or
    # near-identical frames need an explicit choice to avoid a false timestamp.
    with Image.open(path) as image:
        target = ImageOps.exif_transpose(image).convert('RGB')
        if abs(target.width / target.height - previews[0].width / previews[0].height) > 0.03:
            raise ValueError('Cover orientation or aspect differs from the video.')
        target = target.resize(previews[0].size, Image.Resampling.BILINEAR)
    scores = []
    for index, preview in enumerate(previews):
        diff = ImageChops.difference(target, preview)
        scores.append((sum(ImageStat.Stat(diff).mean) / 3, index))
    scores.sort()
    if scores[0][0] > 8 or (len(scores) > 1 and scores[1][0] - scores[0][0] < 1):
        raise ValueError('No unique cover match. Use visual selection or --frame.')
    return scores[0][1]


def cover_at(path, timestamp):
    with av.open(str(path)) as media:
        for frame in media.decode(video=0):
            if frame.pts * frame.time_base == timestamp:
                out = io.BytesIO()
                frame.to_image().rotate(frame.rotation, expand=True).convert('RGB').save(out, 'JPEG', quality=95)
                return out.getvalue()
    raise ValueError('Selected frame is unavailable.')


def android(out, cover, source, timestamp):
    length = source.stat().st_size
    packet = f"""<x:xmpmeta xmlns:x="adobe:ns:meta/"><rdf:RDF xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#">
<rdf:Description rdf:about="" xmlns:Camera="http://ns.google.com/photos/1.0/camera/"
 xmlns:Container="http://ns.google.com/photos/1.0/container/" xmlns:Item="http://ns.google.com/photos/1.0/container/item/"
 Camera:MotionPhoto="1" Camera:MotionPhotoVersion="1" Camera:MotionPhotoPresentationTimestampUs="{round(timestamp*1000000)}">
<Container:Directory><rdf:Seq>
<rdf:li rdf:parseType="Resource"><Container:Item Item:Semantic="Primary" Item:Mime="image/jpeg"/></rdf:li>
<rdf:li rdf:parseType="Resource"><Container:Item Item:Semantic="MotionPhoto" Item:Mime="video/mp4" Item:Length="{length}"/></rdf:li>
</rdf:Seq></Container:Directory></rdf:Description></rdf:RDF></x:xmpmeta>"""
    segment = b'http://ns.adobe.com/xap/1.0/\0' + packet.encode()
    with out.open('xb') as dest, source.open('rb') as video:
        dest.write(cover[:2] + b'\xff\xe1' + (len(segment)+2).to_bytes(2, 'big') + segment + cover[2:])
        shutil.copyfileobj(video, dest)


def huawei(out, cover, source):
    # These two fields reproduce the tested NOH-AN00 sample. The selected
    # frame supplies the cover JPEG; the gallery's timing semantics are untested.
    with out.open('xb') as dest, source.open('rb') as video:
        dest.write(cover)
        start = dest.tell()
        shutil.copyfileobj(video, dest)
        length = dest.tell() - start
        for field in ('v2_f15', '0:500', f'LIVE_{length + 20}'):
            dest.write(field.encode('ascii').ljust(20, b' '))


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('clip', type=Path)
    p.add_argument('output', type=Path, help='New output directory')
    formats = p.add_mutually_exclusive_group()
    formats.add_argument('--format', choices=live_preferences.FORMATS)
    formats.add_argument('--camera-settings', type=Path, help='Use WL-LIVE.CFG copied from the card')
    p.add_argument('--android-layout', choices=('google', 'huawei'),
                   help='Android gallery format (default: google); also applies to --format both')
    selection = p.add_mutually_exclusive_group()
    selection.add_argument('--camera-cover', type=Path, help='Match a JPEG from Save current frame on the camera')
    selection.add_argument('--frame', type=int, help='Zero-based cover frame; omit for visual selection')
    args = p.parse_args()
    if args.format is None:
        config = args.camera_settings
        if config is None:
            dcim = next((parent for parent in args.clip.resolve().parents if parent.name.lower() == 'dcim'), None)
            if dcim is None:
                p.error('Choose --format or --camera-settings for clips copied outside DCIM.')
            config = dcim.parent / live_preferences.FILENAME
        try:
            if args.camera_settings is None and not config.exists():
                args.format, layout = live_preferences.FORMATS[0], live_preferences.LAYOUTS[0]
            else:
                args.format, layout = live_preferences.decode(config.read_bytes())
        except (OSError, ValueError) as exc:
            p.error(str(exc))
        if args.format != 'iphone' and args.android_layout is None:
            args.android_layout = layout
    if args.android_layout and args.format == 'iphone':
        p.error('--android-layout requires --format android or both.')
    if args.output.exists():
        p.error('Choose a new output directory.')
    if args.clip.suffix.lower() != '.mp4':
        p.error('Choose an original MP4 short clip.')
    times, previews = read_clip(args.clip)
    i = args.frame
    if args.camera_cover:
        i = match_camera_cover(args.camera_cover, previews)
    elif i is None:
        i = choose(times, previews)
    if i is None:
        return
    if not 0 <= i < len(times):
        p.error('Frame is outside clip.')
    timestamp = times[i]
    cover = cover_at(args.clip, timestamp)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=args.output.parent) as temp:
        stage = Path(temp) / 'export'
        stage.mkdir()
        if args.format in ('android', 'both'):
            if args.android_layout == 'huawei':
                huawei(stage / 'IMG_Z30_LIVE.jpg', cover, args.clip)
            else:
                android(stage / 'Z30MP.jpg', cover, args.clip, timestamp)
        if args.format in ('iphone', 'both'):
            if sys.platform == 'darwin' and shutil.which('swift'):
                jpeg = Path(temp) / 'cover.jpg'
                jpeg.write_bytes(cover)
                subprocess.run(['swift', str(Path(__file__).with_name('live_photo_pair.swift')),
                                str(args.clip.resolve()), str(jpeg), str(stage), str(timestamp.numerator),
                                str(timestamp.denominator)], check=True)
            else:
                from live_photo_portable import write_pair
                write_pair(args.clip, cover, timestamp, stage)
        stage.rename(args.output)
    print(f'Cover frame {i}, {float(timestamp):.6f} s: {args.output}')


if __name__ == '__main__':
    main()
