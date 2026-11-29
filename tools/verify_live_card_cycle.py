"""Boot twice on one disposable FAT image to check Live publication and cold playback lookup (Linux)."""
import argparse
import hashlib
import json
from pathlib import Path, PurePosixPath
import subprocess
import struct
import sys
from unittest.mock import patch

from verify_firmware_update_qemu import main as run_guest


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--qemu-root', type=Path, required=True)
    parser.add_argument('--image', type=Path, required=True, help='Trial BIN with adjacent JSON')
    parser.add_argument('--worker', type=Path, required=True, help='Decoded red-button worker.json')
    parser.add_argument('--seed-card', type=Path, required=True,
                        help='Read NIKON001.DSC from the existing FAT partition at sector 2048')
    parser.add_argument('--output-dir', type=Path, required=True, help='New directory for both boots and the test card')
    parser.add_argument('--edited-cover', action='store_true',
                        help='Start cold playback at the replacement JPEG saved by the frame-selection simulation')
    args = parser.parse_args()
    take = json.loads(args.worker.read_text())['completed']
    root = args.worker.parent
    folder = 'DCIM/107NIKON/'
    photo, movie = folder+'DSC_0380.JPG', folder+'VID_0379.MP4'
    sources = {photo: root/take['modeled_media']['photo'], movie: root/take['modeled_media']['file']}
    cover = take['before_jpeg_write']['frame'][1]
    link = f'DCIM/R{cover>>5:07X}.WLL'
    expected = {name: root/name for name in [*take['writer_check']['files'], link]}
    marker = subprocess.check_output(['mtype','-i',str(args.seed_card)+'@@1048576','::/NIKON001.DSC'])
    dest = args.output_dir.resolve()
    dest.mkdir(parents=True, exist_ok=False)
    card = dest/'camera.raw'
    with card.open('xb') as empty:
        empty.truncate(1024**3)
    subprocess.run(['/sbin/sfdisk',str(card)],input=b'label: dos\nunit: sectors\n\nstart=2048,type=c\n',
                   stdout=subprocess.DEVNULL,check=True)
    subprocess.run(['/usr/sbin/mkfs.fat','-F','32','-h','2048','--offset=2048','-n','Z30PHOTO',str(card)],check=True)
    drive = str(card)+'@@1048576'
    subprocess.run(['mmd','-i',drive,'::/DCIM','::/'+folder.rstrip('/')],check=True)
    subprocess.run(['mcopy','-i',drive,'-','::/NIKON001.DSC'],input=marker,check=True)
    for name, source in sources.items():
        subprocess.run(['mcopy','-i',drive,str(source),'::/'+name],check=True)

    sys.path.insert(0,str(args.qemu_root.resolve()/'tools'))
    import display_session
    original = display_session.command
    def writable_card(*params, **options):
        command = original(*params, **options)
        i = command.index('-drive')+1
        if command[i] != f'file={card},if=sd,index=0,format=raw,snapshot=on':
            raise ValueError('Expected the newly created disposable card as the only writable drive')
        command[i] = command[i].removesuffix(',snapshot=on')
        return command

    path = lambda name: 'A:\\'+name.replace('/','\\')
    common = ['--qemu-root',str(args.qemu_root),'--sd-image',str(card),'--image',str(args.image),
              '--report',str(args.image.with_suffix('.json')),
              '--prepare-playback-card','--index-playback-card']
    with patch.object(display_session,'command',writable_card):
        run_guest([*common,'--playback-file',path(photo),'--publication-reference',str(args.worker),
                   '--output-dir',str(dest/'first-boot')])
    # Both the worker and the emulator have exited. Read the physical image
    # independently before starting a new process with empty capture history.
    hashes = {}
    for name, ref in {**sources,**expected}.items():
        data = subprocess.check_output(['mtype','-i',drive,'::/'+name])
        if data != ref.read_bytes():
            raise ValueError(f'Persisted card differs from the reference for {name}')
        hashes[name] = hashlib.sha256(data).hexdigest()
    listed = subprocess.check_output(['mdir','-a','-b','-i',drive,'::/DCIM'],text=True).splitlines()
    if {n.removeprefix('::/') for n in listed if not n.endswith('/')} != set(expected):
        raise ValueError(f'Unexpected publications or temporary files in DCIM: {listed}')
    preview_photo=photo
    if args.edited_cover:
        edited=take['cover_edit']['reopened_cover']
        for role in ('photo','link'):
            source=PurePosixPath(edited[role])
            relative=source.relative_to('reselected')
            if '..' in relative.parts or relative.parts[0]!='DCIM':
                raise ValueError('Unexpected edited file location')
            if role=='photo':
                preview_photo=relative.as_posix()
                if relative.parent!=PurePosixPath(photo).parent:
                    subprocess.run(['mmd','-i',drive,'::/'+relative.parent.as_posix()],check=True)
            subprocess.run(['mcopy','-i',drive,str(root/source),'::/'+relative.as_posix()],check=True)
    pref = take['before_jpeg_write']['take'][2]
    run_guest([*common,'--playback-file',path(preview_photo),'--photo-editor','--editor-from-card','--editor-packed-format',str(pref),
               '--editor-retry-movie',path(movie),'--editor-exit-inputs','--output-dir',str(dest/'second-boot')])
    editor = json.loads((dest/'second-boot/editor-from-card.json').read_text())
    result = dict(format=take['writer_check']['format'],persisted_sha256=hashes,preview_photo=preview_photo,
                  fresh_history=editor['take_before'],recovered_movie=editor['card_lookup_movie'],
                  recovered_format=editor['packed_format'],display_requested=True)
    if 'movie_display_rejected' in editor:
        result.update(movie_display_rejected=editor['movie_display_rejected'],
                      selected_after=editor['selected_after'],page_after=editor['page_after'],
                      live_mode_after=editor['arm_after'])
    menu_report=dest/'first-boot/menu-change.json'
    if menu_report.is_file():
        menu=json.loads(menu_report.read_text())
        data=subprocess.check_output(['mtype','-i',drive,'::/WL-LIVE.CFG'])
        magic,layout,fmt,checksum=struct.unpack('<4I',data)
        if (magic!=int.from_bytes(b'WLL1','little') or checksum!=~(magic^layout^fmt)&0xffffffff or
                (layout<<8|fmt)!=menu['shooting'] or editor['shooting_format']!=menu['shooting']):
            raise ValueError('New shooting preference did not survive the same-card reboot')
        result.update(menu_change=menu,new_format_after_reboot=editor['shooting_format'])
    (dest/'cycle.json').write_text(json.dumps(result,indent=2))


if __name__ == '__main__':
    main()
