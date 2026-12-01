/* Z30 C1.20 descriptor-to-descriptor movie writer for short, non-fragmented clips.
 * The caller owns the descriptors, a 4 KiB buffer and the capture timestamp. */
#include <stdint.h>
#include <stddef.h>
#include "live_atoms.h"

typedef uint32_t U;
typedef uint8_t B;
/* GCC may lower a structure initializer to memset in a freestanding image. */
void *memset(void *dst,int value,size_t length) {
    B *p=dst;
    while (length--) *p++=(B)value;
    return dst;
}
void *memcpy(void *dst,const void *src,size_t length) {
    B *out=dst;
    const B *in=src;
    while (length--) *out++=*in++;
    return dst;
}
typedef int (*Transfer)(int, void *, U, U *);
typedef int (*Seek)(int, U, U, U *);
#define READ ((Transfer)0x102c8a3b)
#define WRITE ((Transfer)0x102c8a6b)
#define SEEK ((Seek)0x102c8a99)
#define FOUR(a,b,c,d) (((U)(a)<<24)|((U)(b)<<16)|((U)(c)<<8)|(d))
struct io { int src, dst; B *buf; U written; };
struct marker { U us; B id[36]; };
struct atom { U pos, size, kind; };

static int valid_id(const struct marker *marker) {
    if (!marker) return 0;
    for (U i=0;i<36;i++) {
        B c=marker->id[i];
        if (i==8 || i==13 || i==18 || i==23) { if(c!='-') return 0; }
        else if (!((c>='0' && c<='9') || (c>='A' && c<='F') || (c>='a' && c<='f'))) return 0;
    }
    return 1;
}

static U number(const B *p) {
    return ((U)p[0]<<24)|((U)p[1]<<16)|((U)p[2]<<8)|p[3];
}
static void encode(B *p, U n) {
    p[0]=n>>24; p[1]=n>>16; p[2]=n>>8; p[3]=n;
}
static int seek_to(int fd, U pos) {
    U result;
    return SEEK(fd,pos,0,&result)==1 && result==pos;
}
static int file_length(int fd,U *length) {
    /* The C1.20 card service returns one for a successful seek. */
    return SEEK(fd,0,2,length)==1;
}
static int transfer_at(Transfer fn, int fd, B *ptr, U length, U pos) {
    /* A full FAT sector requires a word-aligned DMA address. When the
     * file and buffer offsets disagree, keep requests below one sector. */
    U limit=(((uintptr_t)ptr^pos)&3)?508u:4096u;
    while (length) {
        U count=0, request=length<limit?length:limit;
        if (fn(fd,ptr,request,&count)!=0 || !count || count>request) return 0;
        ptr+=count;
        length-=count;
    }
    return 1;
}
static int transfer(Transfer fn, int fd, B *ptr, U length) {
    /* Sequential identifier blocks start on 4 KiB boundaries. Link records
     * are shorter than a sector and start at the beginning of the file. */
    return transfer_at(fn,fd,ptr,length,0);
}
static int load(struct io *io, U pos, U size) {
    return seek_to(io->src,pos) && transfer_at(READ,io->src,io->buf,size,pos);
}
static int emit(struct io *io, U length) {
    if(!transfer_at(WRITE,io->dst,io->buf,length,io->written)) return 0;
    io->written+=length;
    return 1;
}
static int copy_range(struct io *io, U pos, U length) {
    if (!seek_to(io->src,pos)) return 0;
    while (length) {
        U n=length>4096?4096:length;
        if (!transfer_at(READ,io->src,io->buf,n,pos) || !emit(io,n)) return 0;
        length-=n; pos+=n;
    }
    return 1;
}
static int child(struct io *io, U pos, U end, struct atom *out) {
    if (pos>end || end-pos<8 || !load(io,pos,8)) return 0;
    U size=number(io->buf);
    if (size<8 || size>end-pos) return 0;
    *out=(struct atom){pos,size,number(io->buf+4)};
    return 1;
}
/* Reject ambiguous duplicate headers rather than editing an arbitrary one. */
static int find(struct io *io,U pos,U end,U type,struct atom *found) {
    struct atom a;
    found->size=0;
    while (pos<end) {
        if (!child(io,pos,end,&a)) return 0;
        if (a.kind==type) {
            if (found->size) return 0;
            *found=a;
        }
        pos+=a.size;
    }
    return found->size>0;
}
static int render(struct io *io, const B *atom, U size) {
    if (size>4096) return 0;
    for (U i=0;i<size;i++) io->buf[i]=atom[i];
    return 1;
}

/* Content-based UUID version 5. The length of each source precedes its bytes,
 * so changing either the selected still or the recording makes a new asset. */
struct sha1 { U h[5], used; uint64_t bytes; B block[64]; };
static U rotate(U v,U bits) { return (v<<bits)|(v>>(32-bits)); }
static void digest_block(struct sha1 *s) {
    U w[16],a=s->h[0],b=s->h[1],c=s->h[2],d=s->h[3],e=s->h[4];
    for (U i=0;i<80;i++) {
        U j=i&15, f,k;
        w[j]=i<16?number(s->block+4*j):rotate(w[(i-3)&15]^w[(i-8)&15]^w[(i-14)&15]^w[j],1);
        if (i<20) {f=(b&c)|(~b&d); k=0x5a827999;}
        else if (i<40) {f=b^c^d; k=0x6ed9eba1;}
        else if (i<60) {f=(b&c)|(b&d)|(c&d); k=0x8f1bbcdc;}
        else {f=b^c^d; k=0xca62c1d6;}
        U t=rotate(a,5)+f+e+k+w[j];
        e=d; d=c; c=rotate(b,30); b=a; a=t;
    }
    s->h[0]+=a; s->h[1]+=b; s->h[2]+=c; s->h[3]+=d; s->h[4]+=e;
}
static void feed(struct sha1 *s,const B *data,U n) {
    s->bytes+=n;
    while(n--) {
        s->block[s->used++]=*data++;
        if(s->used==64) {digest_block(s); s->used=0;}
    }
}
__attribute__((section(".identifier")))
int live_identifier(int jpeg,int movie,B *buf,struct marker *out) {
    if (!out || !buf || jpeg<0 || movie<0 || jpeg==movie) return 0;
    struct sha1 s={{0x67452301,0xefcdab89,0x98badcfe,0x10325476,0xc3d2e1f0},0,0,{0}};
    static const B ns[16]={0x64,0xab,0x75,0xcc,0x60,0xaa,0x48,0x07,0x81,0xb9,0x76,0xe9,0x89,0x03,0xbf,0x51};
    feed(&s,ns,sizeof ns);
    for (U input=0;input<2;input++) {
        int fd=input?movie:jpeg;
        U left;
        if (!file_length(fd,&left) || !left || left>0x7fffffffu || !seek_to(fd,0)) return 0;
        encode(buf,left); feed(&s,buf,4);
        while(left) {
            U n=left<4096?left:4096;
            if (!transfer(READ,fd,buf,n)) return 0;
            feed(&s,buf,n); left-=n;
        }
    }
    uint64_t bits=s.bytes*8;
    B padding[64]={0x80};
    feed(&s,padding,s.used<56?56-s.used:120-s.used);
    encode(padding,(U)(bits>>32)); encode(padding+4,(U)bits);
    feed(&s,padding,8);
    for(U i=0;i<4;i++) encode(padding+i*4,s.h[i]);
    padding[6]=(padding[6]&15)|0x50;
    padding[8]=(padding[8]&63)|0x80;
    static const char digits[]="0123456789ABCDEF";
    U j=0;
    for(U i=0;i<16;i++) {
        if(i==4 || i==6 || i==8 || i==10) out->id[j++]='-';
        out->id[j++]=digits[padding[i]>>4]; out->id[j++]=digits[padding[i]&15];
    }
    return 1;
}
#define FIND_IN(parent,type,out) find(io,(parent).pos+8,(parent).pos+(parent).size,type,out)

/* Resolve a zero-based displayed video frame in the original movie. Decode
 * order can differ from presentation order, even in a two-second camera clip. */
__attribute__((section(".timeline")))
int live_frame_time(int src,U index,B *scratch,struct marker *out) {
    struct io workspace={src,-1,scratch,0}, *io=&workspace;
    struct atom moov,mvhd,video={0},mdia,info,stbl,stts,stsz,ctts={0},edits={0},a;
    U length;
    if (!out || !scratch || src<0 || index>=1440 || !file_length(src,&length) ||
        !find(io,0,length,FOUR('m','o','o','v'),&moov) ||
        !FIND_IN(moov,FOUR('m','v','h','d'),&mvhd) || mvhd.size!=108 ||
        !load(io,mvhd.pos+8,20) || io->buf[0]) return 0;
    U movie_scale=number(io->buf+12);
    for(U p=moov.pos+8;p<moov.pos+moov.size;p+=a.size) {
        if(!child(io,p,moov.pos+moov.size,&a)) return 0;
        if(a.kind!=FOUR('t','r','a','k')) continue;
        if(!FIND_IN(a,FOUR('m','d','i','a'),&mdia) ||
           !FIND_IN(mdia,FOUR('h','d','l','r'),&info) || info.size<20 ||
           !load(io,info.pos+16,4)) return 0;
        if(number(io->buf)==FOUR('v','i','d','e')) {
            if(video.size) return 0;
            video=a;
        }
    }
    if(!video.size || !FIND_IN(video,FOUR('m','d','i','a'),&mdia) ||
       !FIND_IN(mdia,FOUR('m','d','h','d'),&info) || info.size<28 ||
       !load(io,info.pos+8,20) || io->buf[0]) return 0;
    U scale=number(io->buf+12);
    if(!scale || !movie_scale || scale>1000000 || movie_scale>1000000 ||
       !FIND_IN(mdia,FOUR('m','i','n','f'),&info) || !FIND_IN(info,FOUR('s','t','b','l'),&stbl) ||
       !FIND_IN(stbl,FOUR('s','t','t','s'),&stts) || !FIND_IN(stbl,FOUR('s','t','s','z'),&stsz) ||
       stsz.size<20 || !load(io,stsz.pos+16,4)) return 0;
    U count=number(io->buf);
    if(!count || count>1440) return 0;
    for(U p=stbl.pos+8;p<stbl.pos+stbl.size;p+=a.size) {
        if(!child(io,p,stbl.pos+stbl.size,&a)) return 0;
        if(a.kind==FOUR('c','t','t','s')) {if(ctts.size) return 0; ctts=a;}
    }
    int32_t pts[1440];
    U decode=0;
    for(U pass=0;pass<(ctts.size?2u:1u);pass++) {
        struct atom times=pass?ctts:stts;
        if(times.size<16 || !load(io,times.pos+8,8)) return 0;
        U entries=number(io->buf+4), version=io->buf[0], used=0;
        if(version>pass || !entries || entries>count || times.size!=16+entries*8) return 0;
        for(U i=0;i<entries;i++) {
            if(!load(io,times.pos+16+i*8,8)) return 0;
            U repeat=number(io->buf), value=number(io->buf+4);
            if(!repeat || repeat>count-used) return 0;
            while(repeat--) {
                if(!pass) {
                    if(!value || value>0x7fffffffu-decode) return 0;
                    pts[used]=(int32_t)decode;
                    decode+=value;
                } else {
                    int64_t t=(int64_t)pts[used]+(version?(int64_t)(int32_t)value:(int64_t)value);
                    if(t<INT32_MIN || t>INT32_MAX) return 0;
                    pts[used]=(int32_t)t;
                }
                used++;
            }
        }
        if(used!=count) return 0;
    }
    for(U p=video.pos+8;p<video.pos+video.size;p+=a.size) {
        if(!child(io,p,video.pos+video.size,&a)) return 0;
        if(a.kind==FOUR('e','d','t','s')) {
            if(edits.size || !FIND_IN(a,FOUR('e','l','s','t'),&edits)) return 0;
        }
    }
    U media_start=0, gap=0, span=0;
    if(edits.size) {
        if(edits.size<16 || !load(io,edits.pos+8,8) || io->buf[0]) return 0;
        U n=number(io->buf+4);
        if((n!=1 && n!=2) || edits.size!=16+12*n) return 0;
        for(U i=0;i<n;i++) {
            if(!load(io,edits.pos+16+i*12,12) || number(io->buf+8)!=65536) return 0;
            if(i+1<n) {
                if(number(io->buf+4)!=0xffffffffu) return 0;
                gap=number(io->buf);
            } else {
                media_start=number(io->buf+4); span=number(io->buf);
                if(media_start>INT32_MAX || !span) return 0;
            }
        }
    }
    U visible=0;
    for(U i=0;i<count;i++) {
        if(pts[i]<(int32_t)media_start) continue;
        U time=(U)pts[i]-media_start;
        if(span && (uint64_t)time*movie_scale>=(uint64_t)span*scale) continue;
        U j=visible;
        while(j && pts[j-1]>(int32_t)time) {pts[j]=pts[j-1]; j--;}
        if((j && pts[j-1]==(int32_t)time) || (j<visible && pts[j]==(int32_t)time)) return 0;
        pts[j]=(int32_t)time; visible++;
    }
    if(index>=visible) return 0;
    uint64_t us=((uint64_t)gap*1000000+movie_scale/2)/movie_scale+
                ((uint64_t)(U)pts[index]*1000000+scale/2)/scale;
    if(us>12000000) return 0;
    out->us=(U)us;
    return 1;
}

__attribute__((section(".entry")))
int live_movie(int src,int dst,B *scratch,const struct marker *marker) {
    struct io workspace={src,dst,scratch,0}, *io=&workspace;
    struct atom moov,mvhd,atom;
    U length,existing;
    if (!scratch || !marker || src<0 || dst<0 || src==dst ||
        !file_length(src,&length) || !file_length(dst,&existing) || existing ||
        length>0x7fffffffu || marker->us>12000000u) return 0;
    if (!valid_id(marker)) return 0;
    if (!child(io,0,length,&atom) || atom.kind!=FOUR('f','t','y','p') || atom.size<16 ||
        !find(io,0,length,FOUR('m','o','o','v'),&moov) ||
        !FIND_IN(moov,FOUR('m','v','h','d'),&mvhd) || mvhd.size!=108 ||
        !load(io,mvhd.pos+8,100) || io->buf[0]!=0) return 0;
    U scale=number(io->buf+12), duration=number(io->buf+16), next=number(io->buf+96);
    U start=(U)(((uint64_t)scale*marker->us+500000u)/1000000u);
    if (!scale || scale>1000000 || start>=duration || !next) return 0;
    U video=0,seen_data=0;
    for (U p=moov.pos+8;p<moov.pos+moov.size;p+=atom.size) {
        if (!child(io,p,moov.pos+moov.size,&atom)) return 0;
        if (atom.kind==FOUR('m','e','t','a') || atom.kind==FOUR('m','v','e','x')) return 0;
        if (atom.kind!=FOUR('t','r','a','k')) continue;
        struct atom track,media,handler;
        if (!FIND_IN(atom,FOUR('t','k','h','d'),&track) || track.size<24 ||
            !load(io,track.pos+8,16) || io->buf[0]) return 0;
        U id=number(io->buf+12);
        if (!id || id>=next || !FIND_IN(atom,FOUR('m','d','i','a'),&media) ||
            !FIND_IN(media,FOUR('h','d','l','r'),&handler) || handler.size<20 ||
            !load(io,handler.pos+16,4)) return 0;
        if (number(io->buf)==FOUR('v','i','d','e')) {
            if (video) return 0;
            video=id;
        }
    }
    if (!video || next==0xffffffffu) return 0;
    U prefix=length;
    if (moov.pos+moov.size==length) prefix=moov.pos;
    for (U p=0;p<prefix;p+=atom.size) {
        if (!child(io,p,prefix,&atom)) return 0;
        if (atom.kind==FOUR('m','o','o','f') || atom.kind==FOUR('s','i','d','x')) return 0;
        if (atom.kind==FOUR('m','d','a','t')) seen_data++;
        if (!p) {
            if (!load(io,0,16)) return 0;
            encode(io->buf+8,FOUR('q','t',' ',' '));
            if (!emit(io,16) || !copy_range(io,16,atom.size-16)) return 0;
        } else if (p==moov.pos) {
            encode(io->buf+4,FOUR('f','r','e','e'));
            if (!emit(io,8) || !copy_range(io,p+8,atom.size-8)) return 0;
        } else if (!copy_range(io,p,atom.size)) return 0;
    }
    if (!seen_data || !render(io,still_sample,sizeof still_sample) || !emit(io,sizeof still_sample)) return 0;
    const struct layout *layout=start?&delayed:&first;
    U growth=layout->size+sizeof identity;
    if (moov.size+growth<moov.size) return 0;
    encode(io->buf,moov.size+growth);
    encode(io->buf+4,FOUR('m','o','o','v'));
    if (!emit(io,8) || !copy_range(io,moov.pos+8,mvhd.pos+mvhd.size-4-(moov.pos+8))) return 0;
    encode(io->buf,next+1);
    if (!emit(io,4) || !copy_range(io,mvhd.pos+mvhd.size,moov.pos+moov.size-(mvhd.pos+mvhd.size))) return 0;
    if (!render(io,layout->data,layout->size)) return 0;
    encode(io->buf+layout->track,next);
    encode(io->buf+layout->video,video);
    encode(io->buf+layout->scale,scale);
    encode(io->buf+layout->duration,start+1);
    encode(io->buf+layout->offset,prefix+8);
    if (start) encode(io->buf+layout->delay,start);
    if (!emit(io,layout->size) || !render(io,identity,sizeof identity)) return 0;
    for (U i=0;i<36;i++) io->buf[ID_OFFSET+i]=marker->id[i];
    return emit(io,sizeof identity);
}

struct tiff { struct io *io; U base, size; int little; };
struct ifd { U start,count,next,non_replaced,note_offset,note_size; };

static U integer(const B *p,U width,int little) {
    U n=0;
    for (U i=0;i<width;i++) n=(n<<8)|p[little?width-1-i:i];
    return n;
}
static void store(B *p,U width,U n,int little) {
    for (U i=0;i<width;i++) { p[little?i:width-1-i]=(B)n; n>>=8; }
}
static int table(struct tiff *t,U pos,int main,struct ifd *out,U *exif) {
    *out=(struct ifd){0};
    if (!pos) return !main;
    if (pos<8 || pos>t->size || t->size-pos<6 || !load(t->io,t->base+pos,2)) return 0;
    U count=integer(t->io->buf,2,t->little);
    if (count>(t->size-pos-6)/12) return 0;
    out->start=pos+2; out->count=count;
    U last=0;
    for (U i=0;i<count;i++) {
        if (!load(t->io,t->base+out->start+i*12,12)) return 0;
        B *p=t->io->buf;
        U tag=integer(p,2,t->little);
        if (i && tag<=last) return 0;
        last=tag;
        if (main && tag==0x8769) {
            if (integer(p+2,2,t->little)!=4 || integer(p+4,4,t->little)!=1) return 0;
            *exif=integer(p+8,4,t->little);
        } else if (!main && tag==0x927c) {
            if (integer(p+2,2,t->little)==7) {
                out->note_size=integer(p+4,4,t->little);
                out->note_offset=integer(p+8,4,t->little);
            }
        } else if (!(main && tag==0x10f)) out->non_replaced++;
    }
    if (!load(t->io,t->base+out->start+count*12,4)) return 0;
    out->next=integer(t->io->buf,4,t->little);
    return 1;
}
/* Retain indirect values at their original TIFF-relative offsets. Only Make,
 * ExifIFDPointer and MakerNote need replacement in the derivative. */
static int new_table(struct tiff *t,const struct ifd *original,int main,U make,U note,U exif) {
    struct io *io=t->io;
    U added=main?2:1, old=0, replacement=0;
    store(io->buf,2,original->non_replaced+added,t->little);
    if (!emit(io,2)) return 0;
    while (old<original->count || replacement<added) {
        U tag=65536, wanted=65536;
        if (replacement<added) wanted=main?(replacement?0x8769:0x10f):0x927c;
        if (old<original->count) {
            if (!load(io,t->base+original->start+old*12,12)) return 0;
            tag=integer(io->buf,2,t->little);
        }
        if (wanted<=tag) {
            store(io->buf,2,wanted,t->little);
            store(io->buf+2,2,main?(replacement?4:2):7,t->little);
            store(io->buf+4,4,main?(replacement?1:6):sizeof maker_note,t->little);
            store(io->buf+8,4,main?(replacement?exif:make):note,t->little);
            replacement++;
        }
        if (tag<=wanted) old++;
        if (!emit(io,12)) return 0;
    }
    store(io->buf,4,original->next,t->little);
    return emit(io,4);
}
static int rewrite_exif(struct io *io,U pos,U length,const struct marker *marker) {
    if (length<18 || !load(io,pos+10,8)) return 0;
    struct tiff t={io,pos+10,length-10,io->buf[0]=='I'};
    if (!(t.little?io->buf[1]=='I':io->buf[0]=='M' && io->buf[1]=='M') ||
        integer(io->buf+2,2,t.little)!=42) return 0;
    struct ifd primary,details;
    U exif=0, first=integer(io->buf+4,4,t.little);
    if (!table(&t,first,1,&primary,&exif) || !table(&t,exif,0,&details,&exif)) return 0;
    first=(t.size+1)&~1u;
    U main_size=6+12*(primary.non_replaced+2), detail_size=6+12*(details.non_replaced+1);
    U growth=main_size+detail_size+6+sizeof maker_note;
    int reuse=(first+growth+8>65535);
    if (reuse) {
        /* Factory files may fill APP1. The Nikon note is being replaced,
         * so its own storage can hold the new directories and pair ID.
         * Leave all other offsets (including MPF images) intact. */
        first=details.note_offset;
        if (first<8 || (first&1) || first>t.size || details.note_size>t.size-first ||
            growth>details.note_size || !load(io,t.base+first,7) ||
            number(io->buf)!=FOUR('N','i','k','o') || io->buf[4]!='n' ||
            io->buf[5]!=0 || io->buf[6]!=2) return 0;
        const struct ifd *dirs[]={&primary,&details};
        for (U i=0;i<2;i++) {
            const struct ifd *d=dirs[i];
            if ((first<d->start+12*d->count+4 && first+growth>d->start-2) ||
                (d->next>=first && d->next<first+growth)) return 0;
        }
    }
    U second=first+main_size, make=second+detail_size, note=make+6;
    U size=reuse?length-2:first+growth+8;
    if (!load(io,pos,18)) return 0;
    store(io->buf+2,2,size,0); store(io->buf+14,4,first,t.little);
    if (!emit(io,18) || !copy_range(io,pos+18,reuse?first-8:length-18)) return 0;
    io->buf[0]=0;
    if (!reuse && (t.size&1) && !emit(io,1)) return 0;
    if (!new_table(&t,&primary,1,make,note,second) || !new_table(&t,&details,0,make,note,second)) return 0;
    if (!render(io,(const B *)"Apple",6) || !emit(io,6) || !render(io,maker_note,sizeof maker_note)) return 0;
    for (U i=0;i<36;i++) io->buf[NOTE_ID+i]=marker->id[i];
    if (!emit(io,sizeof maker_note)) return 0;
    return !reuse || copy_range(io,t.base+first+growth,t.size-first-growth);
}

__attribute__((section(".cover")))
int live_cover(int src,int dst,B *scratch,const struct marker *marker) {
    struct io workspace={src,dst,scratch,0}, *io=&workspace;
    U length,existing;
    if (!scratch || src<0 || dst<0 || src==dst || !valid_id(marker) ||
        !file_length(src,&length) || !file_length(dst,&existing) || existing || length<8 ||
        length>0x7fffffffu || !load(io,length-2,2) || integer(io->buf,2,0)!=0xffd9 ||
        !load(io,0,2) || integer(io->buf,2,0)!=0xffd8) return 0;
    U exif=0,span=0;
    for (U p=2;;) {
        if (length-p<4 || !load(io,p,4) || io->buf[0]!=255) return 0;
        U kind=io->buf[1], n=2+integer(io->buf+2,2,0);
        if (kind==255) {p++; continue;}
        if (n<4 || n>length-p || kind==0 || kind==0xd9) return 0;
        if (kind==0xda) break;
        if (kind==0xe1 && n>=10) {
            if (!load(io,p+4,6)) return 0;
            if (number(io->buf)==FOUR('E','x','i','f') && !io->buf[4] && !io->buf[5]) {
                if (exif) return 0;
                exif=p; span=n;
            }
        }
        p+=n;
    }
    if (exif) return copy_range(io,0,exif) && rewrite_exif(io,exif,span,marker) &&
                     copy_range(io,exif+span,length-exif-span);
    if (!copy_range(io,0,2) || !render(io,plain_exif,sizeof plain_exif)) return 0;
    for (U i=0;i<36;i++) io->buf[COVER_ID+i]=marker->id[i];
    return emit(io,sizeof plain_exif) && copy_range(io,2,length-2);
}

/* The card task owns the two empty staging files. It may publish the pair
 * only after this function succeeds and both closes have been acknowledged. */
struct pair_job {
    int photo,movie,cover_stage,movie_stage;
    U display_index;
    struct marker marker;
};
__attribute__((section(".pair")))
int live_pair(struct pair_job *job,B *scratch) {
    if (!job || !scratch) return 0;
    int fds[4]={job->photo,job->movie,job->cover_stage,job->movie_stage};
    for(U i=0;i<4;i++) {
        if(fds[i]<0) return 0;
        for(U j=0;j<i;j++) if(fds[j]==fds[i]) return 0;
    }
    U length;
    if(!file_length(job->cover_stage,&length) || length ||
       !file_length(job->movie_stage,&length) || length) return 0;
    return live_frame_time(job->movie,job->display_index,scratch,&job->marker) &&
           live_identifier(job->photo,job->movie,scratch,&job->marker) &&
           live_movie(job->movie,job->movie_stage,scratch,&job->marker) &&
           live_cover(job->photo,job->cover_stage,scratch,&job->marker);
}

typedef int (*Open)(const char *,U,U);
typedef int (*Close)(int);
typedef int (*Rename)(const char *,const char *);
typedef int (*Remove)(const char *);
typedef int (*Resolve)(U,void *);
#define OPEN ((Open)0x102c89c5)
#define CLOSE ((Close)0x102c89ef)
#define RENAME ((Rename)0x102c8b25)
#define REMOVE ((Remove)0x102c8b4b)
#define RESOLVE ((Resolve)0x10362027)
struct config { B *(*get)(void); U frame,take,epoch,take_epoch,watch,workspace,owner; };
struct ticket {volatile U *frame,*take,*epoch,*take_epoch,*watch; U selection,generation,mount,serial,photo,clip;};
struct ownership {U live,names,descriptors,mount,photo; int fd[4];};
static void barrier(void) { __asm__ volatile("dmb ish" ::: "memory"); }
static int current(const struct ticket *t) {
    barrier();
    if (*t->epoch!=t->mount || *t->take_epoch!=t->mount ||
        *t->frame!=t->selection || *t->take!=t->generation) return 0;
    barrier();
    U fmt=t->take[2];
    if ((fmt&~0x100u)!=1 && (fmt&~0x100u)!=2) return 0;
    if (t->watch[0]!=t->selection || t->watch[1]!=t->generation || t->watch[14]!=t->selection ||
        t->watch[17]!=t->photo || t->watch[18]!=t->serial ||
        t->frame[1]!=t->photo || t->frame[2]!=t->clip || t->take[1]!=t->clip) return 0;
    barrier();
    return *t->frame==t->selection && *t->take==t->generation && *t->epoch==t->mount;
}
struct path {char name[32];U length;};
static int open_source(U key,int movie,const volatile char *expected) {
    U folder=(key>>19)&1023,number=(key>>5)&16383;
    struct path path={0};
    if ((key&15)!=(movie?6u:0u) || ((key>>29)&3) || folder<100 || folder>999 || !number || number>9999 ||
        RESOLVE(key,&path)!=0x04370080 || path.length!=29 || path.name[29] || path.name[25]!='.') return -1;
    const char *ext=movie?"MP4":"JPG";
    for(U i=0;i<3;i++) if(path.name[26+i]!=ext[i]) return -1;
    if(expected) for(U i=0;i<=29;i++) if(path.name[i]!=expected[i]) return -1;
    return OPEN(path.name,0,0);
}
static void output_name(char *name,U key,const char *ext) {
    memcpy(name,"A:\\DCIM\\P",9);
    key>>=5;
    for(int i=15;i>=9;i--) {name[i]="0123456789ABCDEF"[key&15]; key>>=4;}
    name[16]='.'; memcpy(name+17,ext,4);
}
static int close_slot(struct ownership *o,U slot,const struct ticket *t) {
    if (!(o->descriptors&(1u<<slot))) return 1;
    if (*t->epoch!=o->mount || CLOSE(o->fd[slot])!=0) return 0;
    o->descriptors&=~(1u<<slot);
    return 1;
}
/* Only the serial card task enters. A failed close or ambiguous rename leaves
 * ownership recorded; a new card must never be cleaned via names from the old one. */
__attribute__((section(".publish")))
int live_publish_pair(const struct config *cfg,U selection,U generation,U frame_index) {
    if(!cfg || !selection || !generation || ((selection|generation)&1) || frame_index>=1440) return 0;
    B *state=cfg->get();
    if(!state) return 0;
    struct ownership *o=(struct ownership *)(state+cfg->owner);
    if(o->live) return 0;
    struct ticket t={(U *)(state+cfg->frame),(U *)(state+cfg->take),(U *)(state+cfg->epoch),
                     (U *)(state+cfg->take_epoch),(U *)(state+cfg->watch),selection,generation,0,0,0,0};
    t.mount=*t.epoch; t.serial=t.watch[18]; t.photo=t.frame[1]; t.clip=t.frame[2];
    if(!t.serial || !current(&t)) return 0;
    o->live=1; o->names=0; o->descriptors=0; o->mount=t.mount; o->photo=t.photo;
    char names[4][24];
    output_name(names[0],t.photo,"TJP"); output_name(names[1],t.photo,"TMV");
    output_name(names[2],t.photo,"JPG"); output_name(names[3],t.photo,"MOV");
    int complete=0;
    for(U i=0;i<4;i++) {
        if(!current(&t)) goto cleanup;
        int fd=i<2?open_source(i?t.clip:t.photo,i,i?0:(const volatile char *)(t.watch+2)):OPEN(names[i-2],0x101,0);
        if(fd<0) goto cleanup;
        o->fd[i]=fd; o->descriptors|=1u<<i;
        if(i>=2) o->names|=1u<<(i-2);
    }
    struct pair_job job={o->fd[0],o->fd[1],o->fd[2],o->fd[3],frame_index,{0,{0}}};
    if(!current(&t) || !live_pair(&job,state+cfg->workspace)) goto cleanup;
    for(U i=0;i<4;i++) if(!close_slot(o,i,&t)) return 0;
    for(U i=2;i<4;i++) {
        if(!current(&t)) goto cleanup;
        int fd=OPEN(names[i],0x101,0);
        if(fd<0) goto cleanup;
        o->fd[i]=fd; o->descriptors|=1u<<i; o->names|=1u<<i;
        if(!close_slot(o,i,&t)) return 0;
    }
    /* Commit MOV first, then the cover that an importer will present. */
    for(int i=1;i>=0;i--) {
        if(!current(&t)) goto cleanup;
        if(RENAME(names[i],names[i+2])<0) return 0;
        o->names&=~(1u<<i);
    }
    if(!current(&t)) goto cleanup;
    complete=1; o->names=0;
    cleanup:
    if(*t.epoch!=o->mount) return 0;
    for(U i=0;i<4;i++) if(!close_slot(o,i,&t)) return 0;
    for(U i=0;i<4;i++) if(o->names&(1u<<i)) {
        if(*t.epoch!=o->mount || REMOVE(names[i])<0) return 0;
        o->names&=~(1u<<i);
    }
    o->live=0;
    return complete;
}

#ifdef WL_LINK_STATE
/* One worker writes a record after publication. A separate playback caller
 * may read it. Neither shares descriptors or scratch space with the other. */
struct link_record { U magic,photo,clip,format; B id[36]; U checksum; };
struct link_lane { U busy,mount; int fd[2]; };
struct link_stamp { U selection,take; };
struct link_book { struct link_stamp shutter,edit; struct link_lane writer,reader; };
struct link_source { U frame,take,epoch,watch,mark; };
static const struct link_source shutter_link={WL_SHUTTER_FRAME,WL_TAKE,WL_TAKE_EPOCH,WL_SHUTTER_AUTO,WL_SHUTTER_MARK};
static const struct link_source edit_link={WL_FRAME_SAVE,WL_PLAY_TAKE,WL_PLAY_EPOCH,WL_AUTO,WL_PAIR_MARK};
_Static_assert(sizeof(struct link_book)==WL_LINK_GUI_BUFFER-WL_LINK_STATE,"link state");
static volatile U *field(B *s,U offset) { return (volatile U *)(s+offset); }
static U link_checksum(const struct link_record *r) {
    U sum=2166136261u;
    const B *p=(const B *)r;
    for(U i=0;i<offsetof(struct link_record,checksum);i++) sum=(sum^p[i])*16777619u;
    return sum;
}
static int link_close(struct link_lane *l,volatile U *epoch) {
    for(U i=0;i<2;i++) if(l->fd[i]>=0) {
        if(*epoch!=l->mount || CLOSE(l->fd[i])) return 0;
        l->fd[i]=-1;
    }
    return 1;
}
static int link_begin(struct link_lane *l,volatile U *epoch) {
    if(l->busy==1 || (l->busy==2 && !link_close(l,epoch))) return 0;
    l->busy=1; l->mount=*epoch; l->fd[0]=l->fd[1]=-1;
    return 1;
}
static int link_end(struct link_lane *l,volatile U *epoch) {
    int closed=link_close(l,epoch);
    l->busy=closed?0:2;
    return closed && *epoch==l->mount;
}
static int link_digest(struct link_lane *l,volatile U *epoch,const struct link_record *r,B *buf,struct marker *m) {
    if(*epoch!=l->mount || (l->fd[0]=open_source(r->photo,0,0))<0 || *epoch!=l->mount ||
       (l->fd[1]=open_source(r->clip,1,0))<0 || !live_identifier(l->fd[0],l->fd[1],buf,m)) return 0;
    return link_close(l,epoch) && *epoch==l->mount;
}
static void link_name(char *name,U photo) {output_name(name,photo,"WLL"); name[8]='R';}
static int published_link(B *s,const struct link_source *source,const struct link_record *r,U sel,U gen,U mount) {
    volatile U *frame=field(s,source->frame), *take=field(s,source->take),
               *watch=field(s,source->watch), *mark=field(s,source->mark);
    barrier();
    U kind=r->format&~0x100u;
    return sel && gen && !((sel|gen)&1) && kind<=2 && take[0]==gen && take[1]==r->clip &&
           take[2]==r->format && frame[0]==sel && frame[1]==r->photo && frame[2]==r->clip &&
           watch[0]==sel && watch[1]==gen && watch[14]==sel && watch[17]==r->photo &&
           (kind==1 || watch[15]==sel) && (kind==0 || (mark[3]==sel && mark[4]==gen)) &&
           *field(s,source->epoch)==mount && *field(s,WL_CARD_EPOCH)==mount;
}
static int store_link(B *s,const struct link_source *source,struct link_stamp *stamp,struct link_lane *l) {
    volatile U *frame=field(s,source->frame), *take=field(s,source->take), *epoch=field(s,WL_CARD_EPOCH);
    U sel=frame[0],gen=take[0],mount=*epoch;
    if(stamp->selection==sel && stamp->take==gen) return 0;
    struct link_record r={FOUR('W','L','L','1'),frame[1],frame[2],take[2],{0},0};
    if(!published_link(s,source,&r,sel,gen,mount) || !link_begin(l,epoch)) return 0;
    struct marker m;
    char name[21]; link_name(name,r.photo);
    int ok=0;
    if(l->mount==mount && link_digest(l,epoch,&r,s+WL_WORKSPACE,&m) && published_link(s,source,&r,sel,gen,mount)) {
        memcpy(r.id,m.id,sizeof r.id); r.checksum=link_checksum(&r);
        l->fd[0]=OPEN(name,0x101,0);
        memcpy(s+WL_WORKSPACE,&r,sizeof r);
        ok=l->fd[0]>=0 && *epoch==mount && transfer(WRITE,l->fd[0],s+WL_WORKSPACE,sizeof r);
    }
    if(!link_end(l,epoch) || !ok) return 0;
    stamp->selection=sel; stamp->take=gen;
    return 1;
}
int live_store_link(B *s) {
    if(!s) return 0;
    struct link_book *book=(void *)(s+WL_LINK_STATE);
    int shutter=store_link(s,&shutter_link,&book->shutter,&book->writer);
    int edit=store_link(s,&edit_link,&book->edit,&book->writer);
    return shutter || edit;
}
U live_read_link(B *s,U photo,U *pref) {
    if(!s || !pref || !photo || (photo&15)) return 0;
    struct link_book *book=(void *)(s+WL_LINK_STATE);
    struct link_lane *l=&book->reader;
    volatile U *epoch=field(s,WL_CARD_EPOCH);
    if(!link_begin(l,epoch)) return 0;
    struct link_record r;
    struct marker m;
    char name[21]; link_name(name,photo);
    U size,clip=0;
    l->fd[0]=OPEN(name,0,0);
    B *buf=s+WL_LINK_GUI_BUFFER;
    if(l->fd[0]>=0 && file_length(l->fd[0],&size) && size==sizeof r && seek_to(l->fd[0],0) &&
       transfer(READ,l->fd[0],buf,sizeof r) && link_close(l,epoch)) {
        memcpy(&r,buf,sizeof r);
        if(r.magic==FOUR('W','L','L','1') && r.photo==photo && (r.format&~0x100u)<=2 &&
           r.checksum==link_checksum(&r) && link_digest(l,epoch,&r,buf,&m)) {
            clip=r.clip;
            for(U i=0;i<sizeof r.id;i++) if(r.id[i]!=m.id[i]) {clip=0;break;}
        }
    }
    if(!link_end(l,epoch) || !clip) return 0;
    *pref=r.format;
    return clip;
}
#endif
