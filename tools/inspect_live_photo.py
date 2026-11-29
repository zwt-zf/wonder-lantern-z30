"""Read-only inventory of possible recording and playback research leads.

Names and aligned references are candidates, not proof of callable interfaces.
"""
import argparse
import json
import re
import struct
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
from z30_extensions.container import extract_eg
from z30_extensions.platform.z30_120 import BASE, SCATTER, StockImage, sha256

TERMS = re.compile(r'(movie|video|record|playback|h264|avc|audio|stream)', re.I)
CONTEXT = re.compile(r'(service|control|buffer|encoder|decoder|capture|record|stream|mux|frame)', re.I)


def inspect(data):
    StockImage(data)
    source, destination, size, _ = SCATTER
    entries = []
    for match in re.finditer(rb'[ -~]{6,}', data):
        name = match.group().decode('ascii')
        if len(name) > 160 or not TERMS.search(name) or not CONTEXT.search(name):
            continue
        rom = BASE + match.start()
        runtime = destination + rom - source if source <= rom < source + size else rom
        references = []
        for address in sorted({rom, runtime}):
            needle = struct.pack('<I', address)
            offset = data.find(needle)
            while offset != -1:
                if offset % 4 == 0:
                    ref_rom = BASE + offset
                    ref_runtime = (destination + ref_rom - source
                                   if source <= ref_rom < source + size else ref_rom)
                    references.append({'rom': hex(ref_rom), 'runtime': hex(ref_runtime),
                                       'target': hex(address)})
                offset = data.find(needle, offset + 1)
        entries.append({'name': name, 'rom': hex(rom), 'runtime': hex(runtime),
                        'aligned_reference_candidates': references})
    return {'source_sha256': sha256(data), 'entries': entries,
            'limitations': ['String names and aligned byte matches are leads only.',
                            'No encoder, buffer ownership, timing or playback ABI established.',
                            'No camera access, execution or firmware modifications.']}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--source', type=Path, default=Path('Z_30_0120.bin'))
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    if args.source.resolve() == args.output.resolve():
        parser.error('Output must differ from source')
    data = extract_eg(args.source.read_bytes())
    report = inspect(data)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    with args.output.open('x', encoding='utf-8') as out:
        json.dump(report, out, ensure_ascii=False, indent=2)
        out.write('\n')
    print(f"Found {len(report['entries'])} candidate strings; report: {args.output}")


if __name__ == '__main__':
    main()
