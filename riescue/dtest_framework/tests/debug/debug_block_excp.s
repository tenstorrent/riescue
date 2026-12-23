;#test.name       debug_block_excp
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
;#test.summary    Negative test: the debug block arms single step, ebreak entry and an icount trigger, then takes
;#test.summary    an exception in debug mode (illegal instruction). The ROM fail path must clear
;#test.summary    dcsr.step / dcsr.ebreak* and the armed trigger, leave through the ROM's one dret and end the
;#test.summary    test in test_failed, so the run reports a failure instead of re-entering debug mode forever.

.section .code, "ax"

test_setup:
    ;#test_passed()

;#discrete_test(test=main_test)
main_test:
    nop
debug_halt_point:
    nop
    nop
    ;#test_passed()

test_cleanup:
    ;#test_passed()

;#debug_block(name=failing, expect_cause=haltreq)
    ;#debug_arm(type=step)
    ;#debug_arm(type=ebreak)
    ;#debug_arm(type=icount, count=3)
    # Illegal instruction in debug mode -> ROM exception vector -> fail path
    .word 0x00000000
;#dret
