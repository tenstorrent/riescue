;#test.name       test_aplic_mp.s
;#test.author     ysohail@tenstorrent.com
;#test.arch       rv64
;#test.priv       machine
;#test.env        bare_metal
;#test.cpus       2
;#test.paging     disable
;#test.category   arch
;#test.class      custom
;#test.features   interrupt generation
;#test.tags
;#test.summary
;#test.summary    Two harts: hart 0 programs the shared APLIC, both program their own IMSIC. Source 4 targets
;#test.summary    hart 0 and source 5 targets hart 1; each hart raises its own source and waits for the ISR to run
;#test.summary    on itself.

;#set_aplic_attr(max_aplic_irq=63)
;#enable_ext_intr_id(intr=4, isr=mp_isr, eiid=61, source_mode=edge1, hart=0, state=enabled)
;#enable_ext_intr_id(intr=5, isr=mp_isr, eiid=62, source_mode=edge1, hart=1, state=enabled)

.section .code, "ax"

test_setup:
    ;#test_passed()

;#discrete_test(test=test01)
test01:
    csrr s1, mhartid
    li s2, isr_count
    sh3add s2, s1, s2
    sd zero, 0(s2)

    li t0, MAPLIC_MMR_BASE_ADDR + 0x1cdc   # setipnum
    addi t1, s1, 4
    sw t1, 0(t0)

    li t2, 0x200
wait_isr:
    ld t1, 0(s2)
    bnez t1, got_isr
    addi t2, t2, -1
    bnez t2, wait_isr
    ;#test_failed()

got_isr:
    li t0, 1
    bne t1, t0, isr_count_wrong
    ;#test_passed()
isr_count_wrong:
    ;#test_failed()

test_cleanup:
    ;#test_passed()

# Counts the interrupt for whichever hart it runs on
mp_isr:
    csrr t0, mhartid
    li t1, isr_count
    sh3add t1, t0, t1
    ld t0, 0(t1)
    addi t0, t0, 1
    sd t0, 0(t1)
    ret

.section .data

# page holding the ISR counter(s); test code and ISRs reach it with li, never a PC-relative la
;#random_addr(name=isr_count, type=linear, size=0x1000, and_mask=0xfffffffffffff000)
;#random_addr(name=isr_count_phys, type=physical, size=0x1000, and_mask=0xfffffffffffff000)
;#page_mapping(lin_name=isr_count, phys_name=isr_count_phys, v=1, u=1, x=0, r=1, w=1, a=1, d=1, pagesize=['4kb'])

;#init_memory @isr_count
    .dword 0
    .dword 0
