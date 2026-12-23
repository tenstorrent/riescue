;#test.name       debug_blocks_chain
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
;#test.summary    Five ;#debug_block()s dispatched in file order, each armed by the previous one from debug mode:
;#test.summary    halt request (cli test: Whisper enter_debug at debug_halt_point) -> icount trigger -> execute
;#test.summary    trigger -> ebreak (dcsr.ebreakm) -> single step. Every block checks dcsr.cause on entry, the trigger
;#test.summary    blocks the hit bit of their slot, and dpc where it is exact (execute trigger: the trigger PC, ebreak:
;#test.summary    the ebreak itself); the test
;#test.summary    checks the entry counters afterwards.

.section .code, "ax"

test_setup:
    ;#test_passed()

;#discrete_test(test=main_test)
main_test:
    # The chain runs on the first scheduler pass only; later passes find everything disarmed.
    nop
debug_halt_point:
    nop
    nop
    nop
    nop
    nop
    nop
    nop
    nop
    nop
    nop
exec_point:
    nop
    nop
    # ebreak only while the chain is live (dcsr.ebreakm set by the exec_hit block), later passes skip it
    li t0, debug_entry_count
    ld t1, 0(t0)
    li t2, 3
    bne t1, t2, main_test_checks
.option push
.option norvc
ebreak_point:
    ebreak
.option pop
    nop
    nop
main_test_checks:
    li t0, debug_entry_count
    ld t1, 0(t0)
    li t2, 5
    bne t1, t2, main_test_fail
    li t0, debug_last_cause
    ld t1, 0(t0)
    li t2, 4
    bne t1, t2, main_test_fail
    li t0, debug_cause_mismatch
    ld t1, 0(t0)
    bnez t1, main_test_fail
    li t0, debug_hit_mismatch
    ld t1, 0(t0)
    bnez t1, main_test_fail
    li t0, debug_dpc_mismatch
    ld t1, 0(t0)
    bnez t1, main_test_fail
    li t0, debug_block_halt_count
    ld t1, 0(t0)
    li t2, 1
    bne t1, t2, main_test_fail
    li t0, debug_block_icount_hit_count
    ld t1, 0(t0)
    bne t1, t2, main_test_fail
    li t0, debug_block_exec_hit_count
    ld t1, 0(t0)
    bne t1, t2, main_test_fail
    li t0, debug_block_ebreak_hit_count
    ld t1, 0(t0)
    bne t1, t2, main_test_fail
    li t0, debug_block_step_hit_count
    ld t1, 0(t0)
    bne t1, t2, main_test_fail
    ;#test_passed()
main_test_fail:
    ;#test_failed()

test_cleanup:
    ;#test_passed()

;#debug_block(name=halt, expect_cause=haltreq)
    ;#debug_arm(type=icount, count=6)
;#dret

;#debug_block(name=icount_hit, expect_cause=trigger, expect_trigger=8, expect_prv=m)
    ;#debug_disarm(type=icount)
    ;#debug_arm(type=execute, addr=exec_point)
;#dret

;#debug_block(name=exec_hit, expect_cause=trigger, expect_trigger=0, expect_dpc=exec_point)
    ;#debug_disarm(type=execute)
    ;#debug_arm(type=ebreak)
;#dret

;#debug_block(name=ebreak_hit, expect_cause=ebreak, expect_dpc=ebreak_point)
    ;#debug_skip_dpc(size=4)
    ;#debug_disarm(type=ebreak)
    ;#debug_arm(type=step)
;#dret

;#debug_block(name=step_hit, expect_cause=step, expect_prv=m)
    ;#debug_disarm(type=step)
;#dret
