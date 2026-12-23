# SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC
# SPDX-License-Identifier: Apache-2.0

;#test.name       explicit_placement_io
;#test.author     njoaquin@tenstorrent.com
;#test.arch       rv64
;#test.priv       super user
;#test.env        bare_metal
;#test.cpus       1
;#test.paging     sv39 sv48 sv57
;#test.category   arch
;#test.class      memory
;#test.features   not_hooked_up_yet
;#test.tags       explicit_placement io
;#test.summary
;#test.summary    Pages placed in a test_access=false IO range marked allow_explicit_placement (cpu_config_explicit_placement_io.json).
;#test.summary
;#test.summary    test01: store/load through a page placed by range name
;#test.summary    test02: store/load through a page placed by tag

;#random_addr(name=lin_by_name, type=linear, size=0x1000, and_mask=0xfffffffffffff000)
;#random_addr(name=phys_by_name, type=physical, custom_region=mmio_dev, size=0x1000, and_mask=0xfffffffffffff000)
;#page_mapping(lin_name=lin_by_name, phys_name=phys_by_name, v=1, r=1, w=1, a=1, d=1, pagesize=['4kb'])

;#random_addr(name=lin_by_tag, type=linear, size=0x1000, and_mask=0xfffffffffffff000)
;#random_addr(name=phys_by_tag, type=physical, custom_region=dev, size=0x1000, and_mask=0xfffffffffffff000)
;#page_mapping(lin_name=lin_by_tag, phys_name=phys_by_tag, v=1, r=1, w=1, a=1, d=1, pagesize=['4kb'])

.section .code, "ax"

test_setup:
    ;#test_passed()

;#discrete_test(test=test01)
test01:
    li t0, phys_by_name
    li t1, 0x60000000
    bltu t0, t1, fail01
    li t1, 0x60010000
    bgeu t0, t1, fail01
    li t0, lin_by_name
    li t1, 0x5a5a5a5a
    sd t1, 0(t0)
    ld t2, 0(t0)
    bne t1, t2, fail01
    ;#test_passed()
fail01:
    ;#test_failed()

;#discrete_test(test=test02)
test02:
    li t0, phys_by_tag
    li t1, 0x60000000
    bltu t0, t1, fail02
    li t1, 0x60010000
    bgeu t0, t1, fail02
    li t0, lin_by_tag
    li t1, 0xa5a5a5a5
    sd t1, 8(t0)
    ld t2, 8(t0)
    bne t1, t2, fail02
    ;#test_passed()
fail02:
    ;#test_failed()

test_cleanup:
    ;#test_passed()
