# SPDX-FileCopyrightText: © 2025 Tenstorrent AI ULC
# SPDX-License-Identifier: Apache-2.0

# pyright: strict
import logging
from pathlib import Path
from typing import Any, Optional

import riescue.lib.enums as RV
from riescue.lib.counters import Counters
from riescue.dtest_framework.lib.pma import PmaInfo, PmaRegion
from riescue.dtest_framework.lib.pma.entries import EntryKind, Fixed, Overlap, PmaEntries, PmaEntry, Rank, SlotState
from riescue.dtest_framework.lib.pmp import PmpRegion
from riescue.dtest_framework.lib.routines import Routines
from riescue.dtest_framework.runtime.assembly_generator import AssemblyGenerator
from riescue.dtest_framework.runtime.aia import Aia
from riescue.dtest_framework.page_maps import ASID_BITS, VMID_BITS, PageMapInfo, atp_value

log = logging.getLogger(__name__)


def free_pma_entries(entries: PmaEntries) -> list[int]:
    """The entries a region may be given, best priority first. A settable fixed slice is not one: it belongs to its addresses."""
    free = [index for indices, slot in entries.slots.items() if slot.state is SlotState.RW and not isinstance(slot.shapes[0], Fixed) for index in indices]
    return sorted(free, reverse=entries.rank is Rank.HIGHEST_INDEX)


def decoy_pma_budget(entries: PmaEntries, essential_regions: int) -> int:
    """How many randomized decoy PMA entries fit after everything else must be programmed.

    Shared between :meth:`Loader.setup_pma`'s truncation and the generator's pre-RieMap projection
    (``Generator._truncate_decoys``) so both agree on how many decoys will actually be
    programmed: the generator must truncate the decoy exclusion list *before* RieMap allocates, or a
    decoy that is later truncated away would still have vetoed page-table placements for no reason.
    """
    return max(len(free_pma_entries(entries)) - essential_regions, 0)


class Loader(AssemblyGenerator):
    """
    Genereates Loader assembly code for initializing the test runtime environment.

    Assumes booting at _start address in machine mode.
    Initializes registers (int, fp, vector if supported) and CSRs
    Sets up test runtime environment (paging, interrupts, etc.)

    .. note::
        This sets initial mtvec to loader panic (fast fail during loader)

        If virtualized test, will set vstvec to trap handler.

        If delegating exceptions to supervisor, will set stvec to trap handler.
        Otherwise, mtvec gets trap handler.

    Jumps to runtime privilege mode (``handler_priv``), and hands control to scheduler when finished.
    Point ``tp`` to Hart Context before handing control to scheduler.

    Interface:

    - ``_start``: entry point, required for linker. Initialize GPRs
    - ``loader__initialize_runtime``: Initialize runtime environment, setup CSRs
    - ``loader__done``: Routine used to jump to scheduler. Includes any post-loader hooks
    - ``loader__panic``: Routine used to jump to ``eot__failed``. Assumes in M mode and jumps directly to ``eot__failed`` sequence.
    """

    MAX_LOADER_BARRIER_TRIES = 50000

    def __init__(self, aia: Optional[Aia] = None, **kwargs: Any):
        super().__init__(**kwargs)
        self.aia = aia
        self.paging_mode = self.featmgr.paging_mode
        self.counters = Counters(rng=self.rng)

        self.scheduler_start_label = self.scheduler_init_label  #: Scheduler start label. This is where the loader jumps to when finished.

        if self.featmgr.bringup_pagetables:
            # If bringup_pagetables is enabled, skip scheduler
            self.scheduler_start_label = list(self.pool.discrete_tests.keys())[0]

        # registere loader variables
        self.zero_data = self.variable_manager.register_shared_variable("zero_data", 0x0)

    def generate(self) -> str:
        """
        Generate loader code. If linux/wysiwyg mode is enabled, use the appropriate loader.
        Otherwise, use the generic loader with loader interface.


        .. note:: Loader Hooks

            PRE_LOADER is after GPR initialization and panic address is loaded.
            POST_LOADER is before jumping to scheduler.

            Hooks should return control back to loader code after they are done.
            Writes to CSRs in PRE_LOADER may be overwritten by loader code. USe featmgr.init_csr or --init_csr instead
            POST_LOADER code will be in the handler privilege mode.
        """

        if self.featmgr.linux_mode:
            return self.linux_loader()
        elif self.featmgr.wysiwyg:
            return self.wysiwyg_loader()

        smrnmi_init = self.setup_smrnmi() if self.featmgr.is_feature_enabled("smrnmi") else ""

        code = f"""
.section .runtime, "ax"
.globl _start
.option norvc

_start:
    {self.init_int_registers()}
    {self.set_initial_panic()}

loader__initialize_runtime:
    RVMODEL_BOOT
    {smrnmi_init}
    {self.featmgr.call_hook(RV.HookPoint.PRE_LOADER)}
    {self.initialize_runtime()}

loader__done:
    {self.featmgr.call_hook(RV.HookPoint.POST_LOADER)}
    {self.sync_harts()}
    j {self.scheduler_start_label}

loader__panic:
    j eot__failed

"""
        return code

    def sync_harts(self) -> str:
        "With MP, every hart waits here until all have finished the loader, so shared setup (e.g. hart 0's APLIC programming) is done before any test runs."
        if not self.mp_active or self.featmgr.num_cpus == 1:
            return ""
        return Routines.place_barrier(
            name="loader__sync",
            lock_addr_reg="a0",
            arrive_counter_addr_reg="a1",
            depart_counter_addr_reg="a2",
            flag_addr_reg="a3",
            swap_val_reg="t0",
            work_reg_1="t1",
            work_reg_2="t2",
            num_cpus=self.featmgr.num_cpus,
            end_test_label="os_end_test_addr_pa",
            max_tries=self.MAX_LOADER_BARRIER_TRIES,
            use_zawrs=self.featmgr.is_feature_enabled("zawrs"),
            bare=True,
        )

    # Loader code
    def linux_loader(self) -> str:
        "Returns the loader used for linux mode"
        return f"""
.section .runtime, "ax"
.global _start
_start:
call main
li a7, 93 # SYS_exit
li a0, 0  # exit code

main:
    {self.hart_context_loader()}
    call {self.scheduler_init_label}
    ret
"""

    def wysiwyg_loader(self) -> str:
        """
        Returns the loader used for `What You See Is What You Get` (wysiwyg) mode.

        Since wysiwyg mode doesn't have a scheduler, the loader just initializes the GPRs
        and any init_csr_code and continues to test.
        """
        # Even in wysiwyg mode we must exit the reset-state NMI-handler context when
        # the whisper config models Smrnmi, otherwise the first regular trap routes
        # through the NMI vector (PC=0).
        smrnmi_init = ""
        if self.featmgr.is_feature_enabled("smrnmi"):
            smrnmi_init = self.setup_smrnmi()
        # --big_endian assembles data big-endian, so the hart must load and store it that way too
        big_endian_init = self.enable_big_endian() if self.featmgr.big_endian else ""

        code = f"""
.section .code, "ax"
.globl _start
.option norvc

_start:
    {self.init_int_registers()}

loader__initialize_runtime:
    {smrnmi_init}
    {big_endian_init}
    {self.init_csr_code()}

loader__done:

"""
        return code

    def initialize_runtime(self) -> str:
        """
        Generate code to initialize runtime environment, setup CSRs

        """
        code = ""

        if self.featmgr.big_endian:
            code += self.enable_big_endian()
        if self.featmgr.csr_init or self.featmgr.csr_init_mask:
            code += self.init_csr_code()

        if self.featmgr.counter_event_path is not None:
            code += self.enable_counters(event_path=self.featmgr.counter_event_path)

        code += self.set_misa_bits()
        code += self.set_mstatus()

        if self.featmgr.feature.is_supported("f") or self.featmgr.feature.is_supported("d"):
            code += self.init_fp_registers()
        if self.featmgr.feature.is_supported("v"):
            code += self.init_vector_registers()
        code += self.clear_misa_bits()
        code += self.validate_hartid()
        code += self.hart_context_loader()

        pma_pmp_init = ""
        if self.featmgr.needs_pma:
            pma_pmp_init += self.setup_pma()
        if self.featmgr.setup_pmp:
            pma_pmp_init += self.setup_pmp()
        if pma_pmp_init:
            pma_pmp_init += self.pma_pmp_fences()
        code += pma_pmp_init
        if self.featmgr.secure_mode:
            code += self.setup_secure_mode()
        if self.featmgr.selfcheck:
            code += """
            jal selfcheck__decide_save_or_check
            """
        if self.featmgr.log_test_execution:
            code += """
            jal test_execution_log_init
            """

        # Setup stateen CSRs
        code += self.setup_stateen()

        # Handle menvcfg
        if self.test_priv != RV.RiscvPrivileges.MACHINE:
            code += self.setup_menvcfg()

        if self.featmgr.is_feature_enabled("s"):
            code += self.setup_trap_delegation()
        code += self.setup_tvec()
        if self.aia is not None:
            code += f"\n    jal {self.aia.init_label}\n"
        if self.featmgr.env == RV.RiscvTestEnv.TEST_ENV_VIRTUALIZED:
            code += self.setup_hypervisor()
        code += self.featmgr.call_hook(RV.HookPoint.M_LOADER)

        # Handle senvcfg
        if self.featmgr.is_feature_enabled("s") and self.featmgr.senvcfg != 0:
            code += f"""
                load__setup_senvcfg:
                    li t0, {self.featmgr.senvcfg}
                    csrw senvcfg, t0

                    """

        # Enable paging, must be in M / S to enable paging
        if self.paging_mode != RV.RiscvPagingModes.DISABLE or self.pool.hs_map() is not None:
            code += self.enable_paging()

        code += "RVMODEL_IO_INIT(t0, t1, t2)\n"

        return code

    # env setup code
    def enable_big_endian(self) -> str:
        "Generate code to enable big-endian mode"
        mstatus_big_endian_set = "0x0000003000000040"
        return f"""
            set_mstatus_bigendian:
                # set mstatus.MBE == 1, mstatus.SBE==1, mstatus.UBE == 1 to automatically switch to big-endian mode
                li t0, {mstatus_big_endian_set}
                csrrs t0, mstatus, t0
            """

    def enable_counters(self, event_path: Path) -> str:
        """Assume you are in machine mode.

        Steps:

        - generate event ID
        - assign event ID to mhpmevent, zero mhpmcounter
        - enable counters

        These are all handled within counters package of dtest lib.
        """
        code = ""
        code += "\n        counter_enable:\n"
        code += self.counters.init_regs(event_path=event_path)
        return code

    def set_misa_bits(self):
        "Generate code to set MISA bits. Adds MISA bits based on enabled features"
        return f"""
loader__set_misa_bits:
    li t0, 0x{self.featmgr.get_misa_bits():x} # OR in new MISA bits with existing value
    csrrs t0, misa, t0
            """

    def clear_misa_bits(self) -> str:
        """Clear disabled base-extension bits after architectural register initialization.

        FP and vector initialization is based on hardware support rather than test enablement.
        Clearing their misa bits before that initialization makes those instructions trap.
        """
        # csrrs can only set bits, so a base extension marked disabled in cpuconfig still reads as
        # present whenever the reset misa has its bit set. Clear those explicitly; emitted only when
        # there is something to clear so configs that disable nothing keep byte-identical output.
        clear_bits = self.featmgr.get_misa_clear_bits()
        if not clear_bits:
            return ""
        return f"""
loader__clear_misa_bits:
    li t0, 0x{clear_bits:x} # clear MISA bits for base extensions disabled in cpuconfig
    csrrc t0, misa, t0
            """

    def set_mstatus(self) -> str:
        """
        Generate code to set mstatus.
        Sets mstatus.SUM=1, so we can access user pages from supervisor
        Conditionally sets mstatus.FS and mstatus.VS to 01 and 01, so we can access user pages from supervisor
        """
        code = "\n# Set mstatus.SUM=1, enables accessing user pages from supervisor"
        mstatus_value = 1 << 18  # Set mstatus.SUM, so we can access user pages from supervisor

        if self.featmgr.feature.is_supported("f") or self.featmgr.feature.is_supported("d"):
            mstatus_value |= (0b01) << 13  # Set mstatus.FS = 01
            code += "\n# Set mstatus.FS = 01"
        if self.featmgr.feature.is_supported("v"):
            mstatus_value |= (0b01) << 9  # Set mstatus.VS = 11
            code += "\n# Set mstatus.VS = 01"

        if self.featmgr.interrupts_enabled:
            mstatus_value |= 1 << 3  # Enable interrupts
            code += "\n# Interrupts enabled"
            mstatus_value |= 1 << 1  # Enable supervisor
            code += "\n# Supervisor interrupts enabled"

        code += f"""
loader__set_mstatus:
    li t0, 0x{mstatus_value:x}
    csrrs t0, mstatus, t0
"""
        return code

    def setup_secure_mode(self) -> str:
        """
        Generate code to setup secure mode.

        .. note::

            Uses custom CSR, matp. Writes ``featmgr.swid_init`` to matp.SWID (``--swid_init``).
            SWID only tags TLB entries; PA[55] (secure) accesses are gated by PMP, not SWID.
        """
        swid = self.featmgr.swid_init.value
        code = f"""
        loader__setup_secure_mode:
            .equ matp_csr, 0x7c7
            # Set initial MATP.SWID={swid}
            li t0, {swid}
            csrw 0x7c7, t0
            """
        return code

    def _satp_map(self) -> PageMapInfo:
        """The map satp walks: the HS mirror when virtualized with the G-stage on, else the runtime map."""
        return self.pool.hs_map() or self.pool.runtime_map()

    def enable_paging(self) -> str:
        enable_paging_code = ""
        satp_map = self._satp_map()
        os_sptbr = satp_map.sptbr

        asid_val = self.rng.random_in_range(0, 2**9)
        satp_val = atp_value(os_sptbr, satp_map.paging_mode, asid_val, ASID_BITS)

        enable_paging_code += f"""
        loader__enable_paging:
            # Enable paging by writing CSR SATP.MODE = {RV.RiscvPagingModes.enum_to_str(satp_map.paging_mode)} (1)
            ;{satp_map.name}_sptbr = 0x{os_sptbr:x}
            li x1, 0x{satp_val:x}
            csrw satp, x1
            sfence.vma x0, x0"""

        # MPRV is set in the scheduler's execute_test, not here, because the scheduler
        # runs in M-mode with bare addressing and needs MPRV=0 for data access.
        return enable_paging_code + "\n"

    def validate_hartid(self) -> str:
        """
        Validate once, at boot, that this hart's mhartid is one the test was generated for.

        Only meaningful for MP tests (num_cpus > 1); a mismatch means the test is running on
        a DUT with a different set of hart IDs. Doing it here, before ``hart_context_loader``,
        lets every later mhartid use assume the value is valid.

        A bad hart joins the coordinated MP end-of-test with a fail status (``gp != 1`` marks
        a hard fail; ``gp[31] == 0`` means "not an early bail"), so the single hart that writes
        ``tohost`` reports failure and a passing hart cannot overwrite it.
        """
        if self.featmgr.num_cpus <= 1:
            return ""  # single hart: nothing to validate, boot path stays byte-for-byte unchanged

        if self.variable_manager.discontiguous_hartids:
            # Search hart_id_table (bounded by hart_id_table_end) for this mhartid.
            load = "lw" if self.variable_manager.xlen == RV.Xlen.XLEN32 else "ld"
            step = 4 if self.variable_manager.xlen == RV.Xlen.XLEN32 else 8
            check = f"""
    la t1, hart_id_table
loader__validate_hartid_loop:
    la t2, hart_id_table_end
    beq t1, t2, loader__bad_hartid      # walked off the end -> not an expected hart
    {load} t2, 0(t1)
    beq t2, t0, loader__validate_hartid_done
    addi t1, t1, {step}
    j loader__validate_hartid_loop"""
        else:
            # Contiguous IDs are 0..num_cpus-1, so range-check the mhartid.
            check = f"""
    li t1, {self.featmgr.num_cpus}
    bgeu t0, t1, loader__bad_hartid      # mhartid >= num_cpus -> not an expected hart"""

        return f"""
loader__validate_hartid:
    csrr t0, mhartid
    {check}
    j loader__validate_hartid_done
loader__bad_hartid:
    li gp, 0
    j eot__end_test
loader__validate_hartid_done:
"""

    def hart_context_loader(self) -> str:
        """
        Code for loading scratch register with hart context.
        Places hart context pointer in scratch register(s).

        Some configurations have just M, so can't be greedy with scratch registers (M + S)
        But if we can write to S then supervisor-level code can use S scratch register and avoid ecalls

        Since test scheduler runs in M mode if test is M/U, or S mode if test is S mode,
        need to store in whatever scratch register is accessible by scheduler

        FIXME: If it's possilbe to get the scheduler and the exception handler to run in the same privilege mode that would be great :)
        It would mean that we only need one scratch register for all Runtime code
        """
        scratch_regs = ["mscratch"]
        if self.featmgr.is_feature_enabled("s"):
            scratch_regs.append("sscratch")
        if self.featmgr.env == RV.RiscvTestEnv.TEST_ENV_VIRTUALIZED:
            scratch_regs.append("vsscratch")

        return "\n" + self.variable_manager.initialize(scratch_regs=scratch_regs) + "\n"

    def setup_pmp(self) -> str:
        "Generate code to setup PMP registers"
        log.info(f"Setting up PMPs: {self.pool.pmp_regions}")

        catchall = self.featmgr.pmp_catchall and not self.featmgr.secure_mode
        catchall_entries = PmpRegion.catchall_entries(self.featmgr.num_pmp_entries, catchall)
        available = self.featmgr.num_pmp_entries - len(catchall_entries)
        memory_map = self.featmgr.pmp_programs_memory_map()
        used = self.pool.pmp_regions.entry_count(memory_map)
        if used > available:
            raise ValueError(f"{used} PMP region entries do not fit in {available} (num_pmp_entries={self.featmgr.num_pmp_entries}, catchall={catchall})")

        # Requested (pmp_*) entries start at entry 0. Secure-mode memory-map entries follow them, the layout secure
        # test plans address by index; otherwise they pack directly under the catchalls, so entries a test programs
        # in between outrank them.
        requested = len(self.pool.pmp_regions.requested)
        memory_map_first = None
        if memory_map:
            memory_map_first = requested if self.featmgr.secure_mode else catchall_entries[0] - (used - requested)
            self._register_secure_pmp_equates(memory_map_first)
        code = ""
        for pmp in self.pool.pmp_regions.encode_layout(0, memory_map_first) if used else []:
            for addr in pmp.addr:
                addr_start, addr_size = addr.range()

                code += f"""
                # Setup {addr.name} covering [0x{addr_start:x}, 0x{addr_start + addr_size:x}] A={addr.addr_matching.name}
                li t0, 0x{addr.address:x}
                csrw {addr.name}, t0
                """
            code += f"""
            # Setup {pmp.cfg.name} for {pmp.addr[0].name} to {pmp.addr[-1].name}
            li t0, 0x{pmp.cfg.value:x}
            csrw {pmp.cfg.name}, t0
            """
        # Catchalls sit at the last implemented entries, which tests are unlikely to modify, so code stays
        # reachable after tests scribble or restore lower entries. The lowest priority keeps them from
        # overriding any entry a test programs.
        catchall_addr = 0xFFFFFFFF if self.featmgr.xlen == RV.Xlen.XLEN32 else 0x1FFFFFFFFFFFF
        cfg_bits: dict[str, int] = {}
        for entry in catchall_entries:
            cfg_csr, shift = PmpRegion.cfg_slot(entry, self.featmgr.xlen)
            cfg_bits[cfg_csr] = cfg_bits.get(cfg_csr, 0) | (0x1F << shift)
            code += f"""
            # Catchall pmpaddr{entry}: NAPOT RWX over all memory
            li t0, 0x{catchall_addr:X}
            csrw pmpaddr{entry}, t0
            """
        for cfg_csr, bits in cfg_bits.items():
            code += f"""
            csrr t1, {cfg_csr}
            li t0, 0x{bits:x}
            or t1, t1, t0
            csrw {cfg_csr}, t1
            """
        return code

    def _register_secure_pmp_equates(self, memory_map_first: int):
        """
        Name the PMP entry of the secure (PA bit 55) memory-map region, whose index depends on how many ``pmp_*``
        entries the test requested. Tests that reprogram it use these as CSR operands and immediates:

        - ``pmpaddr_secure``: its ``pmpaddrN`` CSR number
        - ``pmpcfg_secure``: the ``pmpcfgN`` CSR number holding its config byte
        - ``pmpcfg_secure_byte``: mask of that byte in ``pmpcfg_secure``

        Only the layout is named: a test derives the permissions it wants from ``pmpcfg_secure_byte``.
        """
        offset = self.pool.pmp_regions.secure_offset()
        if offset is None:
            return
        entry = memory_map_first + offset
        cfg_csr, shift = PmpRegion.cfg_slot(entry, self.featmgr.xlen)
        self.register_equate("pmpaddr_secure", f"0x{0x3B0 + entry:x}")
        self.register_equate("pmpcfg_secure", f"0x{0x3A0 + int(cfg_csr[len('pmpcfg'):]):x}")
        self.register_equate("pmpcfg_secure_byte", f"0x{0xFF << shift:x}")

    def pma_pmp_fences(self) -> str:
        "Synchronize PMP/PMA CSR writes with address translation (priv spec norm:pmp_sfence_required, hyp-mm-fences)"
        code = ""
        if self.featmgr.is_feature_enabled("s"):
            code += "\n            sfence.vma x0, x0\n"
        if self.featmgr.is_feature_enabled("h"):
            code += "            hfence.gvma x0, x0\n"
        return code

    def setup_pma(self) -> str:
        """
        Generate code to program the PMA entries.

        The test's regions take the core's programmable entries best priority first: the test-defined
        ``pma_*`` carve-outs smallest first, then randomized decoys. The cpu-config memory-map regions
        (on a core whose memory map is programmed, not hardwired) take the worst-priority end, so
        every entry a test programs outranks them. A carve-out therefore outranks the memory-map
        region containing it. A region tied to a settable fixed slice keeps
        that slice's entry. The core's ``boot_code`` turns the chosen entries into code, and owns
        everything else about programming them.
        """
        entries_desc = self.featmgr.pma_entries
        assert entries_desc is not None
        randomize = self.featmgr.enable_pma_randomization
        random_pmas = self.pool.pma_random_regions
        # merge_named=False keeps every carve-out intact; the memory-map group is re-consolidated below
        pmas = self.pool.pma_regions.consolidated_entries(merge_named=False)

        slices = [p for p in pmas if p.entry_index is not None]
        pmas = [p for p in pmas if p.entry_index is None]
        named = [p.pma_name.startswith("pma_") and p.kind is not EntryKind.MEMORY_MAP for p in pmas]
        carveouts = sorted((p for p, is_named in zip(pmas, named) if is_named), key=lambda p: (p.pma_size, p.pma_address))
        unnamed = [p for p, is_named in zip(pmas, named) if not is_named]
        if entries_desc.program_memory_map:
            # Randomization keeps unmerged map entries (gap-merged io windows align their bases below the test); flag-off re-merges
            memmap_regions = unnamed if randomize else self._consolidate_memmap_regions(unnamed)
        else:
            # A hardwired map takes no entry; a region the cpuconfig asks to be programmed still does
            memmap_regions = [p for p in unnamed if p.kind is EntryKind.REQUESTED]
        free = free_pma_entries(entries_desc)
        essential = len(carveouts) + len(memmap_regions)
        if essential > len(free):
            raise ValueError(f"PMA entries exceed capacity: carveouts={len(carveouts)} + memory_map={len(memmap_regions)} = {essential} > {len(free)} programmable PMA entries")
        self._check_carveout_overlap(carveouts, memmap_regions, nesting=entries_desc.overlap is Overlap.RANK)

        decoys: list[PmaInfo] = []
        if randomize:
            # Decoys are pure coverage: truncate to whatever fits rather than failing the test
            budget = decoy_pma_budget(entries_desc, essential)
            if budget < len(random_pmas):
                log.warning(f"PMA randomization: truncating decoys {len(random_pmas)} -> {budget} to fit {len(free)} programmable PMA entries")
                self.pool.truncate_pma_random_regions(budget)  # keep pool/addrgen exclusion consistent with emission
            decoys = list(self.pool.pma_random_regions)

        log.info("Setting up PMAs")
        chosen = [PmaEntry(index=p.entry_index or 0, base=p.pma_address, size=p.pma_size, attrs=p.attrs, kind=EntryKind.REQUESTED, name=p.pma_name) for p in slices]
        best = [(pma, kind) for group, kind in ((carveouts, EntryKind.REQUESTED), (decoys, EntryKind.DECOY)) for pma in group]
        worst = [(pma, EntryKind.MEMORY_MAP) for pma in memmap_regions]
        indices = free[: len(best)] + free[len(free) - len(worst) :]
        for index, (pma, kind) in zip(indices, best + worst):
            chosen.append(PmaEntry(index=index, base=pma.pma_address, size=pma.pma_size, attrs=pma.attrs, kind=kind, mask=pma.pma_mask, name=pma.pma_name))
        return entries_desc.boot_code(chosen, self.featmgr)

    def _consolidate_memmap_regions(self, regions: list[PmaInfo]) -> list[PmaInfo]:
        """Re-merge the unnamed cpu-config memory-map entries on their own (gap-merging io windows)."""
        if not regions:
            return []
        builder = PmaRegion()
        for region in regions:
            builder.add_entry(region)
        return builder.consolidated_entries(merge_named=True)

    def _check_carveout_overlap(self, carveouts: list[PmaInfo], memmap_regions: list[PmaInfo], nesting: bool = True) -> None:
        """
        Reject a test carve-out that partially straddles a cpu-config memory-map region.

        Full containment is the normal carve-out and is resolved by index priority: the carve-out sits
        at a lower entry than the region containing it, so it matches first. A partial straddle has no
        such resolution - the half outside the map region silently keeps the map region's attributes.
        """
        for carveout in carveouts:
            for region in memmap_regions:
                if carveout.get_end_address() <= region.pma_address or region.get_end_address() <= carveout.pma_address:
                    continue  # disjoint
                if region.contains(carveout):
                    if not nesting:
                        raise ValueError(f"PMA carve-out '{carveout.pma_name}' lies inside a programmed memory-map region ({region!r}), but this core's entries may not overlap")
                    continue  # the ordinary carve-out; priority resolves it
                if carveout.contains(region):
                    log.warning(f"PMA carve-out {carveout.pma_name} ({carveout!r}) fully contains memory-map region ({region!r}); the map entry is dead")
                    continue
                raise ValueError(
                    f"PMA carve-out '{carveout.pma_name}' [0x{carveout.pma_address:x}, 0x{carveout.get_end_address():x}) "
                    f"partially overlaps cpu-config memory-map region [0x{region.pma_address:x}, 0x{region.get_end_address():x}) "
                    f"({region!r}); a carve-out must sit entirely inside or entirely outside a map region"
                )

    def setup_hypervisor(self):
        """
        Setup hypervisor CSRs
        """
        xlen_mask = (1 << self.featmgr.xlen.value) - 1
        hedelg_val = self.featmgr.hedeleg & xlen_mask
        hidelg_val = self.featmgr.hideleg & xlen_mask
        henvcfg_val = self.featmgr.henvcfg

        # Handle pbmt randomization / directed svpbmt: henvcfg.PBMTE enables Svpbmt in VS/VU.
        if self.featmgr.is_feature_enabled("svpbmt"):
            henvcfg_val |= 1 << 62

        # Handle svadu randomization
        if self.featmgr.svadu:
            henvcfg_val |= 1 << 61

        # Sstc: allow VS-mode access to vstimecmp/time when sstc is enabled.
        if self.featmgr.is_feature_enabled("sstc"):
            henvcfg_val |= 1 << 63

        code = f"""
            setup_vmm:
                nop
            setup_hedeleg:
                # Make sure that we are handling VS/VU ECALL in VS mode OS
                # i.e. setup hedeleg[8] = 1
                # csrr t0, hedeleg
                # li t1, 0x100
                # or t0, t0, t1
                li t0, {hedelg_val}
                csrw hedeleg, t0

            setup_hideleg:
                # Setup hideleg as well
                li t0, {hidelg_val}
                csrw hideleg, t0

            setup_henvcfg:
        """

        # vstimecmp resets to 0; once henvcfg.STCE=1, time + htimedelta >= vstimecmp fires VSTIP
        # immediately. Pre-write vstimecmp to all-ones BEFORE writing henvcfg so VSTIP cannot
        # spuriously latch — whenever the hw implements Sstc, since a test can set henvcfg.STCE
        # itself even when the cpuconfig doesn't enable it. (M-mode can write vstimecmp
        # regardless of STCE.)
        if self.featmgr.is_feature_supported("sstc"):
            code += """
                setup_vstimecmp:
                    li t0, -1
                    csrw vstimecmp, t0
                    .if XLEN == 32
                    csrw vstimecmph, t0
                    .endif
            """

        code += self.write_xlen_csr("henvcfg", henvcfg_val, "csrw")

        # if smstateen extension is enabled, then we need to setup hstateen0 to allow senvcfg writes
        if self.featmgr.is_feature_enabled("smstateen") or self.featmgr.is_feature_enabled("ssstateen"):
            code += f"""
                hypervisor_setup_hstateen:
                li t0, {self.featmgr.hstateen}
                csrw hstateen0, t0
            """

        # Setup tvec to point to the trap handler for hypervisor
        code += """
           la t0, trap_handler_hs__trap_handler
           csrw stvec, t0
        """

        # Setup hgatp if g-stage translation is enabled
        if self.featmgr.paging_g_mode != RV.RiscvPagingModes.DISABLE:
            g_map = self.pool.gstage_of(self.pool.runtime_map().name)
            assert g_map is not None, "G-stage is on but the runtime map has no G map"

            vmid_val = self.rng.random_in_range(0, 2 ** (7 if g_map.paging_mode == RV.RiscvPagingModes.SV32 else VMID_BITS))
            hgatp_val = atp_value(g_map.sptbr, g_map.paging_mode, vmid_val, VMID_BITS)

            code += f"""
                    # Setup hgatp: [63:60] MODE, [57:44] VMID, [43:0] PPN
                    li t0, {hgatp_val}
                    csrw hgatp, t0
                    hfence.gvma x0, x0
            """

        # Also write vsatp if VS-stage translation is enabled
        if self.featmgr.paging_mode != RV.RiscvPagingModes.DISABLE:
            os_sptbr = self.pool.runtime_map().sptbr

            asid_val = self.rng.random_in_range(0, 2**9)
            vsatp_val = atp_value(os_sptbr, self.featmgr.paging_mode, asid_val, ASID_BITS)

            code += f"""
                    # Setup vsatp: [63:60] MODE, [59:44] ASID, [43:0] PPN
                    li t0, {vsatp_val}
                    csrw vsatp, t0
                    hfence.vvma x0, x0
            """

        code += """
                # # Make sure we point to the trap handler for VS/VU ECALL
                # # i.e. setup vstvec = excp_entry
                # la t0, excp_entry
                # csrw vstvec, t0

                # Set vsstatus.sum=1, fs and vs
                csrr t0, vsstatus
                li t1, 0x42200 #sum fs vs
                or t0, t0, t1
                csrw vsstatus, t0

        """

        return code

    def setup_trap_delegation(self) -> str:
        """
        Generate code to setup exception and interrupt delegation.
        """
        medeleg_val = self.featmgr.medeleg & ((1 << self.featmgr.xlen.value) - 1)
        code = f"""
loader__setup_medeleg:
    li t0, 0x{medeleg_val:x}
    csrw medeleg, t0

loader__setup_mideleg:"""

        mideleg_val = self.featmgr.mideleg
        code += f"""
    li t0, 0x{mideleg_val:x}
    csrw mideleg, t0
                """
        return code

    def setup_menvcfg(self) -> str:
        """
        Generate code to setup menvcfg.

        ORs FeatMgr overrides (``featmgr.menvcfg``) with loader defaults for
        PBMTE / Svadu / Sstc. CBO enable bits are not derived here — generators
        (e.g. random generators) pass them via ``--menvcfg`` / FeatMgr.
        """

        code = "\nloader__setup_menvcfg:"
        menvcfg_val = 0
        if self.featmgr.is_feature_enabled("svpbmt"):
            menvcfg_val |= 1 << 62  # menvcfg.PBMTE: enable Svpbmt -- for pbmt_ncio randomization, or
            # whenever svpbmt is enabled directly (e.g. directed pbmt tests). Without PBMTE a nonzero
            # leaf PBMT is a reserved encoding and every access to it page-faults.
        if self.featmgr.svadu:
            menvcfg_val |= 1 << 61  # Enable svadu when randomization kicks in for ad-bit randomization
        if self.featmgr.is_feature_supported("sstc"):
            # stimecmp resets to 0; once STCE=1, time >= stimecmp fires STIP immediately, and mip
            # writes cannot clear it. Pre-write stimecmp to all-ones whenever the hw implements
            # Sstc (M-mode access is legal regardless of STCE) so neither this loader's STCE
            # write below nor a test setting menvcfg.STCE mid-run can spuriously latch STIP.
            code += """
                    li t0, -1
                    csrw stimecmp, t0
                    .if XLEN == 32
                    csrw stimecmph, t0
                    .endif
                    """
        if self.featmgr.is_feature_enabled("sstc"):
            menvcfg_val |= 1 << 63  # Enable Sstc so S/HS can access stimecmp/time

        if self.featmgr.menvcfg != 0:
            menvcfg_val |= self.featmgr.menvcfg
        if menvcfg_val != 0:
            code += self.write_xlen_csr("menvcfg", menvcfg_val, "csrs")
        return code

    def write_xlen_csr(self, csr: str, value: int, op: str) -> str:
        "Write a 64-bit CSR value; RV32 puts bits [63:32] in the ``{csr}h`` alias"
        if self.featmgr.xlen == RV.Xlen.XLEN64:
            return f"\n    li t0, 0x{value:x}\n    {op} {csr}, t0\n"
        code = f"\n    li t0, 0x{value & 0xFFFFFFFF:x}\n    {op} {csr}, t0\n"
        if value >> 32 or op == "csrw":
            code += f"    li t0, 0x{value >> 32:x}\n    {op} {csr}h, t0\n"
        return code

    def setup_tvec(self) -> str:
        """
        Generate code to setup mtvec and stvec.

        We always program both mtvec and stvec to the respective trap handlers.

        If running the code in VS mode, will be delegating exceptions to virtual supervior .
        Need to point vstvec to supervisor trap handler
        """

        code = ""

        code += "\nloader__setup_tvec:\n"
        code += "la t0, trap_handler_m__trap_entry\n"
        code += "csrw mtvec, t0\n"
        if self.featmgr.is_feature_enabled("s"):
            if RV.RiscvPrivileges.SUPER in self.featmgr.supported_priv_modes:
                if self.featmgr.env == RV.RiscvTestEnv.TEST_ENV_VIRTUALIZED:
                    stvec = "trap_handler_hs__trap_entry"
                else:
                    stvec = "trap_handler_s__trap_entry"
                code += f"la t0, {stvec}\n"
                code += "csrw stvec, t0\n"
                if self.featmgr.env == RV.RiscvTestEnv.TEST_ENV_VIRTUALIZED:
                    code += "la t0, trap_handler_s__trap_entry\n"
                    code += "csrw vstvec, t0\n"

        return code

    def setup_stateen(self) -> str:
        """
        Generate code to setup stateen CSRs.
        Sets xstateen0 CSRs to configured values (default: -1 = all bits set).
        This allows access to all optional state (FP, Vector, etc.).
        """
        smstateen = self.featmgr.feature.is_enabled("smstateen")
        ssstateen = self.featmgr.feature.is_enabled("ssstateen")

        if not smstateen and not ssstateen:
            # No stateen CSRs to setup
            return ""

        code = """
loader__setup_stateen:
"""
        if smstateen:
            code += f"    li t0, {self.featmgr.mstateen}\n"
            code += "    csrw mstateen0, t0\n"

        if smstateen or ssstateen:
            code += f"    li t0, {self.featmgr.sstateen}\n"
            code += "    csrw sstateen0, t0\n"

        return code

    # register initialization code
    def init_csr_code(self):
        """Generate code to initialize CSRs."""
        if not self.featmgr.csr_init and not self.featmgr.csr_init_mask:
            return ""
        code = "\n# Initialize CSRs"
        code += "\n\tinit_cmdline_csrs:"

        # Handle direct CSR writes
        if self.featmgr.csr_init:
            for csr_init in self.featmgr.csr_init:
                try:
                    csr, value = csr_init.split("=")
                    # Convert value to hex if it's not already
                    if not value.startswith("0x"):
                        value = hex(int(value))
                    code += f"""
                    # Initialize {csr} with {value}
                    li t0, {value}
                    csrw {csr}, t0
                    """
                except ValueError:
                    log.warning(f"Invalid CSR initialization format: {csr_init}. Expected 'csr=value'")
                    continue

        # Handle masked CSR writes
        if self.featmgr.csr_init_mask:
            for csr_init in self.featmgr.csr_init_mask:
                try:
                    csr, mask, value = csr_init.split("=")
                    # Convert values to hex if they're not already
                    if not mask.startswith("0x"):
                        mask = hex(int(mask))
                    if not value.startswith("0x"):
                        value = hex(int(value))
                    code += f"""
                    # Initialize {csr} with mask {mask} and value {value}
                    csrr t0, {csr}
                    li t1, {mask}
                    not t1, t1
                    and t0, t0, t1  # Clear masked bits
                    li t2, {value}
                    or t0, t0, t2  # Set masked bits
                    csrw {csr}, t0
                    """
                except ValueError:
                    log.warning(f"Invalid CSR initialization format: {csr_init}. Expected 'csr=mask=value'")
                    continue

        return code

    def init_int_registers(self) -> str:
        "generates code to initialize all registers to 0"
        code = "loader__init_int_register:\n"
        for i in range(1, 32):
            code += f"    li x{i}, 0x0\n"
        return code

    def init_fp_registers(self, use_fmv: bool = False):
        """
        Generate FP register initialization code if FP extensions are supported.
        Default behavior is to load from zero_data (poitner to a zeroed out double word in memory)

        :param use_fmv: use fmv.d.x to initialize FP registers instead of an fld. Some implementations might prefer fld if it's quicker than casting
        """
        if not (self.featmgr.feature.is_supported("f") or self.featmgr.feature.is_supported("d")):
            raise RuntimeError("FP extensions are not supported but init_fp_registers is called")
        code = ["# Initialize FP and Vector registers if supported", "loader__init_fp_registers:"]

        if self.featmgr.feature.is_supported("d"):
            fmv = "fmv.d.x"
            load = "fld"
        else:
            fmv = "fmv.w.x"
            load = "flw"

        if not use_fmv:
            code.append(self.zero_data.load_immediate("t0"))
        for i in range(32):
            if use_fmv:
                code.append(f"{fmv}  f{i}, x0")
            else:
                code.append(f"{load}   f{i}, 0(t0)")
        return "\n" + "\n".join(code) + "\n"

    def init_vector_registers(self):
        """Generate vector register initialization code if vector extension is supported"""
        if not self.featmgr.feature.is_supported("v"):
            raise RuntimeError("Vector extension is not supported but init_vector_registers is called")
        code = ["# Initialize Vector Registers", "loader__init_vector_registers:"]
        code += [
            "li x4, 0x0",
            "li x5, 0x4",
            "li x6, 0xd8",
            "vsetvl x4,x5,x6",
        ]
        for i in range(32):
            code.append(f"vmv.v.x v{i},  x0")
        return "\n" + "\n".join(code) + "\n"

    def setup_smrnmi(self) -> str:
        """
        Exit the reset-state NMI-handler context via mnret when Smrnmi is enabled.

        At reset mnstatus.NMIE=0 -- the hart boots as if it had just entered an
        NMI handler. Setting NMIE=1 with csrsi flips the bit but leaves the ISS's
        internal "in NMI handler" flag set (verified on Spike with _smrnmi in
        --isa: any subsequent trap, including a plain S-mode ecall, routes
        through the NMI vector (PC=0) instead of mtvec -- producing an
        instruction-access-fault cascade).

        mnret is the spec-defined atomic exit: clears the in-NMI flag, sets
        NMIE=1, restores mstatus from mnstatus.MNPP/MNPV, and branches to
        mnepc. After mnret, normal trap dispatch via mtvec/stvec works.

        The CSRs are named by address and mnret is a raw ``.insn`` so this block
        assembles under GCC and clang-17 (riescuec compliance build), which reject
        the mnstatus/mnepc/mnret mnemonics unless -march includes _smrnmi. Not
        ``.word``: that is data, so ``--big_endian`` byte-swaps it while
        instruction fetch stays little-endian.
        """
        return """
loader__setup_smrnmi:
    la t0, loader__setup_smrnmi_after_mnret
    csrw 0x741, t0           # mnepc
    li t0, 0x1808            # mnstatus: MNPP=M (bits 12:11=0b11), NMIE=1 (bit 3)
    csrw 0x744, t0           # mnstatus
    .insn i 0x73, 0, x0, x0, 0x702  # mnret
loader__setup_smrnmi_after_mnret:
"""

    # panic code
    # Making these separate jump tables for simpler debug, rather than having code go through trap handler
    def set_initial_panic(self) -> str:
        """
        load panic address to mtvec.
        Jumps to eot__failed to end the test directly since already in M mode.
        """
        return """
loader__load_panic_address:
    la t0, eot__failed
    csrw mtvec, t0
"""
