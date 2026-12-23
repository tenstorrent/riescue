;#test.name       debug_blocks_policy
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
;#test.summary    Three interchangeable ;#debug_block()s (first entry: cli test Whisper enter_debug at debug_halt_point):
;#test.summary    each re-arms an icount trigger until four entries happened.
;#test.summary    With --debug_blocks_policy in_order/random_order the dispatcher cycles through all blocks (every
;#test.summary    counter >= 1); with pick_one (DEBUG_ROM_BLOCKS == 1) one block takes all four entries.

.section .code, "ax"

test_setup:
    ;#test_passed()

;#discrete_test(test=main_test)
main_test:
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
    li t0, debug_entry_count
    ld t1, 0(t0)
    li t2, 4
    bne t1, t2, main_test_fail
    li t0, debug_cause_mismatch
    ld t1, 0(t0)
    bnez t1, main_test_fail
    li t0, debug_block_a_count
    ld t3, 0(t0)
    li t0, debug_block_b_count
    ld t4, 0(t0)
    li t0, debug_block_c_count
    ld t5, 0(t0)
    add t1, t3, t4
    add t1, t1, t5
    bne t1, t2, main_test_fail
    li t0, DEBUG_ROM_BLOCKS
    li t1, 1
    bne t0, t1, main_test_all_blocks
    # pick_one: the block table holds one block, which took every entry
    beq t3, t2, main_test_pass
    beq t4, t2, main_test_pass
    beq t5, t2, main_test_pass
    j main_test_fail
main_test_all_blocks:
    # in_order / random_order: the dispatcher cycled through all three blocks
    beqz t3, main_test_fail
    beqz t4, main_test_fail
    beqz t5, main_test_fail
main_test_pass:
    ;#test_passed()
main_test_fail:
    ;#test_failed()

test_cleanup:
    ;#test_passed()

;#debug_block(name=a)
    li t1, debug_entry_count_pa
    ld t0, 0(t1)
    li t1, 4
    bge t0, t1, 1f
    ;#debug_arm(type=icount, count=5)
    j 2f
1:
    ;#debug_disarm(type=icount)
2:
;#dret

;#debug_block(name=b)
    li t1, debug_entry_count_pa
    ld t0, 0(t1)
    li t1, 4
    bge t0, t1, 1f
    ;#debug_arm(type=icount, count=5)
    j 2f
1:
    ;#debug_disarm(type=icount)
2:
;#dret

;#debug_block(name=c)
    li t1, debug_entry_count_pa
    ld t0, 0(t1)
    li t1, 4
    bge t0, t1, 1f
    ;#debug_arm(type=icount, count=5)
    j 2f
1:
    ;#debug_disarm(type=icount)
2:
;#dret
