# SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC
# SPDX-License-Identifier: Apache-2.0

import itertools
import unittest

import riescue.lib.enums as RV
from riescue.lib.rand import RandNum
from riescue.riemap.builder import PageTableBuilder
from riescue.riemap.errors import FailureKind
from riescue.riemap.layout import (
    IntentProvenance,
    LeafClaim,
    LeafContract,
    LeafIntent,
    LeafSpan,
    PointerClaim,
    TopologyConflict,
    TopologyPlan,
)
from riescue.riemap.memory import Memory
from riescue.riemap.request import Mapping, Page, Space, Stage


def _plan(mappings, addresses, targets=None, *, provenance=None, contracts=None, required=None):
    """The finalized plan of ``mappings`` inserted in order, as the frame planner inserts them."""
    targets = targets or addresses
    plan = TopologyPlan()
    for space, translations in (required or {}).items():
        for address, target in translations.items():
            plan.require(space, address, target)
    for mapping in mappings:
        plan.insert(mapping, addresses[mapping.src], targets.get(mapping.dst), (provenance or {}).get(mapping, IntentProvenance.EXPLICIT), (contracts or {}).get(mapping))
    return plan.finalize()


def _node_sharers(plan):
    """Each pointer's child-table node, and the mappings whose walk reaches it."""
    grouped = {}
    for claim in plan.slots.values():
        if isinstance(claim, PointerClaim):
            grouped.setdefault(claim.key, []).extend(claim.mappings)
    return {key: list(dict.fromkeys(mappings)) for key, mappings in grouped.items()}


class TestNodeDemandPlanner(unittest.TestCase):
    def test_pages_with_shared_prefix_share_demands(self):
        va = Space(paging_mode=RV.RiscvPagingModes.SV39)
        pa = Space(paging_mode=RV.RiscvPagingModes.DISABLE)
        a, b = Page(va), Page(va)
        mappings = [Mapping(a, Page(pa)), Mapping(b, Page(pa))]

        nodes = _node_sharers(_plan(mappings, {a: 0x1000, b: 0x2000}))

        self.assertEqual({key.level for key in nodes}, {1, 2})
        self.assertTrue(all(sharers == mappings for sharers in nodes.values()))

    def test_distinct_root_indices_produce_distinct_tries(self):
        va = Space(paging_mode=RV.RiscvPagingModes.SV39)
        pa = Space(paging_mode=RV.RiscvPagingModes.DISABLE)
        a, b = Page(va), Page(va)
        mappings = [Mapping(a, Page(pa)), Mapping(b, Page(pa))]

        nodes = _node_sharers(_plan(mappings, {a: 0, b: 1 << 30}))

        level2 = [sharers for key, sharers in nodes.items() if key.level == 2]
        self.assertEqual(len(level2), 2)
        self.assertTrue(all(len(sharers) == 1 for sharers in level2))

    def test_builder_emits_without_late_frame_draws(self):
        memory = Memory.from_dict({"dram": {"dram0": {"address": "0x80000000", "size": "0x2000000", "cacheable": True, "configurable": True}}})
        builder = PageTableBuilder(RandNum(seed=7), memory)
        va = builder.add_space(Space(paging_mode=RV.RiscvPagingModes.SV39))
        source = builder.add_page(Page(va))
        target = builder.add_page(Page(builder.phys))
        builder.add_mapping(Mapping(source, target))

        result = builder.build()
        self.assertIsNotNone(result.address_of(source))
        self.assertGreaterEqual(len(builder._planned_node_frames), 2)


class TestUncoveredRequiredAddresses(unittest.TestCase):
    def _claim(self, space, start, end, target):
        mapping = Mapping(Page(space, pagesize=RV.RiscvPageSizes.S4KB), Page(Space(paging_mode=RV.RiscvPagingModes.DISABLE), pagesize=RV.RiscvPageSizes.S4KB))
        span = LeafSpan(space=space, start=start, end=end, pagesize=RV.RiscvPageSizes.S4KB, level=0)
        return LeafClaim(mappings=[mapping], intent=LeafIntent(mapping=mapping, span=span, contract=LeafContract(target=target, pagesize=RV.RiscvPageSizes.S4KB)))

    def test_only_a_matching_covering_leaf_counts(self):
        va = Space(paging_mode=RV.RiscvPagingModes.SV39)
        other = Space(paging_mode=RV.RiscvPagingModes.SV48)
        claims = [
            self._claim(va, 0x1000, 0x3000, 0x9000),  # covers 0x1000..0x2fff at 0x9000 + offset
            self._claim(va, 0x2000, 0x4000, 0x5000),  # overlaps; right target for 0x3000 only
            self._claim(va, 0x6000, 0x7000, None),  # unresolved target never covers
            self._claim(other, 0x8000, 0x9000, 0x8000),  # wrong space
        ]
        plan = TopologyPlan(slots=dict(enumerate(claims)))
        plan.required_translations = {
            va: {
                0x1000: 0x9000,  # first claim
                0x2000: 0x5000,  # second claim, although the first also spans it
                0x2800: 0x1234,  # spanned twice, but neither target matches
                0x3000: 0x6000,  # second claim only
                0x4000: None,  # at the second claim's exclusive end
                0x6000: None,  # only the unresolved claim
                0x8000: None,  # only covered in another space
            }
        }
        self.assertEqual(plan.uncovered_required_addresses(), {va: {0x2800, 0x4000, 0x6000, 0x8000}})


class TestTopologyPlan(unittest.TestCase):
    def _mapping(self, space, phys, pagesize):
        return Mapping(
            Page(space, pagesize=pagesize),
            Page(phys, pagesize=pagesize),
        )

    def test_leaf_pointer_conflict_is_order_independent(self):
        va = Space(paging_mode=RV.RiscvPagingModes.SV39)
        pa = Space(paging_mode=RV.RiscvPagingModes.DISABLE)
        large = self._mapping(va, pa, RV.RiscvPageSizes.S2MB)
        small = self._mapping(va, pa, RV.RiscvPageSizes.S4KB)
        addresses = {
            large.src: 0x400000,
            large.dst: 0x80000000,
            small.src: 0x401000,
            small.dst: 0x90000000,
        }

        for mappings in ([large, small], [small, large]):
            with self.subTest(order=mappings), self.assertRaisesRegex(TopologyConflict, "leaf/pointer conflict") as conflict:
                _plan(mappings, addresses)
            error = conflict.exception
            self.assertEqual(error.kind, FailureKind.LEAF_POINTER)
            self.assertEqual(error.site.level, 1)
            self.assertEqual(error.site.slot, 2)
            self.assertIn("one PTE cannot be both", str(error))
            self.assertIn("Split the coarse mapping", str(error))
            self.assertEqual(set(error.mappings), {large, small})

    def test_explicit_coarse_identity_conflicts_with_explicit_child(self):
        va = Space(paging_mode=RV.RiscvPagingModes.SV39)
        pa = Space(paging_mode=RV.RiscvPagingModes.DISABLE)
        large = self._mapping(va, pa, RV.RiscvPageSizes.S2MB)
        small = self._mapping(va, pa, RV.RiscvPageSizes.S4KB)
        addresses = {
            large.src: 0x400000,
            large.dst: 0x400000,
            small.src: 0x401000,
            small.dst: 0x401000,
        }

        with self.assertRaises(TopologyConflict):
            _plan([small, large], addresses)

    def test_explicit_child_suppresses_conditional_coarse_identity(self):
        va = Space(paging_mode=RV.RiscvPagingModes.SV39)
        pa = Space(paging_mode=RV.RiscvPagingModes.DISABLE)
        synthetic = self._mapping(va, pa, RV.RiscvPageSizes.S2MB)
        explicit = self._mapping(va, pa, RV.RiscvPageSizes.S4KB)
        addresses = {
            synthetic.src: 0x400000,
            synthetic.dst: 0x400000,
            explicit.src: 0x401000,
            explicit.dst: 0x401000,
        }
        provenance = {
            synthetic: IntentProvenance.SYNTHETIC_FRAME,
            explicit: IntentProvenance.EXPLICIT,
        }

        for mappings in ([synthetic, explicit], [explicit, synthetic]):
            with self.subTest(order=mappings):
                plan = _plan(
                    mappings,
                    addresses,
                    provenance=provenance,
                    required={va: {0x401000: 0x401000, 0x402000: 0x402000}},
                )
                self.assertIn(synthetic, plan.suppressed_mappings)
                self.assertNotIn(synthetic, plan.reachable_mappings())
                self.assertIn(explicit, plan.reachable_mappings())
                self.assertEqual(
                    plan.uncovered_required_addresses(),
                    {va: {0x402000}},
                )

    def test_leaf_span_uses_canonical_aligned_gpa(self):
        g = Space(
            paging_mode=RV.RiscvPagingModes.SV39,
            stage=Stage.G,
        )

        span = LeafSpan.from_address(
            g,
            0x8001_8000,
            RV.RiscvPageSizes.S64KB,
        )

        self.assertEqual(
            (span.start, span.end),
            (0x8001_0000, 0x8002_0000),
        )

    def test_64kb_leaf_claims_all_sixteen_slots(self):
        va = Space(paging_mode=RV.RiscvPagingModes.SV39)
        pa = Space(paging_mode=RV.RiscvPagingModes.DISABLE)
        mapping = self._mapping(
            va,
            pa,
            RV.RiscvPageSizes.S64KB,
        )
        addresses = {
            mapping.src: 0x10000,
            mapping.dst: 0x80010000,
        }

        plan = _plan([mapping], addresses)
        leaves = [claim for claim in plan.slots.values() if isinstance(claim, LeafClaim)]

        self.assertEqual(len(leaves), 16)

    def test_equivalent_aliases_merge_complete_leaf_contracts(self):
        va = Space(paging_mode=RV.RiscvPagingModes.SV39)
        pa = Space(paging_mode=RV.RiscvPagingModes.DISABLE)
        first = self._mapping(va, pa, RV.RiscvPageSizes.S4KB)
        second = self._mapping(va, pa, RV.RiscvPageSizes.S4KB)
        addresses = {
            first.src: 0x2000,
            first.dst: 0x80002000,
            second.src: 0x2000,
            second.dst: 0x80002000,
        }
        contract = LeafContract(
            target=0x80002000,
            pagesize=RV.RiscvPageSizes.S4KB,
            attrs=(("r", 1), ("w", 1)),
        )

        plan = _plan(
            [first, second],
            addresses,
            contracts={
                first: contract,
                second: contract,
            },
        )
        leaves = [claim for claim in plan.slots.values() if isinstance(claim, LeafClaim)]
        self.assertEqual(len(leaves), 1)
        self.assertEqual(leaves[0].mappings, [first, second])

    def test_incompatible_alias_contracts_are_typed_conflicts(self):
        va = Space(paging_mode=RV.RiscvPagingModes.SV39)
        pa = Space(paging_mode=RV.RiscvPagingModes.DISABLE)
        first = self._mapping(va, pa, RV.RiscvPageSizes.S4KB)
        second = self._mapping(va, pa, RV.RiscvPageSizes.S4KB)
        addresses = {
            first.src: 0x3000,
            first.dst: 0x80003000,
            second.src: 0x3000,
            second.dst: 0x80003000,
        }

        with self.assertRaises(TopologyConflict) as conflict:
            _plan(
                [first, second],
                addresses,
                contracts={
                    first: LeafContract(
                        target=0x80003000,
                        pagesize=RV.RiscvPageSizes.S4KB,
                        attrs=(("r", 1),),
                    ),
                    second: LeafContract(
                        target=0x80003000,
                        pagesize=RV.RiscvPageSizes.S4KB,
                        attrs=(("r", 0),),
                    ),
                },
            )
        self.assertEqual(
            set(conflict.exception.mappings),
            {first, second},
        )

    def test_duplicate_source_with_conflicting_contracts_raises(self):
        va = Space(paging_mode=RV.RiscvPagingModes.SV39)
        pa = Space(paging_mode=RV.RiscvPagingModes.DISABLE)
        source = Page(va)
        target = Page(pa)
        first = Mapping(source, target)
        second = Mapping(source, target)
        addresses = {
            source: 0x3000,
            target: 0x80003000,
        }

        with self.assertRaises(TopologyConflict) as conflict:
            _plan(
                [first, second],
                addresses,
                contracts={
                    first: LeafContract(
                        target=0x80003000,
                        pagesize=RV.RiscvPageSizes.S4KB,
                        attrs=(("x", 0),),
                    ),
                    second: LeafContract(
                        target=0x80003000,
                        pagesize=RV.RiscvPageSizes.S4KB,
                        attrs=(("x", 1),),
                    ),
                },
            )
        self.assertEqual(set(conflict.exception.mappings), {first, second})

    def test_compatible_shared_pointer_does_not_suppress_conditional_mapping(self):
        va = Space(paging_mode=RV.RiscvPagingModes.SV39)
        pa = Space(paging_mode=RV.RiscvPagingModes.DISABLE)
        explicit = self._mapping(va, pa, RV.RiscvPageSizes.S4KB)
        structural = self._mapping(va, pa, RV.RiscvPageSizes.S4KB)
        addresses = {
            explicit.src: 0x1000,
            explicit.dst: 0x80001000,
            structural.src: 0x2000,
            structural.dst: 0x80002000,
        }

        plan = _plan(
            [explicit, structural],
            addresses,
            provenance={
                explicit: IntentProvenance.EXPLICIT,
                structural: IntentProvenance.SYNTHETIC_FRAME,
            },
        )

        self.assertNotIn(structural, plan.suppressed_mappings)
        leaves = [claim for claim in plan.slots.values() if isinstance(claim, LeafClaim)]
        self.assertEqual(
            {claim.mappings[0] for claim in leaves},
            {explicit, structural},
        )


_SIZES = (RV.RiscvPageSizes.S4KB, RV.RiscvPageSizes.S64KB, RV.RiscvPageSizes.S2MB, RV.RiscvPageSizes.S1GB)


def _random_case(rng: RandNum, repeats: bool = True):
    """Random mappings over one or two spaces, with addresses, targets and provenance."""
    mode = rng.choice([RV.RiscvPagingModes.SV39, RV.RiscvPagingModes.SV48])
    spaces = [Space(paging_mode=mode, stage=rng.choice([Stage.G, Stage.SINGLE])) for _ in range(rng.randint(1, 2))]
    pa = Space(paging_mode=RV.RiscvPagingModes.DISABLE)
    spread = rng.choice([20, 200, 2000])
    mappings, addresses, targets, provenance = [], {}, {}, {}
    for _ in range(rng.randint(1, 30)):
        prior = rng.choice(mappings) if repeats and mappings and rng.random() < 0.1 else None
        size = rng.choices(_SIZES, weights=[20, 2, 2, 1])[0]
        src = prior.src if prior is not None else Page(rng.choice(spaces), pagesize=size)
        dst = prior.dst if prior is not None and rng.random() < 0.8 else Page(pa, pagesize=src.pagesize)
        address = (rng.randrange(4) << 30) | (rng.randrange(4) << 21) | (rng.randrange(spread) << 12)
        addresses.setdefault(src, address & ~(RV.RiscvPageSizes.memory(src.pagesize) - 1))
        targets.setdefault(dst, rng.choice([addresses[src], rng.randrange(8) << 30]))
        mapping = Mapping(src, dst)
        mappings.append(mapping)
        provenance[mapping] = rng.choices(list(IntentProvenance), weights=[3, 1, 1])[0]
    required = {spaces[0]: {rng.randrange(4) << 30: None}}
    return mappings, addresses, targets, provenance, required


def _signature(plan: TopologyPlan, ids):
    """A plan as comparable values, mappings named by ``ids``."""
    slots = {}
    for key, claim in plan.slots.items():
        where = (id(key.table.space), key.table.level, key.table.prefix, key.index)
        members = tuple(ids[mapping] for mapping in claim.mappings)
        if isinstance(claim, LeafClaim):
            slots[where] = ("leaf", members, ids[claim.intent.mapping])
        else:
            slots[where] = ("pointer", members, claim.child.level, claim.child.prefix, claim.level, claim.identity, claim.provenance.conditional)
    return (
        slots,
        sorted(ids[mapping] for mapping in plan.suppressed_mappings),
        sorted((key.level, key.prefix, [ids[mapping] for mapping in sharers]) for key, sharers in _node_sharers(plan).items()),
        [ids[mapping] for mapping in plan.intents],
        {id(space): sorted(values.items()) for space, values in plan.required_translations.items()},
        {id(space): sorted(values) for space, values in plan.uncovered_required_addresses().items()},
    )


def _nested_case(rng: RandNum):
    """Conditional identity leaves nested in coarser ones, with explicit mappings among
    them, in four 2 MiB windows of one space."""
    va = Space(paging_mode=RV.RiscvPagingModes.SV39)
    pa = Space(paging_mode=RV.RiscvPagingModes.DISABLE)
    mappings, addresses, targets, provenance = [], {}, {}, {}
    for _ in range(rng.randint(2, 10)):
        conditional = rng.random() < 0.7
        size = rng.choice([RV.RiscvPageSizes.S4KB, RV.RiscvPageSizes.S2MB])
        address = (rng.randrange(4) << 21) | (rng.randrange(8) << 12 if size is RV.RiscvPageSizes.S4KB else 0)
        src, dst = Page(va, pagesize=size), Page(pa, pagesize=size)
        addresses[src] = address
        targets[dst] = address if conditional or rng.random() < 0.3 else 0x8000_0000 + address
        mapping = Mapping(src, dst)
        mappings.append(mapping)
        provenance[mapping] = IntentProvenance.SYNTHETIC_FRAME if conditional else IntentProvenance.EXPLICIT
    return mappings, addresses, targets, provenance, {}


class TestJournaledTopology(unittest.TestCase):
    """Inserts undone through the journal leave the plan a fresh plan of the rest would be."""

    def _insert(self, plan, mapping, addresses, targets, provenance):
        return plan.insert(mapping, addresses[mapping.src], targets.get(mapping.dst), provenance[mapping])

    def test_interleaved_inserts_and_undos_match_a_fresh_plan(self):
        rng = RandNum(seed=5)
        undone = rejected = 0
        for _ in range(600):
            mappings, addresses, targets, provenance, required = _random_case(rng)
            ids = {mapping: index for index, mapping in enumerate(mappings)}
            plan = TopologyPlan(required_translations=required)
            journal = plan.journal
            kept, marks = [], []
            for mapping in mappings:
                if marks and rng.random() < 0.2:
                    depth = rng.randrange(len(marks))
                    journal.undo(marks[depth][0])
                    del kept[marks[depth][1] :]
                    del marks[depth:]
                    undone += 1
                mark = journal.mark()
                try:
                    self._insert(plan, mapping, addresses, targets, provenance)
                except TopologyConflict:
                    journal.undo(mark)
                    rejected += 1
                    continue
                marks.append((mark, len(kept)))
                kept.append(mapping)
            fresh = _plan(kept, addresses, targets, provenance=provenance, required=required)
            self.assertEqual(_signature(plan.finalize(), ids), _signature(fresh, ids))
        self.assertGreater(undone, 300)
        self.assertGreater(rejected, 30)

    def test_nothing_is_recorded_without_a_mark(self):
        rng = RandNum(seed=3)
        mappings, addresses, targets, provenance, _required = _random_case(rng)
        plan = TopologyPlan()
        for mapping in mappings:
            try:
                self._insert(plan, mapping, addresses, targets, provenance)
            except TopologyConflict:
                break
        self.assertIsNone(plan.journal.log)

    def test_insert_reports_its_walk_and_suppressions(self):
        va = Space(paging_mode=RV.RiscvPagingModes.SV39)
        pa = Space(paging_mode=RV.RiscvPagingModes.DISABLE)
        synthetic = Mapping(Page(va, pagesize=RV.RiscvPageSizes.S2MB), Page(pa, pagesize=RV.RiscvPageSizes.S2MB))
        explicit = Mapping(Page(va), Page(pa))
        plan = TopologyPlan()
        events = plan.insert(synthetic, 0x400000, 0x400000, IntentProvenance.SYNTHETIC_FRAME)
        self.assertEqual([(key.level, key.prefix) for key in events.path], [(2, 0)])
        self.assertEqual(events.suppressed, ())
        events = plan.insert(explicit, 0x401000, 0x80001000)
        self.assertEqual([(key.level, key.prefix) for key in events.path], [(2, 0), (1, 2)])
        self.assertEqual(events.suppressed, (synthetic,))
        self.assertEqual(plan.suppressed_by[synthetic], (explicit,))

    @staticmethod
    def _unordered(plan: TopologyPlan, ids):
        slots = {}
        for key, claim in plan.slots.items():
            where = (id(key.table.space), key.table.level, key.table.prefix, key.index)
            members = frozenset(ids[mapping] for mapping in claim.mappings)
            if isinstance(claim, LeafClaim):
                slots[where] = ("leaf", members, claim.intent.span, claim.intent.contract, claim.provenance.conditional)
            else:
                slots[where] = ("pointer", members, claim.child.level, claim.child.prefix, claim.level, claim.identity, claim.provenance.conditional)
        return (
            slots,
            frozenset(ids[mapping] for mapping in plan.suppressed_mappings),
            {(id(key.space), key.level, key.prefix): frozenset(ids[mapping] for mapping in sharers) for key, sharers in _node_sharers(plan).items()},
            frozenset(ids[mapping] for mapping in plan.intents),
            {id(space): sorted(values) for space, values in plan.uncovered_required_addresses().items()},
        )

    def test_a_pointer_a_lost_conditional_leaf_displaced_is_merged_back(self):
        va = Space(paging_mode=RV.RiscvPagingModes.SV39)
        pa = Space(paging_mode=RV.RiscvPagingModes.DISABLE)
        coarse = Mapping(Page(va, pagesize=RV.RiscvPageSizes.S2MB), Page(pa, pagesize=RV.RiscvPageSizes.S2MB))
        fine = Mapping(Page(va), Page(pa))
        explicit = Mapping(Page(va), Page(pa))
        addresses = {coarse.src: 0x400000, fine.src: 0x401000, explicit.src: 0x402000}
        targets = {coarse.dst: 0x400000, fine.dst: 0x401000, explicit.dst: 0x8000_2000}
        provenance = {coarse: IntentProvenance.SYNTHETIC_FRAME, fine: IntentProvenance.SYNTHETIC_FRAME, explicit: IntentProvenance.EXPLICIT}
        ids = {coarse: 0, fine: 1, explicit: 2}
        signatures = []
        for order in itertools.permutations((coarse, fine, explicit)):
            plan = TopologyPlan()
            restored = []
            for mapping in order:
                restored += self._insert(plan, mapping, addresses, targets, provenance).restored
            self.assertEqual(plan.suppressed_mappings, {coarse})
            if order.index(explicit) == 2:
                # The coarse leaf displaced the fine pointer, then lost to the explicit one.
                self.assertEqual(restored, [fine])
            signatures.append(self._unordered(plan.finalize(), ids))
        self.assertTrue(all(signature == signatures[0] for signature in signatures))

    def test_finalized_plan_is_insertion_order_independent(self):
        self._order_independent(_random_case, seed=17, conditional_wins=5)

    def test_nested_conditional_leaves_are_insertion_order_independent(self):
        self._order_independent(lambda rng, repeats: _nested_case(rng), seed=23, conditional_wins=100)

    def _order_independent(self, case, seed, conditional_wins):
        rng = RandNum(seed=seed)
        compared = suppressed = won = 0
        for _ in range(600):
            mappings, addresses, targets, provenance, required = case(rng, repeats=False)
            ids = {mapping: index for index, mapping in enumerate(mappings)}
            signatures = []
            for _order in range(3):
                order = list(mappings)
                rng.shuffle(order)
                plan = TopologyPlan(required_translations=required)
                try:
                    for mapping in order:
                        self._insert(plan, mapping, addresses, targets, provenance)
                except TopologyConflict:
                    break
                covered = any(provenance[winner].conditional for winners in plan.suppressed_by.values() for winner in winners)
                signatures.append(self._unordered(plan.finalize(), ids))
            else:
                for signature in signatures[1:]:
                    self.assertEqual(signature, signatures[0])
                compared += 1
                suppressed += bool(plan.suppressed_mappings)
                won += covered
        self.assertGreater(compared, 200)
        self.assertGreater(suppressed, 20)
        self.assertGreater(won, conditional_wins)


if __name__ == "__main__":
    unittest.main()
