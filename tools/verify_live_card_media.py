"""Verify both media writers in a released Live SD package against a Z30 recording."""
import argparse
import hashlib
import json
import sys
from pathlib import Path

from PIL import Image


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--sd-checkout', required=True, type=Path)
    parser.add_argument('--stock', required=True, type=Path, help='Original C1.20 update container')
    parser.add_argument('--patch', required=True, type=Path)
    parser.add_argument('--build-tag', required=True, help='Status page version used to build the package')
    parser.add_argument('--movie', required=True, type=Path)
    parser.add_argument('--frame', required=True, type=int, action='append', help='Zero-based cover frame, repeatable')
    parser.add_argument('--output', required=True, type=Path, help='New output directory')
    args = parser.parse_args()
    sys.path.insert(0, str(args.sd_checkout.resolve()/'src'))
    from z30_extensions import card
    from z30_extensions.build import build
    from z30_extensions.container import extract_eg
    from live_photo_export import cover_at, read_clip
    from live_media_checks import check_android, media_fingerprint, verify_pair
    from native_live_apple import export_pair
    from native_live_export import export_huawei
    from native_runtime import Context

    stock = extract_eg(args.stock.read_bytes())
    resident = card.build_resident(stock)
    blob = args.patch.read_bytes()
    package = card.parse(blob)
    rebuilt, _ = card.build_card(stock, 'live-photo', resident, build_tag=args.build_tag)
    if card.pack(rebuilt) != blob:
        raise ValueError('The SD sources, resident and build tag do not reproduce the supplied package')
    base = 0xc2c70000
    direct, report = build(stock, 'live-photo', card=True, tail_base=base,
                           resident=resident.symbols, resident_id=resident.identity, build_tag=args.build_tag)
    body = card.relocate(package.tail, package.relocs, base - package.link_base)
    if body != bytes(direct.tail):
        raise ValueError('The card code at the simulated address differs from its independently linked symbols')

    def writer_guest():
        machine = Context(stock, resident.image)
        machine.map(base, len(body))
        machine.u.mem_write(base, body)
        return machine

    times, _ = read_clip(args.movie)
    if any(i < 0 or i >= len(times) for i in args.frame) or len(set(args.frame)) != len(args.frame):
        parser.error('Use distinct cover frame numbers within the movie')
    original = media_fingerprint(args.movie)
    movie_bytes = args.movie.read_bytes()
    args.output.mkdir(parents=True, exist_ok=False)
    results = []
    for i in args.frame:
        folder = args.output/f'frame-{i}'
        folder.mkdir()
        source = folder/'selected.jpg'
        source.write_bytes(cover_at(args.movie, times[i]))
        android = folder/'Android.jpg'
        export_huawei(stock, resident.image, report, source, args.movie, android, guest=writer_guest())
        check_android(android.read_bytes(), source.read_bytes(), movie_bytes, 'huawei')
        iphone = folder/'iPhone'
        pair = export_pair(stock, resident.image, report, source, args.movie, iphone, times[i], i,
                           guest=writer_guest())
        jpg, mov = iphone/'Z30.jpg', iphone/'Z30.mov'
        identifier = verify_pair(jpg, mov, times[i])
        with Image.open(source) as selected, Image.open(jpg) as actual:
            if selected.size != actual.size or selected.convert('RGB').tobytes() != actual.convert('RGB').tobytes():
                raise ValueError(f'iPhone photo differs from selected frame {i}')
        if media_fingerprint(mov) != original or identifier != pair['identifier']:
            raise ValueError(f'Exported movie or pairing changed for frame {i}')
        results.append(dict(frame=i, timestamp=str(times[i]), identifier=identifier,
                            selected_jpeg_sha256=hashlib.sha256(source.read_bytes()).hexdigest()))
        print(f'Verified frame {i} at {times[i]} seconds in both formats', flush=True)
    result = dict(package_sha256=hashlib.sha256(blob).hexdigest(), movie_sha256=hashlib.sha256(movie_bytes).hexdigest(),
                  decoded=original, covers=results)
    (args.output/'verification.json').write_text(json.dumps(result, indent=2)+'\n', encoding='utf-8')


if __name__ == '__main__':
    main()
