# SPDX-FileCopyrightText: © 2025 Tenstorrent AI ULC
# SPDX-License-Identifier: Apache-2.0

import re
import io
import logging
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Tuple
import copy

import riescue.riemap.addrgen as addrgen
import riescue.riemap.resolve as resolve
import riescue.lib.common as common
import riescue.lib.enums as RV
from riescue.dtest_framework.runtime.rand_mem_breakpoint import apply as apply_rand_mem_breakpoint
from riescue.dtest_framework.runtime.tb_trigger_points import apply as apply_tb_trigger_points
from riescue.dtest_framework.runtime.rand_mem_breakpoint import apply_icount_park as apply_rand_mem_icount_park
from riescue.dtest_framework.runtime.selfcheck import SELFCHECK_CHECKSUM_SIZE
from riescue.dtest_framework.runtime.test_execution_logger import TEST_EXECUTION_DATA_PER_HART_SIZE
from riescue.lib.address import Address
from riescue.lib.numgen import NumGen
from riescue.lib.rand import RandNum
from riescue.dtest_framework.runtime.debug_rom import DEFAULT_DEBUG_ROM_SIZE
from riescue.dtest_framework.pool import Pool, PageInfo, gpa_equate_name, phys_equate_name
from riescue.dtest_framework.page_maps import declare_page_maps
from riescue.dtest_framework.parser import PmaInfo, ParsedPageMapping, ParsedRandomAddress, Parser, ParsedRandomData, pte_key_name, pte_option_suffix
from riescue.dtest_framework.lib.pma.attrs import PmaAttrs, PmaKind, from_label, to_label
from riescue.dtest_framework.lib.pma.entries import EntryKind, Fixed, Masked, SlotState
from riescue.riemap.domains import DomainConflict, DomainPlan, NeedFailure
from riescue.riemap.labels import Cube
from riescue.riemap.errors import RieMapError
from riescue.riemap.addrgen.types import ExcludedRegion
from riescue.dtest_framework.lib.pma.fixed_map import fixed_regions
from riescue.dtest_framework.lib.pma.request import PmaUnsupportedError, by_preference, compile_keys, configured_attrs
from riescue.dtest_framework.lib.pmp import PMP_SPACE, PmpInfo, PmpRegion, pmp_legal_labels
from riescue.dtest_framework.lib.attr_region import AttrDomains, RegionOption, RegionShare
from riescue.dtest_framework.config import FeatMgr
from riescue.dtest_framework.config.featmanager import bare_vs_over_gstage, gstage_active
from riescue.dtest_framework.config.pma_config import MAX_PMA_REGIONS
from riescue.dtest_framework.generator.pt_request_builder import build_page_tables, MAX_GLEAF_PIECES, pte_pma_frames, pte_root_target, SectionAddr, SectionSpec, _Placement
from riescue.dtest_framework.lib.pma_generator import PmaGenerator, PmaRandomizer
from riescue.dtest_framework.generator.assembly_writer import AssemblyWriter
from riescue.dtest_framework.artifacts import GeneratedFiles
from riescue.riemap.memory import IoRange
from riescue.riemap.request import AttrDomain, Host, MemoryRegion, Need

log = logging.getLogger(__name__)


def pma_fixed_region_name(range_name: str) -> str:
    """The PMA region name a fixed memory-map window is published under (``pma_<range name>``)."""
    return f"pma_{range_name}"


class Generator:
    """
    This module interfaces with pool and configurator modules to generate
    1. Randomized Data
    2. Randomized Addresses.
    3. Resolve Page mappings.
    4. Processes init_mem constructs.
    """

    def __init__(self, rng: RandNum, pool: Pool, featmgr: FeatMgr, run_dir=Path.cwd()) -> None:
        self.pool = pool
        self.rng = rng
        self.featmgr = featmgr
        # ;#debug_block() switches debug mode on; the ROM then needs an address from cpuconfig or the CLI
        if self.pool.get_parsed_debug_blocks():
            self.featmgr.debug_mode = True
            if self.featmgr.debug_rom_address is None:
                raise ValueError(";#debug_block() needs a debug ROM address: set mmap.io.debug_rom.address in the cpu config")
        if self.featmgr.debug_mode and self.featmgr.debug_rom_size is None:
            self.featmgr.debug_rom_size = DEFAULT_DEBUG_ROM_SIZE
        self.numgen = NumGen(self.rng)
        self.numgen.default_genops()

        # PMA region names owned by fixed memory-map windows; exempt from carve-out mask randomization
        self._pma_fixed_region_names: set[str] = set()

        self.run_dir = run_dir
        self.writer = AssemblyWriter(rng=self.rng, pool=self.pool, run_dir=self.run_dir, featmgr=self.featmgr)

        # Set MISA bits based on enabled features
        self.misa_bits = self.featmgr.get_misa_bits()

        # Output files (excludes inc files)
        self.testname = self.pool.testname
        self.linker_script = self.run_dir / f"{self.pool.testname}.ld"

        # Default sections
        self.os_code_sections = ["runtime"]
        self.os_data_sections = ["os_data", "hart_context"]
        add_selfcheck_section = self.featmgr.selfcheck
        if add_selfcheck_section:
            self.os_data_sections.append("selfcheck_data")
        if self.featmgr.log_test_execution:
            self.os_data_sections.append("test_execution_data")
        self.io_sections = ["io_htif"]  # IO sections to be added
        if self.featmgr.io_maplic_addr is not None:
            self.io_sections.append("maplic")
        if self.featmgr.io_saplic_addr is not None:
            self.io_sections.append("saplic")
        if self.featmgr.io_imsic_mfile_addr is not None:
            self.io_sections.append("imsic_mfile")
        if self.featmgr.io_imsic_sfile_addr is not None:
            self.io_sections.append("imsic_sfile")
        # Debug ROM: untranslated physical window, linked at its address without a page mapping
        self.debug_rom_sections: list[str] = []
        if self.featmgr.debug_mode and self.featmgr.debug_rom_address is not None and self.featmgr.debug_rom_size is not None:
            self.debug_rom_sections.append("debug_rom")
            if self.featmgr.debug_rom_data_address is not None:
                self.debug_rom_sections.append("debug_rom_data")

        memory = featmgr.memory

        # Setup PMAs and PMP regions
        self.pool.pmp_regions.xlen = featmgr.xlen
        self.pool.pmp_regions.granule = featmgr.pmp_granule
        assert featmgr.pma_entries is not None
        self._pma_space = featmgr.pma_entries.space
        self._pma_legal = by_preference(featmgr.pma_entries.legal_labels(), self._pma_space)
        requested = any(parsed_addr.in_pma for parsed_addr in self.pool.get_parsed_addrs().values()) or any(ppm.pte_pma for ppm in self.pool.get_raw_parsed_page_mappings())
        if featmgr.pma_entries_from_conf and requested:
            featmgr.needs_pma = True  # the core was described for this run, so a pma_* request is programmed
        map_attrs = {id(region.source): region.attrs for region in fixed_regions(memory, self._pma_space)}
        for range in memory.dram_ranges:
            self.pool.pma_regions.add_region(range.start, range.size, map_attrs[id(range)])
            self.pool.pmp_regions.add_region(range.start, range.size)

        for range in memory.secure_ranges:
            self.pool.pma_regions.add_region(range.start, range.size, map_attrs[id(range)])

            # Since this secure region, we need to set bit-55 to 1 for PMP entries only
            self.pool.pmp_regions.add_region(range.start, range.size, secure=True)

        # Memory-map ranges with pma_randomization: false. Named after the range so the test reaches the
        # window through pma_<name>_base/_size/_end, and so decoys never shadow it.
        for range in memory.pma_fixed_ranges:
            name = pma_fixed_region_name(range.name)
            # On a hardwired map the window already has its attributes and takes no entry
            kind = EntryKind.REQUESTED if featmgr.pma_entries.program_memory_map else EntryKind.MEMORY_MAP
            self.pool.pma_regions.add_entry(PmaInfo(pma_name=name, pma_address=range.start, pma_size=range.size, attrs=map_attrs[id(range)], kind=kind))
            self._pma_fixed_region_names.add(name)

        for range in memory.io_ranges + memory.reserved_ranges:
            self.pool.pma_regions.add_region(range.start, range.size, map_attrs[id(range)])
            if isinstance(range, IoRange) and (range.name == "htif" or range in memory.io_ranges):
                self.pool.pmp_regions.add_region(range.start, range.size)

        for range in memory.custom_ranges:
            self.pool.pmp_regions.add_region(range.start, range.size)
            if id(range) in map_attrs:
                self.pool.pma_regions.add_region(range.start, range.size, map_attrs[id(range)])

        # An alias shows another range's storage: nothing is placed through it, so its bytes are never handed out twice
        all_ranges = (*memory.dram_ranges, *memory.io_ranges, *memory.secure_ranges, *memory.pma_fixed_ranges, *memory.reserved_ranges, *memory.custom_ranges)
        self._alias_spans = [(r.start, r.start + r.size) for r in all_ranges if r.alias_of]
        self._alias_exclusions = [ExcludedRegion.from_interval(lo, hi) for lo, hi in self._alias_spans]
        self.pool.alias_exclusions[:] = self._alias_exclusions

        # Set the linear and physical address bits
        self.linear_addr_bits = RV.RiscvPagingModes.linear_addr_bits(self.featmgr.paging_mode)
        # Set linear address bits in feature manager
        self.featmgr.linear_addr_bits = self.linear_addr_bits
        log.debug(f"Using linear address bits: {self.linear_addr_bits}")

        # Physical address bits. HPAs are not GPAs, so the G-stage input width does not cap them.
        self.physical_addr_bits = RV.RiscvPagingModes.physical_addr_bits(self.featmgr.paging_mode)
        # RV32 addresses and ELF32 load addresses are 32 bits wide
        if self.featmgr.xlen == RV.Xlen.XLEN32:
            self.linear_addr_bits = min(self.linear_addr_bits, 32)
            self.featmgr.linear_addr_bits = self.linear_addr_bits
            self.physical_addr_bits = min(self.physical_addr_bits, 32)
        # Set physical address bits in feature manager
        self.featmgr.physical_addr_bits = self.physical_addr_bits
        log.debug(f"Using physical address bits: {self.physical_addr_bits}")

        self._generate_pma_from_config(memory)

        # Generate randomized decoy PMA regions (no-op unless enable_pma_randomization)
        self._generate_random_pma_regions(memory)

        # The PMA and PMP domains RieMap resolves every pma_* / pmp_* request in
        self.domains = self._attr_domains(memory)
        self._declare_addr_needs()

        self.addrgen = addrgen.AddrGen(
            self.rng,
            memory,
            self.featmgr.addrgen_limit_indices,
            self.featmgr.addrgen_limit_way_predictor_multihit,
            excluded_regions=self.pool.pma_random_exclusions,  # decoys: generated addresses must avoid these
        )
        for alias in self._alias_exclusions:
            self.addrgen.exclude_region(alias)

    def _generate_pma_from_config(self, memory) -> None:
        """Place the cpuconfig ``mmap.pma.regions`` and add them to the pool."""
        pma_config = None
        if hasattr(self.featmgr, "cpu_config") and self.featmgr.cpu_config:
            pma_config = self.featmgr.cpu_config.pma_config
        if not (pma_config and pma_config.regions):
            return

        generated_regions = PmaGenerator(pma_config, memory, self.rng, self._pma_space, self._configured_attrs).generate_all()

        for pma_info in generated_regions:
            self.pool.pma_regions.add_entry(pma_info)
            log.info(f"Generated PMA region: {pma_info.pma_name} at 0x{pma_info.pma_address:x}, " f"size 0x{pma_info.pma_size:x}, kind={pma_info.attrs.kind.value}")

        total_regions = len(self.pool.pma_regions.consolidated_entries())
        if total_regions > pma_config.max_regions:
            log.warning(f"Total PMA regions ({total_regions}) exceeds max_regions limit ({pma_config.max_regions}). " f"Some regions may not be used.")

    def _generate_random_pma_regions(self, memory) -> None:
        """
        Generate randomized decoy PMA regions when enable_pma_randomization is set.

        Decoys are placed anywhere below 2^physical_addr_bits except fixed/known windows; generated
        addresses avoid them via the AddrGen exclusion list, and the loader emits them at higher
        priority than the memory-map regions so they are live under first-match-wins.

        :param memory: Memory configuration object
        """
        if not self.featmgr.enable_pma_randomization or not self._pma_legal:
            return  # keep zero rng draws when disabled; a core with no settable attributes has no decoys

        blocked = self._fixed_blocked_intervals(memory)
        for region in self.pool.pma_regions.consolidated_entries(merge_named=False):
            if region.pma_name.startswith("pma_"):
                blocked.append((region.pma_address, region.get_end_address()))

        randomizer = self._pma_randomizer(self.featmgr.pma_random_mask_pct)
        self.pool.extend_pma_random_regions(randomizer.generate(self.featmgr.pma_random_regions, blocked))
        log.info(f"Generated {len(self.pool.pma_random_regions)} randomized decoy PMA regions")

    def _pma_randomizer(self, mask_pct: int) -> PmaRandomizer:
        entries = self.featmgr.pma_entries
        assert entries is not None
        maskable = any(isinstance(shape, Masked) and shape.free_mask for slot in entries.slots.values() if slot.state is SlotState.RW for shape in slot.shapes)
        legal = [from_label(label, self._pma_space) for label in self._pma_legal]
        return PmaRandomizer(self.rng, mask_pct, self.physical_addr_bits, legal=legal, maskable=maskable)

    def _configured_attrs(self, attributes: Mapping[str, Any], source: str) -> PmaAttrs:
        return configured_attrs(attributes, self._pma_legal, self._pma_space, source)

    def _fixed_blocked_intervals(self, memory) -> "list[tuple[int, int]]":
        """
        Collect every fixed/known physical [start, end) interval decoys and masks must avoid.

        :param memory: Memory configuration object
        :return: List of blocked intervals (secure/reserved/custom/fixed, reset_pc, IO windows, fixed addrs)
        """
        blocked: list[tuple[int, int]] = []
        for mem_range in memory.secure_ranges + memory.reserved_ranges + memory.custom_ranges + memory.pma_fixed_ranges:
            blocked.append((mem_range.start, mem_range.start + mem_range.size))
        blocked.append((self.featmgr.reset_pc, self.featmgr.reset_pc + 0x100_0000))
        for io_addr, io_size in (
            (self.featmgr.io_htif_addr, 0x1000),
            (self.featmgr.io_imsic_mfile_addr, 0x10_0000),
            (self.featmgr.io_imsic_sfile_addr, 0x10_0000),
            (self.featmgr.io_imsic_vsfile_addr, 0x10_0000),
            (self.featmgr.io_maplic_addr, self.featmgr.io_maplic_size or 0x10_0000),
            (self.featmgr.io_saplic_addr, self.featmgr.io_saplic_size or 0x10_0000),
            (self.featmgr.debug_rom_address, self.featmgr.debug_rom_size or 0x1000),
            (self.featmgr.debug_rom_data_address, self.featmgr.debug_rom_data_size or 0x1000),
        ):
            if io_addr is not None:
                blocked.append((io_addr, io_addr + io_size))
        for parsed_addr in self.pool.get_parsed_addrs().values():
            if parsed_addr.fixed_addr is not None:
                blocked.append((parsed_addr.fixed_addr, parsed_addr.fixed_addr + max(parsed_addr.size or 0, 0x1000)))
        for parsed_res_mem in self.pool.get_parsed_res_mems().values():
            start = int(parsed_res_mem.start_addr, 16) if common.is_hex_number(parsed_res_mem.start_addr) else int(parsed_res_mem.start_addr)
            blocked.append((start, start + parsed_res_mem.size))
        for page_mapping in self.pool.get_parsed_page_mappings().values():
            if page_mapping.phys_addr_specified:
                phys_addr = int(page_mapping.phys_addr, 0)
                blocked.append((phys_addr, phys_addr + (page_mapping.phys_address_size or 0x1000)))
        return blocked

    def _apply_carveout_masks(self) -> None:
        """
        Randomly mask named pma_* carve-out regions; force masks on pma_masked=1 regions.

        A masked region still matches its own NAPOT base window (mask bits sit above the size),
        so pages placed inside keep their attributes while whisper's masked-compare matching is
        exercised on every access. Scattered windows are safety-checked against every foreign
        allocation; masked regions are registered with addrgen so later page-table allocation
        avoids their windows. Runs after all test allocations, before writer.write().
        """
        if not self.featmgr.enable_pma_randomization:
            return  # keep zero rng draws when disabled

        carveouts = [
            r for r in self.pool.pma_regions.consolidated_entries(merge_named=False) if r.pma_name.startswith("pma_") and r.pma_name not in self._pma_fixed_region_names and r.pma_address != 0
        ]
        if not carveouts:
            return

        blocked = self._fixed_blocked_intervals(self.featmgr.memory)
        blocked.extend(self.addrgen.allocated_physical_intervals())
        blocked.extend((decoy.pma_address, decoy.get_end_address()) for decoy in self.pool.pma_random_regions)

        randomizer = self._pma_randomizer(self.featmgr.pma_carveout_mask_pct)
        for region in carveouts:
            # Clip the region's own span out of every interval: every mask matches its own base
            # window, so an interval overlapping the span (e.g. the addrgen cluster run that
            # contains the carveout's own allocation) would otherwise veto every candidate mask
            span_start, span_end = region.pma_address, region.get_end_address()
            blocked_other = []
            for start, end in blocked:
                if start < span_start:
                    blocked_other.append((start, min(end, span_start)))
                if end > span_end:
                    blocked_other.append((max(start, span_end), end))
            if region.pma_mask_requested:
                if not randomizer.apply_random_mask(region, blocked_other, force=True):
                    raise ValueError(
                        f"pma_masked region '{region.pma_name}' (base=0x{region.pma_address:x}, size=0x{region.pma_size:x}): "
                        f"no safe pmamask found after {randomizer.MASK_ATTEMPTS} random attempts and a single-bit sweep"
                    )
            else:
                randomizer.apply_random_mask(region, blocked_other)
            if region.pma_mask:
                self.addrgen.exclude_region(region.excluded_region())
                log.info(f"Masked carve-out region {region.pma_name}: mask=0x{region.pma_mask:x}")

    def _pma_host(self, region: "PmaInfo") -> Host:
        """An existing PMA region as a RieMap host; a masked region serves masked requests only."""
        fixed = MemoryRegion(size=region.pma_size, base=region.pma_address, align=0x1000 if region.pma_address % 0x1000 == 0 else 1)
        masked = region.pma_mask != 0 or region.pma_mask_requested
        return Host(region=fixed, label=self._pma_label(region), option=RegionOption.MASKED if masked else None, tag=region)

    def _slice_hosts(self, memory) -> List[Host]:
        """One settable host per free fixed slice, tagged with its entry index, in random order.

        A slice takes only attributes of the kind of memory under it: one over nothing has no page to give.
        """
        entries = self.featmgr.pma_entries
        assert entries is not None
        slices = [
            (index, slot.shapes[0].first + (index - indices.start) * slot.shapes[0].size, slot.shapes[0].size)
            for indices, slot in entries.slots.items()
            if slot.state is SlotState.RW and isinstance(slot.shapes[0], Fixed)
            for index in indices
        ]
        if len(slices) > 1:
            self.rng.shuffle(slices)
        hosts = []
        for index, base, size in slices:
            kinds = {kind for kind, ranges in ((PmaKind.MAIN, memory.dram_ranges), (PmaKind.IO, memory.io_ranges)) if any(r.start < base + size and base < r.start + r.size for r in ranges)}
            legal = tuple(label for label in self._pma_legal if from_label(label, self._pma_space).kind in kinds)
            if legal:
                hosts.append(Host(region=MemoryRegion(size=size, base=base, align=0x1000 if base % 0x1000 == 0 else 1), label=None, tag=index, legal=legal))
        return hosts

    def _attr_domains(self, memory) -> AttrDomains:
        """The PMA and PMP domains: what a new region may be, how many may be created, and the regions that exist.

        PMA hosts are offered as: the pool's regions by address, unmasked decoys (a masked one matches
        scattered windows), then the free fixed slices. A hardwired map offers its ranges as declared:
        a merged region would span addresses between them that the map does not have.
        """
        entries = self.featmgr.pma_entries
        assert entries is not None
        pool_regions = self.pool.pma_regions
        stored = pool_regions.consolidated_entries(merge_named=False) if entries.program_memory_map else sorted(pool_regions.entries(), key=lambda region: region.pma_address)
        regions = [region for region in stored if region.pma_size > 0]
        regions += [region for region in self.pool.pma_random_regions if region.pma_mask == 0]
        hosts = [self._pma_host(region) for region in regions if not any(lo <= region.pma_address and region.get_end_address() <= hi for lo, hi in self._alias_spans)]
        hosts += self._slice_hosts(memory)
        pma = AttrDomain(space=self._pma_space, legal=self._pma_legal, budget=max(self._pma_slots_left(), 0), min_region=self._pma_min_region(), hosts=tuple(hosts))
        pmp_budget = max(self._pmp_slots_left(), 0) if self.featmgr.setup_pmp else 0
        pmp = AttrDomain(space=PMP_SPACE, legal=pmp_legal_labels(), budget=pmp_budget, min_region=self.pool.pmp_regions.min_region())
        return AttrDomains(pma=pma, pmp=pmp)

    def _pmp_need(self, source: str, requested: PmpInfo, share: Optional[RegionShare], exact_size: Optional[int] = None) -> Need:
        """The PMP need for ``requested``'s permissions; raises when PMP is off or the size is below the grain."""
        if not self.featmgr.setup_pmp:
            raise ValueError(f"{source}: in_pmp / pmp_* need PMP, but PMP setup is off (setup_pmp=false or num_pmp_entries=0)")
        if exact_size is not None and exact_size < self.pool.pmp_regions.min_region():
            raise ValueError(f"{source}: pmp_size=0x{exact_size:x} is below the smallest PMP region 0x{self.pool.pmp_regions.min_region():x} (test_generation.pmp_granule={self.featmgr.pmp_granule})")
        return Need(cube=requested.cube(), exact_size=exact_size, share=share)

    def _declare_addr_needs(self) -> None:
        """Turn each address's ``pma_*`` / ``pmp_*`` keys into what it needs from the PMA and PMP domains.

        Addresses with equal needs share a region, except with paging disabled (VA == PA: every page
        anchors its own region). An explicit ``pma_size`` / ``pmp_size`` is an entry of exactly that
        size; the other side of such an address shares only with others like it.
        """
        for addr_name, parsed_addr in self.pool.get_parsed_addrs().items():
            if not (parsed_addr.in_pma or parsed_addr.in_pmp):
                continue
            source = f";#random_addr({addr_name})"
            if parsed_addr.fixed_addr is not None or parsed_addr.derive_from is not None:
                raise ValueError(f"{source}: pma_* / pmp_* keys place the address in a region, so they cannot be combined with a fixed or derived address")
            if parsed_addr.pma_masked and not self.featmgr.enable_pma_randomization:
                raise ValueError(f"random_addr {addr_name}: pma_masked=1 requires --enable_pma_randomization")
            share = None
            if self.featmgr.paging_mode != RV.RiscvPagingModes.DISABLE:
                share = RegionShare.SPAN_MEMBER if self._has_exact_size(parsed_addr) else RegionShare.MEMBER
            needs: Dict[AttrDomain, Need] = {}
            if parsed_addr.in_pma:
                option = RegionOption.MASKED if parsed_addr.pma_masked else None
                cube = self._unless_named(compile_keys(parsed_addr.pma_keys, self._pma_space, source), self._ACCESSIBLE)
                needs[self.domains.pma] = Need(cube=cube, exact_size=parsed_addr.exact_pma_size, share=share, option=option)
            if parsed_addr.in_pmp:
                assert parsed_addr.pmp_info is not None
                needs[self.domains.pmp] = self._pmp_need(source, parsed_addr.pmp_info, share, parsed_addr.exact_pmp_size)
            parsed_addr.needs = needs

    def _pma_label(self, region: "PmaInfo"):
        return to_label(region.attrs, self._pma_space, dict(region.attrs.custom))

    def _declare_pte_needs(self) -> None:
        """Turn every ``pma_*`` / ``pmp_*`` page-table key into the need of its frame (``ppm.pte_needs``).

        Runs once pagesizes are resolved, since which frames a page's walk has (and how
        big a VS frame is) follows them. Selectors resolve to the concrete frames of each
        map's walk; one naming none is skipped with a warning. A frame takes its symbolic
        selector's PMA attributes and PMP permissions, overlaid by a concrete ``_level`` /
        ``_glevel`` key's. Unset PMP permissions default to 1 (write to the resolved read).
        Frames with equal needs share one region.
        """
        for ppm in self.pool.get_parsed_page_mappings().values():
            keys = list(dict.fromkeys([*ppm.pte_pma, *ppm.pte_pmp]))
            if not keys:
                continue
            pagesize = ppm.final_pagesize or RV.RiscvPageSizes.S4KB
            map_names = self.pool.maps_for_mapping(ppm, self.featmgr.private_maps)
            walks = [pte_pma_frames(mode, g_mode, pagesize, ppm.gstage_vs_leaf_final_pagesize, ppm.gstage_vs_nonleaf_final_pagesize) for mode, g_mode in self._page_mapping_modes(map_names)]
            named = self._resolve_pte_frames(keys, walks)
            for key in keys:
                if not any(key in found for found in named.values()):
                    options = "/".join(f"{kind}_*{pte_option_suffix(key)}" for kind, requested in (("pma", ppm.pte_pma), ("pmp", ppm.pte_pmp)) if key in requested)
                    log.warning(f"page_mapping {ppm.lin_name}: {options} names no page-table frame of this {pagesize.name} page's walk; ignored")
            for frame, found in named.items():
                name = pte_key_name(frame)
                pma_attrs = {attr: value for key in found for attr, value in ppm.pte_pma.get(key, {}).items()}
                perms = {perm: value for key in found for perm, value in ppm.pte_pmp.get(key, {}).items()}
                needs: Dict[AttrDomain, Need] = {}
                if pma_attrs:
                    cube = compile_keys(pma_attrs, self._pma_space, f"page_mapping {ppm.lin_name}: pma_* for {name}")
                    needs[self.domains.pma] = Need(cube=self._unless_named(cube, self._WALKABLE), share=RegionShare.MEMBER)
                if perms:
                    read = perms.get("pmp_read", 1)
                    try:
                        pmp = PmpInfo(pmp_read=read, pmp_write=perms.get("pmp_write", read), pmp_execute=perms.get("pmp_execute", 1))
                    except ValueError as e:
                        raise ValueError(f"page_mapping {ppm.lin_name}: illegal pmp_* for {name}: {e}") from e
                    needs[self.domains.pmp] = self._pmp_need(f";#page_mapping({ppm.lin_name}) pmp_* {name}", pmp, RegionShare.MEMBER)
                ppm.pte_needs[frame] = needs
        self._draw_pte_in_pma()

    _WALKABLE = {"kind": [PmaKind.MAIN], "read": [True], "write": [True], "pt_read": [True], "pt_write": [True]}

    _ACCESSIBLE = {"read": [True], "write": [True]}

    def _unless_named(self, cube: Cube, defaults: Mapping[str, list]) -> Cube:
        """``cube`` narrowed to ``defaults`` (what a page, or a page-table walk, needs of its memory).

        Left alone when it names one of those attributes itself, or a kind the defaults exclude.
        """
        named = set(self._pma_space.constrained(cube)) - {"kind"}
        narrowed = tuple(a & b for a, b in zip(cube, self._pma_space.cube(defaults)))
        return cube if named & set(defaults) or not all(narrowed) else narrowed

    def _walk_needs(self, size: Optional[int] = None) -> Dict[AttrDomain, Need]:
        """What a page-table frame riding in a test's region needs of it: main memory a walk can read and update."""
        return {
            self.domains.pma: Need(cube=self._pma_space.cube(self._WALKABLE), size=size, join=True),
            self.domains.pmp: Need(cube=PMP_SPACE.cube({"read": [1], "write": [1]}), size=size, join=True),
        }

    def _map_modes(self, map_name: str) -> tuple:
        """``map_name``'s (paging mode, G-stage mode, G map name or None)."""
        gmap = self.pool.gstage_of(map_name)
        g_mode = gmap.paging_mode if gmap is not None else RV.RiscvPagingModes.DISABLE
        return self.pool.get_page_map(map_name).paging_mode, g_mode, gmap.name if gmap is not None else None

    def _draw_pte_in_pma(self) -> None:
        """``--pte_in_pma_pct``: let page-table frames no ``pma_*`` / ``pmp_*`` key names ride in the test's regions.

        Non-root first-stage frames draw once per ``lin_name=base+offset`` family (a fixed-VA mapping keeps default memory: RieMap
        cannot move it off a sharer that drew differently). G-stage frames draw once per G map and level:
        every VS frame sits at a GPA RieMap identity-maps, so their g-stage tables are shared by mappings
        that cannot move apart. Roots draw once per address space (``pool.pte_root_needs``).
        RieMap picks the region, among those it creates that a walk can read and update.
        """
        pct = self.featmgr.pte_in_pma_pct
        if not pct:
            return
        ppms = list(self.pool.get_parsed_page_mappings().values())
        keyed_roots = set()
        for ppm in ppms:
            for map_name in self.pool.maps_for_mapping(ppm, self.featmgr.private_maps):
                mode, g_mode, gmap = self._map_modes(map_name)
                keyed_roots.update(pte_root_target(key, map_name, gmap, mode, g_mode) for key in ppm.pte_needs)

        # ``lin_name=base+offset`` mappings sit a fixed offset above their base window, so a
        # family usually shares its level-1 (and higher) page-table frames with the base
        # mapping. First-stage frames draw once per family and declare the same need on every
        # member that walks the frame, so sharers of a frame never disagree on it. G-stage
        # frames draw once per G map and level (every VS frame sits at a GPA RieMap
        # identity-maps); fixed-VA mappings take only those shared g-stage draws.
        families: dict = {}
        for ppm in ppms:
            families.setdefault(self._pte_family_of(ppm), []).append(ppm)
        g_levels: dict = {}
        for members in families.values():
            drawn: dict = {}
            for ppm in members:
                fixed = self.pool.parsed_random_addr_exists(addr_name=ppm.lin_name) and self.pool.get_parsed_addr(ppm.lin_name).fixed_addr is not None
                pagesize = ppm.final_pagesize or RV.RiscvPageSizes.S4KB
                for map_name in self.pool.maps_for_mapping(ppm, self.featmgr.private_maps):
                    mode, g_mode, gmap = self._map_modes(map_name)
                    frames, _selectors = pte_pma_frames(mode, g_mode, pagesize, ppm.gstage_vs_leaf_final_pagesize, ppm.gstage_vs_nonleaf_final_pagesize)
                    for key in frames:
                        if key in ppm.pte_needs or pte_root_target(key, map_name, gmap, mode, g_mode) is not None:
                            continue
                        if key[1] is not None:
                            g_level = (gmap, key[1])
                        elif not fixed:
                            g_level = None
                        else:
                            continue
                        drawn.setdefault(key, (g_level, {}))[1][id(ppm)] = ppm
            for key, (g_level, owners) in drawn.items():
                if g_level is None:
                    hit = self.rng.with_probability_of(pct)
                else:
                    if g_level not in g_levels:
                        g_levels[g_level] = self.rng.with_probability_of(pct)
                    hit = g_levels[g_level]
                if hit:
                    for ppm in owners.values():
                        ppm.pte_needs[key] = self._walk_needs()

        roots: dict = {}
        for map_name in self.pool.first_stage_map_names():
            mode, g_mode, gmap = self._map_modes(map_name)
            if mode != RV.RiscvPagingModes.DISABLE:
                roots[(map_name, None)] = RV.RiscvPageSizes.S4KB
                if gmap is not None:
                    roots.update(((map_name, g), RV.RiscvPageSizes.S4KB) for g in range(RV.RiscvPagingModes.max_levels(g_mode) - 1))
            if gmap is not None:
                roots[(gmap, None)] = RV.RiscvPageSizes.S2MB
        for target, frame_size in roots.items():
            if target not in keyed_roots and self.rng.with_probability_of(pct):
                self.pool.pte_root_needs[target] = self._walk_needs(RV.RiscvPageSizes.memory(frame_size))

    def _pte_family_of(self, ppm) -> str:
        """Name of the allocation whose draw fixes ``ppm``'s VA: the base of a ``lin_name=base+offset``
        mapping, then up every ``derive_from`` link (a buddy page is derived from its source)."""
        name = ppm.lin_addr_link[0] if ppm.lin_addr_link is not None else ppm.lin_name
        seen = set()
        while name not in seen and self.pool.parsed_random_addr_exists(addr_name=name):
            seen.add(name)
            parent = self.pool.get_parsed_addr(name).derive_from
            if parent is None:
                break
            name = parent
        return name

    def _page_mapping_modes(self, map_names: list[str]) -> list:
        """The distinct (paging mode, G-stage mode) pairs of ``map_names`` (G mode DISABLE: single stage)."""
        modes = {}
        for map_name in map_names:
            gmap = self.pool.gstage_of(map_name)
            modes[(self.pool.get_page_map(map_name).paging_mode, gmap.paging_mode if gmap is not None else RV.RiscvPagingModes.DISABLE)] = None
        return list(modes)

    @staticmethod
    def _resolve_pte_frames(keys: list, walks: list) -> dict:
        """The concrete frames ``keys`` name across ``walks``: frame -> its keys, symbolic
        first, so a concrete key's attributes win."""
        named: dict = {}
        for frames, selectors in walks:
            for key in keys:
                for frame in selectors[key] if isinstance(key, str) else [key] if key in frames else []:
                    named.setdefault(frame, {})[key] = None
        return {frame: sorted(found, key=lambda k: not isinstance(k, str)) for frame, found in named.items()}

    def _max_pma_regions(self) -> int:
        "The configured cap on regions in the pool"
        pma_config = self.featmgr.cpu_config.pma_config if self.featmgr.cpu_config else None
        return pma_config.max_regions if pma_config else MAX_PMA_REGIONS

    def _creatable_entries(self) -> int:
        "Programmable entries a new region can take: every RW entry that is not a fixed slice"
        entries = self.featmgr.pma_entries
        assert entries is not None
        return sum(len(indices) for indices, slot in entries.slots.items() if slot.state is SlotState.RW and not isinstance(slot.shapes[0], Fixed))

    def _pma_entries_used(self, merge_named: bool = True) -> int:
        "Pool regions that will take one of the creatable entries"
        entries = self.featmgr.pma_entries
        assert entries is not None
        regions = [r for r in self.pool.pma_regions.consolidated_entries(merge_named=merge_named) if r.entry_index is None]
        if entries.program_memory_map:
            return len(regions)
        return sum(1 for r in regions if r.kind is EntryKind.REQUESTED)

    def _pma_slots_left(self) -> int:
        """PMA entries free for a new region. None is free when the fixed memory map outranks the entries: a new one could not take effect."""
        entries = self.featmgr.pma_entries
        assert entries is not None
        if entries.fixed_wins and not entries.program_memory_map:
            return 0
        by_cap = self._max_pma_regions() - len(self.pool.pma_regions.consolidated_entries())
        return min(by_cap, self._creatable_entries() - self._pma_entries_used())

    def _pma_min_region(self) -> int:
        "The smallest region a programmable entry can match"
        entries = self.featmgr.pma_entries
        assert entries is not None
        sizes = [
            shape.min_size if isinstance(shape, Masked) else shape.granule for slot in entries.slots.values() if slot.state is SlotState.RW for shape in slot.shapes if not isinstance(shape, Fixed)
        ]
        return max(min(sizes, default=0x1000), 0x1000)

    def _pmp_slots_left(self) -> int:
        """PMP entries free for a requested region: less the loader catchalls and the pool."""
        catchall = self.featmgr.pmp_catchall and not self.featmgr.secure_mode
        reserved = len(PmpRegion.catchall_entries(self.featmgr.num_pmp_entries, catchall))
        used = self.pool.pmp_regions.entry_count(self.featmgr.pmp_programs_memory_map())
        return self.featmgr.num_pmp_entries - reserved - used

    @staticmethod
    def _has_exact_size(parsed_addr: ParsedRandomAddress) -> bool:
        return parsed_addr.exact_pma_size is not None or parsed_addr.exact_pmp_size is not None

    def _truncate_decoys(self, plan: DomainPlan) -> None:
        """Drop the randomized decoys that will not be programmed, before RieMap draws an address.

        ``loader.setup_pma`` truncates decoys to the entries left after everything else
        (``loader.decoy_pma_budget``); one it would drop must not veto a placement here. The
        entries taken are the pool's regions plus the regions ``plan`` creates. A decoy that
        hosts a request is kept: dropping it would leave its pages unprogrammed.
        """
        if not self.featmgr.enable_pma_randomization:
            return
        budget = max(self._creatable_entries() - self._pma_entries_used(merge_named=False) - plan.created(self.domains.pma), 0)
        if budget < len(self.pool.pma_random_regions):
            log.warning(f"PMA randomization: projecting decoys {len(self.pool.pma_random_regions)} -> {budget} to fit before RieMap allocation")
            hosts = [planned.host.tag for planned in plan.domain_regions(self.domains.pma) if planned.host is not None]
            adopted = [decoy for decoy in self.pool.pma_random_regions if any(decoy is tag for tag in hosts)]
            self.pool.truncate_pma_random_regions(budget, keep=adopted)

    def _unserved_need(self, error: DomainConflict) -> ValueError:
        """A RieMap need no region can serve, as the error of the directive that asked."""
        source = error.context.get("directive", "a pma_* / pmp_* request")
        if "frame" in error.context:
            source += f" {'pmp_*' if error.domain is self.domains.pmp else 'pma_*'} {error.context['frame']}"
        if error.domain is self.domains.pmp:
            return ValueError(f"{source}: no PMP entry left for its region (num_pmp_entries={self.featmgr.num_pmp_entries}, {len(self.pool.pmp_regions)} memory-map entries)")
        entries = self.featmgr.pma_entries
        assert entries is not None
        wanted = self._pma_space.describe(error.need.cube)
        if error.failure is NeedFailure.CONTRADICTION:
            return PmaUnsupportedError(f"{source}: the request contradicts itself on {', '.join(error.fields)}")
        if error.failure is NeedFailure.NO_LABEL:
            blocked = f"the requested {', '.join(error.fields)}" if error.fields else "this combination of attributes"
            return PmaUnsupportedError(f"{source}: no existing region has {wanted}, and no programmable entry can take {blocked}")
        if error.need.exact_size is not None:
            return PmaUnsupportedError(f"{source}: no existing region is exactly 0x{error.need.exact_size:x} bytes with {wanted}, and no PMA entry is left to create one")
        if entries.fixed_wins:
            return PmaUnsupportedError(f"{source}: no existing region has {wanted} with room, and the fixed memory map outranks any entry")
        return PmaUnsupportedError(f"{source}: no existing region has {wanted} with room, and no PMA entry is left to create one")

    def generate(self, file_in: Path, generated_files: GeneratedFiles):
        """
        Generate random data, randomize addresses, create page mappings, reserve memory, and write all files
        """
        # Apply --rand_mem_breakpoint_pct against the pool of addresses supplied
        # via ;#rand_mem_breakpoint_pool directives. No-op when the switch is 0
        # or the pool is empty. Must run before writer.write() so the registered
        # hook + default exception handler are visible to asm emission.
        icount_slot_claimed = apply_rand_mem_breakpoint(self.featmgr, self.pool, self.rng)

        # --rand_mem_icount_park_pct is a separate gate: it only touches the icount trigger slot,
        # needs no address pool and registers no handler, so it applies whether or not the watchpoint
        # feature above rolled true. It stands down when that feature already claimed the slot.
        # Same ordering requirement -- must precede writer.write().
        apply_rand_mem_icount_park(self.featmgr, self.pool, self.rng, icount_slot_claimed=icount_slot_claimed)

        # --tb_trigger_pcs / _loads / _stores: single-shot triggers on addresses the testbench provides at
        # run time. Same ordering requirement -- must precede writer.write().
        apply_tb_trigger_points(self.featmgr, self.pool)

        # The order of calling following functions is very important, please do not change
        # unless you know what you are doing
        self.add_page_maps()
        self.process_raw_parsed_page_mappings()
        self.generate_data()
        self.generate_sections()
        self.handle_res_mem()
        self.allocate_via_riemap()
        self.generate_init_mem()
        # allocate_via_riemap already ran (RieMap owns page-table allocation, not
        # writer.write()); carve-out masks are chosen against those already-placed PT
        # intervals, read back into addrgen during allocate_via_riemap's read-back.
        self._apply_carveout_masks()

        self.writer.write(rasm=file_in, generated_files=generated_files)

    def generate_data(self):
        for name, random_data in self.pool.get_parsed_data().items():
            data_type = random_data.type
            rand_val = 0
            if "bits" in data_type:
                num_bits = int(re.findall(r"bits(\d+)", data_type)[0])
                or_mask = random_data.or_mask & (2**num_bits - 1)
                if num_bits == 1:
                    rand_val = (self.rng.get_rand_bits(1) & random_data.and_mask) | or_mask
                else:
                    rand_val = (self.rng.random_in_bitrange(1, num_bits - 1) & random_data.and_mask) | or_mask
            elif "fp" in data_type or "int" in data_type:
                rand_val = self.numgen.rand_num(RV.DataType[data_type.upper()])
            self.pool.add_random_datum(random_data.name, rand_val)

    def handle_res_mem(self):
        for name, parsed_res_mem in self.pool.get_parsed_res_mems().items():
            address = 0
            if common.is_hex_number(parsed_res_mem.start_addr):
                address = int(parsed_res_mem.start_addr, 16)
            else:
                address = int(parsed_res_mem.start_addr)
            size = parsed_res_mem.size

            addr_type = RV.AddressType.LINEAR
            if parsed_res_mem.addr_type == "linear":
                pass
            elif parsed_res_mem.addr_type == "physical":
                addr_type = RV.AddressType.PHYSICAL
            else:
                # TODO: Raise an error here, also add 'memory' support above
                pass

            self.addrgen.reserve_memory(address_type=addr_type, start_address=address, size=size)

    def _page_maps_are_os_shared(self, page_maps: list[str]) -> bool:
        return len(page_maps) == 0 or all(self.pool.is_os_shared_map(pm) for pm in page_maps)

    def add_page_maps(self):
        """Declare the test's page maps (see :func:`declare_page_maps`): RiescueD's lightweight
        ``PageMapInfo`` records, whose ``sptbr`` is filled from RieMap's ``AllocationResult``."""
        referenced = dict.fromkeys(name for ppm in self.pool.get_raw_parsed_page_mappings() for name in ppm.page_maps)
        referenced.update(dict.fromkeys(name for ppm in self.pool.get_parsed_page_mappings().values() for name in ppm.page_maps))
        self.pool.page_maps.clear()
        for map_inst in declare_page_maps(self.featmgr, self.pool.get_parsed_page_maps(), referenced):
            self.pool.add_page_map(map_instance=map_inst)

    def canonicalize_lin_addr(self, lin_addr):
        """
        Canonicalize the linear address to the correct size
        """
        if self.featmgr.paging_mode == RV.RiscvPagingModes.DISABLE:
            return lin_addr
        else:
            # Check if the top bit is set for lin_addr
            if common.bitn(lin_addr, self.linear_addr_bits - 1) == 1:
                # Set the top bits for the canonical address
                canon_mask = (1 << (64 - self.linear_addr_bits)) - 1
                log.debug("canonicalizing: %x, %x", lin_addr, canon_mask)
                return lin_addr | (canon_mask << self.linear_addr_bits)

        return lin_addr

    def randomize_pagesize(self, page_mapping):
        """
        Randomize the page size for the given page mapping. Also calculate memory needed for the
        selected pagesize
        """
        # Log entering this function with page_mapping information
        log.debug("Handling page: %s", page_mapping)
        g_mode = self._gstage_mode_of(page_mapping)

        # If the paging is disabled, we don't need to do anything with the pagesize
        if self.featmgr.paging_mode == RV.RiscvPagingModes.DISABLE and g_mode == RV.RiscvPagingModes.DISABLE:
            return

        addr_size = 0x1000  # Default to 4KB
        final_pagesize = RV.RiscvPageSizes.S4KB

        log.debug("Page: %s", page_mapping.lin_name)
        lin_name = page_mapping.lin_name
        if self.pool.random_addr_exists(addr_name=lin_name):
            # If size specified for the linear address then use that as default
            addr_size = self.pool.get_random_addr(addr_name=lin_name).size

        # Check what pagesizes are specified and pick one and set the address size
        # Generally, we want to use main paging mode, but in virtualization if vs-stage is BARE then use g-mode paging
        # paging_mode = self.featmgr.paging_mode
        # if self.featmgr.env == RV.RiscvTestEnv.TEST_ENV_VIRTUALIZED and g_mode != RV.RiscvPagingModes.DISABLE:
        #     if self.featmgr.paging_mode == RV.RiscvPagingModes.DISABLE:
        #         paging_mode = g_mode
        # valid_pagesizes = RV.RiscvPagingModes.supported_pagesizes(paging_mode)
        # valid_fixed_pagesizes_str = [f'{str(x).lower()}page' for x in valid_pagesizes]
        # specified_pagesizes = page_mapping.pagesizes
        # log.debug(f'specified_ps {lin_name}: {specified_pagesizes}, {valid_pagesizes}')
        # # if not RV.RiscvPageSizes.256TB in specified_pagesizes:
        # if not '256tb' in specified_pagesizes:
        #     # Remove 256TB from the randomized pagesizes
        #     if RV.RiscvPageSizes.S256TB in valid_pagesizes:
        #         # Delete 256TB from valid_pagesizes
        #         valid_pagesizes.remove(RV.RiscvPageSizes.S256TB)
        # allowed_pagesizes = dict()
        # # Find out if any of the _<pagesize>page specified
        # for pagesize in specified_pagesizes:
        #     matching = [s for s in valid_fixed_pagesizes_str if pagesize in s]
        #     if matching:
        #         selected_pagesize = RV.RiscvPageSizes['S' + matching[0][:-4].upper()]
        #         allowed_pagesizes[selected_pagesize] = RV.RiscvPageSizes.weights(selected_pagesize)

        # # If we found any pagesizes then pick one
        # if allowed_pagesizes and any(choice_weight > 0 for choice_weight in allowed_pagesizes.values()):
        #     log.debug(f'allowed_ps: {allowed_pagesizes}')
        #     final_pagesize = self.rng.random_choice_weighted(allowed_pagesizes)
        #     addr_size = RV.RiscvPageSizes.memory(final_pagesize)
        # else:
        #     valid_pagesizes_weighted = {pagesize:RV.RiscvPageSizes.weights(pagesize) for pagesize in valid_pagesizes}
        #     final_pagesize = self.rng.random_choice_weighted(valid_pagesizes_weighted)
        #     addr_size = RV.RiscvPageSizes.memory(final_pagesize)
        # addr_mask = RV.RiscvPageSizes.address_mask(final_pagesize)

        specified_pagesizes = page_mapping.pagesizes
        log.debug("lin_name: %s, specified_pagesizes: %s", lin_name, specified_pagesizes)
        # A forced g-stage pointer PTE must not be the g-stage root: that one PTE spans all of
        # low memory, so every other GPA beneath it (shared VS tables, code) would fault too.
        exclude_largest_gstage = g_mode != RV.RiscvPagingModes.DISABLE and self._has_gstage_nonleaf_constraints(page_mapping)
        (final_pagesize, addr_size, addr_mask) = self.pick_pagesize(
            specified_pagesizes=specified_pagesizes,
            paging_mode=self.featmgr.paging_mode,
            page_mapping=page_mapping,
            exclude_largest=self._has_vs_nonleaf_constraints(page_mapping) or page_mapping.modify_nonleaf_pt,
            exclude_after_bump=(bool(page_mapping.modify_leaf_pt) and g_mode != RV.RiscvPagingModes.DISABLE) or exclude_largest_gstage,
            bump_mode=g_mode if g_mode != RV.RiscvPagingModes.DISABLE else None,
        )
        log.debug("lin_name: %s, final_pagesize: %s, addr_size: %x, addr_mask: %x", lin_name, final_pagesize, addr_size, addr_mask)

        if g_mode != RV.RiscvPagingModes.DISABLE:
            if not page_mapping.gstage_vs_leaf_pagesizes:
                if self.featmgr.paging_mode == RV.RiscvPagingModes.DISABLE:
                    # VS-stage is Bare: there is no VS-stage pagesize to inherit (pick_pagesize(DISABLE)
                    # forced final_pagesize to 4KB). The single page-table walk is G-stage, so size the
                    # G-stage leaf from the page's OWN specified pagesize via the G-stage mode — otherwise
                    # a 2MB/1GB region only gets a 4KB G-stage leaf and accesses past 4KB fault (guest-page
                    # fault). The VS non-leaf forcing lands on this walk too, so its root-level
                    # exclusion applies here.
                    (
                        gstage_vs_leaf_final_pagesize,
                        gstage_vs_leaf_addr_size,
                        gstage_vs_leaf_addr_mask,
                    ) = self.pick_pagesize(
                        specified_pagesizes=page_mapping.pagesizes,
                        paging_mode=g_mode,
                        page_mapping=page_mapping,
                        exclude_largest=exclude_largest_gstage or page_mapping.modify_leaf_pt or self._has_vs_nonleaf_constraints(page_mapping) or page_mapping.modify_nonleaf_pt,
                        exclude_after_bump=bool(page_mapping.modify_leaf_pt) or exclude_largest_gstage,
                    )
                else:
                    # Not specified — use the exact same pagesize as the VS-stage page
                    gstage_vs_leaf_final_pagesize = final_pagesize
                    gstage_vs_leaf_addr_size = RV.RiscvPageSizes.memory(final_pagesize)
                    gstage_vs_leaf_addr_mask = RV.RiscvPageSizes.address_mask(final_pagesize)
                    log.debug("lin_name_leaf: %s, gstage_vs_leaf_pagesize defaulting to VS-stage pagesize: %s", lin_name, final_pagesize)
            else:
                specified_pagesizes = self._gstage_leaf_pagesizes_for(page_mapping, final_pagesize, g_mode)
                log.debug("lin_name_leaf: %s, specified_pagesizes: %s", lin_name, specified_pagesizes)
                (
                    gstage_vs_leaf_final_pagesize,
                    gstage_vs_leaf_addr_size,
                    gstage_vs_leaf_addr_mask,
                ) = self.pick_pagesize(
                    specified_pagesizes=specified_pagesizes,
                    paging_mode=g_mode,
                    page_mapping=page_mapping,
                    exclude_largest=exclude_largest_gstage or page_mapping.modify_leaf_pt,
                    exclude_after_bump=bool(page_mapping.modify_leaf_pt) or exclude_largest_gstage,
                )
            log.debug("lin_name_nonleaf: %s, specified_pagesizes: %s", lin_name, specified_pagesizes)
            specified_pagesizes = page_mapping.gstage_vs_nonleaf_pagesizes
            # Only the chosen pagesize is used: the size/mask this returns described the
            # (now removed) reservation bump, which pt_request_builder derives from the pagesize
            # itself. ``exclude_after_bump`` still matters -- it keeps the span the builder will
            # ask for one level up allocatable.
            (
                gstage_vs_nonleaf_final_pagesize,
                _gstage_vs_nonleaf_addr_size,
                _gstage_vs_nonleaf_addr_mask,
            ) = self.pick_pagesize(
                specified_pagesizes=specified_pagesizes,
                paging_mode=g_mode,
                page_mapping=page_mapping,
                exclude_largest=exclude_largest_gstage or page_mapping.modify_nonleaf_pt,
                exclude_after_bump=bool(page_mapping.modify_nonleaf_pt) or exclude_largest_gstage,
            )

        # When VS-stage is disabled but G-stage is active, the only page table
        # walk is G-stage. Override the 4KB fallback from pick_pagesize(DISABLE)
        # with the G-stage leaf pagesize.
        if self.featmgr.paging_mode == RV.RiscvPagingModes.DISABLE and g_mode != RV.RiscvPagingModes.DISABLE:
            final_pagesize = gstage_vs_leaf_final_pagesize
            addr_size = gstage_vs_leaf_addr_size
            addr_mask = gstage_vs_leaf_addr_mask

        # Generally, we want to use main paging mode, but in virtualization if vs-stage is BARE then use g-mode paging
        paging_mode = self.featmgr.paging_mode
        if self.featmgr.env == RV.RiscvTestEnv.TEST_ENV_VIRTUALIZED and g_mode != RV.RiscvPagingModes.DISABLE:
            if self.featmgr.paging_mode == RV.RiscvPagingModes.DISABLE:
                paging_mode = g_mode

        # Materialize the {base} / {base}_nonleaf forcing as concrete {base}_level{n} keys
        # on the mapping; the translator reads them back as Mapping.pt_nodes.
        for attr in ["v", "a", "d", "g", "u", "x", "w", "r", "n", "pbmt"]:
            resolve.pt_attrs(attr, page_mapping.__dict__, paging_mode, final_pagesize, self.featmgr.priv_mode)

        # Bare VS: seed the g-stage U/R/W/X/A/D defaults as the single-stage {base}_level{n}
        # keys the request builder forwards. The g-stage forcing shorthand is expanded by the
        # request builder (_resolve_gstage_forcing) for every two-stage page.
        if g_mode != RV.RiscvPagingModes.DISABLE and self.featmgr.paging_mode == RV.RiscvPagingModes.DISABLE:
            page_mapping.__dict__.update(
                resolve.uwrx_bit_writes(
                    self.featmgr.paging_mode,
                    g_mode,
                    final_pagesize,
                    gstage_vs_leaf_final_pagesize,
                    gstage_vs_nonleaf_final_pagesize,
                )
            )

        # modify_pt / modify_nonleaf_pt declare owned PT nodes as pinned
        # Mapping.pt_nodes frames (see pt_request_builder._modify_pt_frames): modify_pt pins
        # its top-level node, modify_nonleaf_pt pins every non-leaf node leaf+1..root, and
        # attr-aware coloring keeps siblings out. The F1 slot read-back still fires (gated on
        # the modify_pt PTE attr, carried in Mapping.attrs).
        #
        # Note: modify_pt with multiple page_maps for the same page remains unsupported -- a
        # page in both sv39 and sv48 maps would need incompatible top-level reservations.

        # At the end, we need to only have the final pagesize set to True in the page mapping
        # log.debug(f'randomize pagesize for page: {page_mapping.lin_name}, {gstage_vs_leaf_final_pagesize}, {gstage_vs_nonleaf_final_pagesize}')
        page_mapping.final_pagesize = final_pagesize
        page_mapping.address_size = addr_size
        page_mapping.address_mask = addr_mask
        if page_mapping.modify_pt == 1:
            page_mapping.phys_address_size = RV.RiscvPageSizes.memory(final_pagesize)
            page_mapping.phys_address_mask = RV.RiscvPageSizes.address_mask(final_pagesize)
        else:
            page_mapping.phys_address_size = page_mapping.address_size
            page_mapping.phys_address_mask = page_mapping.address_mask
        # The ownership span for a rewritten g-stage pointer travels with the
        # page and is applied by pt_request_builder from
        # resolve.gstage_pointer_span, shared with the declared-force path.
        if g_mode != RV.RiscvPagingModes.DISABLE:
            log.debug(
                "adding for %s gstage_vs_leaf_final_pagesize: %s, gstage_vs_nonleaf_final_pagesize: %s",
                page_mapping.lin_name,
                gstage_vs_leaf_final_pagesize,
                gstage_vs_nonleaf_final_pagesize,
            )
            page_mapping.gstage_vs_nonleaf_final_pagesize = gstage_vs_nonleaf_final_pagesize
            page_mapping.gstage_vs_leaf_final_pagesize = gstage_vs_leaf_final_pagesize
            page_mapping.gstage_vs_leaf_address_mask = gstage_vs_leaf_addr_mask

        # For physical addresses, there's a case where we will not be looking at page_mapping.address_size while generating the address
        # So, make sure we update the address_size/mask in the random_address instance as well
        # An exact-size address keeps its own size and alignment: it is the span inside the page, not the page.
        if self.pool.parsed_random_addr_exists(page_mapping.phys_name) and not self.pool.get_parsed_addr(page_mapping.phys_name).needs:
            phys_random_addr = self.pool.get_parsed_addr(page_mapping.phys_name)
            phys_random_addr.size = max(page_mapping.phys_address_size, phys_random_addr.size)
            phys_random_addr.and_mask = min(page_mapping.phys_address_mask, phys_random_addr.and_mask)

    def _gstage_leaf_pagesizes_for(self, ppm: ParsedPageMapping, vs_pagesize: RV.RiscvPageSizes, g_mode: RV.RiscvPagingModes) -> list:
        """The declared ``gstage_vs_leaf_pagesizes`` that split one VS leaf into at most ``MAX_GLEAF_PIECES`` G leaves."""
        if self.featmgr.paging_mode == RV.RiscvPagingModes.DISABLE:
            return ppm.gstage_vs_leaf_pagesizes
        napot = bool(self.featmgr.is_feature_enabled("svnapot"))
        min_bytes = RV.RiscvPageSizes.memory(vs_pagesize) // MAX_GLEAF_PIECES
        kept = []
        for name in ppm.gstage_vs_leaf_pagesizes:
            ps = RV.RiscvPagingModes.named_pagesize(g_mode, name, napot)
            if ps is None or RV.RiscvPageSizes.memory(ps) >= min_bytes:
                kept.append(name)
        if not kept:
            raise ValueError(
                f"{ppm.lin_name}: a {vs_pagesize.name[1:].lower()} VS leaf needs more than {MAX_GLEAF_PIECES} G leaves of every "
                f"gstage_vs_leaf_pagesizes={ppm.gstage_vs_leaf_pagesizes}; declare a larger G leaf"
            )
        return kept

    def _gstage_mode_of(self, ppm: ParsedPageMapping) -> RV.RiscvPagingModes:
        """G-stage mode to size ``ppm``'s G leaves in (``paging_g_mode`` when single-stage).

        A mapping joining maps bound to different G maps takes the mode with the fewest levels, whose
        pagesizes every other mode can encode."""
        if not gstage_active(self.featmgr):
            return self.featmgr.paging_g_mode
        modes = []
        for map_name in self.pool.maps_for_mapping(ppm, self.featmgr.private_maps):
            gstage = self.pool.gstage_of(map_name) if map_name in self.pool.page_maps else None
            modes.append(gstage.paging_mode if gstage is not None else self.featmgr.paging_g_mode)
        return min(modes, key=RV.RiscvPagingModes.max_levels)

    # VS-stage nonleaf values that do not constrain the pagesize pick: resolve's insignificant
    # value per base, or None where any explicit value counts.
    _VS_NONLEAF_CHECKS = [
        ("v_nonleaf", True),
        ("a_nonleaf", True),
        ("d_nonleaf", True),
        ("r_nonleaf", True),
        ("w_nonleaf", None),  # default is None — any explicit value is significant
        ("x_nonleaf", None),
        ("u_nonleaf", None),
        ("g_nonleaf", False),  # insignificant_value for g is 0 (False)
        ("pbmt_nonleaf", 0),
        ("n_nonleaf", 0),
    ]

    # The same for the G-stage nonleaf forcing. resolve.randomize_gstage_pt_attrs still
    # materializes every non-None force; these only gate the largest g-stage pagesize.
    _GSTAGE_NONLEAF_CHECKS = [
        ("v_leaf_gnonleaf", True),
        ("v_nonleaf_gnonleaf", True),
        ("a_leaf_gnonleaf", True),
        ("a_nonleaf_gnonleaf", True),
        ("d_leaf_gnonleaf", True),
        ("d_nonleaf_gnonleaf", True),
        ("r_leaf_gnonleaf", True),
        ("r_nonleaf_gnonleaf", True),
        ("w_leaf_gnonleaf", None),
        ("w_nonleaf_gnonleaf", None),
        ("x_leaf_gnonleaf", None),
        ("x_nonleaf_gnonleaf", None),
        ("u_leaf_gnonleaf", None),
        ("u_nonleaf_gnonleaf", None),
        ("g_leaf_gnonleaf", False),
        ("g_nonleaf_gnonleaf", False),
        ("n_leaf_gnonleaf", 0),
        ("n_nonleaf_gnonleaf", 0),
        ("pbmt_leaf_gnonleaf", 0),
        ("pbmt_nonleaf_gnonleaf", 0),
    ]

    @staticmethod
    def _has_significant_constraints(page_mapping, attr_checks) -> bool:
        """Return True if any attribute in attr_checks has a significant (non-default) value."""
        for attr, insignificant in attr_checks:
            val = page_mapping.__getattribute__(attr)
            if insignificant is None:
                # Any explicit (non-None) value is significant
                if val is not None:
                    return True
            else:
                if val is not None and val != insignificant:
                    return True
        return False

    def _has_vs_nonleaf_constraints(self, page_mapping) -> bool:
        return self._has_significant_constraints(page_mapping, self._VS_NONLEAF_CHECKS)

    def _has_gstage_nonleaf_constraints(self, page_mapping) -> bool:
        return self._has_significant_constraints(page_mapping, self._GSTAGE_NONLEAF_CHECKS)

    @staticmethod
    def _page_mapping_exact_addrs(page_mapping) -> list:
        """Exact addresses this page mapping pins (declared ``lin_addr``/``phys_addr``),
        as ints. The chosen pagesize must not exceed the alignment either address
        already satisfies -- otherwise :meth:`pt_request_builder.PageTableRequestBuilder._va_spec`
        / ``_pa_spec`` would align_down the exact address to the pagesize and silently
        move it away from what was declared."""
        addrs = []
        if getattr(page_mapping, "lin_addr_specified", False) and page_mapping.lin_addr:
            addrs.append(int(page_mapping.lin_addr, 0))
        if getattr(page_mapping, "phys_addr_specified", False) and page_mapping.phys_addr:
            addrs.append(int(page_mapping.phys_addr, 0))
        return addrs

    @staticmethod
    def _pagesizes_satisfying_addrs(pagesizes, addrs):
        """``pagesizes`` filtered to those every exact address in ``addrs`` is already
        aligned to. Returns the unfiltered input unchanged if no exact addresses were
        pinned, or if filtering would empty the set (the caller's align_down step fixes
        the address up afterwards rather than being left with no candidate at all)."""
        if not addrs:
            return pagesizes
        if isinstance(pagesizes, dict):
            filtered = {ps: w for ps, w in pagesizes.items() if all(addr & (RV.RiscvPageSizes.memory(ps) - 1) == 0 for addr in addrs)}
        else:
            filtered = [ps for ps in pagesizes if all(addr & (RV.RiscvPageSizes.memory(ps) - 1) == 0 for addr in addrs)]
        return filtered if filtered else pagesizes

    def pick_pagesize(self, specified_pagesizes, paging_mode, page_mapping, exclude_largest=False, exclude_after_bump=False, bump_mode=None):
        # Check what pagesizes are specified and pick one and set the address size
        # Generally, we want to use main paging mode, but in virtualization if vs-stage is BARE then use g-mode paging
        # paging_mode = self.featmgr.paging_mode
        napot_supported = bool(self.featmgr.is_feature_enabled("svnapot"))
        valid_pagesizes = list(RV.RiscvPagingModes.pickable_pagesizes(paging_mode, napot_supported))
        # specified_pagesizes = page_mapping.pagesizes
        log.debug("specified_ps: %s, %s", specified_pagesizes, valid_pagesizes)
        # if not RV.RiscvPageSizes.256TB in specified_pagesizes:
        if "256tb" not in specified_pagesizes:
            # Remove 256TB from the randomized pagesizes
            if RV.RiscvPageSizes.S256TB in valid_pagesizes:
                # Delete 256TB from valid_pagesizes
                valid_pagesizes.remove(RV.RiscvPageSizes.S256TB)
        # Root-level exclusions; they apply to named pagesizes as well as to the random pick.
        excluded: set = set()
        if exclude_largest:
            # When nonleaf_* constraints are specified, the largest pagesize has its leaf PTE
            # at the root level (pt_leaf_level == max_levels - 1), meaning zero non-leaf PTEs
            # exist in the walk, so nonleaf_* attributes cannot be applied.
            max_levels = RV.RiscvPagingModes.max_levels(paging_mode)
            excluded.update(ps for ps in valid_pagesizes if RV.RiscvPageSizes.pt_leaf_level(ps) == max_levels - 1)
        if exclude_after_bump:
            # The caller will bump the chosen pagesize via next_pt_level_pagesize and use it
            # as an address size/alignment. The bumped pagesize must not be the root-level
            # pagesize (pt_leaf_level == max_levels - 1), since that alignment exceeds the
            # available physical address space.
            bump_paging_mode = bump_mode if bump_mode is not None else paging_mode
            bump_max_levels = RV.RiscvPagingModes.max_levels(bump_paging_mode)
            excluded.update(ps for ps in valid_pagesizes if RV.RiscvPageSizes.pt_leaf_level(RV.RiscvPagingModes.next_pt_level_pagesize(bump_paging_mode, ps)) == bump_max_levels - 1)
        valid_pagesizes = [ps for ps in valid_pagesizes if ps not in excluded]
        # A declared lin_addr/phys_addr pins the address; prefer a pagesize that address
        # already satisfies over a larger one align_down would later move it out from
        # under (see _va_spec/_pa_spec).
        exact_addrs = self._page_mapping_exact_addrs(page_mapping)
        valid_pagesizes = self._pagesizes_satisfying_addrs(valid_pagesizes, exact_addrs)
        allowed_pagesizes = dict()
        # Find out if any of the _<pagesize>page specified
        for pagesize in specified_pagesizes:
            selected_pagesize = RV.RiscvPagingModes.named_pagesize(paging_mode, pagesize, napot_supported)
            if selected_pagesize is not None:
                allowed_pagesizes[selected_pagesize] = RV.RiscvPageSizes.weights(selected_pagesize)
        allowed_pagesizes = self._pagesizes_satisfying_addrs(allowed_pagesizes, exact_addrs)

        # Named sizes are subject to the same root-level exclusions as the random pick, as long as
        # one named size survives them. When the exclusions rule out every named size (e.g. a
        # misaligned G-stage superpage in Sv39x4, where 2 MB bumps to the root-level 1 GB), the
        # request keeps its previous behavior: weighted named sizes are picked regardless.
        named_pagesizes = {pagesize: weight for pagesize, weight in allowed_pagesizes.items() if pagesize not in excluded}
        if allowed_pagesizes and not named_pagesizes:
            log.debug(
                "Page mapping %s: every requested pagesize %s is excluded in %s (exclude %s); ignoring the exclusions",
                page_mapping.lin_name,
                specified_pagesizes,
                paging_mode.name,
                sorted(ps.name for ps in excluded),
            )
            if any(choice_weight > 0 for choice_weight in allowed_pagesizes.values()):
                named_pagesizes = allowed_pagesizes

        # If we found any pagesizes then pick one. Named sizes with no random weight (512 GB, 256 TB)
        # remain an explicit request.
        log.debug("allowed_ps: %s", named_pagesizes)
        if any(choice_weight > 0 for choice_weight in named_pagesizes.values()):
            final_pagesize = self.rng.random_choice_weighted(named_pagesizes)
            addr_size = RV.RiscvPageSizes.memory(final_pagesize)
        elif named_pagesizes:
            final_pagesize = self.rng.random_entry_in(list(named_pagesizes))
            addr_size = RV.RiscvPageSizes.memory(final_pagesize)
        else:
            valid_pagesizes_weighted = {pagesize: RV.RiscvPageSizes.weights(pagesize) for pagesize in valid_pagesizes}
            final_pagesize = self.rng.random_choice_weighted(valid_pagesizes_weighted)
            addr_size = RV.RiscvPageSizes.memory(final_pagesize)
        addr_mask = RV.RiscvPageSizes.address_mask(final_pagesize)

        log.debug("final_pagesize: %s, addr_size: %016x, addr_mask: %016x\n", final_pagesize, addr_size, addr_mask)
        # Force final pagesize to 4kb if switch says so
        if self.featmgr.all_4kb_pages:
            log.debug("Forcing 4KB pagesize for %s", page_mapping.lin_name)
            final_pagesize = RV.RiscvPageSizes.S4KB
            addr_size = RV.RiscvPageSizes.memory(final_pagesize)
            addr_mask = RV.RiscvPageSizes.address_mask(final_pagesize)

        return (final_pagesize, addr_size, addr_mask)

    def process_raw_parsed_page_mappings(self):
        for ppm_inst in self.pool.get_raw_parsed_page_mappings():
            fixed_addr_specified = False
            attrs = ppm_inst.gen_time_proc
            line = ppm_inst.source_line
            pagemap_str = ppm_inst.pagemap_str
            for var_val in attrs:
                var = var_val[0]
                val = var_val[1]
                if re.match(r"lin_name", var):
                    if re.match(r"lin_name", var):
                        # ``lin_name=base+offset`` always OffsetFrom the bare
                        # ``;#random_addr(name=base)`` window (never nests under a
                        # parent page_mapping). The random_addr owns the window;
                        # a base page_mapping(lin_name=base), if any, SameAs that
                        # same recipe.
                        match = re.search(r"(\w+)\+(\w+)", val)
                        if match:
                            parent = match.group(1)
                            offset = int(match.group(2), 16)
                            if not self.pool.parsed_random_addr_exists(addr_name=parent):
                                raise ValueError(f"lin_name={val}: parent {parent!r} must be a " f"random_addr for entry:\n \t{line}")
                            ppm_inst.lin_addr_link = (parent, offset)

                if re.match(r"lin_addr|phys_addr", var):
                    if re.match(r"lin_addr|phys_addr", var):
                        if common.is_number(val):
                            if var == "lin_addr":
                                ppm_inst.lin_name = f"__auto_lin_{val}"
                            elif var == "phys_addr":
                                ppm_inst.phys_name = f"__auto_phys_{val}"
                            fixed_addr_specified = True
                        else:
                            suggestion = ""
                            if val == "&random":
                                suggestion = f"Maybe you should use phys_name={val}\n"
                            raise ValueError(f"{var}={val} must be a number for entry:\n \t{line}\n {suggestion}")
                        if var == "lin_addr":
                            ppm_inst.lin_addr_specified = True
                        elif var == "phys_addr":
                            ppm_inst.phys_addr_specified = True

                if var == "phys_name":
                    if val == "&random":
                        ppm_inst.resolve_priority = 20
                    # A shared phys_name means this mapping aliases another's physical
                    # page. "&random" is not a shared name -- it is a placeholder for
                    # "allocate a fresh random page" -- so it never marks an alias.
                    # Offset forms (name+0xN) name a byte in a random_addr window.
                    if val != "&random" and "+" not in val:
                        if self.pool.parsed_phys_name_exists(val):
                            log.debug("phys_name %s already exists in another page mapping, marking as alias case", val)
                            ppm_inst.alias = True

            # phys_name=random_addr+offset → OffsetFrom that bare physical recipe.
            phys_match = re.search(r"^(\w+)\+(\w+)$", ppm_inst.phys_name)
            if phys_match:
                phys_parent = phys_match.group(1)
                phys_offset = int(phys_match.group(2), 16)
                if not self.pool.parsed_random_addr_exists(addr_name=phys_parent):
                    raise ValueError(f"phys_name={ppm_inst.phys_name}: parent {phys_parent!r} must be a " f"random_addr for entry:\n \t{line}")
                ppm_inst.phys_addr_link = (phys_parent, phys_offset)

            # guest_phys_name=random_addr+offset -> OffsetFrom that guest_physical recipe.
            gpa_match = re.search(r"^(\w+)\+(\w+)$", ppm_inst.guest_phys_name)
            if gpa_match:
                gpa_parent = gpa_match.group(1)
                if not self.pool.parsed_random_addr_exists(addr_name=gpa_parent):
                    raise ValueError(f"guest_phys_name={ppm_inst.guest_phys_name}: parent {gpa_parent!r} must be a random_addr for entry:\n \t{line}")
                ppm_inst.guest_phys_addr_link = (gpa_parent, int(gpa_match.group(2), 16))

            if fixed_addr_specified:
                ppm_inst.resolve_priority = 15

            if self.featmgr.private_maps:
                # Make a separate copy of ppm_inst for each private (non-OS) map.
                private_page_maps = [pm for pm in ppm_inst.page_maps if not self.pool.is_os_shared_map(pm)]
                if pagemap_str != "" and private_page_maps:
                    ppm_inst.in_private_map = True
                if private_page_maps:
                    for pm in private_page_maps[1:]:
                        ppm_copy = copy.deepcopy(ppm_inst)
                        ppm_copy.page_maps = [pm]
                        ppm_copy.lin_name = self.pool.append_map_to_name(ppm_copy.lin_name, pm)
                        ppm_copy.phys_name = self.pool.append_map_to_name(ppm_copy.phys_name, pm)
                        if ppm_copy.guest_phys_name:
                            ppm_copy.guest_phys_name = self.pool.append_map_to_name(ppm_copy.guest_phys_name, pm)
                        self.pool.add_parsed_page_mapping(ppm_copy)
                    ppm_inst.page_maps = [private_page_maps[0]]
                    ppm_inst.lin_name = self.pool.append_map_to_name(ppm_inst.lin_name, ppm_inst.page_maps[0])
                elif self._page_maps_are_os_shared(ppm_inst.page_maps):
                    ppm_inst.page_maps = []

            self.pool.add_parsed_page_mapping(ppm_inst)

    def allocate_via_riemap(self):
        """Allocate every address and page through the riemap builder.

        RiescueD translates its parsed directives into neutral riemap constraints, hands
        them to a :class:`PageTableBuilder` that owns its own registry and allocates in
        any order, then reads the :class:`AllocationResult` back into the pool -- equates
        (``pool.random_addrs``), page objects (``pool.page_maps`` for write-time tree
        building), and PMA region bases. The page-table roots, tree emission and CSR
        programming downstream stay as they were.
        """
        # Pagesize policy stays in RiescueD; resolve it up front so the translator
        # reads the resolved final_pagesize / address_mask off each mapping.
        for ppm in self.pool.get_parsed_page_mappings().values():
            self.randomize_pagesize(ppm)

        # The builder owns a separate address generator, so it must avoid everything
        # RiescueD has already reserved in its own -- both physical (page-map roots,
        # section LMAs, ;#reserve_memory) and linear (fixed section/code VAs), so no
        # solver-drawn page (esp. a large page) overlaps the code/runtime region in
        # either space.
        extra_reserved = [(RV.AddressType.PHYSICAL, start, end - start) for start, end in self.addrgen.allocated_physical_intervals()]
        extra_reserved += [(RV.AddressType.LINEAR, start, end - start) for start, end in self.addrgen.allocated_linear_intervals()]
        self._place(extra_reserved)

    def _place(self, reserved_spans: List[Tuple[RV.AddressType, int, int]]) -> None:
        """Declare the page-table needs, have RieMap place everything around ``reserved_spans``, and read it back."""
        self._declare_pte_needs()
        try:
            result, translation = build_page_tables(self.pool, self.featmgr, self.rng, extra_reserved_spans=reserved_spans, on_plan=self._truncate_decoys)
        except DomainConflict as error:
            raise self._unserved_need(error) from error
        except RieMapError as error:
            error.add_labels({self.domains.pma: "the PMA domain", self.domains.pmp: "the PMP domain"})
            raise
        self._readback_allocation(result, translation)

    def _readback_allocation(self, result, translation):
        """Read a built :class:`AllocationResult` back into the pool.

        RieMap allocated everything (roots, page-table nodes, page frames) and built
        every tree; RiescueD consumes the result. It (1) records the intervals RieMap
        reports as occupied in its own space so its remaining passes (init memory,
        carveouts) never land on a page table, (2) publishes each space's root
        for satp/vsatp/hgatp and the ``{map}_sptbr``
        equates, and (3) re-attaches its symbol names to the allocated addresses. The
        page-table trees are emitted later straight from ``result`` (see
        ``AssemblyWriter._generate_pagetable_assembly``); RiescueD never rebuilds them.
        """
        self.pool.allocation_result = result
        self.pool.page_translation = translation

        # Mark every span RieMap placed as occupied in RiescueD's own space. This is
        # the whole reservation -- roots, PT nodes and page frames -- so nothing
        # RiescueD allocates afterwards collides with a page table.
        for start, end in result.physical_intervals():
            self.addrgen.reserve_memory(address_type=RV.AddressType.PHYSICAL, start_address=start, size=end - start)
        for start, end in result.linear_intervals():
            self.addrgen.reserve_memory(address_type=RV.AddressType.LINEAR, start_address=start, size=end - start)

        # Roots: RieMap owns root allocation. Publish each space's root into its pool
        # page map (satp/vsatp/hgatp read it) and as a {map}_sptbr equate. The Space
        # object carries no name of its own -- look up RiescueD's own map name from
        # the translation's object -> name map. A VS map's root is the address its vsatp
        # encodes, i.e. the root frame's GPA; a G or single-stage root is an HPA.
        for space in result.spaces():
            if space.paging_mode == RV.RiscvPagingModes.DISABLE:
                continue
            map_name = translation.space_names.get(space.space)
            if map_name is None:
                continue  # a space RiescueD didn't declare a name for (shouldn't happen)
            page_maps = self.pool.get_page_maps()
            if map_name in page_maps:
                page_maps[map_name].sptbr = space.root_addr
            sptbr_name = f"{map_name}_sptbr"
            self.pool.add_random_addr(addr_name=sptbr_name, addr=Address(name=sptbr_name, address=space.root_addr, type=RV.AddressType.PHYSICAL), allow_duplicate=True)

        self._register_pt_window_equates(result, translation)

        self._readback_regions(result, translation)

        # Bare address requests (no page table). Section skip_page_map addresses are
        # also bare pages but are read back in the sections loop below (they carry
        # section metadata), so translation.addr_names only carries a genuine
        # random-addr's Page.
        for page, name in translation.addr_names.items():
            addr_type = translation.addr_types[page]
            span = result.span_of(page)
            addr = result.address(page) if span is None else span[0]
            # A bare linear address is a guest/OS VA: sign-extend it into canonical form
            # (canonicalize_lin_addr is a no-op when paging is disabled). Physical / GPA
            # addresses are left raw -- their high bits zero-extend, not sign-extend.
            if addr_type == RV.AddressType.LINEAR:
                addr = self.canonicalize_lin_addr(addr)
            self.pool.add_random_addr(addr_name=name, addr=Address(name=name, address=addr, type=addr_type), allow_duplicate=True)

        # Pages: one per (map, request). The solver already resolved shared (SameAs),
        # linked (OffsetFrom) and alias addresses, so each page's VA/HPA/GPA is read
        # straight from the result -- no per-feature handling needed here.
        virtualized = self.featmgr.env == RV.RiscvTestEnv.TEST_ENV_VIRTUALIZED
        guest_phys_name_hpas: Dict[Tuple[str, str], int] = {}
        g_walks: Dict[Tuple[int, int], Optional[int]] = {}
        for va_page, (map_name, ppm) in translation.page_source.items():
            lin_name, phys_name = translation.page_names[va_page]
            va, hpa, gpa = self._page_addrs(result, translation, va_page, virtualized)
            span = result.span_of(va_page)
            if span is not None:
                # An exact-size address sits at the span offset inside its page, the same on VA, GPA and HPA
                offset = span[0] - result.address_of(va_page)[0]
                va, hpa, gpa = va + offset, hpa + offset, None if gpa is None else gpa + offset
            guest_phys_name = self.pool.shared_guest_phys_name(ppm.guest_phys_name, ppm.phys_name) if virtualized else ""
            # A ``name+offset`` page is addressed via its bare random_addr equate --
            # never emitted as an equate of its own (an invalid assembler symbol).
            if "+" not in lin_name:
                self.pool.add_random_addr(addr_name=lin_name, addr=Address(name=lin_name, address=va, type=RV.AddressType.LINEAR), allow_duplicate=True)
                if "+" not in phys_name:
                    self.pool.add_random_addr(addr_name=phys_name, addr=Address(name=phys_name, address=hpa, type=RV.AddressType.PHYSICAL), allow_duplicate=True)
                self.pool.add_random_addr(addr_name=phys_equate_name(lin_name), addr=Address(name=phys_equate_name(lin_name), address=hpa, type=RV.AddressType.PHYSICAL), allow_duplicate=True)
                # Copies agree on the GPA (SameAs across G maps), so the first one names it.
                lin_gpa = gpa_equate_name(lin_name)
                if gpa is not None and not self.pool.random_addr_exists(lin_gpa):
                    self.pool.add_random_addr(addr_name=lin_gpa, addr=Address(name=lin_gpa, address=gpa, type=RV.AddressType.GUEST_PHYSICAL))

            if gpa is not None:
                self._publish_gpa_handles(ppm, map_name, lin_name, guest_phys_name, gpa, hpa, guest_phys_name_hpas)
            p = PageInfo(name=lin_name, phys_name=phys_name, lin_addr=va, phys_addr=hpa, alias=ppm.alias, in_private_map=ppm.in_private_map, guest_phys_name=guest_phys_name, guest_phys_addr=gpa)
            self.pool.add_page(page=p, map_names=[map_name])

            if gpa is not None:
                self._register_gstage_pt_equates(result, translation, va_page, lin_name, gpa, hpa, g_walks)

        # Section pages: RieMap allocated + mapped them. Publish each section's VMA
        # into random_addrs (the plain-name equate) and its PA under phys_name, plus
        # a SectionInfo (linker VMA/LMA). Walk in layout order so pool.sections keeps
        # the insertion order the linker's segment grouping relies on.
        for spec, page, is_page in translation.sections:
            if is_page:
                vma, pa, gpa = self._page_addrs(result, translation, page, virtualized)
            else:
                # A skip_page_map section is untranslated, so its linker VMA is its LMA.
                pa = result.address(page)
                vma = pa
                gpa = None
            name_type = RV.AddressType.PHYSICAL if spec.skip_page_map else RV.AddressType.LINEAR
            self.pool.add_random_addr(addr_name=spec.name, addr=Address(name=spec.name, address=vma, type=name_type), allow_duplicate=True)
            self.pool.add_random_addr(addr_name=spec.phys_name, addr=Address(name=spec.phys_name, address=pa, type=RV.AddressType.PHYSICAL), allow_duplicate=True)
            if not spec.skip_linker:
                self.pool.set_section(spec.name, vma=vma, lma=pa, gpa=gpa, bss=self.pool.is_parsed_init_mem_zero(spec.name))

    def _readback_regions(self, result, translation) -> None:
        """Record the PMA and PMP regions RieMap bound the test's needs to.

        A region RieMap created becomes a pool entry named after its first member
        (``pma_<name>`` / ``pmp_<name>``); a fixed slice a need claimed becomes ``pma_slice_<index>``;
        any other host is already in the pool. Each ``;#random_addr`` learns its PMA region (``pma_info``).
        """
        for placed in result.domain_regions(self.domains.pma):
            label = placed.labels[self.domains.pma]
            owners = [translation.need_owners[member] for member in placed.members if member in translation.need_owners]
            if placed.host is None:
                masked = placed.options[self.domains.pma] is RegionOption.MASKED
                attrs = from_label(label, self._pma_space)
                pma = PmaInfo(pma_name=f"pma_{owners[0].name}", pma_address=placed.base, pma_size=placed.size, attrs=attrs, pma_mask_requested=masked, kind=EntryKind.REQUESTED)
                self.pool.pma_regions.add_entry(pma)
            elif isinstance(placed.host.tag, PmaInfo):
                pma = placed.host.tag
            else:
                index = placed.host.tag
                pma = PmaInfo(pma_name=f"pma_slice_{index}", pma_address=placed.base, pma_size=placed.size, attrs=from_label(label, self._pma_space), kind=EntryKind.REQUESTED, entry_index=index)
                self.pool.pma_regions.add_entry(pma)
            for owner in owners:
                if owner.addr is not None:
                    self.pool.get_parsed_addr(owner.addr).pma_info = pma
        for placed in result.domain_regions(self.domains.pmp):
            owner = next(translation.need_owners[member] for member in placed.members if member in translation.need_owners)
            pmp = PmpInfo.placed(f"pmp_{owner.name}", placed.base, placed.size, placed.labels[self.domains.pmp])
            self.pool.pmp_regions.add_entry(pmp)
            for suffix, value in (("base", pmp.pmp_address), ("size", pmp.pmp_size)):
                equ = f"{pmp.pmp_name}_{suffix}"
                self.pool.add_random_addr(addr_name=equ, addr=Address(name=equ, address=value, type=RV.AddressType.PHYSICAL), allow_duplicate=True)

    def _register_pt_window_equates(self, result, translation) -> None:
        """Publish the modify_pt PT-node symbols (``{lin}__pt_level{N}`` and its ``__phys`` / ``__gpa``)."""
        # modify_pt PT-node symbols ({lin}__pt_level{N}): a modify_pt test writes its own
        # live page-table entries at runtime through these. RieMap has no knowledge of the
        # read-back -- RiescueD declared, per modify_pt mapping, a pinned PT-node frame at
        # every walk level plus an ordinary leaf window mapping onto that frame
        # (translation.pt_windows). Here we resolve the symbols from the built result: walk
        # the source VA to get each level's live PTE slot address (never hand-computed
        # index*8 -- NAPOT leaves make that wrong), then express the writable VA as
        # ``window_va + (pte_addr - frame_addr)``. ``pte_addr`` and the frame page's own
        # address are both in the walk's input domain (GPA for a VS map, PA otherwise).
        # ``__phys`` is the slot's backing HPA; a virtualized test also gets ``__gpa`` = ``pte_addr``
        # (the HPA under a bare G-stage, like ``<lin>__gpa``).
        virtualized = self.featmgr.env == RV.RiscvTestEnv.TEST_ENV_VIRTUALIZED
        for src_page, windows in translation.pt_windows.items():
            names = translation.page_names.get(src_page)
            if names is None:
                continue
            lin_name = names[0]
            space_result = result.space(src_page.space)
            src_va, _src_pa = result.address_of(src_page)
            steps, _translated = space_result.walk(src_va)
            step_by_level = {step.level: step for step in steps}
            for level, window_page, frame_page in windows:
                step = step_by_level.get(level)
                if step is None:
                    continue
                window_va, _ = result.address_of(window_page)
                lin_addr = window_va + (step.pte_addr - result.address(frame_page))
                clean = f"{lin_name}__pt_level{level}"
                self.pool.add_random_addr(addr_name=clean, addr=Address(name=clean, address=lin_addr, type=RV.AddressType.LINEAR), allow_duplicate=True)
                phys_sym = f"{clean}__phys"
                assert step.pte_backing_addr is not None
                self.pool.add_random_addr(addr_name=phys_sym, addr=Address(name=phys_sym, address=step.pte_backing_addr, type=RV.AddressType.PHYSICAL), allow_duplicate=True)
                if virtualized:
                    gpa_sym = f"{clean}__gpa"
                    self.pool.add_random_addr(addr_name=gpa_sym, addr=Address(name=gpa_sym, address=step.pte_addr, type=RV.AddressType.GUEST_PHYSICAL), allow_duplicate=True)

    @staticmethod
    def _page_addrs(result, translation, page, virtualized: bool) -> tuple[int, int, Optional[int]]:
        """``(va, hpa, gpa)`` for a mapped page. ``gpa`` is None unless virtualized; with the G-stage bare it is the HPA."""
        va, pa = result.address_of(page)
        hpa_page = translation.page_hpa.get(page)
        hpa = pa if hpa_page is None else result.address(hpa_page)
        gpa_page = translation.page_gpa.get(page)
        if gpa_page is not None:
            return va, hpa, result.address(gpa_page)
        return va, hpa, (hpa if virtualized else None)

    def _publish_gpa_handles(self, ppm: ParsedPageMapping, map_name: str, lin_name: str, guest_phys_name: str, gpa: int, hpa: int, guest_phys_name_hpas: Dict[Tuple[str, str], int]) -> None:
        """Check ``guest_phys_addr`` against the page's GPA and publish its ``guest_phys_name`` equate."""
        if ppm.guest_phys_addr is not None:
            page_mask = RV.RiscvPageSizes.address_mask(ppm.final_pagesize or RV.RiscvPageSizes.S4KB)
            if ppm.guest_phys_addr & page_mask != gpa:
                raise ValueError(f"guest_phys_addr=0x{ppm.guest_phys_addr:x} on {lin_name} differs from its GPA 0x{gpa:x}; the GPA is the VA under a bare VS-stage and the HPA under a bare G-stage")
        if not guest_phys_name:
            return
        if self.featmgr.paging_mode != RV.RiscvPagingModes.DISABLE:
            # One guest_phys_name is one G leaf per G map, so its declarers in a G map must share the HPA too.
            gmap = self.pool.gstage_of(map_name)
            prev_hpa = guest_phys_name_hpas.setdefault((guest_phys_name, gmap.name if gmap is not None else ""), hpa)
            if prev_hpa != hpa:
                raise ValueError(
                    f"guest_phys_name={guest_phys_name} maps one GPA to two HPAs (0x{prev_hpa:x}, and 0x{hpa:x} on {lin_name}). Mappings sharing a guest_phys_name must share their phys_name"
                )
        if self.pool.random_addr_exists(guest_phys_name):
            prev = self.pool.get_random_addr(guest_phys_name).address
            if prev != gpa:
                raise ValueError(
                    f"guest_phys_name={guest_phys_name} names two GPAs (0x{prev:x}, and 0x{gpa:x} on {lin_name}). Mappings sharing a guest_phys_name must "
                    "resolve to one GPA: one VA under a bare VS-stage, one HPA (phys_name) under a bare G-stage"
                )
            return
        self.pool.add_random_addr(addr_name=guest_phys_name, addr=Address(name=guest_phys_name, address=gpa, type=RV.AddressType.GUEST_PHYSICAL))

    def _register_gstage_pt_equates(self, result, translation, va_page, lin_name, gpa, hpa, g_walks=None):
        """Register the ``{lin}__vsleaf{N}`` / ``{lin}__vslevel{N}`` equate families for one
        two-stage page.

        A test running under a g-stage needs to name the guest physical addresses its own
        VS-stage walk touches: the GPA of its data page's g-stage leaf (``__vsleaf{leaf}``) and
        of the g-stage page fronting every VS-stage page-table frame below the root
        (``__vslevel{L}`` -- the frame the level-``L`` pointer PTE targets). Those are what a
        hypervisor test compares ``htval`` against and whose g-stage leaves it invalidates to
        provoke an implicit-page-table-walk fault. Each is published as ``__gpa`` and ``__phys``,
        the HPA backing it.

        The frame GPAs come from ``PageMeta.vs_frame_gpas``, recorded during RieMap's own walk
        (:meth:`~riescue.riemap.result.SpaceResult.pointer_frame_bases`); their HPAs from the G walk
        of each frame, whose leaf may be smaller than the page's ``gstage_vs_nonleaf_pagesize``.

        The pair is skipped when either name already exists, so under ``--private_maps`` --
        where the same ``lin_name`` is mapped in several maps -- the first map's frames win
        rather than the last one's. ``allow_duplicate`` would instead make the published value
        depend on dict iteration order. ``g_walks`` caches the G walk of each (G space, frame GPA)
        across pages, which share their upper frames.
        """
        # Every early-out is decided from the DECLARATION (the page's own Space) before
        # ``result.space()`` is called: a space with no page table -- a paging-disabled map, and
        # the physical leaf domain a disabled single-stage page lives in -- has no SpaceResult
        # at all, and asking for one raises KeyError.
        gpa_page = translation.page_gpa.get(va_page)
        if gpa_page is None:
            return  # no G-stage
        if va_page.space.paging_mode == RV.RiscvPagingModes.DISABLE:
            return
        space_result = result.space(va_page.space)
        if space_result.is_gstage:
            return

        # A linked child's name is an offset expression ("lin7+0x1000"); '+' is not legal in an
        # assembler identifier, so sanitize it the way the pre-refactor generator did.
        base = lin_name.replace("+", "_")
        meta = result.page_meta(va_page)
        leaf_ps = meta.gstage_vs_leaf_pagesize or RV.RiscvPageSizes.S4KB
        nonleaf_ps = meta.gstage_vs_nonleaf_pagesize or RV.RiscvPageSizes.S4KB

        leaf_level = RV.RiscvPageSizes.pt_leaf_level(meta.pagesize)
        if self.pool.random_addr_exists(f"{base}__vsleaf{leaf_level}__gpa"):
            return  # another map published this page's family first (--private_maps)
        leaf_gpa = gpa & RV.RiscvPageSizes.address_mask(leaf_ps)
        self._add_gstage_pt_equate(f"{base}__vsleaf{leaf_level}", leaf_gpa, hpa - (gpa - leaf_gpa))

        # RieMap records the frame GPAs for every VS page under a g-stage.
        frames = meta.vs_frame_gpas
        assert frames is not None, f"RieMap recorded no VS frame GPAs for {lin_name}"
        g_result = result.space(gpa_page.space)
        if g_walks is None:
            g_walks = {}
        for level, frame in frames.items():
            # The frame's own G leaf may be smaller than ``nonleaf_ps``: publish the leaf that fronts it.
            key = (id(g_result), frame)
            if key not in g_walks:
                g_walks[key] = g_result.walk(frame)
            g_steps, frame_hpa = g_walks[key]
            assert frame_hpa is not None, f"no g-stage leaf fronts {lin_name}'s VS level-{level} frame"
            g_leaf = 1 << RV.RiscvPagingModes.index_bits(gpa_page.space.paging_mode, g_steps[-1].level)[1]
            frame_gpa = frame & (RV.RiscvPageSizes.address_mask(nonleaf_ps) | ~(g_leaf - 1))
            self._add_gstage_pt_equate(f"{base}__vslevel{level}", frame_gpa, frame_hpa - (frame - frame_gpa))

    def _add_gstage_pt_equate(self, name, gpa, hpa):
        """Publish one ``__gpa`` / ``__phys`` equate pair."""
        gpa_equate = f"{name}__gpa"
        phys_name = f"{name}__phys"
        if self.pool.random_addr_exists(gpa_equate) or self.pool.random_addr_exists(phys_name):
            return
        self.pool.add_random_addr(addr_name=gpa_equate, addr=Address(name=gpa_equate, address=gpa, type=RV.AddressType.GUEST_PHYSICAL))
        self.pool.add_random_addr(addr_name=phys_name, addr=Address(name=phys_name, address=hpa, type=RV.AddressType.PHYSICAL))

    def handle_sections(self, section):
        sections_to_process = ["data", "runtime", "code"] + self.os_data_sections + self.io_sections + self.debug_rom_sections
        if self.featmgr.uses_link_sections():
            sections_to_process.append("link_text")

        if section not in sections_to_process:
            return

        if section == "debug_rom":
            if not self.pool.get_parsed_debug_blocks():
                return
            # Debug-mode fetches are untranslated: the ROM is linked at its physical address (VMA == LMA)
            # and gets no page mapping
            page_size = 0x1000
            size = self.featmgr.debug_rom_size
            size_aligned = max((size + page_size - 1) & ~(page_size - 1), page_size)
            self.add_section_handler(
                name="debug_rom",
                size=size_aligned,
                iscode=True,
                start_addr=self.featmgr.debug_rom_address,
                skip_page_map=True,
            )
            return

        if section == "debug_rom_data":
            if not self.pool.get_parsed_debug_blocks():
                return
            # The ROM's data window (mmap.io.debug_rom.data): pinned physical pages the ROM reaches untranslated.
            # Like .os_data it is mapped for the test (at a linear address RieMap picks), so test code can read
            # the debug_* status words under paging.
            page_size = 0x1000
            base = self.featmgr.debug_rom_data_address
            size = self.featmgr.debug_rom_data_size or page_size
            sec_addr = self.add_section_handler(name="debug_rom_data", size=size, iscode=False, start_addr=base, phys_name="__section_debug_rom_data")
            for page in range(1, size // page_size):
                self.add_section_handler(
                    name=f"__section_debug_rom_data_{page}",
                    size=page_size,
                    iscode=False,
                    phys_name="",
                    start_addr=base + page * page_size,
                    start_lin_addr=sec_addr + page * page_size,
                )
            return

        if self.featmgr.wysiwyg and self.pool.random_addr_exists("code"):
            return

        acp = self.featmgr.allocated_code_pages
        num_runtime_pages = acp.runtime
        num_user_runtime_pages = acp.resolve_runtime_user(self.featmgr.priv_mode)
        num_runtime_s_pages = acp.resolve_runtime_s(self.featmgr.supported_priv_modes)

        num_code_pages = acp.code_more_os if self.featmgr.more_os_pages else acp.code

        num_super_code_pages = acp.super_code
        num_user_code_pages = acp.user_code
        num_machine_code_pages = acp.machine_code

        num_machine_csr_pages = acp.machine_csr
        num_super_csr_pages = acp.super_csr
        num_machine_pte_pages = acp.machine_pte

        num_code_block_pages = num_code_pages + num_super_code_pages + num_user_code_pages + num_machine_code_pages + num_machine_csr_pages + num_super_csr_pages + num_machine_pte_pages
        num_runtime_chain_pages = num_runtime_pages + num_user_runtime_pages + num_runtime_s_pages
        # Bare VS with GPA != HPA: guest runtime/code GPAs chain from reset_pc over free HPAs, and
        # M-only members sit at their chain offset in the runtime PHYS block (VMA == HPA).
        split = bare_vs_over_gstage(self.featmgr)
        code_identity = self.featmgr.identity_map_code or self.featmgr.wysiwyg
        code_chained = split and not code_identity and not self.featmgr.randomize_code_location
        m_in_runtime = split and not code_identity

        if section == "runtime":
            alloc_size = 0x1000
            alloc_addr = self.featmgr.reset_pc

            reserve_page_count = num_runtime_chain_pages
            if code_chained:
                reserve_page_count += num_code_block_pages
            elif m_in_runtime:
                reserve_page_count += num_machine_code_pages + num_machine_csr_pages

            # First allocate space for ALL the pages. Then add all the individual pages
            sec_addr = self.add_section_handler(
                name="runtime",
                size=alloc_size * reserve_page_count,
                iscode=True,
                phys_name="_section_runtime",
                start_addr=alloc_addr,
                skip_page_map=True,
                gshadow_size=alloc_size * num_runtime_pages,
            )

            alloc_addr = sec_addr + alloc_size
            for i in range(1, num_runtime_pages):
                sec_addr = self.add_section_handler(
                    name=f"__section__runtime_{i}",
                    size=alloc_size,
                    iscode=True,
                    phys_name="",
                    start_addr=alloc_addr,
                    skip_page_map=True,
                )
                # increment alloc addresses to the next available address
                alloc_addr = sec_addr + alloc_size
            # The M-mode runtime pages: loader, trap handler, scheduler, end of test
            self.featmgr.runtime_address_ranges.append(("_section_runtime", alloc_size * num_runtime_pages))

            if num_user_runtime_pages:
                # Allocate runtime_user contiguous with runtime
                sec_addr = self.add_section_handler(
                    name="runtime_user",
                    size=alloc_size * num_user_runtime_pages,
                    iscode=True,
                    always_user=True,
                    phys_name="",
                    start_addr=None if split else alloc_addr,
                    start_lin_addr=alloc_addr,
                )

                alloc_addr = sec_addr + alloc_size
                for i in range(1, num_user_runtime_pages):
                    sec_addr = self.add_section_handler(
                        name=f"runtime_user_{i}",
                        size=alloc_size,
                        iscode=True,
                        always_user=True,
                        phys_name="",
                        start_addr=alloc_addr,
                        start_lin_addr=alloc_addr,
                    )
                    alloc_addr = sec_addr + alloc_size

            if num_runtime_s_pages:
                # Allocate runtime_s contiguous with runtime and runtime_user
                sec_addr = self.add_section_handler(
                    name="runtime_s",
                    size=alloc_size * num_runtime_s_pages,
                    iscode=True,
                    always_super=True,
                    phys_name="",
                    start_addr=None if split else alloc_addr,
                    start_lin_addr=alloc_addr,
                )
                alloc_addr = sec_addr + alloc_size
                for i in range(1, num_runtime_s_pages):
                    sec_addr = self.add_section_handler(
                        name=f"runtime_s_{i}",
                        size=alloc_size,
                        iscode=True,
                        always_super=True,
                        phys_name="",
                        start_addr=alloc_addr,
                        start_lin_addr=alloc_addr,
                    )
                    alloc_addr = sec_addr + alloc_size

            self.runtime_end_addr = alloc_addr

        elif section == "code":
            alloc_size = 0x1000
            code_skip_page_map = self.featmgr.priv_mode == RV.RiscvPrivileges.MACHINE
            # Randomize code offset with interesting values for cacheline alignment of 64B and in anywhere in
            # the first 5-cachelines
            if self.featmgr.wysiwyg:
                # Allocate code at the reset_pc
                sec_addr = self.add_section_handler(
                    name="code",
                    # +1 at the end to account for loader code
                    size=alloc_size * (num_code_block_pages + 1),
                    iscode=True,
                    start_addr=self.featmgr.reset_pc,
                    phys_name="__section_code",
                    skip_page_map=code_skip_page_map,
                    identity_map=split,
                )
            elif self.featmgr.randomize_code_location:
                # First allocate space for ALL the code pages. Then add all the individual pages
                sec_addr = self.add_section_handler(
                    name="code",
                    size=alloc_size * num_code_block_pages,
                    iscode=True,
                    phys_name="__section_code",
                    skip_page_map=code_skip_page_map,
                )
            else:
                # Reserve PA for all code pages upfront; sub-sections use contiguous block
                sec_addr = self.add_section_handler(
                    name="code",
                    size=alloc_size * num_code_block_pages,
                    iscode=True,
                    start_lin_addr=self.runtime_end_addr,
                    phys_name="__section_code",
                    skip_page_map=code_skip_page_map,
                    identity_map=self.featmgr.identity_map_code,
                )
            alloc_addr = sec_addr + alloc_size

            for i in range(1, num_code_pages):
                if code_skip_page_map:
                    sec_addr = self.add_section_handler(
                        name=f"__section__code_{i}",
                        size=alloc_size,
                        iscode=True,
                        start_addr=alloc_addr,
                        phys_name="",
                        skip_page_map=code_skip_page_map,
                        skip_linker=True,
                    )
                else:
                    sec_addr = self.add_section_handler(
                        name=f"__section__code_{i}",
                        size=alloc_size,
                        iscode=True,
                        start_addr=alloc_addr,
                        start_lin_addr=alloc_addr,
                        phys_name="",
                        skip_page_map=code_skip_page_map,
                        skip_linker=True,
                    )
                # increment alloc addrs to the next available address
                alloc_addr += alloc_size
            # Every call to add_section_handler already adds the sections to the pool
            # self.pool.add_section(section_name="code")

            # Add super pages with name starting code_super
            for i in range(num_super_code_pages):
                page_name = f"code_super_{i}"
                page_phys_name = f"__section_{page_name}"
                sec_addr = self.add_section_handler(
                    name=page_name,
                    size=alloc_size,
                    iscode=True,
                    always_super=True,
                    start_addr=alloc_addr,
                    start_lin_addr=alloc_addr,
                    phys_name=page_phys_name,
                )
                # increment alloc addrs to the next available address
                alloc_addr += alloc_size
                # Every call to add_section_handler already adds the sections to the pool
                # self.pool.add_section(section_name=page_name)

            # Add user pages with name starting code_user
            for i in range(num_user_code_pages):
                page_name = f"code_user_{i}"
                page_phys_name = f"__section_{page_name}"
                sec_addr = self.add_section_handler(
                    name=page_name,
                    size=alloc_size,
                    iscode=True,
                    always_user=True,
                    start_addr=alloc_addr,
                    start_lin_addr=alloc_addr,
                    phys_name=page_phys_name,
                )
                # increment alloc addrs to the next available address
                alloc_addr += alloc_size
                # Every call to add_section_handler already adds the sections to the pool
                # self.pool.add_section(section_name=page_name)

            # M-only pages' slot in the runtime PHYS block: their chain offset when the code block
            # follows the runtime chain, else packed right after the runtime chain.
            m_off = alloc_size * (num_runtime_chain_pages + (num_code_pages + num_super_code_pages + num_user_code_pages if code_chained else 0))

            def m_addr(k):
                return SectionAddr("runtime", m_off + k * alloc_size) if m_in_runtime else alloc_addr

            # Free guest GPAs stay off M VMAs outside the code block's G reservation.
            m_shadow = alloc_size * (num_machine_code_pages + num_machine_csr_pages) if m_in_runtime and not code_chained else 0

            # Add machine code pages
            for i in range(num_machine_code_pages):
                page_name = f"code_machine_{i}"
                page_phys_name = f"__section_{page_name}"
                sec_addr = self.add_section_handler(
                    name=page_name,
                    size=alloc_size,
                    iscode=True,
                    always_user=True,
                    start_addr=m_addr(i),
                    start_lin_addr=alloc_addr,
                    phys_name=page_phys_name,
                    skip_page_map=True,
                    gshadow_size=m_shadow if i == 0 else 0,
                )
                # These sections are untranslated, so they consume no VA space -- but the
                # cursor is a section anchor, not an address, so it advances as usual.
                alloc_addr += alloc_size
                # Every call to add_section_handler already adds the sections to the pool
                # self.pool.add_section(section_name=page_name)

            # CSR Jump Table
            for i in range(num_machine_csr_pages):
                page_name = f"csr_machine_{i}"
                page_phys_name = f"__section_{page_name}"
                sec_addr = self.add_section_handler(
                    name=page_name,
                    size=alloc_size,
                    iscode=True,
                    start_addr=m_addr(num_machine_code_pages + i),
                    start_lin_addr=alloc_addr,
                    phys_name=page_phys_name,
                    skip_page_map=True,
                )
                alloc_addr += alloc_size

            for i in range(num_super_csr_pages):
                page_name = f"csr_super_{i}"
                page_phys_name = f"__section_{page_name}"
                sec_addr = self.add_section_handler(
                    name=page_name,
                    size=alloc_size,
                    iscode=True,
                    always_super=True,
                    start_addr=alloc_addr,
                    start_lin_addr=alloc_addr,
                    phys_name=page_phys_name,
                )
                alloc_addr += alloc_size

        elif section == "data" or section == "os_data":
            data_page_size = 0x1000
            adp = self.featmgr.allocated_data_pages
            size = data_page_size * adp.data
            sec_addr = self.add_section_handler(
                name=section,
                size=size,
                iscode=False,
                phys_name=f"__section_{section}",
            )

            if section == "os_data":
                self.featmgr.runtime_address_ranges.append(("__section_os_data", size))
            alloc_addr = sec_addr + data_page_size
            for i in range(1, size // data_page_size):
                sec_addr = self.add_section_handler(
                    name=f"__section_{section}_{i}",
                    size=data_page_size,
                    iscode=False,
                    phys_name="",
                    start_addr=alloc_addr,
                    start_lin_addr=alloc_addr,
                )
                # increment alloc addrs to the next available address
                alloc_addr = sec_addr + data_page_size

        elif "hart_context" == section:
            # handle hart context and stack
            # Acts as hart-local storage for test runtime environment
            # Used in single and multi-process tests
            page_size = 0x1000

            ctx = "hart_context"

            # Compute actual total section size to determine number of pages needed
            total_size = self.writer.runtime.variable_manager.get_hart_context_total_size()
            num_pages = (total_size + page_size - 1) // page_size

            # Allocate full block; sub-pages (skip_linker) fill remainder
            sec_addr = self.add_section_handler(
                name=ctx,
                size=page_size * num_pages,
                iscode=False,
                phys_name=f"__section_{ctx}",
            )
            hc_base_phys = sec_addr
            self.featmgr.runtime_address_ranges.append(("__section_hart_context", page_size * num_pages))

            # Additional pages (page table entries only, no linker sections)
            alloc_addr = sec_addr + page_size
            for i in range(1, num_pages):
                page_name = f"__page_{ctx}_{i}"
                phys_page_name = f"__section___page_{ctx}_{i}"
                sec_addr = self.add_section_handler(
                    name=page_name,
                    size=page_size,
                    iscode=False,
                    phys_name=phys_page_name,
                    start_addr=alloc_addr,
                    start_lin_addr=alloc_addr,
                    skip_linker=True,
                )
                alloc_addr = sec_addr + page_size

            # U=1 alias of hart_context for user-mode access.
            # Same physical pages, fresh VA, U bit set. Used by OS_SETUP_CHECK_EXCP
            # when force_user=1 so VU/U-mode code can write hart context without
            # needing sstatus.SUM=1 on the supervisor-only hart_context mapping.
            if self.featmgr.paging_mode != RV.RiscvPagingModes.DISABLE:
                alias_addr = self.add_section_handler(
                    name="hart_context_user",
                    size=page_size * num_pages,
                    iscode=False,
                    phys_name=f"__section_{ctx}_user",
                    start_addr=hc_base_phys,
                    skip_linker=True,
                    always_user=True,
                )
                alloc_alias_lin_addr = alias_addr + page_size
                alloc_alias_phys_addr = hc_base_phys + page_size
                for i in range(1, num_pages):
                    alias_addr = self.add_section_handler(
                        name=f"__page_{ctx}_user_{i}",
                        size=page_size,
                        iscode=False,
                        phys_name=f"__section___page_{ctx}_user_{i}",
                        start_addr=alloc_alias_phys_addr,
                        start_lin_addr=alloc_alias_lin_addr,
                        skip_linker=True,
                        always_user=True,
                    )
                    alloc_alias_lin_addr = alias_addr + page_size
                    alloc_alias_phys_addr = alloc_alias_phys_addr + page_size

            # Hart stacks (each is already 1 page)
            for hid in range(self.featmgr.num_cpus):
                stk = f"hart_stack_{hid}"
                self.add_section_handler(
                    name=stk,
                    size=page_size,
                    iscode=False,
                    phys_name=f"__section_{stk}",
                )

        elif section == "io_htif":
            # The .io_htif section contains two .align 6 directives (64-byte alignment)
            # plus two .dword values (tohost, fromhost), resulting in 0x48 bytes when
            # 64-byte aligned. Reserve 0x80 to safely cover alignment padding.
            sec_addr = self.add_section_handler(
                name="io_htif",
                size=0x80,
                iscode=False,
                identity_map=True,
                start_addr=self.featmgr.io_htif_addr,
                skip_page_map=bare_vs_over_gstage(self.featmgr),
            )

        elif section == "maplic":
            page_size = 0x1000
            n_pages = int((self.featmgr.io_maplic_size + (page_size - 1)) / page_size)
            start_addr = self.featmgr.io_maplic_addr
            for i in range(n_pages):
                sec_addr = self.add_section_handler(
                    name=f"maplic_{i}",
                    size=page_size,
                    iscode=False,
                    identity_map=True,
                    start_addr=start_addr,
                    skip_linker=True,
                    skip_page_map=bare_vs_over_gstage(self.featmgr),
                )
                start_addr += page_size

        elif section == "saplic":
            page_size = 0x1000
            n_pages = int((self.featmgr.io_saplic_size + (page_size - 1)) / page_size)
            start_addr = self.featmgr.io_saplic_addr
            for i in range(n_pages):
                sec_addr = self.add_section_handler(
                    name=f"saplic_{i}",
                    size=page_size,
                    iscode=False,
                    identity_map=True,
                    start_addr=start_addr,
                    skip_linker=True,
                )
                start_addr += page_size

        elif section == "imsic_mfile":
            start_addr = self.featmgr.io_imsic_mfile_addr
            page_size = 0x1000
            for i in range(self.featmgr.num_cpus):
                sec_addr = self.add_section_handler(
                    name=f"imsic_mfile_{i}", size=page_size, iscode=False, identity_map=True, start_addr=start_addr, skip_linker=True, skip_page_map=bare_vs_over_gstage(self.featmgr)
                )
                start_addr += self.featmgr.io_imsic_mfile_stride

        elif section == "imsic_sfile":
            start_addr = self.featmgr.io_imsic_sfile_addr
            page_size = 0x1000
            for i in range(self.featmgr.num_cpus):
                sec_addr = self.add_section_handler(name=f"imsic_sfile_{i}", size=page_size, iscode=False, identity_map=True, start_addr=start_addr, skip_linker=True)
                start_addr += self.featmgr.io_imsic_sfile_stride

        elif section == "text":
            pass

        elif section == "selfcheck_data":
            # Selfcheck data section for saving architectural state
            per_hart_size = 8 + SELFCHECK_CHECKSUM_SIZE * self.featmgr.repeat_times * (len(self.pool.discrete_tests) + 2)
            skip_page_map = False

            # Total size = per_hart_size * num_cpus, rounded up to 4KB
            total_size = per_hart_size * self.featmgr.num_cpus
            total_size = ((total_size + 0xFFF) // 0x1000) * 0x1000
            num_selfcheck_pages = total_size // 0x1000
            alloc_size = 0x1000

            sec_addr = self.add_section_handler(
                name="selfcheck_data",
                size=total_size,
                iscode=False,
                phys_name="__section_selfcheck_data",
                skip_page_map=skip_page_map,
            )
            alloc_addr = sec_addr + alloc_size
            for i in range(1, num_selfcheck_pages):
                sec_addr = self.add_section_handler(
                    name=f"__section__selfcheck_data_{i}",
                    size=alloc_size,
                    iscode=False,
                    phys_name="",
                    start_addr=alloc_addr,
                    skip_page_map=skip_page_map,
                )
                alloc_addr = sec_addr + alloc_size
        elif section == "test_execution_data":
            # Per-hart: test_counter(8) + current_test_ptr(8) + (test_tracker, m_time)[256]
            page_size = 0x1000
            num_pages = (self.featmgr.num_cpus * TEST_EXECUTION_DATA_PER_HART_SIZE + 0xFFF) // page_size
            sec_addr = self.add_section_handler(
                name="test_execution_data",
                size=num_pages * page_size,
                iscode=False,
                phys_name="__section_test_execution_data",
                skip_page_map=True,
            )
            alloc_addr = sec_addr + page_size
            for i in range(1, num_pages):
                sec_addr = self.add_section_handler(
                    name=f"__page_test_execution_data_{i}",
                    size=page_size,
                    iscode=False,
                    phys_name="",
                    start_addr=alloc_addr,
                    skip_page_map=True,
                )
                alloc_addr = sec_addr + page_size
        elif section == "link_text":
            page_size = 0x1000
            text_pages = self.featmgr.allocated_code_pages.link_text
            rodata_pages = self.featmgr.allocated_data_pages.link_rodata
            data_pages = self.featmgr.allocated_data_pages.link_data
            text_bytes = text_pages * page_size
            rodata_bytes = rodata_pages * page_size
            data_bytes = data_pages * page_size
            untranslated = self.featmgr.paging_mode == RV.RiscvPagingModes.DISABLE and self.featmgr.paging_g_mode == RV.RiscvPagingModes.DISABLE
            text_base = self.add_section_handler(
                name="link_text",
                size=text_bytes,
                iscode=True,
                writable=False,
                phys_name="__section_link_text",
            )
            if not untranslated:
                for i in range(1, text_pages):
                    self.add_section_handler(
                        name=f"__page_link_text_{i}",
                        size=page_size,
                        iscode=True,
                        writable=False,
                        phys_name=f"__section___page_link_text_{i}",
                        start_addr=text_base + i * page_size,
                        start_lin_addr=text_base + i * page_size,
                        skip_linker=True,
                    )
            rodata_base = self.add_section_handler(
                name="link_rodata",
                size=rodata_bytes,
                iscode=False,
                writable=False,
                phys_name="__section_link_rodata",
                start_addr=text_base + text_bytes,
                start_lin_addr=text_base + text_bytes,
            )
            if not untranslated:
                for i in range(1, rodata_pages):
                    self.add_section_handler(
                        name=f"__page_link_rodata_{i}",
                        size=page_size,
                        iscode=False,
                        writable=False,
                        phys_name=f"__section___page_link_rodata_{i}",
                        start_addr=rodata_base + i * page_size,
                        start_lin_addr=rodata_base + i * page_size,
                        skip_linker=True,
                    )
            data_base = self.add_section_handler(
                name="link_data",
                size=data_bytes,
                iscode=False,
                writable=True,
                phys_name="__section_link_data",
                start_addr=rodata_base + rodata_bytes,
                start_lin_addr=rodata_base + rodata_bytes,
            )
            if not untranslated:
                for i in range(1, data_pages):
                    self.add_section_handler(
                        name=f"__page_link_data_{i}",
                        size=page_size,
                        iscode=False,
                        writable=True,
                        phys_name=f"__section___page_link_data_{i}",
                        start_addr=data_base + i * page_size,
                        start_lin_addr=data_base + i * page_size,
                        skip_linker=True,
                    )
        else:
            log.error(f"Unknown section: {section}")

    def add_section_handler(
        self,
        name,
        size,
        iscode,
        start_addr=None,
        start_lin_addr=None,
        identity_map=False,
        always_super=False,
        always_user=False,
        phys_name="",
        skip_linker=False,
        skip_page_map=False,
        gshadow_size=None,
        writable=True,
    ):
        """Declare one section page to RieMap -- allocation + mapping happen there.

        This records a :class:`SectionSpec` describing how RieMap places and maps the
        page, and returns a *symbolic* anchor naming this section -- not an address, and
        not one per address space. Because a :class:`SectionAddr` supports ``+``, the
        contiguity threading in :meth:`handle_sections` (``addr + size``) is preserved:
        a fixed ``int`` start stays a pinned address, a ``SectionAddr`` becomes an
        ``OffsetFrom`` this anchor, and ``None`` is a free draw RieMap chooses.

        ``start_addr`` / ``start_lin_addr`` accept an ``int`` (pinned), a
        :class:`SectionAddr` (relative to another section), or ``None`` (free). They
        constrain the two sides independently, so passing the *same* anchor to both means
        "contiguous with that section in both domains" -- each side resolving against that
        section's own PA / VA. Passing different anchors is how an alias chains its VAs off
        itself while chaining its PAs off the section it aliases.

        ``gshadow_size`` (bare VS with GPA != HPA only) reserves that many bytes of G space at an
        untranslated section's address, so no guest GPA shares its linker VMA. ``None`` shadows
        the section's own size unless it is placed relative to another section.
        """
        if self.featmgr.paging_mode == RV.RiscvPagingModes.DISABLE and self.featmgr.paging_g_mode == RV.RiscvPagingModes.DISABLE:
            skip_page_map = True
        if self.featmgr.paging_mode == RV.RiscvPagingModes.DISABLE and not bare_vs_over_gstage(self.featmgr):
            # No translation at all: VA == PA. A bare VS-stage over a G-stage keeps its GPAs apart.
            identity_map = True
        if not (skip_page_map and bare_vs_over_gstage(self.featmgr)):
            gshadow_size = 0
        elif gshadow_size is None:
            gshadow_size = 0 if isinstance(start_addr if start_addr is not None else start_lin_addr, SectionAddr) else size
        if identity_map:
            if start_addr is None and start_lin_addr is not None:
                start_addr = start_lin_addr
            start_lin_addr = None

        def placement(val):
            if val is None:
                return _Placement()
            if isinstance(val, SectionAddr):
                return _Placement(anchor=val.anchor, offset=val.offset)
            return _Placement(exact=val)

        phys_name_final = phys_name if phys_name else f"{name}_phys"

        if skip_page_map:
            # No translation at all: a bare physical address (+ a linker section whose VMA
            # IS its LMA). There is no linear side to place, so a start_lin_addr is only a
            # fallback source for the physical address -- never a VMA of its own. When the
            # anchor is a mapped section this address still tracks the anchor's VA, so an
            # untranslated member of a mapped section block stays inside that block; see
            # ``_AddrReq.anchor_va``.
            phys = placement(start_addr if start_addr is not None else start_lin_addr)
            lin = _Placement()
            identity = True
        elif start_addr is not None and start_lin_addr is not None:
            phys, lin, identity = placement(start_addr), placement(start_lin_addr), False
        elif start_addr is not None:
            phys = placement(start_addr)
            lin, identity = (placement(start_addr), True) if identity_map else (_Placement(), False)
        elif start_lin_addr is not None:
            if identity_map:
                phys, lin, identity = placement(start_lin_addr), placement(start_lin_addr), True
            else:
                phys, lin, identity = _Placement(), placement(start_lin_addr), False
        else:
            phys, lin, identity = _Placement(), _Placement(), bool(identity_map)

        self.pool.section_specs.append(
            SectionSpec(
                name=name,
                phys_name=phys_name_final,
                size=size,
                phys=phys,
                lin=lin,
                iscode=iscode,
                writable=writable,
                always_super=always_super,
                always_user=always_user,
                skip_page_map=skip_page_map,
                skip_linker=skip_linker,
                identity=identity,
                gshadow_size=gshadow_size,
            )
        )
        return SectionAddr(name, 0)

    def generate_init_mem(self):
        for init_mem_name in self.pool.get_parsed_init_mem_addrs():
            log.debug(f"Adding init_mem section {init_mem_name}")
            section_name = self.pool.resolve_canonical_lin_name(init_mem_name, self.pool.runtime_map().name)
            self.pool.add_section(section_name=section_name, bss=self.pool.is_parsed_init_mem_zero(init_mem_name))

    def generate_sections(self):
        if not self.featmgr.wysiwyg:
            # We need to explicitely add 'runtime' section since we moved to using '.section .code' for the user tests, which will be in
            # different section than the .runtime
            # .runtime will contain mostly the operating system code
            self.pool.add_parsed_sections(val="runtime", index=0)
        for section in self.os_data_sections:
            self.pool.add_parsed_sections(val=section)
        for section in self.io_sections:
            self.pool.add_parsed_sections(val=section)
        for section in self.debug_rom_sections:
            self.pool.add_parsed_sections(val=section)

        sections = self.pool.get_parsed_sections()
        if self.featmgr.uses_link_sections():
            sections.append("link_text")
        sections = list(dict.fromkeys(sections))
        for section_name in sections:
            self.handle_sections(section_name)
