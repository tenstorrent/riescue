;#test.name       debug_discrete_test
;#test.author     dtest
;#test.arch       rv64
;#test.priv       any
;#test.env        bare_metal
;#test.cpus       1
;#test.paging     any
;#test.category   arch
;#test.class      debug
;#test.features   not_hooked_up_yet
;#test.tags       debug
;#test.summary    Minimal ;#debug_block(): compile and content check only (nothing halts the hart into the block).

;#random_data(name=data1, type=bits32, and_mask=0xfffffff0)
;#random_addr(name=lin1,  type=linear,   size=0x1000, and_mask=0xfffffffffffff000)
;#random_addr(name=phys1, type=physical, size=0x1000, and_mask=0xfffffffffffff000)
;#page_mapping(lin_name=lin1, phys_name=phys1, v=1, r=1, w=1, a=1, d=1, pagesize=['4kb'])

.section .code_super_0, "ax"
    OS_RETURN_TO_TEST_MODE

.section .code_user_0, "ax"
    OS_RETURN_TO_TEST_MODE

.section .code_machine_0, "ax"
    OS_RETURN_TO_TEST_MODE

.section .code, "ax"

test_setup:
    OS_SWITCH_TO_MACHINE
    OS_SWITCH_TO_SUPER
    OS_SWITCH_TO_USER
    ;#test_passed()

;#discrete_test(test=main_test)
main_test:
    nop
    ;#test_passed()

test_cleanup:
    ;#test_passed()

;#debug_block(name=legacy_body)
    # Runs in debug mode from the debug ROM once an external halt request lands the hart in the ROM
    # entry vector. Every GPR is saved by the ROM prologue and restored by ;#dret.
    nop
    addi x0, x0, 0
;#dret
