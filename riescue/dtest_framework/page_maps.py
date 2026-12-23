# SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC
# SPDX-License-Identifier: Apache-2.0

"""RiescueD page-map model: which page tables a test has, their stage and role, and the VS -> G binding.

This is the only module that names the pre-declared maps; everything else asks the pool.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum, auto
from typing import TYPE_CHECKING, Iterable, Mapping, Optional

import riescue.lib.common as common
import riescue.lib.enums as RV
from riescue.dtest_framework.config.featmanager import gstage_active
from riescue.dtest_framework.parser import ParsedPageMap

if TYPE_CHECKING:
    from riescue.dtest_framework.config import FeatMgr
    from riescue.dtest_framework.pool import PageInfo


MAP_OS = "map_os"
MAP_HYP = "map_hyp"
MAP_HS = "map_hs"

# Pre-declared names are OS-shared even before declare_page_maps has run (the parse window).
_PREDECLARED_OS_SHARED = frozenset({MAP_OS, MAP_HYP, MAP_HS})


class MapStage(Enum):
    FIRST = auto()  # satp outside virtualized, vsatp inside
    G = auto()  # hgatp
    HS = auto()  # satp under a hypervisor


class MapRole(Enum):
    RUNTIME = auto()
    USER = auto()
    DEFAULT_G = auto()
    HS_MIRROR = auto()


@dataclass
class PageMapInfo:
    """One page-table space: paging mode, resolved root (``sptbr``) and the named pages joined to it."""

    name: str
    paging_mode: RV.RiscvPagingModes
    sptbr: int = 0  # resolved root page-table frame address; set during page-table build
    pages: dict[str, "PageInfo"] = field(default_factory=dict)
    stage: MapStage = MapStage.FIRST
    role: MapRole = MapRole.USER
    gstage: Optional[str] = None  # G map a FIRST map walks through (two-stage only)

    @property
    def is_os_shared(self) -> bool:
        return self.role is not MapRole.USER or self.stage is not MapStage.FIRST

    def root_csr(self, virtualized: bool) -> str:
        if self.stage is MapStage.G:
            return "hgatp"
        if self.stage is MapStage.FIRST and virtualized:
            return "vsatp"
        return "satp"

    def add_page(self, page: "PageInfo") -> None:
        self.pages[page.name] = page

    def get_page(self, page_name: str) -> "PageInfo":
        return self.pages[page_name]


def is_predeclared_os_shared(name: str) -> bool:
    return name in _PREDECLARED_OS_SHARED


_STAGES = {"first": MapStage.FIRST, "vs": MapStage.FIRST, "g": MapStage.G}


def parse_stage(stage: str) -> MapStage:
    try:
        return _STAGES[stage.lower()]
    except KeyError:
        raise ValueError(f"page_map stage={stage!r} must be one of {sorted(_STAGES)}") from None


def _paging_mode(parsed: ParsedPageMap, stage: MapStage, test_mode: RV.RiscvPagingModes) -> RV.RiscvPagingModes:
    mode = parsed.mode.lower()
    if mode == "testmode":
        return test_mode
    if mode.endswith("x4"):
        if stage is not MapStage.G:
            raise ValueError(f"page_map {parsed.name}: mode={parsed.mode} is a G-stage mode; add stage=g")
        mode = mode[:-2]
    try:
        return RV.RiscvPagingModes[mode.upper()]
    except KeyError:
        raise ValueError(f"page_map {parsed.name}: unknown mode={parsed.mode!r}") from None


ASID_BITS = 16
VMID_BITS = 14


def atp_value(root_addr: int, mode: RV.RiscvPagingModes, id_val: int, id_bits: int) -> int:
    """satp/vsatp/hgatp value: RV64 MODE[63:60], ASID/VMID[44+id_bits-1:44], PPN[43:0]; Sv32 MODE[31], ASID[30:22] / VMID[28:22], PPN[21:0].

    Pass ``id_bits=ASID_BITS`` for satp/vsatp and ``VMID_BITS`` for hgatp (Sv32 narrows them to 9 / 7). hgatp shares the Sv mode encodings.
    """
    if mode == RV.RiscvPagingModes.SV32:
        ppn_hi, id_lo, id_bits = 21, 22, 7 if id_bits == VMID_BITS else 9
    elif mode in (RV.RiscvPagingModes.SV39, RV.RiscvPagingModes.SV48, RV.RiscvPagingModes.SV57):
        ppn_hi, id_lo = 43, 44
    else:
        raise ValueError(f"Unsupported paging mode {mode} for an atp CSR")
    if not 0 <= id_val < (1 << id_bits):
        raise ValueError(f"ID 0x{id_val:x} does not fit in {id_bits} bits")
    atp = common.set_bits(original_value=0, bit_hi=ppn_hi, bit_lo=0, value=root_addr >> 12)
    atp = common.set_bits(original_value=atp, bit_hi=id_lo + id_bits - 1, bit_lo=id_lo, value=id_val)
    return atp | RV.RiscvPagingModes.enum_to_mode_val(mode)


def declare_page_maps(featmgr: "FeatMgr", parsed_maps: Mapping[str, ParsedPageMap], referenced_names: Iterable[str]) -> list[PageMapInfo]:
    """The test's page maps: pre-declared runtime / default-G / HS-mirror maps, then ``;#page_map`` s, then maps only named in ``page_maps=``.

    G maps and ``gstage=`` are errors outside a virtualized test; a FIRST map binds to its ``gstage=`` (default: the default G map) only when the G-stage is on.
    """
    virtualized = featmgr.env == RV.RiscvTestEnv.TEST_ENV_VIRTUALIZED
    g_on = gstage_active(featmgr)

    maps: dict[str, PageMapInfo] = {MAP_OS: PageMapInfo(name=MAP_OS, paging_mode=featmgr.paging_mode, role=MapRole.RUNTIME)}
    if virtualized and (g_on or featmgr.paging_mode == RV.RiscvPagingModes.DISABLE):
        maps[MAP_HYP] = PageMapInfo(name=MAP_HYP, paging_mode=featmgr.paging_g_mode, stage=MapStage.G, role=MapRole.DEFAULT_G)

    bindings: dict[str, str] = {}
    for name, parsed in parsed_maps.items():
        if name == MAP_HS:
            raise ValueError(f"page_map {MAP_HS} is reserved for the HS mirror tree")
        stage = parse_stage(parsed.stage)
        if not virtualized and (stage is MapStage.G or parsed.gstage):
            raise ValueError(f"page_map {name}: G maps and gstage= need a virtualized test (;#test.env virtualized)")
        if stage is MapStage.G and parsed.gstage:
            raise ValueError(f"page_map {name}: a G map takes no gstage=")
        existing = maps.get(name)
        if existing is not None and existing.stage is not stage:
            raise ValueError(f"page_map {name}: stage={parsed.stage} conflicts with the pre-declared {existing.stage.name} map")
        test_mode = featmgr.paging_g_mode if stage is MapStage.G else featmgr.paging_mode
        mode = _paging_mode(parsed, stage, test_mode)
        if parsed.mode.lower() != "testmode" and not RV.RiscvPagingModes.supported_for_xlen(mode, featmgr.xlen):
            raise ValueError(f"page_map {name!r} requests paging mode {parsed.mode}, which is not supported on {featmgr.arch.value}")
        if existing is not None:
            existing.paging_mode = mode
        else:
            maps[name] = PageMapInfo(name=name, paging_mode=mode, stage=stage)
        if parsed.gstage:
            bindings[name] = parsed.gstage

    for name in referenced_names:
        if name == MAP_HS:
            raise ValueError(f"page_maps=[...] names {MAP_HS!r}; the HS mirror is built from the runtime map and takes no pages")
        existing = maps.get(name)
        if existing is None:
            maps[name] = PageMapInfo(name=name, paging_mode=featmgr.paging_mode)
        elif existing.stage is not MapStage.FIRST:
            raise ValueError(f"page_maps=[...] names {existing.stage.name} map {name!r}; only first-stage maps take pages")

    for name, gname in bindings.items():
        g = maps.get(gname)
        if g is None and gname == MAP_HYP and not g_on:
            continue
        if g is None or g.stage is not MapStage.G:
            raise ValueError(f"page_map {name}: gstage={gname} does not name a G map (declare it with ;#page_map(name={gname}, stage=g))")
    if g_on:
        for m in maps.values():
            if m.stage is MapStage.FIRST:
                m.gstage = bindings.get(m.name, MAP_HYP)
        # HS satp mirror of the runtime map; under a bare VS stage its mode comes from the G map (sv39x4 -> sv39).
        runtime = maps[MAP_OS]
        hs_mode = runtime.paging_mode if runtime.paging_mode != RV.RiscvPagingModes.DISABLE else maps[runtime.gstage or MAP_HYP].paging_mode
        maps[MAP_HS] = PageMapInfo(name=MAP_HS, paging_mode=hs_mode, stage=MapStage.HS, role=MapRole.HS_MIRROR)
    return list(maps.values())
