"""Live capture menu and native movie worker integration for C 1.20."""
import struct
from . import live_movie_worker as worker
from . import live_huawei, live_frame_save, live_card_export, live_auto_export, live_shutter, live_pair_task

from . import live_history, live_photo_editor
from ..assembly import assemble, constant, invoke, jump
from .menu.slots import BLOCKS
from .menu.layout import RESULT as MENU_RESULT
from .sound.settings import settings_code
from .. import live_preferences

TRANSLATIONS = {
    'Live photo': ('实况拍摄', '實況拍攝'),
    'Off': ('关闭', '關閉'),
    'Both': ('双格式', '雙格式'),
    'Select Live cover': ('选择实况封面', '選擇實況封面'),
}

PAGE_INDEX = 960
VIDEO_FILE_TYPE_PAGE = 207
ROWS = 4
# Live owns the video page exclusively. Keep its text within that page's
# reservation so the card framework can use its separate status page.
TITLE_SLOT = ROOT_SLOT = BLOCKS['video'][0]
LABEL_SLOT, MARK_SLOT = TITLE_SLOT + 1, TITLE_SLOT + 1 + ROWS
EDITOR_SLOT = MARK_SLOT + ROWS
CURRENT_SLOT = EDITOR_SLOT + 1
REPEAT_ROW = 3
FORMAT, LAYOUT, FD = worker.TOTAL, worker.TOTAL + 4, 4
FRAME_SAVE = LAYOUT + 4
TAKE = FRAME_SAVE + live_frame_save.SLOT_SIZE  # sequence, movie key and packed preferences
COMMITTED, AT_TRIGGER = TAKE + 12, TAKE + 16
CARD_EPOCH, TRIGGER_EPOCH, TAKE_EPOCH = TAKE + 20, TAKE + 24, TAKE + 28
PLAY_TAKE = TAKE_EPOCH + 4
PLAY_EPOCH = PLAY_TAKE + 12
AUTO = PLAY_EPOCH + 4
SHUTTER_AUTO = AUTO + live_auto_export.WORK
SHUTTER_FRAME = SHUTTER_AUTO + live_auto_export.WORK
SHUTTER_CONTROL = SHUTTER_FRAME + live_frame_save.SLOT_SIZE
PAIR_MARK = SHUTTER_CONTROL + live_shutter.SIZE
SHUTTER_MARK = PAIR_MARK + live_pair_task.SIZE
HISTORY = SHUTTER_MARK + live_pair_task.SIZE
HISTORY_CHANGE = HISTORY + live_history.COUNT * live_history.ENTRY_SIZE
EDIT_SERIAL, EDIT_MOUNT, EDIT_PREF = HISTORY_CHANGE + 4, HISTORY_CHANGE + 8, HISTORY_CHANGE + 12
EDIT_MOVIE, EDIT_CHANGE = EDIT_PREF + 4, EDIT_PREF + 8
WORKSPACE = EDIT_CHANGE + 4
APPLE_OWNER = WORKSPACE + live_card_export.WORK_SIZE
# Separate GUI and worker file ownership. The GUI verifies source bytes
# while the export task may be using its own 4 KiB transfer buffer.
LINK_STATE = APPLE_OWNER + 36
LINK_GUI_BUFFER = LINK_STATE + 48
SITE = 0x101E339C
EXPECTED = bytes.fromhex('6168faf7b0f8aa68')
CONSTRUCTOR = 0x101DD502
REC = 0x2000
HALF = 0x80000000


def prepare(plan, f, resources, allocation_size, red_button=False):
    for address, name, mask in ((0x1072EA40, b'ID_SW1_MOVIE', REC),
                                (0x1072E770, b'ID_SW0_RELEASE_HALF', HALF)):
        if plan.image.read(address, len(name)+1) != name+b'\0' or plan.image.words(address+36,1) != (mask,):
            raise ValueError('Stock switch table mismatch')
    sizes = dict(bitrate_restore=640, live_save=640, live_close=128, bitrate_labels=768, bitrate_action=384,
                 bitrate_open=192, live_keys=320, shutter_position=160, remember_take=128, select_take=256, select_old_movie=320, history_io=448, **worker.SIZES, **live_auto_export.SIZES)
    for name in ('card_reply', 'wake', 'export_worker', 'publish_entry'):
        sizes['shutter_' + name] = sizes['live_' + name]
    for source in ('shutter','playback'):
        sizes.update({source+'_'+k:v for k,v in live_pair_task.SIZES.items()})
    for name, size in sizes.items():
        f[name] = plan.alloc(bytes(size))
    if red_button:
        for name in ('live_store_link','live_read_link'):
            f[name] = plan.alloc(bytes(8))
    state = allocation_size + 44
    def text(s):
        return resources.alloc(s, TRANSLATIONS.get(s))
    title, off, arm = (text(s) for s in ('Live photo', 'Off', 'Arm next half press'))
    repeat = resources.alloc('Every half press')
    edit = text('Select Live cover')
    choose_mp4 = resources.alloc('Select MP4')
    empty = resources.alloc('')
    format_label = resources.alloc('Export format')
    formats = [text(s) for s in ('Android', 'iPhone', 'Both')]
    call = lambda k: invoke(f[k])
    state_addr = call('get') + f'cmp r0,#0;beq done;{constant("r1",state)}add r0,r1;'
    def label(pointer, slot):
        return constant('r0', pointer) + f'movs r1,#{slot};movs r2,#0;' + call('text')
    def choice_label(offset, values, slot):
        table = plan.alloc(struct.pack('<' + 'I' * len(values), *values))
        return (state_addr + f'ldr r2,[r0,#{offset}];cmp r2,#{len(values)};it hs;movhs r2,#0;'
                + constant('r0', table) + f'ldr r0,[r0,r2,lsl #2];movs r1,#{slot};movs r2,#0;' + call('text'))
    path = plan.alloc(('A:\\' + live_preferences.FILENAME).encode('ascii') + b'\0')
    settings = settings_code(f, path, state_get='live_state', close='live_close',
                             magic=live_preferences.MAGIC, enabled_offset=LAYOUT, selected_offset=FORMAT,
                             fd_offset=FD, selected_max=2, load_sound=False, restore_enabled=True, enabled_default=1)
    codes = dict(
        bitrate_restore=settings['restore_settings'], live_save=settings['save_settings'], live_close=settings['settings_close'],
        bitrate_labels=f"""push {{r4,lr}};
            {label(title,TITLE_SLOT)}
            {label(off,LABEL_SLOT)}{label(arm,LABEL_SLOT+1)}
            {label(format_label,LABEL_SLOT+2)}
            {label(repeat,LABEL_SLOT+REPEAT_ROW)}
            {label(empty,MARK_SLOT)}
            {choice_label(FORMAT,formats,MARK_SLOT+2)}
            movw r0,#{worker.MOVIE_FILE_TYPE};{invoke(worker.READ_SETTING)}cmp r0,#{worker.MP4};
            {constant('r4',empty)}beq file_label;{constant('r4',choose_mp4)}
            file_label:mov r0,r4;movs r1,#{MARK_SLOT+1};movs r2,#0;{call('text')}
            mov r0,r4;movs r1,#{MARK_SLOT+REPEAT_ROW};movs r2,#0;{call('text')}
            {state_addr}ldr r1,[r0];cmp r1,#1;beq armed;cmp r1,#2;beq repeating;
            {label(off,CURRENT_SLOT)}b done;armed:{label(arm,CURRENT_SLOT)}b done;
            repeating:{label(repeat,CURRENT_SLOT)}
            done:movs r0,#0;pop {{r4,pc}};""",
        bitrate_open=f"""push {{r4,lr}};{call('ensure')}cbz r0,done;
            movs r0,#2;movw r1,#{PAGE_INDEX};{invoke(0x1045F732)}
            {call('get')}{constant('r1',allocation_size)}add r0,r1;
            CONTROL_ID;{invoke(0x1045D54C)}
            done:movs r0,#0;pop {{r4,pc}};""",
        bitrate_action=f"""push {{r4-r8,lr}};mov r4,r0;ldrh r5,[r4,#22];ldrh r1,[r4,#24];
            add r5,r1;cmp r5,#{REPEAT_ROW};bhi done;{state_addr}
            cmp r5,#{REPEAT_ROW};bne check_row;movs r5,#2;b snapshot;
            check_row:cmp r5,#2;bhs preference;cmp r5,#0;beq set_arm;
            snapshot:mov r6,r0;movw r0,#{worker.MOVIE_FILE_TYPE};{invoke(worker.READ_SETTING)}
            cmp r0,#{worker.MP4};beq supported;
            movs r0,#2;movs r1,#{VIDEO_FILE_TYPE_PAGE};{invoke(0x1045f732)}b done;
            supported:mov r0,r6;ldr r1,[r0,#{FORMAT}];ldr r2,[r0,#{LAYOUT}];
            orr r1,r1,r2,lsl #8;str r1,[r0,#{COMMITTED}];
            set_arm:mov r1,r5;{call('live_arm')}b parent;
            preference:mov r7,r5;add r6,r0,#{FORMAT};
            ldr r5,[r6];adds r2,r5,#1;cmp r2,#3;it hs;movhs r2,#0;str r2,[r6];
            {call('live_save')}cmp r0,#1;bne save_failed;{state_addr}
            ldr r1,[r0,#{FORMAT}];ldr r2,[r0,#{LAYOUT}];orr r1,r1,r2,lsl #8;str r1,[r0,#{COMMITTED}];
            {call('bitrate_labels')}movs r0,#2;movw r1,#{PAGE_INDEX};{invoke(0x1045f732)}
            mov r0,r4;CONTROL_IDS;ldr r1,[r1,r7,lsl #2];{invoke(0x1045d54c)}b done;
            save_failed:str r5,[r6];mov r0,r4;{call('show_error')}b done;
            parent:mov r0,r4;{call('page_return')}done:movs r0,#0;pop {{r4-r8,pc}};""",
        live_keys=f"""push {{r0-r3,r6,r7,r12,lr}};mrs r7,apsr;
            {call('live_state')}cbz r0,unchanged;
            ldr r1,[r4];ldr r2,[r5];ldr r3,[r4,#4];ldr r6,[r5,#4];orr r3,r6;
            {call('live_event')}
            unchanged:ldr r6,[r4,#4];str r6,[sp,#4];msr apsr_nzcvq,r7;
            pop {{r0-r3,r6,r7,r12,lr}};
            push {{r3,r12}};{invoke(CONSTRUCTOR)}ldr r12,[sp,#4];add sp,#8;
            {constant('lr',SITE+7)}ldr r2,[r5,#8];""")
    if red_button:
        choices = [off, *formats]
        table = plan.alloc(struct.pack('<4I', *choices))
        codes['bitrate_labels'] = f"""push {{r4,lr}};{label(title,TITLE_SLOT)}
            {''.join(label(ptr,LABEL_SLOT+i) for i,ptr in enumerate(choices))}
            {''.join(label(empty,MARK_SLOT+i) for i in range(ROWS))}
            {state_addr}ldr r2,[r0];cmp r2,#0;beq current;
            ldr r2,[r0,#{FORMAT}];adds r2,#1;cmp r2,#3;it hi;movhi r2,#0;
            current:{constant('r0',table)}ldr r0,[r0,r2,lsl #2];movs r1,#{CURRENT_SLOT};movs r2,#0;{call('text')}
            done:movs r0,#0;pop {{r4,pc}};"""
        codes['bitrate_action'] = f"""push {{r4-r8,lr}};mov r4,r0;ldrh r5,[r4,#22];ldrh r1,[r4,#24];
            add r5,r1;cmp r5,#3;bhi done;{state_addr}mov r6,r0;
            cmp r5,#0;bne format;movs r1,#0;{call('live_arm')}b parent;
            format:movw r0,#{worker.MOVIE_FILE_TYPE};{invoke(worker.READ_SETTING)}cmp r0,#{worker.MP4};beq save;
            movs r0,#2;movs r1,#{VIDEO_FILE_TYPE_PAGE};{invoke(0x1045f732)}b done;
            save:mov r0,r6;{call('live_prepare')}cmp r0,#1;bne unavailable;
            subs r5,#1;ldr r7,[r6,#{FORMAT}];str r5,[r6,#{FORMAT}];
            {call('live_save')}cmp r0,#1;beq enable;str r7,[r6,#{FORMAT}];mov r0,r4;{call('show_error')}b done;
            enable:ldr r1,[r6,#{LAYOUT}];orr r1,r5,r1,lsl #8;str r1,[r6,#{COMMITTED}];
            dmb ish;movs r1,#2;str r1,[r6,#{worker.ARM}];b parent;
            unavailable:{call('get')}movs r1,#8;str r1,[r0,#{MENU_RESULT}];mov r0,r4;{call('show_error')}b done;
            parent:mov r0,r4;{call('page_return')}done:movs r0,#0;pop {{r4-r8,pc}};"""
    codes.update(worker.routines(f,state,TAKE,COMMITTED,AT_TRIGGER,CARD_EPOCH,TRIGGER_EPOCH,
                                 SHUTTER_CONTROL,SHUTTER_AUTO,SHUTTER_FRAME,HISTORY))
    codes.update(live_auto_export.routines(f,AUTO,FRAME_SAVE,PLAY_TAKE,CARD_EPOCH,PLAY_EPOCH,WORKSPACE,AUTO+live_auto_export.INIT,
                                           store_link=red_button))
    alternate = dict(f, live_wake=f['shutter_wake'], live_publish_entry=f['shutter_publish_entry'])
    shutter_codes = live_auto_export.routines(alternate,SHUTTER_AUTO,SHUTTER_FRAME,TAKE,CARD_EPOCH,TAKE_EPOCH,
                                             WORKSPACE,AUTO+live_auto_export.INIT)
    for name in ('card_reply', 'wake', 'export_worker'):
        codes['shutter_' + name] = shutter_codes['live_' + name]
    slots = {}
    for name,marker,frame,watch,wake in (('shutter',SHUTTER_MARK,SHUTTER_FRAME,SHUTTER_AUTO,f['shutter_wake']),
                                         ('playback',PAIR_MARK,FRAME_SAVE,AUTO,f['live_wake'])):
        take, epoch = (PLAY_TAKE, PLAY_EPOCH) if name=='playback' else (TAKE, TAKE_EPOCH)
        config=struct.pack('<9I',0,f['live_state']|1,frame,take,CARD_EPOCH,epoch,watch,WORKSPACE,APPLE_OWNER)
        slots[name]=plan.alloc(config)
        mark,run=live_pair_task.routines(f,marker,frame,take,wake,slots[name])
        codes[name+'_pair_mark'],codes[name+'_pair_dispatch']=mark,run
    end = LINK_GUI_BUFFER+4096 if red_button else APPLE_OWNER+36
    return dict(editor_label=edit,pair_slots=slots,red_button=red_button,page_offset=allocation_size,state_offset=state,allocation_size=state+end,
                default=0,codes=codes,sizes=sizes)


def finish(plan, f, extension, identifiers):
    ids = plan.alloc(struct.pack(f'<{ROWS}I',*identifiers))
    live_history.install(plan,f,TAKE,TAKE_EPOCH,CARD_EPOCH,PLAY_TAKE,HISTORY)
    plan.put(f['shutter_position'],live_shutter.capture_position(plan,f['shutter_position']))
    for name, source in extension['codes'].items():
        source = source.replace('CONTROL_ID;',constant('r1',identifiers[0]))
        source = source.replace('CONTROL_IDS;',constant('r1',ids))
        raw = assemble(source,f[name],extension['sizes'][name])
        if name == 'live_keys':
            tail = f[name]+len(raw)
            raw += jump(tail,SITE+8,8 if tail%4==0 else 10)
        if len(raw)>extension['sizes'][name]:
            raise ValueError('Live capture code exceeds slot')
        plan.put(f[name],raw)
    plan.edit(SITE,jump(SITE,f['live_keys']), 'Observe shutter input for native movie worker',EXPECTED)
    if extension['red_button']:
        from .live_red_button import install
        install(plan,f)
    writer = live_huawei.install(plan)
    playback_export = live_huawei.install_playback_export(plan, writer)
    live_card_export.observe_mount(plan, f['live_state'], CARD_EPOCH)
    frame_save = live_frame_save.install(plan, f, FRAME_SAVE, playback_export, PLAY_TAKE, CARD_EPOCH, PLAY_EPOCH, TAKE,
                                         EDIT_SERIAL, EDIT_MOUNT, HISTORY_CHANGE, EDIT_PREF, EDIT_MOVIE, EDIT_CHANGE,
                                         red_button=extension['red_button'])
    google_writer = live_huawei.install(plan, google=True)
    google_export = live_huawei.install_playback_export(plan, google_writer)
    def google_reader(offset, take, epoch):
        reader = live_frame_save.install_readers(plan, f['live_state'], offset, google_export, take,
                                                CARD_EPOCH, epoch, google=True)
        return int(reader['captured_huawei_export'],16)
    publisher = live_card_export.install(plan, f['live_publish_entry'], f['live_state'], FRAME_SAVE, PLAY_TAKE,
                                         int(frame_save['captured_huawei_export'], 16), CARD_EPOCH, PLAY_EPOCH, AUTO, WORKSPACE, google_reader(FRAME_SAVE, PLAY_TAKE, PLAY_EPOCH))
    live_shutter.install(plan, f, SHUTTER_CONTROL, SHUTTER_AUTO, TAKE, CARD_EPOCH, TRIGGER_EPOCH)
    readers = live_frame_save.install_readers(plan, f['live_state'], SHUTTER_FRAME, playback_export, TAKE, CARD_EPOCH, TAKE_EPOCH)
    live_card_export.install(plan, f['shutter_publish_entry'], f['live_state'], SHUTTER_FRAME, TAKE,
                             int(readers['captured_huawei_export'],16), CARD_EPOCH, TAKE_EPOCH, SHUTTER_AUTO, WORKSPACE, google_reader(SHUTTER_FRAME, TAKE, TAKE_EPOCH))
    live_auto_export.install(plan, f)
    live_auto_export.observe_index_close(plan, f, ((AUTO,f['live_wake']), (SHUTTER_AUTO,f['shutter_wake'])))
    editor = live_photo_editor.install(plan, f, extension['editor_label'], extension['editor_id'],
                                       red_button=extension['red_button'])
    plan.features['live_capture_trial'] = dict(site=hex(SITE), state_offset=extension['state_offset'],
                                              default_armed=False, repeat_row=REPEAT_ROW, photo_editor=editor, stop='owned native movie command after 75 delay calls of 20 units', version=19, pair_slots=extension['pair_slots'],
                                              one_shot_consumed_on='recording attempt',
                                              movie_file_type_setting=hex(worker.MOVIE_FILE_TYPE), movie_file_type_page=VIDEO_FILE_TYPE_PAGE,
                                              preference_controls=identifiers, format_offset=FORMAT, layout_offset=LAYOUT,
                                              committed_offset=COMMITTED, trigger_preferences_offset=AT_TRIGGER,
                                              shutter_role_setting=hex(worker.SHUTTER_ROLE),
                                              shutter_position_source='recorder count on first full press',
                                              shutter_group_allocation_site=hex(live_shutter.GROUP_SITE),
                                              auto_export_offset=AUTO, auto_workspace_offset=WORKSPACE,
                                              shutter_frame_offset=SHUTTER_FRAME, shutter_allocation_site=hex(live_shutter.SITE),
                                              take_record_offset=TAKE, playback_take_offset=PLAY_TAKE, playback_epoch_offset=PLAY_EPOCH,
                                              history_count=live_history.COUNT, history_offset=HISTORY,
                                              card_epoch_offset=CARD_EPOCH, take_epoch_offset=TAKE_EPOCH,
                                              google_writer=hex(google_writer), huawei_writer=hex(writer), huawei_playback_export=hex(playback_export), frame_save=frame_save,
                                              card_huawei_publish=hex(publisher), publish_workspace=live_card_export.WORK_SIZE,
                                              settings_file=live_preferences.FILENAME, camera_verified=False)
    if extension['red_button']:
        live = plan.features['live_capture_trial']
        live.pop('repeat_row')
        live.pop('one_shot_consumed_on')
        live.update(version=29, red_button=True, menu_rows=['Off','Android','iPhone','Both'],
                    persistent_link=True, edited_cover_link=True, link_gui_buffer_offset=LINK_GUI_BUFFER,
                    cover_cancel_inputs=['playback button','shutter half-press'],
                    stop='owned native movie command after the automatic shutter and a 1 s tail')
