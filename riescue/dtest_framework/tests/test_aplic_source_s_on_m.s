;#test.name       test_aplic_source_s_on_m.s
;#test.author     ysohail@tenstorrent.com
;#test.arch       rv64
;#test.priv       super
;#test.env        bare_metal
;#test.cpus       1
;#test.paging     sv39
;#test.category   arch
;#test.class      custom
;#test.features   interrupt generation
;#test.tags
;#test.summary
;#test.summary    S-level APLIC source with SEI left in M (run with --deleg_excp_to machine) and no isr=: the M trap
;#test.summary    handler must claim the S file via stopei, otherwise SEIP stays pending and the trap refires forever.

;#set_aplic_attr(max_aplic_irq=63)
;#enable_ext_intr_id(intr=3, eiid=50, source_mode=edge1, hart=0, state=enabled, mode=s)

.section .code, "ax"

test_setup:
    ;#test_passed()

;#discrete_test(test=test01)
test01:
    li t0, SAPLIC_MMR_BASE_ADDR + 0x1cdc   # setipnum
    li t1, 3
    sw t1, 0(t0)

    # The MSI traps to M as soon as it lands; give it time, then SEIP must be clear
    li t2, 0x40
spin:
    addi t2, t2, -1
    bnez t2, spin
    csrr t0, sip
    andi t0, t0, (1 << 9)
    bnez t0, sei_still_pending
    ;#test_passed()
sei_still_pending:
    ;#test_failed()

test_cleanup:
    ;#test_passed()
