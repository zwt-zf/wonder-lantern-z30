"""C1.20 streaming writer for the Huawei gallery layout verified on NOH-AN00.

The caller owns three distinct open descriptors (finalized JPEG, finalized MP4,
new empty staging file), all initially positioned at zero, and a 4 KiB buffer.
Publish only after return 1 and a successful close. Return 0 discards staging.
"""
import struct

from ..assembly import assemble, constant, invoke
from .lut.sdload import FS_OPEN, FS_CLOSE, FS_READ, FS_SEEK

FS_WRITE = 0x102C8A6A
BUFFER_SIZE = 4096
PLAYBACK_WORK_SIZE = BUFFER_SIZE + 8
DCF_PATH = 0x10362026
DCF_SUCCESS = 0x04370080


def install_playback_export(plan, writer):
    """r0=cover DCF id, r1=movie DCF id, r2=staging fd, r3=exclusive workspace.

    The caller pins the card/session and supplies the two ids from that capture.
    A valid staging descriptor remains owned by the caller on every return.
    The last two workspace words start at -1. On a close error the owner
    retains the recorded fd for cleanup before releasing/reusing the workspace.
    """
    address = plan.alloc(bytes(448))
    source = f'''
        push {{r4-r10,lr}}; mov r5,r1; mov r6,r2; mov r7,r3;
        movs r8,#0; cmp r6,#0; blt done; cmp r7,#0; beq done;
        tst r7,#3; bne done;
        add.w r4,r7,#{BUFFER_SIZE}; ldr r1,[r4]; adds r1,#1; bne done;
        ldr r1,[r4,#4]; adds r1,#1; bne done;
        movs r1,#0; bl open_source; cmp r0,#0; blt done; mov r9,r0;
        str r0,[r4];
        mov r0,r5; movs r1,#6; bl open_source; cmp r0,#0; blt close_cover;
        mov r10,r0; str r0,[r4,#4]; mov r1,r0; mov r0,r9; mov r2,r6; mov r3,r7;
        {invoke(writer)} mov r8,r0;
        mov r0,r10; {invoke(FS_CLOSE)} cmp r0,#0; bne movie_close_error;
        mvn r1,#0; str r1,[r4,#4]; b close_cover;
        movie_close_error: movs r8,#0;
        close_cover: mov r0,r9; {invoke(FS_CLOSE)} cmp r0,#0; bne cover_close_error;
        mvn r1,#0; str r1,[r4]; b done; cover_close_error: movs r8,#0;
        done: mov r0,r8; pop {{r4-r10,pc}};

        open_source: push {{r4,r5,lr}}; sub sp,#36; mov r4,r0; mov r5,r1;
        and r2,r0,#15; cmp r2,r5; bne invalid;
        ubfx r2,r0,#19,#10; subs r2,#100; cmp r2,#900; bhs invalid;
        ubfx r2,r0,#5,#14; cmp r2,#0; beq invalid; movw r1,#9999; cmp r2,r1; bhi invalid;
        mov r0,sp; movs r1,#36; {invoke(0x10199C40)}
        mov r0,r4; mov r1,sp; {invoke(DCF_PATH)}
        {constant('r1', DCF_SUCCESS)} cmp r0,r1; bne invalid;
        ldr r1,[sp,#32]; cmp r1,#29; bne invalid;
        mov r0,sp; ldrb r2,[r0,r1]; cmp r2,#0; bne invalid;
        {constant('r2', int.from_bytes(b'.JPG','little'))}
        cmp r5,#0; beq suffix; {constant('r2', int.from_bytes(b'.MP4','little'))}
        suffix: add r1,r0,#25;
        next_char: ldrb r3,[r1],#1; uxtb r4,r2; cmp r3,r4; bne invalid;
        lsrs r2,r2,#8; bne next_char; movs r1,#0;
        {invoke(FS_OPEN)} b opened;
        invalid: mvn r0,#0;
        opened: add sp,#36; pop {{r4,r5,pc}};
    '''
    plan.put(address, assemble(source, address, 448))
    return address | 1


def install(plan, google=False):
    powers = plan.alloc(struct.pack('<10I', *(10**i for i in reversed(range(10)))))
    header = skip_soi = ''
    extra = 60
    if google:
        # Android Motion Photo 1.0 permits an unspecified presentation time.
        # The cover itself is the selected JPEG. Encode the measured byte count.
        packet = (b'http://ns.adobe.com/xap/1.0/\0'
                  b'<x:xmpmeta xmlns:x="adobe:ns:meta/"><rdf:RDF xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#">'
                  b'<rdf:Description rdf:about="" xmlns:Camera="http://ns.google.com/photos/1.0/camera/" '
                  b'xmlns:Container="http://ns.google.com/photos/1.0/container/" '
                  b'xmlns:Item="http://ns.google.com/photos/1.0/container/item/" Camera:MotionPhoto="1" '
                  b'Camera:MotionPhotoVersion="1" Camera:MotionPhotoPresentationTimestampUs="-1">'
                  b'<Container:Directory><rdf:Seq><rdf:li rdf:parseType="Resource"><Container:Item '
                  b'Item:Semantic="Primary" Item:Mime="image/jpeg"/></rdf:li><rdf:li rdf:parseType="Resource">'
                  b'<Container:Item Item:Semantic="MotionPhoto" Item:Mime="video/mp4" Item:Length="0000000000"/>'
                  b'</rdf:li></rdf:Seq></Container:Directory></rdf:Description></rdf:RDF></x:xmpmeta>')
        segment = b'\xff\xd8\xff\xe1' + (len(packet)+2).to_bytes(2,'big') + packet
        template = plan.alloc(segment)
        extra = len(segment)-2
        header = f'''
            {constant('r0',template)} mov r1,r7; movw r2,#{len(segment)};
            header_copy: ldrb r3,[r0],#1; strb r3,[r1],#1; subs r2,#1; bne header_copy;
            ldr r2,[sp,#8]; {constant('r3',powers)} addw r0,r7,#{segment.index(b'0000000000')}; movs r8,#10;
            next_digit: ldr r1,[r3],#4; movs r9,#48;
            divide: cmp r2,r1; blo store_digit; sub r2,r1; add r9,#1; b divide;
            store_digit: strb r9,[r0],#1; subs r8,#1; bne next_digit;
            mov r0,r6; mov r1,r7; movw r2,#{len(segment)}; bl write_all; cmp r0,#1; bne fail;
        '''
        skip_soi = '''cmp r10,#0; bne send_chunk; cmp r8,r11; bne send_chunk;
            add r1,#2; subs r2,#2; beq chunk_start; send_chunk:'''
        trailer = 'movs r0,#1; b done;'
    else:
        footer = plan.alloc(b'v2_f15'.ljust(20) + b'0:500'.ljust(20) + b'LIVE_'.ljust(20))
        trailer = f'''
        {constant('r0', footer)} movs r1,#0;
        copy_template: ldrb r2,[r0,r1]; strb r2,[r7,r1]; adds r1,#1;
        cmp r1,#60; blo copy_template;
        add r2,r8,#20; {constant('r3', powers)} add r0,r7,#45;
        movs r4,#10; movs r5,#0;
        next_power: ldr r1,[r3],#4; movs r8,#0;
        digit: cmp r2,r1; blo emit; sub r2,r1; add r8,#1; b digit;
        emit: cmp r8,#0; bne put_digit; cmp r5,#0; bne put_digit;
        cmp r4,#1; bne skip;
        put_digit: movs r5,#1; add r8,#48; strb r8,[r0],#1;
        skip: subs r4,#1; bne next_power;
        mov r0,r6; mov r1,r7; movs r2,#60; bl write_all; b done;
        '''
    address = plan.alloc(bytes(864))
    source = f'''
        push {{r4-r11,lr}}; sub sp,#20;
        mov r4,r0; mov r5,r1; mov r6,r2; mov r7,r3;
        cmp r4,#0; blt fail; cmp r5,#0; blt fail; cmp r6,#0; blt fail;
        cmp r4,r5; beq fail; cmp r4,r6; beq fail; cmp r5,r6; beq fail;
        cmp r7,#0; beq fail; tst r7,#3; bne fail;
        mov r0,r4; bl size_and_rewind; cmp r0,#2; blo fail; str r0,[sp,#4];
        mov r0,r5; bl size_and_rewind; cmp r0,#12; blo fail; str r0,[sp,#8];
        ldr r1,[sp,#4]; adds r1,r0; bcs fail; movw r2,#{extra}; adds r1,r2; bcs fail;
        mov r0,r6; bl size_and_rewind; cmp r0,#0; bne fail;
        movs r0,#0; str r0,[sp,#16]; {header} movs r9,#0; movs r10,#0;
        file_start: movs r8,#0;
        chunk_start: movs r11,#0;
        read_more: mov r0,r4; add r1,r7,r11; movw r2,#{BUFFER_SIZE}; sub r2,r11;
        movs r3,#0; str r3,[sp]; mov r3,sp; {invoke(FS_READ)}
        cmp r0,#0; bne fail; ldr r0,[sp]; cmp r0,#0; beq eof;
        movw r1,#{BUFFER_SIZE}; sub r1,r11; cmp r0,r1; bhi fail;
        add r11,r0; cmp r11,#{BUFFER_SIZE}; blo read_more;
        copy_chunk:
        cmp r8,#0; bne header_ok; cmp r10,#0; bne movie_header;
        cmp r11,#2; blo fail; ldrb r0,[r7]; cmp r0,#255; bne fail;
        ldrb r0,[r7,#1]; cmp r0,#216; bne fail; b header_ok;
        movie_header: cmp r11,#12; blo fail; ldr r0,[r7,#4];
        {constant('r1', int.from_bytes(b'ftyp','little'))} cmp r0,r1; bne fail;
        header_ok: adds r9,r9,r11; bcs fail; movw r0,#{extra}; adds r0,r9; bcs fail;
        add r8,r11; ldr r0,[sp,#4]; cmp r8,r0; bhi fail;
        cmp r10,#0; bne write_chunk;
        sub r0,r11,#1; ldrb r1,[r7,r0]; ldr r2,[sp,#4]; cmp r8,r2; bne save_last;
        cmp r1,#217; bne fail; cmp r0,#0; beq previous_byte;
        subs r0,#1; ldrb r2,[r7,r0]; b check_eoi;
        previous_byte: ldr r2,[sp,#12];
        check_eoi: cmp r2,#255; bne fail;
        save_last: str r1,[sp,#12];
        write_chunk: mov r0,r6; mov r1,r7; mov r2,r11; {skip_soi} bl write_all;
        cmp r0,#1; bne fail; b chunk_start;
        eof: cmp r11,#0; bne copy_chunk; ldr r0,[sp,#4]; cmp r8,r0; bne fail;
        cmp r10,#0; bne trailer; mov r4,r5; ldr r0,[sp,#8]; str r0,[sp,#4];
        movs r10,#1; b file_start;
        trailer: {trailer}
        fail: movs r0,#0;
        done: add sp,#20; pop {{r4-r11,pc}};

        size_and_rewind: push {{r4-r6,lr}}; sub sp,#8; mov r4,r0;
        mvn r6,#0; str r6,[sp]; movs r1,#0; movs r2,#2; mov r3,sp; {invoke(FS_SEEK)} cmp r0,#1; bne seek_error;
        ldr r5,[sp]; mov r0,r4; movs r1,#0; movs r2,#0; mov r3,sp;
        str r6,[sp]; {invoke(FS_SEEK)} cmp r0,#1; bne seek_error; ldr r0,[sp]; cmp r0,#0;
        bne seek_error; mov r0,r5; b seek_done; seek_error: mov r0,r6; seek_done: add sp,#8; pop {{r4-r6,pc}};

        write_all: push {{r4-r6,lr}}; sub sp,#8; mov r4,r0; mov r5,r1; mov r6,r2;
        write_more: mov r0,r4; mov r1,r5; mov r2,r6;
        ldr r3,[sp,#40]; eors r3,r5; tst r3,#3; beq write_size;
        cmp.w r2,#508; it hi; movhi.w r2,#508;
        write_size: str r2,[sp,#4];
        movs r3,#0; str r3,[sp]; mov r3,sp; {invoke(FS_WRITE)}
        cmp r0,#0; bne write_error; ldr r0,[sp]; cmp r0,#0; beq write_error;
        ldr r2,[sp,#4]; cmp r0,r2; bhi write_error;
        ldr r3,[sp,#40]; add r3,r0; str r3,[sp,#40];
        add r5,r0; subs r6,r6,r0; bne write_more;
        movs r0,#1; b write_done;
        write_error: movs r0,#0;
        write_done: add sp,#8; pop {{r4-r6,pc}};
    '''
    plan.put(address, assemble(source, address, 864))
    return address | 1
