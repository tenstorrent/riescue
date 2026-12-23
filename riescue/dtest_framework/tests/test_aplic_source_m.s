;#test.name       test_aplic_source_m.s
;#test.author     ysohail@tenstorrent.com
;#test.arch       rv64
;#test.priv       machine
;#test.env        bare_metal
;#test.cpus       1
;#test.paging     disable
;#test.category   arch
;#test.class      custom
;#test.features   interrupt generation
;#test.tags
;#test.summary
;#test.summary    M-level APLIC source: setipnum on source 2 -> MSI EIID 40 -> M IMSIC -> MEI -> registered ISR

;#set_aplic_attr(max_aplic_irq=63)
;#enable_ext_intr_id(intr=2, isr=source_m_isr, eiid=40, source_mode=edge1, hart=0, state=enabled)

.section .code, "ax"

test_setup:
    ;#test_passed()

;#discrete_test(test=test01)
test01:
    li t0, isr_count
    sw zero, 0(t0)

    li t0, MAPLIC_MMR_BASE_ADDR + 0x1cdc   # setipnum
    li t1, 2
    sw t1, 0(t0)

    li t2, 0x100
wait_isr:
    li t0, isr_count
    lw t1, 0(t0)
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

source_m_isr:
    li t0, isr_count
    lw t1, 0(t0)
    addi t1, t1, 1
    sw t1, 0(t0)
    ret

.section .data

# page holding the ISR counter(s); test code and ISRs reach it with li, never a PC-relative la
;#random_addr(name=isr_count, type=linear, size=0x1000, and_mask=0xfffffffffffff000)
;#random_addr(name=isr_count_phys, type=physical, size=0x1000, and_mask=0xfffffffffffff000)
;#page_mapping(lin_name=isr_count, phys_name=isr_count_phys, v=1, u=1, x=0, r=1, w=1, a=1, d=1, pagesize=['4kb'])

;#init_memory @isr_count
    .word 0
