;#test.name       set_trigger_unreached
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
;#test.summary    Negative test for ;#set_trigger_expect_all_fired. The pool lists two
;#test.summary    addresses but the test only accesses one of them, so with
;#test.summary      riescued.py -t set_trigger_unreached.s --set_trigger 2 --set_trigger_types load_store
;#test.summary    one of the two armed watchpoints never fires and the end-of-test check must
;#test.summary    FAIL the test. With --set_trigger 1 the outcome depends on which address is
;#test.summary    drawn; without --set_trigger the test passes.
;#test.summary

;#random_addr(name=reached_lin, type=linear,   size=0x1000, and_mask=0xfffffffffffff000)
;#random_addr(name=reached_phys, type=physical, size=0x1000, and_mask=0xfffffffffffff000)
;#page_mapping(lin_name=reached_lin, phys_name=reached_phys, v=1, r=1, w=1, x=0, a=1, d=1, pagesize=['4kb'])

;#random_addr(name=unreached_lin, type=linear,   size=0x1000, and_mask=0xfffffffffffff000)
;#random_addr(name=unreached_phys, type=physical, size=0x1000, and_mask=0xfffffffffffff000)
;#page_mapping(lin_name=unreached_lin, phys_name=unreached_phys, v=1, r=1, w=1, x=0, a=1, d=1, pagesize=['4kb'])

;#init_memory @reached_lin
    .dword 0
;#init_memory @unreached_lin
    .dword 0

;#rand_mem_breakpoint_pool(addresses=[reached_lin, unreached_lin])
;#set_trigger_expect_all_fired

.section .code, "ax"

test_setup:
    ;#test_passed()

;#discrete_test(test=set_trigger_one_region_only)
set_trigger_one_region_only:
    li      s0, reached_lin
    li      s1, 0x55
    sd      s1, 0(s0)
    ld      a0, 0(s0)
    bne     a0, s1, set_trigger_unreached_fail
    ;#test_passed()
set_trigger_unreached_fail:
    ;#test_failed()

test_cleanup:
    ;#test_passed()

.section .data
    .dword 0xc001c0de
