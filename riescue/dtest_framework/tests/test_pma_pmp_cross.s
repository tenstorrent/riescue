# SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC
# SPDX-License-Identifier: Apache-2.0

;#test.name       test_pma_pmp_cross
;#test.author     ysohail@tenstorrent.com
;#test.arch       rv64
;#test.priv       super user
;#test.env        bare_metal virtualized
;#test.cpus       1
;#test.paging     sv39 sv48 sv57
;#test.category   arch
;#test.class      pmp
;#test.features
;#test.tags       pmp pma in_pmp in_pma pma_size pmp_size
;#test.summary
;#test.summary    Crosses of page size, PMA size and PMP size. Each address is a span of exact
;#test.summary    pma_size / pmp_size entries; the page around it may be larger or smaller.
;#test.summary    Flipping the bit at a region's size leaves that region but stays in the page.
;#test.summary
;#test.summary    test01: 64 B read-only PMP inside a 4 KiB page
;#test.summary    test02: 2 MiB page > 4 KiB noncacheable PMA > 64 B read-only PMP
;#test.summary    test03: 2 MiB page > 4 KiB read-only io PMA (main memory is RWX or none)
;#test.summary    test04: 64 KiB read-only PMP over a 4 KiB page
;#test.summary    test05: 2 MiB page > 8 KiB read-only PMP > 4 KiB PMA

;#random_addr(name=a_lin, type=linear, size=0x40, and_mask=0xffffffffffffffc0)
;#random_addr(name=a_phys, type=physical, size=0x40, and_mask=0xffffffffffffffc0, pmp_size=0x40, pmp_write=0, pmp_execute=0)
;#page_mapping(lin_name=a_lin, phys_name=a_phys, v=1, r=1, w=1, a=1, d=1, pagesize=['4kb'])

;#random_addr(name=b_lin, type=linear, size=0x40, and_mask=0xffffffffffffffc0)
;#random_addr(name=b_phys, type=physical, size=0x40, and_mask=0xffffffffffffffc0, pma_size=0x1000, pma_kind=main, pma_cacheable=0, pma_amo=none, pmp_size=0x40, pmp_write=0, pmp_execute=0)
;#page_mapping(lin_name=b_lin, phys_name=b_phys, v=1, r=1, w=1, a=1, d=1, pagesize=['2mb'])

;#random_addr(name=c_lin, type=linear, size=0x40, and_mask=0xffffffffffffffc0)
;#random_addr(name=c_phys, type=physical, size=0x40, and_mask=0xffffffffffffffc0, pma_size=0x1000, pma_kind=io, pma_amo=none, pma_read=1, pma_write=0, pma_execute=0)
;#page_mapping(lin_name=c_lin, phys_name=c_phys, v=1, r=1, w=1, a=1, d=1, pagesize=['2mb'])

;#random_addr(name=d_lin, type=linear, size=0x1000, and_mask=0xfffffffffffff000)
;#random_addr(name=d_phys, type=physical, size=0x1000, and_mask=0xfffffffffffff000, pmp_size=0x10000, pmp_write=0, pmp_execute=0)
;#page_mapping(lin_name=d_lin, phys_name=d_phys, v=1, r=1, w=1, a=1, d=1, pagesize=['4kb'])

;#random_addr(name=e_lin, type=linear, size=0x40, and_mask=0xffffffffffffffc0)
;#random_addr(name=e_phys, type=physical, size=0x40, and_mask=0xffffffffffffffc0, pma_size=0x1000, pma_kind=main, pma_cacheable=0, pma_amo=none, pmp_size=0x2000, pmp_write=0, pmp_execute=0)
;#page_mapping(lin_name=e_lin, phys_name=e_phys, v=1, r=1, w=1, a=1, d=1, pagesize=['2mb'])

.section .code, "ax"

test_setup:
    ;#test_passed()

test_cleanup:
    ;#test_passed()

# Fail unless [pa, pa + span) lies inside [base, base + size)
.macro IN_REGION pa, span, base, size, fail
    li t0, \pa
    li t1, \base
    sub t0, t0, t1
    li t2, \size
    li t3, \span
    sub t2, t2, t3
    bgtu t0, t2, \fail
.endm

# Fail unless VA and PA agree below the page offset
.macro SAME_OFFSET va, pa, pagebytes, fail
    li t0, \va
    li t1, \pa
    xor t0, t0, t1
    li t2, \pagebytes - 1
    and t0, t0, t2
    bnez t0, \fail
.endm

# The store at \va must fault with a store access fault
.macro STORE_FAULTS va, label, ret, fail
    OS_SETUP_CHECK_EXCP STORE_ACCESS_FAULT, \label, \ret, \va
    li a0, \va
    li a1, 0x1234
\label:
    sd a1, 0(a0)
    j \fail
\ret:
.endm

# A store and load-back at \va ^ \flip (outside the region, same page) succeeds
.macro STORE_OK va, flip, fail
    li a0, \va ^ \flip
    li a1, 0x5a5a5a5a5a5a5a5a
    sd a1, 0(a0)
    ld a2, 0(a0)
    bne a1, a2, \fail
.endm

;#discrete_test(test=test01)
test01:
    IN_REGION a_phys, 0x40, pmp_a_phys_base, 0x40, test01_fail
    li t0, pmp_a_phys_size
    li t1, 0x40
    bne t0, t1, test01_fail
    SAME_OFFSET a_lin, a_phys, 0x1000, test01_fail
    li t0, a_lin
    ld t1, 0(t0)
    STORE_FAULTS a_lin, test01_store, test01_ret, test01_fail
    STORE_OK a_lin, 0x40, test01_fail
    ;#test_passed()
test01_fail:
    ;#test_failed()

;#discrete_test(test=test02)
test02:
    IN_REGION b_phys, 0x40, pmp_b_phys_base, 0x40, test02_fail
    IN_REGION b_phys, 0x40, pma_b_phys_base, 0x1000, test02_fail
    li t0, pma_b_phys_size
    li t1, 0x1000
    bne t0, t1, test02_fail
    SAME_OFFSET b_lin, b_phys, 0x200000, test02_fail
    li t0, b_lin
    ld t1, 0(t0)
    STORE_FAULTS b_lin, test02_store, test02_ret, test02_fail
    STORE_OK b_lin, 0x40, test02_fail
    STORE_OK b_lin, 0x1000, test02_fail
    ;#test_passed()
test02_fail:
    ;#test_failed()

;#discrete_test(test=test03)
test03:
    IN_REGION c_phys, 0x40, pma_c_phys_base, 0x1000, test03_fail
    SAME_OFFSET c_lin, c_phys, 0x200000, test03_fail
    li t0, c_lin
    ld t1, 0(t0)
    STORE_FAULTS c_lin, test03_store, test03_ret, test03_fail
    STORE_OK c_lin, 0x1000, test03_fail
    ;#test_passed()
test03_fail:
    ;#test_failed()

;#discrete_test(test=test04)
test04:
    IN_REGION d_phys, 0x1000, pmp_d_phys_base, 0x10000, test04_fail
    li t0, pmp_d_phys_size
    li t1, 0x10000
    bne t0, t1, test04_fail
    li t0, d_lin
    ld t1, 0(t0)
    STORE_FAULTS d_lin, test04_store, test04_ret, test04_fail
    ;#test_passed()
test04_fail:
    ;#test_failed()

;#discrete_test(test=test05)
test05:
    IN_REGION e_phys, 0x40, pmp_e_phys_base, 0x2000, test05_fail
    IN_REGION e_phys, 0x40, pma_e_phys_base, 0x1000, test05_fail
    SAME_OFFSET e_lin, e_phys, 0x200000, test05_fail
    li t0, e_lin
    ld t1, 0(t0)
    STORE_FAULTS e_lin, test05_store, test05_ret, test05_fail
    STORE_OK e_lin, 0x2000, test05_fail
    ;#test_passed()
test05_fail:
    ;#test_failed()
