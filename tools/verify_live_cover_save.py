"""Save a selected movie frame on a private simulated card and reopen it after a cold boot."""
import argparse
import hashlib
import io
import json
from pathlib import Path, PureWindowsPath
import shutil
import struct
import subprocess
import sys
from unittest.mock import patch

from PIL import Image
from verify_firmware_update_qemu import main as run_guest


def card_file(card, path):
    name = PureWindowsPath(path)
    return subprocess.check_output(['mtype', '-i', f'{card}@@1048576', '::/' + '/'.join(name.parts[1:])])


def check_saved_picture(data, encoded):
    # Stock C1.20 adds Exif and MPF before the main JPEG and preview scans.
    with Image.open(io.BytesIO(data)) as photo, Image.open(encoded) as reference:
        if (photo.format != 'MPO' or photo.n_frames != 2 or photo.size != reference.size or
                photo.getexif().get(272) != 'NIKON Z 30' or
                photo.convert('RGB').tobytes() != reference.convert('RGB').tobytes()):
            raise ValueError('Saved main image differs from the verified encoder result or lacks Z30 metadata')
        exif = photo.info['exif']
        photo.seek(1)
        photo.load()
        if photo.size != (640, 360):
            raise ValueError('Missing embedded preview')
    # The Exif thumbnail offset and byte count are relative to the TIFF header.
    tiff = exif[6:]
    if tiff[:4] != b'II\x2a\0':
        raise ValueError('Unexpected Nikon Exif byte order')
    first, = struct.unpack_from('<I', tiff, 4)
    count, = struct.unpack_from('<H', tiff, first)
    second, = struct.unpack_from('<I', tiff, first + 2 + count * 12)
    count, = struct.unpack_from('<H', tiff, second)
    entries = dict((tag, value) for tag, kind, length, value in
                   struct.iter_unpack('<HHII', tiff[second+2:second+2+12*count]) if kind == 4 and length == 1)
    start, length = entries[0x201], entries[0x202]
    if not length or start + length > len(tiff):
        raise ValueError('Invalid embedded thumbnail offset or length')
    with Image.open(io.BytesIO(tiff[start:start+length])) as thumbnail:
        thumbnail.load()
        if thumbnail.size != (160, 120):
            raise ValueError('Missing embedded thumbnail')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--qemu-root', required=True, type=Path)
    parser.add_argument('--seed-card', required=True, type=Path)
    parser.add_argument('--image', required=True, type=Path)
    parser.add_argument('--report', required=True, type=Path)
    parser.add_argument('--photo', required=True, help='Linked photo path on drive A')
    parser.add_argument('--movie', required=True, help='Linked MP4 path on drive A')
    parser.add_argument('--movie-preview', required=True, type=Path, help='Reference image for paused player entry')
    parser.add_argument('--packed-format', type=int, default=258)
    parser.add_argument('--output-dir', required=True, type=Path)
    args = parser.parse_args()
    dest = args.output_dir.resolve()
    dest.mkdir(parents=True, exist_ok=False)
    card = dest/'camera.raw'
    shutil.copyfile(args.seed_card, card)
    original = dest/'original.jpg'
    original.write_bytes(card_file(card, args.photo))
    movie = dest/'source.mp4'
    movie.write_bytes(card_file(card, args.movie))
    # Match the exact private drive produced for this run. Other guests use snapshots.
    sys.path.insert(0, str(args.qemu_root.resolve()/'tools'))
    import display_session
    command = display_session.command

    def writable_copy(*params, **options):
        result = command(*params, **options)
        i = result.index('-drive') + 1
        if result[i] != f'file={card},if=sd,index=0,format=raw,snapshot=on':
            raise ValueError('Expected only the new private SD image')
        result[i] = result[i].removesuffix(',snapshot=on')
        return result

    first = dest/'save'
    common = ['--qemu-root', str(args.qemu_root), '--sd-image', str(card), '--prepare-playback-card',
              '--index-playback-card', '--inspect-stock-photo']
    with patch.object(display_session, 'command', writable_copy):
        run_guest([*common, '--output-dir', str(first), '--image', str(args.image), '--report', str(args.report),
                   '--playback-file', args.photo, '--playback-screen-reference', str(original),
                   '--check-playback-i-menu', '--open-playback-retouch', '--photo-editor', '--editor-from-card',
                   '--editor-retry-movie', args.movie, '--editor-packed-format', str(args.packed_format),
                   '--editor-movie-screen-reference', str(args.movie_preview), '--avc-input-reference', str(movie),
                   '--finish-movie-save'])
    saved = json.loads((first/'encoded-cover.json').read_text())
    key = int(saved['file_id'], 16)
    folder, number = (key >> 19) & 1023, (key >> 5) & 16383
    listing = subprocess.check_output(['mdir', '-a', '-b', '-s', '-i', f'{card}@@1048576', '::/DCIM'],
                                      text=True).splitlines()
    candidates = [path for path in listing if path.startswith(f'::/DCIM/{folder:03d}') and
                  path.endswith(f'/DSC_{number:04d}.JPG')]
    if len(candidates) != 1:
        raise ValueError(f'No unique saved picture for {key:#x}: {candidates}')
    path = 'A:' + candidates[0][2:].replace('/', '\\')
    if path == args.photo or card_file(card, args.photo) != original.read_bytes():
        raise ValueError('Original photo changed')
    before = subprocess.check_output(['mdir', '-a', '-b', '-s', '-i', f'{args.seed_card}@@1048576', '::/DCIM'],
                                     text=True).splitlines()
    if candidates[0] in before:
        raise ValueError('The indexed cover already existed before saving')
    data = card_file(card, path)
    check_saved_picture(data, first/'encoded-cover.jpg')
    if movie.read_bytes() != card_file(card, args.movie):
        raise ValueError('Original movie or audio changed')
    cover = dest/'card-cover.jpg'
    cover.write_bytes(data)
    second = dest/'reopen'
    run_guest([*common, '--output-dir', str(second), '--playback-file', path, '--playback-screen-reference', str(cover)])
    index = json.loads((second/'card-file.json').read_text())
    display = json.loads((second/'stock-photo.json').read_text())
    if not index['dcf_path_matches'] or int(display['selected'], 16) != key:
        raise ValueError('Stock playback did not resolve and display the newly saved file')
    result = dict(path=path, reference_frame=saved['reference_frame'], bytes=len(data),
                  sha256=hashlib.sha256(data).hexdigest(), original_movie_sha256=hashlib.sha256(movie.read_bytes()).hexdigest(),
                  cold_playback=display['screen_comparison'])
    (dest/'result.json').write_text(json.dumps(result, indent=2)+'\n')
    print(json.dumps(result))


if __name__ == '__main__':
    main()
