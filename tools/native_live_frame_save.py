"""Run C1.20's movie-player still-image job with modeled media and DCF allocation."""
import io
import struct
from contextlib import ExitStack

from unicorn import UC_HOOK_CODE
from unicorn.arm_const import (UC_ARM_REG_LR, UC_ARM_REG_PC, UC_ARM_REG_R0,
                               UC_ARM_REG_R1, UC_ARM_REG_R2, UC_ARM_REG_R3, UC_ARM_REG_SP)

from native_runtime import Context, RAM
from z30_extensions.features import live_frame_save as frame
try:
    from z30_extensions.features.sound_layout import STATE_ANCHOR, MAGIC, SUCCESS
except ModuleNotFoundError as exc:
    if exc.name != 'z30_extensions.features.sound_layout':
        raise
    from z30_extensions.features.menu.layout import STATE_ANCHOR, MAGIC, SUCCESS


class FrameSave:
    def __init__(self, guest, report, initialized=True, existing_menu=None):
        self.guest = guest
        self.output = RAM + 0xc1000
        self.handle = RAM + 0xc2000
        live = report['features']['live_capture_trial']
        menu_base = RAM if existing_menu is None else existing_menu
        self.record = menu_base + live['state_offset'] + live['frame_save']['record_offset']
        guest.map(0xc2900000, 0x12000)
        self.callback_slot = guest.stock.words(0x1021f17c, 1)[0] - 12
        guest.map(self.callback_slot, 32)
        self.decode_request, = guest.stock.words(0x10519ecc,1)
        guest.map(self.decode_request,32)
        if existing_menu is None:
            self.word(STATE_ANCHOR + 16, RAM if initialized else 0)
            self.word(RAM + 56, MAGIC)
        # The player reads these dimensions to prepare the native image job.
        guest.u.mem_write(self.handle, struct.pack('<3H', 0, 360, 640))
        self.stubs = {
            0x104e51e8: 0, 0x10141aa8: 0, 0x103a220a: 1,
            0x103a261a: 0, 0x101993de: 0, 0x10211a0a: 0, 0x1021ae6a: 0,
            0x10219c56: 0, 0x104e69d6: self.handle,
            0x10199bb0: 0, 0x10199baa: 0,  # single-threaded firmware mutexes
        }
        for address in (*self.stubs, 0x10519b52, 0x1036297a, frame.SUBMIT, 0x10221a38):
            guest.u.hook_add(UC_HOOK_CODE, self.service, begin=address, end=address)

    def word(self, address, value):
        self.guest.u.mem_write(address, struct.pack('<I', value))

    def service(self, cpu, address, size, unused):
        if address == 0x101993de and cpu.reg_read(UC_ARM_REG_R0) in self.guest.properties:
            return  # run the stock getter for explicitly initialized properties
        result = self.stubs.get(address, 0)
        if address == 0x10519b52:
            first,last,_pixels=struct.unpack('<3I',cpu.mem_read(self.decode_request+16,12))
            if first!=last or first!=self.ordinal:
                raise ValueError('Original still decoder requested a different frame')
            self.decode_ordinals.append(first)
            if self.decode_frame:
                self.decode_frame(first)
            if self.after_request:
                self.after_request()
            cpu.reg_write(UC_ARM_REG_R0,self.next_ordinal)
            cpu.reg_write(UC_ARM_REG_LR,0x10519b57)
            cpu.reg_write(UC_ARM_REG_PC,0x104e6ad7)
            return
        elif address == 0x1036297a:
            output, = struct.unpack('<I', cpu.mem_read(cpu.reg_read(UC_ARM_REG_SP), 4))
            cpu.mem_write(output, struct.pack('<4I', self.count, self.files, self.cover, 0))
            result = SUCCESS if self.allocated else SUCCESS + 2
        elif address == frame.SUBMIT:
            self.submitting_sequence, = struct.unpack('<I', cpu.mem_read(self.record, 4))
            return  # execute stock registration, including the occupied-slot check
        elif address == 0x10221a38:
            pixels, job, callback = struct.unpack('<3I', cpu.mem_read(cpu.reg_read(UC_ARM_REG_R0), 12))
            count, _, cover, _ = struct.unpack('<4I', cpu.mem_read(job + 16, 16))
            self.jobs.append((count, cover, callback))
            registered, = struct.unpack('<I', cpu.mem_read(self.callback_slot, 4))
            if pixels == 0 or callback != 0x103e5bbf or callback != registered:
                raise ValueError('Movie player did not submit its native still-image job')
            # The callee owns its input while it runs. Reading current selection
            # or the job after submission could associate another file.
            self.word(job + 24, 0)
            self.word(0xc29023a4, 0)
            result = int(self.accepted)
        cpu.reg_write(UC_ARM_REG_R0, result)
        cpu.reg_write(UC_ARM_REG_PC, cpu.reg_read(UC_ARM_REG_LR))

    def prepare(self, movie, cover, *, allocated=True, accepted=True, count=1, files=1, busy=False,
                ordinal=0, next_ordinal=None, after_request=None, decode_frame=None, player_state=3,
                position_ms=None):
        self.cover, self.count, self.files = cover, count, files
        self.allocated, self.accepted = allocated, accepted
        self.jobs = []
        self.submitting_sequence = None
        self.ordinal = ordinal
        self.next_ordinal = ordinal if next_ordinal is None else next_ordinal
        self.after_request = after_request
        self.decode_frame = decode_frame
        self.decode_ordinals = []
        self.word(self.callback_slot, 0x103e5bbf if busy else 0)
        self.guest.call(0x103e8cec, (player_state,))
        self.guest.call(0x104e6890, (movie,))  # stock selection setter
        if position_ms is None:
            self.guest.call(0x104e6ad6,(ordinal,))
        else:
            self.receive_position(ordinal, position_ms)

    def receive_position(self, ordinal, milliseconds):
        """Supply a media descriptor to the original player, without a display surface."""
        guest = self.guest
        released = []
        def media(cpu, address, *_):
            result = 0
            if address == 0x10519d08:
                if ready:
                    dest = cpu.reg_read(UC_ARM_REG_R1)
                    cpu.mem_write(dest, struct.pack('<2I', ordinal, milliseconds) + bytes(0x54))
                else:
                    result = 1
            else:
                released.append(cpu.reg_read(UC_ARM_REG_R0))
            cpu.reg_write(UC_ARM_REG_R0, result)
            cpu.reg_write(UC_ARM_REG_PC, cpu.reg_read(UC_ARM_REG_LR))

        with ExitStack() as hooks:
            for address in (0x10519d08, 0x10519e72):
                hook = guest.u.hook_add(UC_HOOK_CODE, media, begin=address, end=address)
                hooks.callback(guest.u.hook_del, hook)
            player = guest.stock.words(0x104e6d68, 1)[0] - 16
            for ready, expected in ((True, 9), (False, 5)):
                result = guest.call(0x105018b0, (0, 0))
                position = guest.call(0x104e6ae0)
                time_ms, = struct.unpack('<I', guest.u.mem_read(player + 0x1bc, 4))
                if (result, position, time_ms, released) != (expected, ordinal, milliseconds, [ordinal]):
                    raise ValueError('Player lost the selected position while processing media descriptors')

    def save(self, movie, cover, *, queued=False, **options):
        self.prepare(movie, cover, **options)
        if queued:
            status, state = self.dispatch_save()
        else:
            status = self.guest.call(0x103e72ce, (0, 1, self.output))
            state = self.guest.u.mem_read(self.output, 1)[0]
        return dict(status=status, player_state=state,
                    jobs=self.jobs, decode_ordinals=self.decode_ordinals,
                    record=struct.unpack('<3I', self.guest.u.mem_read(self.record, 12)))

    def dispatch_save(self):
        guest = self.guest
        wakes, completions, notifications = [], [], []

        def wake(cpu, address, size, _):
            wakes.append(cpu.reg_read(UC_ARM_REG_R1))
            # The RTOS wake is scheduled after the command sender returns.
            cpu.reg_write(UC_ARM_REG_R0, 0)
            cpu.reg_write(UC_ARM_REG_PC, (address + size) | 1)

        def completion(cpu, *_):
            completions.append(tuple(cpu.reg_read(reg) for reg in
                                     (UC_ARM_REG_R0, UC_ARM_REG_R1, UC_ARM_REG_R2, UC_ARM_REG_R3)))

        def notify_ui(cpu, *_):
            notifications.append(cpu.reg_read(UC_ARM_REG_R0))
            cpu.reg_write(UC_ARM_REG_PC, cpu.reg_read(UC_ARM_REG_LR))

        hooks = []
        try:
            for address, callback in ((0x103e8bca, wake), (0x103e501a, completion),
                                      (0x104e532a, notify_ui)):
                hooks.append(guest.u.hook_add(UC_HOOK_CODE, callback, begin=address, end=address))
            guest.call(0x1056a6c8)  # command sender used by the stock movie frame-save UI
            if wakes != [0x800] or self.jobs or self.decode_ordinals:
                raise ValueError('Player did not queue a single deferred frame save')
            guest.call(0x103e853c, (0x800,))  # stock dispatch by current player state
            guest.call(0x103e853c, (0x800,))  # another wake must not replay the command
            event_base, = guest.stock.words(0x1055ff98, 1)
            if (len(completions) != 1 or completions[0][:2] != (0, 1)
                    or notifications != [event_base + 0x10]):
                raise ValueError(f'Unexpected stock frame-save completions: {completions}')
            return completions[0][2:]
        finally:
            for hook in hooks:
                guest.u.hook_del(hook)


def verify_frame_save(stock, image, report):
    original = FrameSave(Context(stock, stock), report)
    observed = FrameSave(Context(stock, image), report)
    unopened = FrameSave(Context(stock, image), report, initialized=False)
    movie, cover = (107 << 19) | (379 << 5) | 6, (108 << 19) | (12 << 5)
    checks = []
    guest = original.guest
    player = guest.stock.words(0x104e6d68,1)[0] - 16
    guest.u.mem_write(player+0x11b,bytes([4]))  # 30000/1001 fps
    original.word(player+0x120,60)
    guest.call(0x104e69f2)
    if struct.unpack('<4I',guest.u.mem_read(player+0x1b4,16)) != (1,60,33,2002):
        raise ValueError('Original player frame number, frame count and times disagree')
    checks.append('one-based player position is distinct from playback milliseconds')
    for name, source, jpeg, options, expected, status in (
        ('selected frame submitted', movie, cover, {}, (2, cover, movie), 0),
        ('media service rejected', movie, cover, dict(accepted=False), (4, 0, 0), 5),
        ('wrong cover type', movie, cover | 1, {}, (6, 0, 0), 0),
        ('source is a photo', movie & ~15, cover, {}, (8, 0, 0), 0),
        ('empty allocation', movie, cover, dict(count=0), (10, 0, 0), 0),
        ('second selection', movie, cover + 32, {}, (12, cover + 32, movie), 0),
        ('no allocated file', movie, cover, dict(allocated=False), (12, cover + 32, movie), 5),
        ('original media service busy', movie, cover, dict(busy=True), (14, 0, 0), 5),
        ('two files in the same group', movie, cover, dict(files=2), (16, 0, 0), 0),
    ):
        a, b = (fixture.save(source, jpeg, **options) for fixture in (original, observed))
        if observed.submitting_sequence is not None and observed.submitting_sequence != expected[0] - 1:
            raise ValueError(f'Previous selection still visible during submission: {name}')
        if options.get('busy') and b['jobs']:
            raise ValueError('Queued another frame while stock media service was busy')
        if b.pop('record') != expected or a.pop('record') != (0,0,0) or a != b or b['status'] != status:
            raise ValueError(f'Frame-save observer changed playback or lost selection: {name} {a} {b}')
        checks.append(name)
    if unopened.save(movie, cover)['record'] != (0, 0, 0):
        raise ValueError('Frame-save observer wrote without an allocated extension state')
    return checks + ['extension unopened'] + verify_selection_export(stock, image, report)


def verify_selection_export(stock, image, report):
    from native_live_playback import CardItem, PlaybackCard
    live = report['features']['live_capture_trial']
    entry = int(live['frame_save']['huawei_export'], 16)
    movie = CardItem(107, 'NIKON', 379, 'VID_', 6)
    cover = CardItem(108, 'NIKON', 12, 'DSC_', 0)
    jpeg, mp4 = b'\xff\xd8cover\xff\xd9', b'\0\0\0\x10ftypmp42film'
    on_card = io.BytesIO(jpeg[:-1])
    card = PlaybackCard(stock, image, report, [(movie, io.BytesIO(mp4)), (cover, on_card)])
    save = FrameSave(card.guest, report)
    old = save.save(movie.key, cover.key)['record'][0]
    current = save.save(movie.key, cover.key)['record'][0]
    for token, source in [(old, movie.key), (current | 1, movie.key), (current, movie.key + 32)]:
        dest = io.BytesIO()
        if card.export(token, source, dest, selection_entry=entry) or card.opened_paths or dest.getvalue():
            raise ValueError('Stale selection opened an input or modified staging')
    if card.export(current, movie.key, io.BytesIO(), selection_entry=entry) or card.closes != [4,3]:
        raise ValueError('Submitted frame with unfinished JPEG was accepted or left inputs open')
    on_card.seek(0, 2)
    on_card.write(jpeg[-1:])
    if card.export(current, movie.key, io.BytesIO(), selection_entry=entry) != 1:
        raise ValueError('Current frame selection could not be exported')

    captured = int(live['frame_save']['captured_huawei_export'], 16)
    take = RAM + live['state_offset'] + live.get('playback_take_offset',live['take_record_offset'])
    for name, fmt, key, sequence, expected in (
        ('Android Huawei', 0x100, movie.key, 2, True), ('both Huawei', 0x102, movie.key, 2, True),
        ('iPhone only', 0x101, movie.key, 2, False), ('Google layout', 2, movie.key, 2, False),
        ('different recorded movie', 0x102, movie.key + 32, 2, False), ('old take', 0x102, movie.key, 4, False),
    ):
        card.guest.u.mem_write(take, struct.pack('<3I', 2, key, fmt))
        out = io.BytesIO()
        if card.export(current, sequence, out, selection_entry=captured) != int(expected):
            raise ValueError(f'Incorrect captured-file export: {name}')
        if not expected and (card.opened_paths or out.getvalue()):
            raise ValueError(f'Opened a file for an ineligible take: {name}')

    writer = int(live['huawei_writer'], 16) & ~1
    hook = card.guest.u.hook_add(UC_HOOK_CODE, lambda *_: save.word(take, 4), begin=writer, end=writer)
    dest = io.BytesIO()
    if card.export(current, 2, dest, selection_entry=captured) or not dest.getvalue().startswith(jpeg + mp4):
        raise ValueError('Replacing the recorded take did not invalidate an in-flight export')
    card.guest.u.hook_del(hook)

    # Invalidate the choice while the descriptor writer owns its inputs.
    card.guest.u.hook_add(UC_HOOK_CODE, lambda *_: save.word(save.record, current + 2), begin=writer, end=writer)
    dest = io.BytesIO()
    if card.export(current, movie.key, dest, selection_entry=entry) or not dest.getvalue().startswith(jpeg + mp4):
        raise ValueError('In-flight reselection did not invalidate the staged photo')
    return ['stale generation', 'in-progress generation', 'different movie', 'submitted JPEG still incomplete',
            'same selection after complete JPEG becomes readable', 'take format and gallery routing',
            'different captured movie and expired capture generation', 'new capture during export', 'reselection during export']


def verify_card_publication(stock, image, report):
    from native_live_playback import CardItem, PlaybackCard
    from z30_extensions.features.live_card_export import MOUNT
    movie = CardItem(107, 'NIKON', 379, 'VID_', 6)
    cover = CardItem(108, 'NIKON', 12, 'DSC_', 0)
    jpeg, mp4 = b'\xff\xd8image\xff\xd9', b'\0\0\0\x10ftypmp42film'
    live = report['features']['live_capture_trial']
    stem = f'A:\\DCIM\\L{cover.key >> 5:07X}'
    stage, final = stem+'.TMP', stem+'.JPG'
    cases = ('publish', 'stage collision', 'final collision', 'old cover', 'incomplete JPEG', 'write failure',
             'stage close failed', 'reservation close failed', 'cover changed during close', 'rename failed',
             'remounted before export', 'remounted during reservation')
    for name in cases:
        card = PlaybackCard(stock, image, report, [(movie, io.BytesIO(mp4)), (cover, io.BytesIO(jpeg[:-1] if name=='incomplete JPEG' else jpeg))])
        player = FrameSave(card.guest, report)
        current = player.save(movie.key, cover.key)['record'][0]
        card.guest.u.mem_write(RAM+live['state_offset']+live.get('playback_take_offset',live['take_record_offset']), struct.pack('<3I', 2, movie.key, 0x102))
        epoch = RAM + live['state_offset'] + live['card_epoch_offset']
        player.word(epoch, 7)
        player.word(RAM+live['state_offset']+live.get('playback_epoch_offset',live['take_epoch_offset']), 7)
        if name == 'remounted before export':
            run_card_command(card.guest, 0x15)
            run_card_command(card.guest, 0x16)
            if int.from_bytes(card.guest.u.mem_read(epoch, 4), 'little') != 9:
                raise ValueError('Real card commands did not change the mount generation')
        if name in ('stage collision', 'final collision'):
            existing = stage if name=='stage collision' else final
            card.outputs[existing] = io.BytesIO(b'existing')
        def on_create(path):
            if path == final:
                if name == 'reservation close failed':
                    card.close_failure = 5
                elif name == 'cover changed during close':
                    player.word(player.record, current + 2)
                elif name == 'remounted during reservation':
                    player.word(epoch, 8)
        output = card.publish(current + 2 if name=='old cover' else current, 2,
                              close_failure=5 if name=='stage close failed' else None,
                              failure_at=3 if name=='write failure' else None, rename_failure=name=='rename failed',
                              on_create=on_create)
        flags, pending = struct.unpack('<Ii', card.guest.u.mem_read(card.owner, 8))
        if card.card_events and int.from_bytes(card.guest.u.mem_read(card.owner+MOUNT, 4), 'little') != 7:
            raise ValueError('Missing original mount generation for ownership recovery')
        if name=='publish':
            if output != final or set(card.outputs)!={final} or card.outputs[final].getvalue()[:-60]!=jpeg+mp4:
                raise ValueError('Card publisher did not produce the expected photo')
        elif output is not None:
            raise ValueError(f'Incorrectly published after {name}')
        elif name in ('stage collision', 'final collision'):
            if set(card.outputs)!={existing} or card.outputs[existing].getvalue()!=b'existing':
                raise ValueError('Modified an existing card file')
        elif name in ('stage close failed','reservation close failed','rename failed','remounted during reservation'):
            expected = {'stage close failed': (1,5), 'reservation close failed': (3,5), 'rename failed': (7,-1),
                        'remounted during reservation': (3,5)}
            if name=='remounted during reservation' and (card.closes != [4,3,5] or any(e[0]!='create' for e in card.card_events)):
                raise ValueError('Accessed owned names or the output descriptor after the modeled remount')
            if (flags,pending)!=expected[name] or card.publish(current,2) or card.card_events:
                raise ValueError('Unresolved card operation did not retain ownership')
        elif card.outputs or flags or pending != -1 or (name in ('old cover','remounted before export') and card.card_events):
            raise ValueError(f'Unexpected card files after {name}')
    return list(cases)


def run_card_command(guest, event):
    from unicorn.arm_const import UC_ARM_REG_R1, UC_ARM_REG_R4, UC_ARM_REG_R6, UC_ARM_REG_CPSR
    from z30_extensions.features.live_card_export import CARD_DISPATCH
    packet = RAM + 0xf0000
    guest.u.mem_write(packet+16, struct.pack('<I', event))
    guest.u.reg_write(UC_ARM_REG_R0, packet)
    guest.u.reg_write(UC_ARM_REG_R1, 1)
    guest.block(CARD_DISPATCH, CARD_DISPATCH+8)
    return [guest.u.reg_read(reg) for reg in (UC_ARM_REG_R0, UC_ARM_REG_R1, UC_ARM_REG_R4, UC_ARM_REG_R6, UC_ARM_REG_CPSR)]


def verify_card_commands(stock, image, report):
    from z30_extensions.features.live_card_export import CARD_EVENTS
    original, built = Context(stock, stock), Context(stock, image)
    live = report['features']['live_capture_trial']
    epoch = RAM + live['state_offset'] + live['card_epoch_offset']
    for guest in (original, built):
        guest.u.mem_write(STATE_ANCHOR + 16, struct.pack('<I', RAM))
        guest.u.mem_write(RAM+56, struct.pack('<I', MAGIC))
    expected = 0
    for command in range(0x13,0x20):
        if run_card_command(original, command) != run_card_command(built, command):
            raise ValueError('Live card observer modified stock dispatch inputs or flags')
        expected += int(0x14 <= command <= 0x1e)
        if int.from_bytes(built.u.mem_read(epoch,4),'little') != expected:
            raise ValueError('Unexpected mount generation')
    return list(CARD_EVENTS)


def verify_history_records(stock,image,report):
    from native_live_playback import CardItem
    ctx = Context(stock,image)
    fn = report['features']['shutter_sound']['functions']
    live = report['features']['live_capture_trial']
    state = RAM+live['state_offset']
    ctx.u.mem_write(STATE_ANCHOR+16,struct.pack('<I',RAM))
    ctx.u.mem_write(RAM+56,struct.pack('<I',MAGIC))
    def save(key,fmt):
        return ctx.call(int(fn['remember_take'],16),(state,key,fmt,0))
    def select(revision,key):
        return ctx.call(int(fn['select_take'],16),(state,revision,key))
    count = live['history_count']
    keys = [CardItem(100,'NIKON',n+1,'VID_',6).key for n in range(count+1)]
    for key in keys:
        revision=save(key,0x100)
    if select(revision,keys[0]) or select(revision-2,keys[-1]):
        raise ValueError('Expired record or stale decode was accepted')
    if select(revision,keys[1])!=revision or select(revision,keys[-1])!=revision:
        raise ValueError('Oldest retained or latest movie was lost')
    revision=save(keys[1],1)
    if select(revision,keys[1])!=revision:
        raise ValueError('Replacement Live take could not be selected')
    selected=state+live['playback_take_offset']
    if struct.unpack('<4I',ctx.u.mem_read(selected,16))!=(revision,keys[1],1,0):
        raise ValueError('Reused number picked an older format')
    if select(revision,keys[7])!=revision:
        raise ValueError('Failed to select a different older capture')
    save(keys[9],2)
    if ctx.u.mem_read(selected,4)!=bytes(4):
        raise ValueError('A capture did not invalidate a pending playback export')
    ctx.u.mem_write(state+live['card_epoch_offset'],struct.pack('<I',1))
    if select(revision+2,keys[7]) or select(revision+2,keys[9]):
        raise ValueError('A new mount reused the earlier card history')
    packet,path1,path2=RAM+0xc8000,RAM+0xc8100,RAM+0xc8200
    original=CardItem(100,'NIKON',7,'VID_',6)
    other=CardItem(100,'NIKON',8,'DSC_',6)
    for label,op,flags,status,source,dest,forgot in (
        ('read only',5,0,17,original.card_path,'',False),
        ('failed open',5,1,-1,original.card_path,'',False),
        ('another movie',5,1,17,other.card_path,'',False),
        ('JPEG with same number',13,0,17,original.card_path[:-3]+'JPG','',False),
        ('new writable movie',5,1,17,original.card_path.lower().replace('\\','/'),'',True),
        ('new indexed movie',13,0,17,original.card_path,'',True),
        ('renamed source',14,0,0,original.card_path,other.card_path,True),
        ('renamed destination',14,0,0,other.card_path,original.card_path,True),
        ('failed removal',15,0,-1,original.card_path,'',False),
        ('nonzero removal status',15,0,1,original.card_path,'',False),
        ('removed movie',15,0,0,original.card_path,'',True),
    ):
        ctx.u.mem_write(state+live['card_epoch_offset'],bytes(4))
        save(original.key,2)
        rev=save(other.key,1)
        req=bytearray(168)
        req[156]=op
        struct.pack_into('<i',req,160,status)
        struct.pack_into('<II',req,16,path1,flags)
        struct.pack_into('<II',req,76,path1,path2)
        ctx.u.mem_write(path1,source.encode()+bytes(1))
        ctx.u.mem_write(path2,dest.encode()+bytes(1))
        ctx.u.mem_write(packet,bytes(req))
        ctx.call(int(fn['history_io'],16),(packet,))
        if bool(select(rev,original.key))==forgot:
            raise ValueError(f'Incorrect history after card operation: {label}')
    return ['oldest retained and newest','evicted record','changed capture during decode',
            'reused Live file number','pending export invalidated by capture','different mount',
            'read-only, failed and unrelated operations','movie opened for writing, removed or renamed']
