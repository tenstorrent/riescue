# SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC
# SPDX-License-Identifier: Apache-2.0

import unittest

import riescue.lib.enums as RV
from riescue.riemap.conflict import (
    NO_DECISION,
    Blocker,
    Conflict,
    ConflictExplanation,
    OptionAttempt,
    SoftBlame,
    Trail,
    analyze,
    backjump_level,
    explain,
    learn_floors,
    merge,
)
from riescue.riemap.request import MemoryRegion, Page, Space


class _Fixture(unittest.TestCase):
    def setUp(self):
        self.space = Space(RV.RiscvPagingModes.SV39)

    def page(self) -> Page:
        return Page(self.space)


class TrailTest(_Fixture):
    def test_levels_start_at_zero_and_count_decisions(self):
        trail = Trail()
        self.assertEqual(trail.level, 0)
        a, b = self.page(), self.page()
        d1 = trail.decide(a, 0x1000)
        d2 = trail.decide(b, 0x2000, variant=2, payloads=("x", "y", "z"))
        self.assertEqual((d1.level, d2.level, trail.level), (1, 2, 2))
        self.assertIs(trail.decision_at(1), d1)
        self.assertIs(trail.decision_at(2), d2)
        self.assertIsNone(trail.decision_at(0))
        self.assertIsNone(trail.decision_at(3))
        self.assertIs(trail.placements[b].reason, b)
        self.assertEqual(trail.placements[b].level, 2)
        self.assertEqual((d2.variant, d2.payloads, d2.key), (2, ("x", "y", "z"), b))

    def test_imply_records_current_level_and_default_fixed(self):
        trail = Trail()
        root, child, pinned = self.page(), self.page(), self.page()
        trail.decide(root, 0x1000)
        placed = trail.imply(child, root, relation="SameAs")
        self.assertEqual((placed.level, placed.reason, placed.relation, placed.fixed), (1, root, "SameAs", None))
        self.assertEqual(trail.imply(pinned, None).fixed, "fixed")
        self.assertEqual(trail.imply(pinned, None, fixed="pinned").fixed, "pinned")

    def test_branch_is_independent(self):
        trail = Trail()
        a, b = self.page(), self.page()
        trail.decide(a, 0x1000)
        branch = trail.branch()
        branch.decide(b, 0x2000)
        self.assertEqual(trail.level, 1)
        self.assertNotIn(b, trail.placements)
        self.assertEqual(branch.level, 2)

    def test_latest_choice_level_skips_soft(self):
        trail = Trail()
        self.assertEqual(trail.latest_choice_level(), NO_DECISION)
        trail.decide(self.page(), 0x1000)
        trail.decide(self.page(), 0x2000, soft=True)
        self.assertEqual(trail.latest_choice_level(), 1)


class ResolveTest(_Fixture):
    """How :func:`analyze` resolves blocking owners through the trail."""

    def test_decisions_implications_and_fixed(self):
        trail = Trail()
        d1, d2 = self.page(), self.page()
        child, grandchild, pinned, soft = self.page(), self.page(), self.page(), self.page()
        trail.decide(d1, 0x1000)
        trail.decide(d2, 0x2000)
        trail.imply(child, d1, relation="OffsetFrom")
        trail.imply(grandchild, child, relation="SameAs")
        trail.imply(pinned, None, fixed="pinned")
        trail.decide(soft, 0x3000, soft=True, payloads=("x", "y"))
        conflict = analyze([grandchild, pinned, soft], trail)
        self.assertEqual(conflict.levels, frozenset({1}))
        self.assertEqual(conflict.soft, frozenset({SoftBlame(soft, 3, ("x", "y"))}))

    def test_implied_by_fixed_root_blames_nothing(self):
        trail = Trail()
        pinned, child = self.page(), self.page()
        trail.decide(self.page(), 0x1000)
        trail.imply(pinned, None, fixed="pinned")
        trail.imply(child, pinned, relation="SameAs")
        self.assertEqual(analyze([child], trail).levels, frozenset())

    def test_fixed_region_blames_nothing_and_unknown_owners_blame_every_level(self):
        trail = Trail()
        trail.decide(self.page(), 0x1000)
        trail.decide(self.page(), 0x2000)
        region = MemoryRegion(size=0x1000, base=0x8000_0000)
        self.assertEqual(analyze([region], trail).levels, frozenset())
        for stray in (self.page(), object()):
            self.assertEqual(analyze([region, stray], trail).levels, frozenset({1, 2}))

    def test_placed_region_resolves_to_its_root(self):
        trail = Trail()
        root = self.page()
        region = MemoryRegion(size=0x1000)
        trail.decide(root, 0x1000)
        trail.imply(region, root, relation="region")
        self.assertEqual(analyze([region], trail).levels, frozenset({1}))

    def test_reason_cycle_is_unknown(self):
        trail = Trail()
        a, b = self.page(), self.page()
        trail.imply(a, b)
        trail.imply(b, a)
        self.assertEqual(analyze([a], trail).target_level, NO_DECISION)
        trail.decide(self.page(), 0x1000)
        self.assertEqual(analyze([a], trail).levels, frozenset({1}))


class AnalyzeTest(_Fixture):
    def three_decisions(self):
        trail = Trail()
        pages = [self.page() for _ in range(3)]
        for i, page in enumerate(pages):
            trail.decide(page, 0x1000 * (i + 1))
        return trail, pages

    def test_backjump_skips_levels(self):
        trail, (d1, _, _) = self.three_decisions()
        child = self.page()
        trail.imply(child, d1, relation="OffsetFrom")
        conflict = analyze([child], trail)
        self.assertEqual(conflict.target_level, 1)
        self.assertEqual(conflict.levels, frozenset({1}))
        self.assertEqual(backjump_level(conflict, trail.level + 1), 1)

    def test_target_is_deepest_blamed(self):
        trail, (d1, d2, _) = self.three_decisions()
        conflict = analyze([d1, d2], trail)
        self.assertEqual(conflict.target_level, 2)
        self.assertEqual(backjump_level(conflict, 2), 1)
        self.assertEqual(backjump_level(conflict, 1), NO_DECISION)

    def test_unknown_owner_blames_every_decision(self):
        trail, (d1, _, _) = self.three_decisions()
        conflict = analyze([d1, object()], trail)
        self.assertEqual(conflict.levels, frozenset({1, 2, 3}))
        self.assertEqual(conflict.target_level, 3)
        # After level 3 is exhausted, the levels below it are still blamed.
        self.assertEqual(backjump_level(conflict, 3), 2)

    def test_no_owners_blames_nothing_unless_chronological(self):
        trail, _ = self.three_decisions()
        self.assertEqual(analyze([], trail).levels, frozenset())
        self.assertEqual(analyze([], trail, chronological=True).levels, frozenset({1, 2, 3}))

    def test_fallback_skips_soft_decisions(self):
        trail, _ = self.three_decisions()
        trail.decide(self.page(), 0x9000, soft=True)
        conflict = analyze([None], trail)
        self.assertEqual(conflict.levels, frozenset({1, 2, 3}))
        self.assertEqual(conflict.soft, frozenset())

    def test_fixed_owners_do_not_trigger_fallback(self):
        trail, _ = self.three_decisions()
        pinned = self.page()
        trail.imply(pinned, None, fixed="pinned")
        conflict = analyze([pinned, MemoryRegion(size=0x1000, base=0x1000)], trail)
        self.assertEqual(conflict.target_level, NO_DECISION)
        self.assertEqual(conflict.levels, frozenset())

    def test_empty_trail_blames_nothing(self):
        conflict = analyze([object()], Trail())
        self.assertEqual(conflict.target_level, NO_DECISION)
        self.assertEqual((conflict.levels, conflict.soft), (frozenset(), frozenset()))

    def test_soft_blame_is_not_a_level(self):
        trail = Trail()
        greedy = self.page()
        trail.decide(greedy, 0x4000_0000, soft=True, key="node", payloads=("x", "y", "z"))
        conflict = analyze([greedy], trail)
        self.assertEqual(conflict.target_level, NO_DECISION)
        self.assertEqual(conflict.soft, frozenset({SoftBlame("node", 1, ("x", "y", "z"))}))

    def test_explanation_is_attached(self):
        explanation = ConflictExplanation(failing="req")
        self.assertIs(analyze([], Trail(), explanation).explanation, explanation)


class MergeTest(_Fixture):
    def test_merge_after_exhaustion_jumps_to_deepest_in_union(self):
        trail = Trail()
        d1, d2, d3, d4 = (self.page() for _ in range(4))
        for i, page in enumerate((d1, d2, d3, d4)):
            trail.decide(page, 0x1000 * (i + 1))
        # D4 fails because of D3 only; jump to D3.
        propagated = analyze([d3], trail)
        self.assertEqual(backjump_level(propagated, 5), 3)
        # D3 exhausts its candidates; its own conflicts blame D1.
        own = analyze([d1], trail)
        merged = merge(propagated, own)
        self.assertEqual(merged.levels, frozenset({1, 3}))
        self.assertEqual(merged.target_level, 3)
        self.assertEqual(backjump_level(merged, 3), 1)

    def test_merge_unions_soft_and_keeps_empty_target(self):
        a, b = self.page(), self.page()
        merged = merge(Conflict(NO_DECISION, soft=frozenset({a})), Conflict(NO_DECISION, soft=frozenset({b})))
        self.assertEqual(merged.soft, frozenset({a, b}))
        self.assertEqual(merged.target_level, NO_DECISION)

    def test_merge_unions_variants(self):
        a, b = self.page(), self.page()
        merged = merge(Conflict(1, variants=frozenset({(a, "x")})), Conflict(1, variants=frozenset({(b, "y")})))
        self.assertEqual(merged.variants, frozenset({(a, "x"), (b, "y")}))

    def test_merge_keeps_more_specific_explanation(self):
        blocker = Blocker(owner=self.page(), span=(0, 0x1000))
        bare = ConflictExplanation(failing="a")
        with_blockers = ConflictExplanation(failing="b", blockers=(blocker,))
        classified = ConflictExplanation(failing="c", blockers=(blocker,), kind="overlap")
        self.assertIs(merge(Conflict(1), Conflict(1, explanation=bare)).explanation, bare)
        self.assertIs(merge(Conflict(1, explanation=bare), Conflict(1)).explanation, bare)
        self.assertIs(merge(Conflict(1, explanation=bare), Conflict(1, explanation=with_blockers)).explanation, with_blockers)
        self.assertIs(merge(Conflict(1, explanation=with_blockers), Conflict(1, explanation=classified)).explanation, classified)
        self.assertIs(merge(Conflict(1, explanation=classified), Conflict(1, explanation=with_blockers)).explanation, classified)
        tie = ConflictExplanation(failing="d", blockers=(blocker,))
        self.assertIs(merge(Conflict(1, explanation=with_blockers), Conflict(1, explanation=tie)).explanation, with_blockers)


class LearnFloorsTest(_Fixture):
    def test_soft_decisions_learned_as_floors(self):
        trail = Trail()
        a, b = self.page(), self.page()
        trail.decide(a, 0x4000_0000, soft=True, payloads=("x", "y", "z"))
        trail.decide(b, 0x8000_0000, soft=True, payloads=("x", "y"))
        conflict = analyze([a, b], trail)
        floors = learn_floors(conflict, {})
        self.assertEqual(floors, {a: {"x"}, b: {"x"}})
        floors = learn_floors(conflict, floors)
        self.assertEqual(floors, {a: {"x", "y"}, b: {"x"}})

    def test_floors_stop_at_last_variant(self):
        a = self.page()
        conflict = Conflict(NO_DECISION, soft=frozenset({SoftBlame(a, 1, ("x", "y", "z"))}))
        floors = {a: frozenset({"x", "y"})}
        learned = learn_floors(conflict, floors)
        self.assertEqual(learned, floors)
        self.assertIsNot(learned, floors)

    def test_single_variant_cannot_move(self):
        a = self.page()
        self.assertEqual(learn_floors(Conflict(NO_DECISION, soft=frozenset({SoftBlame(a, 1, ("x",))})), {}), {})

    def test_floors_of_unblamed_keys_persist(self):
        a, b = self.page(), self.page()
        learned = learn_floors(Conflict(NO_DECISION, soft=frozenset({SoftBlame(b, 1, ("x", "y", "z"))})), {a: frozenset({"x"})})
        self.assertEqual(learned, {a: {"x"}, b: {"x"}})

    def test_floors_name_payloads_whatever_their_order(self):
        # The decision was rebuilt with its variants reordered: the floor still excludes "x".
        a = self.page()
        floors = learn_floors(Conflict(NO_DECISION, soft=frozenset({SoftBlame(a, 1, ("x", "y", "z"))})), {})
        learned = learn_floors(Conflict(NO_DECISION, soft=frozenset({SoftBlame(a, 2, ("y", "x", "z"))})), floors)
        self.assertEqual(learned, {a: {"x", "y"}})


class CausesTest(_Fixture):
    """Causes recorded on decisions and placements are blamed with them."""

    def test_decision_causes_are_blamed(self):
        trail = Trail()
        sharer, frame = self.page(), self.page()
        trail.decide(sharer, 0x1000)
        trail.decide(self.page(), 0x2000)
        trail.decide(frame, 0x3000, soft=True, key="node", payloads=("x", "y"), causes=(sharer,))
        conflict = analyze([frame], trail)
        self.assertEqual(conflict.levels, frozenset({1}))
        self.assertEqual(conflict.soft, frozenset({SoftBlame("node", 3, ("x", "y"))}))

    def test_placement_causes_are_blamed(self):
        trail = Trail()
        sharer, frame = self.page(), self.page()
        trail.decide(sharer, 0x1000)
        trail.decide(self.page(), 0x2000)
        trail.imply(frame, None, relation="greedy placement", causes=(sharer,))
        self.assertEqual(analyze([frame], trail).levels, frozenset({1}))
        self.assertIsNone(trail.placements[frame].fixed)

    def test_cause_cycles_terminate(self):
        trail = Trail()
        a, b = self.page(), self.page()
        trail.decide(a, 0x1000, causes=(b,))
        trail.imply(b, None, causes=(a,))
        self.assertEqual(analyze([b], trail).levels, frozenset({1}))

    def test_explanation_names_the_creating_placement(self):
        trail = Trail()
        sharer, frame = self.page(), self.page()
        trail.decide(sharer, 0x1000)
        trail.decide(frame, 0x3000, causes=(sharer,))
        explanation = explain("req", [OptionAttempt(0, None, "blocked", blockers=(Blocker(frame, (0, 1)),))], trail)
        self.assertEqual(explanation.chains[frame][-1], "created by placement of Page at 0x1000")


class ExplainTest(_Fixture):
    def test_chains_to_decisions_and_fixed_causes(self):
        trail = Trail()
        root, child, grandchild, pinned, outside = (self.page() for _ in range(5))
        trail.decide(root, 0x4000_0000, variant=1)
        trail.imply(child, root, relation="OffsetFrom")
        trail.imply(grandchild, child, relation="SameAs")
        trail.imply(pinned, None, fixed="pinned")
        trail.decide(outside, 0x9000_0000)
        attempts = (
            OptionAttempt(
                0,
                "1G",
                "every candidate was blocked",
                blockers=(
                    Blocker(grandchild, (0x4000_0000, 0x4000_1000)),
                    Blocker(outside, (0x9000_0000, 0x9000_1000)),
                    Blocker(pinned, (0x5000_0000, 0x5000_1000)),
                ),
            ),
            OptionAttempt(1, "2M", "every candidate was blocked", blockers=(Blocker(grandchild, (0x4000_2000, 0x4000_3000)),)),
        )
        explanation = explain("req", attempts, trail)
        self.assertEqual([b.owner for b in explanation.blockers], [grandchild, outside, pinned])
        self.assertEqual(explanation.blockers[0].span, (0x4000_0000, 0x4000_1000))
        self.assertEqual(
            explanation.chains[grandchild],
            (
                "implied by SameAs of Page",
                "implied by OffsetFrom of Page at 0x40000000",
                "placed by decision at level 1 (Page at 0x40000000, variant 1)",
            ),
        )
        self.assertEqual(explanation.chains[pinned], ("fixed: pinned",))
        self.assertEqual(explanation.chains[outside], ("placed by decision at level 2 (Page at 0x90000000, variant 0)",))
        self.assertEqual(explanation.kind, "overlap")
        self.assertEqual(explanation.attempts, attempts)
        self.assertEqual(explanation.failing, "req")

    def test_soft_placement_chain(self):
        trail = Trail()
        a = self.page()
        trail.decide(a, 0x1000, soft=True, variant=2)
        attempt = OptionAttempt(0, None, "blocked", blockers=(Blocker(a, (0, 1)),))
        explanation = explain("req", [attempt], trail)
        self.assertEqual(explanation.chains[a], ("placed greedily at level 1 (Page at 0x1000, variant 2)",))

    def test_capacity_kind_and_fixed_region_and_unknown(self):
        trail = Trail()
        region = MemoryRegion(size=0x1000, base=0x8000_0000)
        stray = self.page()
        attempt = OptionAttempt(0, None, "no free 1 GiB-aligned base", blockers=(Blocker(region, (0x8000_0000, 0x8000_1000)), Blocker(stray, (0, 0x1000))))
        explanation = explain("req", [attempt], trail, capacity={"free 1 GiB bases": 3})
        self.assertEqual(explanation.kind, "capacity")
        self.assertEqual(explanation.capacity, {"free 1 GiB bases": 3})
        self.assertEqual(explanation.chains[region], ("fixed: region at 0x80000000",))
        self.assertEqual(explanation.chains[stray], ("Page not on the trail",))

    def test_empty_is_unsatisfiable(self):
        explanation = explain("req", [], Trail())
        self.assertEqual((explanation.blockers, dict(explanation.chains), explanation.kind), ((), {}, "unsatisfiable"))


if __name__ == "__main__":
    unittest.main()
