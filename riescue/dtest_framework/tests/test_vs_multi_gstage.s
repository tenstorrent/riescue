;#test.name       test_vs_multi_gstage
;#test.author     ysohail@tenstorrent.com
;#test.arch       rv64
;#test.priv       super user
;#test.env        virtualized
;#test.cpus       1
;#test.paging     any
;#test.paging_g   any
;#test.category   arch
;#test.class      paging
;#test.tags       hypervisor gstage page_map
;#test.summary
;#test.summary    A user G map (g1) and a VS map bound to it (vs1) next to the default
;#test.summary    map_os -> map_hyp pair. Pages are mapped into map_os, vs1, or both;
;#test.summary    the test runs on map_os and checks data through its VAs.
;#test.summary
;#test.summary    test01: load/store pages shared with vs1 and private to map_os
;#test.summary

;#page_map(name=g1, stage=g, mode=testmode)
;#page_map(name=vs1, gstage=g1)

;#random_addr(name=lin_both,  type=linear,   size=0x1000, and_mask=0xfffffffffffff000)
;#random_addr(name=phys_both, type=physical, size=0x1000, and_mask=0xfffffffffffff000)
;#page_mapping(lin_name=lin_both, phys_name=phys_both, v=1, r=1, w=1, a=1, d=1, pagesize=['4kb'], page_maps=['map_os', 'vs1'])

;#random_addr(name=lin_vs1,  type=linear,   size=0x1000, and_mask=0xfffffffffffff000)
;#page_mapping(lin_name=lin_vs1, phys_name=&random, v=1, r=1, w=1, a=1, d=1, pagesize=['4kb', '2mb'], page_maps=['vs1'])

;#random_addr(name=lin_os,  type=linear,   size=0x1000, and_mask=0xfffffffffffff000)
;#page_mapping(lin_name=lin_os, phys_name=&random, v=1, r=1, w=1, a=1, d=1, pagesize=['4kb'])

.section .code, "ax"

test_setup:
    ;#test_passed()

;#discrete_test(test=test01)
test01:
    li t1, lin_both
    ld t2, 0(t1)
    li t3, 0xc001c0de
    bne t2, t3, test01_fail

    li t1, lin_vs1
    ld t2, 0(t1)
    li t3, 0xc001daad
    bne t2, t3, test01_fail

    li t1, lin_os
    li t3, 0x5eed5eed
    sd t3, 0(t1)
    ld t2, 0(t1)
    bne t2, t3, test01_fail

    ;#test_passed()

test01_fail:
    ;#test_failed()

test_cleanup:
    ;#test_passed()

.section .data

;#init_memory @lin_both
    .dword 0xc001c0de

;#init_memory @lin_vs1
    .dword 0xc001daad
