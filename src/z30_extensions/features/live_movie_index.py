"""C 1.20 picture order at the end of a movie opened by the Live cover editor."""
from ..assembly import assemble, constant, invoke, jump


def install(plan, functions, cap):
    site = 0x10541FB4
    order = plan.alloc(bytes(208))
    # C 1.20 maps each complete group of three to 2, 3, 1. A final group
    # containing only its first picture must request that picture itself.
    # The file reader owns the open context and reads its count at +0x938.
    # Only consult editor state on this boundary. Other reads take the original path.
    code = f'''
        mls r1,r1,r3,r0
        cmp r1,#1
        bne normal
        {constant('r12', 0xc1810eb8)}
        ldr.w r12,[r12]
        cmp r12,#0
        beq normal
        ldr.w r12,[r12,#0x938]
        cmp r0,r12
        bne normal
        push {{r0-r4,lr}}
        {invoke(functions['live_state'])}
        movs r4,r0
        beq restore
        ldr r0,[r4,#{cap.worker.ARM}]
        cmp r0,#3
        bne restore
        ldr r0,[r4,#{cap.EDIT_MOUNT}]
        ldr r1,[r4,#{cap.CARD_EPOCH}]
        cmp r0,r1
        bne restore
        ldr r0,[r4,#{cap.EDIT_CHANGE}]
        ldr r1,[r4,#{cap.HISTORY_CHANGE}]
        cmp r0,r1
        bne restore
        tst r1,#1
        bne restore
        {invoke(0x104e68a2)}
        cmp r0,#0
        beq restore
        ldr r1,[r4,#{cap.EDIT_MOVIE}]
        cmp r0,r1
        bne restore
        pop {{r0-r4,lr}}
        {constant('r12', 0x10541fcb)}
        bx r12
    restore:
        pop {{r0-r4,lr}}
    normal:
        cmp r1,#1
        bne remaining
        {constant('r12', 0x10541fc5)}
        bx r12
    remaining:
        {constant('r12', 0x10541fbd)}
        bx r12
    '''
    plan.put(order, assemble(code, order, 208))
    plan.edit(site, jump(site, order), 'Read the final unpaired picture in the Live cover editor',
              bytes.fromhex('01fb1301012903d0'))
    return order
