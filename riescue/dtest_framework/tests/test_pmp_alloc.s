# SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC
# SPDX-License-Identifier: Apache-2.0

;#test.name       test_pmp_alloc
;#test.author     ysohail@tenstorrent.com
;#test.arch       rv64
;#test.priv       super user
;#test.env        bare_metal virtualized
;#test.cpus       1
;#test.paging     sv39 sv48 sv57
;#test.category   arch
;#test.class      pmp
;#test.features
;#test.tags       pmp in_pmp pte_pmp
;#test.summary
;#test.summary    Per-address PMP entries: random_addr in_pmp and page_mapping pmp_*.
;#test.summary    M-mode ignores unlocked PMP entries, so every check runs in S/U (or VS/VU).
;#test.summary
;#test.summary    test01: r-only in_pmp page: load OK, store -> store access fault
;#test.summary    test02: rw no-x in_pmp page: load/store OK, fetch -> instruction access fault
;#test.summary    test03: in_pma + in_pmp page: one region carries both entries; load/store OK
;#test.summary    test04: pmp_read_level0=0: the leaf PT read faults -> load access fault
;#test.summary            (virtualized: the VS leaf table's HPA is PMP-checked on the implicit
;#test.summary            G-stage-translated access, still reported as a load access fault)
;#test.summary    test05: plain pmp_read=0 on a 4 KiB page names its leaf table: as test04

;#random_addr(name=ro_lin, type=linear, size=0x1000, and_mask=0xfffffffffffff000)
;#random_addr(name=ro_phys, type=physical, size=0x1000, and_mask=0xfffffffffffff000, pmp_read=1, pmp_write=0, pmp_execute=0)
;#page_mapping(lin_name=ro_lin, phys_name=ro_phys, v=1, r=1, w=1, a=1, d=1, pagesize=['4kb'])

;#random_addr(name=nx_lin, type=linear, size=0x1000, and_mask=0xfffffffffffff000)
;#random_addr(name=nx_phys, type=physical, size=0x1000, and_mask=0xfffffffffffff000, pmp_execute=0)
;#page_mapping(lin_name=nx_lin, phys_name=nx_phys, v=1, r=1, w=1, x=1, a=1, d=1, pagesize=['4kb'])

;#random_addr(name=combo_lin, type=linear, size=0x1000, and_mask=0xfffffffffffff000)
;#random_addr(name=combo_phys, type=physical, size=0x1000, and_mask=0xfffffffffffff000, pma_kind=main, pma_cacheable=0, pmp_execute=0)
;#page_mapping(lin_name=combo_lin, phys_name=combo_phys, v=1, r=1, w=1, a=1, d=1, pagesize=['4kb'])

;#random_addr(name=walk_lin, type=linear, size=0x1000, and_mask=0xfffffffffffff000)
;#page_mapping(lin_name=walk_lin, phys_name=&random, v=1, r=1, w=1, a=1, d=1, pagesize=['4kb'], pmp_read_level0=0)

;#random_addr(name=leaf_lin, type=linear, size=0x1000, and_mask=0xfffffffffffff000)
;#page_mapping(lin_name=leaf_lin, phys_name=&random, v=1, r=1, w=1, a=1, d=1, pagesize=['4kb'], pmp_read=0)

.section .code, "ax"

test_setup:
    ;#test_passed()

# t0 = PA, t1 = region base, t2 = region size: fail unless PA is inside the region
.macro IN_REGION pa, base, size, fail
    li t0, \pa
    li t1, \base
    sub t0, t0, t1
    li t2, \size
    bgeu t0, t2, \fail
.endm

;#discrete_test(test=test01)
test01:
    IN_REGION ro_phys, pmp_ro_phys_base, pmp_ro_phys_size, test01_fail
    li t0, ro_lin
    ld t1, 0(t0)
    OS_SETUP_CHECK_EXCP STORE_ACCESS_FAULT, test01_store, test01_ret, ro_lin
    li a0, ro_lin
    li a1, 0x1234
test01_store:
    sd a1, 0(a0)
    j test01_fail
test01_ret:
    ;#test_passed()
test01_fail:
    ;#test_failed()

;#discrete_test(test=test02)
test02:
    IN_REGION nx_phys, pmp_nx_phys_base, pmp_nx_phys_size, test02_fail
    li t0, nx_lin
    li t1, 0x5a5a5a5a5a5a5a5a
    sd t1, 0(t0)
    ld t2, 0(t0)
    bne t1, t2, test02_fail
    OS_SETUP_CHECK_EXCP INSTRUCTION_ACCESS_FAULT, nx_lin, test02_ret, nx_lin, 0, 0, 1
    li a0, nx_lin
    jalr ra, a0, 0
    j test02_fail
test02_ret:
    ;#test_passed()
test02_fail:
    ;#test_failed()

;#discrete_test(test=test03)
test03:
    IN_REGION combo_phys, pmp_combo_phys_base, pmp_combo_phys_size, test03_fail
    # One span: the PMP entry covers exactly the PMA region
    li t0, pmp_combo_phys_base
    li t1, pma_combo_phys_base
    bne t0, t1, test03_fail
    li t0, pmp_combo_phys_size
    li t1, pma_combo_phys_size
    bne t0, t1, test03_fail
    li t0, combo_lin
    li t1, 0x1122334455667788
    sd t1, 0(t0)
    ld t2, 0(t0)
    bne t1, t2, test03_fail
    ;#test_passed()
test03_fail:
    ;#test_failed()

;#discrete_test(test=test04)
test04:
    OS_SETUP_CHECK_EXCP LOAD_ACCESS_FAULT, test04_load, test04_ret, walk_lin
    li a0, walk_lin
test04_load:
    ld a1, 0(a0)
    j test04_fail
test04_ret:
    ;#test_passed()
test04_fail:
    ;#test_failed()

;#discrete_test(test=test05)
test05:
    OS_SETUP_CHECK_EXCP LOAD_ACCESS_FAULT, test05_load, test05_ret, leaf_lin
    li a0, leaf_lin
test05_load:
    ld a1, 0(a0)
    j test05_fail
test05_ret:
    ;#test_passed()
test05_fail:
    ;#test_failed()

test_cleanup:
    ;#test_passed()

.section .data
test_data:
    .word 0x0
