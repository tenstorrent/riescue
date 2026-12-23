;#test.name       skip_instr_page_boundary
;#test.author     lelmiladi@tenstorrent.com
;#test.arch       rv64
;#test.priv       machine super any
;#test.env        bare_metal
;#test.cpus       1
;#test.paging     sv39 sv48 sv57 any
;#test.category   arch
;#test.class      exception
;#test.tags       skip_instruction page_boundary
;#test.summary
;#test.summary    Test for skip_instruction_for_unexpected trap handler.
;#test.summary
;#test.summary    This test verifies that the trap handler correctly skips
;#test.summary    faulting instructions and advances PC appropriately.
;#test.summary    The handler uses lhu (2-byte load) to read the faulting
;#test.summary    instruction to avoid crossing page boundaries.
;#test.summary
;#test.summary    test01: Load instruction causing fault
;#test.summary    test02: Store instruction causing fault
;#test.summary    test03: Multiple faults in sequence
;#test.summary

#####################
# Random addresses
#####################
;#random_addr(name=lin1, type=linear, size=0x1000, and_mask=0xfffffffffffff000)
;#random_addr(name=phys1, type=physical, size=0x1000, and_mask=0xfffffffffffff000)
;#page_mapping(lin_name=lin1, phys_name=phys1, v=1, r=1, w=1, x=1, a=1, d=1, pagesize=['4kb'])

.section .code, "ax"

#####################
# test_setup
#####################
test_setup:
    nop

#####################
# test01: Load instruction causing fault
# Verify skip works for load access faults
#####################
;#discrete_test(test=test01)
test01:
    li a0, -1           # Load invalid address (0xFFFF...FFFF)
    # Load from invalid address - should fault and be skipped
    ld a1, 0(a0)        # 4-byte load -> LOAD_ACCESS_FAULT
    # If we reach here, skip worked correctly
    li a2, 0xc0de0001   # Marker that we continued past the fault
    ;#test_passed()

#####################
# test02: Store instruction causing fault
# Verify skip works for store access faults
#####################
;#discrete_test(test=test02)
test02:
    li a0, -1           # Load invalid address
    li a1, 0xdeadbeef   # Value to store
    # Store to invalid address - should fault and be skipped
    sd a1, 0(a0)        # 4-byte store -> STORE_ACCESS_FAULT
    # If we reach here, skip worked correctly
    li a2, 0xc0de0002   # Marker that we continued past the fault
    ;#test_passed()

#####################
# test03: Multiple faults in sequence
# Verifies correct handling of multiple skipped instructions
#####################
;#discrete_test(test=test03)
test03:
    li a0, -1           # Load invalid address

    # First fault: load doubleword
    ld a1, 0(a0)        # -> skip

    # Second fault: load word
    lw a2, 0(a0)        # -> skip

    # Third fault: store doubleword
    sd a3, 0(a0)        # -> skip

    # Fourth fault: store word
    sw a4, 0(a0)        # -> skip

    # If we reach here, all skips worked correctly
    li a5, 0xc0de0003   # Marker
    ;#test_passed()

#####################
# test_cleanup
#####################
test_cleanup:
    ;#test_passed()

#####################
# Data section
#####################
.section .data
test_data:
    .dword 0xdeadbeef
