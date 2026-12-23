;#test.name       test_aplic_source_vs.s
;#test.author     ysohail@tenstorrent.com
;#test.arch       rv64
;#test.priv       super
;#test.env        virtualized
;#test.cpus       1
;#test.paging     disable
;#test.category   arch
;#test.class      custom
;#test.features   interrupt generation
;#test.tags
;#test.summary
;#test.summary    VS-level APLIC source: source 6 delegated to the S domain and routed with guest index 1, setipnum
;#test.summary    there -> MSI EIID 45 -> guest file 1 -> VSEI, taken in VS as SEI -> ISR registered with mode=v

;#set_aplic_attr(max_aplic_irq=63)
;#enable_ext_intr_id(intr=6, isr=source_vs_isr, eiid=45, source_mode=edge1, hart=0, state=enabled, mode=v)

.section .code, "ax"

test_setup:
    ;#test_passed()

;#discrete_test(test=test01)
test01:
    li t0, isr_count
    sw zero, 0(t0)
    # hstatus.VGEIN = 1 so guest file 1 drives VSEIP, and hie.VSEIE
    li t2, (0x3f << 12)
;#csr_rw(hstatus, clear, false, true)
    li t2, (1 << 12)
;#csr_rw(hstatus, set, false, true)
    li t2, (1 << 10)
;#csr_rw(hie, set, false, true)
    csrsi sstatus, 0x2                     # vsstatus.SIE: take VSEI while running in VS

    li t0, SAPLIC_MMR_BASE_ADDR + 0x1cdc   # setipnum
    li t1, 6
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
    csrci sstatus, 0x2
    li t0, 1
    bne t1, t0, isr_count_wrong
    ;#test_passed()
isr_count_wrong:
    ;#test_failed()

test_cleanup:
    ;#test_passed()

source_vs_isr:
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
