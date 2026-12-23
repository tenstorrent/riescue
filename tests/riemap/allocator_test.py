# SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC
# SPDX-License-Identifier: Apache-2.0

"""Tests for the order-independent constraint solver (BatchAllocationStrategy.solve).

These exercise the constraint vocabulary directly on the solver: exact pins,
free draws, relations (same_as / offset_from / derived_from), tagged-region
placement + membership, bare address requests, and the contract that request
*order* does not affect correctness (any order yields a valid result -- exact
addresses may differ).

``AllocRequest`` is one-per-declaration-``Page`` engine plumbing (see
``riescue.riemap.allocator``): a "page with both a VA and a PA side" from the
pre-refactor API is now just two independent ``Page``s (and two ``AllocRequest``s,
one LINEAR and one PHYSICAL) -- there is no bundling type anymore.
"""

import ast
import dataclasses
import inspect
import random
import textwrap
import time
import sys
import unittest
from unittest import mock

import riescue.lib.enums as RV
from riescue.lib.rand import RandNum
from riescue.riemap.memory import DramRange, Memory
from riescue.riemap.addrgen import AddrGen
from riescue.riemap.addrgen.exceptions import AddrGenError
from riescue.riemap.addrgen.types import AddressConstraint, ExcludedRegion
from riescue.riemap.errors import AddressDomainEmpty, AddressSpaceExhausted, AllocationConflict, FailureKind, PlanningExhausted
from riescue.riemap.demand import Demand, Expansion, Rejection
from riescue.riemap.journal import Journal
from riescue.riemap.allocator import (
    AllocRequest,
    BatchAllocationStrategy,
    ClaimKind,
    PlacementVariant,
    SpanClaim,
    _Reservation,
    _ReservationLedger,
    _SpanIndex,
    _has_sparse_domain,
)
from riescue.riemap.builder import PageTableBuilder
from riescue.riemap.request import LEAF, AddrSpec, AttrDomain, DerivedFrom, Mapping, MemoryRegion, OffsetFrom, Page, PTNode, SameAs, Space, Span, Stage


def _memory():
    return Memory.from_dict({"dram": {"dram0": {"address": "0x80000000", "size": "0x80000000000000", "cacheable": True, "configurable": True}}})


def _addrgen(seed=1):
    return AddrGen(RandNum(seed=seed), _memory())


# The allocator never reads a Page's own .space (only AllocRequest.space_key matters,
# and these tests pass none / a shared dummy) -- one placeholder space is enough for
# every Page built directly in this file.
_A, _B, _C = AttrDomain(), AttrDomain(), AttrDomain()
_SPACE = Space(paging_mode=RV.RiscvPagingModes.DISABLE)


def _page(size=RV.RiscvPageSizes.S4KB):
    return Page(space=_SPACE, pagesize=size)


def _req(page, addr_type, size=None, addr=None):
    size_bytes = size if size is not None else RV.RiscvPageSizes.memory(page.pagesize)
    return AllocRequest(page=page, addr_type=addr_type, size=size_bytes, addr=addr or AddrSpec())


def _linear_req(size=RV.RiscvPageSizes.S4KB, addr=None):
    return _req(_page(size), RV.AddressType.LINEAR, addr=addr)


def _phys_req(size=RV.RiscvPageSizes.S4KB, addr=None):
    return _req(_page(size), RV.AddressType.PHYSICAL, addr=addr)


def _spans_overlap(spans):
    ordered = sorted(spans)
    for (_, e1), (s2, _) in zip(ordered, ordered[1:]):
        if s2 < e1:
            return True
    return False


class TestAddrSpecValidation(unittest.TestCase):
    def test_rejects_multiple_placement_modes(self):
        target = _page()
        region = MemoryRegion(size=0x1000, align=0x1000)
        contradictory = (
            {"exact": 0x8000_0000, "relation": SameAs(target)},
            {"exact": 0x8000_0000, "region": region},
            {"relation": SameAs(target), "region": region},
        )

        for kwargs in contradictory:
            with self.subTest(kwargs=kwargs):
                with self.assertRaisesRegex(ValueError, "placement mode"):
                    AddrSpec(**kwargs)


class TestSparseDomainClassification(unittest.TestCase):
    """``_has_sparse_domain`` selects the solver's cautious placement policy.

    A spec classified sparse keeps competing roots on the rollback path and makes their
    rejected candidates retire only one alignment unit, so the few bases the sparse request
    can reach survive. Misclassifying a dense spec as sparse only costs search time;
    misclassifying a sparse one as dense loses placements, so these pin both directions.
    """

    def test_plain_alignment_masks_are_dense(self):
        for align in (0x1000, 0x20_0000, 0x4000_0000):
            with self.subTest(align=align):
                self.assertFalse(_has_sparse_domain(AddrSpec(and_mask=~(align - 1))))

    def test_default_mask_is_dense(self):
        self.assertFalse(_has_sparse_domain(AddrSpec()))

    def test_mask_clearing_an_interior_field_is_sparse(self):
        # 4KB alignment plus a pinned index field higher up: legal bases are scattered
        # rather than "every aligned address".
        and_mask = ~(0xFFF | (0x1FF << 21))
        self.assertTrue(_has_sparse_domain(AddrSpec(and_mask=and_mask)))

    def test_density_is_judged_within_the_declared_width(self):
        # Inside 32 bits this is an ordinary 4KB alignment mask; read as a 64-bit mask the
        # same value also forces the whole upper half to zero, which is not a low run.
        narrow = AddrSpec(and_mask=0xFFFF_F000, bits=32)
        wide = AddrSpec(and_mask=0xFFFF_F000, bits=64)
        self.assertFalse(_has_sparse_domain(narrow))
        self.assertTrue(_has_sparse_domain(wide))


class TestGranuleSpanClaim(unittest.TestCase):
    def test_absent_granule_keeps_ordinary_origin_and_offset(self):
        claim = SpanClaim(
            RV.AddressType.LINEAR,
            _SPACE,
            0x2000,
            ClaimKind.RESERVATION,
            offset=-0x1000,
        )
        self.assertEqual(claim.span(0x12345000), (0x12344000, 0x12346000))

    def test_claims_aligned_granule_containing_exact_address(self):
        claim = SpanClaim(
            RV.AddressType.LINEAR,
            _SPACE,
            0x1000,
            ClaimKind.RESERVATION,
            granule=0x200000,
        )
        self.assertEqual(claim.span(0x12345000), (0x12200000, 0x12400000))

    def test_footprint_crossing_boundary_claims_both_granules(self):
        claim = SpanClaim(
            RV.AddressType.LINEAR,
            _SPACE,
            0x3000,
            ClaimKind.RESERVATION,
            granule=0x200000,
        )
        self.assertEqual(claim.span(0x123FF000), (0x12200000, 0x12600000))

    def test_granule_must_be_power_of_two(self):
        with self.assertRaisesRegex(ValueError, "positive power of two"):
            SpanClaim(
                RV.AddressType.LINEAR,
                _SPACE,
                0x1000,
                ClaimKind.RESERVATION,
                granule=0x3000,
            )

    def test_granule_reservation_may_not_contain_foreign_structural_frame(self):
        space = Space(RV.RiscvPagingModes.SV39, stage=Stage.VS)
        addrgen = _addrgen()
        addrgen.make_space_pool(space)
        structural_page = Page(space)
        granule_page = Page(space)
        structural = AllocRequest(
            structural_page,
            RV.AddressType.LINEAR,
            0x1000,
            AddrSpec(exact=0x1000),
            space_key=space,
            claims=(SpanClaim(RV.AddressType.LINEAR, space, 0x1000, ClaimKind.STRUCTURAL, structural_page),),
        )
        granule = AllocRequest(
            granule_page,
            RV.AddressType.LINEAR,
            0x1000,
            AddrSpec(exact=0x2000),
            space_key=space,
            claims=(
                SpanClaim(
                    RV.AddressType.LINEAR,
                    space,
                    0x1000,
                    ClaimKind.RESERVATION,
                    granule_page,
                    allow_contained_share=True,
                    granule=0x4000,
                ),
            ),
        )

        with self.assertRaises(AllocationConflict):
            BatchAllocationStrategy().solve_in_place([structural, granule], [], addrgen, RandNum(seed=1))

    def test_coarse_structural_leaf_may_not_contain_finer_coverage(self):
        space = Space(RV.RiscvPagingModes.SV39, stage=Stage.G)
        addrgen = _addrgen()
        addrgen.make_space_pool(space)
        structural_page = Page(space)
        coverage_page = Page(space)
        structural = AllocRequest(
            structural_page,
            RV.AddressType.LINEAR,
            0x1000,
            AddrSpec(exact=0),
            space_key=space,
            claims=(
                SpanClaim(
                    RV.AddressType.LINEAR,
                    space,
                    0x4000,
                    ClaimKind.STRUCTURAL,
                    structural_page,
                    allow_contained_share=True,
                ),
            ),
        )
        coverage = AllocRequest(
            coverage_page,
            RV.AddressType.LINEAR,
            0x1000,
            AddrSpec(exact=0x1000),
            space_key=space,
            claims=(SpanClaim(RV.AddressType.LINEAR, space, 0x1000, ClaimKind.COVERAGE, coverage_page),),
        )

        with self.assertRaises(AllocationConflict):
            BatchAllocationStrategy().solve_in_place([structural, coverage], [], addrgen, RandNum(seed=1))

    def test_coarse_structural_leaf_may_not_contain_finer_coverage_even_if_coverage_opts_in(self):
        space = Space(RV.RiscvPagingModes.SV39, stage=Stage.G)
        addrgen = _addrgen()
        addrgen.make_space_pool(space)
        structural = AllocRequest(
            Page(space),
            RV.AddressType.LINEAR,
            0x1000,
            AddrSpec(exact=0),
            space_key=space,
            claims=(
                SpanClaim(
                    RV.AddressType.LINEAR,
                    space,
                    0x4000,
                    ClaimKind.STRUCTURAL,
                    allow_contained_share=True,
                ),
            ),
        )
        coverage = AllocRequest(
            Page(space),
            RV.AddressType.LINEAR,
            0x1000,
            AddrSpec(exact=0x1000),
            space_key=space,
            claims=(
                SpanClaim(
                    RV.AddressType.LINEAR,
                    space,
                    0x1000,
                    ClaimKind.COVERAGE,
                    allow_contained_share=True,
                ),
            ),
        )

        with self.assertRaises(AllocationConflict):
            BatchAllocationStrategy().solve_in_place([structural, coverage], [], addrgen, RandNum(seed=1))

    def test_structural_leaf_may_not_contain_a_granule_reservation(self):
        space = Space(RV.RiscvPagingModes.SV39, stage=Stage.VS)
        addrgen = _addrgen()
        addrgen.make_space_pool(space)
        structural = AllocRequest(
            Page(space),
            RV.AddressType.LINEAR,
            0x1000,
            AddrSpec(exact=0),
            space_key=space,
            claims=(SpanClaim(RV.AddressType.LINEAR, space, 0x4000, ClaimKind.STRUCTURAL),),
        )
        granule = AllocRequest(
            Page(space),
            RV.AddressType.LINEAR,
            0x1000,
            AddrSpec(exact=0x1000),
            space_key=space,
            claims=(
                SpanClaim(
                    RV.AddressType.LINEAR,
                    space,
                    0x1000,
                    ClaimKind.RESERVATION,
                    allow_contained_share=True,
                    granule=0x1000,
                ),
            ),
        )

        with self.assertRaises(AllocationConflict):
            BatchAllocationStrategy().solve_in_place([structural, granule], [], addrgen, RandNum(seed=1))


class TestReservationLedgerOverlay(unittest.TestCase):
    def _reservation(self, owner, start, *, all_spaces=False):
        return _Reservation(owner=owner, addr_type=RV.AddressType.PHYSICAL, space=None, start=start, end=start + 0x1000, all_spaces=all_spaces)

    def test_overlay_sees_parent_and_own_spans_only_itself(self):
        parent = _ReservationLedger()
        parent.add(self._reservation("parent", 0x1000))
        parent.add(self._reservation("reserved", 0x3000, all_spaces=True))
        overlay = parent.overlay()
        overlay.add(self._reservation("trial", 0x2000))

        def owners(ledger):
            return {r.owner for r in ledger.overlapping(RV.AddressType.PHYSICAL, None, 0x0, 0x10000)}

        self.assertEqual(owners(overlay), {"parent", "reserved", "trial"})
        self.assertEqual(owners(parent), {"parent", "reserved"})
        parent.add(self._reservation("later", 0x4000))
        self.assertIn("later", owners(overlay))

    def test_merge_matches_adding_in_turn(self):
        rng = random.Random(5)
        cell = 1 << _SpanIndex._LEVEL_BITS[0]
        sizes = (0x1000, cell, 3 * cell, 20 * cell, 700 * cell)
        spaces = (None, _SPACE)
        for _ in range(30):
            base = [self._random(rng, owner, sizes, spaces, cell) for owner in range(40)]
            extra = [self._random(rng, 100 + owner, sizes, spaces, cell) for owner in range(40)]
            direct = _ReservationLedger()
            merged = _ReservationLedger()
            for reservation in base:
                direct.add(reservation)
                merged.add(reservation)
            clone = merged.clone()
            overlay = merged.overlay()
            for reservation in extra:
                direct.add(reservation)
                overlay.add(reservation)
            clone.merge(overlay)
            for _query in range(30):
                lo = rng.randrange(0, 5000 * cell, 0x1000)
                hi = lo + rng.choice(sizes + (1 << 60,))
                for addr_type, space in ((RV.AddressType.PHYSICAL, None), (RV.AddressType.LINEAR, _SPACE)):
                    expected = [r.owner for r in direct.overlapping(addr_type, space, lo, hi)]
                    self.assertEqual([r.owner for r in clone.overlapping(addr_type, space, lo, hi)], expected)
                    self.assertEqual(sorted(r.owner for r in overlay.overlapping(addr_type, space, lo, hi)), sorted(expected))
            # The overlay's source ledger is untouched by a merge into its clone.
            self.assertEqual(
                sorted(r.owner for r in merged.overlapping(RV.AddressType.PHYSICAL, None, 0, 1 << 62)),
                sorted(r.owner for r in base if r.addr_type is RV.AddressType.PHYSICAL or r.all_spaces),
            )

    @staticmethod
    def _random(rng, owner, sizes, spaces, cell):
        space = rng.choice(spaces)
        start = rng.randrange(0, 4096 * cell, 0x1000)
        addr_type = RV.AddressType.PHYSICAL if space is None else RV.AddressType.LINEAR
        all_spaces = space is None and rng.random() < 0.2
        return _Reservation(owner=owner, addr_type=addr_type, space=space, start=start, end=start + rng.choice(sizes), all_spaces=all_spaces)


class TestSpanIndex(unittest.TestCase):
    def test_wide_query_scans_populated_cells(self):
        index = _SpanIndex()
        reservations = [
            _Reservation(
                owner=i,
                addr_type=RV.AddressType.LINEAR,
                space=_SPACE,
                start=address,
                end=address + 0x1000,
            )
            for i, address in enumerate((0x1000, 1 << 40))
        ]
        for reservation in reservations:
            index.add(reservation)

        self.assertEqual(
            index.overlapping(0, 1 << 48),
            reservations,
        )

    def test_matches_a_brute_force_filter(self):
        rng = random.Random(3)
        cell = 1 << _SpanIndex._LEVEL_BITS[0]
        sizes = (0x1000, cell, 3 * cell, 20 * cell, 700 * cell)
        for _ in range(40):
            parent = _ReservationLedger()
            ledger = parent.overlay() if rng.random() < 0.5 else parent
            placed = []
            for owner in range(60):
                start = rng.randrange(0, 4096 * cell, 0x1000)
                reservation = _Reservation(owner=owner, addr_type=RV.AddressType.LINEAR, space=_SPACE, start=start, end=start + rng.choice(sizes))
                rng.choice((parent, ledger)).add(reservation)
                placed.append(reservation)
                lo = rng.randrange(0, 5000 * cell, 0x1000)
                hi = lo + rng.choice(sizes + (4096 * cell, 1 << 60))
                found = [r for r in ledger.overlapping(RV.AddressType.LINEAR, _SPACE, lo, hi) if lo < r.end and r.start < hi]
                expected = [r for r in placed if lo < r.end and r.start < hi]
                self.assertEqual(sorted(r.owner for r in found), sorted(r.owner for r in expected))


class TestSolverBasics(unittest.TestCase):
    def test_free_pages_get_distinct_nonoverlapping_addrs(self):
        reqs = [_phys_req() for _ in range(8)]
        BatchAllocationStrategy().solve_in_place(reqs, [], _addrgen(), RandNum(seed=1))
        pas = [(r.allocated, r.allocated + r.size) for r in reqs]
        self.assertFalse(_spans_overlap(pas), "physical spans overlap")
        for r in reqs:
            self.assertIsNotNone(r.allocated)

    def test_exact_pin_is_honored(self):
        va_req = _linear_req(addr=AddrSpec(exact=0x8000_0000))
        pa_req = _phys_req(addr=AddrSpec(exact=0x9000_0000))
        BatchAllocationStrategy().solve_in_place([va_req, pa_req], [], _addrgen(), RandNum(seed=1))
        self.assertEqual(va_req.allocated, 0x8000_0000)
        self.assertEqual(pa_req.allocated, 0x9000_0000)

    def test_alignment_mask_respected(self):
        mask = RV.RiscvPageSizes.address_mask(RV.RiscvPageSizes.S2MB)
        req = _phys_req(size=RV.RiscvPageSizes.S2MB, addr=AddrSpec(and_mask=mask))
        BatchAllocationStrategy().solve_in_place([req], [], _addrgen(), RandNum(seed=1))
        self.assertEqual(req.allocated & (0x200000 - 1), 0, "2MB page not 2MB-aligned")

    def test_bare_address_request(self):
        # A bare (unmapped) address -- no Mapping references this Page.
        req = _phys_req()
        BatchAllocationStrategy().solve_in_place([req], [], _addrgen(), RandNum(seed=1))
        self.assertIsNotNone(req.allocated)

    def test_failed_solve_publishes_no_address(self):
        addrgen = _addrgen()
        pin = _phys_req(addr=AddrSpec(exact=0x8000_0000))
        source = _phys_req(addr=AddrSpec(exact=0x8000_1000))
        collision = _phys_req(
            addr=AddrSpec(
                relation=DerivedFrom(
                    source.page,
                    and_mask=0,
                    or_mask=pin.addr.exact,
                )
            )
        )

        with self.assertRaises(AddrGenError):
            BatchAllocationStrategy().solve_in_place([pin, source, collision], [], addrgen, RandNum(seed=1))

        self.assertIsNone(pin.allocated)
        self.assertIsNone(source.allocated)
        self.assertIsNone(collision.allocated)

    def test_partial_derived_relation_randomizes_only_random_mask_bits(self):
        for seed in range(20):
            source = _phys_req(addr=AddrSpec(exact=0xABCD_0000, bits=32))
            derived = _phys_req(
                addr=AddrSpec(
                    relation=DerivedFrom(
                        source.page,
                        and_mask=0xFFFF_0000,
                        random_mask=0x0000_3000,
                    ),
                    and_mask=0xFFFF_F000,
                    bits=32,
                )
            )

            BatchAllocationStrategy().solve_in_place(
                [source, derived],
                [],
                _addrgen(seed),
                RandNum(seed),
            )

            self.assertEqual(derived.allocated & 0xFFFF_0000, 0xABCD_0000)
            self.assertEqual(
                derived.allocated & 0x0000_CFFF,
                0,
                f"seed {seed}: bits outside random_mask changed",
            )

    def test_free_root_backtracks_when_it_takes_a_later_roots_only_slot(self):
        base = 0x8000_0000
        for seed in range(20):
            addrgen = AddrGen(
                RandNum(seed=seed),
                Memory(
                    dram_ranges=[
                        DramRange(start=base, size=0x2000),
                    ]
                ),
            )
            flexible = AllocRequest(
                page=_page(),
                addr_type=RV.AddressType.PHYSICAL,
                size=0x1000,
                addr=AddrSpec(
                    and_mask=0x1000,
                    or_mask=base,
                    bits=32,
                    pinned=True,
                ),
            )
            constrained = AllocRequest(
                page=_page(),
                addr_type=RV.AddressType.PHYSICAL,
                size=0x1000,
                addr=AddrSpec(
                    # Bit 13 is nominally free, but the two-page memory
                    # window leaves only ``base`` reachable.
                    and_mask=0x2000,
                    or_mask=base,
                    bits=32,
                    pinned=True,
                ),
            )

            BatchAllocationStrategy().solve_in_place(
                [flexible, constrained],
                [],
                addrgen,
                RandNum(seed),
            )

            self.assertEqual(constrained.allocated, base)
            self.assertEqual(flexible.allocated, base + 0x1000)

    def test_greedy_root_backtracks_for_later_masked_domain(self):
        base = 0x8000_0000
        addrgen = AddrGen(
            RandNum(seed=0),
            Memory(dram_ranges=[DramRange(start=base, size=0x4000)]),
        )
        flexible = AllocRequest(
            page=_page(),
            addr_type=RV.AddressType.PHYSICAL,
            size=0x3000,
            addr=AddrSpec(and_mask=0xFFFF_F000, bits=32),
        )
        only_first_slot = AllocRequest(
            page=_page(),
            addr_type=RV.AddressType.PHYSICAL,
            size=0x1000,
            addr=AddrSpec(
                and_mask=base | 0x4000,
                or_mask=base,
                bits=32,
            ),
        )

        BatchAllocationStrategy().solve_in_place(
            [flexible, only_first_slot],
            [],
            addrgen,
            RandNum(seed=0),
        )

        self.assertEqual(only_first_slot.allocated, base)
        self.assertEqual(flexible.allocated, base + 0x1000)

    def test_exact_claim_must_fit_declared_bit_domain(self):
        request = AllocRequest(
            page=_page(),
            addr_type=RV.AddressType.PHYSICAL,
            size=0x2000,
            addr=AddrSpec(exact=0xF000, bits=16),
        )

        with self.assertRaisesRegex(AddrGenError, "16-bit address domain"):
            BatchAllocationStrategy().solve_in_place(
                [request],
                [],
                _addrgen(),
                RandNum(seed=1),
            )

    def test_physical_coverage_does_not_consume_backing(self):
        leaf_page = _page(RV.RiscvPageSizes.S2MB)
        structural_page = _page()
        leaf = AllocRequest(
            page=leaf_page,
            addr_type=RV.AddressType.PHYSICAL,
            size=0x1000,
            addr=AddrSpec(exact=0x8000_0000),
            claims=(
                SpanClaim(
                    RV.AddressType.PHYSICAL,
                    None,
                    0x1000,
                    ClaimKind.BACKING,
                    "leaf",
                ),
                SpanClaim(
                    RV.AddressType.PHYSICAL,
                    None,
                    0x20_0000,
                    ClaimKind.COVERAGE,
                    "leaf",
                ),
            ),
        )
        structural = AllocRequest(
            page=structural_page,
            addr_type=RV.AddressType.PHYSICAL,
            size=0x1000,
            addr=AddrSpec(exact=0x8000_1000),
            claims=(
                SpanClaim(
                    RV.AddressType.PHYSICAL,
                    None,
                    0x1000,
                    ClaimKind.BACKING,
                    "structural",
                ),
            ),
        )
        addrgen = _addrgen()

        BatchAllocationStrategy().solve_in_place(
            [leaf, structural],
            [],
            addrgen,
            RandNum(seed=1),
        )

        allocated = addrgen.allocated_physical_intervals()
        self.assertEqual(
            sum(end - start for start, end in allocated),
            0x2000,
        )

    def test_large_coverage_is_placed_before_small_random_spans(self):
        base = 0x8000_0000
        addrgen = AddrGen(
            RandNum(seed=1),
            Memory(dram_ranges=[DramRange(start=base, size=0x20_0000)]),
        )
        large = AllocRequest(
            page=_page(),
            addr_type=RV.AddressType.PHYSICAL,
            size=0x1000,
            addr=AddrSpec(and_mask=~(0x10_0000 - 1), bits=64),
            claims=(
                SpanClaim(
                    RV.AddressType.PHYSICAL,
                    None,
                    0x1000,
                    ClaimKind.BACKING,
                    "large",
                ),
                SpanClaim(
                    RV.AddressType.PHYSICAL,
                    None,
                    0x10_0000,
                    ClaimKind.COVERAGE,
                    "large",
                ),
            ),
        )
        small = []
        for index in range(64):
            page = _page()
            small.append(
                AllocRequest(
                    page=page,
                    addr_type=RV.AddressType.PHYSICAL,
                    size=0x1000,
                    addr=AddrSpec(),
                    claims=(
                        SpanClaim(
                            RV.AddressType.PHYSICAL,
                            None,
                            0x1000,
                            ClaimKind.BACKING,
                            index,
                        ),
                        SpanClaim(
                            RV.AddressType.PHYSICAL,
                            None,
                            0x1000,
                            ClaimKind.COVERAGE,
                            index,
                        ),
                    ),
                )
            )

        BatchAllocationStrategy().solve_in_place(
            small + [large],
            [],
            addrgen,
            RandNum(seed=1),
        )

        large_span = (large.allocated, large.allocated + 0x10_0000)
        self.assertTrue(all(req.allocated + req.size <= large_span[0] or req.allocated >= large_span[1] for req in small))

    def test_relation_family_does_not_authorize_coverage_overlap(self):
        space = Space(paging_mode=RV.RiscvPagingModes.SV39)
        parent_page, child_page = Page(space), Page(space)
        parent = AllocRequest(
            page=parent_page,
            addr_type=RV.AddressType.LINEAR,
            size=0x1000,
            addr=AddrSpec(exact=0x4000_0000),
            space_key=space,
            claims=(
                SpanClaim(
                    RV.AddressType.LINEAR,
                    space,
                    0x20_0000,
                    ClaimKind.COVERAGE,
                    "parent-leaf",
                ),
            ),
        )
        child = AllocRequest(
            page=child_page,
            addr_type=RV.AddressType.LINEAR,
            size=0x1000,
            addr=AddrSpec(relation=OffsetFrom(parent_page, 0x1000)),
            space_key=space,
            claims=(
                SpanClaim(
                    RV.AddressType.LINEAR,
                    space,
                    0x1000,
                    ClaimKind.COVERAGE,
                    "child-leaf",
                ),
            ),
        )

        addrgen = _addrgen()
        addrgen.make_space_pool(space)
        with self.assertRaisesRegex(
            AddrGenError,
            "overlaps already-reserved",
        ):
            BatchAllocationStrategy().solve_in_place(
                [parent, child],
                [],
                addrgen,
                RandNum(seed=1),
            )

    def test_conditional_structural_claim_may_be_contained_by_explicit_coverage(self):
        space = Space(
            paging_mode=RV.RiscvPagingModes.SV39,
            stage=Stage.G,
        )
        broad_page = Page(space, pagesize=RV.RiscvPageSizes.S1GB)
        structural_page = Page(space)
        broad = AllocRequest(
            page=broad_page,
            addr_type=RV.AddressType.LINEAR,
            size=0x1000,
            addr=AddrSpec(exact=0x40000000),
            space_key=space,
            claims=(
                SpanClaim(
                    RV.AddressType.LINEAR,
                    space,
                    0x40000000,
                    ClaimKind.COVERAGE,
                    broad_page,
                ),
            ),
        )
        structural = AllocRequest(
            page=structural_page,
            addr_type=RV.AddressType.LINEAR,
            size=0x1000,
            addr=AddrSpec(exact=0x40001000),
            space_key=space,
            claims=(
                SpanClaim(
                    RV.AddressType.LINEAR,
                    space,
                    0x1000,
                    ClaimKind.STRUCTURAL,
                    structural_page,
                    allow_contained_share=True,
                ),
            ),
        )
        addrgen = _addrgen()
        addrgen.make_space_pool(space)

        BatchAllocationStrategy().solve_in_place(
            [broad, structural],
            [],
            addrgen,
            RandNum(seed=1),
        )

    def test_structural_translation_claims_may_not_nest(self):
        """A synthetic g-stage frame may not sit inside another frame's leaf span.

        Both frames advertise occupancy under the shared ``translation`` key. Letting the
        4 KB frame land inside the 64 KB frame's span puts it in a PTE slot the 64 KB leaf
        already owns, which only surfaces later as a non-retriable ``TopologyConflict``.
        """
        space = Space(
            paging_mode=RV.RiscvPagingModes.SV57,
            stage=Stage.G,
        )
        share_key = (ClaimKind.COVERAGE, space, "translation")
        big_page = Page(space, pagesize=RV.RiscvPageSizes.S64KB)
        small_page = Page(space)
        big = AllocRequest(
            page=big_page,
            addr_type=RV.AddressType.LINEAR,
            size=0x1_0000,
            addr=AddrSpec(exact=0x4000_0000),
            space_key=space,
            claims=(
                SpanClaim(
                    RV.AddressType.LINEAR,
                    space,
                    0x1_0000,
                    ClaimKind.STRUCTURAL,
                    share_key,
                ),
            ),
        )
        small = AllocRequest(
            page=small_page,
            addr_type=RV.AddressType.LINEAR,
            size=0x1000,
            addr=AddrSpec(exact=0x4000_1000),
            space_key=space,
            claims=(
                SpanClaim(
                    RV.AddressType.LINEAR,
                    space,
                    0x1000,
                    ClaimKind.STRUCTURAL,
                    share_key,
                ),
            ),
        )
        addrgen = _addrgen()
        addrgen.make_space_pool(space)

        with self.assertRaisesRegex(AllocationConflict, "incompatible backing or coverage claim") as conflict:
            BatchAllocationStrategy().solve_in_place(
                [big, small],
                [],
                addrgen,
                RandNum(seed=1),
            )
        self.assertEqual(conflict.exception.kind, FailureKind.CLAIM_OVERLAP)
        self.assertIn("Move one exact address", str(conflict.exception))


class TestRelations(unittest.TestCase):
    def test_same_as_shares_physical(self):
        owner_va, owner_pa = _linear_req(), _phys_req()
        alias_va = _linear_req()
        alias_pa = _req(_page(), RV.AddressType.PHYSICAL, addr=AddrSpec(relation=SameAs(owner_pa.page)))
        BatchAllocationStrategy().solve_in_place([owner_va, owner_pa, alias_va, alias_pa], [], _addrgen(), RandNum(seed=1))
        self.assertEqual(alias_pa.allocated, owner_pa.allocated)
        self.assertNotEqual(alias_va.allocated, owner_va.allocated)

    def test_offset_from_places_linked_child(self):
        parent_va, parent_pa = _linear_req(), _phys_req()
        child_va = _req(_page(), RV.AddressType.LINEAR, addr=AddrSpec(relation=OffsetFrom(parent_va.page, 0x1000)))
        child_pa = _req(_page(), RV.AddressType.PHYSICAL, addr=AddrSpec(relation=OffsetFrom(parent_pa.page, 0x1000)))
        BatchAllocationStrategy().solve_in_place([parent_va, parent_pa, child_va, child_pa], [], _addrgen(), RandNum(seed=1))
        self.assertEqual(child_va.allocated, parent_va.allocated + 0x1000)
        self.assertEqual(child_pa.allocated, parent_pa.allocated + 0x1000)

    def test_derived_from_masks_source(self):
        src = _req(_page(), RV.AddressType.LINEAR, addr=AddrSpec(exact=0x1_0000_0000))
        and_mask = ~0x1_0000_0000 & 0xFFFFFFFFFFFFFFFF
        drv = _req(_page(), RV.AddressType.LINEAR, addr=AddrSpec(relation=DerivedFrom(src.page, and_mask=and_mask, or_mask=0x2000_0000)))
        BatchAllocationStrategy().solve_in_place([src, drv], [], _addrgen(), RandNum(seed=1))
        self.assertEqual(drv.allocated, (0x1_0000_0000 & and_mask) | 0x2000_0000)

    def test_derived_from_not_mask_flips_bits(self):
        src = _req(_page(), RV.AddressType.LINEAR, addr=AddrSpec(exact=0x1_0000_0000))
        drv = _req(_page(), RV.AddressType.LINEAR, addr=AddrSpec(relation=DerivedFrom(src.page, not_mask=0x1000, or_mask=0x2000)))
        BatchAllocationStrategy().solve_in_place([src, drv], [], _addrgen(), RandNum(seed=1))
        self.assertEqual(drv.allocated, (0x1_0000_0000 ^ 0x1000) | 0x2000)

    def test_cycle_is_detected(self):
        # Forward-referencing cycle: each request's own .addr (not its Page's frozen
        # .addr) carries the relation, so both Page objects can exist before either
        # AllocRequest's constraint references the other.
        page_a, page_b = _page(), _page()
        a = _req(page_a, RV.AddressType.PHYSICAL, addr=AddrSpec(relation=SameAs(page_b)))
        b = _req(page_b, RV.AddressType.PHYSICAL, addr=AddrSpec(relation=SameAs(page_a)))
        with self.assertRaises(Exception):
            BatchAllocationStrategy().solve_in_place([a, b], [], _addrgen(), RandNum(seed=1))


class TestRelationOverlap(unittest.TestCase):
    """A forced relation value must not silently double-reserve an unrelated span."""

    def test_derived_onto_unrelated_reservation_raises(self):
        # A pinned page owns 0x1_0000_0000; a derived value forced onto it must fail loudly.
        unrelated = _phys_req(addr=AddrSpec(exact=0x1_0000_0000))
        src = _phys_req(addr=AddrSpec(exact=0x2_0000_0000))
        drv = _phys_req(addr=AddrSpec(relation=DerivedFrom(src.page, and_mask=0, or_mask=0x1_0000_0000)))
        with self.assertRaises(AddrGenError) as cm:
            BatchAllocationStrategy().solve_in_place([unrelated, src, drv], [], _addrgen(), RandNum(seed=1))
        # No id/name in the message anymore -- assert on the actual raised text.
        self.assertIn("overlaps already-reserved", str(cm.exception))

    def test_child_inside_own_anchor_span_is_allowed(self):
        # A 4KB child carved inside its 2MB parent's own reservation is legitimate.
        parent_va, parent_pa = _linear_req(size=RV.RiscvPageSizes.S2MB), _phys_req(size=RV.RiscvPageSizes.S2MB)
        child_va = _req(_page(), RV.AddressType.LINEAR, addr=AddrSpec(relation=OffsetFrom(parent_va.page, 0x1000)))
        child_pa = _req(_page(), RV.AddressType.PHYSICAL, addr=AddrSpec(relation=OffsetFrom(parent_pa.page, 0x1000)))
        BatchAllocationStrategy().solve_in_place([parent_va, parent_pa, child_va, child_pa], [], _addrgen(), RandNum(seed=1))
        self.assertEqual(child_pa.allocated, parent_pa.allocated + 0x1000)
        self.assertEqual(child_va.allocated, parent_va.allocated + 0x1000)

    def test_sibling_children_of_one_anchor_may_overlap(self):
        # Two linked children of one anchor with enlarged (e.g. g-stage superpage window)
        # reservations overlap each other legitimately: same relation family.
        anchor = _phys_req(addr=AddrSpec(exact=0x1_4020_0000))
        kid1 = _req(_page(), RV.AddressType.PHYSICAL, size=0x200000, addr=AddrSpec(relation=OffsetFrom(anchor.page, 0x1000)))
        kid2 = _req(_page(), RV.AddressType.PHYSICAL, size=0x200000, addr=AddrSpec(relation=OffsetFrom(anchor.page, 0x2000)))
        BatchAllocationStrategy().solve_in_place([anchor, kid1, kid2], [], _addrgen(), RandNum(seed=1))
        self.assertEqual(kid1.allocated, 0x1_4020_1000)
        self.assertEqual(kid2.allocated, 0x1_4020_2000)

    def test_derived_onto_caller_reserved_span_raises(self):
        # Caller-reserved spans (RiescueD section LMAs, ;#reserve_memory) are off-limits too.
        src = _phys_req(addr=AddrSpec(exact=0x2_0000_0000))
        drv = _phys_req(addr=AddrSpec(relation=DerivedFrom(src.page, and_mask=0, or_mask=0x1_0000_0000)))
        reserved = [(RV.AddressType.PHYSICAL, 0x1_0000_0000, 0x1000)]
        with self.assertRaises(AddrGenError):
            BatchAllocationStrategy().solve_in_place([src, drv], [], _addrgen(), RandNum(seed=1), reserved_spans=reserved)

    def test_exact_alias_may_cover_caller_reserved_span(self):
        # An identity destination aliases its exact source. If that source intentionally
        # names caller-reserved MMIO, the alias must be admitted at the same address.
        src = _phys_req(addr=AddrSpec(exact=0x1_0000_0000))
        alias = _phys_req(addr=AddrSpec(relation=SameAs(src.page)))
        reserved = [(RV.AddressType.PHYSICAL, 0x1_0000_0000, 0x1000)]

        BatchAllocationStrategy().solve_in_place([src, alias], [], _addrgen(), RandNum(seed=1), reserved_spans=reserved)

        self.assertEqual(alias.allocated, src.allocated)

    def test_non_overlapping_derivation_unchanged(self):
        # A derived value landing in free space is placed with no error (baseline behavior).
        src = _req(_page(), RV.AddressType.LINEAR, addr=AddrSpec(exact=0x1_0000_0000))
        and_mask = ~0x1_0000_0000 & 0xFFFFFFFFFFFFFFFF
        drv = _req(_page(), RV.AddressType.LINEAR, addr=AddrSpec(relation=DerivedFrom(src.page, and_mask=and_mask, or_mask=0x2000_0000)))
        BatchAllocationStrategy().solve_in_place([src, drv], [], _addrgen(), RandNum(seed=1))
        self.assertEqual(drv.allocated, 0x2000_0000)

    def test_free_anchor_moves_when_derived_child_hits_a_pin(self):
        """A free anchor and its forced child are one placement decision."""
        for seed in range(16):
            exact = _phys_req(addr=AddrSpec(exact=0x8000_1000))
            anchor_page = _page()
            anchor = AllocRequest(
                page=anchor_page,
                addr_type=RV.AddressType.PHYSICAL,
                size=0x1000,
                addr=AddrSpec(and_mask=0xFFFFFFFFFFFFE000),
            )
            child = _phys_req(
                addr=AddrSpec(
                    relation=DerivedFrom(
                        anchor_page,
                        and_mask=0xFFFFFFFFFFFFFFFF,
                        or_mask=0x1000,
                    )
                )
            )
            BatchAllocationStrategy().solve_in_place([exact, anchor, child], [], _addrgen(seed), RandNum(seed))
            self.assertEqual(child.allocated, anchor.allocated | 0x1000)
            self.assertNotEqual(child.allocated, exact.allocated)


class TestSuperpageShadow(unittest.TestCase):
    """A large (superpage) free draw whose reserve_size is smaller than its pagesize must
    not place a leaf whose full aligned span shadows an unrelated reserved/fixed window
    (e.g. the code/runtime VAs) sitting past the reserved head -- while a page that merely
    has a large *alignment* (but a small mapped size / no leaf) keeps its small footprint."""

    @staticmethod
    def _mem(size):
        return Memory.from_dict({"dram": {"dram0": {"address": "0x80000000", "size": size, "cacheable": True, "configurable": True}}})

    def _free_2mb(self):
        # 2MB pagesize, small (4KB) reserve_size, 2MB alignment -- the vulnerable leaf shape.
        page = _page(RV.RiscvPageSizes.S2MB)
        mask = RV.RiscvPageSizes.address_mask(RV.RiscvPageSizes.S2MB)
        return AllocRequest(page=page, addr_type=RV.AddressType.PHYSICAL, size=0x1000, addr=AddrSpec(and_mask=mask))

    def test_superpage_leaf_never_shadows_reserved_window(self):
        # Four 2MB slots; a reserved "code" window sits inside the first slot, past a free
        # 4KB head. The 2MB leaf must land in a clean slot and never cover the window.
        # Without the fix the draw (sized to reserve_size) can land on the first slot's free
        # head, whose 2MB leaf shadows the window.
        code_lo, code_hi = 0x8000_1000, 0x8000_5000
        reserved = [(RV.AddressType.PHYSICAL, code_lo, code_hi - code_lo)]
        super_bytes = RV.RiscvPageSizes.memory(RV.RiscvPageSizes.S2MB)
        for seed in range(16):
            addrgen = AddrGen(RandNum(seed=seed), self._mem("0x800000"))
            addrgen.reserve_memory(address_type=RV.AddressType.PHYSICAL, start_address=code_lo, size=code_hi - code_lo)
            req = self._free_2mb()
            BatchAllocationStrategy().solve_in_place([req], [], addrgen, RandNum(seed=seed), reserved_spans=reserved)
            leaf_lo, leaf_hi = req.allocated, req.allocated + super_bytes
            self.assertFalse(leaf_lo < code_hi and code_lo < leaf_hi, f"seed {seed}: 2MB leaf [0x{leaf_lo:x},0x{leaf_hi:x}) shadows reserved [0x{code_lo:x},0x{code_hi:x})")

    def test_superpage_reserves_only_footprint_not_full_span(self):
        # A 2MB-pagesize page with a 4KB reserve_size must reserve only its 4KB footprint,
        # leaving the rest of its 2MB span free for later draws (no over-reserving). Both a
        # 2MB page and a 4KB page must fit inside a single 2MB region -- impossible if the
        # 2MB page had reserved the full 2MB.
        addrgen = AddrGen(RandNum(seed=3), self._mem("0x200000"))  # exactly one 2MB slot
        big, small = self._free_2mb(), _phys_req()
        BatchAllocationStrategy().solve_in_place([big, small], [], addrgen, RandNum(seed=3))
        self.assertIsNotNone(big.allocated)
        self.assertIsNotNone(small.allocated)
        self.assertNotEqual(big.allocated, small.allocated)

    def test_large_alignment_small_page_keeps_footprint(self):
        # A bare 4KB page pinned to 1GB *alignment* (large and_mask, no leaf) must keep its
        # 4KB footprint -- never inflated to a 1GB draw that cannot fit small DRAM.
        # (Regression: sizing the draw by the and-mask granule broke test_vs.s's phys3.)
        addrgen = AddrGen(RandNum(seed=1), self._mem("0x200000"))  # 2MB DRAM, 1GB-aligned base
        one_gb_align = 0xFFFFFFFFC0000000
        req = AllocRequest(page=_page(RV.RiscvPageSizes.S4KB), addr_type=RV.AddressType.PHYSICAL, size=0x1000, addr=AddrSpec(and_mask=one_gb_align))
        BatchAllocationStrategy().solve_in_place([req], [], addrgen, RandNum(seed=1))
        self.assertEqual(req.allocated, 0x8000_0000)  # only 1GB-aligned address in DRAM


class TestForcedChainBeatsFreeAnchor(unittest.TestCase):
    """A forced placement -- a page whose *own* address is a relation (SameAs/OffsetFrom/
    DerivedFrom) -- must be resolved before a *free anchor*: a free-drawn page that merely
    happens to be some relation's target. Otherwise a large free anchor sorts ahead by
    size and its span shadows the forced window.

    This is the two-stage VS-mode code-page bug: the VS-stage (linear) code section is
    ``OffsetFrom`` a PA-only runtime section pinned at ``reset_pc`` -- so its VA is forced
    to ``anchor_pa + delta`` even though anchor and code live in different pools. A larger
    free VS-stage data page (itself a relation target, so a free *anchor*) was drawn first
    and its span covered the forced code VA, so the guest fetched zeros from the code page
    and ran to a fault."""

    _WINDOW_LO = 0x8000_0000
    _WINDOW_HI = 0x8080_0000  # four 2MB slots
    _CODE_VA = 0x8000_1000  # forced code page, inside the first 2MB slot
    _S2MB = RV.RiscvPageSizes.memory(RV.RiscvPageSizes.S2MB)

    def _addrgen_lin_window(self, seed):
        # Confine the (otherwise huge) linear pool to a handful of 2MB slots so the free VA
        # anchor genuinely contends with the code VA, mirroring RiescueD's DRAM-mirrored
        # VS-stage pool. The forced code page lives in the first slot; the free anchor must
        # take one of the others.
        addrgen = _addrgen(seed)
        addrgen.reserve_memory(address_type=RV.AddressType.LINEAR, start_address=0, size=self._WINDOW_LO)
        addrgen.reserve_memory(address_type=RV.AddressType.LINEAR, start_address=self._WINDOW_HI, size=(1 << 57) - self._WINDOW_HI)
        return addrgen

    def test_free_anchor_never_shadows_forced_offset_chain(self):
        s2mb_mask = RV.RiscvPageSizes.address_mask(RV.RiscvPageSizes.S2MB)
        for seed in range(32):
            addrgen = self._addrgen_lin_window(seed)
            # PA-only anchor pinned at the reset base (stands in for the runtime section);
            # physical, so it does not itself reserve anything in the linear VA pool.
            anchor = _page()
            anchor_req = AllocRequest(page=anchor, addr_type=RV.AddressType.PHYSICAL, size=0x1000, addr=AddrSpec(exact=self._WINDOW_LO))
            # Forced (linear) code page: VA == anchor_pa + delta -- a small footprint in the
            # first 2MB slot. It lives in a different pool than its anchor (VA vs PA).
            code = _page()
            code_req = AllocRequest(page=code, addr_type=RV.AddressType.LINEAR, size=0x1000, addr=AddrSpec(relation=OffsetFrom(anchor, self._CODE_VA - self._WINDOW_LO)))
            # A 2MB free linear page that is itself a relation anchor. The
            # forced code chain must be committed first so this broad free
            # draw cannot shadow the code VA.
            data = _page(RV.RiscvPageSizes.S2MB)
            data_req = AllocRequest(page=data, addr_type=RV.AddressType.LINEAR, size=self._S2MB, addr=AddrSpec(and_mask=s2mb_mask))
            dep = _page()
            dep_req = AllocRequest(page=dep, addr_type=RV.AddressType.LINEAR, size=0x1000, addr=AddrSpec(relation=OffsetFrom(data, 0x1000)))
            BatchAllocationStrategy().solve_in_place([anchor_req, code_req, data_req, dep_req], [], addrgen, RandNum(seed=seed))
            self.assertEqual(code_req.allocated, self._CODE_VA, f"seed {seed}: forced code VA moved")
            clo, chi = code_req.allocated, code_req.allocated + code_req.size
            dlo, dhi = data_req.allocated, data_req.allocated + data_req.size
            self.assertFalse(dlo < chi and clo < dhi, f"seed {seed}: free data anchor [0x{dlo:x},0x{dhi:x}) shadows forced code [0x{clo:x},0x{chi:x})")


class TestRegions(unittest.TestCase):
    def test_floating_region_cannot_steal_exact_physical_span(self):
        base = 0x8000_0000
        region = MemoryRegion(size=0x1000, align=0x1000)
        exact = _req(
            _page(),
            RV.AddressType.PHYSICAL,
            size=0x2000,
            addr=AddrSpec(exact=base),
        )
        member = _req(
            _page(),
            RV.AddressType.PHYSICAL,
            addr=AddrSpec(region=region),
        )
        addrgen = AddrGen(
            RandNum(seed=1),
            Memory(dram_ranges=[DramRange(start=base, size=0x3000)]),
        )

        result = BatchAllocationStrategy().solve_in_place(
            [exact, member],
            [region],
            addrgen,
            RandNum(seed=1),
        )

        self.assertEqual(exact.allocated, base)
        self.assertEqual(result.region_bases[region], base + 0x2000)
        self.assertEqual(member.allocated, base + 0x2000)

    def test_floating_region_cannot_steal_exact_rooted_relation_span(self):
        base = 0x8000_0000
        anchor_page = _page()
        anchor = _req(
            anchor_page,
            RV.AddressType.PHYSICAL,
            addr=AddrSpec(exact=base),
        )
        forced = _req(
            _page(),
            RV.AddressType.PHYSICAL,
            addr=AddrSpec(relation=OffsetFrom(anchor_page, 0x1000)),
        )
        region = MemoryRegion(size=0x2000, align=0x1000)
        member = _req(
            _page(),
            RV.AddressType.PHYSICAL,
            addr=AddrSpec(region=region),
        )
        addrgen = AddrGen(
            RandNum(seed=1),
            Memory(dram_ranges=[DramRange(start=base, size=0x4000)]),
        )

        result = BatchAllocationStrategy().solve_in_place(
            [anchor, forced, member],
            [region],
            addrgen,
            RandNum(seed=1),
        )

        self.assertEqual(forced.allocated, base + 0x1000)
        self.assertEqual(result.region_bases[region], base + 0x2000)

    def test_member_lands_inside_floating_region(self):
        region = MemoryRegion(size=0x10000, align=0x10000)
        members = [_req(_page(), RV.AddressType.PHYSICAL, addr=AddrSpec(region=region)) for _ in range(4)]
        res = BatchAllocationStrategy().solve_in_place(members, [region], _addrgen(), RandNum(seed=1))
        base = res.region_bases[region]
        self.assertEqual(base & (0x10000 - 1), 0, "region base not aligned")
        pas = []
        for m in members:
            self.assertTrue(base <= m.allocated < base + 0x10000, "member outside region")
            pas.append((m.allocated, m.allocated + m.size))
        self.assertFalse(_spans_overlap(pas), "members overlap inside region")

    def test_duplicate_floating_region_is_one_declaration(self):
        base = 0x8000_0000
        region = MemoryRegion(size=0x1000, align=0x1000)
        addrgen = AddrGen(
            RandNum(seed=1),
            Memory(dram_ranges=[DramRange(start=base, size=region.size)]),
        )

        result = BatchAllocationStrategy().solve_in_place(
            [],
            [region, region],
            addrgen,
            RandNum(seed=1),
        )

        self.assertEqual(result.region_bases[region], base)

    def test_fixed_region_base_is_pinned(self):
        region = MemoryRegion(size=0x10000, align=0x10000, base=0x1_0000_0000)
        m = _req(_page(), RV.AddressType.PHYSICAL, addr=AddrSpec(region=region))
        res = BatchAllocationStrategy().solve_in_place([m], [region], _addrgen(), RandNum(seed=1))
        self.assertEqual(res.region_bases[region], 0x1_0000_0000)
        self.assertTrue(0x1_0000_0000 <= m.allocated < 0x1_0001_0000)

    def test_fixed_region_describes_a_range_without_reserving_every_byte(self):
        base = 0x1_0000_0000
        region = MemoryRegion(size=0x10000, align=0x1000, base=base)
        exact = _req(
            _page(),
            RV.AddressType.PHYSICAL,
            addr=AddrSpec(exact=base, bits=56),
        )
        member = _req(
            _page(),
            RV.AddressType.PHYSICAL,
            addr=AddrSpec(region=region, bits=56),
        )

        BatchAllocationStrategy().solve_in_place(
            [exact, member],
            [region],
            _addrgen(),
            RandNum(seed=1),
        )
        self.assertEqual(exact.allocated, base)
        self.assertTrue(base <= member.allocated < base + region.size)
        self.assertNotEqual(member.allocated, exact.allocated)

    def test_exactly_full_region_never_fails_from_random_retries(self):
        """Every aligned slot exists and is required, so every seed is feasible."""
        for seed in range(16):
            region = MemoryRegion(size=0x40000, align=0x1000, base=0x1_0000_0000)
            members = [_req(_page(), RV.AddressType.PHYSICAL, addr=AddrSpec(region=region)) for _ in range(64)]
            BatchAllocationStrategy().solve_in_place(members, [region], _addrgen(seed), RandNum(seed))
            self.assertEqual(
                {m.allocated for m in members},
                {region.base + offset for offset in range(0, region.size, 0x1000)},
            )

    def test_member_structural_claim_cannot_overlap_exact_linear_page(self):
        space = Space(paging_mode=RV.RiscvPagingModes.SV39)
        base = 0x8000_0000
        region = MemoryRegion(size=0x1000, align=0x1000, base=base)
        exact_page = Page(space)
        exact = AllocRequest(
            page=exact_page,
            addr_type=RV.AddressType.LINEAR,
            size=0x1000,
            addr=AddrSpec(exact=base, bits=39),
            space_key=space,
        )
        member_page = Page(_SPACE)
        member = AllocRequest(
            page=member_page,
            addr_type=RV.AddressType.PHYSICAL,
            size=0x1000,
            addr=AddrSpec(region=region, bits=56),
            claims=(
                SpanClaim(
                    RV.AddressType.PHYSICAL,
                    None,
                    0x1000,
                    ClaimKind.BACKING,
                    "member",
                ),
                SpanClaim(
                    RV.AddressType.LINEAR,
                    space,
                    0x1000,
                    ClaimKind.STRUCTURAL,
                    "member",
                ),
            ),
        )
        addrgen = _addrgen()
        addrgen.make_space_pool(space)

        with self.assertRaises(AddrGenError):
            BatchAllocationStrategy().solve_in_place(
                [exact, member],
                [region],
                addrgen,
                RandNum(seed=1),
            )


class TestWithin(unittest.TestCase):
    """``AddrSpec.within``: a draw confined to the union of regions."""

    _BASE = 0x9000_0000

    @staticmethod
    def _within(*regions, size=RV.RiscvPageSizes.S4KB, **kwargs):
        return _req(_page(size), RV.AddressType.PHYSICAL, addr=AddrSpec(within=regions, **kwargs))

    @staticmethod
    def _inside(value, size, regions, bases):
        return any(bases[region] <= value and value + size <= bases[region] + region.size for region in regions)

    def assertPlaced(self, reqs, regions, bases):
        for req in reqs:
            self.assertTrue(self._inside(req.allocated, req.size, req.addr.within or (req.addr.region,), bases), f"0x{req.allocated:x} outside its domain")
        self.assertFalse(_spans_overlap([(req.allocated, req.allocated + req.size) for req in reqs]))

    def test_spec_normalizes_and_excludes_other_modes(self):
        region = MemoryRegion(size=0x1000)
        self.assertEqual(AddrSpec(within=[region]).within, (region,))
        for kwargs in ({"exact": self._BASE}, {"relation": SameAs(_page())}, {"region": region}):
            with self.subTest(kwargs=kwargs), self.assertRaisesRegex(ValueError, "placement mode"):
                AddrSpec(within=(region,), **kwargs)

    def test_fixed_region(self):
        region = MemoryRegion(size=0x4000, base=self._BASE)
        reqs = [self._within(region) for _ in range(4)]
        addrgen = _addrgen()
        BatchAllocationStrategy().solve_in_place(reqs, [], addrgen, RandNum(seed=1))
        self.assertEqual(sorted(req.allocated for req in reqs), [self._BASE + offset for offset in range(0, 0x4000, 0x1000)])
        self.assertTrue(addrgen.physical_overlap(self._BASE, 0x4000))
        self.assertFalse(addrgen.has_region_pool(region))

    def test_floating_region(self):
        region = MemoryRegion(size=0x10000, align=0x10000)
        reqs = [self._within(region) for _ in range(16)]
        result = BatchAllocationStrategy().solve_in_place(reqs, [region], _addrgen(), RandNum(seed=1))
        self.assertPlaced(reqs, [region], result.region_bases)

    def test_floating_region_must_be_solved(self):
        region = MemoryRegion(size=0x1000)
        with self.assertRaisesRegex(ValueError, "floating region"):
            BatchAllocationStrategy().solve_in_place([self._within(region)], [], _addrgen(), RandNum(seed=1))

    def test_physical_only(self):
        region = MemoryRegion(size=0x1000, base=self._BASE)
        with self.assertRaisesRegex(ValueError, "physical"):
            BatchAllocationStrategy().solve_in_place([_linear_req(addr=AddrSpec(within=(region,)))], [], _addrgen(), RandNum(seed=1))

    def test_several_regions_fill_both_and_pick_either(self):
        fixed = MemoryRegion(size=0x2000, base=self._BASE)
        floating = MemoryRegion(size=0x2000, align=0x2000)
        reqs = [self._within(fixed, floating) for _ in range(4)]
        result = BatchAllocationStrategy().solve_in_place(reqs, [floating], _addrgen(), RandNum(seed=1))
        bases = {fixed: fixed.base, floating: result.region_bases[floating]}
        self.assertPlaced(reqs, [fixed, floating], bases)
        picked = set()
        for seed in range(20):
            req = self._within(fixed, floating)
            result = BatchAllocationStrategy().solve_in_place([req], [floating], _addrgen(seed), RandNum(seed))
            picked.add(fixed if req.allocated < self._BASE + 0x2000 and req.allocated >= self._BASE else floating)
        self.assertEqual(picked, {fixed, floating})

    def test_variants_draw_inside_the_region(self):
        region = MemoryRegion(size=0x10000, align=0x10000)
        req = _variant_req(
            PlacementVariant(size=0x1000, addr=AddrSpec(and_mask=~(_MB2 - 1), within=(region,)), payload="2M"),
            PlacementVariant(size=0x1000, addr=AddrSpec(and_mask=~0xFFF, within=(region,)), payload="4K"),
        )
        others = [self._within(region) for _ in range(15)]
        result = BatchAllocationStrategy().solve_in_place([req, *others], [region], _addrgen(), RandNum(seed=1))
        base = result.region_bases[region]
        if base & (_MB2 - 1):
            self.assertEqual(result.choices[req.page].payload, "4K")
        self.assertTrue(base <= req.allocated < base + region.size)
        self.assertPlaced(others, [region], result.region_bases)
        self.assertNotIn(req.allocated, {other.allocated for other in others})

    def test_companion_beside_a_within_leader(self):
        space = Space(paging_mode=RV.RiscvPagingModes.SV39, stage=Stage.G)
        region = MemoryRegion(size=0x4000, base=self._BASE)
        companions = [AllocRequest(page=_page(), addr_type=RV.AddressType.LINEAR, size=0x1000, addr=AddrSpec(bits=39), space_key=space) for _ in range(4)]
        reqs = [_variant_req(PlacementVariant(size=0x1000, addr=AddrSpec(within=(region,)), companions=(companion,), payload="only")) for companion in companions]
        addrgen = _addrgen()
        addrgen.make_space_pool(space, mirror_global=False)
        result = BatchAllocationStrategy().solve_in_place(reqs, [], addrgen, RandNum(seed=1))
        self.assertEqual(sorted(req.allocated for req in reqs), [self._BASE + offset for offset in range(0, 0x4000, 0x1000)])
        for companion in companions:
            self.assertEqual(companion.allocated, result.addresses[companion.page])
            self.assertTrue(addrgen.linear_overlap(companion.allocated, 0x1000, space))

    def test_exhaustion_is_region_exhausted(self):
        for region in (MemoryRegion(size=0x2000, align=0x2000), MemoryRegion(size=0x2000, base=self._BASE)):
            with self.subTest(floating=region.base is None):
                reqs = [self._within(region) for _ in range(3)]
                with self.assertRaises(AddressSpaceExhausted) as ctx:
                    BatchAllocationStrategy().solve_in_place(reqs, [region], _addrgen(), RandNum(seed=1))
                self.assertIs(ctx.exception.kind, FailureKind.REGION_EXHAUSTED)
                self.assertIn(region, [participant.subject for participant in ctx.exception.participants])

    def test_exhaustion_backjumps(self):
        # The two leading pages must share one half of the region for the 8 KiB page to fit.
        retried = False
        for seed in range(20):
            region = MemoryRegion(size=0x4000, align=0x4000)
            small = [self._within(region) for _ in range(2)]
            large = dataclasses.replace(self._within(region, and_mask=~0x1FFF), size=0x2000)
            strategy = _LeadingDraws(*(req.page for req in small))
            result = strategy.solve_in_place([*small, large], [region], _addrgen(seed), RandNum(seed))
            self.assertPlaced([*small, large], [region], result.region_bases)
            retried |= strategy.stats.options > 3
        self.assertTrue(retried)

    def test_overlapping_fixed_windows_do_not_double_allocate(self):
        low = MemoryRegion(size=0x4000, base=self._BASE)
        high = MemoryRegion(size=0x4000, base=self._BASE + 0x2000)
        for seed in range(10):
            reqs = [self._within(low) for _ in range(3)] + [self._within(high) for _ in range(3)]
            BatchAllocationStrategy().solve_in_place(reqs, [], _addrgen(seed), RandNum(seed))
            self.assertPlaced(reqs, [low, high], {low: low.base, high: high.base})

    def test_ignores_builder_exclusions(self):
        region = MemoryRegion(size=0x2000, base=self._BASE)
        excluded = ExcludedRegion.from_interval(self._BASE, self._BASE + 0x2000)
        addrgen = AddrGen(RandNum(seed=1), _memory(), excluded_regions=[excluded])
        reqs = [self._within(region) for _ in range(2)]
        BatchAllocationStrategy().solve_in_place(reqs, [], addrgen, RandNum(seed=1))
        self.assertEqual(sorted(req.allocated for req in reqs), [self._BASE, self._BASE + 0x1000])

    def test_region_members_and_within_share_a_floating_region(self):
        for seed in range(10):
            region = MemoryRegion(size=0x8000, align=0x8000)
            members = [_req(_page(), RV.AddressType.PHYSICAL, addr=AddrSpec(region=region)) for _ in range(4)]
            within = [self._within(region) for _ in range(4)]
            addrgen = _addrgen(seed)
            result = BatchAllocationStrategy().solve_in_place([*members, *within], [region], addrgen, RandNum(seed))
            self.assertPlaced([*members, *within], [region], result.region_bases)
            self.assertTrue(addrgen.has_region_pool(region))

    def test_floating_region_draw_honors_within_member_bits(self):
        for seed in range(10):
            region = MemoryRegion(size=0x10000, align=0x10000)
            narrow = self._within(region, bits=34)
            result = BatchAllocationStrategy().solve_in_place([narrow, self._within(region)], [region], _addrgen(seed), RandNum(seed))
            self.assertLessEqual(result.region_bases[region] + region.size, 1 << 34)
            self.assertLess(narrow.allocated, 1 << 34)

    def test_region_pool_only_for_named_regions(self):
        named = MemoryRegion(size=0x4000, align=0x4000)
        unnamed = MemoryRegion(size=0x4000, align=0x4000)
        member = _req(_page(), RV.AddressType.PHYSICAL, addr=AddrSpec(region=unnamed))
        addrgen = _addrgen()
        BatchAllocationStrategy().solve_in_place([member, self._within(named)], [named, unnamed], addrgen, RandNum(seed=1))
        self.assertTrue(addrgen.has_region_pool(named))
        self.assertFalse(addrgen.has_region_pool(unnamed))

    def test_seed_sweep(self):
        for seed in range(20):
            fixed = MemoryRegion(size=0x10000, base=self._BASE)
            floating = MemoryRegion(size=0x10000, align=0x10000)
            reqs = [self._within(fixed) for _ in range(3)]
            reqs += [self._within(floating) for _ in range(3)]
            reqs += [self._within(fixed, floating) for _ in range(6)]
            reqs.append(dataclasses.replace(self._within(floating, and_mask=~0x3FFF), size=0x4000))
            plain = [_phys_req() for _ in range(8)]
            result = BatchAllocationStrategy().solve_in_place([*reqs, *plain], [floating], _addrgen(seed), RandNum(seed))
            bases = {fixed: fixed.base, floating: result.region_bases[floating]}
            self.assertPlaced(reqs, [fixed, floating], bases)
            self.assertFalse(_spans_overlap([(req.allocated, req.allocated + req.size) for req in (*reqs, *plain)]))


class TestRegionsInSearch(unittest.TestCase):
    """Region bases and members are search decisions: a gigapage keeps the only 1 GiB slot.

    DRAM ``[0x8000_2000, 0x1_0000_0000)`` has one 1 GiB-aligned slot, so any 4 KiB region
    member drawn into it before the gigapage makes the gigapage unsatisfiable.
    """

    _DRAM = (0x8000_2000, 0x7FFF_E000)
    _SLOT = 0xC000_0000

    def _solve(self, seed, region):
        memory = Memory(dram_ranges=[DramRange(start=self._DRAM[0], size=self._DRAM[1])])
        giga = _req(_page(RV.RiscvPageSizes.S1GB), RV.AddressType.PHYSICAL, addr=AddrSpec(and_mask=~0x3FFF_FFFF & 0xFFFFFFFFFFFFFFFF))
        member = _req(_page(), RV.AddressType.PHYSICAL, addr=AddrSpec(region=region))
        result = BatchAllocationStrategy().solve_in_place([member, giga], [region], AddrGen(RandNum(seed=seed), memory), RandNum(seed=seed))
        self.assertEqual(giga.allocated, self._SLOT)
        self.assertFalse(_spans_overlap([(giga.allocated, giga.allocated + giga.size), (member.allocated, member.allocated + member.size)]))
        return result, member

    def test_fixed_region_member_leaves_the_gigapage_slot(self):
        for seed in range(40):
            region = MemoryRegion(size=self._DRAM[1], align=0x1000, base=self._DRAM[0])
            _, member = self._solve(seed, region)
            self.assertLessEqual(region.base, member.allocated)

    def test_floating_region_leaves_the_gigapage_slot(self):
        for seed in range(40):
            region = MemoryRegion(size=0x1000, align=0x1000)
            result, member = self._solve(seed, region)
            self.assertEqual(member.allocated, result.region_bases[region])

    def test_floating_needs_region_leaves_the_gigapage_slot(self):
        memory = Memory(dram_ranges=[DramRange(start=self._DRAM[0], size=self._DRAM[1])])
        for seed in range(40):
            region = MemoryRegion(size=0x1000, align=0x1000)
            giga = _req(_page(RV.RiscvPageSizes.S1GB), RV.AddressType.PHYSICAL, addr=AddrSpec(and_mask=~0x3FFF_FFFF & 0xFFFFFFFFFFFFFFFF))
            member = _req(Page(space=_SPACE, needs={_A: region}), RV.AddressType.PHYSICAL)
            result = BatchAllocationStrategy().solve_in_place([member, giga], [], AddrGen(RandNum(seed=seed), memory), RandNum(seed=seed))
            self.assertEqual(giga.allocated, self._SLOT)
            self.assertEqual(member.allocated, result.region_bases[region])
            self.assertFalse(_spans_overlap([(giga.allocated, giga.allocated + giga.size), (member.allocated, member.allocated + member.size)]))


class TestRegionReservationSymmetry(unittest.TestCase):
    """Solve-time AddrGen reservations must match what ``_winning_spans`` lists.

    Floating regions already book their whole window in AddrGen, so members only
    enter the ledger. Fixed regions book nothing, so members must reserve their
    own spans during the solve -- otherwise AddrGen keeps offering those bytes to
    free draws and the ledger burns a backtrack on every collision.
    """

    def test_fixed_region_member_is_reserved_in_addrgen(self):
        base = 0x9000_0000
        region = MemoryRegion(size=0x1000, align=0x1000, base=base)
        member = _req(_page(), RV.AddressType.PHYSICAL, addr=AddrSpec(region=region))
        addrgen = _addrgen()
        BatchAllocationStrategy().solve_in_place([member], [region], addrgen, RandNum(seed=1))
        self.assertEqual(member.allocated, base)
        self.assertTrue(addrgen.physical_overlap(base, 0x1000))

    def test_fixed_region_member_outside_dram_is_still_reservable(self):
        # reserve_memory maps any address to a cluster by bit_length; a decoy above
        # every DRAM/MMIO segment must not raise when the solve books its member.
        base = 0x6147_DB84_00000
        region = MemoryRegion(size=0x1000, align=0x1000, base=base)
        member = _req(_page(), RV.AddressType.PHYSICAL, addr=AddrSpec(region=region))
        addrgen = _addrgen()
        BatchAllocationStrategy().solve_in_place([member], [region], addrgen, RandNum(seed=1))
        self.assertTrue(addrgen.physical_overlap(member.allocated, member.size))

    def test_floating_region_member_does_not_double_reserve_in_addrgen(self):
        """Members of a floating region stay ledger-only; the window is already booked."""
        region = MemoryRegion(size=0x10000, align=0x10000)
        member = _req(_page(), RV.AddressType.PHYSICAL, addr=AddrSpec(region=region))
        addrgen = _addrgen()
        reserved = []
        original = addrgen.reserve_memory

        def spy(address_type, start_address, size, interesting_address=False, space_key=None):
            reserved.append((address_type, start_address, size))
            return original(address_type, start_address, size, interesting_address=interesting_address, space_key=space_key)

        addrgen.reserve_memory = spy
        res = BatchAllocationStrategy().solve_in_place([member], [region], addrgen, RandNum(seed=1))
        base = res.region_bases[region]
        # The floating window's draw books it; the member's span is not a separate
        # AddrGen reservation.
        self.assertTrue(addrgen.physical_overlap(base, region.size))
        self.assertNotIn((RV.AddressType.PHYSICAL, member.allocated, member.size), reserved)

    def test_solve_time_fixed_member_blocks_addrgen_before_commit(self):
        """AddrGen sees the member as soon as it is placed."""
        base = 0x9000_0000
        region = MemoryRegion(size=0x1000, align=0x1000, base=base)
        member = _req(_page(), RV.AddressType.PHYSICAL, addr=AddrSpec(region=region))
        strategy = BatchAllocationStrategy()
        addrgen = _addrgen()
        seen = []

        original_commit = strategy._commit_bundle

        def wrap(bundle, by_page, ag, reservations, pending):
            original_commit(bundle, by_page, ag, reservations, pending)
            seen.extend(ag.physical_overlap(value, by_page[page].size) for page, value in bundle.items())

        strategy._commit_bundle = wrap
        strategy.solve_in_place([member], [region], addrgen, RandNum(seed=1))
        self.assertEqual(seen, [True])


class TestExclusionOverride(unittest.TestCase):
    """Window-confined draws honor exclusions, except one covering the whole window."""

    _BASE = 0x8000_0000
    _SIZE = 0x1000

    def _setup(self):
        mem = Memory(dram_ranges=[DramRange(start=self._BASE, size=self._SIZE)])
        excluded = ExcludedRegion.from_interval(self._BASE, self._BASE + self._SIZE)
        addrgen = AddrGen(RandNum(seed=1), mem, excluded_regions=[excluded])
        region = MemoryRegion(size=self._SIZE, align=0x1000, base=self._BASE)
        return addrgen, region

    def test_region_member_with_empty_exclude_places_inside_window(self):
        addrgen, region = self._setup()
        member = _req(
            _page(),
            RV.AddressType.PHYSICAL,
            addr=AddrSpec(region=region, exclude=()),
        )
        BatchAllocationStrategy().solve_in_place([member], [region], addrgen, RandNum(seed=1))
        self.assertTrue(self._BASE <= member.allocated < self._BASE + self._SIZE)

    def test_fixed_region_member_places_despite_overlapping_exclusion(self):
        # Geometry-only: a fixed region that coincides with an exclusion still receives
        # its members (adopted decoy / in_pma parity with master).
        addrgen, region = self._setup()
        member = _req(
            _page(),
            RV.AddressType.PHYSICAL,
            addr=AddrSpec(region=region),
        )
        BatchAllocationStrategy().solve_in_place([member], [region], addrgen, RandNum(seed=1))
        self.assertTrue(self._BASE <= member.allocated < self._BASE + self._SIZE)

    def test_ordinary_free_draw_still_hits_exclusion(self):
        addrgen, region = self._setup()
        free = _phys_req()
        with self.assertRaises(AddrGenError):
            BatchAllocationStrategy().solve_in_place([free], [], addrgen, RandNum(seed=1))

    def _solve(self, reqs, regions, excluded, seed):
        addrgen = AddrGen(RandNum(seed=seed), _memory(), excluded_regions=excluded)
        return BatchAllocationStrategy().solve_in_place(reqs, regions, addrgen, RandNum(seed=seed))

    def test_region_member_avoids_partial_exclusion(self):
        region = MemoryRegion(size=0x2000, align=0x1000, base=self._BASE)
        for seed in range(10):
            member = _req(_page(), RV.AddressType.PHYSICAL, addr=AddrSpec(region=region))
            self._solve([member], [region], [ExcludedRegion.from_interval(self._BASE, self._BASE + 0x1000)], seed)
            self.assertEqual(member.allocated, self._BASE + 0x1000)

    def test_region_members_avoid_masked_exclusion(self):
        region = MemoryRegion(size=0x8000, align=0x1000, base=self._BASE)
        for seed in range(10):
            members = [_req(_page(), RV.AddressType.PHYSICAL, addr=AddrSpec(region=region)) for _ in range(4)]
            self._solve(members, [region], [ExcludedRegion.from_mask(0x1000, 0)], seed)
            self.assertEqual(sorted(member.allocated for member in members), [self._BASE + offset for offset in (0x1000, 0x3000, 0x5000, 0x7000)])

    def test_masked_exclusion_covering_the_window_is_ignored(self):
        region = MemoryRegion(size=0x4000, align=0x4000, base=self._BASE)
        covering = ExcludedRegion.from_mask(0xFFFF_FFFF_FFFF_C000, self._BASE)
        members = [_req(_page(), RV.AddressType.PHYSICAL, addr=AddrSpec(region=region)) for _ in range(4)]
        self._solve(members, [region], [covering], 1)
        self.assertEqual(sorted(member.allocated for member in members), [self._BASE + offset for offset in range(0, 0x4000, 0x1000)])

    def test_linear_region_members_ignore_physical_exclusions(self):
        region = MemoryRegion(size=0x2000, align=0x1000, base=self._BASE)
        members = [_req(_page(), RV.AddressType.LINEAR, addr=AddrSpec(region=region)) for _ in range(2)]
        self._solve(members, [region], [ExcludedRegion.from_interval(self._BASE, self._BASE + 0x1000)], 1)
        self.assertEqual(sorted(member.allocated for member in members), [self._BASE, self._BASE + 0x1000])

    def test_fixed_within_avoids_partial_exclusion(self):
        region = MemoryRegion(size=0x2000, base=self._BASE)
        for seed in range(10):
            req = _req(_page(), RV.AddressType.PHYSICAL, addr=AddrSpec(within=(region,)))
            self._solve([req], [], [ExcludedRegion.from_interval(self._BASE, self._BASE + 0x1000)], seed)
            self.assertEqual(req.allocated, self._BASE + 0x1000)

    def test_needs_member_avoids_partial_exclusion(self):
        fixed = MemoryRegion(base=self._BASE, size=0x2000)
        for seed in range(10):
            req = _req(Page(space=_SPACE, needs={_A: fixed}, span=Span(size=0x40, align=0x40)), RV.AddressType.PHYSICAL)
            result = self._solve([req], [], [ExcludedRegion.from_interval(self._BASE, self._BASE + 0x1000)], seed)
            self.assertEqual(result.addresses[req.page], self._BASE + 0x1000)


class _RejectFirstN(BatchAllocationStrategy):
    """Rejects the first ``_REJECTIONS`` candidates, then behaves normally."""

    _REJECTIONS = 0

    def __init__(self):
        self._seen = 0

    def _claims_fit(self, *args, **kwargs):
        self._seen += 1
        if self._seen <= self._REJECTIONS:
            self._last_claim_conflict = "forced rejection"
            return False
        return super()._claims_fit(*args, **kwargs)


class _RejectEverything(BatchAllocationStrategy):
    _REGION_REJECTION_BUDGET = 4

    def _claims_fit(self, *args, **kwargs):
        self._last_claim_conflict = "forced rejection"
        return False


class TestRegionPlacementCost(unittest.TestCase):
    """Placing inside a region must not cost anything per candidate address.

    A 1 GiB region holds 262144 4 KiB slots; the members below would each pay that
    (times the occupancy) if selection enumerated candidates instead of counting
    them, and would pay it again for every rejected candidate.
    """

    _BASE = 0x1_0000_0000
    _GIB = 0x4000_0000

    def _region(self, size=None):
        return MemoryRegion(size=size or self._GIB, align=0x1000, base=self._BASE)

    def test_many_members_in_a_huge_region(self):
        region = self._region()
        members = [_req(_page(), RV.AddressType.PHYSICAL, addr=AddrSpec(region=region)) for _ in range(150)]
        started = time.monotonic()
        BatchAllocationStrategy().solve_in_place(members, [region], _addrgen(), RandNum(seed=1))
        elapsed = time.monotonic() - started
        placed = sorted((m.allocated, m.allocated + m.size) for m in members)
        self.assertEqual(len({m.allocated for m in members}), len(members))
        self.assertFalse(_spans_overlap(placed))
        for start, end in placed:
            self.assertTrue(self._BASE <= start and end <= self._BASE + region.size)
        self.assertLess(elapsed, 30.0, "region placement scaled with region size, not occupancy")

    def test_superpage_member_without_a_folded_alignment_mask(self):
        """The builder folds pagesize alignment into ``and_mask``; the solver cannot rely on it.

        Without folding it here, a 2 MiB member in a 1 GiB region would draw 4 KiB
        candidates and have 511 of every 512 rejected by ``_claims_fit``.
        """
        for pagesize in (RV.RiscvPageSizes.S2MB, RV.RiscvPageSizes.S1GB):
            alignment = RV.RiscvPageSizes.memory(pagesize)
            region = MemoryRegion(size=4 * alignment, align=0x1000, base=self._BASE)
            member = _req(_page(pagesize), RV.AddressType.PHYSICAL, addr=AddrSpec(region=region))
            BatchAllocationStrategy().solve_in_place([member], [region], _addrgen(), RandNum(seed=1))
            self.assertEqual(member.allocated % alignment, 0, f"{pagesize.name} member is misaligned")
            self.assertTrue(self._BASE <= member.allocated < self._BASE + region.size)

    def test_selection_does_not_loop_over_candidate_addresses(self):
        """A structural guard: the selector must not iterate a candidate range.

        Scoped to ``_place_in_region`` on purpose -- ``range`` is legitimate
        elsewhere in this module (``_SpanIndex`` walks cells on every claim check).
        """
        source = textwrap.dedent(inspect.getsource(BatchAllocationStrategy._place_in_region))
        tree = ast.parse(source)
        called = {node.func.id for node in ast.walk(tree) if isinstance(node, ast.Call) and isinstance(node.func, ast.Name)}
        self.assertNotIn("range", called)
        self.assertFalse([node for node in ast.walk(tree) if isinstance(node, (ast.For, ast.While))], "candidate selection must not loop")


class TestRegionMemberGeometry(unittest.TestCase):
    """A region member honors its own masks, width, and pagesize alignment -- nothing else."""

    _BASE = 0x1_0000_0000

    def _place(self, addr_kw, pagesize=RV.RiscvPageSizes.S4KB, region_size=0x40000, seeds=8, size=None, reserve_size=None):
        placed = set()
        for seed in range(seeds):
            region = MemoryRegion(size=region_size, align=0x1000, base=self._BASE)
            page = Page(space=_SPACE, pagesize=pagesize, reserve_size=reserve_size)
            member = _req(page, RV.AddressType.PHYSICAL, size=size, addr=AddrSpec(region=region, **addr_kw))
            BatchAllocationStrategy().solve_in_place([member], [region], _addrgen(seed), RandNum(seed=seed))
            placed.add(member.allocated)
        return placed

    def test_and_mask_coarsens_placement(self):
        placed = self._place({"and_mask": ~0xFFFF & 0xFFFFFFFFFFFFFFFF})
        self.assertEqual(placed, {self._BASE, self._BASE + 0x10000, self._BASE + 0x20000, self._BASE + 0x30000})

    def test_non_contiguous_and_mask_is_honored(self):
        and_mask = 0xFFFFFFFFFFFFFFFF & ~0x2000 & ~0xFFF
        placed = self._place({"and_mask": and_mask})
        for value in placed:
            self.assertEqual(value & 0x2000, 0, f"0x{value:x} set a bit the and_mask cleared")
        self.assertGreater(len(placed), 1)

    def test_or_mask_forces_bits(self):
        placed = self._place({"or_mask": 0x20000})
        for value in placed:
            self.assertEqual(value & 0x20000, 0x20000, f"0x{value:x} dropped the or_mask bit")
        self.assertGreater(len(placed), 1)

    def test_bits_bounds_placement(self):
        base = 0x1_0000
        region = MemoryRegion(size=0x40000, align=0x1000, base=base)
        for seed in range(8):
            member = _req(_page(), RV.AddressType.PHYSICAL, addr=AddrSpec(region=region, bits=17))
            BatchAllocationStrategy().solve_in_place([member], [region], _addrgen(seed), RandNum(seed=seed))
            self.assertLess(member.allocated, 1 << 17, "placement exceeded the requested address width")

    def test_or_mask_conflicting_with_pagesize_alignment_is_rejected(self):
        region = MemoryRegion(size=0x400000, align=0x1000, base=self._BASE)
        member = _req(_page(RV.RiscvPageSizes.S2MB), RV.AddressType.PHYSICAL, addr=AddrSpec(region=region, or_mask=0x1000))
        with self.assertRaisesRegex(AddressSpaceExhausted, "no free base for member") as exhausted:
            BatchAllocationStrategy().solve_in_place([member], [region], _addrgen(), RandNum(seed=1))
        self.assertEqual(exhausted.exception.kind, FailureKind.REGION_EXHAUSTED)
        self.assertEqual(exhausted.exception.context["required_size"], 0x200000)

    def test_reserve_size_larger_than_pagesize_still_fits_without_overlap(self):
        # Room to spare: a 0x2000 span placed on a 4 KiB grid can strand the 4 KiB
        # below it, so an exactly-sized region would only admit the perfect packing.
        region = MemoryRegion(size=0x10000, align=0x1000, base=self._BASE)
        members = [
            _req(
                Page(space=_SPACE, pagesize=RV.RiscvPageSizes.S4KB, reserve_size=0x2000),
                RV.AddressType.PHYSICAL,
                size=0x2000,
                addr=AddrSpec(region=region),
            )
            for _ in range(4)
        ]
        BatchAllocationStrategy().solve_in_place(members, [region], _addrgen(), RandNum(seed=1))
        self.assertFalse(_spans_overlap([(m.allocated, m.allocated + m.size) for m in members]))

    def test_reserve_size_smaller_than_pagesize_keeps_pagesize_alignment(self):
        alignment = RV.RiscvPageSizes.memory(RV.RiscvPageSizes.S2MB)
        placed = self._place({}, pagesize=RV.RiscvPageSizes.S2MB, region_size=4 * alignment, size=0x1000, reserve_size=0x1000)
        for value in placed:
            self.assertEqual(value % alignment, 0, f"0x{value:x} is not 2 MiB aligned")


class TestRegionCandidateRejection(unittest.TestCase):
    """A rejected candidate is one unusable base, not unusable memory."""

    _BASE = 0x1_0000_0000

    def test_rejections_do_not_consume_region_capacity(self):
        """Four members, four slots, two forced rejections: still feasible.

        Charging a rejection to the region (as occupancy) would leave one slot for
        three members.
        """

        class _RejectTwo(_RejectFirstN):
            _REJECTIONS = 2

        region = MemoryRegion(size=0x4000, align=0x1000, base=self._BASE)
        members = [_req(_page(), RV.AddressType.PHYSICAL, addr=AddrSpec(region=region)) for _ in range(4)]
        _RejectTwo().solve_in_place(members, [region], _addrgen(), RandNum(seed=1))
        self.assertEqual(
            {m.allocated for m in members},
            {self._BASE + offset for offset in range(0, region.size, 0x1000)},
        )

    def test_rejected_base_does_not_block_a_neighbour_whose_span_covers_it(self):
        """Excluding base 0x2000 must leave base 0x1000 selectable for a 0x2000-wide span."""
        region = MemoryRegion(size=0x4000, align=0x1000, base=0x1000)
        page = Page(space=_SPACE, pagesize=RV.RiscvPageSizes.S4KB, reserve_size=0x2000)
        req = _req(page, RV.AddressType.PHYSICAL, size=0x2000, addr=AddrSpec(region=region))
        strategy = BatchAllocationStrategy()
        rng = RandNum(seed=1)
        seen = {strategy._place_in_region(req, 0x1000, 0x1000 + region.size, [], [0x2000], rng) for _ in range(100)}
        self.assertEqual(seen, {0x1000, 0x3000})

    def test_rejection_budget_raises_without_touching_the_search_budget(self):
        region = MemoryRegion(size=0x40000, align=0x1000, base=self._BASE)
        member = _req(_page(), RV.AddressType.PHYSICAL, addr=AddrSpec(region=region))
        with self.assertRaisesRegex(AddrGenError, "candidates rejected in region"):
            _RejectEverything().solve_in_place([member], [region], _addrgen(), RandNum(seed=1))
        self.assertEqual(_RejectEverything._BACKTRACK_BUDGET, BatchAllocationStrategy._BACKTRACK_BUDGET)


class _Budget16Strategy(BatchAllocationStrategy):
    _BACKTRACK_BUDGET = 16


class TestSearchTerminates(unittest.TestCase):
    """Search must stop after a bounded number of backtracks."""

    _BASE = 0x8000_0000
    _SLOT = 0x1000
    _SPACE = Space(paging_mode=RV.RiscvPagingModes.SV39)

    @staticmethod
    def _mem(n_slots):
        return Memory(
            dram_ranges=[
                DramRange(start=TestSearchTerminates._BASE, size=n_slots * TestSearchTerminates._SLOT),
            ]
        )

    def _identity_setup(self, n_slots, n_reserved, seed):
        addrgen = AddrGen(RandNum(seed=seed), self._mem(n_slots))
        addrgen.make_space_pool(self._SPACE)
        for index in range(n_reserved):
            addrgen.reserve_memory(
                RV.AddressType.LINEAR,
                self._BASE + index * self._SLOT,
                self._SLOT,
                space_key=self._SPACE,
            )
        identity = AllocRequest(
            page=Page(self._SPACE),
            addr_type=RV.AddressType.PHYSICAL,
            size=self._SLOT,
            space_key=self._SPACE,
            addr=AddrSpec(and_mask=~(self._SLOT - 1), bits=64),
        )
        return addrgen, identity

    def test_local_candidate_rejection_exhausts_budget(self):
        """Greedy roots charge the budget when ``_bundle_fits`` rejects a candidate."""
        addrgen, identity = self._identity_setup(18, 17, seed=2)
        with self.assertRaisesRegex(PlanningExhausted, "search budget exhausted") as exhausted:
            _Budget16Strategy().solve_in_place([identity], [], addrgen, RandNum(seed=2))
        self.assertEqual(exhausted.exception.kind, FailureKind.SEARCH_EXHAUSTED)
        self.assertIn("bounded backtracking limit", str(exhausted.exception))

    def test_recursive_subtree_failure_exhausts_budget(self):
        """Non-greedy rollback roots charge the budget when a subtree search fails."""
        anchor_page = Page(Space(paging_mode=RV.RiscvPagingModes.DISABLE))
        anchor = AllocRequest(
            page=anchor_page,
            addr_type=RV.AddressType.PHYSICAL,
            size=self._SLOT,
            addr=AddrSpec(and_mask=0xFFFFFFFFFFFFF000, bits=64),
        )
        derived = AllocRequest(
            page=Page(Space(paging_mode=RV.RiscvPagingModes.DISABLE)),
            addr_type=RV.AddressType.PHYSICAL,
            size=self._SLOT,
            addr=AddrSpec(
                relation=DerivedFrom(
                    anchor_page,
                    and_mask=0xFFFFFFFFFFFFF000,
                    random_mask=0xFFF,
                ),
                and_mask=0xFFFFFFFFFFFFF000,
                bits=64,
            ),
        )
        blockers = [
            AllocRequest(
                page=Page(Space(paging_mode=RV.RiscvPagingModes.DISABLE)),
                addr_type=RV.AddressType.PHYSICAL,
                size=self._SLOT,
                addr=AddrSpec(and_mask=0xFFFFFFFFFFFFF000, bits=64),
            )
            for _ in range(17)
        ]
        with self.assertRaisesRegex(PlanningExhausted, "search budget exhausted"):
            _Budget16Strategy().solve_in_place(
                [anchor, derived, *blockers],
                [],
                AddrGen(RandNum(seed=0), self._mem(18)),
                RandNum(seed=0),
            )

    def test_success_just_below_budget(self):
        """A feasible solve must succeed when failures stay under the budget."""

        class _Budget17Strategy(BatchAllocationStrategy):
            _BACKTRACK_BUDGET = 17

        addrgen, identity = self._identity_setup(18, 17, seed=0)
        _Budget17Strategy().solve_in_place([identity], [], addrgen, RandNum(seed=0))
        self.assertEqual(identity.allocated, self._BASE + 17 * self._SLOT)


class TestEmptyDomainFailsFast(unittest.TestCase):
    """A request no address can satisfy fails at once, blaming no earlier decision."""

    def test_secure_page_below_the_secure_region(self):
        # A secure page held to 39 bits while the secure region starts at
        # bit 50. Hard granule decisions placed first must not be blamed for it.
        memory = Memory.from_dict(
            {
                "dram": {
                    "dram0": {"address": "0x80000000", "size": "0x3FFFF80000000", "cacheable": True, "configurable": True},
                    "dram_sec": {"address": "0x4000000000000", "size": "0x4000000000000", "cacheable": True, "configurable": True, "secure": True},
                }
            }
        )
        strategy = _Budget16Strategy()
        builder = PageTableBuilder(rng=RandNum(seed=1), memory=memory, allocator=strategy)
        va = builder.add_space(Space(paging_mode=RV.RiscvPagingModes.SV39))
        for _ in range(20):
            src = builder.add_page(Page(space=va, reserve_granule=1 << 30))
            dst = builder.add_page(Page(space=builder.phys, addr=AddrSpec(bits=33)))
            builder.add_mapping(Mapping(src=src, dst=dst, pt_nodes={LEAF: PTNode(attrs={"v": 1, "r": 1, "w": 1, "a": 1, "d": 1})}))
        secure = builder.add_page(Page(space=builder.phys, addr=AddrSpec(qualifiers={RV.AddressQualifiers.ADDRESS_SECURE}, bits=39)))
        with self.assertRaises(AddressDomainEmpty) as caught:
            builder.build()
        self.assertEqual([participant.subject for participant in caught.exception.participants], [secure])
        self.assertIn("No compatible clusters", caught.exception.reason)


class TestExplicitSearchStack(unittest.TestCase):
    def test_deep_rollback_chain_ignores_the_recursion_limit(self):
        requests = [_phys_req() for _ in range(1500)]
        limit = sys.getrecursionlimit()
        sys.setrecursionlimit(200)
        try:
            # The search never touches the process-wide limit.
            with mock.patch("sys.setrecursionlimit", side_effect=AssertionError("recursion limit changed")):
                result = BatchAllocationStrategy().solve_in_place(requests, [], _addrgen(), RandNum(seed=1), rollback_pages={req.page for req in requests})
        finally:
            sys.setrecursionlimit(limit)
        self.assertEqual(len(result.addresses), len(requests))


class TestOrderIndependentCorrectness(unittest.TestCase):
    """Any request order yields a valid result; addresses may differ between orders."""

    def _build_set(self):
        """Build the named entities as plain Python locals -- no id/name lookup is
        needed even for shuffled re-identification, since the Page/AllocRequest
        objects themselves are held directly."""
        entities = {}

        def add(name, va_addr=None, pa_addr=None):
            va_req = _req(_page(), RV.AddressType.LINEAR, addr=va_addr or AddrSpec())
            pa_req = _req(_page(), RV.AddressType.PHYSICAL, addr=pa_addr or AddrSpec())
            entities[name] = (va_req, pa_req)
            return va_req.page, pa_req.page

        parent_va, parent_pa = add("parent")
        add("child", va_addr=AddrSpec(relation=OffsetFrom(parent_va, 0x1000)), pa_addr=AddrSpec(relation=OffsetFrom(parent_pa, 0x1000)))
        add("alias", pa_addr=AddrSpec(relation=SameAs(parent_pa)))
        add("pinned", va_addr=AddrSpec(exact=0x8000_0000), pa_addr=AddrSpec(exact=0x9000_0000))
        for i in range(5):
            add(f"f{i}")

        reqs = []
        for va_req, pa_req in entities.values():
            reqs.extend([va_req, pa_req])
        return entities, reqs

    def test_all_orders_produce_valid_result(self):
        for trial in range(6):
            entities, reqs = self._build_set()
            rnd = random.Random(trial)
            rnd.shuffle(reqs)
            BatchAllocationStrategy().solve_in_place(reqs, [], _addrgen(seed=7), RandNum(seed=7))

            def va_of(name):
                return entities[name][0].allocated

            def pa_of(name):
                return entities[name][1].allocated

            # Relations hold regardless of the order requests were added.
            self.assertEqual(va_of("child"), va_of("parent") + 0x1000)
            self.assertEqual(pa_of("child"), pa_of("parent") + 0x1000)
            self.assertEqual(pa_of("alias"), pa_of("parent"))
            self.assertEqual(va_of("pinned"), 0x8000_0000)
            # Physical spans (minus the shared alias) do not overlap.
            pas = []
            for name, (_va_req, pa_req) in entities.items():
                if name == "alias":
                    continue
                pas.append((pa_req.allocated, pa_req.allocated + pa_req.size))
            self.assertFalse(_spans_overlap(pas), f"overlap on trial {trial}")


class TestGranuleAwareSolver(unittest.TestCase):
    """Granule claims expand after the draw; search retires whole preimages."""

    GRANULE = 1 << 30

    def _addrgen(self, seed=1):
        addrgen = _addrgen(seed=seed)
        addrgen.make_space_pool(_SPACE)
        return addrgen

    def _linear_with_granule(self, addr=None, size=0x1000, granule=None, page=None):
        page = page or _page()
        granule = self.GRANULE if granule is None else granule
        return AllocRequest(
            page=page,
            addr_type=RV.AddressType.LINEAR,
            size=size,
            addr=addr or AddrSpec(and_mask=0xFFFFFFFFFFFFF000),
            space_key=_SPACE,
            claims=(
                SpanClaim(
                    RV.AddressType.LINEAR,
                    _SPACE,
                    size,
                    ClaimKind.ADDRESS,
                    page,
                ),
                SpanClaim(
                    RV.AddressType.LINEAR,
                    _SPACE,
                    size,
                    ClaimKind.RESERVATION,
                    page,
                    allow_contained_share=True,
                    granule=granule,
                ),
            ),
        )

    def test_granule_affects_mrv_but_not_candidate_draw_size(self):
        req = self._linear_with_granule()
        strategy = BatchAllocationStrategy()
        self.assertEqual(strategy._reservation_span(req), 0x1000)
        self.assertEqual(strategy._validation_span(req), self.GRANULE)

    def test_mrv_includes_fixed_descendant_coverage(self):
        root_page = _page()
        child_page = _page(RV.RiscvPageSizes.S1GB)
        root = _req(
            root_page,
            RV.AddressType.PHYSICAL,
            size=0x1000,
        )
        child = AllocRequest(
            page=child_page,
            addr_type=RV.AddressType.LINEAR,
            size=0x1000,
            addr=AddrSpec(relation=SameAs(root_page)),
            space_key=_SPACE,
            claims=(
                SpanClaim(
                    RV.AddressType.LINEAR,
                    _SPACE,
                    self.GRANULE,
                    ClaimKind.COVERAGE,
                    child_page,
                ),
            ),
        )
        small = _phys_req()
        strategy = BatchAllocationStrategy()
        children = {root_page: [child]}

        self.assertEqual(strategy._reservation_span(root), 0x1000)
        self.assertLess(
            strategy._variable_key(root, children),
            strategy._variable_key(small, children),
        )

    def test_solve_reserves_actual_granule_span(self):
        exact = self.GRANULE + 0x1000
        req = self._linear_with_granule(addr=AddrSpec(exact=exact))
        addrgen = self._addrgen()
        BatchAllocationStrategy().solve_in_place([req], [], addrgen, RandNum(seed=1))
        # AddrGen may split a wide reserve across clusters; the union must still
        # cover the dynamic granule span (end - start), not merely claim.size.
        self.assertTrue(
            addrgen.linear_overlap(self.GRANULE, self.GRANULE, _SPACE),
            "committed linear pool must contain the full containing granule",
        )
        self.assertFalse(
            addrgen.linear_overlap(self.GRANULE - 0x1000, 0x1000, _SPACE),
            "bytes below the containing granule must stay free",
        )

    def test_free_granule_owner_avoids_exact_root_slot(self):
        pinned = self._linear_with_granule(addr=AddrSpec(exact=0x1000))
        free = self._linear_with_granule()
        started = time.monotonic()
        BatchAllocationStrategy().solve_in_place(
            [pinned, free],
            [],
            self._addrgen(),
            RandNum(seed=1),
        )
        self.assertLess(time.monotonic() - started, 5.0)
        self.assertNotEqual(
            free.allocated // self.GRANULE,
            pinned.allocated // self.GRANULE,
        )

    def test_same_as_preimage_retires_child_granule_at_root(self):
        root_page = _page()
        child_page = _page()
        root = AllocRequest(
            page=root_page,
            addr_type=RV.AddressType.LINEAR,
            size=0x1000,
            addr=AddrSpec(and_mask=0xFFFFFFFFFFFFF000),
            space_key=_SPACE,
            claims=(
                SpanClaim(
                    RV.AddressType.LINEAR,
                    _SPACE,
                    0x1000,
                    ClaimKind.ADDRESS,
                    root_page,
                ),
            ),
        )
        child = AllocRequest(
            page=child_page,
            addr_type=RV.AddressType.LINEAR,
            size=0x1000,
            addr=AddrSpec(relation=SameAs(root_page)),
            space_key=_SPACE,
            claims=(
                SpanClaim(
                    RV.AddressType.LINEAR,
                    _SPACE,
                    0x1000,
                    ClaimKind.RESERVATION,
                    root_page,
                    allow_contained_share=True,
                    granule=self.GRANULE,
                ),
            ),
        )
        strategy = BatchAllocationStrategy()
        value = self.GRANULE + 0x234000
        intervals = strategy._root_retire_intervals(
            root,
            value,
            {root_page: value, child_page: value},
            {root_page: root, child_page: child},
            {root_page: [child]},
        )
        self.assertEqual(intervals, [(self.GRANULE, self.GRANULE)])

    def test_offset_from_preimage_translates_back_by_delta(self):
        root_page = _page()
        child_page = _page()
        delta = 0x1000
        root = AllocRequest(
            page=root_page,
            addr_type=RV.AddressType.LINEAR,
            size=0x1000,
            addr=AddrSpec(and_mask=0xFFFFFFFFFFFFF000),
            space_key=_SPACE,
            claims=(
                SpanClaim(
                    RV.AddressType.LINEAR,
                    _SPACE,
                    0x1000,
                    ClaimKind.ADDRESS,
                    root_page,
                ),
            ),
        )
        child = AllocRequest(
            page=child_page,
            addr_type=RV.AddressType.LINEAR,
            size=0x1000,
            addr=AddrSpec(relation=OffsetFrom(root_page, delta)),
            space_key=_SPACE,
            claims=(
                SpanClaim(
                    RV.AddressType.LINEAR,
                    _SPACE,
                    0x1000,
                    ClaimKind.RESERVATION,
                    root_page,
                    allow_contained_share=True,
                    granule=self.GRANULE,
                ),
            ),
        )
        strategy = BatchAllocationStrategy()
        root_value = self.GRANULE - delta
        child_value = root_value + delta
        intervals = strategy._root_retire_intervals(
            root,
            root_value,
            {root_page: root_value, child_page: child_value},
            {root_page: root, child_page: child},
            {root_page: [child]},
        )
        # Child claims [GRANULE, 2*GRANULE); translated back by delta.
        self.assertEqual(intervals, [(self.GRANULE - delta, self.GRANULE)])

    def test_invertible_derived_from_retires_high_granule_bits(self):
        root_page = _page()
        child_page = _page()
        # Preserve all bits except force bit 12; granule bits stay invertible.
        root = AllocRequest(
            page=root_page,
            addr_type=RV.AddressType.LINEAR,
            size=0x1000,
            addr=AddrSpec(and_mask=0xFFFFFFFFFFFFF000),
            space_key=_SPACE,
            claims=(
                SpanClaim(
                    RV.AddressType.LINEAR,
                    _SPACE,
                    0x1000,
                    ClaimKind.ADDRESS,
                    root_page,
                ),
            ),
        )
        child = AllocRequest(
            page=child_page,
            addr_type=RV.AddressType.LINEAR,
            size=0x1000,
            addr=AddrSpec(relation=DerivedFrom(root_page, or_mask=0x1000)),
            space_key=_SPACE,
            claims=(
                SpanClaim(
                    RV.AddressType.LINEAR,
                    _SPACE,
                    0x1000,
                    ClaimKind.RESERVATION,
                    root_page,
                    allow_contained_share=True,
                    granule=self.GRANULE,
                ),
            ),
        )
        strategy = BatchAllocationStrategy()
        root_value = self.GRANULE + 0x2000
        child_value = root_value | 0x1000
        intervals = strategy._root_retire_intervals(
            root,
            root_value,
            {root_page: root_value, child_page: child_value},
            {root_page: root, child_page: child},
            {root_page: [child]},
        )
        self.assertEqual(len(intervals), 1)
        start, size = intervals[0]
        self.assertEqual(size, self.GRANULE)
        self.assertEqual(start & ~(self.GRANULE - 1), self.GRANULE)

    def test_noninvertible_derived_from_raises_unsupported_preimage(self):
        root_page = _page()
        child_page = _page()
        root = AllocRequest(
            page=root_page,
            addr_type=RV.AddressType.LINEAR,
            size=0x1000,
            addr=AddrSpec(and_mask=0xFFFFFFFFFFFFF000),
            space_key=_SPACE,
            claims=(
                SpanClaim(
                    RV.AddressType.LINEAR,
                    _SPACE,
                    0x1000,
                    ClaimKind.ADDRESS,
                    root_page,
                ),
            ),
        )
        child = AllocRequest(
            page=child_page,
            addr_type=RV.AddressType.LINEAR,
            size=0x1000,
            addr=AddrSpec(relation=DerivedFrom(root_page, and_mask=0xFFF)),
            space_key=_SPACE,
            claims=(
                SpanClaim(
                    RV.AddressType.LINEAR,
                    _SPACE,
                    0x1000,
                    ClaimKind.RESERVATION,
                    root_page,
                    allow_contained_share=True,
                    granule=self.GRANULE,
                ),
            ),
        )
        strategy = BatchAllocationStrategy()
        with self.assertRaisesRegex(AddrGenError, "unsupported-preimage"):
            strategy._root_retire_intervals(
                root,
                0x12345000,
                {root_page: 0x12345000, child_page: 0x5000},
                {root_page: root, child_page: child},
                {root_page: [child]},
            )

    def test_region_member_rejects_whole_conflicting_granule(self):
        region = MemoryRegion(base=0, size=2 * self.GRANULE, align=0x1000)
        blocker = self._linear_with_granule(addr=AddrSpec(exact=0x1000))
        member = self._linear_with_granule(addr=AddrSpec(region=region))
        started = time.monotonic()
        BatchAllocationStrategy().solve_in_place(
            [blocker, member],
            [region],
            self._addrgen(seed=2),
            RandNum(seed=2),
        )
        self.assertLess(time.monotonic() - started, 5.0)
        self.assertGreaterEqual(member.allocated, self.GRANULE)
        self.assertLess(member.allocated, 2 * self.GRANULE)

    def test_free_draw_keeps_original_page_alignment_mask(self):
        # A free granule owner must still be allowed to land at a non-granule-aligned
        # page address; only the claim expands around it.
        req = self._linear_with_granule(addr=AddrSpec(and_mask=0xFFFFFFFFFFFFF000, or_mask=0x1000))
        BatchAllocationStrategy().solve_in_place([req], [], self._addrgen(seed=3), RandNum(seed=3))
        self.assertEqual(req.allocated & 0x1000, 0x1000)
        self.assertEqual(req.allocated & 0xFFF, 0)


_WINDOW = 0x8020_0000
_MB2 = 0x20_0000
_GB1 = 0x4000_0000


def _window_addrgen(size=_MB2, seed=1, spaces=()):
    """An address generator whose only DRAM is ``[_WINDOW, _WINDOW + size)``."""
    addrgen = AddrGen(RandNum(seed=seed), Memory(dram_ranges=[DramRange(start=_WINDOW, size=size)]))
    for space in spaces:
        addrgen.make_space_pool(space)
    return addrgen


def _variant(align, size=0x1000, claims=(), companions=(), payload=None):
    return PlacementVariant(size=size, addr=AddrSpec(and_mask=~(align - 1)), claims=claims, companions=companions, payload=payload)


def _variant_req(*variants, addr_type=RV.AddressType.PHYSICAL):
    return AllocRequest(page=_page(), addr_type=addr_type, size=0x1000, addr=AddrSpec(), variants=tuple(variants))


def _backing(size):
    return SpanClaim(addr_type=RV.AddressType.PHYSICAL, space=None, size=size, kind=ClaimKind.BACKING)


def _structural(space, size, key):
    return SpanClaim(addr_type=RV.AddressType.LINEAR, space=space, size=size, kind=ClaimKind.STRUCTURAL, share_key=key)


class _CountVariantProbes(BatchAllocationStrategy):
    """Records every candidate checked at a placement of ``_SIZE`` bytes."""

    _SIZE = _MB2

    def __init__(self):
        self.probes = []

    def _bundle_fits(self, bundle, by_page, addrgen, reservations):
        for page, value in bundle.items():
            if by_page[page].size == self._SIZE:
                self.probes.append((page, value))
        return super()._bundle_fits(bundle, by_page, addrgen, reservations)


class TestPlacementVariants(unittest.TestCase):
    _S = Space(paging_mode=RV.RiscvPagingModes.SV39)

    def _window_pin(self):
        """A linear page of ``_S`` pinned in the middle of the 2 MiB window."""
        return AllocRequest(
            page=_page(),
            addr_type=RV.AddressType.LINEAR,
            size=0x1000,
            addr=AddrSpec(exact=_WINDOW + 0x10_0000),
            space_key=self._S,
        )

    def _framelike(self, key):
        """2 MiB then 4 KiB; the 2 MiB variant's structural window is blocked by the pin."""
        return _variant_req(
            _variant(_MB2, size=_MB2, claims=(_backing(_MB2), _structural(self._S, _MB2, key)), payload="2M"),
            _variant(0x1000, claims=(_backing(0x1000), _structural(self._S, 0x1000, key)), payload="4K"),
        )

    def test_preferred_variant_is_chosen_when_it_fits(self):
        req = _variant_req(_variant(_MB2, payload="2M"), _variant(0x1000, payload="4K"))
        result = BatchAllocationStrategy().solve_in_place([req], [], _addrgen(), RandNum(seed=1))
        self.assertIs(result.choices[req.page], req.variants[0])
        self.assertEqual(result.choices[req.page].payload, "2M")
        self.assertEqual(req.allocated % _MB2, 0)

    def test_falls_back_when_the_preferred_variant_cannot_fit(self):
        req = _variant_req(_variant(_GB1, payload="1G"), _variant(0x1000, payload="4K"))
        result = BatchAllocationStrategy().solve_in_place([req], [], _window_addrgen(), RandNum(seed=1))
        self.assertEqual(result.choices[req.page].payload, "4K")
        self.assertTrue(_WINDOW <= req.allocated < _WINDOW + _MB2)

    def test_rejected_2m_candidate_does_not_block_a_4k_variant_inside_its_window(self):
        for seed in range(8):
            pin = self._window_pin()
            frame = self._framelike("frame")
            result = BatchAllocationStrategy().solve_in_place([pin, frame], [], _window_addrgen(seed=seed, spaces=(self._S,)), RandNum(seed=seed))
            self.assertEqual(result.choices[frame.page].payload, "4K")
            self.assertTrue(_WINDOW < frame.allocated < _WINDOW + _MB2)
            self.assertNotEqual(frame.allocated, pin.addr.exact)

    def test_retired_bases_are_not_probed_again(self):
        strategy = _CountVariantProbes()
        pin = self._window_pin()
        frames = [self._framelike(("frame", n)) for n in range(2)]
        result = strategy.solve_in_place([pin, *frames], [], _window_addrgen(spaces=(self._S,)), RandNum(seed=1))
        self.assertEqual([result.choices[frame.page].payload for frame in frames], ["4K", "4K"])
        self.assertEqual([value for _, value in strategy.probes], [_WINDOW])

    def test_non_final_rejections_do_not_spend_the_backtrack_budget(self):
        huge = _structural(self._S, 1 << 58, "wide")
        req = _variant_req(
            _variant(0x1000, claims=(_backing(0x1000), huge), payload="blocked"),
            _variant(0x1000, claims=(_backing(0x1000),), payload="plain"),
        )
        addrgen = _addrgen()
        addrgen.make_space_pool(self._S)
        result = _Budget16Strategy().solve_in_place([req], [], addrgen, RandNum(seed=1), reserved_spans=[(RV.AddressType.LINEAR, 1 << 57, 0x1000)])
        self.assertEqual(result.choices[req.page].payload, "plain")

    def test_rollback_root_rejected_at_finish_lands_on_the_next_variant(self):
        req = _variant_req(_variant(0x4000, payload="16K"), _variant(0x1000, payload="4K"))
        accepted = []

        def finish(resolved):
            if resolved[req.page] % 0x4000 == 0:
                return _rejection((req.page,), "16 KiB-aligned placement rejected")
            accepted.append(resolved[req.page])
            return None

        result = BatchAllocationStrategy().solve_in_place(
            [req],
            [],
            _window_addrgen(size=0x10000),
            RandNum(seed=1),
            rollback_pages={req.page},
            demands=_Demands(finish=finish),
        )
        self.assertEqual(result.choices[req.page].payload, "4K")
        self.assertEqual(accepted, [req.allocated])
        self.assertNotEqual(req.allocated % 0x4000, 0)

    def test_failing_companion_forces_the_next_variant(self):
        blocked = 0x4000_0000
        pin = AllocRequest(
            page=_page(),
            addr_type=RV.AddressType.LINEAR,
            size=0x2000,
            addr=AddrSpec(exact=blocked),
            space_key=self._S,
        )
        stuck = AllocRequest(
            page=_page(),
            addr_type=RV.AddressType.LINEAR,
            size=0x1000,
            addr=AddrSpec(and_mask=0x1000, or_mask=blocked, bits=39, pinned=True),
            space_key=self._S,
        )
        free = AllocRequest(page=_page(), addr_type=RV.AddressType.LINEAR, size=0x1000, addr=AddrSpec(bits=39), space_key=self._S)
        req = _variant_req(_variant(0x1000, companions=(stuck,), payload="stuck"), _variant(0x1000, companions=(free,), payload="free"))
        addrgen = _addrgen()
        addrgen.make_space_pool(self._S)
        result = BatchAllocationStrategy().solve_in_place([pin, req], [], addrgen, RandNum(seed=1))
        self.assertEqual(result.choices[req.page].payload, "free")
        self.assertNotIn(stuck.page, result.addresses)
        self.assertEqual(free.allocated, result.addresses[free.page])
        self.assertTrue(addrgen.linear_overlap(free.allocated, 0x1000, self._S))

    def test_rejected_companion_draw_is_redrawn(self):
        base = 0x4000_0000
        other = Space(paging_mode=RV.RiscvPagingModes.SV39)
        redrawn = False
        for seed in range(8):
            # The pin covers three of the companion's four bases through its claim in ``other``.
            pin = AllocRequest(page=_page(), addr_type=RV.AddressType.LINEAR, size=0x3000, addr=AddrSpec(exact=base), space_key=other)
            companion = AllocRequest(
                page=_page(),
                addr_type=RV.AddressType.LINEAR,
                size=0x1000,
                addr=AddrSpec(and_mask=0x3000, or_mask=base, bits=39, pinned=True),
                space_key=self._S,
                claims=(_structural(other, 0x1000, None),),
            )
            req = _variant_req(_variant(0x1000, companions=(companion,), payload="only"))
            addrgen = _addrgen(seed)
            addrgen.make_space_pool(self._S)
            addrgen.make_space_pool(other)
            strategy = _CountDraws()
            result = strategy.solve_in_place([pin, req], [], addrgen, RandNum(seed=seed))
            self.assertEqual(result.choices[req.page].payload, "only")
            self.assertEqual(result.addresses[companion.page], base + 0x3000)
            redrawn |= strategy.draws[companion.page] > 1
        self.assertTrue(redrawn)

    def test_only_the_chosen_variants_claims_are_committed(self):
        coverage = SpanClaim(addr_type=RV.AddressType.LINEAR, space=self._S, size=0x1000, kind=ClaimKind.COVERAGE)
        for memory, payload in ((_addrgen, "plain"), (_window_addrgen, "covered")):
            req = _variant_req(
                _variant(_GB1, claims=(_backing(0x1000),), payload="plain"),
                _variant(0x1000, claims=(_backing(0x1000), coverage), payload="covered"),
            )
            addrgen = memory()
            addrgen.make_space_pool(self._S)
            result = BatchAllocationStrategy().solve_in_place([req], [], addrgen, RandNum(seed=1))
            self.assertEqual(result.choices[req.page].payload, payload)
            self.assertTrue(addrgen.physical_overlap(req.allocated, 0x1000))
            self.assertEqual(addrgen.linear_overlap(req.allocated, 0x1000, self._S), payload == "covered")

    def test_variant_requests_must_be_free_roots(self):
        plain = _variant(0x1000)
        pinned = AllocRequest(page=_page(), addr_type=RV.AddressType.PHYSICAL, size=0x1000, addr=AddrSpec(exact=_WINDOW), variants=(plain,))
        anchor = _phys_req()
        related_variant = _variant_req(PlacementVariant(size=0x1000, addr=AddrSpec(relation=SameAs(anchor.page))))
        target = _variant_req(plain)
        dependent = _req(_page(), RV.AddressType.PHYSICAL, addr=AddrSpec(relation=OffsetFrom(target.page, 0x1000)))
        exact_companion = _variant_req(_variant(0x1000, companions=(_phys_req(addr=AddrSpec(exact=_WINDOW)),)))
        for requests in ([pinned], [anchor, related_variant], [target, dependent], [exact_companion]):
            with self.subTest(requests=len(requests)), self.assertRaises(ValueError):
                BatchAllocationStrategy().solve_in_place(requests, [], _addrgen(), RandNum(seed=1))


class TestSolveInPlaceCommit(unittest.TestCase):
    """``solve_in_place`` leaves the caller's addrgen holding exactly the winning branch."""

    def _solve(self, seed):
        variant = _variant_req(_variant(_MB2, payload="2M"), _variant(0x1000, payload="4K"))
        root = _phys_req()
        plain = _phys_req()
        rejected = []

        def finish(resolved):
            if not rejected:
                rejected.append(resolved[root.page])
                return _rejection((root.page,), "first assignment rejected")
            return None

        requests = [variant, root, plain]
        addrgen = _addrgen(seed)
        strategy = BatchAllocationStrategy()
        result = strategy.solve_in_place(requests, [], addrgen, addrgen.rng, rollback_pages={root.page}, demands=_Demands(finish=finish))
        return strategy, requests, result, addrgen, rejected[0]

    def test_caller_holds_every_placed_span_and_no_abandoned_one(self):
        for seed in range(4):
            _, requests, result, addrgen, abandoned = self._solve(seed)
            intervals = addrgen.allocated_physical_intervals()

            def covered(start, size):
                return any(lo <= start and start + size <= hi for lo, hi in intervals)

            for req in requests:
                size = result.choices[req.page].size if req.page in result.choices else req.size
                self.assertTrue(covered(result.addresses[req.page], size))
            if abandoned != result.addresses[requests[1].page]:
                self.assertFalse(any(lo <= abandoned < hi for lo, hi in intervals))
            for _ in range(16):
                drawn = addrgen.generate_address(AddressConstraint(type=RV.AddressType.PHYSICAL, size=0x1000))
                self.assertFalse(any(result.addresses[req.page] <= drawn < result.addresses[req.page] + req.size for req in requests))

    @staticmethod
    def _replay(strategy, requests, result, addrgen):
        """Reserve only ``result``'s winning spans on ``addrgen``."""
        chosen = {page: next(req for req in requests if req.page is page).variants.index(variant) for page, variant in result.choices.items()}
        for addr_type, start, size, space_key in strategy._winning_spans(requests, [], result, chosen):
            addrgen.reserve_memory(addr_type, start, size, space_key=space_key)

    def assertMatchesReplay(self, addrgen, replayed):
        self.assertEqual(addrgen.allocated_physical_intervals(), replayed.allocated_physical_intervals())
        self.assertEqual(addrgen.allocated_linear_intervals(), replayed.allocated_linear_intervals())

    def test_matches_a_replay_of_the_answer(self):
        for seed in range(4):
            strategy, requests, result, addrgen, _ = self._solve(seed)
            replayed = _addrgen(seed)
            self._replay(strategy, requests, result, replayed)
            self.assertMatchesReplay(addrgen, replayed)

    def test_rejected_greedy_candidates_are_released(self):
        space, other = (Space(paging_mode=RV.RiscvPagingModes.SV39) for _ in range(2))
        retired = 0
        for seed in range(6):
            # A pin in ``other`` over most of the window rejects most physical draws whose
            # claim lands there, and the framelike 2 MiB variant never fits beside it.
            pin = AllocRequest(page=_page(), addr_type=RV.AddressType.LINEAR, size=0x1C_0000, addr=AddrSpec(exact=_WINDOW), space_key=other)
            plain = AllocRequest(page=_page(), addr_type=RV.AddressType.PHYSICAL, size=0x1000, addr=AddrSpec(), claims=(_backing(0x1000), _structural(other, 0x1000, None)))
            frame = _variant_req(
                _variant(_MB2, size=_MB2, claims=(_backing(_MB2), _structural(other, _MB2, "frame")), payload="2M"),
                _variant(0x1000, claims=(_backing(0x1000), _structural(other, 0x1000, "frame")), payload="4K"),
            )
            for requests in ([pin, plain], [pin, plain, frame]):
                with self.subTest(seed=seed, forked=frame in requests):
                    addrgen = _window_addrgen(seed=seed, spaces=(space, other))
                    strategy = _CountDraws()
                    result = strategy.solve_in_place(requests, [], addrgen, addrgen.rng)
                    retired += strategy.draws[plain.page] - 1
                    replayed = _window_addrgen(seed=seed, spaces=(space, other))
                    self._replay(strategy, requests, result, replayed)
                    self.assertMatchesReplay(addrgen, replayed)
        self.assertGreater(retired, 0)


class _Translated(Exception):
    pass


class _CountDraws(BatchAllocationStrategy):
    """Counts the candidates checked per page."""

    def __init__(self):
        self.draws = {}

    def _bundle_fits(self, bundle, by_page, addrgen, reservations):
        for page in bundle:
            self.draws[page] = self.draws.get(page, 0) + 1
        return super()._bundle_fits(bundle, by_page, addrgen, reservations)


class _LeadingDraws(_CountDraws):
    """Orders ``leading`` pages ahead of the MRV key, forcing an early choice a later request conflicts with."""

    def __init__(self, *leading):
        super().__init__()
        self.leading = set(leading)

    def _variable_key(self, req, children):
        return (0 if req.page in self.leading else 1, *super()._variable_key(req, children))


def _two_windows(seed=1, spaces=()):
    """DRAM at the 1 GiB bases 0x8000_0000 and 0x1_0000_0000, 2 MiB each."""
    addrgen = AddrGen(RandNum(seed=seed), Memory(dram_ranges=[DramRange(start=0x8000_0000, size=_MB2), DramRange(start=0x1_0000_0000, size=_MB2)]))
    for space in spaces:
        addrgen.make_space_pool(space)
    return addrgen


class TestConflictDirectedSearch(unittest.TestCase):
    _S = Space(paging_mode=RV.RiscvPagingModes.SV39)

    def _free_linear(self, seq):
        """A rollback root in ``_S`` that no physical placement can conflict with.

        Its 39-bit domain orders it after the 32-bit physical roots of these tests."""
        return AllocRequest(page=_page(), addr_type=RV.AddressType.LINEAR, size=0x1000, addr=AddrSpec(bits=39), space_key=self._S, seq=seq)

    def test_backjump_skips_levels_the_conflict_does_not_blame(self):
        jumped = False
        for seed in range(12):
            first = AllocRequest(page=_page(), addr_type=RV.AddressType.PHYSICAL, size=0x1000, addr=AddrSpec(bits=32), seq=0)
            middle = self._free_linear(1)
            # Only the 8 KiB-aligned base fits, so ``first`` holding it is the whole cause.
            last = AllocRequest(page=_page(), addr_type=RV.AddressType.PHYSICAL, size=0x1000, addr=AddrSpec(and_mask=~0x1FFF), seq=2)
            strategy = _CountDraws()
            strategy.solve_in_place(
                [first, middle, last],
                [],
                _window_addrgen(size=0x2000, seed=seed, spaces=(self._S,)),
                RandNum(seed=seed),
                rollback_pages={first.page, middle.page},
            )
            self.assertEqual((first.allocated, last.allocated), (_WINDOW + 0x1000, _WINDOW))
            self.assertEqual(strategy.draws[middle.page], strategy.draws[first.page])
            jumped |= strategy.draws[first.page] > 1
        self.assertTrue(jumped)

    def test_exhausted_level_jumps_to_the_deepest_level_of_the_merged_conflict(self):
        jumped = False
        for seed in range(16):
            first = AllocRequest(page=_page(), addr_type=RV.AddressType.PHYSICAL, size=0x1000, addr=AddrSpec(bits=32), seq=0)
            middle = self._free_linear(1)
            odd = AllocRequest(page=_page(), addr_type=RV.AddressType.PHYSICAL, size=0x1000, addr=AddrSpec(and_mask=0x2000, or_mask=_WINDOW + 0x1000, pinned=True), seq=2)
            pair = AllocRequest(page=_page(), addr_type=RV.AddressType.PHYSICAL, size=0x2000, addr=AddrSpec(and_mask=~0x1FFF), seq=3)
            strategy = _LeadingDraws(first.page, middle.page)
            strategy.solve_in_place(
                [first, middle, odd, pair],
                [],
                _window_addrgen(size=0x4000, seed=seed, spaces=(self._S,)),
                RandNum(seed=seed),
                rollback_pages={first.page, middle.page, odd.page},
            )
            spans = [(req.allocated, req.allocated + req.size) for req in (first, odd, pair)]
            self.assertFalse(_spans_overlap(spans))
            self.assertEqual(strategy.draws[middle.page], strategy.draws[first.page])
            jumped |= strategy.draws[first.page] > 1
        self.assertTrue(jumped)

    def test_unknown_cause_steps_back_one_level(self):
        first = self._free_linear(0)
        second = self._free_linear(1)
        seen = []

        def finish(resolved):
            seen.append((resolved[first.page], resolved[second.page]))
            # An owner the trail cannot account for names no cause.
            return _rejection((object(),), "no named mapping") if len(seen) == 1 else None

        addrgen = _addrgen()
        addrgen.make_space_pool(self._S)
        BatchAllocationStrategy().solve_in_place([first, second], [], addrgen, RandNum(seed=1), rollback_pages={first.page, second.page}, demands=_Demands(finish=finish))
        (first_a, second_a), (first_b, second_b) = seen
        self.assertEqual(first_a, first_b)
        self.assertNotEqual(second_a, second_b)

    def _windowed(self, *window_sizes, seq=0):
        """A frame-like request with one variant per window size, most preferred first."""
        variants = tuple(_variant(_GB1 if size == _GB1 else 0x1000, claims=(_backing(0x1000), _structural(self._S, size, None)), payload=size) for size in window_sizes)
        return AllocRequest(page=_page(), addr_type=RV.AddressType.PHYSICAL, size=0x1000, addr=AddrSpec(), variants=variants, seq=seq)

    def _blocked(self, seq, low):
        """A single-geometry request inside one of ``_two_windows``' DRAM ranges."""
        addr = AddrSpec(and_mask=~0xFFFF, bits=32) if low else AddrSpec(and_mask=~0xFFFF, or_mask=1 << 32)
        claims = (_backing(0x1000), _structural(self._S, 0x1000, None))
        return AllocRequest(page=_page(), addr_type=RV.AddressType.PHYSICAL, size=0x1000, addr=addr, claims=claims, seq=seq)

    def test_learned_floor_restarts_from_a_checkpoint(self):
        frame = self._windowed(_GB1, 0x1000)
        low, high = self._blocked(1, True), self._blocked(2, False)
        strategy = _CountDraws()
        result = strategy.solve_in_place([frame, low, high], [], _two_windows(spaces=(self._S,)), RandNum(seed=1))
        self.assertEqual(result.choices[frame.page].payload, 0x1000)
        self.assertEqual(strategy.stats.restarts, 1)

    def test_floors_persist_across_restarts(self):
        frames = [self._windowed(_GB1, 0x1000, seq=n) for n in range(2)]
        low, high = self._blocked(2, True), self._blocked(3, False)
        strategy = _CountDraws()
        result = strategy.solve_in_place([*frames, low, high], [], _two_windows(spaces=(self._S,)), RandNum(seed=1))
        self.assertEqual([result.choices[frame.page].payload for frame in frames], [0x1000, 0x1000])
        self.assertEqual(strategy.stats.restarts, 2)

    def test_impossible_layout_ends_with_the_all_final_attempt(self):
        class _OneRestart(_CountDraws):
            _RESTART_CAP = 1

        frame = self._windowed(_GB1, _GB1, _GB1)
        # Payloads identify variants; three distinct ones fail alike.
        frame = dataclasses.replace(frame, variants=tuple(dataclasses.replace(variant, payload=index) for index, variant in enumerate(frame.variants)))
        low, high = self._blocked(1, True), self._blocked(2, False)
        strategy = _OneRestart()
        with self.assertRaisesRegex(AllocationConflict, "unsatisfiable allocation constraints") as raised:
            strategy.solve_in_place([frame, low, high], [], _two_windows(spaces=(self._S,)), RandNum(seed=1))
        self.assertEqual(raised.exception.kind, FailureKind.UNSATISFIABLE)
        self.assertEqual(strategy.stats.restarts, 2)

    def test_last_resort_attempt_starts_at_the_fallback_variant(self):
        class _NoRestart(_CountDraws):
            _RESTART_CAP = 0

        # Only the middle 4 KiB variant fits beside both blocked requests.
        frame = dataclasses.replace(self._windowed(_GB1, 0x1000, _GB1), fallback_variant=1)
        low, high = self._blocked(1, True), self._blocked(2, False)
        strategy = _NoRestart()
        result = strategy.solve_in_place([frame, low, high], [], _two_windows(spaces=(self._S,)), RandNum(seed=1))
        self.assertEqual(result.choices[frame.page].payload, 0x1000)
        self.assertEqual(strategy.stats.restarts, 1)
        # Without a fallback the last resort is the final, blocking variant.
        final = self._windowed(_GB1, 0x1000, _GB1)
        with self.assertRaises(AllocationConflict):
            _NoRestart().solve_in_place([final, self._blocked(1, True), self._blocked(2, False)], [], _two_windows(spaces=(self._S,)), RandNum(seed=1))

    def test_frame_conflict_backjumps_into_the_page_that_created_it(self):
        jumped = False
        for seed in range(12):
            first = AllocRequest(page=_page(), addr_type=RV.AddressType.PHYSICAL, size=0x1000, addr=AddrSpec(bits=32), seq=0)
            middle = self._free_linear(1)
            # Only the window's 8 KiB-aligned base fits the frame ``middle`` demands.
            frame = _variant_req(_variant(0x2000))
            strategy = _CountDraws()
            strategy.solve_in_place(
                [first, middle],
                [],
                _window_addrgen(size=0x2000, seed=seed, spaces=(self._S,)),
                RandNum(seed=seed),
                rollback_pages={first.page, middle.page},
                demands=_Demands(creates={middle.page: [("frame", frame)]}),
            )
            self.assertEqual((first.allocated, frame.allocated), (_WINDOW + 0x1000, _WINDOW))
            self.assertEqual(strategy.draws[middle.page], strategy.draws[first.page])
            jumped |= strategy.draws[first.page] > 1
        self.assertTrue(jumped)

    def test_unsatisfiable_failure_names_the_conflicting_pins(self):
        pins = [_phys_req(addr=AddrSpec(exact=_WINDOW + offset)) for offset in (0, 0x1000)]
        free = _phys_req()
        with self.assertRaises(AllocationConflict) as raised:
            BatchAllocationStrategy().solve_in_place([*pins, free], [], _window_addrgen(size=0x2000), RandNum(seed=1))
        error = raised.exception
        error.add_labels({pins[0].page: "pin_low", pins[1].page: "pin_high", free.page: "free_page"})
        text = str(error)
        self.assertTrue(text.startswith("unsatisfiable allocation constraints"))
        for label in ("pin_low", "pin_high", "free_page"):
            self.assertIn(label, text)


class _Demands:
    """A demand source for the search tests: placing a trigger page creates or retracts
    decisions, and hooks can reject placements, materializations and the finish.

    ``creates`` maps a page to ``(key, request)`` pairs it demands; ``retracts`` maps a
    page to the keys it retracts. Live keys are journaled like the frame planner's state.
    """

    def __init__(self, creates=None, retracts=None, place=None, materialize=None, finish=None, waits=None):
        self.creates = creates or {}
        self.retracts = retracts or {}
        self.place_hook = place
        self.materialize_hook = materialize
        self.finish_hook = finish
        self.waits_hook = waits
        self.journal = Journal()
        self.live = {}
        self.placed = {}
        self.events = []

    def mark(self):
        return self.journal.mark()

    def undo(self, mark):
        self.journal.undo(mark)

    def release(self, mark):
        self.journal.release(mark)

    def _expand(self, pages):
        demands, retracted = [], []
        for page in pages:
            for key in self.retracts.get(page, ()):
                if key in self.live:
                    self.journal.delete(self.live, key)
                    retracted.append(key)
            for key, request in self.creates.get(page, ()):
                if key not in self.live:
                    demand = Demand(key, request, causes=(page,))
                    self.journal.set(self.live, key, demand)
                    demands.append(demand)
        return Expansion(tuple(demands), tuple(retracted))

    def begin(self, resolved):
        return self._expand(list(resolved))

    def place(self, bundle, variant, resolved):
        if self.place_hook is not None:
            rejection = self.place_hook(bundle, resolved)
            if rejection is not None:
                return Expansion(rejection=rejection)
        for page, value in bundle.items():
            self.journal.set(self.placed, page, value)
        self.events.append(("place", tuple(bundle)))
        return self._expand(bundle)

    def fresh_windows(self, key, page):
        # A trigger creates its demands wherever it is placed.
        return [(0, 1 << 64)] if page in self.creates else []

    def waits_for(self, demand, resolved):
        return None if self.waits_hook is None else self.waits_hook(demand, resolved)

    def materialize(self, demand, resolved, rng):
        self.events.append(("materialize", demand.key))
        if self.materialize_hook is not None:
            return self.materialize_hook(demand, resolved)
        return demand.request

    def finish(self, resolved):
        return None if self.finish_hook is None else self.finish_hook(resolved)

    def explain_failure(self, request, error):
        return _Translated(str(error)) if any(request.page is demand.request.page for demand in self.live.values()) else error


class _NodeFrames(_Demands):
    """A page that needs a frame in each 2 MiB window it lands in, like a VS page needs
    its level-0 table; ``framed`` windows already have one. A pinned table that is full
    refuses every new frame, blaming ``holder``, a frame already in it."""

    def __init__(self, page, framed, holder):
        super().__init__(materialize=lambda demand, resolved: _rejection((holder,), "aliased g-stage leaf frame is over-packed"))
        self.page, self.framed = page, framed

    def place(self, bundle, variant, resolved):
        value = bundle.get(self.page)
        if value is not None:
            fresh = value >> 21 not in self.framed
            self.creates = {self.page: [(("frame", value >> 21), _phys_req())]} if fresh else {}
        return super().place(bundle, variant, resolved)

    def fresh_windows(self, key, page):
        framed = sorted(self.framed)
        edges = [0, *(edge for window in framed for edge in (window << 21, (window + 1) << 21)), 1 << 39]
        return [(start, end) for start, end in zip(edges[::2], edges[1::2]) if start < end]


def _rejection(owners=(), outcome="rejected for the test", **kwargs):
    error = AllocationConflict(outcome, kind=FailureKind.UNSATISFIABLE, summary=outcome, reason=outcome, hints=("none",))
    return Rejection(tuple(owners), outcome, error, **kwargs)


class TestDemandSource(unittest.TestCase):
    """Decisions created by placements are searched with the pages that created them."""

    def test_a_demand_is_placed_before_a_later_root(self):
        trigger = _phys_req(addr=AddrSpec(exact=_WINDOW))
        later = AllocRequest(page=_page(), addr_type=RV.AddressType.PHYSICAL, size=0x1000, addr=AddrSpec(), seq=5)
        frame = _variant_req(_variant(0x10000, payload="64K"), _variant(0x1000, payload="4K"))
        demands = _Demands(creates={trigger.page: [("frame", frame)]})
        result = BatchAllocationStrategy().solve_in_place([trigger, later], [], _window_addrgen(), RandNum(seed=1), demands=demands)
        placed = [pages for kind, pages in demands.events if kind == "place"]
        self.assertEqual(placed, [(frame.page,), (later.page,)])
        self.assertEqual(result.choices[frame.page].payload, "64K")
        self.assertEqual(frame.allocated % 0x10000, 0)
        self.assertFalse(_spans_overlap([(req.allocated, req.allocated + 0x1000) for req in (trigger, later, frame)]))

    def test_demands_of_demands_and_retractions(self):
        trigger = _phys_req(addr=AddrSpec(exact=_WINDOW))
        first, second, dropped = _phys_req(), _phys_req(), _phys_req()
        demands = _Demands(
            creates={trigger.page: [("first", first), ("dropped", dropped)], first.page: [("second", second)]},
            retracts={first.page: ["dropped"]},
        )
        result = BatchAllocationStrategy().solve_in_place([trigger], [], _window_addrgen(), RandNum(seed=1), demands=demands)
        self.assertEqual(set(result.addresses), {trigger.page, first.page, second.page})
        self.assertIsNone(dropped.allocated)

    def test_a_retracted_placed_decision_holds_its_span_until_the_answer(self):
        trigger = _phys_req(addr=AddrSpec(exact=_WINDOW))
        held = _variant_req(_variant(0x10000))
        late = AllocRequest(page=_page(), addr_type=RV.AddressType.PHYSICAL, size=0x1000, addr=AddrSpec(), seq=9)
        demands = _Demands(creates={trigger.page: [("held", held)]}, retracts={late.page: ["held"]})
        addrgen = _window_addrgen(size=0x40000)
        result = BatchAllocationStrategy().solve_in_place([trigger, late], [], addrgen, RandNum(seed=1), demands=demands)
        held_at = result.addresses[held.page]
        self.assertNotEqual(late.allocated, held_at)
        # The answer keeps the live spans only.
        self.assertFalse(addrgen.physical_overlap(held_at, 0x1000))
        self.assertTrue(addrgen.physical_overlap(late.allocated, 0x1000))

    def test_a_demand_waits_for_the_page_its_source_names_when_reached(self):
        trigger = _phys_req(addr=AddrSpec(exact=_WINDOW))
        late = AllocRequest(page=_page(), addr_type=RV.AddressType.PHYSICAL, size=0x1000, addr=AddrSpec(), seq=9)
        frame = _phys_req()
        asked = []

        def waits(demand, resolved):
            asked.append(late.page in resolved)
            return None if late.page in resolved else late.page

        demands = _Demands(creates={trigger.page: [("frame", frame)]}, waits=waits)
        BatchAllocationStrategy().solve_in_place([trigger, late], [], _window_addrgen(), RandNum(seed=1), demands=demands)
        placed = [pages for kind, pages in demands.events if kind == "place"]
        self.assertEqual(placed, [(late.page,), (frame.page,)])
        self.assertEqual(asked, [False, True])

    def test_a_rejected_placement_is_redrawn(self):
        page = _phys_req()
        rejected = []

        def place(bundle, resolved):
            if page.page in bundle and not rejected:
                rejected.append(bundle[page.page])
                return _rejection()
            return None

        result = BatchAllocationStrategy().solve_in_place([page], [], _window_addrgen(), RandNum(seed=1), demands=_Demands(place=place))
        self.assertEqual(len(rejected), 1)
        self.assertNotEqual(result.addresses[page.page], rejected[0])

    def test_a_placement_another_candidate_cannot_fix_blames_its_owners(self):
        for seed in range(6):
            with self.subTest(seed=seed):
                first = AllocRequest(page=_page(), addr_type=RV.AddressType.PHYSICAL, size=0x1000, addr=AddrSpec(), seq=0)
                second = AllocRequest(page=_page(), addr_type=RV.AddressType.PHYSICAL, size=0x1000, addr=AddrSpec(), seq=1)
                seen = []

                def place(bundle, resolved):
                    if second.page in bundle:
                        seen.append(resolved[first.page])
                        if len(seen) == 1:
                            return _rejection((first.page,), redraw=False)
                    return None

                result = BatchAllocationStrategy().solve_in_place([first, second], [], _window_addrgen(seed=seed), RandNum(seed=seed), rollback_pages={first.page}, demands=_Demands(place=place))
                self.assertEqual(len(seen), 2)
                self.assertNotEqual(seen[0], seen[1])
                self.assertEqual(result.addresses[first.page], seen[1])

    def test_a_fatal_rejection_raises_its_error(self):
        page = _phys_req()
        rejection = _rejection(fatal=True)
        with self.assertRaises(AllocationConflict) as raised:
            BatchAllocationStrategy().solve_in_place([page], [], _window_addrgen(), RandNum(seed=1), demands=_Demands(place=lambda bundle, resolved: rejection))
        self.assertIs(raised.exception, rejection.error)

    def test_finish_rejection_backjumps_into_its_owners(self):
        first = AllocRequest(page=_page(), addr_type=RV.AddressType.PHYSICAL, size=0x1000, addr=AddrSpec(), seq=0)
        middle = AllocRequest(page=_page(), addr_type=RV.AddressType.PHYSICAL, size=0x1000, addr=AddrSpec(), seq=1)
        finishes = []

        def finish(resolved):
            finishes.append((resolved[first.page], resolved[middle.page]))
            return _rejection((first.page,)) if len(finishes) == 1 else None

        strategy = _CountDraws()
        strategy.solve_in_place([first, middle], [], _window_addrgen(), RandNum(seed=1), rollback_pages={first.page, middle.page}, demands=_Demands(finish=finish))
        (first_a, _), (first_b, _) = finishes
        self.assertNotEqual(first_a, first_b)
        # The middle decision was not blamed, so it was never redrawn for the first one's sake.
        self.assertEqual(strategy.draws[middle.page], strategy.draws[first.page])

    def test_unrevisable_finish_rejection_reports_its_error(self):
        page = _phys_req(addr=AddrSpec(exact=_WINDOW))
        rejection = _rejection((page.page,))
        with self.assertRaises(AllocationConflict) as raised:
            BatchAllocationStrategy().solve_in_place([page], [], _window_addrgen(), RandNum(seed=1), demands=_Demands(finish=lambda resolved: rejection))
        self.assertIs(raised.exception, rejection.error)

    def test_materialize_rejection_blames_its_owners(self):
        trigger = _phys_req()
        frame = _phys_req()
        materialized = []

        def materialize(demand, resolved):
            materialized.append(resolved[trigger.page])
            return _rejection((trigger.page,)) if len(materialized) == 1 else demand.request

        demands = _Demands(creates={trigger.page: [("frame", frame)]}, materialize=materialize)
        result = BatchAllocationStrategy().solve_in_place([trigger], [], _window_addrgen(), RandNum(seed=1), rollback_pages={trigger.page}, demands=demands)
        self.assertEqual(len(materialized), 2)
        self.assertNotEqual(materialized[0], materialized[1])
        self.assertIn(frame.page, result.addresses)

    def test_a_failed_branch_leaves_no_demand_state(self):
        for seed in range(6):
            with self.subTest(seed=seed):
                trigger = AllocRequest(page=_page(), addr_type=RV.AddressType.PHYSICAL, size=0x1000, addr=AddrSpec(), seq=0)
                frame = _phys_req()
                finishes = []

                def finish(resolved):
                    finishes.append(resolved[trigger.page])
                    return _rejection((trigger.page,)) if len(finishes) == 1 else None

                demands = _Demands(creates={trigger.page: [(("frame", n), frame) for n in range(1)]}, finish=finish)
                addrgen = _window_addrgen(seed=seed)
                strategy = BatchAllocationStrategy()
                result = strategy.solve_in_place([trigger], [], addrgen, RandNum(seed=seed), rollback_pages={trigger.page}, demands=demands)
                self.assertEqual(demands.placed, {page: result.addresses[page] for page in demands.placed})
                self.assertEqual(set(demands.placed), {trigger.page, frame.page})
                self.assertEqual(set(demands.live), {("frame", 0)})
                replayed = _window_addrgen(seed=seed)
                for addr_type, start, size, space_key in strategy._winning_spans([trigger, frame], [], result, {}):
                    replayed.reserve_memory(addr_type, start, size, space_key=space_key)
                self.assertEqual(addrgen.allocated_physical_intervals(), replayed.allocated_physical_intervals())

    def test_failing_demand_is_explained_by_its_source(self):
        trigger = _phys_req(addr=AddrSpec(exact=_WINDOW))
        frame = _variant_req(_variant(_GB1))
        with self.assertRaises(_Translated):
            BatchAllocationStrategy().solve_in_place([trigger], [], _window_addrgen(), RandNum(seed=1), demands=_Demands(creates={trigger.page: [("frame", frame)]}))

    def _two_windows_frames(self, count):
        """``count`` frame-like demands preferring 1 GiB windows, beside two blocked requests."""
        trigger = AllocRequest(page=_page(), addr_type=RV.AddressType.LINEAR, size=0x1000, addr=AddrSpec(exact=0x1000), space_key=TestConflictDirectedSearch._S)
        frames = [TestConflictDirectedSearch._windowed(TestConflictDirectedSearch(), _GB1, 0x1000, seq=n) for n in range(count)]
        low, high = TestConflictDirectedSearch._blocked(TestConflictDirectedSearch(), 10, True), TestConflictDirectedSearch._blocked(TestConflictDirectedSearch(), 11, False)
        demands = _Demands(creates={trigger.page: [(("frame", n), frame) for n, frame in enumerate(frames)]})
        return [trigger, low, high], frames, demands

    def test_blamed_soft_decisions_restart_from_a_checkpoint(self):
        requests, frames, demands = self._two_windows_frames(2)
        strategy = BatchAllocationStrategy()
        result = strategy.solve_in_place(requests, [], _two_windows(spaces=(TestConflictDirectedSearch._S,)), RandNum(seed=1), demands=demands)
        self.assertEqual([result.choices[frame.page].payload for frame in frames], [0x1000, 0x1000])
        self.assertGreaterEqual(strategy.stats.restarts, 1)
        self.assertEqual(strategy.stats.checkpoints, 1)

    def test_a_learned_floor_names_the_variant_whatever_order_it_is_rebuilt_in(self):
        requests, (frame,), demands = self._two_windows_frames(1)
        preferred, fine = frame.variants
        # Rebuilt after the restart, the frame lists its 4 KiB variant first.
        reordered = dataclasses.replace(frame, size=fine.size, addr=fine.addr, claims=fine.claims, variants=(fine, preferred), fallback_variant=1)
        materialized = []

        def materialize(demand, resolved):
            materialized.append(demand.key)
            return demand.request if len(materialized) == 1 else reordered

        demands.materialize_hook = materialize
        strategy = BatchAllocationStrategy()
        result = strategy.solve_in_place(requests, [], _two_windows(spaces=(TestConflictDirectedSearch._S,)), RandNum(seed=1), demands=demands)
        self.assertEqual(result.choices[frame.page].payload, 0x1000)
        self.assertEqual(strategy.stats.restarts, 1)

    def test_a_frame_failure_moves_the_page_that_created_it_to_a_framed_node(self):
        for seed in range(4):
            with self.subTest(seed=seed):
                holder = AllocRequest(page=_page(), addr_type=RV.AddressType.PHYSICAL, size=0x1000, addr=AddrSpec(bits=32), seq=0)
                page = TestConflictDirectedSearch._free_linear(TestConflictDirectedSearch(), 1)
                demands = _NodeFrames(page.page, framed={0x123}, holder=holder.page)
                strategy = _CountDraws()
                result = strategy.solve_in_place(
                    [holder, page], [], _window_addrgen(seed=seed, spaces=(TestConflictDirectedSearch._S,)), RandNum(seed=seed), rollback_pages={holder.page, page.page}, demands=demands
                )
                self.assertEqual(result.addresses[page.page] >> 21, 0x123)
                # The full table's holder was never the one to move, and no budget burned.
                self.assertEqual(strategy.draws[holder.page], 1)
                self.assertEqual(strategy.draws[page.page], 2)

    def test_same_seed_same_answer(self):
        def solve():
            requests, frames, demands = self._two_windows_frames(2)
            result = BatchAllocationStrategy().solve_in_place(requests, [], _two_windows(spaces=(TestConflictDirectedSearch._S,)), RandNum(seed=3), demands=demands)
            return [result.addresses[req.page] for req in (*requests, *frames)]

        self.assertEqual(solve(), solve())


def _napot(size):
    return MemoryRegion(size=size, align=size)


class TestNeeds(unittest.TestCase):
    """``Page.needs``: the span lies in every needs-region; regions nest across domains."""

    S4KB = RV.RiscvPageSizes.S4KB
    S2MB = RV.RiscvPageSizes.S2MB

    def _solve(self, reqs, seed=1, regions=()):
        result = BatchAllocationStrategy().solve_in_place(list(reqs), list(regions), _addrgen(seed), RandNum(seed=seed))
        return result

    def _needs_req(self, needs, pagesize=RV.RiscvPageSizes.S4KB, span=None, size=None):
        page = Page(space=_SPACE, pagesize=pagesize, needs=needs, span=span)
        return _req(page, RV.AddressType.PHYSICAL, size=size)

    def _window(self, result, region):
        base = result.region_bases[region]
        return base, base + region.size

    def _span(self, result, req):
        start = result.addresses[req.page] + result.span_offsets[req.page]
        return start, start + req.page.span.size

    def assertInside(self, inner, outer):
        self.assertTrue(outer[0] <= inner[0] and inner[1] <= outer[1], f"[0x{inner[0]:x}, 0x{inner[1]:x}) not inside [0x{outer[0]:x}, 0x{outer[1]:x})")

    def _page_window(self, result, req):
        base = result.addresses[req.page]
        return base, base + req.page.footprint

    def test_interior_region_inside_a_4k_page(self):
        for seed in range(10):
            region = _napot(0x40)
            req = self._needs_req({_B: region}, span=Span(size=0x40, align=0x40))
            result = self._solve([req], seed)
            self.assertInside(self._window(result, region), self._page_window(result, req))
            self.assertInside(self._span(result, req), self._window(result, region))

    def test_nested_interiors_in_a_2m_page(self):
        for seed in range(10):
            a, b = _napot(0x1000), _napot(0x40)
            req = self._needs_req({_A: a, _B: b}, pagesize=self.S2MB, span=Span(size=0x20, align=0x10))
            result = self._solve([req], seed)
            self.assertInside(self._window(result, a), self._page_window(result, req))
            self.assertInside(self._window(result, b), self._window(result, a))
            self.assertInside(self._span(result, req), self._window(result, b))

    def test_outer_region_contains_the_page(self):
        for seed in range(10):
            region = _napot(0x10000)
            req = self._needs_req({_B: region}, span=Span(size=0x40))
            result = self._solve([req], seed)
            self.assertInside(self._page_window(result, req), self._window(result, region))
            self.assertEqual(result.region_bases[region] % region.size, 0)

    def test_outer_regions_nest(self):
        for seed in range(10):
            a, b = _napot(0x100000), _napot(0x10000)
            req = self._needs_req({_A: a, _B: b}, span=Span(size=0x40))
            result = self._solve([req], seed)
            self.assertInside(self._window(result, b), self._window(result, a))
            self.assertInside(self._page_window(result, req), self._window(result, b))

    def test_mixed_outer_and_interior(self):
        for seed in range(10):
            a, b = _napot(0x10000), _napot(0x40)
            req = self._needs_req({_A: a, _B: b}, span=Span(size=0x40, align=0x40))
            result = self._solve([req], seed)
            self.assertInside(self._page_window(result, req), self._window(result, a))
            self.assertInside(self._window(result, b), self._page_window(result, req))
            self.assertInside(self._span(result, req), self._window(result, b))

    def test_page_straddles_a_fixed_region(self):
        fixed = MemoryRegion(base=0x801FF000, size=0x2000)
        bases = set()
        for seed in range(10):
            req = self._needs_req({_A: fixed}, pagesize=self.S2MB, span=Span(size=0x40, align=0x40))
            result = self._solve([req], seed)
            page = self._page_window(result, req)
            self.assertInside(self._span(result, req), (fixed.base, fixed.base + fixed.size))
            self.assertFalse(page[0] <= fixed.base and fixed.base + fixed.size <= page[1], "a 2M page cannot contain a region straddling a 2M boundary")
            bases.add(page[0])
        self.assertEqual(bases, {0x80000000, 0x80200000})

    def test_fixed_and_interior_regions(self):
        fixed = MemoryRegion(base=0x80100000, size=0x3000)
        for seed in range(10):
            interior = _napot(0x100)
            req = self._needs_req({_A: fixed, _B: interior}, pagesize=self.S2MB, span=Span(size=0x40, align=0x40))
            result = self._solve([req], seed)
            self.assertInside(self._span(result, req), (fixed.base, fixed.base + fixed.size))
            self.assertInside(self._span(result, req), self._window(result, interior))
            self.assertInside(self._window(result, interior), self._page_window(result, req))

    def test_unrelated_pages_stay_out_of_needs_regions(self):
        for seed in range(5):
            outer, nested, interior = _napot(0x100000), _napot(0x10000), _napot(0x40)
            member = self._needs_req({_A: outer, _B: nested}, span=Span(size=0x40))
            inner = self._needs_req({_C: interior}, span=Span(size=0x40))
            others = [_phys_req() for _ in range(64)]
            result = self._solve([member, inner, *others], seed)
            for req in others:
                page = self._page_window(result, req)
                for region in (outer, nested, interior):
                    lo, hi = self._window(result, region)
                    self.assertFalse(page[0] < hi and lo < page[1], f"seed {seed}: an unrelated page landed in a needs-region")

    def test_same_domain_regions_stay_disjoint(self):
        for seed in range(10):
            shared = _napot(0x100000)
            first, second = _napot(0x10000), _napot(0x10000)
            one = self._needs_req({_A: shared, _B: first}, span=Span(size=0x40))
            two = self._needs_req({_A: shared, _B: second}, span=Span(size=0x40))
            result = self._solve([one, two], seed)
            self.assertFalse(_spans_overlap([self._window(result, first), self._window(result, second)]))
            for req, region in ((one, first), (two, second)):
                self.assertInside(self._window(result, region), self._window(result, shared))
                self.assertInside(self._page_window(result, req), self._window(result, region))

    def test_same_domain_avoids_fixed_regions(self):
        fixed = MemoryRegion(base=0x80000000, size=0x40000000)
        for seed in range(5):
            region = _napot(0x10000)
            req = self._needs_req({_A: region}, span=Span(size=0x40))
            pinned = self._needs_req({_A: fixed}, span=Span(size=0x40))
            result = self._solve([req, pinned], seed)
            lo, hi = self._window(result, region)
            self.assertFalse(lo < fixed.base + fixed.size and fixed.base < hi)

    def test_deterministic(self):
        def run(seed):
            a, b = _napot(0x10000), _napot(0x40)
            req = self._needs_req({_A: a, _B: b}, span=Span(size=0x20, align=0x20))
            result = self._solve([req, _phys_req()], seed)
            return result.addresses[req.page], result.span_offsets[req.page], result.region_bases[a], result.region_bases[b]

        self.assertEqual(run(3), run(3))
        self.assertGreater(len({run(seed) for seed in range(5)}), 1)

    def test_pinned_offset(self):
        b = _napot(0x100)
        req = self._needs_req({_B: b}, pagesize=self.S2MB, span=Span(size=0x40, offset=0x12340))
        result = self._solve([req])
        self.assertEqual(result.span_offsets[req.page], 0x12340)
        self.assertEqual(result.region_bases[b], result.addresses[req.page] + 0x12300)

    def test_span_larger_than_a_region(self):
        req = self._needs_req({_B: _napot(0x40)}, span=Span(size=0x80))
        with self.assertRaisesRegex(ValueError, "smaller than the page's span"):
            self._solve([req])

    def test_empty_intersection(self):
        one = MemoryRegion(base=0x80000000, size=0x1000)
        two = MemoryRegion(base=0x80100000, size=0x1000)
        req = self._needs_req({_A: one, _B: two}, span=Span(size=0x40))
        with self.assertRaisesRegex(AddressSpaceExhausted, "no room"):
            self._solve([req])

    def test_outer_for_one_member_interior_for_another(self):
        region = _napot(0x10000)
        small = self._needs_req({_A: region}, span=Span(size=0x40))
        large = self._needs_req({_A: region}, pagesize=self.S2MB, span=Span(size=0x40))
        with self.assertRaisesRegex(ValueError, "contains one member page and lies inside another"):
            self._solve([small, large])

    def test_one_region_one_domain(self):
        region = _napot(0x10000)
        with self.assertRaisesRegex(ValueError, "two attribute domains"):
            self._solve([self._needs_req({_A: region}), self._needs_req({_B: region})])

    def test_needs_apply_to_physical_pages_only(self):
        req = _req(Page(space=_SPACE, needs={_A: _napot(0x10000)}), RV.AddressType.LINEAR)
        with self.assertRaisesRegex(ValueError, "physical pages only"):
            self._solve([req])

    def test_declaration_validation(self):
        region = _napot(0x1000)
        with self.assertRaisesRegex(TypeError, "only MemoryRegion requirements"):
            Page(space=_SPACE, needs={_A: "uncached"})
        with self.assertRaisesRegex(TypeError, "AttrDomain"):
            Page(space=_SPACE, needs={"pma": region})
        with self.assertRaisesRegex(ValueError, "NAPOT"):
            Page(space=_SPACE, needs={_A: MemoryRegion(size=0x3000)})
        with self.assertRaisesRegex(ValueError, "NAPOT"):
            Page(space=_SPACE, needs={_A: MemoryRegion(size=0x40)})
        for addr in (AddrSpec(exact=0x80000000), AddrSpec(within=(region,)), AddrSpec(region=region), AddrSpec(relation=SameAs(_page()))):
            with self.assertRaisesRegex(ValueError, "cannot be combined"):
                Page(space=_SPACE, addr=addr, needs={_A: region})
        Page(space=_SPACE, needs={_A: MemoryRegion(base=0x80001000, size=0x3000)})


if __name__ == "__main__":
    unittest.main()
