# SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC
# SPDX-License-Identifier: Apache-2.0

;#test.name       test_pma_gstage
;#test.author     ysohail@tenstorrent.com
;#test.arch       rv64
;#test.priv       super user
;#test.env        virtualized
;#test.cpus       1
;#test.paging     sv39 sv48 sv57
;#test.paging_g   sv39 sv48 sv57
;#test.category   arch
;#test.class      pma
;#test.features
;#test.tags       pma pte_pma
;#test.summary
;#test.summary    page_mapping pma_*_leaf_gleaf / _glevel<G>: place g-stage page-table frames in a PMA
;#test.summary
;#test.summary    test01: the g-stage tables translating lin_gdata's GPA sit in a noncacheable PMA
;#test.summary    test02: the g-stage table translating lin_gvs's VS leaf table sits in a PMA
;#test.summary    test03: two VS tables of lin_gvs2 (with their g-stage level-1 tables) share one PMA

;#random_addr(name=lin_gdata, type=linear, size=0x1000, and_mask=0xfffffffffffff000)
;#random_addr(name=phys_gdata, type=physical, size=0x1000, and_mask=0xfffffffffffff000)
;#page_mapping(lin_name=lin_gdata, phys_name=phys_gdata, v=1, r=1, w=1, a=1, d=1, pagesize=['4kb'], gstage_vs_leaf_pagesize=['4kb'], pma_cacheable_leaf_gleaf=0, pma_cacheable_glevel1=0)

;#random_addr(name=lin_gvs, type=linear, size=0x1000, and_mask=0xfffffffffffff000)
;#random_addr(name=phys_gvs, type=physical, size=0x1000, and_mask=0xfffffffffffff000)
;#page_mapping(lin_name=lin_gvs, phys_name=phys_gvs, v=1, r=1, w=1, a=1, d=1, pagesize=['4kb'], pma_cacheable=0, pma_cacheable_level0_glevel0=0)

;#random_addr(name=lin_gvs2, type=linear, size=0x1000, and_mask=0xfffffffffffff000)
;#random_addr(name=phys_gvs2, type=physical, size=0x1000, and_mask=0xfffffffffffff000)
;#page_mapping(lin_name=lin_gvs2, phys_name=phys_gvs2, v=1, r=1, w=1, a=1, d=1, pagesize=['4kb'], gstage_vs_nonleaf_pagesize=['4kb', '2mb'], pma_cacheable_level0=0, pma_cacheable_level1=0, pma_cacheable_level0_glevel1=0, pma_cacheable_level1_glevel1=0)

.section .code, "ax"

test_setup:
    ;#test_passed()

;#discrete_test(test=test01)
test01:
    li t0, lin_gdata
    li t1, 0x0123456789abcdef
    sd t1, 0(t0)
    ld t2, 0(t0)
    bne t1, t2, test01_fail
    ;#test_passed()
test01_fail:
    ;#test_failed()

;#discrete_test(test=test02)
test02:
    li t0, lin_gvs
    li t1, 0x5a5a5a5a5a5a5a5a
    sd t1, 0(t0)
    ld t2, 0(t0)
    bne t1, t2, test02_fail
    ;#test_passed()
test02_fail:
    ;#test_failed()

;#discrete_test(test=test03)
test03:
    li t0, lin_gvs2
    li t1, 0x0f0f0f0f0f0f0f0f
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
