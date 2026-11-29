"""Compile the freestanding C1.20 movie writer using the ARM embedded toolchain."""
from pathlib import Path
import os
import shutil
import struct
import subprocess
import tempfile

from ..live_photo_layout import apple_cover, box, identity_box, timing_track, words


def header():
    lines = ['struct layout {const unsigned char *data; unsigned size,track,video,scale,duration,offset,delay;};']
    def array(name, data):
        lines.append(f'static const unsigned char {name}[] = {{' + ','.join(map(str,data)) + '};')

    placeholder = b'@'*36
    cover = apple_cover(bytes(2),placeholder)[2:]
    note_start = cover.index(b'Apple iOS')
    note_id = cover.index(placeholder)-note_start
    note = cover[note_start:note_start+note_id+37]
    array('maker_note',note)
    array('plain_exif',cover)
    lines.append(f'#define COVER_ID {cover.index(placeholder)}')
    lines.append(f'#define NOTE_ID {note_id}')
    ident = identity_box(placeholder)
    array('identity',ident)
    lines.append(f'#define ID_OFFSET {ident.index(placeholder)}')
    array('still_sample',box(b'mdat',box(words(1),bytes(1))))
    track, video, scale, offset, delay = range(0x12131415,0x1213141a)
    for name, start in [('first',0),('delayed',delay)]:
        raw = timing_track(track,video,scale,start,offset)
        array(name+'_data',raw)
        # The duration field in a version-0 tkhd lies at payload offset 20.
        duration_pos = raw.index(b'tkhd')+24
        assert raw[duration_pos:duration_pos+4] == words(start+1)
        offsets = [raw.index(words(v)) for v in (track,video,scale)]
        values = [len(raw),*offsets,duration_pos,raw.index(words(offset)),
                  raw.index(words(delay)) if start else 0]
        lines.append('static const struct layout '+name+'={'+name+'_data,'+','.join(map(str,values))+'};')
    return '\n'.join(lines)


def install(plan):
    # The linked C section can require eight-byte alignment for its constants.
    padding = -plan.address % 8
    if padding:
        plan.alloc(bytes(padding))
    origin = plan.address
    with tempfile.TemporaryDirectory() as temp:
        directory = Path(temp)
        shutil.copyfile(Path(__file__).with_name('live_quicktime.c'),directory/'movie.c')
        definitions = header()
        links = plan.features.get('live_capture_trial',{}).get('persistent_link',False)
        if links:
            from . import live_capture as cap
            for name in ('TAKE','TAKE_EPOCH','CARD_EPOCH','SHUTTER_FRAME','SHUTTER_MARK',
                         'SHUTTER_AUTO','FRAME_SAVE','PAIR_MARK','PLAY_TAKE','PLAY_EPOCH',
                         'AUTO','WORKSPACE','LINK_STATE','LINK_GUI_BUFFER'):
                definitions += f'\n#define WL_{name} {getattr(cap,name)}'
        (directory/'live_atoms.h').write_text(definitions,encoding='ascii')
        (directory/'layout.ld').write_text(
            f'ENTRY(live_movie)\nSECTIONS {{ . = {origin:#x}; .text : {{ *(.entry) *(.cover) *(.identifier) *(.timeline) *(.pair) *(.publish) *(.text*) *(.rodata*) }} }}',
            encoding='ascii')
        prefix = []
        root = str(directory)
        if os.name == 'nt' and not shutil.which('arm-none-eabi-gcc'):
            prefix = ['wsl.exe','-d','Ubuntu','--cd','/','--exec']
            root = subprocess.check_output(prefix+['wslpath','-a',directory.as_posix()],text=True).strip()
        def target(name):
            return root + '/' + name
        for command in (
            ['arm-none-eabi-gcc','-Os','-std=c11','-mcpu=cortex-a9','-mthumb','-mfloat-abi=soft',
             '-ffreestanding','-fno-builtin','-fno-unwind-tables','-fno-stack-protector','-nostdlib',
             '-Wall','-Wextra','-Werror','-Xlinker','-T','-Xlinker',target('layout.ld'),
             target('movie.c'),'-lgcc','-o',target('movie.elf')],
            ['arm-none-eabi-objcopy','-O','binary','--only-section=.text',target('movie.elf'),target('movie.bin')],
        ):
            subprocess.run(prefix+command,check=True)
        code = (directory/'movie.bin').read_bytes()
        if not 256 < len(code) < 16384:
            raise ValueError('Unexpected embedded movie writer size')
        symbols = subprocess.check_output(prefix+['arm-none-eabi-nm','-n',target('movie.elf')],text=True)
        required = {'live_movie','live_cover','live_identifier','live_frame_time','live_pair','live_publish_pair'}
        if links:
            required.update(('live_store_link','live_read_link'))
        addresses = {parts[2]:int(parts[0],16) for line in symbols.splitlines()
                     if len(parts:=line.split()) == 3 and parts[2] in required}
        if (addresses.keys()!=required or addresses['live_movie']!=origin
                or any(addr%2 or not origin<=addr<origin+len(code) for addr in addresses.values())):
            raise ValueError('Invalid ARM Live Photo writer entry addresses')
        plan.alloc(code)
        return {name:hex(addr|1) for name,addr in addresses.items()}


def install_pair_writers(plan):
    try:
        entries = install(plan)
    except ModuleNotFoundError as error:
        if error.name != 'PIL':
            raise
        raise ValueError('Live Photo needs Pillow; install the live-photo extra') from error
    except (FileNotFoundError, subprocess.CalledProcessError) as error:
        raise ValueError('Building Live Photo requires ARM GCC and binutils on PATH or in WSL Ubuntu: '
                         + str(error)) from error
    live = plan.features['live_capture_trial']
    live['apple_descriptor_writers'] = entries
    target = struct.pack('<I', int(entries['live_publish_pair'],16))
    for slot in live['pair_slots'].values():
        plan.put(slot,target)
    if live.get('persistent_link'):
        from ..assembly import jump
        functions = plan.features['menu_framework']['functions']
        for name in ('live_store_link','live_read_link'):
            site = int(functions[name],16) & ~1
            plan.put(site,jump(site,int(entries[name],16) & ~1))
