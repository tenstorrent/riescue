# SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC
# SPDX-License-Identifier: Apache-2.0

import unittest

import riescue.lib.enums as RV
from riescue.lib.rand import RandNum
from riescue.riemap.addrgen import AddrGen
from riescue.riemap.allocator import BatchAllocationStrategy, ClaimKind, PlacementRequest
from riescue.riemap.builder import PageTableBuilder
from riescue.riemap.memory import DramRange, Memory
from riescue.riemap.conflict import Blocker, ConflictExplanation, OptionAttempt
from riescue.riemap.errors import AllocationConflict, FailureKind, FailurePhase, PlanningExhausted, conflict_error, frame_label, phrase
from riescue.riemap.request import LEAF, AddrSpec, Mapping, OffsetFrom, Page, PTGPage, PTNode, SameAs, Space, Stage
from tests.riemap.root_policy import declare_vs_root_identity

PHYS = RV.AddressType.PHYSICAL


def _request(page: Page, size: int = 0x1000, **kwargs) -> PlacementRequest:
    return PlacementRequest(page=page, addr_type=PHYS, size=size, addr=page.addr, **kwargs)


class TestConflictReport(unittest.TestCase):
    def setUp(self):
        self.space = Space(RV.RiscvPagingModes.SV39)

    def test_two_overlapping_pins_name_both_and_the_shared_span(self):
        first = Page(self.space, addr=AddrSpec(exact=0x80000000))
        second = Page(self.space, addr=AddrSpec(exact=0x80001000))
        explanation = ConflictExplanation(
            failing=_request(first, size=0x2000),
            attempts=(OptionAttempt(0, None, "the exact address is taken", 1, (Blocker(second, (0x80001000, 0x80002000), PHYS, kind=ClaimKind.BACKING),)),),
            blockers=(Blocker(second, (0x80001000, 0x80002000), PHYS, kind=ClaimKind.BACKING),),
        )

        error = conflict_error(explanation, message="unsatisfiable allocation constraints (1 unresolved page(s))")
        error.add_labels({first: "first_lin", second: "second_lin"})
        text = str(error)

        self.assertIsInstance(error, AllocationConflict)
        self.assertEqual(error.kind, FailureKind.UNSATISFIABLE)
        self.assertTrue(text.startswith("unsatisfiable allocation constraints"))
        self.assertIn("first_lin and second_lin are pinned to exact addresses and both claim [0x80001000, 0x80002000)", error.reason)
        self.assertIn("cannot be placed: first_lin", text)
        self.assertIn("pins: second_lin — pinned exact 0x80001000; holds [0x80001000, 0x80002000) (physical backing claim)", text)
        self.assertEqual(error.site.span, (0x80001000, 0x80002000))
        self.assertIn("Remove or move the pin on second_lin.", text)
        self.assertIn("Remove or move the pin on first_lin.", text)

    def test_offset_child_blocked_by_pin_shows_child_parent_pin_chain(self):
        parent = Page(self.space)
        child = Page(self.space, addr=AddrSpec(relation=OffsetFrom(parent, delta=0x3000)))
        pin = Page(self.space, addr=AddrSpec(exact=0x80003000))
        blocker = Blocker(pin, (0x80003000, 0x80004000), PHYS, kind=ClaimKind.BACKING)
        explanation = ConflictExplanation(
            failing=_request(child),
            attempts=(OptionAttempt(0, None, "every candidate was blocked", 4, (blocker,)),),
            blockers=(blocker,),
            chains={pin: ("pinned exact 0x80003000",)},
        )

        error = conflict_error(explanation)
        error.add_labels({parent: "anchor", child: "anchor+0x3000", pin: "pinned_data"})

        self.assertEqual([p.subject for p in error.participants], [child, parent, pin])
        self.assertEqual([p.role for p in error.participants], ["cannot be placed", "implied by", "pins"])
        text = error.format_diagnostic()
        self.assertIn("cannot be placed: anchor+0x3000 — needs 4 KiB of physical address space, 4 KiB-aligned, at OffsetFrom(+0x3000) of anchor", text)
        self.assertIn("implied by: anchor — decides the address of anchor+0x3000 through OffsetFrom(+0x3000); a free placement", text)
        self.assertIn("Every candidate address for anchor+0x3000 overlaps [0x80003000, 0x80004000) pinned by pinned_data", text)
        self.assertIn("Its address follows anchor", text)
        self.assertIn("Constrain anchor away from the pinned span.", text)

    def test_frame_exhaustion_lists_each_option_and_capacity(self):
        gspace = Space(RV.RiscvPagingModes.SV39, stage=Stage.G)
        frame = Page(gspace, pagesize=RV.RiscvPageSizes.S1GB)
        other = Page(gspace)
        blocker = Blocker(other, (0x80000000, 0x80200000), RV.AddressType.LINEAR, kind=ClaimKind.STRUCTURAL, share_key=(ClaimKind.COVERAGE, gspace, "translation"))
        explanation = ConflictExplanation(
            failing=PlacementRequest(page=frame, addr_type=RV.AddressType.LINEAR, size=0x40000000, addr=frame.addr),
            attempts=(
                OptionAttempt(0, RV.RiscvPageSizes.S1GB, "no free 1 GiB-aligned base in the window", 3),
                OptionAttempt(1, RV.RiscvPageSizes.S2MB, "every candidate was blocked", 12, (blocker,)),
            ),
            blockers=(blocker,),
            capacity={"needed": 2578, "available": 3, "unit": "frames", "granule": 1 << 30},
            kind="capacity",
        )

        error = conflict_error(explanation, kind=FailureKind.FRAME_PLANNING, phase=FailurePhase.PLANNING, error_cls=PlanningExhausted)
        error.add_labels({frame: phrase("page-table frame for ", other, " at VS level 2"), other: "data_lin", gspace: "address space 'map_hyp'"})
        text = str(error)

        self.assertIsInstance(error, PlanningExhausted)
        self.assertIn("[planning.no_feasible_assignment]", text)
        self.assertIn("option 1 (1 GiB pages): no free 1 GiB-aligned base in the window; 3 candidate(s) tried", text)
        self.assertIn("option 2 (2 MiB pages): every candidate was blocked; 12 candidate(s) tried; blocked by data_lin [0x80000000, 0x80200000)", text)
        self.assertIn("capacity: 2578 frames need 1 GiB-aligned windows, 3 available", text)
        self.assertIn("page-table frame for data_lin at VS level 2 cannot be placed", text)
        self.assertIn("None of its 2 options fit.", text)
        self.assertIn("share key (coverage, address space 'map_hyp', 'translation') differs", text)
        self.assertIn("Allow smaller pagesize choices", text)
        self.assertIn("Enlarge the DRAM window", text)

    def test_unlabelled_pages_do_not_print_dataclass_reprs(self):
        page = Page(self.space, addr=AddrSpec(and_mask=0xFFFFF000, bits=32))
        error = conflict_error(ConflictExplanation(failing=_request(page)))

        text = str(error)
        self.assertNotIn("Page(", text)
        self.assertIn("unnamed 4KB page in single-stage SV39 space", text)
        self.assertIn("and_mask=0xfffff000, within 32-bit addresses", text)
        self.assertIn("Relax the and_mask / or_mask / bits constraints", text)

        error.add_labels({page: "masked_lin"})
        self.assertIn("cannot be placed: masked_lin", str(error))

    def test_explicit_context_and_hints_are_appended(self):
        page = Page(self.space)
        error = conflict_error(ConflictExplanation(failing=_request(page)), context={"unresolved_pages": 2}, hints=("Try again.",))

        self.assertEqual(error.context["unresolved_pages"], 2)
        self.assertEqual(error.hints[-1], "Try again.")

    def test_summary_message_leads_the_report(self):
        error = conflict_error(ConflictExplanation(failing=_request(Page(self.space))), message="no room")

        self.assertEqual(error.summary_message, "no room")
        self.assertTrue(str(error).startswith("no room\n"))

    def test_frame_label_names_the_mappings_behind_a_builder_frame(self):
        vs = Space(RV.RiscvPagingModes.SV39, stage=Stage.VS)
        first, second = Page(vs), Page(vs)
        frame = Page(self.space)
        error = conflict_error(ConflictExplanation(failing=_request(frame)))
        error.add_labels({frame: frame_label(2, vs, [first, second, first]), first: "data_lin"})

        self.assertIn("cannot be placed: page-table frame for data_lin (and 1 more) at VS level 2", str(error))


def _dram(*ranges):
    return Memory(dram_ranges=tuple(DramRange(start=start, size=size) for start, size in ranges))


class TestSearchReports(unittest.TestCase):
    """Reports raised by real solves and builds, not hand-built explanations."""

    def test_builder_overlapping_pins_name_both_and_the_shared_span(self):
        builder = PageTableBuilder(rng=RandNum(seed=1), memory=_dram((0x80000000, 0x10000000)))
        space = builder.add_space(Space(RV.RiscvPagingModes.SV39))
        big = builder.add_page(Page(space=space, pagesize=RV.RiscvPageSizes.S2MB, addr=AddrSpec(exact=0x40000000)))
        small = builder.add_page(Page(space=space, addr=AddrSpec(exact=0x40001000)))
        for page in (big, small):
            backing = builder.add_page(Page(space=builder.phys, pagesize=page.pagesize))
            builder.add_mapping(Mapping(src=page, dst=backing, pt_nodes={LEAF: PTNode(attrs={"v": 1, "r": 1, "w": 1, "a": 1, "d": 1})}))
        with self.assertRaises(AllocationConflict) as raised:
            builder.build()
        error = raised.exception.add_labels({big: "big_page", small: "small_page"})
        text = str(error)
        self.assertEqual(error.kind, FailureKind.CLAIM_OVERLAP)
        self.assertIn("small_page and big_page are pinned to exact addresses and both claim [0x40001000, 0x40002000)", text)
        self.assertNotIn("Page(", text)

    def test_frame_exhaustion_names_the_frames_options_and_capacity(self):
        # Two VAs in different 1 GiB slots need four 1 GiB-only VS frames; DRAM has two 1 GiB bases.
        leaf = {"v": 1, "r": 1, "w": 1, "x": 1, "a": 1, "d": 1}
        builder = PageTableBuilder(rng=RandNum(seed=1), memory=_dram((0x80000000, 0x80000000), (0x100200000, 0x100000)))
        g = builder.add_space(Space(paging_mode=RV.RiscvPagingModes.SV39, stage=Stage.G))
        vs = declare_vs_root_identity(builder, RV.RiscvPagingModes.SV39, g)
        labels = {}
        for index in range(2):
            va = builder.add_page(Page(space=vs, addr=AddrSpec(exact=0x3000 + index * 0x40000000)))
            hpa = builder.add_page(Page(space=builder.phys, addr=AddrSpec(exact=0x100200000 + index * 0x1000)))
            gpa = builder.add_page(Page(space=g, addr=AddrSpec(relation=SameAs(hpa))))
            frames = {level: PTNode(page=PTGPage(pagesize=RV.RiscvPageSizes.S1GB, identity=True)) for level in (0, 1)}
            builder.add_mapping(Mapping(src=va, dst=gpa, pt_nodes={LEAF: PTNode(attrs=leaf), **frames}))
            builder.add_mapping(Mapping(src=gpa, dst=hpa, pt_nodes={LEAF: PTNode(attrs={**leaf, "u": 1})}))
            labels[va] = f"va_{index}"
        with self.assertRaises(PlanningExhausted) as raised:
            builder.build()
        error = raised.exception.add_labels(labels)
        text = str(error)
        self.assertEqual(error.kind, FailureKind.FRAME_PLANNING)
        self.assertIn("intermediate page-table frames", text)
        self.assertRegex(text, r"cannot be placed: page-table frame for va_[01] at VS level [12]")
        self.assertIn("option 1 (1 GiB pages)", text)
        self.assertIn("4 frames need 1 GiB-aligned windows, 2 available", text)
        self.assertNotIn("Page(", text)

    def test_report_leaves_out_reservations_outside_the_failing_window(self):
        low = (0x80000000, 0x2000)
        pins = [_request(Page(Space(RV.RiscvPagingModes.DISABLE), addr=AddrSpec(exact=0x80000000 + offset))) for offset in (0, 0x1000)]
        unrelated = _request(Page(Space(RV.RiscvPagingModes.DISABLE), addr=AddrSpec(exact=0x1_0000_0000)))
        free = _request(Page(Space(RV.RiscvPagingModes.DISABLE), addr=AddrSpec(bits=32)))
        addrgen = AddrGen(RandNum(seed=1), _dram(low, (0x1_0000_0000, 0x2000)))
        with self.assertRaises(AllocationConflict) as raised:
            BatchAllocationStrategy().solve_in_place([*pins, unrelated, free], [], addrgen, RandNum(seed=1))
        labels = {pins[0].page: "pin_low", pins[1].page: "pin_high", unrelated.page: "unrelated_pin", free.page: "free_page"}
        text = str(raised.exception.add_labels(labels))
        for label in ("pin_low", "pin_high", "free_page"):
            self.assertIn(label, text)
        self.assertNotIn("unrelated_pin", text)


if __name__ == "__main__":
    unittest.main()
