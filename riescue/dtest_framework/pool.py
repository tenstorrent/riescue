# SPDX-FileCopyrightText: © 2025 Tenstorrent AI ULC
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

import logging
import re
import copy
from dataclasses import dataclass
from pathlib import Path
from typing import Collection, Optional, TYPE_CHECKING, Tuple

if TYPE_CHECKING:
    from riescue.riemap.result import AllocationResult
    from riescue.dtest_framework.generator.pt_request_builder import Translation

import riescue.lib.enums as RV
from riescue.dtest_framework.lib.pma import PmaInfo, PmaRegion
from riescue.dtest_framework.lib.pmp import PmpRegion
from riescue.dtest_framework.parser import (
    ParsedTestHeader,
    ParsedRandomData,
    ParsedReserveMemory,
    ParsedRandomAddress,
    ParsedPageMapping,
    ParsedPageMap,
    ParsedVectoredInterrupt,
    ParsedCustomHandler,
    ParsedVectorDelegation,
    ParsedCsrAccess,
    ParsedTriggerConfig,
    ParsedDebugBlock,
    ParsedTriggerDisable,
    ParsedTriggerEnable,
    AiaConfig,
)
from riescue.lib.address import Address
from riescue.dtest_framework.lib.discrete_test import DiscreteTest
from riescue.dtest_framework.page_maps import MAP_OS, MapRole, MapStage, PageMapInfo, is_predeclared_os_shared



log = logging.getLogger(__name__)


@dataclass
class SectionInfo:
    """Holds both the virtual memory address (VMA) and load/physical memory address
    (LMA) for a section. RiescueD's own concept -- riemap knows nothing about sections."""

    vma: int
    lma: int  # HPA
    # True when the section was declared with ``;#init_memory.zero`` and must be
    # emitted as BSS (NOBITS + NOLOAD) rather than file-backed PROGBITS.
    bss: bool = False
    gpa: Optional[int] = None  # set only for a mapped section in a virtualized test


@dataclass
class PageInfo:
    """RiescueD's own lightweight page record: a mapped page's names + resolved
    addresses, as read back from RieMap's ``AllocationResult`` (see
    ``generator._readback_allocation``). This is *not* riemap's walker page -- riemap
    owns the actual page-table tree and its own (address-keyed, unnamed) page
    bookkeeping; this is only what RiescueD's own name-keyed lookups need (section /
    init_mem address resolution, see :meth:`Pool.add_section`)."""

    name: str
    phys_name: str
    lin_addr: Optional[int] = None
    phys_addr: Optional[int] = None  # HPA
    alias: bool = False
    in_private_map: bool = False
    guest_phys_name: str = ""
    guest_phys_addr: Optional[int] = None  # set only in a virtualized test


def gpa_equate_name(lin_name: str) -> str:
    """The ``<lin>__gpa`` equate naming a page's guest-physical address."""
    return f"{lin_name}__gpa"


def phys_equate_name(lin_name: str) -> str:
    """The ``<lin>__phys`` equate naming a page's (host-)physical address."""
    return f"{lin_name}__phys"


def alias_guest_phys_name(source_lin_name: str) -> str:
    """The ``guest_phys_name`` a page and its aliases share when they opt into one GPA."""
    return f"{source_lin_name}__guest_phys"


class Pool:
    """
    Pool module holds all the assets/resources pool that's needed to build the simulation state
    - data
    - addresses
        - linear
        - physical
    - pagetables
    - test headers
    - misc information
    """

    # Boundary between a linear/phys name and its page-map name. Map names must not
    # contain this character, so a plain join is unambiguous given a known map set.
    _map_separator: str = "."

    def __init__(self):
        # Parsed structures
        self.parsed_random_data: dict[str, ParsedRandomData] = dict()
        self.parsed_res_mem: dict[str, ParsedReserveMemory] = dict()
        self.parsed_random_addrs: dict[str, ParsedRandomAddress] = dict()
        self.raw_parsed_page_mappings: list[ParsedPageMapping] = []
        self.parsed_page_mappings: dict[tuple[str, str], ParsedPageMapping] = dict()
        self.parsed_page_mappings_with_lin_name: dict[str, list[str]] = dict()
        # base -> map suffixes of parsed_page_mappings_with_lin_name keys stored as ``base.suffix``
        self._lin_name_suffixes: dict[str, set[str]] = dict()
        # phys_name -> the parsed_page_mappings slots carrying it, in the order they joined
        self._parsed_page_mappings_by_phys_name: dict[str, dict[tuple[str, str], ParsedPageMapping]] = dict()
        self.parsed_page_maps: dict[str, ParsedPageMap] = dict()
        self.parsed_test_header: Optional[ParsedTestHeader] = None
        self.parsed_discrete_tests: dict[str, str] = dict()
        # ;#debug_block() bodies in file order (code run in debug mode from the debug ROM)
        self.parsed_debug_blocks: list[ParsedDebugBlock] = []
        self.parsed_init_mem_addrs: list[str] = []
        # Linear names declared with ``;#init_memory.zero`` (BSS / NOBITS).
        self.parsed_init_mem_zero_addrs: set[str] = set()
        self.parsed_vectored_interrupts: list[ParsedVectoredInterrupt] = []
        self.parsed_custom_handlers: list[ParsedCustomHandler] = []
        self.parsed_vector_delegations: list[ParsedVectorDelegation] = []
        # Interrupt handler pointers: equate_name → default_label.
        # TrapHandler registers an entry here during generate() for each vector that has a
        # custom per-segment handler.  OpSys reads this in generate()/generate_equates() to
        # emit a writable .dword in .os_data and a pair of VA/PA equates so that PROLOGUE/
        # EPILOGUE macros and the vector jump stubs can reach them via li (no PC-relative la).
        self._interrupt_handler_pointers: dict[str, str] = {}
        self.parsed_csr_accesses: dict[str, dict[str, ParsedCsrAccess]] = {}
        self.parsed_sections: list[str] = []
        self.aia = AiaConfig()
        self.parsed_trigger_configs: list[ParsedTriggerConfig] = []
        self.parsed_trigger_disable: list[ParsedTriggerDisable] = []
        self.parsed_trigger_enable: list[ParsedTriggerEnable] = []
        # Address pool from one or more ;#rand_mem_breakpoint_pool(addresses=[...]) directives.
        # All instances accumulate into this list; duplicates are filtered later by the apply step.
        self.parsed_rand_mem_bp_pool: list[str] = []
        # Code label pool from ;#rand_code_breakpoint_pool(addresses=[...]) directives (--set_trigger execute breakpoints).
        self.parsed_rand_code_bp_pool: list[str] = []
        # ;#set_trigger_expect_all_fired: every trigger armed by --set_trigger must fire before the test may pass.
        self.rand_breakpoint_expect_all_fired: bool = False

        # Structures to hold processed data
        self.discrete_tests: dict[str, DiscreteTest] = dict()
        self.random_data: dict[str, int] = dict()
        self.random_addrs: dict[str, "Address"] = dict()
        self.page_maps: dict[str, "PageMapInfo"] = dict()
        # The riemap build result (roots, page-table trees, allocated addresses).
        # riemap owns all page-table building and address allocation; RiescueD reads
        # the trees + roots back out of here to emit assembly and program satp/hgatp.
        self.allocation_result: "Optional[AllocationResult]" = None
        # The object-keyed Translation build_page_tables() built the result from
        # (page_names/page_source/space_names/...). RiescueD keeps this alongside the
        # AllocationResult so assembly_writer can name spaces/pages without riemap
        # ever assigning names of its own.
        self.page_translation: "Optional[Translation]" = None
        # Section page layout RiescueD declares (SectionSpec, in layout order). riemap
        # allocates + maps these alongside the page mappings; the read-back fills each
        # section's address into random_addrs + sections from the build result.
        self.section_specs: list = []
        self.sections: dict[str, SectionInfo] = dict()
        self.pma_regions: PmaRegion = PmaRegion()
        self.pma_random_regions: list[PmaInfo] = []  # randomized decoys; kept out of PmaRegion consolidation
        # Generic ExcludedRegion list kept 1:1 with pma_random_regions; RieMap sees only this.
        self.pma_random_exclusions: list = []
        self.alias_exclusions: list = []  # memory-map ranges that show another range's storage
        self.pmp_regions: PmpRegion = PmpRegion()
        # --pte_in_pma_pct root draws: (space, None) root / (VS map, g-level) of its g-stage walk -> {domain: Need}
        self.pte_root_needs: dict = {}

        # os include files
        self.runtime_files: list[str] = ["loader", "os", "exception"]

        self.testname: str = ""  # Update once we know the commandline args

    def set_pma_random_regions(self, regions: list[PmaInfo]) -> None:
        """Replace decoys and keep the aligned generic exclusion list in sync."""
        self.pma_random_regions[:] = list(regions)
        self.pma_random_exclusions[:] = [region.excluded_region() for region in self.pma_random_regions]

    def extend_pma_random_regions(self, regions: list[PmaInfo]) -> None:
        """Append decoys and keep the aligned generic exclusion list in sync."""
        self.pma_random_regions.extend(regions)
        self.pma_random_exclusions.extend(region.excluded_region() for region in regions)

    def truncate_pma_random_regions(self, count: int, keep: Optional[list[PmaInfo]] = None) -> None:
        """Truncate decoys and exclusions together so non-emitted decoys stop excluding draws.

        Decoys in ``keep`` (adopted as placement regions) move to the front first, so the
        emitted prefix never drops one.
        """
        kept = [region for region in self.pma_random_regions if any(region is k for k in keep or ())]
        if len(kept) > count:
            raise ValueError(f"PMA randomization: {len(kept)} adopted decoy regions need emitting but only {count} PMA entries are left for decoys")
        if kept:
            self.set_pma_random_regions(kept + [region for region in self.pma_random_regions if not any(region is k for k in kept)])
        del self.pma_random_regions[count:]
        del self.pma_random_exclusions[count:]

    # parsed_random_data setters and getters
    def add_parsed_data(self, parsed_random_data: ParsedRandomData) -> None:
        if parsed_random_data.name in self.parsed_random_data:
            raise ValueError(f"{parsed_random_data.name} is already defined")

        self.parsed_random_data[parsed_random_data.name] = parsed_random_data

    def get_parsed_datum(self, key: str) -> ParsedRandomData:
        return self.parsed_random_data[key]

    def get_parsed_data(self) -> dict[str, ParsedRandomData]:
        return self.parsed_random_data

    # parsed_reserve_memory setters and getters
    def add_parsed_res_mem(self, parsed_res_mem: ParsedReserveMemory) -> None:
        parsed_res_mem.name = f"{parsed_res_mem.name}_{parsed_res_mem.addr_type}"
        if parsed_res_mem.name in self.parsed_res_mem:
            if self.parsed_res_mem[parsed_res_mem.name].addr_type == parsed_res_mem.addr_type:
                raise ValueError(f"{parsed_res_mem.name} is already defined")

        self.parsed_res_mem[parsed_res_mem.name] = parsed_res_mem

    def get_parsed_res_mem(self, key: str) -> ParsedReserveMemory:
        return self.parsed_res_mem[key]

    def get_parsed_res_mems(self) -> dict[str, ParsedReserveMemory]:
        return self.parsed_res_mem

    # parsed_random_addr setters and getters
    def random_addr_exists(self, addr_name: str) -> bool:
        return addr_name in self.random_addrs

    def parsed_random_addr_exists(self, addr_name: str) -> bool:
        if addr_name in self.parsed_random_addrs:
            return True

        return False

    def add_parsed_addr(self, parsed_random_addr: ParsedRandomAddress, force_overwrite: bool = False) -> None:
        if parsed_random_addr.name in self.parsed_random_addrs and not force_overwrite:
            raise ValueError(f"{parsed_random_addr.name} is already defined")

        self.parsed_random_addrs[parsed_random_addr.name] = parsed_random_addr

    def get_parsed_addr(self, key: str) -> ParsedRandomAddress:
        return self.parsed_random_addrs[key]

    def get_parsed_addrs(self) -> dict[str, ParsedRandomAddress]:
        return self.parsed_random_addrs

    # parsed_page_mappings setters and getters
    def parsed_page_mapping_exists(self, lin_name: str, map_name: str) -> bool:
        return (lin_name, map_name) in self.parsed_page_mappings

    def _validate_map_name(self, map_name: str) -> None:
        """Reject map names that contain ``_map_separator``.

        Called from ``;#page_map`` parsing. Combined names are ``f"{name}.{map}"``;
        dots inside the map half would make the boundary ambiguous.
        """
        sep = self._map_separator
        if sep in map_name:
            raise ValueError(f"page map name {map_name!r} must not contain map separator {sep!r}")

    def append_map_to_name(self, name: str, map_name: str) -> str:
        """Join a linear/phys name with a page-map name into one self-describing string.

        Encoding is a plain ``f"{name}.{map}"`` join. Map names must not contain
        ``_map_separator`` (see :meth:`_validate_map_name`); linear names may.
        :meth:`split_name_map` recovers both halves by splitting on the last
        separator and checking the map half against known private maps.
        """
        return f"{name}{self._map_separator}{map_name}"

    def split_name_map(self, name: str) -> Tuple[str, str]:
        """Split a combined ``lin.map`` name produced by :meth:`append_map_to_name`.

        Uses the last ``_map_separator`` as the boundary. Returns ``("", "")`` unless
        the suffix is a known private (non OS-shared) map, so bare
        dotted linear names like ``vzext.vf4_...`` do not false-split.
        """
        sep = self._map_separator
        if sep not in name:
            return ("", "")
        lin_name, map_name = name.rsplit(sep, 1)
        if lin_name == "" or map_name == "":
            return ("", "")
        # Combined names are only produced for private maps. OS-shared maps are
        # excluded so a bare ``foo.map_os`` cannot false-match.
        if map_name not in self.parsed_page_maps and map_name not in self.page_maps:
            return ("", "")
        if self.is_os_shared_map(map_name):
            return ("", "")
        return (lin_name, map_name)

    def shared_guest_phys_name(self, guest_phys_name: str, phys_name: str) -> str:
        """The ``guest_phys_name`` a mapping's GPA is keyed by (empty for none, ``&random`` or a ``name+offset``).

        Private-map copies share the GPA exactly when they share the HPA: the ``.map`` suffix is
        dropped for a named phys and kept for ``&random`` (each copy draws its own HPA). A declared
        ``type=guest_physical`` address is one GPA for every copy."""
        if not guest_phys_name or "+" in guest_phys_name:
            return ""
        bare, _ = self.split_name_map(guest_phys_name)
        if guest_phys_name == "&random" or bare == "&random":
            return ""
        if bare and self.parsed_random_addr_exists(bare):
            # A declared guest_physical address is one GPA for every copy.
            return bare
        if not bare or self.split_name_map(phys_name)[0] == "&random":
            return guest_phys_name
        return bare

    def _suffixed_lin_name(self, lin_name: str) -> Optional[str]:
        """The stored ``lin_name.map`` key for the first page map carrying ``lin_name`` only in suffixed form."""
        suffixes = self._lin_name_suffixes.get(lin_name)
        if suffixes is None or self.split_name_map(lin_name)[0] != "":
            return None
        for m in self.page_maps:
            if m in suffixes:
                return self.append_map_to_name(lin_name, m)
        return None

    def parsed_page_mapping_with_lin_name_exists(self, lin_name: str) -> bool:
        return lin_name in self.parsed_page_mappings_with_lin_name or self._suffixed_lin_name(lin_name) is not None

    def get_parsed_page_mapping_with_lin_name(self, lin_name: str) -> list[str]:
        map_names = self.parsed_page_mappings_with_lin_name.get(lin_name)
        if map_names is not None:
            return map_names
        suffixed = self._suffixed_lin_name(lin_name)
        if suffixed is None:
            raise KeyError(lin_name)
        return self.parsed_page_mappings_with_lin_name[suffixed]

    def add_parsed_page_mapping(self, parsed_page_mapping: ParsedPageMapping) -> None:
        lin_name = parsed_page_mapping.lin_name
        name_map = self.split_name_map(lin_name)
        if name_map[0] != "":
            lin_name = name_map[0]
        map_names = self.parsed_page_mappings_with_lin_name.get(lin_name)
        if map_names is None:
            map_names = self.parsed_page_mappings_with_lin_name[lin_name] = []
            # Unsplit ``lin.map`` names: the map may only become known later (see _suffixed_lin_name).
            base, sep, suffix = lin_name.rpartition(self._map_separator)
            if sep:
                self._lin_name_suffixes.setdefault(base, set()).add(suffix)
        if (len(parsed_page_mapping.page_maps) == 0) or not parsed_page_mapping.in_private_map:
            map_keys = [MAP_OS]
        else:
            map_keys = parsed_page_mapping.page_maps
        groups = self._parsed_page_mappings_by_phys_name
        phys_name = parsed_page_mapping.phys_name
        for map_key in map_keys:
            key = (lin_name, map_key)
            replaced = self.parsed_page_mappings.get(key)
            self.parsed_page_mappings[key] = parsed_page_mapping
            if replaced is None:
                map_names.append(map_key)
            elif replaced.phys_name != phys_name:
                old = groups[replaced.phys_name]
                del old[key]
                if not old:
                    del groups[replaced.phys_name]
            groups.setdefault(phys_name, {})[key] = parsed_page_mapping

    def parsed_phys_name_exists(self, phys_name: str) -> bool:
        """Whether any parsed page mapping added so far carries ``phys_name``."""
        return phys_name in self._parsed_page_mappings_by_phys_name

    def get_parsed_page_mappings_with_phys_name(self, phys_name: str) -> Collection[ParsedPageMapping]:
        """The parsed page mappings carrying ``phys_name``, in the order their slots joined it."""
        group = self._parsed_page_mappings_by_phys_name.get(phys_name)
        return group.values() if group is not None else ()

    def page_mapping_for_name(self, name: str) -> Optional[ParsedPageMapping]:
        """The parsed page mapping an equate ``name`` denotes: as a lin_name first, else the first carrying it as phys_name."""
        lin_name = name
        map_names = self.parsed_page_mappings_with_lin_name.get(name)
        if map_names is None and name in self._lin_name_suffixes:
            lin_name = self._suffixed_lin_name(name) or name
            map_names = self.parsed_page_mappings_with_lin_name.get(lin_name)
        if map_names:
            return self.parsed_page_mappings[lin_name, map_names[0]]
        group = self._parsed_page_mappings_by_phys_name.get(name)
        return next(iter(group.values())) if group else None

    def get_parsed_page_mappings(self) -> dict[tuple[str, str], ParsedPageMapping]:
        return self.parsed_page_mappings

    def get_parsed_page_mapping(self, key1: str, key2: str) -> ParsedPageMapping:
        lin_name = key1
        name_map = self.split_name_map(key1)
        if name_map[0] != "":
            lin_name = name_map[0]
        return self.parsed_page_mappings[lin_name, key2]

    def resolve_canonical_lin_name(self, lin_name: str, map_name: str) -> str:
        """If lin_name is an alias in map_name, return the canonical (non-alias) lin_name
        that shares the same phys_name. Otherwise return lin_name unchanged."""
        if not self.parsed_page_mapping_exists(lin_name, map_name):
            return lin_name
        ppm = self.get_parsed_page_mapping(lin_name, map_name)
        if not ppm.alias:
            return lin_name
        for (other_lin, other_map), other_ppm in self._parsed_page_mappings_by_phys_name[ppm.phys_name].items():
            if other_map == map_name and not other_ppm.alias:
                return other_lin
        return lin_name

    def add_parsed_page_map(self, parsed_page_map: ParsedPageMap) -> None:
        self.parsed_page_maps[parsed_page_map.name] = parsed_page_map

    def get_parsed_page_maps(self) -> dict[str, ParsedPageMap]:
        return self.parsed_page_maps

    def get_parsed_page_map(self, key: str) -> ParsedPageMap:
        return self.parsed_page_maps[key]

    # test_header setters and getters
    def add_test_header(self, parsed_test_header: ParsedTestHeader) -> None:
        self.parsed_test_header = parsed_test_header

    def get_test_header(self) -> Optional[ParsedTestHeader]:
        return self.parsed_test_header

    # discrete_test setters and getters
    def add_parsed_discrete_test(self, parsed_discrete_test: str) -> None:
        self.parsed_discrete_tests[parsed_discrete_test] = parsed_discrete_test

    def get_parsed_discrete_tests(self) -> dict[str, str]:
        return self.parsed_discrete_tests

    def get_parsed_discrete_test(self, key: str) -> str:
        return self.parsed_discrete_tests[key]

    # debug blocks: ;#debug_block() bodies, unique by name
    def add_parsed_debug_block(self, block: ParsedDebugBlock) -> None:
        if any(b.name == block.name for b in self.parsed_debug_blocks):
            raise ValueError(f"duplicate ;#debug_block(name={block.name})")
        self.parsed_debug_blocks.append(block)

    def get_parsed_debug_blocks(self) -> list[ParsedDebugBlock]:
        return self.parsed_debug_blocks

    # init_mem_addrs setters and getters
    def add_parsed_init_mem_addr(self, val: str, *, zero: bool = False) -> None:
        self.parsed_init_mem_addrs.append(val)
        if zero:
            self.parsed_init_mem_zero_addrs.add(val)

    def is_parsed_init_mem_zero(self, val: str) -> bool:
        return val in self.parsed_init_mem_zero_addrs

    def init_mem_zero_size(self, section_name: str) -> int:
        """Byte size of a ``;#init_memory.zero`` section: its ``random_addr`` size."""
        lin_name = self.split_name_map(section_name)[0] or section_name
        if lin_name not in self.parsed_random_addrs:
            raise ValueError(f";#init_memory.zero @{section_name} needs a ;#random_addr named {lin_name} to size it")
        return self.parsed_random_addrs[lin_name].size

    def get_parsed_init_mem_addr(self, key: int) -> str:
        return self.parsed_init_mem_addrs[key]

    def get_parsed_init_mem_addrs(self) -> list[str]:
        return self.parsed_init_mem_addrs

    def add_parsed_vectored_interrupt(self, parsed_vectored_interrupt: ParsedVectoredInterrupt) -> None:
        self.parsed_vectored_interrupts.append(parsed_vectored_interrupt)

    def add_parsed_custom_handler(self, parsed_custom_handler: ParsedCustomHandler) -> None:
        self.parsed_custom_handlers.append(parsed_custom_handler)

    def add_parsed_vector_delegation(self, parsed_vector_delegation: ParsedVectorDelegation) -> None:
        self.parsed_vector_delegations.append(parsed_vector_delegation)

    def add_parsed_csr_access(self, parsed_csr_access: ParsedCsrAccess) -> None:
        csr_name = parsed_csr_access.csr_name
        read_write_set_clear = parsed_csr_access.read_write_set_clear
        # For write_subfield/read_subfield, qualify the key with the field name
        # so that multiple fields on the same CSR each get their own jump table entry.
        if read_write_set_clear in ("write_subfield", "read_subfield"):
            if not parsed_csr_access.field:
                raise ValueError(f"csr_rw {read_write_set_clear} for {csr_name} requires a field parameter")
            read_write_set_clear = f"{read_write_set_clear}_{parsed_csr_access.field}"
            parsed_csr_access.read_write_set_clear = read_write_set_clear
        # Qualify key with _force_machine so that force_machine and
        # non-force_machine accesses for the same CSR+operation coexist.
        key = read_write_set_clear
        if parsed_csr_access.force_machine_rw:
            key = f"{read_write_set_clear}_force_machine"
        if csr_name in self.parsed_csr_accesses and key in self.parsed_csr_accesses[csr_name]:
            return
        if csr_name not in self.parsed_csr_accesses:
            self.parsed_csr_accesses[csr_name] = {}
        self.parsed_csr_accesses[csr_name][key] = parsed_csr_access

    def get_parsed_csr_accesses(self) -> dict[str, dict[str, ParsedCsrAccess]]:
        return self.parsed_csr_accesses

    def get_parsed_csr_access(self, csr: str, read_write_set_clear: str, field: str | None = None, force_machine_rw: bool = False) -> ParsedCsrAccess:
        lookup_key = read_write_set_clear
        if read_write_set_clear in ("write_subfield", "read_subfield") and field:
            lookup_key = f"{read_write_set_clear}_{field}"
        if force_machine_rw:
            lookup_key = f"{lookup_key}_force_machine"
        return self.parsed_csr_accesses[csr][lookup_key]

    def get_next_csr_id(self) -> int:
        max_id = 0
        for csr_group in self.parsed_csr_accesses.values():
            for csr in csr_group.values():
                max_id = max(max_id, csr.csr_id)
        return max_id + 1

    # parsed_trigger_config / disable / enable
    def add_parsed_trigger_config(self, cfg: ParsedTriggerConfig) -> None:
        self.parsed_trigger_configs.append(cfg)

    def add_parsed_trigger_disable(self, cfg: ParsedTriggerDisable) -> None:
        self.parsed_trigger_disable.append(cfg)

    def add_parsed_trigger_enable(self, cfg: ParsedTriggerEnable) -> None:
        self.parsed_trigger_enable.append(cfg)

    def get_parsed_trigger_configs(self) -> list[ParsedTriggerConfig]:
        return self.parsed_trigger_configs

    def get_parsed_trigger_disable(self) -> list[ParsedTriggerDisable]:
        return self.parsed_trigger_disable

    def get_parsed_trigger_enable(self) -> list[ParsedTriggerEnable]:
        return self.parsed_trigger_enable

    def trigger_shadow_slot_count(self) -> int:
        """Number of per-trigger tdata1 shadow slots required by this test.

        The runtime ``trigger_saved_tdata1`` array is addressed by trigger
        ``index`` (``trigger_saved_tdata1 + index*8``), so it must span every
        index used by any ``;#trigger_config/enable/disable`` directive --
        i.e. ``max(index) + 1`` (0 when the test uses no triggers). Derived
        from already-parsed directives so the runtime allocation and the
        assembly_writer bound check stay in lock-step from the same data.
        """
        indices = [c.index for c in self.parsed_trigger_configs]
        indices += [e.index for e in self.parsed_trigger_enable]
        indices += [d.index for d in self.parsed_trigger_disable]
        return (max(indices) + 1) if indices else 0

    # parsed_rand_mem_bp_pool — accumulates addresses across multiple
    # ;#rand_mem_breakpoint_pool(addresses=[...]) directive instances.
    def add_parsed_rand_mem_bp_addresses(self, addrs: list[str]) -> None:
        self.parsed_rand_mem_bp_pool.extend(addrs)

    def get_parsed_rand_mem_bp_pool(self) -> list[str]:
        return self.parsed_rand_mem_bp_pool

    # parsed_rand_code_bp_pool — code labels accumulated across
    # ;#rand_code_breakpoint_pool(addresses=[...]) directive instances.
    def add_parsed_rand_code_bp_addresses(self, labels: list[str]) -> None:
        self.parsed_rand_code_bp_pool.extend(labels)

    def get_parsed_rand_code_bp_pool(self) -> list[str]:
        return self.parsed_rand_code_bp_pool

    def set_rand_breakpoint_expect_all_fired(self) -> None:
        self.rand_breakpoint_expect_all_fired = True

    def get_rand_breakpoint_expect_all_fired(self) -> bool:
        return self.rand_breakpoint_expect_all_fired

    # random structures
    # random_data setters and getters
    def add_random_datum(self, key: str, val: int) -> None:
        self.random_data[key] = val

    def get_random_data(self) -> dict[str, int]:
        return self.random_data

    def get_random_datum(self, key: str) -> int:
        return self.random_data[key]

    # random_addr setters and getters
    def add_random_addr(self, addr_name: str, addr: "Address", allow_duplicate: bool = False) -> None:
        if addr_name in self.random_addrs and not allow_duplicate:
            raise ValueError(f"{addr_name} already exist in random_addr, trying to add again")
        self.random_addrs[addr_name] = addr

    def get_random_addrs(self) -> dict[str, "Address"]:
        return self.random_addrs

    def get_random_addr(self, addr_name: str) -> "Address":
        return self.random_addrs[addr_name]

    # page_map setters and getters
    def add_page_map(self, map_instance: "PageMapInfo") -> None:
        self.page_maps[map_instance.name] = map_instance

    def get_page_map(self, map_name: str) -> "PageMapInfo":
        return self.page_maps[map_name]

    def get_page_maps(self) -> dict[str, "PageMapInfo"]:
        return self.page_maps

    def runtime_map(self) -> "PageMapInfo":
        return next(m for m in self.page_maps.values() if m.role is MapRole.RUNTIME)

    def first_stage_map_names(self) -> list[str]:
        """Every first-stage (VS/single) map: the runtime map, then the rest by name."""
        runtime = self.runtime_map().name
        return [runtime, *sorted(m.name for m in self.page_maps.values() if m.stage is MapStage.FIRST and m.name != runtime)]

    def maps_for_mapping(self, ppm: ParsedPageMapping, private_maps: bool) -> list[str]:
        """The maps a single mapping's page joins: the runtime map plus its page_maps list.

        Under ``--private_maps`` a *shared* (non-private) mapping must additionally
        join every private map so all harts see it -- e.g. a cross-hart IPC buffer
        declared with no ``page_maps=``. A private mapping
        (``in_private_map``) stays in its own map only.
        """
        if ppm.in_private_map and ppm.page_maps:
            # A private declaration belongs only to its own private map(s): the pool
            # registers it under those maps alone (never the runtime map), so two private
            # mappings may reuse one VA with independent PAs.
            return list(dict.fromkeys(ppm.page_maps))
        maps = list(dict.fromkeys([self.runtime_map().name, *ppm.page_maps]))
        if private_maps and not ppm.in_private_map:
            maps += [m for m in self.first_stage_map_names() if m not in maps]
        return maps

    def hs_map(self) -> Optional["PageMapInfo"]:
        """The HS satp mirror of the runtime map (virtualized with the G-stage on), else None."""
        return next((m for m in self.page_maps.values() if m.role is MapRole.HS_MIRROR), None)

    def gstage_of(self, map_name: str) -> Optional["PageMapInfo"]:
        """The G map ``map_name`` walks through, or None when it is single-stage."""
        gstage = self.page_maps[map_name].gstage
        return self.page_maps[gstage] if gstage is not None else None

    def is_os_shared_map(self, map_name: str) -> bool:
        """Shared by every hart (runtime / G / HS maps), as opposed to a private user map."""
        m = self.page_maps.get(map_name)
        if m is None:
            return is_predeclared_os_shared(map_name)
        return m.is_os_shared

    # Page management
    def page_exists(self, name: str, map_name: str) -> bool:
        """
        Check if page with name exists in the map_name
        """
        return name in self.get_all_pages(map_name=map_name)

    def _add_mirrored_page_addrs(self, source_page: "PageInfo", mirror_page: "PageInfo") -> None:
        """Register random_addr aliases for a per-private-map copy of an OS-shared page."""
        if self.random_addr_exists(source_page.name) and not self.random_addr_exists(mirror_page.name):
            orig = self.get_random_addr(source_page.name)
            addr = source_page.lin_addr if source_page.lin_addr is not None else orig.address
            self.add_random_addr(
                mirror_page.name,
                Address(name=mirror_page.name, type=orig.type, address=addr),
            )
        if self.random_addr_exists(source_page.phys_name) and not self.random_addr_exists(mirror_page.phys_name):
            orig = self.get_random_addr(source_page.phys_name)
            addr = source_page.phys_addr if source_page.phys_addr is not None else orig.address
            self.add_random_addr(
                mirror_page.phys_name,
                Address(name=mirror_page.phys_name, type=orig.type, address=addr),
            )
        src, dst = phys_equate_name(source_page.name), phys_equate_name(mirror_page.name)
        if source_page.phys_addr is not None and self.random_addr_exists(src) and not self.random_addr_exists(dst):
            self.add_random_addr(dst, Address(name=dst, type=RV.AddressType.PHYSICAL, address=source_page.phys_addr))
        if source_page.guest_phys_addr is not None:
            for src, dst in ((gpa_equate_name(source_page.name), gpa_equate_name(mirror_page.name)), (source_page.guest_phys_name, mirror_page.guest_phys_name)):
                if src and self.random_addr_exists(src) and not self.random_addr_exists(dst):
                    self.add_random_addr(dst, Address(name=dst, type=RV.AddressType.GUEST_PHYSICAL, address=source_page.guest_phys_addr))

    def add_page(self, page: "PageInfo", map_names: list[str]) -> None:
        for map_name in map_names:
            map_inst = self.get_page_map(map_name)
            if map_inst.role is MapRole.RUNTIME:
                p = page
            elif not page.in_private_map and not map_inst.is_os_shared:
                # OS-shared pages mirrored into private maps need distinct names so
                # per-map pagetable helper pages / equates do not collide.
                # RieMap read-back calls add_page once per map, so do not require
                # the runtime map to be present in this call's map_names list.
                p = copy.copy(page)
                p.name = self.append_map_to_name(page.name, map_name)
                p.phys_name = self.append_map_to_name(page.phys_name, map_name)
                if page.guest_phys_name:
                    p.guest_phys_name = self.append_map_to_name(page.guest_phys_name, map_name)
                self._add_mirrored_page_addrs(page, p)
            elif page.in_private_map:
                p = copy.copy(page)
            else:
                p = page

            map_inst.add_page(p)

    def get_page(self, page_name: str, map_name: str) -> "PageInfo":
        map_inst = self.get_page_map(map_name)

        return map_inst.get_page(page_name)

    def get_all_pages(self, map_name: str) -> dict[str, "PageInfo"]:
        map_inst = self.get_page_map(map_name)

        return map_inst.pages

    # Processed sections
    def get_sections(self) -> dict[str, SectionInfo]:
        return self.sections

    def get_section(self, section_name: str) -> SectionInfo:
        return self.sections[section_name]

    def set_section(self, section_name: str, vma: int, lma: int, *, gpa: Optional[int] = None, bss: bool = False) -> None:
        """Register a section with explicit VMA/LMA (RieMap already chose them)."""
        existing = self.sections.get(section_name)
        if existing is not None:
            bss = bss or existing.bss
        self.sections[section_name] = SectionInfo(vma=vma, lma=lma, bss=bss, gpa=gpa)

    def add_section(self, section_name: str, address: Optional[int] = None, *, bss: bool = False) -> None:
        # Post process section_name and address
        # if section_name is a linear address => we need to find the physical address
        #                       physical addr => we can directly add address
        #                       number => then that's the physical address
        if address is not None:
            # Explicit address provided (e.g. pagetable sections) — VMA == LMA
            self.sections[section_name] = SectionInfo(vma=address, lma=address, bss=bss)
            return

        alias_skip = False
        lin_address: Optional[int] = None
        phys_address: Optional[int] = None
        gpa: Optional[int] = None
        name_map = self.split_name_map(section_name)
        map_name = name_map[1] if name_map[0] != "" else self.runtime_map().name
        if section_name.startswith("0x"):
            # Fixed-VA init sections: page is __auto_lin_<section>, possibly map-suffixed.
            page_name = f"__auto_lin_{section_name}"
            page = self.get_page(page_name=page_name, map_name=map_name)
            lin_address = page.lin_addr
            phys_address = page.phys_addr
            gpa = page.guest_phys_addr
        else:
            rand_addr_inst = self.get_random_addr(addr_name=section_name)
            if rand_addr_inst.type == RV.AddressType.PHYSICAL:
                lin_address = rand_addr_inst.address
                phys_address = rand_addr_inst.address
            elif rand_addr_inst.type == RV.AddressType.LINEAR:
                # Named linear init sections (including private-map suffixes like
                # shared_buf_a.map_hart_0) live in map_name from split_name_map, not
                # always the runtime map.
                page = self.get_page(page_name=section_name, map_name=map_name)
                if page.alias:
                    # We want to skip this entry into linker script
                    alias_skip = True
                lin_address = page.lin_addr
                phys_address = page.phys_addr
                gpa = page.guest_phys_addr
            else:
                raise ValueError(f"Unsupported type {rand_addr_inst.type} in {self.add_section.__name__}")

        if alias_skip:
            log.info(f"Skipping section {section_name} as it is an alias")
            return

        if phys_address is not None:
            assert lin_address is not None
            self.sections[section_name] = SectionInfo(vma=lin_address, lma=phys_address, bss=bss, gpa=gpa)


    # discrete_test setters and getters
    def add_discrete_test(self, discrete_test: DiscreteTest) -> None:
        test_name = discrete_test.name
        self.discrete_tests[test_name] = discrete_test

    # sections setters and getters
    def add_parsed_sections(self, val: str, index: Optional[int] = None) -> None:
        if index is not None:
            self.parsed_sections.insert(index, val)
        else:
            self.parsed_sections.append(val)

    def get_parsed_sections(self) -> list[str]:
        return self.parsed_sections

    # interrupt handler pointer setters and getters
    def add_interrupt_handler_pointer(self, equate_name: str, default_label: str) -> None:
        """Register a per-vector handler pointer for OpSys to emit in .os_data.

        Only the first registration for a given equate_name is kept; subsequent calls
        for the same vector (e.g. from multiple custom handlers on the same vector) are
        no-ops since all share the same pointer slot.
        """
        if equate_name not in self._interrupt_handler_pointers:
            self._interrupt_handler_pointers[equate_name] = default_label

    def get_interrupt_handler_pointers(self) -> dict[str, str]:
        """Return mapping of equate_name → default_label for all registered handler pointers."""
        return self._interrupt_handler_pointers

    def add_raw_parsed_page_mapping(self, ppm: ParsedPageMapping) -> None:
        self.raw_parsed_page_mappings.append(ppm)

    def get_raw_parsed_page_mappings(self) -> list[ParsedPageMapping]:
        return self.raw_parsed_page_mappings
