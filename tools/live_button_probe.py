"""C1.20 photo-mode red button experiment. Emits a QEMU-only overlay."""
import argparse
import hashlib
import json
import struct
import sys
import time
from pathlib import Path


def prepare(build, destination, body_contacts=False):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
    image = (build / 'EG209020.BIN').read_bytes()
    report = json.loads((build / 'report.json').read_text(encoding='utf-8'))
    digest = hashlib.sha256(image).hexdigest()
    if digest != report['sha256']:
        raise ValueError('Image and report differ')
    fn = {k: int(v, 16) & ~1 for k, v in report['features']['shutter_sound']['functions'].items()}
    from z30_extensions.features.live_red_button import worker_edits
    edits = worker_edits(image,fn,body_contacts)
    destination.write_text(json.dumps(dict(image_sha256=digest, body_contacts=body_contacts,
                                          card_publish=body_contacts,edits=edits),indent=2))


def exercise(s, report, fixture, write, assisted=False, initialize_data=False):
    if fixture['image_sha256'] != report['sha256']:
        raise ValueError('Switch trial does not match the selected build')
    for edit in fixture['edits']:
        pc, before = edit['address'], bytes.fromhex(edit['before'])
        if s.remote.memory(pc,len(before)) != before:
            raise ValueError(f'Unexpected guest code at {pc:#x}')
        write(pc,bytes.fromhex(edit['after']))
    fn = {k:int(v,16)&~1 for k,v in report['features']['shutter_sound']['functions'].items()}
    def call(pc, *args):
        return int(s.input(pc,list(args))['registers']['r0'],16)
    def word(pc):
        return int.from_bytes(s.remote.memory(pc,4),'little')
    def advance(seconds):
        try:
            s.run_for(seconds)
        except RuntimeError:
            # run_for interrupts the guest on its observation deadline. With
            # two cores a second interrupt reply can reach the next window.
            if not s.packet.startswith('T02thread:'):
                raise
            s.run_to(0x100531bc,seconds=15)
    from liveview_session import start, start_capture_fixture
    if initialize_data:
        for handler in (0x1022c75a,0x1022c432):
            call(handler)
            s.run_for(1)
        call(0x10286460,1)
    if assisted:
        startup = start_capture_fixture(s)
        if not startup['action_completed']:
            raise RuntimeError('Native StartLV did not finish')
    else:
        start(s)
    call(fn['ensure'])
    state = call(fn['live_state'])
    if not state or call(0x10351876) or call(0x10348b18):
        raise RuntimeError('Expected photo selection and body control')
    if fixture.get('body_contacts'):
        from trace_live_body_shutter import trace_queued_contacts
        if assisted:
            s.input(0x10594aa8,[('scratch',0),0,('scratch',4)],payload=struct.pack('<II',2,0))
            if call(0x10351876) != 1:
                raise RuntimeError('Stock mode switch did not select video')
            call(0x1005cf44,0xc1818814,4,0,0)
        try:
            return trace_queued_contacts(s,state,write,fixture.get('card_publish',False))
        finally:
            if assisted:
                s.input(0x10594aa8,[('scratch',0),0,('scratch',4)],payload=struct.pack('<II',1,0))
    recorder_mode = call(0x1020b56c)
    if (recorder_mode == 2) != assisted:
        raise RuntimeError(f'Unexpected initial recorder mode {recorder_mode}')
    call(fn['live_arm'],state,1)
    if word(state+8)!=1:
        raise RuntimeError('Worker not initialized')
    sample = word(0x101e36f0)-0x74-0x3c+4
    initial = word(sample)
    mask = word(0x1072ea40+36)
    if s.remote.memory(0x1072ea40,13)!=b'ID_SW1_MOVIE\0' or mask!=0x2000 or initial&mask:
        raise RuntimeError('Unexpected movie switch definition or initial sample')
    results = {}
    try:
        for label,down in [('press',True),('hold',True),('release',False),('press_again',True),('release_again',False)]:
            write(sample,struct.pack('<I',initial|mask if down else initial))
            call(0x101e35d4,1)
            advance(.25)
            expected = 1 if label in ('press','hold','release') else 2
            if label in ('press','press_again'):
                deadline = time.monotonic()+10
                while word(state+24)<expected and time.monotonic()<deadline:
                    advance(.25)
            if not down:
                deadline = time.monotonic() + 125
                while word(state+12) and time.monotonic() < deadline:
                    advance(.75)
            results[label] = dict(initial_recorder_mode=recorder_mode, posted=word(state+24), attempts=word(state+16), video=word(state+20),
                restored_selector=call(0x10351876), remote=call(0x10348b18),
                active=word(state+12), ready=word(state+8), stage=word(state+36),
                start_return=hex(word(state+32)) if word(state+36)==4 else None)
            if results[label]['posted'] != expected or (not down and results[label]['attempts'] != (expected if assisted else 0)):
                raise RuntimeError(f'Incorrect press count after {label}')
            if not down and (results[label]['video'] != int(assisted) or results[label]['stage'] != (4 if assisted else 0) or
                             any(results[label][k] for k in ('restored_selector','remote','active'))):
                raise RuntimeError(f'Incomplete selector round trip after {label}')
    finally:
        (s.out/'photo-button.json').write_text(json.dumps(results,indent=2))


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('build',type=Path)
    parser.add_argument('destination',type=Path)
    parser.add_argument('--body-contacts', action='store_true',help='Use the body shutter switch task for the cover')
    args = parser.parse_args()
    prepare(args.build,args.destination,args.body_contacts)
