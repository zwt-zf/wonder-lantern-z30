"""Run the embedded iPhone JPEG and QuickTime writers against modeled file descriptors."""
import hashlib
import io
import struct
import uuid
from fractions import Fraction
from pathlib import Path
from tempfile import TemporaryDirectory

import av
from PIL import Image
from native_live_export import Writer
from native_runtime import RAM


class PairWriter(Writer):
    def __init__(self,stock,image,report, time_us, identifier, *, guest=None):
        super().__init__(stock,image,report,guest=guest)
        self.entries = report['features']['live_capture_trial']['apple_descriptor_writers']
        self.marker = RAM + 0x2c000
        self.guest.u.mem_write(self.marker,struct.pack('<I',time_us)+identifier)
        self.read_limit = self.write_limit = 4096
        self.transfers = 0
        self.failure_at = None

    def write(self,kind,source,destination):
        self.files = {3:source,5:destination}
        return self.guest.call(int(self.entries[kind],16),(3,5,self.scratch,self.marker))


def export_pair(stock,image,report,photo,clip,directory,timestamp,frame_index,*,guest=None):
    directory.mkdir()
    writer = PairWriter(stock,image,report,0xffffffff,bytes(36),guest=guest)
    reference = hashlib.sha1(uuid.UUID('64ab75cc-60aa-4807-81b9-76e98903bf51').bytes)
    writer.output_fds = (5,6)
    job = writer.marker-20
    writer.guest.u.mem_write(job,struct.pack('<4iI',3,4,5,6,frame_index))
    with (photo.open('rb') as jpeg, clip.open('rb') as movie,
          (directory/'Z30.jpg').open('xb') as cover, (directory/'Z30.mov').open('xb') as motion):
        writer.files = {3:jpeg,4:movie,5:cover,6:motion}
        # The target hashes every byte of both sources before streaming the
        # paired outputs. A real camera file can be much larger than a fixture.
        size=photo.stat().st_size+clip.stat().st_size
        if writer.guest.call(int(writer.entries['live_pair'],16),(job,writer.scratch),
                             limit=18000000+256*size,timeout_seconds=180) != 1:
            raise ValueError('Embedded pair writer rejected the selected inputs')
        for stream in (jpeg,movie):
            stream.seek(0)
            data = stream.read()
            reference.update(struct.pack('>I',len(data)) + data)
    time_us, identifier = struct.unpack('<I36s',writer.guest.u.mem_read(writer.marker,40))
    expected = str(uuid.UUID(bytes=reference.digest()[:16],version=5)).upper().encode()
    if identifier != expected or time_us != round(timestamp*1000000):
        raise ValueError('Embedded pair identity or marker differs from the selected inputs')
    return dict(identifier=identifier.decode(),marker_us=time_us,transfers=writer.transfers,
                marker_source='camera ARM over original movie timing tables', frame_index_source='simulation',
                identifier_source='camera ARM over original JPEG and movie', file_writer='camera ARM')



def check_cover_metadata(source, output, identifier):
    with Image.open(output) as result, Image.open(source) as original:
        tags=result.getexif()
        details=tags.get_ifd(34665)
        if (tags[271]!='Apple' or tags[272]!='NIKON Z 30' or tags[274]!=6 or
                details[36867]!='2026:11:28 12:01:02' or identifier not in details[37500] or
                original.tobytes()!=result.tobytes()):
            raise ValueError('Apple cover changed the selected image or lost source metadata')


def verify_apple_writers(stock,image,report):
    ident=b'E92C24E7-9796-46C3-A828-876A0B7F71DA'
    writer=PairWriter(stock,image,report,0,ident)
    checks=[]
    for order in ('<','>'):
        meta=Image.Exif()
        meta.endian=order
        meta[271]='NIKON CORPORATION'
        meta[272]='NIKON Z 30'
        meta[274]=6
        meta[34665]={37500:b'Nikon opaque note',36867:'2026:11:28 12:01:02'}
        src=io.BytesIO()
        Image.new('RGB',(13,9),'red').save(src,format='JPEG',exif=meta)
        out=io.BytesIO()
        writer.read_limit, writer.write_limit = 19,13
        if not writer.write('live_cover',src,out):
            raise ValueError('Native cover failed on TIFF metadata')
        check_cover_metadata(src,out,ident)
        checks.append(f'preserved {"little" if order=="<" else "big"}-endian camera EXIF and pixels')
        # Reserve almost the entire legal APP1 length, as on a factory Z30.
        # Include no original camera data in the regression fixture.
        note=b'Nikon\0\x02'+bytes(2048)
        meta[34665]={37500:note,36867:'2026:11:28 12:01:02'}
        buf=io.BytesIO()
        Image.new('RGB',(13,9),'red').save(buf,format='JPEG',exif=meta)
        # Pillow can label opaque bytes as TIFF BYTE. Nikon writes UNDEFINED.
        jpeg=buf.getvalue().replace(struct.pack(order+'HHI',37500,1,len(note)),
                                    struct.pack(order+'HHI',37500,7,len(note)),1)
        app=jpeg.index(b'\xff\xe1')
        end=app+2+int.from_bytes(jpeg[app+2:app+4],'big')
        pad=65536-(end-app)
        full=jpeg[:app+2]+b'\xff\xfe'+jpeg[app+4:end]+bytes(pad)+jpeg[end:]
        writer.read_limit=writer.write_limit=4096
        out=io.BytesIO()
        if not writer.write('live_cover',io.BytesIO(full),out):
            raise ValueError('Native cover rejected a factory-sized EXIF segment')
        actual=out.getvalue()
        if len(actual)!=len(full) or actual[app+65536:]!=full[app+65536:]:
            raise ValueError('Large-EXIF cover shifted the image data')
        check_cover_metadata(io.BytesIO(full),out,ident)
        checks.append(f'preserved factory-sized APP1 ({order}), pixels and pairing ID')
        foreign=full.replace(note,b'Other'+note[5:],1)
        if writer.write('live_cover',io.BytesIO(foreign),io.BytesIO()):
            raise ValueError('Full EXIF with an unknown maker note was reused')
    for entry,input_bytes in (('live_cover',b'incomplete JPEG'),('live_movie',b'incomplete MP4')):
        if writer.write(entry,io.BytesIO(input_bytes),io.BytesIO()):
            raise ValueError(f'Accepted truncated input {entry}')
    return checks+['truncated inputs rejected']+verify_timeline(writer)


def verify_timeline(writer):
    """Compare ARM presentation order to the decoder on a variable-rate, fast-start MP4."""
    from live_photo_portable import children
    with TemporaryDirectory() as temp:
        path=Path(temp)/'variable.mp4'
        with av.open(str(path),'w',options={'movflags':'+faststart'}) as container:
            stream=container.add_stream('libx264',rate=30)
            stream.width,stream.height,stream.pix_fmt=64,48,'yuv420p'
            for i, t in enumerate((0,1,2,4,7,8,12,13,15)):
                frame=av.VideoFrame.from_image(Image.new('RGB',(64,48),(i*20,23,61)))
                frame.pts,frame.time_base=t,Fraction(1,30)
                for packet in stream.encode(frame):
                    container.mux(packet)
            for packet in stream.encode():
                container.mux(packet)
        raw=path.read_bytes()
    atoms=[kind for kind,_ in children(raw)]
    if atoms.index(b'moov')>atoms.index(b'mdat'):
        raise ValueError('Expected the fast-start fixture to place the movie header first')
    def frames(data):
        with av.open(io.BytesIO(data)) as media:
            return [(f.pts*f.time_base,f.to_image().tobytes()) for f in media.decode(video=0)]
    expected=frames(raw)
    timeline=int(writer.entries['live_frame_time'],16)
    writer.read_limit=writer.write_limit=4096
    writer.files={3:io.BytesIO(raw)}
    for index,(time,_) in enumerate(expected):
        if writer.guest.call(timeline,(3,index,writer.scratch,writer.marker))!=1:
            raise ValueError(f'Unresolved presentation frame {index}')
        actual,=struct.unpack('<I',writer.guest.u.mem_read(writer.marker,4))
        if actual!=round(time*1000000):
            raise ValueError(f'Incorrect presentation time at frame {index}')
    if writer.guest.call(timeline,(3,len(expected),writer.scratch,writer.marker)):
        raise ValueError('Accepted frame beyond the video')
    dest=io.BytesIO()
    if writer.write('live_movie',io.BytesIO(raw),dest)!=1 or frames(dest.getvalue())!=expected:
        raise ValueError('Moving the movie header changed presentation times or pixels')
    return ['variable-rate displayed frame timestamps','out-of-range frame rejected',
            'fast-start movie remux preserves frame times and pixels']


def verify_card_task(stock,image,report):
    from native_live_auto import CoverCardService
    from native_live_playback import PlaybackCard, CardItem
    from native_live_frame_save import FrameSave
    from z30_extensions.features import live_movie_worker as w
    live=report['features']['live_capture_trial']
    entries=report['features']['shutter_sound']['functions']
    movie=CardItem(107,'NIKON',701,'VID_',6)
    photo=CardItem(108,'NIKON',123,'DSC_',0)
    jpeg=io.BytesIO()
    Image.new('RGB',(64,48),'teal').save(jpeg,'JPEG')
    data=jpeg.getvalue()
    clip=io.BytesIO()
    with av.open(clip,'w',format='mp4') as media:
        track=media.add_stream('libx264',rate=30)
        track.width,track.height,track.pix_fmt=64,48,'yuv420p'
        for i in range(3):
            for packet in track.encode(av.VideoFrame.from_image(Image.new('RGB',(64,48),(10*i,23,37)))):
                media.mux(packet)
        for packet in track.encode():
            media.mux(packet)
    stem=f'A:\\DCIM\\P{photo.key>>5:07X}'
    pair={stem+'.JPG',stem+'.MOV'}
    cases=(('iPhone only',1,2),('Android only',0x100,1),('both Google',2,3),
           ('pre-existing MOV',1,1),('replaced card',1,0),('invalid display index',1,0),
           ('zero decoder ordinal',1,0),('new take during decode, iPhone',1,0),
           ('new take during decode, Android',0x100,0),('new take during decode, both',2,0))
    for name,fmt,expected in cases:
        card=PlaybackCard(stock,image,report,[(movie,io.BytesIO(clip.getvalue())),(photo,io.BytesIO())])
        card.output_fds=(5,6)
        player=FrameSave(card.guest,report)
        service=CoverCardService(card,report)
        state=service.state
        player.word(state+w.READY,1)
        player.word(state+w.TASK+44,int(entries['live_task_dispatch'],16))
        player.word(state+w.TASK+48,3)
        card.guest.u.mem_write(state+live['take_record_offset'],struct.pack('<3I',2,movie.key,fmt))
        ordinal={'invalid display index':1441,'zero decoder ordinal':0}.get(name,2)
        change_take=lambda:player.word(state+live['take_record_offset'],4)
        seq=player.save(movie.key,photo.key,ordinal=ordinal,next_ordinal=3,
                        after_request=change_take if name.startswith('new take during decode') else None)['record'][0]
        mark=int(entries['playback_pair_mark'],16)
        if name=='pre-existing MOV':
            card.outputs[stem+'.MOV']=io.BytesIO(b'old movie')
        if name=='replaced card':
            player.word(state+live['card_epoch_offset'],1)
        service.write_cover(photo.card_path,data)
        if len(card.outputs)!=expected or card.files:
            raise ValueError(f'{name}: wrong card output set {list(card.outputs)}')
        if name=='pre-existing MOV' and card.outputs[stem+'.MOV'].getvalue()!=b'old movie':
            raise ValueError('A pre-existing iPhone movie changed')
        if name in ('both Google','iPhone only') and not pair.issubset(card.outputs):
            raise ValueError(f'{name}: incomplete iPhone pair')
        if name=='Android only' and pair.intersection(card.outputs):
            raise ValueError('Android-only preference created an iPhone asset')
        if name=='iPhone only':
            with av.open(io.BytesIO(card.outputs[stem+'.MOV'].getvalue())) as result:
                stamps=[p.pts*p.time_base for p in result.demux() if p.stream.type=='data' and p.size]
            if len(stamps)!=1 or abs(stamps[0]-Fraction(1,30))>Fraction(1,1000):
                raise ValueError('Marker followed a later player position instead of the JPEG decode request')
            if card.guest.call(mark,(seq,2,2)) or not card.guest.call(mark,(seq,2,1)):
                raise ValueError('A duplicate event changed the selected frame')
            if service.drain() or card.card_events:
                raise ValueError('A duplicate frame event republished the pair')
    return [name for name,_,_ in cases]+['duplicate frame notification']
