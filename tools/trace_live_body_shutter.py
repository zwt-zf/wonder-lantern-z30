"""Observe a physical half/full/release sequence in the stock Z30 emulator."""
import json
import struct


def trace_editor_exit(session, report, write, from_card=False, rejected=False):
    """Exercise exit contacts after opening a card-backed edit or a modeled edit."""
    def call(fn,*args):
        return int(session.input(fn,list(args))['registers']['r0'],16)
    def word(address):
        return int.from_bytes(session.remote.memory(address,4),'little')
    functions = report['features']['shutter_sound']['functions']
    if not call(int(functions['ensure'],16)):
        raise RuntimeError('Missing extension state')
    state = call(int(functions['live_state'],16))
    arm = int(functions['live_arm'],16)
    receiver = 0x1005dcb0
    sample = word(0x101e36f0)-0x74-0x3c
    checks = []
    cases=(('K',1,2,2),('half shutter',0,0x80000000,0))
    if from_card:
        if word(state)!=(0 if rejected else 3) or word(state+12) or session.remote.memory(state+39,1)!=bytes(1):
            raise RuntimeError('Unexpected Live state after opening the cold-card movie from Off')
        cases=(('K',1,2,0),('K again',1,2,0))
    pages=[]
    for name,index,mask,prior in cases:
        address = sample+4*index
        initial = word(address)
        if initial & mask:
            raise RuntimeError(f'{name} was already held')
        if not from_card:
            write(state+39,bytes([prior]))
            call(arm,state,3)
        if word(state)!=(0 if rejected or name=='K again' else 3):
            raise RuntimeError(f'Unexpected edit state before {name}')
        def capture(remote,regs):
            event = int(regs['r1'],16)
            return dict(words=list(struct.unpack('<5I',remote.memory(event+4+20*index,20))),
                        receiver=regs['r2'])
        try:
            for down in (True,False):
                write(address,struct.pack('<I',initial|mask if down else initial))
                result = session.input(0x101e35d4,[1],observe=(receiver,),capture=capture)
                expected = [mask,0,mask,mask,0] if down else [0,mask,mask,0,mask]
                matched = [h for h in result['observations'] if h['pc']==hex(receiver)
                           and [v & mask for v in h['words']]==expected]
                if not result['completed'] or not matched or word(state)!=prior or word(state+12):
                    raise RuntimeError(f'{name} did not cancel cleanly at original input receiver')
                checks.append(dict(key=name,down=down,original_event=expected,
                                   receiver=matched[0]['receiver'],armed=word(state)))
        finally:
            write(address,struct.pack('<I',initial))
        if from_card:
            session.run_for(2)
            pages.append(dict(key=name,page=hex(call(0x1046109a)),armed=word(state),
                              selected=hex(call(0x10465984,0x3d10))))
            session.frame('04-after-playback-key' if name=='K' else '05-after-second-press')
    result=dict(entry='cold-card Retouch' if from_card else 'modeled pending edit',
                stock_input_receiver=hex(receiver),checks=checks)
    if from_card:
        result['after_each_press']=pages
    (session.out/'cancel-input.json').write_text(json.dumps(result,indent=2))


def trace_queued_contacts(session, state, write, packed=False):
    """Drive the red worker's four requests independently of recorder readiness."""
    previous = 0
    transitions = []
    report = dict(movie_started=False, selector=session.input(0x10351876,[])['registers']['r0'],
                  g2=session.input(0x101990a0,[0x117a])['registers']['r0'],transitions=transitions)
    receiver = 0x1005dcb0
    def snapshot(remote, regs):
        event = int(regs['r1'],16)
        return dict(contacts=list(struct.unpack('<5I',remote.memory(event+4,20))),receiver=regs['r2'])
    try:
        for mask in (0x80000000,0xc0000000,0xc0000000,0x80000000,0):
            if packed:
                write(state+36,bytes([mask>>24]))
            else:
                write(state+16,struct.pack('<I',mask))
            mark = len(session.audit)
            response = session.input(0x101e38fc,[1],observe=(receiver,),capture=snapshot)
            expected = [mask,previous,mask^previous,mask & ~previous,previous & ~mask]
            hits = [h for item in session.audit[mark:] for h in item.get('observations',())
                    if h['pc']==hex(receiver)]
            if not any([v & 0xc0000000 for v in h['contacts']]==expected for h in hits):
                # InitTask can reach its idle checkpoint repeatedly while the
                # separately scheduled switch task has not had a time slice.
                try:
                    session.run_to(receiver,seconds=12)
                except RuntimeError as error:
                    report['receiver_wait'] = str(error)
                else:
                    hits.append(snapshot(session.remote,session.remote.registers()))
            matched = [h for h in hits if [v & 0xc0000000 for v in h['contacts']]==expected]
            queued = bool(matched)
            if not queued:
                # Independent control: exercise the same calculator and
                # receiver even if the firmware did not schedule a scan.
                direct = session.input(0x101e35d4,[1],observe=(receiver,),capture=snapshot)
                matched = [h for h in direct['observations'] if h['pc']==hex(receiver)
                           and [v & 0xc0000000 for v in h['contacts']]==expected]
            actual = (session.remote.memory(state+37,1)[0] << 24 if packed else
                      int.from_bytes(session.remote.memory(state+20,4),'little'))
            transitions.append(dict(request=mask,applied=actual,matched=bool(matched),
                                    queue_return=response['registers']['r0'],queued_delivery=queued,
                                    receiver=matched[0]['receiver'] if matched else None,
                                    contacts=matched[0]['contacts'] if matched else None))
            if actual != mask or not matched:
                raise RuntimeError('Stock switch task did not deliver the requested shutter transition')
            previous = mask
        if not all(t['queued_delivery'] for t in transitions):
            raise RuntimeError('Shutter transitions required an explicit scanner diagnostic')
    finally:
        if packed:
            write(state+36,bytes(1))
        else:
            write(state+16,bytes(4))
        (session.out/'queued-contacts.json').write_text(json.dumps(report,indent=2))


def trace_shutter(session, report):
    def word(address):
        return int.from_bytes(session.remote.memory(address, 4), 'little')

    def read(address, *args):
        return int(session.input(address, list(args))['registers']['r0'], 16)

    switches = []
    for address, name in ((0x1072e770, b'ID_SW0_RELEASE_HALF'), (0x1072e798, b'ID_SW0_RELEASE_ON')):
        if session.remote.memory(address, len(name) + 1) != name + b'\0':
            raise ValueError('Unexpected C1.20 shutter switch table')
        switches.append(word(address + 36))
    half, full = switches
    sample = word(0x101e36f0) - 0x74 - 0x3c
    original = word(sample)
    if (half, full) != (0x80000000, 0x40000000) or original & (half | full):
        raise ValueError('Expected both stock shutter contacts to be released')
    result = dict(selector=read(0x10351876), remote=read(0x10348b18),
                  g2=read(0x101990a0, 0x117a), transitions=[])
    report['body_shutter'] = result
    if result['selector'] != 1 or result['remote'] != 0 or result['g2'] != 0:
        raise ValueError('Expected body video selection with the shutter assigned to take photos')

    points = (0x101e3392, 0x10058dcc, 0x1005dcb0, 0x1005cf24, 0x1005cfa0,
              0x100855d2, 0x1008c9be, 0x1020a630, 0x10153348, 0x10153314)
    def capture(remote, regs):
        pc = int(regs['r15'], 16)
        if pc == 0x1005dcb0:
            event = int(regs['r1'], 16)
            return dict(receiver=regs['r2'], contacts=list(struct.unpack('<5I', remote.memory(event+4, 20))))
        return {}

    def contacts(value):
        data = struct.pack('<I', value)
        if session.remote.command(f'M{sample:x},4:' + data.hex()) != 'OK':
            raise RuntimeError('The simulated shutter contact did not change')

    try:
        for label, bits in (('half', half), ('full', half | full), ('hold', half | full),
                            ('lift_full', half), ('release', 0)):
            previous = word(sample)
            contacts(original | bits)
            mark = len(session.audit)
            session.input(0x101e35d4, [1], observe=points, capture=capture)
            session.run_to(0x100531bc, observe=points, capture=capture)
            hits = [hit for entry in session.audit[mark:] for hit in entry.get('observations', [])]
            scan = next((h for h in hits if h['pc'] == '0x101e3392' and
                         int(h['registers']['r1'],16) == (original | bits) and
                         int(h['registers']['r2'],16) == previous), None)
            result['transitions'].append(dict(label=label, sampled=scan is not None,
                hits=[dict(pc=h['pc'], r0=h['registers']['r0'], r1=h['registers']['r1'],
                           **{k:h[k] for k in ('receiver','contacts') if k in h}) for h in hits]))
            if scan is None:
                raise RuntimeError(f'No matching stock shutter scan for {label}')
    finally:
        contacts(original)
