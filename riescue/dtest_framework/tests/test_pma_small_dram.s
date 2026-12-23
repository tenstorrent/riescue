# SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC
# SPDX-License-Identifier: Apache-2.0

;#test.name       test_pma_small_dram
;#test.author     ysohail@tenstorrent.com
;#test.arch       rv64
;#test.priv       machine super user any
;#test.env        virtualized bare_metal
;#test.cpus       1
;#test.paging     sv39 sv48 sv57 disable any
;#test.category   arch
;#test.class      pma
;#test.features   not_hooked_up_yet
;#test.tags       pma in_pma
;#test.summary
;#test.summary    A 1 GiB page beside floating pma_* pages on a DRAM window with one
;#test.summary    1 GiB-aligned slot (cpu_config_small_dram.json). A pma_* page placed
;#test.summary    in that slot before the gigapage leaves the gigapage nowhere to go.
;#test.summary

;#random_addr(name=lin_giga, type=linear, size=0x40000000, and_mask=0xffffffffc0000000)
;#random_addr(name=phys_giga, type=physical, size=0x40000000, and_mask=0xffffffffc0000000)
;#page_mapping(lin_name=lin_giga, phys_name=phys_giga, v=1, r=1, w=1, x=0, a=1, d=1, pagesize=['1gb'])

;#random_addr(name=lin_cacheable, type=linear, size=0x1000, and_mask=0xfffffffffffff000)
;#random_addr(name=phys_cacheable, type=physical, size=0x1000, and_mask=0xfffffffffffff000, pma_kind=main, pma_cacheable=1, pma_read=1, pma_write=1)
;#page_mapping(lin_name=lin_cacheable, phys_name=phys_cacheable, v=1, r=1, w=1, x=0, a=1, d=1, pagesize=['4kb'])

;#random_addr(name=lin_noncacheable, type=linear, size=0x1000, and_mask=0xfffffffffffff000)
;#random_addr(name=phys_noncacheable, type=physical, size=0x1000, and_mask=0xfffffffffffff000, pma_kind=main, pma_cacheable=0, pma_read=1, pma_write=1)
;#page_mapping(lin_name=lin_noncacheable, phys_name=phys_noncacheable, v=1, r=1, w=1, x=0, a=1, d=1, pagesize=['4kb'])

;#random_addr(name=lin_io, type=linear, size=0x1000, and_mask=0xfffffffffffff000)
;#random_addr(name=phys_io, type=physical, size=0x1000, and_mask=0xfffffffffffff000, pma_kind=io, pma_read=1, pma_write=1, pma_execute=0, pma_x_combining=0, pma_amo=none)
;#page_mapping(lin_name=lin_io, phys_name=phys_io, v=1, r=1, w=1, x=0, a=1, d=1, pagesize=['4kb'])

;#random_addr(name=lin_readonly, type=linear, size=0x1000, and_mask=0xfffffffffffff000)
;#random_addr(name=phys_readonly, type=physical, size=0x1000, and_mask=0xfffffffffffff000, pma_kind=io, pma_read=1, pma_write=0, pma_execute=0)
;#page_mapping(lin_name=lin_readonly, phys_name=phys_readonly, v=1, r=1, w=0, x=0, a=1, d=1, pagesize=['4kb'])

.section .code, "ax"

test_setup:
    ;#test_passed()

;#discrete_test(test=test01)
test01:
    li t0, 0x5a5a5a5a12345678
    li t1, lin_giga
    li t2, 0x3ffff000
    add t2, t1, t2
    sd t0, 0(t1)
    sd t0, 0(t2)
    ld t3, 0(t1)
    bne t3, t0, test01_fail
    ld t3, 0(t2)
    bne t3, t0, test01_fail
    li t1, lin_cacheable
    sd t0, 8(t1)
    ld t3, 8(t1)
    bne t3, t0, test01_fail
    li t1, lin_noncacheable
    sd t0, 16(t1)
    ld t3, 16(t1)
    bne t3, t0, test01_fail
    li t1, lin_io
    sd t0, 24(t1)
    ld t3, 24(t1)
    bne t3, t0, test01_fail
    li t1, lin_readonly
    ld t3, 0(t1)
    ;#test_passed()

test01_fail:
    ;#test_failed()

test_cleanup:
    ;#test_passed()
