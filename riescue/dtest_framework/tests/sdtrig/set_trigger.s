;#test.name       set_trigger
;#test.author     lelmiladi
;#test.arch       rv64
;#test.priv       machine
;#test.env        bare_metal
;#test.cpus       1
;#test.paging     disable
;#test.features   ext_sdtrig.enable
;#test.category   arch
;#test.class      sdtrig
;#test.tags       sdtrig set_trigger
;#test.summary
;#test.summary    Exercises --set_trigger N / --set_trigger_types: N triggers are armed at
;#test.summary    startup over load/store watchpoints (;#rand_mem_breakpoint_pool addresses),
;#test.summary    execute breakpoints (;#rand_code_breakpoint_pool labels) and the icount
;#test.summary    trigger. Every fire is serviced by the default BREAKPOINT handler and the
;#test.summary    instruction re-executes, so the value checks below hold however many triggers
;#test.summary    fire. The test stores to and loads from the base of every pooled region and runs
;#test.summary    through every pooled code label, so each armed watchpoint and breakpoint must
;#test.summary    fire: ;#set_trigger_expect_all_fired fails the test at the end if one did not
;#test.summary    (the icount trigger included; use --rand_mem_icount_density often in S/U runs: the
;#test.summary    closing loop runs 128 instructions, past any count that density draws, so
;#test.summary    its count is reached).
;#test.summary
;#test.summary    Run with:
;#test.summary      riescued.py -t set_trigger.s --set_trigger 8 \
;#test.summary        --set_trigger_types execute,load,store,load_store
;#test.summary    Without --set_trigger no trigger is armed and the test passes the same way.
;#test.summary

# Every trigger armed by --set_trigger must have fired by the end of the test.
;#set_trigger_expect_all_fired

# Three memory regions whose linear labels seed the pool.
;#random_addr(name=rmbp_a_lin, type=linear,   size=0x1000, and_mask=0xfffffffffffff000)
;#random_addr(name=rmbp_a_phys, type=physical, size=0x1000, and_mask=0xfffffffffffff000)
;#page_mapping(lin_name=rmbp_a_lin, phys_name=rmbp_a_phys, v=1, r=1, w=1, x=0, a=1, d=1, pagesize=['4kb'])

;#random_addr(name=rmbp_b_lin, type=linear,   size=0x1000, and_mask=0xfffffffffffff000)
;#random_addr(name=rmbp_b_phys, type=physical, size=0x1000, and_mask=0xfffffffffffff000)
;#page_mapping(lin_name=rmbp_b_lin, phys_name=rmbp_b_phys, v=1, r=1, w=1, x=0, a=1, d=1, pagesize=['4kb'])

;#random_addr(name=rmbp_c_lin, type=linear,   size=0x1000, and_mask=0xfffffffffffff000)
;#random_addr(name=rmbp_c_phys, type=physical, size=0x1000, and_mask=0xfffffffffffff000)
;#page_mapping(lin_name=rmbp_c_lin, phys_name=rmbp_c_phys, v=1, r=1, w=1, x=0, a=1, d=1, pagesize=['4kb'])

;#random_addr(name=rmbp_d_lin, type=linear,   size=0x1000, and_mask=0xfffffffffffff000)
;#random_addr(name=rmbp_d_phys, type=physical, size=0x1000, and_mask=0xfffffffffffff000)
;#page_mapping(lin_name=rmbp_d_lin, phys_name=rmbp_d_phys, v=1, r=1, w=1, x=0, a=1, d=1, pagesize=['4kb'])

;#init_memory @rmbp_a_lin
    .dword 0
;#init_memory @rmbp_b_lin
    .dword 0
;#init_memory @rmbp_c_lin
    .dword 0
;#init_memory @rmbp_d_lin
    .dword 0

# Two pool directives — the apply step must accumulate addresses from BOTH.
;#rand_mem_breakpoint_pool(addresses=[rmbp_a_lin, rmbp_b_lin])
;#rand_mem_breakpoint_pool(addresses=[rmbp_c_lin, rmbp_d_lin])

# Code labels execute breakpoints may be armed on.
;#rand_code_breakpoint_pool(addresses=[st_code_0, st_code_1, st_code_2, st_code_3])
;#rand_code_breakpoint_pool(addresses=[st_code_4, st_code_5, st_code_6, st_code_7])

.section .code, "ax"

test_setup:
    ;#test_passed()

#####################
# set_trigger_loads_stores_and_code
# Loads/stores across the pooled memories with pooled code labels in between. The
# values are checked at the end: a trigger that fires must leave the interrupted
# code untouched (including t0/t1, which the test keeps live across the labels).
#####################
;#discrete_test(test=set_trigger_loads_stores_and_code)
set_trigger_loads_stores_and_code:
    li      s0, rmbp_a_lin
    li      s1, rmbp_b_lin
    li      s2, rmbp_c_lin
    li      s3, rmbp_d_lin

    li      t0, 0x1111
    li      t1, 0x2222
    li      s4, 0x10
st_code_0:
    li      s5, 0x20
    li      s6, 0x30

st_code_1:
    sd      s4, 0(s0)
    ld      a0, 0(s0)
st_code_2:
    sw      s5, 8(s0)
    lw      a1, 8(s0)

    sd      s6, 0(s1)
st_code_3:
    ld      a2, 0(s1)
    sh      s4, 16(s1)
    lh      a3, 16(s1)

st_code_4:
    sd      s4, 0(s2)
    ld      a4, 0(s2)
    sb      s5, 24(s2)
st_code_5:
    lb      a5, 24(s2)

    sd      s6, 0(s3)
    ld      a6, 0(s3)
st_code_6:
    sb      s4, 32(s3)
    lb      a7, 32(s3)

    # Hit each region a second time so a re-armed trigger can fire again.
    ld      s7, 0(s0)
    ld      s8, 0(s1)
st_code_7:
    ld      s9, 0(s2)
    ld      s10, 0(s3)

    # t0/t1 survived every trap
    li      t2, 0x1111
    bne     t0, t2, set_trigger_fail
    li      t2, 0x2222
    bne     t1, t2, set_trigger_fail
    # Loaded values match what was stored
    bne     a0, s4, set_trigger_fail
    bne     a1, s5, set_trigger_fail
    bne     a2, s6, set_trigger_fail
    bne     a3, s4, set_trigger_fail
    bne     a4, s4, set_trigger_fail
    bne     a5, s5, set_trigger_fail
    bne     a6, s6, set_trigger_fail
    bne     a7, s4, set_trigger_fail
    bne     s7, s4, set_trigger_fail
    bne     s8, s6, set_trigger_fail
    bne     s9, s4, set_trigger_fail
    bne     s10, s6, set_trigger_fail
    # Run past the icount trigger's count: --rand_mem_icount_density often draws 1-100 and the code above
    # retires fewer instructions than that in S/U, so ;#set_trigger_expect_all_fired could miss the fire
    li      t2, 64
st_icount_spin:
    addi    t2, t2, -1
    bnez    t2, st_icount_spin
    ;#test_passed()
set_trigger_fail:
    ;#test_failed()

test_cleanup:
    ;#test_passed()

.section .data
    .dword 0xc001c0de
