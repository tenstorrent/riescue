# SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC
# SPDX-License-Identifier: Apache-2.0

;#test.name       test_pte_pma
;#test.author     ysohail@tenstorrent.com
;#test.arch       rv64
;#test.priv       super user
;#test.env        bare_metal virtualized
;#test.cpus       1
;#test.paging     sv39 sv48 sv57
;#test.category   arch
;#test.class      pma
;#test.features
;#test.tags       pma pte_pma
;#test.summary
;#test.summary    page_mapping pma_*: place a mapping's page-table frames in a PMA
;#test.summary
;#test.summary    test01: lin_all's leaf (plain) and non-leaf (_nonleaf) tables sit in one noncacheable PMA
;#test.summary    test02: lin_leaf's leaf table sits in a noncacheable PMA; its leaf PTE reads back through modify_pt
;#test.summary    test03: per-level pma_* keys on one mapping

;#random_addr(name=lin_all, type=linear, size=0x1000, and_mask=0xfffffffffffff000)
;#random_addr(name=phys_all, type=physical, size=0x1000, and_mask=0xfffffffffffff000)
;#page_mapping(lin_name=lin_all, phys_name=phys_all, v=1, r=1, w=1, a=1, d=1, pagesize=['4kb'], pma_kind=main, pma_cacheable=0, pma_kind_nonleaf=main, pma_cacheable_nonleaf=0)

;#random_addr(name=lin_leaf, type=linear, size=0x1000, and_mask=0xfffffffffffff000)
;#random_addr(name=phys_leaf, type=physical, size=0x1000, and_mask=0xfffffffffffff000)
;#page_mapping(lin_name=lin_leaf, phys_name=phys_leaf, v=1, r=1, w=1, a=1, d=1, pagesize=['4kb'], modify_pt=1, pma_kind_level0=main, pma_cacheable_level0=0, pma_amo_level0=none)

;#random_addr(name=lin_mixed, type=linear, size=0x1000, and_mask=0xfffffffffffff000)
;#random_addr(name=phys_mixed, type=physical, size=0x1000, and_mask=0xfffffffffffff000)
;#page_mapping(lin_name=lin_mixed, phys_name=phys_mixed, v=1, r=1, w=1, a=1, d=1, pagesize=['4kb'], pma_cacheable_level0=0, pma_cacheable_level1=0, pma_amo_level1=none)

.section .code, "ax"

test_setup:
    ;#test_passed()

;#discrete_test(test=test01)
test01:
    li t0, lin_all
    li t1, 0x0123456789abcdef
    sd t1, 0(t0)
    ld t2, 0(t0)
    bne t1, t2, test01_fail
    ;#test_passed()
test01_fail:
    ;#test_failed()

;#discrete_test(test=test02)
test02:
    # Read the leaf PTE back from its PMA-placed table through the modify_pt window
    li t0, lin_leaf__pt_level0
    ld t1, 0(t0)
    andi t1, t1, 1
    beqz t1, test02_fail
    li t0, lin_leaf
    li t1, 0x5a5a5a5a5a5a5a5a
    sd t1, 0(t0)
    ld t2, 0(t0)
    bne t1, t2, test02_fail
    ;#test_passed()
test02_fail:
    ;#test_failed()

;#discrete_test(test=test03)
test03:
    li t0, lin_mixed
    li t1, 0x1122334455667788
    sd t1, 0(t0)
    ld t2, 0(t0)
    bne t1, t2, test03_fail
    ;#test_passed()
test03_fail:
    ;#test_failed()

test_cleanup:
    ;#test_passed()

.section .data
test_data:
    .word 0x0
