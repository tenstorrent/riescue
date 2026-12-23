# SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC
# SPDX-License-Identifier: Apache-2.0

"""Tests for the page-table frame planner.

The validity oracle builds random small two-stage declaration sets and reads them back
through the emitted tables only: every mapping walks to its destination, every VS frame's
GPA translates to its HPA, no two frames share a backing, and every frame's G-stage
pagesize is legal for every declaration sharing it.
"""

import unittest
from typing import Dict

import riescue.lib.enums as RV
from riescue.lib.rand import RandNum
from riescue.riemap.allocator import BatchAllocationStrategy, ClaimKind, PlacementRequest
from riescue.riemap.builder import PageTableBuilder
from riescue.riemap.demand import Expansion, Rejection
from riescue.riemap.errors import FailureKind, RieMapError
from riescue.riemap.frames import FrameContext, FramePlanner, legal_pagesizes, within_key
from riescue.riemap.memory import Memory
from riescue.riemap.request import AddrSpec, Choice, LEAF, Mapping, MemoryRegion, Page, PTGPage, PTNode, SameAs, Space, Stage
from tests.riemap.root_policy import declare_vs_root_identity

_S4KB, _S2MB, _S1GB = RV.RiscvPageSizes.S4KB, RV.RiscvPageSizes.S2MB, RV.RiscvPageSizes.S1GB
_LEAF_ATTRS = {"v": 1, "r": 1, "w": 1, "x": 1, "a": 1, "d": 1}
# Per-region frame pagesize policies; every pair in one tuple has a common legal size.
_POLICIES = (
    (_S4KB,),
    (Choice(preferred=_S2MB, alternatives=(_S4KB,)), Choice(preferred=_S4KB, alternatives=(_S2MB,))),
    (Choice(preferred=_S1GB, alternatives=(_S2MB, _S4KB)), _S2MB),
    (Choice(preferred=_S2MB, alternatives=(_S4KB, _S1GB)), Choice(preferred=_S1GB, alternatives=(_S2MB,))),
    (Choice(preferred=_S4KB, alternatives=(_S2MB,)), _S4KB),
)


def _memory(size):
    return Memory.from_dict({"dram": {"dram0": {"address": "0x80000000", "size": hex(size), "cacheable": True, "configurable": True}}})


def _allows(declaration, pagesize):
    return declaration.allows(pagesize) if isinstance(declaration, Choice) else declaration == pagesize


class _Case:
    """One random two-stage declaration set and what the oracle checks against it."""

    def __init__(self, seed):
        rng = RandNum(seed=seed)
        self.seed = seed
        size = rng.random_entry_in([0x8000_0000, 0x1_0000_0000, 0x10_0000_0000])
        self.builder = b = PageTableBuilder(rng=RandNum(seed=seed), memory=_memory(size))
        g_mode = rng.random_entry_in([RV.RiscvPagingModes.SV39, RV.RiscvPagingModes.SV48])
        self.g = b.add_space(Space(paging_mode=g_mode, stage=Stage.G))
        self.vs = declare_vs_root_identity(b, RV.RiscvPagingModes.SV39, self.g)
        #: (va page, gpa page, hpa page, {vs level: PTGPage})
        self.chains = []
        regions = rng.random_in_range(1, 4)
        for region in range(regions):
            policy = rng.random_entry_in(list(_POLICIES))
            identity = rng.with_probability_of(70)
            # Sharers of one level-0 table: VAs inside one 2 MiB window.
            window = rng.random_in_range(1, 0x100) << 21
            level1 = PTGPage(identity=True)
            for index in range(rng.random_in_range(1, 4)):
                ptg = PTGPage(pagesize=rng.random_entry_in(list(policy)), identity=identity)
                if rng.with_probability_of(50):
                    va_addr = AddrSpec(exact=window + (rng.random_in_range(0, 0x1FF) << 12))
                else:
                    va_addr = AddrSpec()
                va = Page(space=self.vs, addr=va_addr)
                if any(chain[0].addr.exact is not None and chain[0].addr.exact == va_addr.exact for chain in self.chains):
                    continue
                va = b.add_page(va)
                hpa = b.add_page(Page(space=b.phys))
                gpa = b.add_page(Page(space=self.g, addr=AddrSpec(relation=SameAs(hpa))))
                nodes = {LEAF: PTNode(attrs=_LEAF_ATTRS), 0: PTNode(page=ptg), 1: PTNode(page=level1)}
                b.add_mapping(Mapping(src=va, dst=gpa, pt_nodes=nodes))
                b.add_mapping(Mapping(src=gpa, dst=hpa, pt_nodes={LEAF: PTNode(attrs={**_LEAF_ATTRS, "u": 1})}))
                self.chains.append((va, gpa, hpa, {0: ptg, 1: level1}))


class _Planned:
    """A planner over a hand-built two-stage declaration set.

    Each VS source in ``policies`` gets a page in one shared level-0 table, its GPA and
    its HPA; ``pin`` pins a g-stage leaf frame for the VS frames' identities. ``level0``
    replaces every source's level-0 node, ``nodes`` that of the sources it indexes.
    ``stride`` spaces the sources' VAs; 2 MiB puts each in its own level-0 table.
    """

    def __init__(self, policies, pin=False, level0=None, nodes=None, stride=0x1000):
        self.g = Space(paging_mode=RV.RiscvPagingModes.SV39, stage=Stage.G)
        self.vs = Space(paging_mode=RV.RiscvPagingModes.SV39, stage=Stage.VS)
        self.phys = Space(paging_mode=RV.RiscvPagingModes.DISABLE)
        self.g_frame = Page(space=self.phys) if pin else None
        self.resolved: Dict[Page, int] = {}
        if self.g_frame is not None:
            self.resolved[self.g_frame] = 0x9000_0000
        self.mappings, self.sources = [], []
        level1 = PTGPage(identity=True)
        for index, (pagesize, identity) in enumerate(policies):
            ptg = PTGPage(pt_nodes={0: PTNode(page=self.g_frame)} if pin else {}, pagesize=pagesize, identity=identity)
            node = (nodes or {}).get(index) or level0 or PTNode(page=ptg)
            va, gpa, hpa = Page(space=self.vs), Page(space=self.g), Page(space=self.phys)
            self.mappings += [
                Mapping(src=va, dst=gpa, pt_nodes={LEAF: PTNode(attrs=_LEAF_ATTRS), 0: node, 1: PTNode(page=level1)}),
                Mapping(src=gpa, dst=hpa, pt_nodes={LEAF: PTNode(attrs={**_LEAF_ATTRS, "u": 1})}),
            ]
            self.sources.append((va, gpa, hpa, 0x3000 + index * stride, 0x8004_0000 + index * 0x1000))
        self.planner = FramePlanner(FrameContext.build(self.phys, 56, self.mappings, {self.vs: (self.g,), self.g: (), self.phys: ()}, 1000))

    def pages(self, index):
        """The placed addresses of source ``index``'s three pages."""
        va, gpa, hpa, va_addr, pa_addr = self.sources[index]
        return {va: va_addr, gpa: pa_addr, hpa: pa_addr}

    def begin(self, *indices):
        for index in indices:
            self.resolved.update(self.pages(index))
        return self.planner.begin(self.resolved)

    def offer(self, index):
        """Place source ``index``'s pages as one bundle."""
        bundle = self.pages(index)
        expansion = self.planner.place(bundle, None, self.resolved)
        if expansion.rejection is None:
            self.resolved.update(bundle)
        return expansion

    def demand(self, expansion, space=None, level=1):
        space = space or self.vs
        return next(demand for demand in expansion.demands if demand.key.space is space and demand.key.level == level)

    def place_frame(self, demand, variant_index, value):
        request = self.planner.materialize(demand, self.resolved, RandNum(seed=1))
        variant = request.variants[variant_index]
        bundle = {request.page: value}
        expansion = self.planner.place(bundle, variant, self.resolved)
        self.resolved.update(bundle)
        return request, expansion


def _state(planner):
    """Every journaled table of ``planner``, copied."""
    tables = (
        planner._inserted,
        planner._paths,
        planner._live,
        planner._members,
        planner._ptgs,
        planner._domain,
        planner._narrowers,
        planner._pins,
        planner._identity,
        planner._concrete,
        planner._pinners,
        planner._frames,
        planner._placed,
        planner._requirers,
    )
    topology = planner._topology
    copies = [{key: type(value)(value) if isinstance(value, (list, dict)) else value for key, value in table.items()} if isinstance(table, dict) else set(table) for table in tables]
    copies.append({key: (type(claim), tuple(claim.mappings)) for key, claim in topology.slots.items()})
    copies.append(set(topology.suppressed_mappings))
    copies.append({space: dict(values) for space, values in topology.required_translations.items()})
    return copies


class TestLegalPagesizes(unittest.TestCase):
    def test_legal_pagesizes_lead_with_the_common_winner(self):
        declarations = [
            Choice(preferred=_S4KB, alternatives=(_S2MB, _S1GB)),
            Choice(preferred=_S2MB, alternatives=(_S4KB, _S1GB)),
            Choice(preferred=_S2MB, alternatives=(_S4KB,)),
        ]
        # S2MB wins two preferences; S4KB follows in the first declaration's order; S1GB is not legal for all.
        self.assertEqual(legal_pagesizes(declarations), (_S2MB, _S4KB))
        self.assertEqual(legal_pagesizes([_S4KB, Choice(preferred=_S2MB, alternatives=(_S4KB,))]), (_S4KB,))
        self.assertEqual(legal_pagesizes([]), (_S4KB,))
        with self.assertRaises(ValueError):
            legal_pagesizes([_S4KB, _S2MB])

    def test_legal_pagesizes_step_down_to_finer_geometry(self):
        # After the winner, the rest run largest first whatever the declared order.
        self.assertEqual(legal_pagesizes([Choice(preferred=_S4KB, alternatives=(_S2MB, _S1GB))]), (_S4KB, _S1GB, _S2MB))
        self.assertEqual(legal_pagesizes([Choice(preferred=_S2MB, alternatives=(_S4KB, _S1GB))]), (_S2MB, _S1GB, _S4KB))


class TestWithinKey(unittest.TestCase):
    """What a node declares for its sharers to agree on."""

    _R1 = MemoryRegion(size=0x1000, base=0x9000_0000)
    _R2 = MemoryRegion(size=0x1000, base=0x9000_1000)

    def test_absent_and_empty_agree(self):
        self.assertEqual(within_key(None), within_key(PTNode()))
        self.assertEqual(within_key(None), within_key(PTNode(page=PTGPage())))

    def test_region_order_is_ignored(self):
        self.assertEqual(within_key(PTNode(within=(self._R1, self._R2))), within_key(PTNode(within=(self._R2, self._R1))))
        self.assertNotEqual(within_key(PTNode(within=(self._R1,))), within_key(PTNode(within=(self._R1, self._R2))))

    def test_pinned_frame_declares_its_page_within(self):
        phys = Space(paging_mode=RV.RiscvPagingModes.DISABLE)
        pinned = PTNode(page=Page(space=phys, addr=AddrSpec(within=(self._R1,))))
        self.assertEqual(within_key(pinned), within_key(PTNode(within=(self._R1,))))

    def test_g_levels_sign_by_key(self):
        leaf = within_key(PTNode(page=PTGPage(pt_nodes={LEAF: PTNode(within=(self._R1,))})))
        level0 = within_key(PTNode(page=PTGPage(pt_nodes={0: PTNode(within=(self._R1,))})))
        self.assertNotEqual(leaf, level0)
        self.assertNotEqual(level0, within_key(None))
        both = PTGPage(pt_nodes={LEAF: PTNode(within=(self._R2,)), 1: PTNode(within=(self._R1,))})
        self.assertEqual(within_key(PTNode(page=both)), (frozenset(), ((1, frozenset({self._R1})), (LEAF, frozenset({self._R2})))))


class TestFrameRequests(unittest.TestCase):
    """A frame decision materializes as one variant per legal pagesize."""

    def test_identity_frame_variants_follow_legal_pagesizes(self):
        planned = _Planned([(Choice(preferred=_S2MB, alternatives=(_S4KB,)), True)])
        request = planned.planner.materialize(planned.demand(planned.begin(0)), planned.resolved, RandNum(seed=1))
        self.assertEqual([variant.payload for variant in request.variants], [_S2MB, _S4KB])
        self.assertEqual(request.fallback_variant, 1)
        self.assertEqual((request.addr, request.claims), (request.variants[0].addr, request.variants[0].claims))
        for variant in request.variants:
            self.assertEqual(variant.addr.and_mask, RV.RiscvPageSizes.address_mask(variant.payload))
            self.assertFalse(variant.companions)
            structural = [claim for claim in variant.claims if claim.kind is ClaimKind.STRUCTURAL]
            self.assertEqual({(claim.space, claim.size) for claim in structural}, {(planned.g, RV.RiscvPageSizes.memory(variant.payload))})

    def test_frame_fallback_variant_is_its_smallest_pagesize(self):
        planned = _Planned([(Choice(preferred=_S4KB, alternatives=(_S2MB,)), True)])
        request = planned.planner.materialize(planned.demand(planned.begin(0)), planned.resolved, RandNum(seed=1))
        self.assertEqual([variant.payload for variant in request.variants], [_S4KB, _S2MB])
        self.assertEqual(request.fallback_variant, 0)

    def test_nonidentity_frame_variant_leads_its_linear_input(self):
        planned = _Planned([(Choice(preferred=_S2MB, alternatives=(_S4KB,)), False)])
        request = planned.planner.materialize(planned.demand(planned.begin(0)), planned.resolved, RandNum(seed=1))
        for variant in request.variants:
            self.assertEqual(request.addr_type, RV.AddressType.PHYSICAL)
            self.assertEqual([claim.kind for claim in variant.claims], [ClaimKind.BACKING])
            (linear,) = variant.companions
            self.assertEqual((linear.addr_type, linear.space_key, linear.page.pagesize), (RV.AddressType.LINEAR, planned.g, variant.payload))
            self.assertEqual(linear.size, RV.RiscvPageSizes.memory(variant.payload))

    def _pinned_table(self, planned, occupied):
        table = (planned.g, planned.resolved[planned.g_frame], 0)
        planned.planner._slots[table] = {index: Page(space=planned.phys) for index in occupied}
        return table

    def test_full_pinned_table_drops_the_slotted_variant(self):
        choice = Choice(preferred=_S2MB, alternatives=(_S4KB,))
        planned = _Planned([(choice, True)], pin=True)
        demand = planned.demand(planned.begin(0))
        # One free slot left: the 4 KiB variant takes it; none left: only 2 MiB remains.
        self._pinned_table(planned, range(1, 512))
        slotted = planned.planner.materialize(demand, planned.resolved, RandNum(seed=1))
        self.assertEqual([variant.payload for variant in slotted.variants], [_S2MB, _S4KB])
        self.assertEqual(slotted.variants[1].addr.or_mask, 0)
        self._pinned_table(planned, range(512))
        full = planned.planner.materialize(demand, planned.resolved, RandNum(seed=1))
        self.assertEqual([variant.payload for variant in full.variants], [_S2MB])

    def test_full_pinned_table_with_no_other_pagesize_is_rejected(self):
        planned = _Planned([(_S4KB, True)], pin=True)
        demand = planned.demand(planned.begin(0))
        table = self._pinned_table(planned, range(512))
        rejection = planned.planner.materialize(demand, planned.resolved, RandNum(seed=1))
        self.assertIsInstance(rejection, Rejection)
        self.assertIn("over-packed", rejection.outcome)
        self.assertEqual(set(rejection.owners), set(planned.planner._slots[table].values()))

    def test_a_demand_waits_for_its_pinned_table(self):
        planned = _Planned([(_S4KB, True)], pin=True)
        del planned.resolved[planned.g_frame]
        demand = planned.demand(planned.begin(0))
        self.assertIs(planned.planner.waits_for(demand, planned.resolved), planned.g_frame)

    def _pinning(self, table, pagesize=_S4KB):
        """A VS level-0 node whose frame identity pins ``table`` as its g-stage level-0 table."""
        return PTNode(page=PTGPage(pt_nodes={0: PTNode(page=table)}, pagesize=pagesize, identity=True))

    def test_a_later_sharer_pinning_an_unplaced_table_makes_the_decision_wait(self):
        table = Page(space=Space(paging_mode=RV.RiscvPagingModes.DISABLE))
        planned = _Planned([(_S4KB, True)] * 2, nodes={1: self._pinning(table)})
        demand = planned.demand(planned.begin(0))
        self.assertIsNone(planned.planner.waits_for(demand, planned.resolved))
        self.assertIsNone(planned.offer(1).rejection)
        self.assertIs(planned.planner.waits_for(demand, planned.resolved), table)
        planned.resolved[table] = 0x9000_0000
        self.assertIsNone(planned.planner.waits_for(demand, planned.resolved))
        request = planned.planner.materialize(demand, planned.resolved, RandNum(seed=1))
        self.assertEqual(request.variants[0].addr.or_mask, 0)
        self.assertEqual(planned.planner._builds[request.page].slots[0].table[1], 0x9000_0000)

    def test_pending_sharers_pinning_different_tables_are_refused(self):
        tables = [Page(space=Space(paging_mode=RV.RiscvPagingModes.DISABLE)) for _ in range(2)]
        planned = _Planned([(_S4KB, True)] * 3, nodes={0: PTNode(attrs={"a": 1}), 1: self._pinning(tables[0]), 2: self._pinning(tables[1])})
        planned.begin(0)
        self.assertIsNone(planned.offer(1).rejection)
        rejection = planned.offer(2).rejection
        self.assertIn("pin different g-stage leaf tables", rejection.outcome)
        self.assertEqual(set(rejection.owners), {planned.sources[1][0], planned.sources[2][0]})

    def test_a_pin_clash_leaves_the_pagesizes_it_does_not_touch(self):
        tables = [Page(space=Space(paging_mode=RV.RiscvPagingModes.DISABLE)) for _ in range(2)]
        choice = Choice(preferred=_S4KB, alternatives=(_S2MB,))
        planned = _Planned([(choice, True)] * 2, nodes={index: self._pinning(table, choice) for index, table in enumerate(tables)})
        planned.resolved.update({tables[0]: 0x9000_0000, tables[1]: 0x9000_1000})
        demand = planned.demand(planned.begin(0))
        self.assertIsNone(planned.offer(1).rejection)
        request = planned.planner.materialize(demand, planned.resolved, RandNum(seed=1))
        self.assertEqual([variant.payload for variant in request.variants], [_S2MB])

    def test_a_consumer_pinned_node_makes_no_decision(self):
        frame = Page(space=Space(paging_mode=RV.RiscvPagingModes.SV39, stage=Stage.G))
        planned = _Planned([(_S4KB, True)], level0=PTNode(page=frame))
        expansion = planned.begin(0)
        self.assertEqual([demand.key.level for demand in expansion.demands if demand.key.space is planned.vs], [2])


class TestFrameSharing(unittest.TestCase):
    """A frame's legality is hard for every sharer; its preference is the first sharers'."""

    def _placed_2m(self, *later):
        planned = _Planned([(Choice(preferred=_S2MB, alternatives=(_S4KB,)), True), *later])
        request, _expansion = planned.place_frame(planned.demand(planned.begin(0)), 0, 0x8020_0000)
        self.assertEqual(request.variants[0].payload, _S2MB)
        return planned

    def test_a_sharer_the_placed_pagesize_does_not_allow_is_rejected(self):
        planned = self._placed_2m((_S4KB, True))
        rejection = planned.offer(1).rejection
        assert rejection is not None
        self.assertIn("S2MB frame", rejection.outcome)
        self.assertTrue(rejection.redraw)
        # The frame and the page that created it are blamed; the frame for its variant only.
        self.assertIn(planned.sources[0][0], rejection.owners)
        frame = next(page for key, page in planned.planner._frames.items() if key.space is planned.vs and key.level == 1)
        self.assertEqual(rejection.variant, (frame, _S2MB))

    def test_a_source_the_placed_frame_would_refuse_is_refused_when_placed(self):
        planned = self._placed_2m((_S4KB, True))
        va = planned.sources[1][0]
        rejection = planned.planner.place({va: planned.sources[1][3]}, None, planned.resolved).rejection
        assert rejection is not None
        self.assertIn("S2MB frame", rejection.outcome)
        self.assertTrue(rejection.redraw)
        frame = next(page for key, page in planned.planner._frames.items() if key.space is planned.vs and key.level == 1)
        self.assertEqual(rejection.variant, (frame, _S2MB))

    def test_a_placed_source_makes_its_nodes_decision_wait_for_its_destination(self):
        planned = _Planned([(Choice(preferred=_S2MB, alternatives=(_S4KB,)), True), (_S4KB, True)])
        va, gpa, hpa, va_addr, pa_addr = planned.sources[1]
        planned.resolved[va] = va_addr
        demand = planned.demand(planned.begin(0))
        self.assertIs(planned.planner.waits_for(demand, planned.resolved), gpa)
        planned.resolved[hpa] = pa_addr
        self.assertIsNone(planned.offer(1).rejection)
        self.assertIsNone(planned.planner.waits_for(demand, planned.resolved))
        request = planned.planner.materialize(demand, planned.resolved, RandNum(seed=1))
        assert isinstance(request, PlacementRequest)
        self.assertEqual([variant.payload for variant in request.variants], [_S4KB])

    def test_a_sharer_preferring_another_legal_pagesize_moves_nothing(self):
        planned = self._placed_2m((Choice(preferred=_S4KB, alternatives=(_S2MB,)), True))
        self.assertEqual(planned.offer(1), Expansion())
        plan = planned.planner.plan(planned.resolved, lambda _page, addr: addr)
        self.assertEqual({key.level: size for key, size in plan.pagesizes.items() if key.space is planned.vs}[1], _S2MB)

    def test_a_sharer_pinning_a_table_the_unslotted_frame_is_not_in_is_rejected(self):
        g_frame = Page(space=Space(paging_mode=RV.RiscvPagingModes.DISABLE))
        pinning = PTNode(page=PTGPage(pt_nodes={0: PTNode(page=g_frame)}, pagesize=_S4KB, identity=True))
        planned = _Planned([(_S4KB, True)] * 2, nodes={1: pinning})
        planned.resolved[g_frame] = 0x9000_0000
        request, _expansion = planned.place_frame(planned.demand(planned.begin(0)), 0, 0x8020_0000)
        self.assertIsNone(planned.planner._placed[planned.planner._frame_keys[request.page]].slot)
        rejection = planned.offer(1).rejection
        self.assertIn("does not sit in the g-stage leaf table", rejection.outcome)

    def _vs_source(self, planned, index):
        return planned.sources[index][0]

    def test_no_common_pagesize_blames_the_sharers_that_narrowed_it(self):
        # Source 0 creates the node without declaring its frame; 1 narrows it to 4 KiB.
        planned = _Planned([(_S4KB, True), (_S4KB, True), (_S2MB, True)], nodes={0: PTNode(attrs={"a": 1})})
        planned.begin(0)
        self.assertIsNone(planned.offer(1).rejection)
        rejection = planned.offer(2).rejection
        self.assertIn("no common legal pagesize", rejection.outcome)
        self.assertEqual(set(rejection.owners), {self._vs_source(planned, 1), self._vs_source(planned, 2)})

    def test_identity_disagreement_blames_the_sharer_that_declared_it(self):
        planned = _Planned([(_S4KB, True), (_S4KB, True), (_S4KB, False)], nodes={0: PTNode(attrs={"a": 1})})
        planned.begin(0)
        self.assertIsNone(planned.offer(1).rejection)
        rejection = planned.offer(2).rejection
        self.assertIn("identity", rejection.outcome)
        self.assertEqual(set(rejection.owners), {self._vs_source(planned, 1), self._vs_source(planned, 2)})

    def test_conflicting_pins_blame_the_sharer_that_pinned_first(self):
        frames = [Page(space=Space(paging_mode=RV.RiscvPagingModes.SV39, stage=Stage.G)) for _ in range(2)]
        planned = _Planned([(_S4KB, True)] * 3, nodes={1: PTNode(page=frames[0]), 2: PTNode(page=frames[1])})
        planned.begin(0)
        self.assertIsNone(planned.offer(1).rejection)
        rejection = planned.offer(2).rejection
        self.assertIn("conflicting pinned frames", rejection.outcome)
        self.assertEqual(set(rejection.owners), {self._vs_source(planned, 1), self._vs_source(planned, 2)})

    def test_a_sharer_disagreeing_on_identity_is_rejected(self):
        planned = self._placed_2m((Choice(preferred=_S2MB, alternatives=(_S4KB,)), False))
        self.assertIn("identity", planned.offer(1).rejection.outcome)

    def test_pending_sharers_must_have_a_common_pagesize(self):
        planned = _Planned([(_S2MB, True), (_S4KB, True)])
        rejection = planned.begin(0, 1).rejection
        self.assertIn("no common legal pagesize", rejection.outcome)

    def test_a_pending_decision_orders_by_the_sharers_known_when_it_is_materialized(self):
        planned = _Planned([(Choice(preferred=_S4KB, alternatives=(_S2MB,)), True), (Choice(preferred=_S2MB, alternatives=(_S4KB,)), True), (Choice(preferred=_S2MB, alternatives=(_S4KB,)), True)])
        demand = planned.demand(planned.begin(0))
        self.assertEqual(planned.offer(1), Expansion())
        self.assertEqual(planned.offer(2), Expansion())
        request = planned.planner.materialize(demand, planned.resolved, RandNum(seed=1))
        self.assertEqual([variant.payload for variant in request.variants], [_S2MB, _S4KB])

    def test_a_rejected_adoption_leaves_the_pending_decision_live(self):
        frames = [Page(space=Space(paging_mode=RV.RiscvPagingModes.SV39, stage=Stage.G)) for _ in range(2)]
        planned = _Planned([(_S4KB, True)] * 3, nodes={1: PTNode(page=frames[0]), 2: PTNode(page=frames[1])})
        planner = planned.planner
        demand = planned.demand(planned.begin(0))
        # Source 1 adopts its consumer frame for the node, then source 2 pins another one.
        mark = planner.mark()
        rejection = planner.place({**planned.pages(1), **planned.pages(2)}, None, planned.resolved).rejection
        self.assertIn("conflicting pinned frames", rejection.outcome)
        planner.undo(mark)
        self.assertNotIn(demand.key, planner.place({}, None, planned.resolved).retracted)

    def test_undo_leaves_no_state(self):
        planned = self._placed_2m((Choice(preferred=_S4KB, alternatives=(_S2MB,)), True))
        before = _state(planned.planner)
        mark = planned.planner.mark()
        bundle = planned.pages(1)
        self.assertIsNone(planned.planner.place(bundle, None, planned.resolved).rejection)
        self.assertNotEqual(_state(planned.planner), before)
        planned.planner.undo(mark)
        self.assertEqual(_state(planned.planner), before)


class TestSyntheticIdentities(unittest.TestCase):
    """A placed VS frame's G-stage identity is planned like any other mapping."""

    def _explicit_cover(self, planned, target, pagesize=_S2MB, address=0x8020_0000):
        """An explicit G-stage leaf at ``address``, over the VS frame placed at 0x8020_0000."""
        src = Page(space=planned.g, pagesize=pagesize)
        dst = Page(space=planned.phys, pagesize=pagesize)
        mapping = Mapping(src=src, dst=dst, pt_nodes={LEAF: PTNode(attrs={**_LEAF_ATTRS, "u": 1})})
        return mapping, {src: address, dst: target}

    def _with(self, planned, *mappings):
        """``planned`` with ``mappings`` declared too."""
        planned.mappings.extend(mappings)
        planned.planner = FramePlanner(FrameContext.build(planned.phys, 56, planned.mappings, {planned.vs: (planned.g,), planned.g: (), planned.phys: ()}, 1000))
        return planned

    def _planned(self, cover_target, frame_size=_S4KB, **cover):
        planned = _Planned([(frame_size, True)])
        mapping, cover_pages = self._explicit_cover(planned, cover_target, **cover)
        self._with(planned, mapping)
        demand = planned.demand(planned.begin(0))
        request, expansion = planned.place_frame(demand, 0, 0x8020_0000)
        g_keys = {d.key for d in expansion.demands if d.key.space is planned.g}
        return planned, request, cover_pages, g_keys

    def test_a_g_frame_decision_is_caused_by_the_vs_frame(self):
        planned = _Planned([(_S4KB, True)])
        request, expansion = planned.place_frame(planned.demand(planned.begin(0)), 0, 0x8020_0000)
        causes = {demand.causes for demand in expansion.demands if demand.key.space is planned.g}
        self.assertEqual(causes, {(request.page,)})

    def test_a_synthetic_join_rejection_blames_and_redraws_the_vs_frames(self):
        # Each VS frame, in its own VS table, pins a different g-stage leaf table, and
        # both frames' GPAs share one G-stage level-0 node.
        tables = [Page(space=Space(paging_mode=RV.RiscvPagingModes.DISABLE)) for _ in range(2)]
        nodes = {index: PTNode(page=PTGPage(pt_nodes={0: PTNode(page=table)}, pagesize=_S4KB, identity=True)) for index, table in enumerate(tables)}
        planned = _Planned([(_S4KB, True)] * 2, nodes=nodes, stride=0x20_0000)
        planned.resolved.update({tables[0]: 0x9000_0000, tables[1]: 0x9000_1000})
        vs_demands = [demand for demand in planned.begin(0, 1).demands if demand.key.space is planned.vs and demand.key.level == 1]
        first, _expansion = planned.place_frame(vs_demands[0], 0, 0x8020_0000)
        second = planned.planner.materialize(vs_demands[1], planned.resolved, RandNum(seed=1))
        bundle = {second.page: 0x8020_1000}
        rejection = planned.planner.place(bundle, second.variants[0], planned.resolved).rejection
        self.assertIn("conflicting pinned frames", rejection.outcome)
        self.assertEqual(set(rejection.owners), {first.page, second.page})
        self.assertTrue(rejection.redraw)

    def test_a_suppressed_identity_retracts_the_g_frame_only_it_needed(self):
        planned, _request, cover_pages, g_keys = self._planned(0x8020_0000)
        level1 = next(key for key in g_keys if key.level == 1)
        expansion = planned.planner.place(cover_pages, None, planned.resolved)
        planned.resolved.update(cover_pages)
        self.assertIsNone(expansion.rejection)
        self.assertIn(level1, expansion.retracted)
        self.assertIsNone(planned.planner.finish(planned.resolved))

    def test_an_identity_an_explicit_leaf_translates_elsewhere_is_refused_at_once(self):
        planned, request, cover_pages, _g_keys = self._planned(0xA000_0000)
        rejection = planned.planner.place(cover_pages, None, planned.resolved).rejection
        self.assertEqual(rejection.error.kind, FailureKind.REQUIRED_TRANSLATION)
        self.assertFalse(rejection.fatal)
        self.assertTrue(rejection.redraw)
        self.assertEqual(set(rejection.owners), {request.page, *cover_pages})

    def test_an_identity_an_explicit_pointer_displaces_fails_the_finish(self):
        # A finer explicit mapping in the 2 MiB frame's window could still translate it.
        planned, request, cover_pages, _g_keys = self._planned(0xA000_1000, _S2MB, pagesize=_S4KB, address=0x8020_1000)
        self.assertIsNone(planned.planner.place(cover_pages, None, planned.resolved).rejection)
        planned.resolved.update(cover_pages)
        rejection = planned.planner.finish(planned.resolved)
        self.assertEqual(rejection.error.kind, FailureKind.REQUIRED_TRANSLATION)
        self.assertFalse(rejection.fatal)
        self.assertIn(request.page, rejection.owners)
        self.assertTrue(set(cover_pages) <= set(rejection.owners))

    def test_an_identity_a_lost_coarser_identity_displaced_is_restored(self):
        # The 2 MiB frame's identity covers the 4 KiB frame's, until a finer explicit
        # mapping takes the 2 MiB slot.
        planned = _Planned([(_S2MB, True), (_S4KB, True)], stride=0x20_0000)
        explicit, explicit_pages = self._explicit_cover(planned, 0xA000_2000, _S4KB, 0x8020_2000)
        self._with(planned, explicit)
        coarse_demand, fine_demand = sorted((demand for demand in planned.begin(0, 1).demands if demand.key.space is planned.vs and demand.key.level == 1), key=lambda demand: demand.key.prefix)
        planned.place_frame(coarse_demand, 0, 0x8020_0000)
        _fine, expansion = planned.place_frame(fine_demand, 0, 0x8020_1000)
        self.assertIsNone(expansion.rejection)
        topology = planned.planner._topology
        (fine_identity,) = [mapping for mapping in topology.suppressed_mappings if mapping.src.addr.exact == 0x8020_1000]
        expansion = planned.planner.place(explicit_pages, None, planned.resolved)
        planned.resolved.update(explicit_pages)
        self.assertIsNone(expansion.rejection)
        self.assertNotIn(fine_identity, topology.suppressed_mappings)
        self.assertEqual({mapping.src.addr.exact for mapping in topology.suppressed_mappings}, {0x8020_0000})
        # Only the 2 MiB frame's own GPA lost its translation.
        self.assertEqual(topology.uncovered_required_addresses(), {planned.g: {0x8020_0000}})

    def test_a_vs_frame_without_a_g_stage_declaration_is_fatal_at_finish(self):
        planned = _Planned([(_S4KB, True)], level0=PTNode(attrs={"a": 1}))
        planned.place_frame(planned.demand(planned.begin(0)), 0, 0x8020_0000)
        rejection = planned.planner.finish(planned.resolved)
        self.assertTrue(rejection.fatal)
        self.assertEqual(rejection.error.kind, FailureKind.MISSING_GSTAGE_TRANSLATION)


class TestFramePageBackjump(unittest.TestCase):
    """A frame that cannot be placed moves the page whose placement demanded it."""

    def test_a_page_whose_fresh_frame_cannot_get_a_slot_moves_into_a_framed_node(self):
        builder = PageTableBuilder(rng=RandNum(seed=1), memory=_memory(0x1_0000_0000))
        g = builder.add_space(Space(paging_mode=RV.RiscvPagingModes.SV39, stage=Stage.G))
        vs = declare_vs_root_identity(builder, RV.RiscvPagingModes.SV39, g)
        # Every VS level-0 frame's identity takes a slot of one pinned g-stage table; 512
        # VS tables fill it. The last page is free over 255 GiB, where only the 2 MiB at
        # 1 GiB already has a VS table.
        table = builder.add_page(Page(space=builder.phys))
        frame = PTNode(page=PTGPage(pt_nodes={0: PTNode(page=table)}, identity=True))
        level1 = PTNode(page=PTGPage(identity=True))
        addresses = [AddrSpec(exact=(index << 21) | 0x3000) for index in range(511)]
        addresses += [AddrSpec(exact=(1 << 30) | 0x3000), AddrSpec(and_mask=(1 << 38) - 1, or_mask=1 << 30)]
        for addr in addresses:
            va = builder.add_page(Page(space=vs, addr=addr))
            hpa = builder.add_page(Page(space=builder.phys))
            gpa = builder.add_page(Page(space=g, addr=AddrSpec(relation=SameAs(hpa))))
            builder.add_mapping(Mapping(src=va, dst=gpa, pt_nodes={LEAF: PTNode(attrs=_LEAF_ATTRS), 0: frame, 1: level1}))
            builder.add_mapping(Mapping(src=gpa, dst=hpa, pt_nodes={LEAF: PTNode(attrs={**_LEAF_ATTRS, "u": 1})}))
        result = builder.build()
        self.assertEqual(result.address_of(va)[0] >> 21, (1 << 30) >> 21)
        # One redraw, not a search of the 2 MiB windows for the one with a table.
        self.assertLessEqual(builder.allocator.stats.forks, 4)

    def test_a_frame_whose_variant_a_later_sharer_refuses_moves_to_its_next_variant(self):
        builder = PageTableBuilder(rng=RandNum(seed=1), memory=_memory(0x1_0000_0000))
        g = builder.add_space(Space(paging_mode=RV.RiscvPagingModes.SV39, stage=Stage.G))
        vs = declare_vs_root_identity(builder, RV.RiscvPagingModes.SV39, g)
        level1 = PTNode(page=PTGPage(identity=True))
        sources = []
        # The first sharer prefers a 2 MiB frame; the second, placed after the frame is
        # decided, allows only 4 KiB. Its HPA's scattered mask keeps the frame a fork.
        for offset, pagesize, hpa_addr in (
            (0x3000, Choice(preferred=_S2MB, alternatives=(_S4KB,)), AddrSpec(exact=0x8004_0000)),
            (0x4000, _S4KB, AddrSpec(and_mask=((1 << 56) - 1) & ~0xFFF & ~(1 << 30))),
        ):
            va = builder.add_page(Page(space=vs, addr=AddrSpec(exact=offset)))
            hpa = builder.add_page(Page(space=builder.phys, addr=hpa_addr))
            gpa = builder.add_page(Page(space=g, addr=AddrSpec(relation=SameAs(hpa))))
            nodes = {LEAF: PTNode(attrs=_LEAF_ATTRS), 0: PTNode(page=PTGPage(pagesize=pagesize, identity=True)), 1: level1}
            builder.add_mapping(Mapping(src=va, dst=gpa, pt_nodes=nodes))
            builder.add_mapping(Mapping(src=gpa, dst=hpa, pt_nodes={LEAF: PTNode(attrs={**_LEAF_ATTRS, "u": 1})}))
            sources.append(va)
        result = builder.build()
        self.assertEqual(result.page_meta(sources[0]).gstage_vs_nonleaf_pagesize, _S4KB)
        # The 2 MiB variant is refuted once, not redrawn at every 2 MiB base.
        assert isinstance(builder.allocator, BatchAllocationStrategy)
        self.assertLessEqual(builder.allocator.stats.forks, 4)

    def test_a_frame_waits_for_the_sharers_whose_sources_are_placed(self):
        builder = PageTableBuilder(rng=RandNum(seed=1), memory=_memory(0x1_0000_0000))
        g = builder.add_space(Space(paging_mode=RV.RiscvPagingModes.SV39, stage=Stage.G))
        vs = declare_vs_root_identity(builder, RV.RiscvPagingModes.SV39, g)
        level1 = PTNode(page=PTGPage(identity=True))
        sparse = AddrSpec(and_mask=((1 << 56) - 1) & ~0xFFF & ~(1 << 30))
        sources = []
        # Both sources are pinned; the second, whose HPA is placed after every unrelated
        # forked root, allows only a 4 KiB frame.
        for offset, pagesize, hpa_addr in (
            (0x3000, Choice(preferred=_S2MB, alternatives=(_S4KB,)), AddrSpec(exact=0x8004_0000)),
            (0x4000, _S4KB, None),
        ):
            va = builder.add_page(Page(space=vs, addr=AddrSpec(exact=offset)))
            if hpa_addr is None:
                # Fewer free bits than the HPA, so they are decided between it and the frame.
                for _ in range(32):
                    builder.add_page(Page(space=builder.phys, addr=AddrSpec(and_mask=((1 << 34) - 1) & ~0xFFF & ~(1 << 30))))
                hpa_addr = sparse
            hpa = builder.add_page(Page(space=builder.phys, addr=hpa_addr))
            gpa = builder.add_page(Page(space=g, addr=AddrSpec(relation=SameAs(hpa))))
            nodes = {LEAF: PTNode(attrs=_LEAF_ATTRS), 0: PTNode(page=PTGPage(pagesize=pagesize, identity=True)), 1: level1}
            builder.add_mapping(Mapping(src=va, dst=gpa, pt_nodes=nodes))
            builder.add_mapping(Mapping(src=gpa, dst=hpa, pt_nodes={LEAF: PTNode(attrs={**_LEAF_ATTRS, "u": 1})}))
            sources.append(va)
        result = builder.build()
        self.assertEqual(result.page_meta(sources[0]).gstage_vs_nonleaf_pagesize, _S4KB)
        # Each sparse root forks once: no frame decided too early sends the search back
        # over them.
        assert isinstance(builder.allocator, BatchAllocationStrategy)
        self.assertLessEqual(builder.allocator.stats.forks, 40)


class TestFrameOracle(unittest.TestCase):
    _SEEDS = range(96)

    def _check(self, case, result):
        vs, g = case.vs, case.g
        vs_view, g_view = result.space(vs), result.space(g)
        data = [(result.address(hpa), RV.RiscvPageSizes.memory(hpa.pagesize)) for _va, _gpa, hpa, _ptgs in case.chains]
        # Declarations of each VS frame, by its GPA.
        sharers = {}
        for va, gpa, hpa, ptgs in case.chains:
            steps, translated = vs_view.walk(result.address(va))
            self.assertEqual(translated, result.address(gpa), "VS walk misses its GPA")
            _steps, translated = g_view.walk(result.address(gpa))
            self.assertEqual(translated, result.address(hpa), "G walk misses its HPA")
            for step in steps:
                if step.leaf:
                    continue
                # The step's PTE lives in the level-``step.level`` table.
                frame_gpa = step.pte_addr & ~0xFFF
                frame_hpa = step.pte_backing_addr & ~0xFFF
                _gsteps, translated = g_view.walk(frame_gpa)
                self.assertEqual(translated, frame_hpa, f"VS frame GPA 0x{frame_gpa:x} does not translate to its HPA")
                ptg = ptgs.get(step.level)
                if ptg is not None:
                    sharers.setdefault(frame_gpa, []).append(ptg)
        for frame_gpa, ptgs in sharers.items():
            gsteps, _translated = g_view.walk(frame_gpa)
            leaf = next(step for step in gsteps if step.leaf)
            pagesize = {0: _S4KB, 1: _S2MB, 2: _S1GB}[leaf.level]
            for ptg in ptgs:
                self.assertTrue(_allows(ptg.pagesize, pagesize), f"frame 0x{frame_gpa:x} at {pagesize.name} is illegal for {ptg.pagesize}")
        backings = [view.backing_addr for space in (vs_view, g_view) for view in space.tables()]
        self.assertEqual(len(backings), len(set(backings)), "two frames share a backing")
        for backing in backings:
            for start, size in data:
                self.assertFalse(start <= backing < start + size, f"frame 0x{backing:x} lies inside a data page")

    def test_random_two_stage_builds_are_valid(self):
        built = 0
        for seed in self._SEEDS:
            case = _Case(seed)
            with self.subTest(seed=seed):
                try:
                    result = case.builder.build()
                except (RieMapError, ValueError):
                    # Free VAs of different policies can share a table and disagree.
                    continue
                built += 1
                self._check(case, result)
        self.assertGreater(built, len(self._SEEDS) // 2)


class TestInvalidGstagePointer(unittest.TestCase):
    """A G-stage pointer PTE declared ``v=0`` faults every GPA beneath it, so no other GPA --
    declared page, VS root or synthesized VS frame -- may walk through it."""

    _SEEDS = range(40)
    _G_LEAF = {LEAF: PTNode(attrs={**_LEAF_ATTRS, "u": 1})}

    def _vs_nodes(self, ptg=None):
        return {1: PTNode(page=PTGPage(identity=False)), 0: PTNode(page=ptg or PTGPage(identity=False), attrs=_LEAF_ATTRS)}

    def _build(self, seed, frame_force, g_mode=RV.RiscvPagingModes.SV39):
        """Sixteen VS pages over non-identity GPAs; page 0 forces its leaf table frame's (or,
        without ``frame_force``, its own GPA's) level-1 G pointer invalid."""
        b = PageTableBuilder(rng=RandNum(seed=seed), memory=_memory(0x80_0000_0000))
        g = b.add_space(Space(paging_mode=g_mode, stage=Stage.G))
        vs = declare_vs_root_identity(b, RV.RiscvPagingModes.SV39, g)
        gpas = []
        for i in range(16):
            forced = i == 0
            va = b.add_page(Page(space=vs))
            if forced:
                va0 = va
            gpa = b.add_page(Page(space=g))
            hpa = b.add_page(Page(space=b.phys))
            ptg = PTGPage(identity=False, pt_nodes={1: PTNode(attrs={"v": 0})}) if forced and frame_force else None
            b.add_mapping(Mapping(src=va, dst=gpa, pt_nodes=self._vs_nodes(ptg)))
            g_nodes = dict(self._G_LEAF)
            if forced and not frame_force:
                g_nodes[1] = PTNode(attrs={"v": 0})
            b.add_mapping(Mapping(src=gpa, dst=hpa, pt_nodes=g_nodes))
            gpas.append(gpa)
        return b.build(), vs, g, gpas, va0

    @staticmethod
    def _invalid_step(g_view, ptes, gpa):
        return next((step for step in g_view.walk(gpa)[0] if not ptes.get(step.pte_addr, 1) & 1), None)

    def test_frame_invalid_pointer_owns_its_span(self):
        for seed in self._SEEDS:
            with self.subTest(seed=seed):
                result, vs, g, gpas, va0 = self._build(seed, frame_force=True)
                g_view = result.space(g)
                ptes = dict(g_view.pte_entries())
                forced = result.space(vs).walk(result.address(va0))[0][-1].pte_addr & ~0xFFF
                walked = [result.address(gpa) for gpa in gpas] + [view.input_base for view in result.space(vs).tables()]
                invalid = {gpa for gpa in walked if self._invalid_step(g_view, ptes, gpa) is not None}
                self.assertEqual(invalid, {forced}, f"GPAs under an invalid G pointer: {[hex(a) for a in invalid]}")

    def test_declared_invalid_pointer_keeps_frames_out(self):
        for seed in self._SEEDS:
            with self.subTest(seed=seed):
                result, vs, g, gpas, _va0 = self._build(seed, frame_force=False)
                g_view = result.space(g)
                ptes = dict(g_view.pte_entries())
                forced = result.address(gpas[0])
                self.assertIsNotNone(self._invalid_step(g_view, ptes, forced))
                walked = [result.address(gpa) for gpa in gpas[1:]] + [view.input_base for view in result.space(vs).tables()]
                for gpa in walked:
                    self.assertIsNone(self._invalid_step(g_view, ptes, gpa), f"GPA 0x{gpa:x} walks the invalid pointer above 0x{forced:x}")


if __name__ == "__main__":
    unittest.main()
