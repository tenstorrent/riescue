# SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC
# SPDX-License-Identifier: Apache-2.0

from typing import NamedTuple, Optional

from riescue.dtest_framework.runtime.assembly_generator import AssemblyGenerator, RuntimeContext

# APLIC register offsets (AIA spec, ch. 4.5)
DOMAINCFG = 0x0000
SOURCECFG = 0x0000  # sourcecfg[i] at 4 * i, i >= 1
MMSIADDRCFG = 0x1BC0
SMSIADDRCFG = 0x1BC8
SETIE = 0x1E00  # setie[k] covers sources 32k..32k+31
SETIENUM = 0x1EDC
TARGET = 0x3000  # target[i] at 0x3000 + 4 * i, i >= 1

# IMSIC indirect register numbers (AIA spec, ch. 3.8)
EIDELIVERY = 0x70
EITHRESHOLD = 0x72
EIP0 = 0x80
EIE0 = 0xC0


class AiaDomain(NamedTuple):
    "One interrupt domain: its APLIC base equate and the IMSIC indirect-access CSRs of the same privilege."

    prefix: str
    aplic_base: str
    iselect: str
    ireg: str


DOMAINS = (
    AiaDomain("m", "MAPLIC_MMR_BASE_ADDR", "miselect", "mireg"),
    AiaDomain("s", "SAPLIC_MMR_BASE_ADDR", "siselect", "sireg"),
)


class Aia(AssemblyGenerator):
    """
    APLIC + IMSIC runtime: MMIO equates, ``__set_*aplic_*`` helpers, and ``aia__init``, which the loader calls.

    ``aia__init`` programs every hart's IMSIC files. The APLIC domains are shared, so hart index 0 programs
    them; the loader's MP barrier keeps every hart out of its tests until that is done.

    :param isr_tables: pointer equate of the ISR table of the trap handler that takes each IMSIC file's external
        interrupts (``m``, ``s``, ``v``); ``isr=`` registrations go in that table.
    """

    init_label = "aia__init"

    def __init__(self, ctx: RuntimeContext, isr_tables: dict[str, str]):
        super().__init__(ctx=ctx)
        self.aia = self.pool.aia
        self.isr_tables = isr_tables
        for intr_num, intr in self.aia.ext_interrupts.items():
            if intr.isr is not None and self._delivery(intr.mode) not in isr_tables:
                raise ValueError(
                    f";#enable_ext_intr_id(intr={intr_num}, mode={intr.mode}) has an isr, but no trap handler takes that interrupt file's interrupts (check the test env and mideleg/hideleg)"
                )

        fm = self.featmgr
        if fm.io_maplic_addr is None or fm.io_saplic_addr is None:
            raise ValueError(";#enable_ext_intr_id needs mmap.io.maplic and mmap.io.saplic in the cpuconfig")
        if fm.io_imsic_mfile_addr is None or fm.io_imsic_mfile_stride is None or fm.io_imsic_sfile_addr is None or fm.io_imsic_sfile_stride is None:
            raise ValueError(";#enable_ext_intr_id needs mmap.io.imsic_mfile and mmap.io.imsic_sfile (address and stride) in the cpuconfig")
        self.imsic_mfile_addr = fm.io_imsic_mfile_addr
        self.imsic_mfile_stride = fm.io_imsic_mfile_stride
        self.imsic_sfile_addr = fm.io_imsic_sfile_addr
        self.imsic_sfile_stride = fm.io_imsic_sfile_stride

        self.register_equate("MAPLIC_MMR_BASE_ADDR", hex(fm.io_maplic_addr))
        self.register_equate("SAPLIC_MMR_BASE_ADDR", hex(fm.io_saplic_addr))
        self.register_equate("IMSIC_MFILE_BASE_ADDR", hex(self.imsic_mfile_addr))
        self.register_equate("IMSIC_MFILE_STRIDE", hex(self.imsic_mfile_stride))
        self.register_equate("IMSIC_SFILE_BASE_ADDR", hex(self.imsic_sfile_addr))
        self.register_equate("IMSIC_SFILE_STRIDE", hex(self.imsic_sfile_stride))

    def generate(self) -> str:
        return "\n".join(['.section .runtime, "ax"', self._init(), self._helpers(), self._isr_addrs()])

    # aia__init
    def _init(self) -> str:
        code = f"""
{self.init_label}:
    mv t5, ra
{self._imsic_hart_init()}
"""
        if self.featmgr.num_cpus == 1:
            code += self._aplic_global_init()
        else:
            code += f"""
    {self.variable_manager.get_variable("hart_index").load(dest_reg="t0")}
    bnez t0, aia__global_done
{self._aplic_global_init()}
aia__global_done:
"""
        code += """
    # Enable interrupts: mstatus.MIE, mie.MEIE | mie.SEIE
    li t0, 8
    csrs mstatus, t0
    li t0, 0xa00
    csrs mie, t0
    mv ra, t5
    ret
"""
        return code

    def _eie_top(self) -> int:
        return EIE0 + ((self.aia.max_irq + 1) >> 4)

    def _imsic_hart_init(self) -> str:
        "Per-hart IMSIC interrupt files: delivery on, threshold 0, IDs enabled, plus any per-interrupt eie overrides."
        code = f"""
    li t0, {EIDELIVERY:#x}
    csrw miselect, t0
    csrw siselect, t0
    li t0, 1
    csrw mireg, t0
    csrw sireg, t0
    li t0, {EITHRESHOLD:#x}
    csrw miselect, t0
    csrw siselect, t0
    csrw mireg, zero
    csrw sireg, zero
    li t0, {EIE0:#x}
    li t1, -1
    li t2, {self._eie_top():#x}
aia__enable_all_ids:
    csrw miselect, t0
    csrw mireg, t1
    csrw siselect, t0
    csrw sireg, t1
    addi t0, t0, 2
    bne t0, t2, aia__enable_all_ids
"""
        if self.aia.guest_imsic:
            # vsiselect/vsireg act on the VGEIN-selected file. Guest file 1 takes VSEI, file 2 takes SGEI;
            # EnableInterrupts later picks VGEIN / hgeie per scenario.
            for vgein in (1, 2):
                code += f"""
    li t0, (0x3f << 12)
    csrc hstatus, t0
    li t0, ({vgein} << 12)
    csrs hstatus, t0
    li t0, {EIDELIVERY:#x}
    csrw vsiselect, t0
    li t0, 1
    csrw vsireg, t0
    li t0, {EITHRESHOLD:#x}
    csrw vsiselect, t0
    csrw vsireg, zero
    li t0, {EIE0:#x}
    li t1, -1
    li t2, {self._eie_top():#x}
aia__enable_all_guest_ids_f{vgein}:
    csrw vsiselect, t0
    csrw vsireg, t1
    addi t0, t0, 2
    bne t0, t2, aia__enable_all_guest_ids_f{vgein}
"""
        for intr_num, intr in self.aia.ext_interrupts.items():
            if intr.state is not None:
                eiid = intr_num if intr.eiid is None else intr.eiid
                code += f"""
    li a0, {eiid}
    li a1, {intr.state}
    jal __set_{self._domain(intr.mode)}aplic_eie
"""
        return code

    @staticmethod
    def _delivery(mode: Optional[str]) -> str:
        "Interrupt file the MSI lands in: m, s, or v (S-APLIC with guest-index routing)"
        return "m" if mode is None else mode

    @classmethod
    def _domain(cls, mode: Optional[str]) -> str:
        "APLIC domain that owns the source"
        return "s" if cls._delivery(mode) == "v" else cls._delivery(mode)

    def msiaddrcfg(self) -> tuple[int, int, int, int]:
        "(mmsiaddrcfg, mmsiaddrcfgh, smsiaddrcfg, smsiaddrcfgh) for the configured IMSIC layout"
        lhxw = max(self.featmgr.get_hart_ids()).bit_length()
        m_ppn, m_lhxs = self._ppn_lhxs("imsic_mfile", self.imsic_mfile_addr, self.imsic_mfile_stride)
        s_ppn, s_lhxs = self._ppn_lhxs("imsic_sfile", self.imsic_sfile_addr, self.imsic_sfile_stride)
        return (
            m_ppn & 0xFFFF_FFFF,
            (m_lhxs << 20) | (lhxw << 12) | (m_ppn >> 32),
            s_ppn & 0xFFFF_FFFF,
            (s_lhxs << 20) | (s_ppn >> 32),
        )

    @staticmethod
    def _ppn_lhxs(name: str, addr: int, stride: int) -> tuple[int, int]:
        if stride < 0x1000 or stride & (stride - 1):
            raise ValueError(f"{name} stride {stride:#x} must be a power of two >= 0x1000")
        if addr & 0xFFF:
            raise ValueError(f"{name} address {addr:#x} must be 4KiB aligned")
        return addr >> 12, stride.bit_length() - 13

    def _aplic_global_init(self) -> str:
        """
        Shared APLIC state: MSI address config, both domains in MSI mode, and every M-domain source edge1, enabled
        and routed to hart 0 with EIID = source. Then each ;#enable_ext_intr_id source: ``mode=s``/``v`` sources are
        delegated to the S domain (which only sees delegated sources) and configured there.
        """
        mcfg, mcfgh, scfg, scfgh = self.msiaddrcfg()
        n_sources = self.aia.max_irq + 1
        code = f"""
    li t0, MAPLIC_MMR_BASE_ADDR + {MMSIADDRCFG:#x}
    li t1, {mcfg:#x}
    sw t1, 0(t0)
    li t1, {mcfgh:#x}
    sw t1, 4(t0)
    li t1, {scfg:#x}
    sw t1, 8(t0)
    li t1, {scfgh:#x}
    sw t1, 12(t0)

    # domaincfg: IE = 1, DM = 1 (MSI)
    li t1, 0x80000104
    li t0, MAPLIC_MMR_BASE_ADDR + {DOMAINCFG:#x}
    sw t1, 0(t0)
    li t0, SAPLIC_MMR_BASE_ADDR + {DOMAINCFG:#x}
    sw t1, 0(t0)

    # sourcecfg[1..{self.aia.max_irq}] = edge1, target = hart 0 / EIID = source
    li t1, 1
    li t2, MAPLIC_MMR_BASE_ADDR + {SOURCECFG + 4:#x}
    li t3, MAPLIC_MMR_BASE_ADDR + {TARGET + 4:#x}
    li t0, {n_sources}
    li t4, 0x4
aia__route_sources:
    sw t4, 0(t2)
    sw t1, 0(t3)
    addi t2, t2, 4
    addi t3, t3, 4
    addi t1, t1, 1
    bne t1, t0, aia__route_sources

    # setie: enable every source (bit 0 of setie[0] is read-only)
    li t1, -1
    li t2, MAPLIC_MMR_BASE_ADDR + {SETIE:#x}
    li t0, MAPLIC_MMR_BASE_ADDR + {SETIE + 4 * ((n_sources + 31) // 32):#x}
aia__enable_sources:
    sw t1, 0(t2)
    addi t2, t2, 4
    bne t2, t0, aia__enable_sources
"""
        for intr_num, intr in self.aia.ext_interrupts.items():
            d = self._domain(intr.mode)
            eiid = intr_num if intr.eiid is None else intr.eiid
            if intr.isr is not None:
                code += f"""
    li a0, {eiid}
    ld a1, {self._isr_addr_label(intr_num)}
    jal __set_{self._delivery(intr.mode)}aplic_isr
"""
            if d == "s":
                code += self._call("__set_maplic_sourcecfg_childindex", intr_num, 0)
                code += self._call("__set_saplic_sourcecfg_sm", intr_num, 0x4 if intr.source_mode is None else intr.source_mode)
                code += self._call("__set_saplic_target_hartindex", intr_num, 0 if intr.hart is None else intr.hart)
                code += self._call("__set_saplic_target_eiid", intr_num, eiid)
                if intr.mode == "v":
                    code += self._call("__set_saplic_target_guestindex", intr_num, 1)
            else:
                if intr.source_mode is not None:
                    code += self._call("__set_maplic_sourcecfg_sm", intr_num, intr.source_mode)
                if intr.hart is not None:
                    code += self._call("__set_maplic_target_hartindex", intr_num, intr.hart)
                code += self._call("__set_maplic_target_eiid", intr_num, eiid)
            code += self._call(f"__set_{d}aplic_setienum", intr_num)
        return code

    @staticmethod
    def _call(fn: str, a0: int, a1: Optional[int] = None) -> str:
        code = f"\n    li a0, {a0}"
        if a1 is not None:
            code += f"\n    li a1, {a1}"
        return code + f"\n    jal {fn}\n"

    @staticmethod
    def _isr_addr_label(intr_num: int) -> str:
        return f"aia__isr_addr_{intr_num}"

    def _isr_addrs(self) -> str:
        "ISR addresses as absolute .dwords: test code can be more than 2GiB from .runtime, out of an la's reach."
        code = "\n.balign 8\n"
        for intr_num, intr in self.aia.ext_interrupts.items():
            if intr.isr is not None:
                code += f"{self._isr_addr_label(intr_num)}:\n    .dword {intr.isr}\n"
        return code

    # __set_* helpers
    def _helpers(self) -> str:
        code = ""
        for d in DOMAINS:
            code += self._imsic_helpers(d) + self._aplic_helpers(d)
        for delivery, table_ptr in self.isr_tables.items():
            code += self._fn(
                f"__set_{delivery}aplic_isr",
                f"(eiid, isr): install isr in the table {table_ptr} points to",
                # Reached through the .os_data pointer the trap handler registers, as its dispatcher does.
                f"""
    li t0, {table_ptr}_pa
    ld t0, 0(t0)
    sh3add a0, a0, t0
    sd a1, 0(a0)""",
            )
        if "m" in self.isr_tables:
            code += "\n.globl __set_aplic_isr\n.set __set_aplic_isr, __set_maplic_isr\n"
        return code

    @staticmethod
    def _fn(name: str, doc: str, body: str) -> str:
        return f"""
# {name}{doc}
.globl {name}
{name}:{body}
    ret
"""

    def _imsic_helpers(self, d: AiaDomain) -> str:
        p = f"__set_{d.prefix}aplic"
        code = ""
        for reg, fn in ((EIDELIVERY, "eidelivery"), (EITHRESHOLD, "eithreshold")):
            code += self._fn(
                f"{p}_{fn}",
                "(val)",
                f"""
    li t0, {reg:#x}
    csrw {d.iselect}, t0
    csrw {d.ireg}, a0""",
            )
        for base, fn in ((EIE0, "eie"), (EIP0, "eip")):
            # The bit for id lives in register base + id / 32 (RV32) or base + 2 * (id / 64) (RV64);
            # sll/bset only use the low log2(XLEN) bits of a0, which is exactly the bit position.
            code += self._fn(
                f"{p}_{fn}",
                "(id, val): set the id's bit to val (0 or 1)",
                f"""
    .if XLEN == 64
    srli t0, a0, 6
    slli t0, t0, 1
    .else
    srli t0, a0, 5
    .endif
    addi t0, t0, {base:#x}
    csrw {d.iselect}, t0
    csrr t1, {d.ireg}
    bset t0, x0, a0
    andn t1, t1, t0
    sll a1, a1, a0
    or t1, t1, a1
    csrw {d.ireg}, t1""",
            )
        return code

    def _aplic_helpers(self, d: AiaDomain) -> str:
        p = f"__set_{d.prefix}aplic"
        code = ""
        for bit, fn in ((8, "ie"), (2, "dm")):
            code += self._fn(
                f"{p}_domaincfg_{fn}",
                "(val)",
                f"""
    li t0, {d.aplic_base} + {DOMAINCFG:#x}
    lw t1, 0(t0)
    bclri t1, t1, {bit}
    slli a0, a0, {bit}
    or t1, t1, a0
    sw t1, 0(t0)""",
            )
        code += self._fn(
            f"{p}_sourcecfg_sm",
            "(source, val)",
            f"""
    li t0, {d.aplic_base} + {SOURCECFG:#x}
    sh2add t0, a0, t0
    sw a1, 0(t0)""",
        )
        code += self._fn(
            f"{p}_setienum",
            "(source)",
            f"""
    li t0, {d.aplic_base} + {SETIENUM:#x}
    sw a0, 0(t0)""",
        )
        code += self._fn(
            f"{p}_sourcecfg_childindex",
            "(source, child): delegate source to child domain",
            f"""
    li t0, {d.aplic_base} + {SOURCECFG:#x}
    sh2add t0, a0, t0
    bseti a1, a1, 10
    sw a1, 0(t0)""",
        )
        # target[i] fields: hart index [31:18], guest index [17:12], EIID [10:0]; priority [7:0] in direct mode.
        for fn, mask, shift in (
            ("hartindex", 0x0003_FFFF, 18),
            ("guestindex", 0xFFFC_0FFF, 12),
            ("eiid", 0xFFFF_F800, 0),
            ("intpri", 0xFFFF_FF00, 0),
        ):
            code += self._fn(
                f"{p}_target_{fn}",
                "(source, val)",
                f"""
    li t0, {d.aplic_base} + {TARGET:#x}
    sh2add a0, a0, t0
    lw t0, 0(a0)
    li t1, {mask:#x}
    and t0, t0, t1
    slli a1, a1, {shift}
    or t0, t0, a1
    sw t0, 0(a0)""",
            )
        return code
