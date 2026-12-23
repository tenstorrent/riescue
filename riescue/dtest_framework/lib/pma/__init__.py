# SPDX-FileCopyrightText: © 2025 Tenstorrent AI ULC
# SPDX-License-Identifier: Apache-2.0

"""PMA regions: a span of physical memory and the attributes it has.

How a region is programmed is the core's business (see
:class:`~riescue.dtest_framework.lib.pma.entries.PmaEntries`); nothing here knows a
register.
"""

from __future__ import annotations
import logging
from dataclasses import dataclass, field, replace
from enum import Enum
from typing import Optional

import riescue.lib.common as common
from riescue.dtest_framework.lib.pma.attrs import PmaAttrs, PmaKind
from riescue.dtest_framework.lib.pma.entries import EntryKind
from riescue.dtest_framework.lib.pma.legacy import allow_amos_in_pma_ncio, legacy_pbmt, legacy_pma  # noqa: F401

log = logging.getLogger(__name__)

#: Address bits a region's mask may leave as don't-care: physical address bits [51:12]
MASK_ADDR_BITS = 0x000F_FFFF_FFFF_F000


@dataclass
class PmaInfo:
    """One PMA region. ``pma_address`` is 0 until a floating region is placed."""

    pma_name: str = ""
    attrs: PmaAttrs = field(default_factory=PmaAttrs)
    pma_address: int = 0
    pma_size: int = 0
    pma_mask: int = 0  # address bits above the region's size that the match ignores; 0 = match only the region
    pma_randomized: bool = False  # True for randomized decoy regions (never consolidated/merged)
    pma_mask_requested: bool = False  # the request asked for a masked region
    kind: EntryKind = EntryKind.MEMORY_MAP
    entry_index: Optional[int] = None  # the entry the region is tied to (a settable fixed slice); None takes any free entry

    def __repr__(self) -> str:
        a = self.attrs
        desc = f"name={self.pma_name}, " if self.pma_name else ""
        desc += f"kind={a.kind.value}, base:0x{self.pma_address:x}, size:0x{self.pma_size:x}, "
        desc += f"cacheable={int(a.cacheable)}, amo={a.amo.name.lower()}, rsrv={a.rsrv.name.lower()}, "
        if a.channel is not None:
            desc += f"channel={a.channel}, "
        for name, value in a.custom:
            desc += f"{name}={value.value if isinstance(value, Enum) else value}, "
        desc += "rwx=" + ("r" if a.read else "-") + ("w" if a.write else "-") + ("x" if a.execute else "-")
        return desc

    def effective_match_mask(self) -> int:
        "The address bits a masked region compares: everything above its size that the mask does not ignore"
        size_bits = common.msb(self.pma_size) if self.pma_size > 0 else 12
        size_mask = MASK_ADDR_BITS & ~((1 << size_bits) - 1)
        return ~self.pma_mask & size_mask

    def excluded_region(self):
        """Translate this PMA into a generic RieMap :class:`~riescue.riemap.addrgen.types.ExcludedRegion`."""
        from riescue.riemap.addrgen.types import ExcludedRegion

        if self.pma_mask == 0:
            return ExcludedRegion.from_interval(self.pma_address, self.get_end_address())
        return ExcludedRegion.from_mask(self.effective_match_mask(), self.pma_address)

    def matches_phys_range(self, start: int, size: int) -> bool:
        """True when the region matches any byte of [start, start+size): masked regions ignore the interval."""
        return self.excluded_region().overlaps(start, size)

    def attrib_matches(self, other: PmaInfo) -> bool:
        return self.attrs == other.attrs

    def get_end_address(self) -> int:
        return self.pma_address + self.pma_size

    def contains_address(self, address: int) -> bool:
        """Check if an address falls within this PMA region."""
        return self.pma_address <= address < self.get_end_address()

    def contains(self, other: PmaInfo) -> bool:
        return self.pma_address <= other.pma_address and self.get_end_address() >= other.get_end_address()

    def is_io(self) -> bool:
        return self.attrs.kind is PmaKind.IO


class PmaRegion:
    """The PMA regions of a test, in the order they were added."""

    def __init__(self) -> None:
        self._entries: list[PmaInfo] = []

    def add_region(self, base: int, size: int, attrs: PmaAttrs, name: str = "") -> None:
        self.add_entry(PmaInfo(pma_name=name, pma_address=base, pma_size=size, attrs=attrs))

    def add_entry(self, pma_info: PmaInfo) -> None:
        self._entries.append(pma_info)

    def entries(self) -> list[PmaInfo]:
        "Every stored entry, unconsolidated - identity-stable, unlike consolidated_entries() which may merge into copies"
        return list(self._entries)

    def consolidated_entries(self, merge_named: bool = True) -> list[PmaInfo]:
        if not self._entries:
            return []
        c_entries = []
        # First sort by address
        # If attributes match, then we can attempt consolidating regions
        # For memory the regions must be adjacent.
        # For IO we will add uninterrupted IO regions
        # merge_named=False keeps every named pma_* carve-out intact (gap-merging io carve-outs would
        # produce giant regions whose base aligns below the test); legacy callers keep merging.
        self._entries.sort(key=lambda entry: entry.pma_address)
        c_entries.append(self._entries[0])
        for entry in self._entries[1:]:
            if not merge_named and (entry.pma_name.startswith("pma_") or c_entries[-1].pma_name.startswith("pma_")):
                c_entries.append(entry)
            elif not c_entries[-1].attrib_matches(entry):
                # attributes do not match, so we add a new region
                c_entries.append(entry)
            elif c_entries[-1].contains(entry):
                # last region already includes this region
                # However, preserve named hint regions (pma_*) even if contained
                if entry.pma_name and entry.pma_name.startswith("pma_"):
                    c_entries.append(entry)
                else:
                    pass
            elif c_entries[-1].get_end_address() == entry.pma_address:
                # last region is adjacent to this region (merge into a copy; stored entries stay intact)
                c_entries[-1] = replace(c_entries[-1], pma_size=c_entries[-1].pma_size + entry.pma_size)
            elif c_entries[-1].is_io():
                # we merge io regions even if they are not directly adjacent
                c_entries[-1] = replace(c_entries[-1], pma_size=c_entries[-1].pma_size + (entry.pma_address - c_entries[-1].get_end_address()) + entry.pma_size)
            else:
                c_entries.append(entry)
        return c_entries

    def find_region_for_address(self, address: int) -> Optional[PmaInfo]:
        """The PMA region that contains ``address``, if any."""
        for region in self.consolidated_entries():
            if region.contains_address(address):
                return region
        return None
