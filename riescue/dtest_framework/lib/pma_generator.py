# SPDX-FileCopyrightText: © 2025 Tenstorrent AI ULC
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations
import logging
from typing import Any, Callable, Mapping, Optional, Sequence

import riescue.lib.common as common
from riescue.dtest_framework.lib.pma import PmaInfo
from riescue.dtest_framework.lib.pma.attrs import PMA_SPACE, PmaAttrs, PmaKind
from riescue.dtest_framework.lib.pma.entries import EntryKind
from riescue.dtest_framework.lib.pma.fixed_map import kind_default, parse_attrs, parse_value
from riescue.riemap.labels import LabelSpace
from riescue.dtest_framework.config.pma_config import PmaConfig, PmaRegionConfig
from riescue.riemap.memory import Memory
from riescue.lib.rand import RandNum

log = logging.getLogger(__name__)


class PmaGenerator:
    """
    Places the PMA regions configured in cpuconfig ``mmap.pma.regions``.

    :param pma_config: PMA configuration from cpuconfig.json (optional)
    :param memory: Memory configuration with DRAM/IO ranges
    :param rng: Random number generator for address allocation
    :param space: The platform's attributes, which the regions' ``attributes`` are written in
    :param resolve: Turns a region's ``attributes`` into the attributes it is programmed with; without it they are taken as written
    """

    DEFAULT_REGION_SIZE = 0x1000000  # 16MB default

    def __init__(
        self,
        pma_config: Optional[PmaConfig],
        memory: Memory,
        rng: RandNum,
        space: LabelSpace = PMA_SPACE,
        resolve: Optional[Callable[[Mapping[str, Any], str], PmaAttrs]] = None,
    ):
        self.space = space
        self.resolve = resolve
        self.pma_config = pma_config or PmaConfig()
        self.memory = memory
        self.rng = rng
        self.generated_regions: list[PmaInfo] = []

    def generate_all(self) -> list[PmaInfo]:
        """
        Generate the configured regions in the order listed.

        :return: List of generated PmaInfo objects
        """
        for region_cfg in self.pma_config.regions:
            pma_info = self._create_pma_from_config(region_cfg)
            self.generated_regions.append(pma_info)
            log.debug(f"Added configured PMA region: {pma_info.pma_name} at 0x{pma_info.pma_address:x}")
        return list(self.generated_regions)

    def _find_address_space(self, kind: PmaKind, size: int) -> int:
        """
        Find available address space for PMA region.

        :param kind: Whether the region is main memory or I/O
        :param size: Region size
        :return: Base address
        """
        alignment = self._napot_alignment(size)

        # Otherwise, find space in appropriate memory type
        if kind is PmaKind.MAIN:
            # Use DRAM range
            if self.memory.dram_ranges:
                dram_range = self.memory.dram_ranges[0]
                # Find space avoiding existing regions
                base = self._find_free_space(dram_range.start, dram_range.size, size, alignment)
            else:
                base = 0x80000000  # Default DRAM address
                log.warning("No DRAM range available, using default address 0x80000000")
        else:
            # Use IO range
            if self.memory.io_ranges:
                io_range = self.memory.io_ranges[0]
                base = self._find_free_space(io_range.start, io_range.size, size, alignment)
            else:
                base = 0x10000000  # Default IO address
                log.warning("No IO range available, using default address 0x10000000")

        return self._align_up(base, alignment)

    @staticmethod
    def _align_up(value: int, alignment: int) -> int:
        return (value + alignment - 1) & ~(alignment - 1)

    @staticmethod
    def _napot_alignment(size: int) -> int:
        """
        Alignment a region of this size must sit at.

        PMA entries are NAPOT: pmacfg stores base>>12 plus log2(size), so hardware reads the entry as the
        naturally-aligned power-of-two block containing that base. A region parked at a merely 4KB-aligned
        address therefore does not describe the range RiescueD thinks it does, and no large page can be
        carved inside it either. Mirrors PmaInfo._encoded_size_bits, so the alignment matches what is emitted.
        """
        if size <= 0:
            return 0x1000
        bits = common.msb(size) if size & (size - 1) == 0 else common.msb(size) + 1
        return max(1 << bits, 0x1000)

    def _find_free_space(self, start: int, range_size: int, needed_size: int, alignment: int = 0x1000) -> int:
        """
        Find free space in address range, avoiding existing regions.

        :param start: Start of address range
        :param range_size: Size of address range
        :param needed_size: Size needed for new region
        :param alignment: NAPOT alignment the region must satisfy
        :return: Base address for new region
        """
        # Simple implementation: find space after existing regions
        if self.generated_regions:
            # Find the highest end address
            last_end = self._align_up(max(r.pma_address + r.pma_size for r in self.generated_regions), alignment)
            # Check if we have space after last region
            if last_end + needed_size < start + range_size:
                return last_end

        # Otherwise, use random location within range
        max_start = start + range_size - needed_size
        if max_start < start:
            # Range too small
            return start

        # Generate a random NAPOT-aligned base inside the range
        first_slot = self._align_up(start, alignment)
        num_slots = (max_start - first_slot) // alignment
        if num_slots <= 0:
            return first_slot if first_slot <= max_start else start

        return first_slot + self.rng.random_in_range(0, num_slots - 1) * alignment

    def _create_pma_from_config(self, region_cfg: PmaRegionConfig) -> PmaInfo:
        """
        Create PmaInfo from configuration.

        :param region_cfg: PMA region configuration
        :return: PmaInfo object
        """
        # Get base and size
        base = region_cfg.base
        size = region_cfg.size or self.DEFAULT_REGION_SIZE

        # If adjacent_to specified, find that region
        if region_cfg.adjacent_to:
            for region in self.generated_regions:
                if region.pma_name == region_cfg.adjacent_to:
                    base = region.pma_address + region.pma_size
                    base = (base + 0xFFF) & ~0xFFF  # Align to 4KB
                    log.debug(f"Placing region '{region_cfg.name}' adjacent to '{region_cfg.adjacent_to}' at 0x{base:x}")
                    break
            else:
                log.warning(f"Region '{region_cfg.name}' specified adjacent_to '{region_cfg.adjacent_to}' but region not found")

        raw = dict(region_cfg.attributes)
        kind = parse_value(self.space.attr("kind"), raw.get("kind", "main"))
        assert isinstance(kind, PmaKind)
        where = f"mmap.pma region {region_cfg.name!r}"
        attrs = self.resolve(raw, where) if self.resolve is not None else parse_attrs(raw, kind_default(kind), self.space, where)

        # If base not set, find space
        if base is None:
            base = self._find_address_space(kind, size)

        return PmaInfo(pma_name=region_cfg.name, pma_address=base, pma_size=size, attrs=attrs, kind=EntryKind.REQUESTED)


class PmaRandomizer:
    """
    Generates randomized decoy PMA regions with attributes the core's entries can take.

    Regions are NAPOT-placed in holes of the physical address space (callers pass every occupied
    interval via ``blocked``) so they are live under first-match-wins entry priority. A subset of
    regions gets a random pmamask; masked regions match scattered windows and are decoy-only.

    :param rng: Random number generator (all draws are seeded/deterministic)
    :param mask_pct: Percent probability [0-100] that a region gets a nonzero pmamask
    :param phys_addr_bits: Physical address width; placement stays below 2**phys_addr_bits
    :param legal: The attribute sets a programmable entry may take
    :param maskable: Whether an entry can ignore address bits above its size
    """

    MIN_SIZE_LOG2 = 12  # 4KB, whisper minimum legal region size
    MAX_SIZE_LOG2 = 30  # 1GB cap keeps decoys from swallowing the address space
    MASKED_MIN_COMPARE_BITS = 8  # bounds scattered-match density to <= 2^-8 of pages
    PLACEMENT_RETRIES = 64
    MASK_ATTEMPTS = 8
    # Mask shape strategies: structured patterns exercise more of the pmamask compare space
    MASK_STRATEGY_WEIGHTS = {"subset": 35, "contiguous": 20, "single_bit": 15, "dense": 10, "sparse_low": 10, "sparse_high": 10}
    #: How often a decoy is main memory rather than I/O, in percent
    MAIN_MEMORY_PCT = 88
    #: Cacheable against non-cacheable main memory
    CACHEABLE_WEIGHTS = {True: 8, False: 1}
    #: I/O off any channel against I/O on one
    OFF_CHANNEL_WEIGHTS = {True: 5, False: 1}

    def __init__(self, rng: RandNum, mask_pct: int, phys_addr_bits: int, legal: Sequence[PmaAttrs] = (), maskable: bool = True):
        self.rng = rng
        self.mask_pct = mask_pct
        self.phys_addr_bits = phys_addr_bits
        self.maskable = maskable
        self._main = [a for a in legal if a.kind is PmaKind.MAIN]
        self._io = [a for a in legal if a.kind is PmaKind.IO]

    def generate(self, count: int, blocked: list[tuple[int, int]]) -> list[PmaInfo]:
        """
        Generate up to ``count`` randomized regions avoiding ``blocked`` [start, end) intervals.

        :param count: Requested number of regions (truncated with a warning on placement exhaustion)
        :param blocked: Occupied physical intervals the decoys must not overlap
        :return: List of PmaInfo with pma_randomized=True
        """
        regions: list[PmaInfo] = []
        occupied = list(blocked)
        for idx in range(count):
            placement = self._place_napot(occupied)
            if placement is None:
                log.warning(f"PMA randomizer: no free NAPOT hole after {self.PLACEMENT_RETRIES} tries; " f"truncating to {len(regions)} of {count} regions")
                break
            base, size = placement
            pma_info = PmaInfo(pma_name=f"pma_rand_{idx}", pma_address=base, pma_size=size, pma_randomized=True, attrs=self._random_legal_attributes(), kind=EntryKind.DECOY)
            # Check masks against occupied (not just blocked) so a masked decoy's scattered
            # windows cannot shadow an earlier decoy under first-match-wins priority
            self.apply_random_mask(pma_info, occupied)
            occupied.append((base, base + size))
            regions.append(pma_info)
            log.info(f"Randomized PMA region: {pma_info} mask=0x{pma_info.pma_mask:x}")
        return regions

    def _random_legal_attributes(self) -> PmaAttrs:
        """A random attribute set for a decoy region, faulting flavors included.

        Mostly main memory and mostly cacheable, with I/O mostly off any channel, so decoys look like
        the memory a test is likely to run into; each of those groups is drawn uniformly.
        """
        main = bool(self._main) and (not self._io or self.rng.with_probability_of(self.MAIN_MEMORY_PCT))
        if main:
            groups = {True: [a for a in self._main if a.cacheable], False: [a for a in self._main if not a.cacheable]}
            weights = {key: self.CACHEABLE_WEIGHTS[key] for key, members in groups.items() if members}
        else:
            groups = {True: [a for a in self._io if a.channel is None], False: [a for a in self._io if a.channel is not None]}
            weights = {key: self.OFF_CHANNEL_WEIGHTS[key] for key, members in groups.items() if members}
        return self.rng.random_entry_in(groups[self.rng.random_choice_weighted(weights)])

    def _place_napot(self, occupied: list[tuple[int, int]]) -> Optional[tuple[int, int]]:
        """Find a size-aligned NAPOT (base, size) below 2^phys_addr_bits avoiding occupied intervals."""
        max_size_log2 = min(self.MAX_SIZE_LOG2, self.phys_addr_bits - 2)
        for _ in range(self.PLACEMENT_RETRIES):
            size = 1 << self.rng.random_in_range(self.MIN_SIZE_LOG2, max_size_log2 + 1)
            base = self.rng.random_in_range(0, (1 << self.phys_addr_bits) // size) * size
            end = base + size
            if any(base < blk_end and blk_start < end for blk_start, blk_end in occupied):
                continue
            return base, size
        return None

    def apply_random_mask(self, pma_info: PmaInfo, blocked: list[tuple[int, int]], force: bool = False) -> bool:
        """
        Roll mask_pct (unless forced); set pmamask bits above region size via a random shape strategy.

        A masked region matches scattered congruence windows across all memory, so candidate masks
        whose windows cover any blocked interval (loader/OS/fixed pages) are rejected and retried.
        The region's own span must NOT be in ``blocked``: every mask matches its own base window.
        Forced requests that exhaust the random attempts fall back to a shuffled sweep of all
        single-bit masks, failing only when no single-bit mask is safe.

        :param pma_info: Region to mask in place; ``pma_mask`` is left 0 when no safe mask is found
        :param blocked: Occupied [start, end) physical intervals no scattered window may cover
        :param force: Skip the mask_pct roll and always attempt masking (pma_masked requests)
        :return: True if a nonzero mask was applied
        """
        if not self.maskable:
            return False
        if not force and not self.rng.with_probability_of(self.mask_pct):
            return False
        size_bits = common.msb(pma_info.pma_size)
        max_maskable = min(self.phys_addr_bits - self.MASKED_MIN_COMPARE_BITS, 52)
        if size_bits >= max_maskable:
            return False  # region too large to keep enough compare bits; leave unmasked
        candidate_bits = list(range(size_bits, max_maskable))
        for _ in range(self.MASK_ATTEMPTS):
            strategy = self.rng.random_choice_weighted(self.MASK_STRATEGY_WEIGHTS)
            pma_info.pma_mask = self._build_mask(strategy, candidate_bits)
            if not any(pma_info.matches_phys_range(start, end - start) for start, end in blocked):
                return True
        if force:
            # Forced requests must not die on unlucky draws: a single-bit mask has exactly
            # one scattered window besides the base, so sweeping all of them in random
            # order finds a safe mask whenever one exists at that density
            for bit in self.rng.sample(candidate_bits, len(candidate_bits)):
                pma_info.pma_mask = 1 << bit
                if not any(pma_info.matches_phys_range(start, end - start) for start, end in blocked):
                    return True
        log.debug(f"PMA randomizer: no safe mask found for {pma_info.pma_name}; leaving unmasked")
        pma_info.pma_mask = 0
        return False

    def _build_mask(self, strategy: str, candidate_bits: list[int]) -> int:
        """Build a nonzero mask from candidate_bits per the given shape strategy."""
        n = len(candidate_bits)
        if strategy == "contiguous":
            run = self.rng.random_in_range(1, n + 1)
            start = self.rng.random_in_range(0, n - run + 1)
            chosen = candidate_bits[start : start + run]
        elif strategy == "single_bit":
            chosen = [self.rng.random_entry_in(candidate_bits)]
        elif strategy == "dense":
            drop = self.rng.sample(candidate_bits, self.rng.random_in_range(0, min(3, n - 1) + 1))
            chosen = [bit for bit in candidate_bits if bit not in drop]
        elif strategy == "sparse_low":
            pool = candidate_bits[: max(1, n // 2)]
            chosen = self.rng.sample(pool, self.rng.random_in_range(1, max(2, n // 4 + 1)))
        elif strategy == "sparse_high":
            pool = candidate_bits[n // 2 :]
            chosen = self.rng.sample(pool, self.rng.random_in_range(1, max(2, n // 4 + 1)))
        else:  # subset
            chosen = self.rng.sample(candidate_bits, self.rng.random_in_range(1, n + 1))
        return sum(1 << bit for bit in chosen)
