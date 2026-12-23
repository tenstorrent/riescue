;#test.name       debug_block
;#test.author     lelmiladi
;#test.arch       rv64
;#test.priv       machine
;#test.env        bare_metal
;#test.cpus       1
;#test.paging     disable
;#test.category   arch
;#test.class      debug
;#test.features   ext_v.disable
;#test.tags       debug sdtrig
;#test.summary    One ;#debug_block(): an external halt request (cli test: Whisper enter_debug at debug_halt_point,
;#test.summary    dcsr.cause=3) lands in the debug ROM, the block runs, ;#dret resumes at dpc and the test checks
;#test.summary    the block's store, the registers the ROM restored and the debug_* status words. The block itself
;#test.summary    checks dcsr.cause, the mode it was entered from and dpc on entry.

;#random_addr(name=lin1,  type=linear,   size=0x1000, and_mask=0xfffffffffffff000)
;#random_addr(name=phys1, type=physical, size=0x1000, and_mask=0xfffffffffffff000)
;#page_mapping(lin_name=lin1, phys_name=phys1, v=1, r=1, w=1, a=1, d=1, pagesize=['4kb'])

.section .code, "ax"

test_setup:
    li t0, lin1
    sd zero, 0(t0)
    ;#test_passed()

;#discrete_test(test=main_test)
main_test:
    # The scheduler runs main_test several times; the halt request lands here only once (first pass on
    # the ISS), so the marker and the status words are left untouched by later passes.
    li a0, 0x1111
    li a1, 0x2222
    li s2, 0x3333
    li t2, 0x4444
    nop
debug_halt_point:
    nop
    nop
    # The ROM restored every register the block clobbered
    li t0, 0x1111
    bne a0, t0, main_test_fail
    li t0, 0x2222
    bne a1, t0, main_test_fail
    li t0, 0x3333
    bne s2, t0, main_test_fail
    li t0, 0x4444
    bne t2, t0, main_test_fail
    # The block stored the marker from debug mode
    li t0, lin1
    ld t1, 0(t0)
    li t2, 0xd3b06b10c
    bne t1, t2, main_test_fail
    # Exactly one entry, cause 3 (halt request), dpc at the halt point, no failed entry check
    li t0, debug_entry_count
    ld t1, 0(t0)
    li t2, 1
    bne t1, t2, main_test_fail
    li t0, debug_last_cause
    ld t1, 0(t0)
    li t2, 3
    bne t1, t2, main_test_fail
    li t0, debug_last_dpc
    ld t1, 0(t0)
    la t2, debug_halt_point
    bne t1, t2, main_test_fail
    li t0, debug_dpc_mismatch
    ld t1, 0(t0)
    bnez t1, main_test_fail
    li t0, debug_prv_mismatch
    ld t1, 0(t0)
    bnez t1, main_test_fail
    ;#test_passed()
main_test_fail:
    ;#test_failed()

test_cleanup:
    ;#test_passed()

;#debug_block(name=store_marker, expect_cause=haltreq, expect_prv=m, expect_dpc=debug_halt_point)
    # Runs in debug mode; every GPR is saved by the ROM prologue and restored by ;#dret
    li a0, lin1
    li a1, 0xd3b06b10c
    sd a1, 0(a0)
    li s2, 0
    li t2, 0
    li t0, 0
    li t1, 0
;#dret
