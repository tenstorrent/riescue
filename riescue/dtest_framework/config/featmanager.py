# SPDX-FileCopyrightText: © 2025 Tenstorrent AI ULC
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations
import logging
from collections import defaultdict
from pathlib import Path
from dataclasses import dataclass, field, replace
from typing import TypeVar, Optional, Union, Callable, Any, List

import riescue.lib.enums as RV
from riescue.lib.feature_discovery import FeatureDiscovery
from .cpu_config import AllocatedCodePages, AllocatedDataPages, CpuConfig
from riescue.dtest_framework.lib.sdtrig import DEFAULT_TRIGGER_POINTS_STRIDE, SET_TRIGGER_DEFAULT_TYPES
from riescue.riemap.memory import Memory
from riescue.dtest_framework.trap_context import TrapContext, TrapHookable
from riescue.dtest_framework.lib.pma.entries import PmaEntries

log = logging.getLogger(__name__)

T = TypeVar("T")
Hookable = Callable[["FeatMgr"], str]  #: shorthand for function that takes the FeatMgr and returns a string of assembly code

"""
The package centralises unrelated concerns in a single monolithic FeatMgr;
its constructor reads files twice, performs random decisions, mutates its arguments, creates attributes dynamically with setattr, and mixes configuration storage with policy.
TestConfig suffers similarly, keeping file-I/O, randomisation, and validation in the same class while still relying on raw strings instead of enums for many fields.
Both classes violate single-responsibility, make unit testing difficult, and hide errors because unknown keys are silently accepted.

Separate immutable data objects from the logic that produces them, load each configuration layer exactly once,
replace dynamic attributes with explicit dataclasses or Pydantic models, and use a builder or layered strategy to compose the final runtime view.
Randomisation and feature discovery should be injected as independent strategies rather than run inside constructors.
Validation should run immediately after all sources are merged, raising on unexpected keys.
This yields testable, declarative, and extensible configuration.

want to support
```
class FeaMgrBuilder:
    deleg_excp_to: str = candidate("machine", "super", "vs")
```

so that candidates can be filtered later,. e.g.
```
if not featmgr.virtualized:
    featmgr.deleg_excp_to.candidates.discard("vs")
```

"""


def feature_field(*flags: str, default: bool = False, help: str = ""):
    """
    Used to create a feature entry in the ``FeatMgr``. Adds support for inferred CLI switches, documentation, etc.

    Keeps help and docstrings in one place for argparse and sphinx




    :param flags: flag strings passed to ``ArgumentParser.add_argument`` (``--foo -f``)
    :param default: default value of the option
    :param help: help text shown by ``--help``
    :returns: a fully-populated dataclass field
    """
    return field(
        default=default,
        metadata=dict(
            cli=flags,
            help=help,
            action="store_true",
        ),
    )


@dataclass
class FeatMgr:
    """
    Configuration manager; aata structure containing configuration for test generation.

    ``FeatMgrBuilder`` class provides interface for constructing ``FeatMgr`` objects.
    Users can choose to override any fields after construction.
    """

    # Paths
    counter_event_path: Optional[Path] = None
    compiler_include_dir: Optional[Path] = None  # When set, added as -I <path> to compiler args

    # non-cmdline
    cpu_config: CpuConfig = field(default_factory=CpuConfig)  # This is really a dict for cpu config, later it should be a typed class
    memory: Memory = field(default_factory=Memory)
    feature: FeatureDiscovery = field(default_factory=lambda: FeatureDiscovery({}))
    hooks: dict[RV.HookPoint, list[Hookable]] = field(default_factory=lambda: defaultdict(list))
    # Per-vector default interrupt handler overrides registered via register_default_handler().
    # Maps vec_num -> (label, assembly_fn) where assembly_fn(TrapContext) -> str.
    interrupt_handler_overrides: dict[int, tuple[str, TrapHookable]] = field(default_factory=dict)
    # Per-cause default exception handler overrides registered via register_default_exception_handler().
    # Maps cause_num -> (label, assembly_fn) where assembly_fn(TrapContext) -> str.
    exception_handler_overrides: dict[int, tuple[str, TrapHookable]] = field(default_factory=dict)
    # Per-extension M-mode enable/disable snippets from Python --conf files.
    # Keys are canonical lower-case ISA names (zacas, zvbb, ...).
    extension_controls: dict[str, dict[str, str]] = field(default_factory=dict)

    # Run options
    tohost_nonzero_terminate: bool = False
    max_logger_file_gb: float = 1

    # Test options
    priv_mode: RV.RiscvPrivileges = RV.RiscvPrivileges.MACHINE
    paging_mode: RV.RiscvPagingModes = RV.RiscvPagingModes.DISABLE
    paging_g_mode: RV.RiscvPagingModes = RV.RiscvPagingModes.DISABLE
    env: RV.RiscvTestEnv = RV.RiscvTestEnv.TEST_ENV_BARE_METAL
    arch: RV.RiscvBaseArch = RV.RiscvBaseArch.ARCH_RV64I
    secure_mode: RV.RiscvSecureModes = RV.RiscvSecureModes.NON_SECURE
    swid_init: RV.RiscvSwid = RV.RiscvSwid.SWID1  # matp.SWID the loader writes; only used in secure mode

    supported_priv_modes: set[RV.RiscvPrivileges] = field(default_factory=lambda: {RV.RiscvPrivileges.MACHINE, RV.RiscvPrivileges.SUPER, RV.RiscvPrivileges.USER})

    reset_pc: int = 0x8000_0000
    io_htif_addr: Optional[int] = None  # This could probably be use a better name, e.g. eot_addr + note that it defaults to htif in memmap
    io_maplic_addr: Optional[int] = None
    io_maplic_size: Optional[int] = None
    io_saplic_addr: Optional[int] = None
    io_saplic_size: Optional[int] = None
    io_imsic_mfile_addr: Optional[int] = None
    io_imsic_mfile_stride: Optional[int] = None
    io_imsic_sfile_addr: Optional[int] = None
    io_imsic_sfile_stride: Optional[int] = None
    io_imsic_vsfile_addr: Optional[int] = None
    io_imsic_vsfile_stride: Optional[int] = None
    eot_pass_value: int = 1
    eot_fail_value: int = 3
    eot_private_halt: bool = False  # MP: each hart parks in its own I$-line-private halt loop

    # MP mode
    mp: RV.RiscvMPEnablement = RV.RiscvMPEnablement.MP_ON
    mp_mode: RV.RiscvMPMode = RV.RiscvMPMode.MP_PARALLEL
    num_cpus: int = 1
    # Ordered list of mhartid values, one per hart. None means the default contiguous 0..num_cpus-1.
    hart_ids: Optional[list[int]] = None

    # Generation options
    single_assembly_file: bool = False
    force_alignment: bool = False
    more_os_pages: bool = False
    allocated_code_pages: AllocatedCodePages = field(default_factory=AllocatedCodePages)
    allocated_data_pages: AllocatedDataPages = field(default_factory=AllocatedDataPages)
    big_endian: bool = False
    addrgen_limit_indices: bool = False
    code_offset: Optional[int] = None  # unused?
    randomize_code_location: bool = False
    identity_map_code: bool = False
    map_imsic_pages: bool = False
    map_aclint_pages: bool = False
    repeat_times: int = 3
    link_objs: list[Path] = field(default_factory=list)
    link_libs: list[str] = field(default_factory=list)
    selfcheck: bool = False
    save_restore_gprs: bool = False
    log_test_execution: bool = False

    # RVCP pass/fail message printing
    print_rvcp_failed: bool = False  # Print RVCP messages on test_failed via HTIF console
    print_rvcp_passed: bool = False  # Print RVCP messages on test_passed via HTIF console
    rvmodel_macros: Optional[Path] = None  # Path to rvmodel_macros.h, None = use built-in HTIF default

    # bringup mode
    fe_tb: bool = False
    wysiwyg: bool = False
    linux_mode: bool = False
    enable_machine_paging: bool = False
    bringup_pagetables: bool = False

    # Address generation
    linear_addr_bits: int = 57
    physical_addr_bits: int = 52
    reserve_partial_phys_memory: bool = False
    all_4kb_pages: bool = False
    disallow_mmio: bool = False
    addrgen_limit_way_predictor_multihit: bool = False

    # Trap handling
    switch_to_machine_page: str = "code_machine_0"
    switch_to_super_page: str = "code_super_0"
    switch_to_user_page: str = "code_user_0"
    excp_hooks: bool = False
    interrupts_enabled: bool = True
    skip_instruction_for_unexpected: bool = False
    check_xtinst: bool = False  #: Check mtinst/htinst against the spec on every trap into M/HS. See --check_xtinst.

    # Random memory breakpoint feature (driven by ;#rand_mem_breakpoint_pool directive).
    # See riescue/dtest_framework/runtime/rand_mem_breakpoint.py for the apply logic.
    # ``medeleg_forced`` is set by the cli_adapter when the user supplies ``--medeleg``
    # or ``--deleg_excp_to`` so the rand-mem-bp apply step can respect their choice
    # rather than silently clearing medeleg bit 3 (BREAKPOINT) for the feature.
    rand_mem_breakpoint_pct: int = 0
    rand_mem_n_triggers: int = 1
    rand_mem_max_fires: int = 0
    # --set_trigger N: arm exactly N triggers (no pct roll) drawn over set_trigger_types; execute
    # breakpoints use the ;#rand_code_breakpoint_pool labels. 0 = off.
    set_trigger: int = 0
    set_trigger_types: tuple[str, ...] = SET_TRIGGER_DEFAULT_TYPES
    # Testbench-provided trigger points (runtime/tb_trigger_points.py): how many PCs / load addresses /
    # store addresses the loader reads from the trickbox block and arms single-shot triggers on.
    tb_trigger_pcs: int = 0
    tb_trigger_loads: int = 0
    tb_trigger_stores: int = 0
    tb_trigger_points_address: Optional[int] = None  # from cpuconfig mmap.io.trickbox
    tb_trigger_points_addr_override: Optional[int] = None  # --tb_trigger_points_addr, wins over the cpuconfig
    tb_trigger_points_stride: int = DEFAULT_TRIGGER_POINTS_STRIDE  # --tb_trigger_points_stride
    # Address ranges of the runtime's own code and data, (start expression, size), recorded while the
    # sections are allocated; trigger points inside them are not armed (runtime/tb_trigger_points.py)
    runtime_address_ranges: list[tuple[str, int]] = field(default_factory=list)
    # --set_trigger_expect_all_fired: the watchpoints and icount must fire too (the execute breakpoints always must)
    set_trigger_expect_all_fired: bool = False
    # Inner gate rolled only when rand_mem_breakpoint_pct rolls true. When this in turn
    # rolls true, an icount trigger is armed on slot 8 with a freshly-randomized count
    # drawn from the (min, max) tuple carried by ``rand_mem_icount_density.value``.
    # Shares the ``rand_mem_max_fires`` budget with the mcontrol6 watchpoints.
    rand_mem_inject_icount_pct: int = 0
    rand_mem_icount_density: RV.RandMemIcountDensity = RV.RandMemIcountDensity.MODERATE
    # Independent top-level gate: park a non-firing icount trigger on slot 8 and leave it selected in
    # tselect for the whole test, so icount-gated architectural coverage is sampled by ordinary tests.
    # Needs no address pool and registers no handler, so it does not interact with the watchpoint path.
    rand_mem_icount_park_pct: int = 0
    medeleg_forced: bool = False

    # CSR R/W handling
    machine_mode_jump_table_for_csr_rw: str = "csr_machine_0"
    supervisor_mode_jump_table_for_csr_rw: str = "csr_super_0"

    # PMA / PMP
    setup_pmp: bool = True
    pmp_catchall: bool = True  # Add a second RWX catchall PMP entry at num_pmp_entries-2 (num_pmp_entries-1 is always one)
    num_pmp_entries: int = 64  # Writable PMP entries, lowest-numbered first (0-64); 0 forces setup_pmp off
    pmp_granule: int = 4  # PMP grain in bytes, 2^(G+2); NA4 only when 4
    needs_pma: bool = False
    num_pmas: int = 64  # Implemented PMA CSR entries (mmap.pma.num_pmas or --num_pmas); first 16 direct, rest via miselect/mireg
    enable_pma_randomization: bool = False  # Program randomized decoy PMA regions (implies needs_pma)
    pma_random_regions: int = 8  # Decoy region count when randomization is on (generators may override via CLI)
    pma_random_mask_pct: int = 25  # Percent of decoy regions that get a nonzero pmamask
    pma_carveout_mask_pct: int = 0  # Percent of named pma_* carve-outs that get a random pmamask
    pte_in_pma_pct: int = 0  # Percent chance an un-keyed page-table frame is placed in an existing test PMA region
    pma_indirect_access_pct: int = -1  # Percent of entries 0-15 programmed indirectly; -1 = auto (50 if randomization on, else 0)
    user_programmable_pmacfg: int = 0  # Reserve pmacfg entries [0..N) for user runtime programming
    user_programmable_pmacfg_required: int = 0  # Floor from ;#test.user_programmable_pmacfg; resolved as a max() in build()
    shift_pma_on_load: int = 0  # Relocate the first N bootrom pmacfg/pmamask entries to just below the catchalls (mmap.pma.shift_pma_on_load)
    legacy_pma: bool = False  # with no conf supplying entries: the legacy Tenstorrent core's (conf tt_legacy)
    legacy_pbmt: bool = True  # with no conf supplying entries: a PBMT NC/IO leaf removes atomics
    allow_amos_in_pma_ncio: bool = False  # with no conf supplying entries: non-cacheable memory and I/O may carry atomics (conf tt_ncio_atomics)
    pma_entries: Optional[PmaEntries] = None  # the core's programmable PMA entries: Conf.get_pma_entries, else the built-in
    pma_entries_from_conf: bool = False  # a --conf file described the core's entries, so pma_* requests are programmed

    # Debug mode (RISC-V Debug Spec Ch.4): ;#debug_block() and/or config features.debug
    debug_mode: bool = False
    # Debug ROM: physical window from cpuconfig mmap.io.debug_rom (debug-mode fetches are untranslated)
    debug_rom_address: Optional[int] = None
    debug_rom_size: Optional[int] = None
    debug_rom_vectors: Optional[dict[str, int]] = None  # vector offsets from mmap.io.debug_rom.vectors; None = default layout
    # Physical window for the ROM's data (GPR save area, status words) from mmap.io.debug_rom.data; None = .os_data
    debug_rom_data_address: Optional[int] = None
    debug_rom_data_size: Optional[int] = None
    debug_blocks_policy: str = "in_order"  # order the ROM dispatcher cycles through the ;#debug_block()s: in_order, random_order, pick_one

    # CSR Initialization
    # FIXME: This should probably be managed by it's own configuration class instead of being part of FeatMgr
    csr_init: Optional[str] = None
    csr_init_mask: Optional[str] = None
    no_random_csr_reads: bool = False
    max_random_csr_reads: int = 16
    random_machine_csr_list: Optional[str] = None
    random_supervisor_csr_list: Optional[str] = None
    random_user_csr_list: Optional[str] = None

    medeleg: int = 0xFFFFFFFF_FFFFF0FF  # Don't delegate any ecall exceptions (bits 8-11 clear)
    mideleg: int = 0xFFFFFFFF_FFFFFFFF
    hedeleg: int = 0xFFFFFFFF_FFFFF0FF  # Don't delegate any ecall exceptions (bits 8-11 clear)
    hideleg: int = 0xFFFFFFFF_FFFFFFFF
    menvcfg: int = 0
    henvcfg: int = 0
    senvcfg: int = 0
    mstateen: int = -1
    hstateen: int = -1
    sstateen: int = -1

    # enabled features?
    pbmt_ncio: bool = False
    svadu: bool = False
    private_maps: bool = False

    # Feature randomization?
    a_d_bit_randomization: int = 0  # unused?
    # Probability that pbmt_ncio is enabled; rolled in FeatMgrBuilder.build().
    pbmt_ncio_randomization: int = 0
    fs_randomization: int = 0
    fs_randomization_values: List[int] = field(default_factory=lambda: [2])  # 0=Off, 1=Initial, 2=Clean, 3=Dirty
    vs_randomization: int = 0
    vs_randomization_values: List[int] = field(default_factory=lambda: [2])
    secure_access_probability: int = 30
    secure_pt_probability: int = 0

    # unused?
    opts: dict[str, str] = field(default_factory=dict)

    def duplicate(self) -> "FeatMgr":
        """
        Duplicate / deepcopy a FeatMgr instance.
        """
        # reuse CpuConfig, Memory since they are frozen dataclasses
        new_featmgr = replace(self)
        new_featmgr.feature = self.feature
        return new_featmgr

    def extension_control_action_id(self, name: str, enable: bool) -> Optional[int]:
        """Return the syscall action id for ``name``, or ``None`` if unconfigured."""
        if name not in self.extension_controls:
            return None
        idx = sorted(self.extension_controls).index(name)
        return 2 * idx + (0 if enable else 1)

    def extension_control_actions(self) -> list[tuple[int, str]]:
        """Sorted ``(action_id, snippet)`` pairs for the M-mode extension syscall."""
        actions: list[tuple[int, str]] = []
        for i, name in enumerate(sorted(self.extension_controls)):
            snippets = self.extension_controls[name]
            actions.append((2 * i, snippets["enable"]))
            actions.append((2 * i + 1, snippets["disable"]))
        return actions

    def get_summary(self) -> dict[str, Union[bool, int]]:
        """
        Returns an array representation of feature presence.

        """
        # FIXME: Should this be a dataclass with a dedicated generate .equ method?
        presence: dict[str, Union[bool, int]] = dict()
        priv_mode = self.priv_mode
        presence["PRIV_MODE_MACHINE"] = priv_mode == RV.RiscvPrivileges.MACHINE
        presence["PRIV_MODE_SUPER"] = priv_mode == RV.RiscvPrivileges.SUPER
        presence["PRIV_MODE_USER"] = priv_mode == RV.RiscvPrivileges.USER

        presence["SECURE_MODE"] = bool(self.secure_mode)
        presence["SWID_INIT"] = self.swid_init.value if self.secure_mode else 0

        env = self.env
        presence["ENV_BARE_METAL"] = env == RV.RiscvTestEnv.TEST_ENV_BARE_METAL
        presence["ENV_VIRTUALIZED"] = env == RV.RiscvTestEnv.TEST_ENV_VIRTUALIZED

        paging_mode = self.paging_mode
        presence["PAGING_MODE_DISABLE"] = paging_mode == RV.RiscvPagingModes.DISABLE
        presence["PAGING_MODE_SV32"] = paging_mode == RV.RiscvPagingModes.SV32
        presence["PAGING_MODE_SV39"] = paging_mode == RV.RiscvPagingModes.SV39
        presence["PAGING_MODE_SV48"] = paging_mode == RV.RiscvPagingModes.SV48
        presence["PAGING_MODE_SV57"] = paging_mode == RV.RiscvPagingModes.SV57

        presence["NUM_CPUS"] = self.num_cpus
        presence["MP_ENABLED"] = self.mp == RV.RiscvMPEnablement.MP_ON

        presence["MP_SIMULTANEOUS"] = self.mp_mode == RV.RiscvMPMode.MP_SIMULTANEOUS
        presence["MP_PARALLEL"] = self.mp_mode == RV.RiscvMPMode.MP_PARALLEL
        # Export g-stage paging modes
        paging_g_mode = self.paging_g_mode
        presence["PAGING_G_MODE_DISABLE"] = paging_g_mode == RV.RiscvPagingModes.DISABLE
        presence["PAGING_G_MODE_SV32"] = paging_g_mode == RV.RiscvPagingModes.SV32
        presence["PAGING_G_MODE_SV39"] = paging_g_mode == RV.RiscvPagingModes.SV39
        presence["PAGING_G_MODE_SV48"] = paging_g_mode == RV.RiscvPagingModes.SV48
        presence["PAGING_G_MODE_SV57"] = paging_g_mode == RV.RiscvPagingModes.SV57

        # Add pbmt information
        presence["PBMT_NCIO"] = self.pbmt_ncio

        # Sdtrig (Trigger Module)
        presence["SDTRIG_SUPPORTED"] = 1 if self.is_feature_supported("sdtrig") and self.is_feature_enabled("sdtrig") else 0

        # Test generation (probabilities 0-100)
        presence["SECURE_ACCESS_PROBABILITY"] = self.secure_access_probability
        presence["SECURE_PT_PROBABILITY"] = self.secure_pt_probability
        presence["A_D_BIT_RANDOMIZATION"] = self.a_d_bit_randomization
        presence["PBMT_NCIO_RANDOMIZATION"] = self.pbmt_ncio_randomization
        presence["FS_RANDOMIZATION"] = self.fs_randomization
        presence["VS_RANDOMIZATION"] = self.vs_randomization
        presence["ALL_4KB_PAGES"] = self.all_4kb_pages

        return presence

    def pmp_programs_memory_map(self) -> bool:
        """
        Whether the loader programs PMP entries for the memory map. Without secure ranges or custom-permission
        ranges, those entries grant nothing beyond the RWX catchall and would outrank entries tests program.
        """
        return bool(self.secure_mode) or bool(self.memory.custom_ranges)

    def mp_mode_on(self) -> bool:
        return self.mp == RV.RiscvMPEnablement.MP_ON

    def get_hart_ids(self) -> list[int]:
        "Ordered list of mhartid values, one per hart. Defaults to the contiguous 0..num_cpus-1."
        if self.hart_ids is None:
            return list(range(self.num_cpus))
        return self.hart_ids

    def discontiguous_hartids(self) -> bool:
        "True when the configured hart IDs are anything other than the default contiguous 0..num_cpus-1."
        return self.hart_ids is not None and self.hart_ids != list(range(self.num_cpus))

    def rvcp_print_enabled(self) -> bool:
        """Check if RVCP pass/fail message printing is enabled."""
        return self.print_rvcp_failed or self.print_rvcp_passed

    #  Legacy methods for backward compatibility - delegate to FeatureDiscovery
    def is_feature_supported(self, feature: str) -> bool:
        """Check if a feature is supported - delegate to FeatureDiscovery"""
        return self.cpu_config.features.is_feature_supported(feature)

    def is_feature_enabled(self, feature: str) -> bool:
        """Check if a feature is enabled - delegate to FeatureDiscovery"""
        return self.cpu_config.features.is_feature_enabled(feature)

    def get_feature_randomize(self, feature: str) -> int:
        """Get the randomization probability for a feature - delegate to FeatureDiscovery"""
        return self.cpu_config.features.get_feature_randomize(feature)

    def get_misa_bits(self) -> int:
        """Get MISA bits based on enabled features"""
        misa = 0

        # Base ISA
        if self.xlen == RV.Xlen.XLEN32:
            misa |= 1 << 30  # MXL = 1 for RV32
        elif self.cpu_config.features.is_feature_enabled("rv64"):
            misa |= 1 << 62  # MXL = 2 for RV64

        # Base extensions
        extension_bits = {"i": 8, "m": 12, "a": 0, "f": 5, "d": 3, "c": 2, "v": 21, "h": 7}  # I  # M  # A  # F  # D  # C  # V  # H

        for ext, bit in extension_bits.items():
            if self.cpu_config.features.is_feature_enabled(ext):
                misa |= 1 << bit

        # Additional extensions (Z*)
        for feature in self.cpu_config.features.features:
            if feature.startswith("z"):
                # Map Z extensions to their MISA bits
                # This mapping should be expanded based on your specific Z extensions
                z_bits = {"zfh": 5, "zvfh": 5, "zba": 0, "zbb": 0, "zbs": 0, "zfbfmin": 5, "zvbb": 21, "zbc": 21, "zvfbfmin": 5}  # F  # F  # A  # A  # A  # F  # V  # V  # F
                if feature in z_bits and self.cpu_config.features.is_feature_enabled(feature):
                    misa |= 1 << z_bits[feature]

        return misa

    # Base-extension misa bits only. The Z-extension map in get_misa_bits aliases several Z features
    # onto F/A/V's bits, so a disabled Z feature must never be used to clear a base extension. "i" is
    # excluded outright -- clearing the base ISA bit would be nonsense.
    _MISA_CLEARABLE_BITS = {"m": 12, "a": 0, "f": 5, "d": 3, "c": 2, "v": 21, "h": 7}

    def get_misa_clear_bits(self) -> int:
        """Return the misa bits to clear: base extensions the config knows about but has disabled.

        Needed because the loader can only OR bits into misa, so a feature marked
        ``enabled: false`` still reads as present if the reset value has its bit set. Coverage of the
        "extension absent" direction (e.g. misa.H=0) is unreachable without clearing.
        """
        clear = 0
        for ext, bit in self._MISA_CLEARABLE_BITS.items():
            if ext in self.cpu_config.features.features and not self.cpu_config.features.is_feature_enabled(ext):
                clear |= 1 << bit
        return clear

    @property
    def xlen(self) -> RV.Xlen:
        return RV.Xlen.XLEN32 if self.arch == RV.RiscvBaseArch.ARCH_RV32I else RV.Xlen.XLEN64

    def uses_link_sections(self) -> bool:
        """True when linked objects, archives, or libraries use ``.link_text``/``.link_data``."""
        return bool(self.link_objs or self.link_libs)

    def get_compiler_march_string(self) -> str:
        """Generate a compiler march string from enabled features"""
        return self.cpu_config.features.get_compiler_march_string(rv32=self.xlen == RV.Xlen.XLEN32)

    def get_spike_isa_string(self) -> str:
        """Spike --isa string from enabled features"""
        return self.cpu_config.features.get_spike_isa_string(rv32=self.xlen == RV.Xlen.XLEN32)

    def get_compiler_mabi_string(self) -> Optional[str]:
        """ABI matching :meth:`get_compiler_march_string`, or ``None`` for the compiler default"""
        return self.cpu_config.features.get_compiler_mabi_string(rv32=self.xlen == RV.Xlen.XLEN32)

    def register_default_handler(self, vec: int, label: str, assembly: TrapHookable) -> None:
        """
        Override the default interrupt handler for a vector.

        Replaces the framework's built-in handler for ``vec`` with a user-supplied label and
        assembly body for the **entire test**.  The handler is active for all discrete_tests
        that do not install their own per-segment handler.

        The ``assembly`` callable receives a :class:`~riescue.dtest_framework.trap_context.TrapContext`
        at generation time, which carries the correct CSR names (``xcause``, ``xepc``, ``xret``,
        ``xtval``, ``xip``, etc.) for the privilege level at which *this vector* is handled.
        Write a single handler body that works for both M-mode and S-mode delegation:

        .. code-block:: python

            from riescue import Conf, FeatMgr, TrapContext

            def my_ssi_handler(ctx: TrapContext) -> str:
                return f\"\"\"
                    csrr t0, {ctx.xip}
                    li   t1, ~(1 << 1)
                    and  t0, t0, t1
                    csrw {ctx.xip}, t0
                    {ctx.xret}
                \"\"\"

            class MyConf(Conf):
                def add_hooks(self, featmgr: FeatMgr) -> None:
                    featmgr.register_default_handler(1, "my_ssi_handler", my_ssi_handler)

            def setup() -> Conf:
                return MyConf()

        The framework selects :data:`~riescue.dtest_framework.trap_context.MACHINE_CTX` or
        :data:`~riescue.dtest_framework.trap_context.SUPERVISOR_CTX` based on the ``mideleg``
        bit for ``vec``, so the same callable is correct regardless of
        ``;#vector_delegation`` settings.

        Called from :meth:`riescue.dtest_framework.config.conf.Conf.add_hooks`.

        :param vec: Interrupt vector number (e.g. 1 for SSI, 3 for MSI, 25 for ZKR).
        :param label: Assembly label for the handler (must be unique in the test).
        :param assembly: Callable ``(ctx: TrapContext) -> str`` returning the handler body.
            Do **not** hard-code ``mret``/``mip`` etc.; use ``ctx.xret`` / ``ctx.xip`` instead.
        """
        if vec in self.interrupt_handler_overrides:
            existing_label = self.interrupt_handler_overrides[vec][0]
            log.warning(f"register_default_handler: vec {vec} already has handler '{existing_label}', " f"overwriting with '{label}'")
        self.interrupt_handler_overrides[vec] = (label, assembly)

    def register_default_exception_handler(self, cause: int, label: str, assembly: TrapHookable) -> None:
        """
        Override the default exception handler for a synchronous cause for the entire test.

        Replaces the framework's default exception path for ``cause`` with a user-supplied
        label and assembly body for the **whole test**. There is no per-generator variant:
        once registered, the handler is active for every discrete_test. The handler runs
        **before** the framework saves context, so the body is fully responsible for its
        own register discipline and must end with ``ctx.xret``.

        The ``assembly`` callable receives a :class:`~riescue.dtest_framework.trap_context.TrapContext`
        at generation time, carrying the correct CSR names (``xcause``, ``xepc``, ``xtval``,
        ``xret``, etc.) for the privilege level at which *this cause* is handled (chosen by
        the ``medeleg`` bit for ``cause``). Write a single handler body that works for both
        M-mode and S-mode delegation:

        .. code-block:: python

            from riescue import Conf, FeatMgr, TrapContext

            def my_illegal_handler(ctx: TrapContext) -> str:
                return f\"\"\"
                    csrr t0, {ctx.xepc}
                    addi t0, t0, 4            # skip the faulting 32-bit instruction
                    csrw {ctx.xepc}, t0
                    {ctx.xret}
                \"\"\"

            class MyConf(Conf):
                def add_hooks(self, featmgr: FeatMgr) -> None:
                    featmgr.register_default_exception_handler(2, "my_illegal_handler", my_illegal_handler)

            def setup() -> Conf:
                return MyConf()

        ECALL causes (8, 9, 10, 11 — ``ECALL_FROM_USER``/``SUPER``/``VS``/``MACHINE``) are
        reserved for OS syscall dispatch and cannot be overridden; attempting to register
        one raises ``ValueError``.

        Overrides bypass the framework's ``check_excp`` validation for the given cause;
        handlers are responsible for any validation they wish to enforce.

        Called from :meth:`riescue.dtest_framework.config.conf.Conf.add_hooks`.

        :param cause: Synchronous exception cause number (e.g. 2 for illegal instruction,
            3 for breakpoint, 13 for load page fault). Causes 8–11 are reserved.
        :param label: Assembly label for the handler (must be unique in the test).
        :param assembly: Callable ``(ctx: TrapContext) -> str`` returning the handler body.
            Do **not** hard-code ``mret``/``mepc`` etc.; use ``ctx.xret`` / ``ctx.xepc`` instead.
        :raises ValueError: if ``cause`` is a reserved ECALL cause (8–11).
        """
        _RESERVED_ECALL_CAUSES = {8, 9, 10, 11}  # ECALL_FROM_USER/SUPER/VS/MACHINE
        if cause in _RESERVED_ECALL_CAUSES:
            raise ValueError(f"register_default_exception_handler: cause {cause} is reserved for OS ecall " f"dispatch and cannot be overridden (reserved causes: {sorted(_RESERVED_ECALL_CAUSES)})")
        if cause in self.exception_handler_overrides:
            existing_label = self.exception_handler_overrides[cause][0]
            log.warning(f"register_default_exception_handler: cause {cause} already has handler " f"'{existing_label}', overwriting with '{label}'")
        self.exception_handler_overrides[cause] = (label, assembly)

    def register_hook(self, hook_point: RV.HookPoint, hook: Hookable):
        """
        Register a hook for a given hook point
        Multiple hooks can be registered for the same hook point. The order of hooks registered is preserved.

        :param hook_point: The :py:class:`riescue.lib.enums.HookPoint` enum value to register the hook.
        :param hook: Callable hook function to register; returns a string of assembly code

        .. code-block:: python

            def hook(featmgr: FeatMgr) -> str:
                return "nop"
            featmgr.register_hook(RV.HookPoint.PRE_PASS, hook)

        """
        self.hooks[hook_point].append(hook)

    def call_hook(self, hook_point: RV.HookPoint) -> str:
        """Get a hook for a given hook point"""
        if hook_point not in self.hooks:
            log.debug(f"Hook point {hook_point} was not registered")
            return ""
        else:
            return "\n".join([hook(self) for hook in self.hooks[hook_point]])


def gstage_active(featmgr: FeatMgr) -> bool:
    "Virtualized with a G-stage on: GPAs are drawn apart from HPAs and the VS maps walk G maps."
    return featmgr.env == RV.RiscvTestEnv.TEST_ENV_VIRTUALIZED and featmgr.paging_g_mode != RV.RiscvPagingModes.DISABLE


def bare_vs_over_gstage(featmgr: FeatMgr) -> bool:
    "Virtualized with a bare VS-stage over an active G-stage: section VMAs are GPAs, LMAs are HPAs."
    return gstage_active(featmgr) and featmgr.paging_mode == RV.RiscvPagingModes.DISABLE
