"""Drive the stock card dispatcher and the installed task with modeled card I/O."""
import io
import struct

from unicorn import UC_HOOK_CODE
from unicorn.arm_const import (UC_ARM_REG_R0, UC_ARM_REG_R1, UC_ARM_REG_R2, UC_ARM_REG_R3, UC_ARM_REG_R4,
                               UC_ARM_REG_LR, UC_ARM_REG_PC, UC_ARM_REG_SP)
from native_runtime import RAM, STACK, STOP
from z30_extensions.features import live_auto_export as auto, live_movie_worker as worker
from z30_extensions.features.live_huawei import PLAYBACK_WORK_SIZE


class CoverCardService:
    def __init__(self, card, report, menu_base=RAM):
        self.card = card
        self.guest = card.guest
        live = report['features']['live_capture_trial']
        menu = report['features'].get('menu_framework') or report['features']['shutter_sound']
        self.entry = int(menu['functions']['live_entry'],16)
        self.state = menu_base + live['state_offset']
        self.watch = self.state + live['auto_export_offset']
        self.workspace = self.state + live.get('auto_workspace_offset', live['auto_export_offset']+auto.WORK)
        self.request = self.guest.stock.words(0x102c8730, 1)[0]
        self.guest.map(self.request - 32, 224)
        self.data = RAM + 0x98000
        self.pending = 0
        self.events = []
        self.source_requests = []
        self.handles = {}
        self.next_fd = 12
        # Execute the stock open/write/close dispatch, result store and reply
        # hook. Model the backing filesystem, OS wakeups and service bookkeeping.
        for addr in (0x10296ed0, 0x1028c0f4, 0x1028c0ae, 0x102c8386, 0x102c8346,
                     0x102c7ed8, 0x102c7f96, 0x102c7f22, 0x10199e04, 0x10199e30):
            card.service_hooks.append(self.guest.u.hook_add(UC_HOOK_CODE, self.backend, begin=addr, end=addr))

    def word(self, address):
        return int.from_bytes(self.guest.u.mem_read(address, 4), 'little')

    def backend(self, cpu, address, size, unused):
        a, b, c, d = (cpu.reg_read(reg) for reg in (UC_ARM_REG_R0,UC_ARM_REG_R1,UC_ARM_REG_R2,UC_ARM_REG_R3))
        result = 0
        if address == 0x10296ed0:
            path = bytes(cpu.mem_read(a, 32)).split(b'\0', 1)[0].decode('ascii')
            result = self.next_fd
            self.next_fd += 1
            stream = io.BytesIO()
            if b & 3 and path in self.card.paths:
                self.card.paths[path] = (3, stream)
            self.handles[result] = stream
        elif address == 0x1028c0f4:
            stream = self.handles[a]
            result = self.io_status
            count = stream.write(bytes(cpu.mem_read(b, min(c, self.max_write)))) if not result else 0
            cpu.mem_write(d, struct.pack('<I',count))
        elif address == 0x1028c0ae:
            result = self.io_status
            if not result:
                self.handles.pop(a)
        elif address == 0x10199e04 and a == self.state+worker.TASK+32:
            if b != 2:
                raise ValueError('Unexpected cover task event bit')
            self.pending |= b
            self.events.append('wake')
        elif address == 0x10199e30:
            if a != self.state+worker.TASK+32 or b != 3:
                raise ValueError('Unexpected native task wait object or mask')
            ready = b & self.pending
            if not ready:
                cpu.emu_stop()
                return
            cpu.mem_write(c,struct.pack('<I',ready))
            self.pending &= ~ready
            self.events.append('worker')
            result = 1
        self.guest.u.reg_write(UC_ARM_REG_R0,result & 0xffffffff)
        cpu.reg_write(UC_ARM_REG_PC,cpu.reg_read(UC_ARM_REG_LR))

    def operation(self, op, *, path=None, flags=0x301, fd=0, data=b'', status=0, max_write=4096):
        request = bytearray(168)
        request[156] = op
        if path is not None:
            self.guest.u.mem_write(self.data, path.encode()+bytes(1))
            struct.pack_into('<III',request,16,self.data,flags,0)
        struct.pack_into('<I',request,28,fd)
        if data:
            self.guest.u.mem_write(self.data+128, data)
            struct.pack_into('<III',request,40,self.data+128,len(data),self.data+64)
        self.io_status, self.max_write = status, max_write
        self.guest.u.mem_write(self.request,bytes(request))
        self.guest.call(0x102c84e2,(1,))
        return self.word(self.request+160)

    def drain(self):
        if not self.pending:
            return None
        card = self.card
        old_scratch, old_owner = card.scratch, card.owner
        card.scratch = self.workspace
        card.owner = card.scratch + PLAYBACK_WORK_SIZE
        card.close_failure = card.failure_at = card.on_create = None
        card.rename_failure = False
        card.transfers = 0
        card.read_limit = card.write_limit = 4096
        card.opened_paths.clear()
        card.card_events.clear()
        cpu = self.guest.u
        saved = cpu.context_save()
        try:
            cpu.reg_write(UC_ARM_REG_SP,STACK+0xa0000)
            cpu.reg_write(UC_ARM_REG_LR,STOP|1)
            # The two writers can scan and copy the same source several times.
            # Allow work proportional to the input while keeping a finite bound.
            input_bytes = 0
            for _, stream in card.paths.values():
                position = stream.tell()
                input_bytes += stream.seek(0, io.SEEK_END)
                stream.seek(position)
            budget = 25_000_000 + 256 * input_bytes
            cpu.emu_start(self.entry | 1, STOP, count=budget)
            pc = cpu.reg_read(UC_ARM_REG_PC)
            if pc != 0x10199e30 or self.pending:
                raise ValueError(f'Native worker did not reach idle: PC={pc:#x}, '
                                 f'pending={self.pending}, transfers={card.transfers}, budget={budget}')
            names = [event[2] for event in card.card_events if event[0]=='rename']
            return names[0] if names else None
        finally:
            cpu.context_restore(saved)
            card.scratch, card.owner = old_scratch, old_owner

    def write_cover(self, path, data):
        """Run C1.20's indexed create, buffered write and indexed close."""
        cpu = self.guest.u
        handle, name, buffer = self.data+0x3000, self.data+0x3100, self.data+0x4000
        cpu.mem_write(name,path.encode()+bytes(1))
        cpu.mem_write(handle,struct.pack('<I',name)+bytes(40))
        self.io_status, self.max_write = 0, 4096
        success = self.guest.call(0x103380e0,(0,))
        queue = 0x102c88d0
        def backend_index(cpu,address,*_):
            cpu.reg_write(UC_ARM_REG_R0,0)
            cpu.reg_write(UC_ARM_REG_PC,cpu.reg_read(UC_ARM_REG_LR))
        # The filename index is supplied by PlaybackCard. Leave the actual
        # file-handle fields, transfer sizes and reset sequence to the firmware.
        hooks = [cpu.hook_add(UC_HOOK_CODE,backend_index,begin=a,end=a)
                 for a in (0x103380a0,0x10362d50,0x103381de)]
        hooks.append(cpu.hook_add(UC_HOOK_CODE,lambda u,*_: u.emu_stop(),begin=queue,end=queue))
        def client(entry, args):
            for reg,value in zip((UC_ARM_REG_R0,UC_ARM_REG_R1,UC_ARM_REG_R2,UC_ARM_REG_R3),args):
                cpu.reg_write(reg,value)
            cpu.reg_write(UC_ARM_REG_SP,STACK+0x90000)
            cpu.reg_write(UC_ARM_REG_LR,STOP|1)
            cpu.emu_start(entry|1,STOP,count=100000)
            if cpu.reg_read(UC_ARM_REG_PC)!=queue:
                raise ValueError('Stock file client did not submit a storage request')
            request = bytes(cpu.mem_read(cpu.reg_read(UC_ARM_REG_R0),168))
            self.source_requests.append(request[156])
            client_context = cpu.context_save()
            cpu.mem_write(self.request,request)
            self.guest.call(0x102c84e2,(1,))
            response = self.word(self.request+160)
            cpu.context_restore(client_context)
            cpu.reg_write(UC_ARM_REG_R0,response)
            cpu.emu_start(cpu.reg_read(UC_ARM_REG_LR)|1,STOP,count=100000)
            if cpu.reg_read(UC_ARM_REG_PC)!=STOP or cpu.reg_read(UC_ARM_REG_R0)!=success:
                raise ValueError(f'Stock indexed-file operation {entry:#x} failed')
        saved = cpu.context_save()
        self.card.stock_cover_io = True
        try:
            client(0x103382ea,(handle,2))
            for offset in range(0,len(data),4096):
                chunk = data[offset:offset+4096]
                cpu.mem_write(buffer,chunk)
                client(0x103383dc,(handle,buffer,len(chunk),name+64))
                if self.word(name+64)!=len(chunk):
                    raise ValueError('Short write in indexed cover file')
            if self.pending:
                raise ValueError('Cover export started before the storage service closed the JPEG')
            client(0x1033832e,(handle,))
        finally:
            for hook in hooks:
                cpu.hook_del(hook)
            self.card.stock_cover_io = False
            cpu.context_restore(saved)
        return self.drain()

    def close_during_submit(self, player, movie, cover, data, accepted):
        player.prepare(movie.key, cover.key, accepted=accepted)
        u = self.guest.u
        # Stock media submission has returned to the registration function,
        # but the player has not yet received the acknowledgement.
        after_media_return = 0x1021ef96
        hook = u.hook_add(UC_HOOK_CODE, lambda cpu,*_: cpu.emu_stop(), begin=after_media_return, end=after_media_return)
        for reg, value in ((UC_ARM_REG_R0,0),(UC_ARM_REG_R1,1),(UC_ARM_REG_R2,player.output),
                           (UC_ARM_REG_SP,STACK+0xb0000),(UC_ARM_REG_LR,STOP|1)):
            u.reg_write(reg,value)
        u.emu_start(0x103e72cf,STOP,count=100000)
        u.hook_del(hook)
        if u.reg_read(UC_ARM_REG_PC)!=after_media_return or self.word(player.record)%2 != 1 or len(player.jobs)!=1:
            raise ValueError('Could not suspend the player inside its frame selection')
        suspended = u.context_save()
        if self.write_cover(cover.card_path,data) or self.events:
            raise ValueError('Premature export during stock frame submission')
        u.context_restore(suspended)
        u.emu_start(after_media_return|1,STOP,count=100000)
        if u.reg_read(UC_ARM_REG_PC)!=STOP or u.reg_read(UC_ARM_REG_R0)!=(0 if accepted else 5):
            raise ValueError('Storage completion changed stock submission result')
        return self.drain()

    def finish_indexed_close(self, path, on_update):
        # Resume the original indexed-file close after the storage service's
        # reply. Supply a normal file handle and model the directory update.
        u = self.guest.u
        handle, name, sp = self.data+0x3000, self.data+0x3100, STACK+0xb8000
        u.mem_write(name,path.encode()+bytes(1))
        u.mem_write(handle,struct.pack('<III',name,1,12)+bytes(32))
        u.mem_write(sp,struct.pack('<6I',0,0,0,0,0,STOP|1))
        def bookkeeping(cpu,address,*_):
            if address==0x10362d50:
                on_update()
            cpu.reg_write(UC_ARM_REG_R0,0)
            cpu.reg_write(UC_ARM_REG_PC,cpu.reg_read(UC_ARM_REG_LR))
        hooks = [u.hook_add(UC_HOOK_CODE,bookkeeping,begin=a,end=a)
                 for a in (0x103380a0,0x10362d50,0x103381de)]
        try:
            u.reg_write(UC_ARM_REG_R4,handle)
            u.reg_write(UC_ARM_REG_SP,sp)
            u.reg_write(UC_ARM_REG_R0,0)
            u.emu_start(0x10338339,STOP,count=20000)
            if u.reg_read(UC_ARM_REG_PC)!=STOP or self.word(handle+8)!=0xffffffff:
                raise ValueError('Indexed close did not reset and release its handle')
        finally:
            for hook in hooks:
                u.hook_del(hook)


def verify_auto_export(stock,image,report):
    from native_live_playback import CardItem, PlaybackCard
    from native_live_frame_save import FrameSave, run_card_command
    movie = CardItem(107,'NIKON',379,'VID_',6)
    cover = CardItem(108,'NIKON',12,'DSC_',0)
    jpeg, mp4 = b'\xff\xd8cover\xff\xd9', b'\0\0\0\x10ftypmp42film'
    cases = ('normal close', 'duplicate wake', 'early close accepted', 'early close rejected',
             'read only', 'no writes', 'short write', 'write failed', 'close failed', 'truncated JPEG',
             'different folder', 'different prefix', 'overlapping writers', 'reopened before worker',
             'old close after reselection', 'card changed before worker', 'late directory index', 'stock create operation',
             'export and next press together')
    live = report['features']['live_capture_trial']
    handler = int(report['features']['shutter_sound']['functions']['live_task_dispatch'],16)
    for name in cases:
        card = PlaybackCard(stock,image,report,[(movie,io.BytesIO(mp4)),(cover,io.BytesIO())])
        player = FrameSave(card.guest,report)
        service = CoverCardService(card,report)
        state = service.state
        player.word(state+worker.READY,1)
        player.word(state+worker.TASK+44,handler)
        player.word(state+worker.TASK+48,3)
        card.guest.u.mem_write(state+live['take_record_offset'],struct.pack('<3I',2,movie.key,0x100))
        expected = name in ('normal close','duplicate wake','early close accepted','reopened before worker',
                            'late directory index','stock create operation','export and next press together')
        if name.startswith('early close'):
            output = service.close_during_submit(player,movie,cover,jpeg,expected)
        else:
            if name=='late directory index':
                descriptor = card.items.pop(cover.key)
            player.save(movie.key,cover.key)
            path = cover.card_path
            if name=='different folder':
                path = path.replace('108NIKON','107NIKON')
            if name=='different prefix':
                path = path.replace('DSC_','TEST')
            fd = service.operation(13 if name=='stock create operation' else 5,path=path,
                                   flags=0 if name in ('read only','stock create operation') else 0x301)
            if name=='old close after reselection':
                player.save(movie.key,cover.key+32)
            if name=='overlapping writers':
                service.operation(5,path=path)
            if name!='no writes':
                service.operation(9,fd=fd,data=jpeg[:-1] if name=='truncated JPEG' else jpeg,
                                  status=-1 if name=='write failed' else 0,
                                  max_write=3 if name=='short write' else len(jpeg))
            if service.pending or card.outputs:
                raise ValueError(f'Export before close: {name}')
            service.operation(6,fd=fd,status=-1 if name=='close failed' else 0)
            if name=='card changed before worker':
                run_card_command(card.guest,0x15)
            if name=='reopened before worker':
                fd = service.operation(5,path=path)
                if service.drain() or card.outputs:
                    raise ValueError('Exported an open revision of the JPEG')
                service.operation(9,fd=fd,data=jpeg)
                service.operation(6,fd=fd)
            if name=='export and next press together':
                worker_entry=int(report['features']['shutter_sound']['functions']['live_worker'],16)&~1
                published_at_capture=[]
                def started(cpu,*_):
                    published_at_capture.append([e[2] for e in card.card_events if e[0]=='rename'])
                card.guest.u.hook_add(UC_HOOK_CODE,started,begin=worker_entry,end=worker_entry)
                service.pending |= 1
            output = service.drain()
            if name=='export and next press together' and published_at_capture!=[[output]]:
                raise ValueError('Next recording ran before the pending Live photo was published')
            if name=='late directory index':
                if output or card.outputs:
                    raise ValueError('Exported before the selected JPEG became available in the index')
                service.finish_indexed_close(path.replace('DSC_','TEST'),lambda: None)
                if service.pending:
                    raise ValueError('Unrelated indexed close woke the pending export')
                service.finish_indexed_close(path,lambda: card.items.update({cover.key:descriptor}))
                output = service.drain()
            if name=='duplicate wake':
                service.pending = 2
                if service.drain() or card.card_events:
                    raise ValueError('A duplicate wake recreated a completed export')
        if bool(output)!=expected or bool(card.outputs)!=expected:
            raise ValueError(f'Incorrect automatic publication: {name}')
        if output and card.outputs[output].getvalue()[:-60] != jpeg+mp4:
            raise ValueError(f'Incorrect published content: {name}')
    return [*cases, *verify_buffered_cover(stock, image, report, movie, cover)]


def verify_buffered_cover(stock, image, report, movie, cover):
    """Replay the C1.20 buffered file service replies at the installed observer."""
    from native_live_playback import PlaybackCard
    from native_live_frame_save import FrameSave

    card = PlaybackCard(stock, image, report, [(movie, io.BytesIO()), (cover, io.BytesIO())])
    player = FrameSave(card.guest, report)
    service = CoverCardService(card, report)
    functions = report['features']['shutter_sound']['functions']
    observer = int(functions['live_card_reply'], 16)
    live = report['features']['live_capture_trial']
    state = service.state
    player.word(state + worker.READY, 1)
    card.guest.u.mem_write(state + live['take_record_offset'], struct.pack('<3I', 2, movie.key, 0x100))
    card.guest.u.mem_write(service.data, cover.card_path.encode() + b'\0')

    def reply(op, *, requested=0, transferred=0, total=0, status=0):
        request = bytearray(164)
        request[156] = op
        struct.pack_into('<I', request, 160, status & 0xffffffff)
        struct.pack_into('<I', request, 16, service.data)
        struct.pack_into('<IQ', request, 28, 1, total)
        struct.pack_into('<II', request, 44, requested, service.data + 64)
        player.word(service.data + 64, transferred)
        card.guest.u.mem_write(service.request, bytes(request))
        card.guest.call(observer, (service.request,))

    cases = ('buffered JPEG', 'buffered size mismatch', 'buffered high size word', 'buffered short write',
             'buffered failed close', 'buffered empty', 'ordinary write on buffered handle')
    for case in cases:
        player.save(movie.key, cover.key)
        service.pending = 0
        reply(28, status=1)
        if case != 'buffered empty':
            reply(9 if case == 'ordinary write on buffered handle' else 30, requested=7,
                  transferred=3 if case == 'buffered short write' else 7)
            reply(30, requested=4, transferred=4)
        # An ordinary close with the same numeric handle cannot release this writer.
        reply(6)
        if service.pending:
            raise ValueError(f'Buffered cover released before buffered close: {case}')
        length = {'buffered empty': 0, 'buffered size mismatch': 10, 'buffered high size word': (1 << 32) + 11}
        reply(29, total=length.get(case, 11), status=-1 if case == 'buffered failed close' else 0)
        if bool(service.pending) != (case == 'buffered JPEG'):
            raise ValueError(f'Incorrect buffered cover completion: {case}')
    return cases
