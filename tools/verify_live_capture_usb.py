"""Record a short clip to a Z30 card starting in photo mode, using normal Nikon PTP operations."""
import argparse
import json
import time
from pathlib import Path

import ptp_timing as ptp
from inspect_camera_usb import device_info, scalar_descriptor

OK, BUSY = 0x2001, 0x2019
SELECTOR, LIVE, MOVIE_BLOCK = 0xd1a6, 0xd1a2, 0xd0a4


def set_selector(dev, value):
    command = ptp.command(14)  # ExecuteCommandWithDataToWrite
    command.SetUnsignedIntegerValue(ptp.OPCODE, 0x1016)
    params = ptp.cc.CreateObject(ptp.typ.PortableDevicePropVariantCollection,
                                 interface=ptp.api.IPortableDevicePropVariantCollection)
    param = ptp.api.tag_inner_PROPVARIANT()
    param.vt = 19
    ptp.ctypes.c_ulong.from_address(ptp.ctypes.addressof(param)+8).value = SELECTOR
    params.Add(ptp.ctypes.pointer(param))
    command.SetIPortableDevicePropVariantCollectionValue(ptp.PARAMS,params)
    command.SetUnsignedLargeIntegerValue(ptp.TOTAL,1)
    reply = ptp.send(dev,command)
    context = reply.GetStringValue(ptp.CONTEXT)
    try:
        command = ptp.command(16)  # WriteData
        command.SetStringValue(ptp.CONTEXT,context)
        command.SetUnsignedIntegerValue(ptp.key(ptp.MTP,1010),1)
        command.SetBufferValue(ptp.DATA,(ptp.ctypes.c_ubyte*1)(value),1)
        sent = ptp.send(dev,command).GetUnsignedIntegerValue(ptp.key(ptp.MTP,1011))
    finally:
        code = ptp.end_transfer(dev,context)
    if sent != 1 or code != OK:
        raise RuntimeError(f'Selector transfer wrote {sent} bytes, response {code:#06x}')


def verify(dev, report):
    def read(op,*params):
        code,data,_ = ptp.mtp(dev,op,params)
        if code != OK:
            raise RuntimeError(f'Read {op:#06x} returned {code:#06x}')
        return data
    def property_info(key,expected=None):
        for _ in range(25):
            code,data,_ = ptp.mtp(dev,0x1014,(key,))
            if code == OK:
                value = scalar_descriptor(data)
                if int(value['property'],16) != key:
                    raise ValueError('Wrong property in camera reply')
                if expected is None or value['current'] == expected:
                    return value
                observed = hex(value['current'])
            elif code == BUSY:
                observed = 'busy'
            else:
                raise RuntimeError(f'Read property {key:#06x} returned {code:#06x}')
            time.sleep(.2)
        raise RuntimeError(f'Property {key:#06x} timed out (last reply {observed}, expected {expected})')
    def command(label,op,*params):
        code,_,_ = ptp.mtp(dev,op,params,read=False)
        report['operations'].append([label,hex(code)])
        if code != OK:
            raise RuntimeError(f'{label}: {code:#06x}')
    identity = device_info(read(0x1001))
    report.update(model=identity['model'],firmware=identity['firmware'],operations=[])
    if (identity['model'],identity['firmware']) != ('Z 30','V1.20'):
        raise RuntimeError('Expected a Z30 C1.20')
    selector = property_info(SELECTOR)
    report['initial_selector'] = selector
    if selector['current'] != 0 or selector['writable'] or property_info(LIVE)['current']:
        raise RuntimeError('Expected an idle camera in photo mode with body control')
    sids = ptp.handles(read(0x1004))
    def objects():
        return {(s,h) for s in sids for h in ptp.handles(read(0x1007,s,0,0))}
    before = objects()
    if not sids:
        raise RuntimeError('No card reported')
    changed = remote = application = live = recording = False
    cleanup_errors = []
    try:
        remote = True
        command('take remote control',0x90c2,1)
        ready = property_info(SELECTOR)
        if not ready['writable'] or 1 not in ready.get('allowed',[]):
            raise RuntimeError('Camera does not permit video selection')
        changed = True
        set_selector(dev,1)
        property_info(SELECTOR,1)
        report['video_selector_readback'] = 1
        report['prohibit_before_live_view'] = property_info(MOVIE_BLOCK)['current']
        if report['prohibit_before_live_view'] & (1 << 14):
            if '0x9435' not in identity['operations']:
                raise RuntimeError('Camera requires application mode but does not advertise its command')
            application = True
            command('enter recording application mode',0x9435,1)
        live = True
        command('start live view',0x9201)
        property_info(LIVE,1)
        property_info(MOVIE_BLOCK,0)
        report['recording_prohibit_at_start'] = 0
        recording = True
        command('start card recording',0x920a)
        time.sleep(2)
        command('stop card recording',0x920b)
        recording = False
        time.sleep(1)
    finally:
        def restore(label,fn):
            try:
                fn()
            except Exception as exc:
                cleanup_errors.append(f'{label}: {exc}')
        if recording:
            restore('end recording',lambda:command('cleanup stop',0x920b))
        if live:
            restore('end live view',lambda:command('end live view',0x9202) if property_info(LIVE)['current'] else None)
            restore('confirm live view ended',lambda:property_info(LIVE,0))
        if application:
            restore('leave recording application mode',lambda:command('leave recording application mode',0x9435,0))
        if changed:
            restore('restore selector',lambda:set_selector(dev,0) if property_info(SELECTOR)['current'] else None)
            restore('confirm photo selector',lambda:property_info(SELECTOR,selector['current']))
        if remote:
            restore('release remote control',lambda:command('release remote control',0x90c2,0))
        report['cleanup_errors'] = cleanup_errors
        report['final_selector'] = property_info(SELECTOR)
        report['final_live_view'] = property_info(LIVE)['current']
    if cleanup_errors or report['final_selector'] != selector or report['final_live_view']:
        raise RuntimeError('The original selector or live-view state was not confirmed')
    for _ in range(10):
        movies = []
        for sid,h in objects()-before:
            _,size,name = ptp.object_info(read(0x1008,h))
            suffix = Path(name).suffix.lower()
            if suffix in ('.mov','.mp4') and size:
                movies.append((h,size,name,suffix))
        if movies:
            break
        time.sleep(.5)
    if len(movies) != 1:
        raise RuntimeError(f'Expected exactly one new card movie, found {len(movies)}')
    h,size,name,suffix = movies[0]
    data = read(0x1009,h)
    if len(data) != size:
        raise RuntimeError('Downloaded size differs from card object')
    return name, suffix, data


def verify_download(report, out, name, suffix, data):
    dest = out/('camera-test'+suffix)
    with dest.open('xb') as f:
        f.write(data)
    import av
    with av.open(str(dest)) as clip:
        frames = list(frame.pts for frame in clip.decode(video=0))
        report['movie'] = dict(card_name=name,local=dest.name,bytes=len(data),frames=len(frames),
                               duration_seconds=clip.duration/av.time_base if clip.duration else None)
        if len(frames)<2 or frames[-1] == frames[0]:
            raise RuntimeError('Test movie has no advancing video frames')


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--record',action='store_true',required=True)
    p.add_argument('--output-dir',type=Path,required=True)
    args = p.parse_args()
    found = [d for d in ptp.devices() if 'vid_04b0' in d.lower()]
    if len(found) != 1:
        p.error('Connect one Nikon camera')
    args.output_dir.mkdir(parents=True,exist_ok=False)
    dev = ptp.cc.CreateObject(ptp.api.PortableDevice,interface=ptp.api.IPortableDevice)
    dev.Open(found[0],ptp.values())
    report = {'body_playback_after_usb_close': 'not observed'}
    try:
        try:
            download = verify(dev,report)
        finally:
            try:
                dev.Close()
                report['device_session_closed'] = True
            except Exception as exc:
                report['device_session_closed'] = False
                report['device_close_error'] = str(exc)
                raise
        verify_download(report,args.output_dir,*download)
    except Exception as exc:
        report['error'] = str(exc)
        raise
    finally:
        (args.output_dir/'recording.json').write_text(json.dumps(report,indent=2),encoding='utf-8')
        print(json.dumps(report,indent=2))


if __name__ == '__main__':
    main()
