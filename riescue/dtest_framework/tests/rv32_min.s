;#test.name       rv32_min
;#test.arch       rv32
;#test.priv       machine super user
;#test.env        bare_metal
;#test.cpus       1
;#test.paging     disable sv32
;#test.category   arch
;#test.class      int
;#test.features   ext_v.disable ext_fp.disable

.section .code, "ax"

test_setup:
    ;#test_passed()

;#discrete_test(test=test01)
test01:
    li t0, 0x1234
    addi t0, t0, 1
    ;#test_passed()

test_cleanup:
    ;#test_passed()
