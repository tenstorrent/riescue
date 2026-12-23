# SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC
# SPDX-License-Identifier: Apache-2.0

# pyright: reportOptionalMemberAccess=false, reportOptionalOperand=false, reportOptionalIterable=false, reportOperatorIssue=false, reportArgumentType=false

"""Attribute domains: needs resolved to hosts, shared regions and created regions."""

import unittest

import riescue.lib.enums as RV
from riescue.lib.rand import RandNum
from riescue.riemap.builder import PageTableBuilder
from riescue.riemap.domains import DomainConflict, MemberKind, NeedFailure
from riescue.riemap.labels import AttrField, LabelSpace
from riescue.riemap.memory import Memory
from riescue.riemap.request import AddrSpec, AttrDomain, Host, LEAF, Mapping, MemoryRegion, Need, Page, PTGPage, PTNode, Space, Span, Stage

SPACE = LabelSpace((AttrField("color", ("red", "green", "blue")), AttrField("grade", ("low", "mid", "high"), ordered=True)))
SIDE = LabelSpace((AttrField("open", (False, True), ordered=True),))

DRAM = 0x8000_0000
IO = 0x1000_0000

S4KB = RV.RiscvPageSizes.S4KB
S2MB = RV.RiscvPageSizes.S2MB
SV39 = RV.RiscvPagingModes.SV39
LEAF_NODE = {"v": 1, "r": 1, "w": 1, "x": 1, "a": 1, "d": 1}


def _memory():
    return Memory.from_dict(
        {
            "dram": {"dram0": {"address": hex(DRAM), "size": "0x40000000"}},
            "io": {"io0": {"address": hex(IO), "size": "0x10000000", "test_access": True}},
        }
    )


def label(color, grade="low"):
    return SPACE.label({"color": color, "grade": grade})


def cube(**allowed):
    return SPACE.cube({name: values if isinstance(values, (tuple, list)) else [values] for name, values in allowed.items()})


LEGAL = (label("red"), label("green"), label("green", "high"))


def domain(**kw):
    kw.setdefault("legal", LEGAL)
    kw.setdefault("budget", 4)
    return AttrDomain(space=SPACE, **kw)


def side(budget=4):
    return AttrDomain(space=SIDE, legal=(SIDE.label({"open": True}), SIDE.label({"open": False})), budget=budget)


def host(base, size, lab, **kw):
    return Host(region=MemoryRegion(size=size, base=base), label=lab, **kw)


def builder(seed=1):
    return PageTableBuilder(rng=RandNum(seed=seed), memory=_memory())


def span_of(result, page):
    span = result.span_of(page)
    assert span is not None
    return span


def inside(result, page, placed, size=0x1000):
    addr = result.address(page)
    return placed.base <= addr and addr + size <= placed.base + placed.size


class HostChoiceTest(unittest.TestCase):
    def _bare(self, dom, need, seed=1, **page_kw):
        b = builder(seed)
        page = b.add_page(Page(space=b.phys, needs={dom: need}, **page_kw))
        return b, page

    def test_first_satisfying_host_in_offered_order(self):
        blue, green_a, green_b = host(DRAM, 0x10000, label("blue")), host(DRAM + 0x10000, 0x10000, label("green")), host(DRAM + 0x20000, 0x10000, label("green"))
        dom = domain(hosts=(blue, green_a, green_b))
        b, page = self._bare(dom, Need(cube(color="green")))
        plan = b.resolve_domains()
        self.assertIs(plan.region_of(page, dom).host, green_a)
        self.assertFalse(plan.region_of(page, dom).created)
        self.assertEqual(plan.created(dom), 0)
        result = b.build()
        placed = result.domain_region(page, dom)
        self.assertEqual((placed.base, placed.size, placed.labels[dom]), (DRAM + 0x10000, 0x10000, label("green")))
        self.assertTrue(inside(result, page, placed))
        self.assertEqual(result.domain_regions(dom), (placed,))

    def test_member_stays_out_of_a_host_overlapping_its_own(self):
        # A blue host covers the low half of the green one, and all but one page of the rest is taken.
        green, blue = host(DRAM, 0x4000, label("green")), host(DRAM, 0x2000, label("blue"))
        dom = domain(hosts=(green, blue))
        for seed in range(1, 9):
            with self.subTest(seed=seed):
                b, page = self._bare(dom, Need(cube(color="green")), seed)
                plan = b.resolve_domains()
                self.assertEqual(plan.region_of(page, dom).shadows, ((DRAM, DRAM + 0x2000),))
                result = b.build()
                self.assertIs(result.domain_region(page, dom).host, green)
                self.assertGreaterEqual(result.address(page), DRAM + 0x2000)

    def test_member_of_the_inner_host_lands_in_it(self):
        green, blue = host(DRAM, 0x4000, label("green")), host(DRAM, 0x2000, label("blue"))
        dom = domain(hosts=(green, blue))
        b, page = self._bare(dom, Need(cube(color="blue")))
        self.assertEqual(b.resolve_domains().region_of(page, dom).shadows, (), "the host covering it is no shadow")
        result = b.build()
        self.assertLess(result.address(page), DRAM + 0x2000)

    def test_unclaimed_settable_host_casts_no_shadow(self):
        green, slot = host(DRAM, 0x4000, label("green")), Host(region=MemoryRegion(size=0x2000, base=DRAM), label=None)
        dom = domain(hosts=(green, slot))
        b, page = self._bare(dom, Need(cube(color="green")))
        self.assertEqual(b.resolve_domains().region_of(page, dom).shadows, ())

    def test_resolve_is_idempotent(self):
        dom = domain()
        b, _page = self._bare(dom, Need(cube(color="green")))
        self.assertIs(b.resolve_domains(), b.resolve_domains())

    def test_capacity_is_consumed(self):
        small = host(DRAM, 0x2000, label("green"))
        big = host(DRAM + 0x10000, 0x10000, label("green"))
        dom = domain(hosts=(small, big))
        b = builder()
        pages = [b.add_page(Page(space=b.phys, needs={dom: Need(cube(color="green"))})) for _ in range(3)]
        plan = b.resolve_domains()
        self.assertEqual([plan.region_of(page, dom).host for page in pages], [small, small, big])
        self.assertEqual(plan.region_of(pages[0], dom).members, (pages[0], pages[1]))
        result = b.build()
        for page in pages:
            self.assertTrue(inside(result, page, result.domain_region(page, dom)))

    def test_host_smaller_than_the_demand_is_skipped(self):
        small = host(DRAM, 0x1000, label("green"))
        dom = domain(hosts=(small,))
        b, page = self._bare(dom, Need(cube(color="green")), pagesize=S2MB)
        self.assertTrue(b.resolve_domains().region_of(page, dom).created)

    def test_option_must_be_equal(self):
        plain, special = host(DRAM, 0x10000, label("green")), host(DRAM + 0x10000, 0x10000, label("green"), option="special")
        dom = domain(hosts=(plain, special))
        b = builder()
        a = b.add_page(Page(space=b.phys, needs={dom: Need(cube(color="green"), option="special")}))
        c = b.add_page(Page(space=b.phys, needs={dom: Need(cube(color="green"), option="other")}))
        plan = b.resolve_domains()
        self.assertIs(plan.region_of(a, dom).host, special)
        self.assertTrue(plan.region_of(c, dom).created)
        self.assertEqual(plan.region_of(c, dom).options[dom], "other")

    def test_host_beyond_the_page_bits_is_skipped(self):
        high, low = host(1 << 40, 0x10000, label("green")), host(DRAM, 0x10000, label("green"))
        dom = domain(hosts=(high, low))
        b, page = self._bare(dom, Need(cube(color="green")), addr=AddrSpec(bits=34))
        self.assertIs(b.resolve_domains().region_of(page, dom).host, low)

    def test_host_reaching_past_the_page_bits_serves_from_below_them(self):
        wide = host(DRAM, 0x4000_0000, label("green"))
        dom = domain(hosts=(wide,), budget=0)
        bits = (DRAM + 0x10000).bit_length()
        b, page = self._bare(dom, Need(cube(color="green")), addr=AddrSpec(bits=bits))
        self.assertIs(b.resolve_domains().region_of(page, dom).host, wide)
        self.assertLess(b.build().address(page), 1 << bits)

    def test_settable_host_takes_the_first_legal_label(self):
        slot = Host(region=MemoryRegion(size=0x10000, base=DRAM), label=None, tag=7)
        dom = domain(hosts=(slot,))
        b = builder()
        first = b.add_page(Page(space=b.phys, needs={dom: Need(cube(grade=SPACE.at_least("grade", "mid")))}))
        same = b.add_page(Page(space=b.phys, needs={dom: Need(cube(color="green"))}))
        other = b.add_page(Page(space=b.phys, needs={dom: Need(cube(color="red"))}))
        plan = b.resolve_domains()
        planned = plan.region_of(first, dom)
        self.assertEqual((planned.host.tag, planned.labels[dom]), (7, label("green", "high")))
        self.assertIs(plan.region_of(same, dom), planned)
        self.assertTrue(plan.region_of(other, dom).created)

    def test_settable_host_keeps_to_its_own_legal_labels(self):
        slot = Host(region=MemoryRegion(size=0x10000, base=DRAM), label=None, legal=(label("red"),))
        dom = domain(hosts=(slot,))
        b = builder()
        green = b.add_page(Page(space=b.phys, needs={dom: Need(cube(color="green"))}))
        red = b.add_page(Page(space=b.phys, needs={dom: Need(cube(color="red"))}))
        plan = b.resolve_domains()
        self.assertTrue(plan.region_of(green, dom).created)
        self.assertIs(plan.region_of(red, dom).host, slot)

    def test_unused_host_is_not_reported(self):
        dom = domain(hosts=(host(DRAM, 0x10000, label("blue")),))
        b, _page = self._bare(dom, Need(cube(color="green")))
        (placed,) = b.build().domain_regions(dom)
        self.assertTrue(placed.created)


class CreateAndShareTest(unittest.TestCase):
    def test_created_region_takes_the_first_legal_label(self):
        dom = domain()
        b = builder()
        page = b.add_page(Page(space=b.phys, needs={dom: Need(cube(color=("green", "blue")))}))
        result = b.build()
        placed = result.domain_region(page, dom)
        self.assertEqual((placed.labels[dom], placed.created, placed.host, placed.size), (label("green"), True, None, 0x1000))
        self.assertEqual(placed.base % placed.size, 0)
        self.assertEqual(result.address(page), placed.base)

    def test_share_key(self):
        dom = domain()
        b = builder()

        def page(**kw):
            return b.add_page(Page(space=b.phys, needs={dom: Need(cube(color="green"), **kw)}))

        a, a2, other_key, unshared, optioned = page(share="k"), page(share="k"), page(share="j"), page(), page(share="k", option="o")
        plan = b.resolve_domains()
        self.assertIs(plan.region_of(a, dom), plan.region_of(a2, dom))
        regions = {id(plan.region_of(p, dom)) for p in (a, other_key, unshared, optioned)}
        self.assertEqual(len(regions), 4)
        self.assertEqual(plan.created(dom), 4)
        result = b.build()
        shared = result.domain_region(a, dom)
        self.assertEqual(shared.members, (a, a2))
        self.assertEqual(shared.size, 0x2000)
        self.assertTrue(inside(result, a, shared) and inside(result, a2, shared))
        self.assertNotEqual(result.address(a), result.address(a2))

    def test_size_sums_demand_and_alignment(self):
        dom = domain(min_region=0x2000)
        b = builder()
        lone = b.add_page(Page(space=b.phys, needs={dom: Need(cube(color="red"))}))
        small = b.add_page(Page(space=b.phys, needs={dom: Need(cube(color="green"), share="k")}))
        aligned = b.add_page(Page(space=b.phys, addr=AddrSpec(and_mask=~0xFFFF & (1 << 64) - 1), needs={dom: Need(cube(color="green"), share="k")}))
        sized = b.add_page(Page(space=b.phys, reserve_size=0x3000, needs={dom: Need(cube(color="green"), share="k", size=0x1000)}))
        plan = b.resolve_domains()
        self.assertEqual(plan.region_of(lone, dom).size, 0x2000)
        self.assertEqual(plan.region_of(small, dom).size, 0x20000)  # 0x1000 + 0x10000 + 0x1000, rounded up
        result = b.build()
        placed = result.domain_region(aligned, dom)
        self.assertEqual(result.address(aligned) % 0x10000, 0)
        for page in (small, aligned, sized):
            self.assertTrue(inside(result, page, placed))

    def test_qualifiers_separate_and_place_regions(self):
        dom = domain()
        b = builder()
        plain = b.add_page(Page(space=b.phys, needs={dom: Need(cube(color="green"), share="k")}))
        mmio = [b.add_page(Page(space=b.phys, addr=AddrSpec(qualifiers={RV.AddressQualifiers.ADDRESS_MMIO}), needs={dom: Need(cube(color="green"), share="k")})) for _ in range(2)]
        plan = b.resolve_domains()
        self.assertIsNot(plan.region_of(plain, dom), plan.region_of(mmio[0], dom))
        self.assertIs(plan.region_of(mmio[0], dom), plan.region_of(mmio[1], dom))
        self.assertEqual(plan.region_of(mmio[0], dom).region.qualifiers, {RV.AddressQualifiers.ADDRESS_MMIO})
        result = b.build()
        self.assertTrue(IO <= result.domain_region(mmio[0], dom).base < IO + 0x10000000)
        self.assertTrue(DRAM <= result.domain_region(plain, dom).base)

    def test_mapped_pages_in_any_space(self):
        dom = domain()
        b = builder()
        space = b.add_space(Space(paging_mode=SV39))
        va = b.add_page(Page(space=space, pagesize=S2MB))
        pa = b.add_page(Page(space=b.phys, pagesize=S2MB, needs={dom: Need(cube(color="green"), share="k")}))
        b.add_mapping(Mapping(src=va, dst=pa, pt_nodes={LEAF: PTNode(attrs=LEAF_NODE)}))
        linear = b.add_page(Page(space=space, needs={dom: Need(cube(color="red"))}))
        result = b.build()
        placed = result.domain_region(pa, dom)
        self.assertEqual(placed.size, 0x200000)
        self.assertTrue(inside(result, pa, placed, 0x200000))
        self.assertEqual(result.space(space).walk(result.address(va))[1], result.address(pa))
        self.assertTrue(inside(result, linear, result.domain_region(linear, dom)))


class BudgetAndErrorTest(unittest.TestCase):
    def _fail(self, dom, need):
        b = builder()
        page = b.add_page(Page(space=b.phys, needs={dom: need}))
        with self.assertRaises(DomainConflict) as raised:
            b.resolve_domains()
        error = raised.exception
        self.assertIs(error.member, page)
        self.assertIs(error.domain, dom)
        return error

    def test_budget_exhaustion(self):
        dom = domain(budget=1)
        b = builder()
        b.add_page(Page(space=b.phys, needs={dom: Need(cube(color="green"))}))
        b.add_page(Page(space=b.phys, needs={dom: Need(cube(color="red"))}))
        with self.assertRaises(DomainConflict) as raised:
            b.build()
        self.assertIs(raised.exception.failure, NeedFailure.EXHAUSTED)
        self.assertIn("color=red", str(raised.exception))

    def test_sharing_spends_one_entry(self):
        dom = domain(budget=1)
        b = builder()
        for _ in range(3):
            b.add_page(Page(space=b.phys, needs={dom: Need(cube(color="green"), share="k")}))
        self.assertEqual(b.resolve_domains().created(dom), 1)

    def test_self_contradictory_cube_names_the_field(self):
        error = self._fail(domain(), Need(cube(color="green", grade=())))
        self.assertIs(error.failure, NeedFailure.CONTRADICTION)
        self.assertEqual(error.fields, ("grade",))
        self.assertIn("contradicts itself on grade", str(error))

    def test_no_legal_label_names_the_field(self):
        error = self._fail(domain(), Need(cube(color="blue")))
        self.assertIs(error.failure, NeedFailure.NO_LABEL)
        self.assertEqual(error.fields, ("color",))
        self.assertIn("no legal label has the requested color", str(error))

    def test_no_legal_label_for_a_combination(self):
        error = self._fail(domain(), Need(cube(color="red", grade="high")))
        self.assertIs(error.failure, NeedFailure.NO_LABEL)
        self.assertEqual(error.fields, ())

    def test_error_names_the_consumer_labels(self):
        dom = domain(budget=0)
        b = builder()
        page = b.add_page(Page(space=b.phys, needs={dom: Need(cube(color="green"))}))
        with self.assertRaises(DomainConflict) as raised:
            b.resolve_domains()
        raised.exception.add_labels({page: "page P", dom: "the toy domain"})
        self.assertIn("page P needs color=green from the toy domain", str(raised.exception))


class JointAndExactTest(unittest.TestCase):
    def test_joint_region_is_in_both_domains_and_budgets(self):
        dom, other = domain(budget=1, hosts=(host(DRAM, 0x10000, label("green")),)), side(budget=1)
        b = builder()
        need = {dom: Need(cube(color="green"), share="k"), other: Need(SIDE.cube({"open": [True]}), share="k")}
        a = b.add_page(Page(space=b.phys, needs=need))
        a2 = b.add_page(Page(space=b.phys, needs=need))
        plan = b.resolve_domains()
        planned = plan.region_of(a, dom)
        self.assertIs(planned, plan.region_of(a, other))
        self.assertIs(planned, plan.region_of(a2, dom))
        self.assertTrue(planned.created)
        self.assertEqual(planned.labels, {dom: label("green"), other: SIDE.label({"open": True})})
        self.assertEqual((plan.created(dom), plan.created(other)), (1, 1))
        result = b.build()
        placed = result.domain_region(a, other)
        self.assertEqual(result.domain_regions(dom), result.domain_regions(other))
        self.assertTrue(inside(result, a, placed) and inside(result, a2, placed))

    def test_joint_region_needs_an_entry_in_each_domain(self):
        dom, other = domain(), side(budget=0)
        b = builder()
        b.add_page(Page(space=b.phys, needs={dom: Need(cube(color="green")), other: Need(SIDE.universe())}))
        with self.assertRaises(DomainConflict) as raised:
            b.resolve_domains()
        self.assertIs(raised.exception.domain, other)

    def test_exact_size_region(self):
        dom = domain(min_region=0x100)
        b = builder()
        page = b.add_page(Page(space=b.phys, span=Span(size=0x40, align=0x40), needs={dom: Need(cube(color="green"), exact_size=0x300, share="k")}))
        twin = b.add_page(Page(space=b.phys, span=Span(size=0x40, align=0x40), needs={dom: Need(cube(color="green"), exact_size=0x300, share="k")}))
        plan = b.resolve_domains()
        self.assertEqual(plan.kinds[page], MemberKind.SPAN_PAGE)
        self.assertIsNot(plan.region_of(page, dom), plan.region_of(twin, dom))
        result = b.build()
        placed = result.domain_region(page, dom)
        self.assertEqual(placed.size, 0x400)
        start, size = span_of(result, page)
        self.assertTrue(placed.base <= start and start + size <= placed.base + placed.size)

    def test_exact_size_takes_a_host_of_that_size_only(self):
        wrong, right = host(DRAM, 0x20000, label("green")), host(DRAM + 0x40000, 0x10000, label("green"))
        dom = domain(hosts=(wrong, right))
        b = builder()
        page = b.add_page(Page(space=b.phys, span=Span(size=0x40, align=0x40), needs={dom: Need(cube(color="green"), exact_size=0x10000)}))
        again = b.add_page(Page(space=b.phys, span=Span(size=0x40, align=0x40), needs={dom: Need(cube(color="green"), exact_size=0x10000)}))
        plan = b.resolve_domains()
        self.assertIs(plan.region_of(page, dom).host, right)
        self.assertTrue(plan.region_of(again, dom).created)
        result = b.build()
        start, size = span_of(result, page)
        self.assertTrue(right.region.base <= start and start + size <= right.region.base + 0x10000)

    def test_exact_in_one_domain_gives_a_region_per_domain(self):
        dom, other = domain(), side()
        b = builder()
        space = b.add_space(Space(paging_mode=SV39))
        va = b.add_page(Page(space=space))
        pa = b.add_page(
            Page(
                space=b.phys,
                span=Span(size=0x40, align=0x40),
                needs={dom: Need(cube(color="green"), exact_size=0x10000), other: Need(SIDE.cube({"open": [True]}), exact_size=0x100)},
            )
        )
        loose = b.add_page(Page(space=b.phys, span=Span(size=0x40, align=0x40), needs={dom: Need(cube(color="red"), share="k"), other: Need(SIDE.universe(), exact_size=0x200)}))
        b.add_mapping(Mapping(src=va, dst=pa, pt_nodes={LEAF: PTNode(attrs=LEAF_NODE)}))
        result = b.build()
        outer, inner = result.domain_region(pa, dom), result.domain_region(pa, other)
        self.assertEqual((outer.size, inner.size), (0x10000, 0x1000))
        start, size = span_of(result, pa)
        for placed in (outer, inner, result.domain_region(loose, dom)):
            self.assertEqual(len(placed.labels), 1)
        for placed in (outer, inner):
            self.assertTrue(placed.base <= start and start + size <= placed.base + placed.size)
        va_start, _size = span_of(result, va)
        self.assertEqual(result.space(space).walk(va_start)[1], start)
        loose_start, loose_size = span_of(result, loose)
        for placed in (result.domain_region(loose, dom), result.domain_region(loose, other)):
            self.assertTrue(placed.base <= loose_start and loose_start + loose_size <= placed.base + placed.size)


class FrameNeedsTest(unittest.TestCase):
    def _mapped(self, b, space, leaf_needs=None, node_needs=None, **pa_kw):
        va = b.add_page(Page(space=space))
        pa = b.add_page(Page(space=b.phys, **pa_kw))
        pt_nodes = {LEAF: PTNode(attrs=LEAF_NODE, needs=leaf_needs or {})}
        if node_needs:
            pt_nodes[1] = PTNode(needs=node_needs)
        b.add_mapping(Mapping(src=va, dst=pa, pt_nodes=pt_nodes))
        return va, pt_nodes

    def _frames(self, result, space, va):
        steps, _ = result.space(space).walk(result.address(va))
        return {step.level: step.pte_addr & ~0xFFF for step in steps}

    def test_frames_land_in_their_region(self):
        dom = domain()
        b = builder()
        space = b.add_space(Space(paging_mode=SV39))
        need = {dom: Need(cube(color="green"), size=0x1000, share="pt")}
        va, nodes = self._mapped(b, space, leaf_needs=need, node_needs=need)
        plan = b.resolve_domains()
        planned = plan.region_of(nodes[LEAF], dom)
        self.assertIs(planned, plan.region_of(nodes[1], dom))
        self.assertEqual(plan.kinds[nodes[1]], MemberKind.FRAME)
        self.assertEqual(planned.size, 0x4000)  # two frames plus one frame of slack, rounded up
        result = b.build()
        placed = result.domain_region(nodes[1], dom)
        self.assertEqual(placed.members, (nodes[LEAF], nodes[1]))
        frames = self._frames(result, space, va)
        for level in (0, 1):
            self.assertTrue(placed.base <= frames[level] < placed.base + placed.size, hex(frames[level]))
        self.assertFalse(placed.base <= frames[2] < placed.base + placed.size)

    def test_frames_do_not_share_a_page_region(self):
        dom = domain()
        b = builder()
        space = b.add_space(Space(paging_mode=SV39))
        _va, nodes = self._mapped(b, space, leaf_needs={dom: Need(cube(color="green"), size=0x1000, share="k")}, needs={dom: Need(cube(color="green"), share="k")})
        plan = b.resolve_domains()
        self.assertEqual(plan.created(dom), 2)

    def test_frame_host_must_lie_in_dram(self):
        outside, dram = host(IO, 0x10000, label("green")), host(DRAM + 0x100000, 0x10000, label("green"))
        dom = domain(hosts=(outside, dram))
        b = builder()
        space = b.add_space(Space(paging_mode=SV39))
        va, nodes = self._mapped(b, space, leaf_needs={dom: Need(cube(color="green"), size=0x1000)}, needs={dom: Need(cube(color="green"))})
        plan = b.resolve_domains()
        self.assertIs(plan.region_of(nodes[LEAF], dom).host, dram)
        result = b.build()
        pa = result.space(space).walk(result.address(va))[1]
        self.assertTrue(IO <= pa < IO + 0x10000)
        self.assertTrue(DRAM + 0x100000 <= self._frames(result, space, va)[0] < DRAM + 0x110000)

    def test_root_needs(self):
        dom = domain()
        b = builder()
        space = b.add_space(Space(paging_mode=SV39, root_needs={dom: Need(cube(color="green"), size=0x1000)}))
        self._mapped(b, space)
        result = b.build()
        placed = result.domain_region((space, None), dom)
        self.assertEqual(placed.members, ((space, None),))
        self.assertTrue(placed.base <= result.space(space).root_addr < placed.base + placed.size)

    def test_pinned_frame_page_is_a_frame_member(self):
        dom = domain(hosts=(host(IO, 0x10000, label("green")),))
        b = builder()
        space = b.add_space(Space(paging_mode=SV39))
        frame = Page(space=b.phys, needs={dom: Need(cube(color="green"), share="pt")})
        va = b.add_page(Page(space=space))
        pa = b.add_page(Page(space=b.phys))
        auto = PTNode(needs={dom: Need(cube(color="green"), size=0x1000, share="pt")})
        b.add_mapping(Mapping(src=va, dst=pa, pt_nodes={LEAF: PTNode(page=frame, attrs=LEAF_NODE), 1: auto}))
        b.add_page(frame)
        plan = b.resolve_domains()
        self.assertEqual(plan.kinds[frame], MemberKind.FRAME)
        self.assertIs(plan.region_of(frame, dom), plan.region_of(auto, dom))
        result = b.build()
        placed = result.domain_region(frame, dom)
        self.assertTrue(placed.created)
        self.assertTrue(inside(result, frame, placed))
        self.assertEqual(self._frames(result, space, va)[0], result.address(frame))

    def test_two_stage_frames_and_roots(self):
        dom = domain()
        b = builder()
        g_need = {dom: Need(cube(color="green"), size=0x1000, share="g")}
        gspace = b.add_space(Space(paging_mode=SV39, stage=Stage.G))
        vspace = b.add_space(Space(paging_mode=SV39, stage=Stage.VS, root_needs={dom: Need(cube(color="red"), size=0x1000)}, root_g_needs={0: g_need}))
        va = b.add_page(Page(space=vspace))
        hpa = Page(space=b.phys)
        g_node = PTNode(needs=g_need)
        vs_node = PTNode(page=PTGPage(pt_nodes={LEAF: g_node}), needs={dom: Need(cube(color="red"), size=0x1000, share="vs")})
        b.add_two_stage_mapping(va_page=va, hpa_page=hpa, gpa_space=gspace, attrs=dict(LEAF_NODE, u=1), vs_pagesize=S4KB, gstage_mode=SV39, pt_nodes={0: vs_node})
        result = b.build()
        root, vs, g = result.domain_region((vspace, None), dom), result.domain_region(vs_node, dom), result.domain_region(g_node, dom)
        self.assertIs(g, result.domain_region((vspace, 0), dom))
        self.assertEqual({placed.labels[dom] for placed in (root, vs)}, {label("red")})
        g_result = result.space(gspace)
        root_gpa = result.space(vspace).root_addr
        g_steps, root_hpa = g_result.walk(root_gpa)
        self.assertTrue(root.base <= root_hpa < root.base + root.size)
        self.assertTrue(g.base <= (g_steps[-1].pte_addr & ~0xFFF) < g.base + g.size)
        steps, _ = result.space(vspace).walk(result.address(va))
        leaf_table_gpa = steps[-1].pte_addr & ~0xFFF
        leaf_steps, leaf_table_hpa = g_result.walk(leaf_table_gpa)
        self.assertTrue(vs.base <= leaf_table_hpa < vs.base + vs.size)
        self.assertTrue(g.base <= (leaf_steps[-1].pte_addr & ~0xFFF) < g.base + g.size)


class JoinTest(unittest.TestCase):
    def test_join_rides_a_created_region_and_grows_it(self):
        dom = domain(hosts=(host(DRAM, 0x10000, label("red", "low")),))
        b = builder()
        space = b.add_space(Space(paging_mode=SV39))
        va = b.add_page(Page(space=space))
        hosted = b.add_page(Page(space=b.phys, needs={dom: Need(cube(color="red"))}))
        pa = b.add_page(Page(space=b.phys, needs={dom: Need(cube(color="green"))}))
        joiner = PTNode(attrs=LEAF_NODE, needs={dom: Need(SPACE.universe(), size=0x1000, join=True)})
        b.add_mapping(Mapping(src=va, dst=pa, pt_nodes={LEAF: joiner}))
        plan = b.resolve_domains()
        planned = plan.region_of(joiner, dom)
        self.assertIs(planned, plan.region_of(pa, dom))
        self.assertIsNot(planned, plan.region_of(hosted, dom))
        self.assertEqual((planned.members, planned.size, plan.created(dom)), ((pa, joiner), 0x4000, 1))
        result = b.build()
        placed = result.domain_region(joiner, dom)
        steps, _ = result.space(space).walk(result.address(va))
        self.assertTrue(placed.base <= steps[-1].pte_addr < placed.base + placed.size)
        self.assertTrue(inside(result, pa, placed))

    def test_join_without_a_satisfying_region_is_dropped(self):
        dom = domain()
        b = builder()
        space = b.add_space(Space(paging_mode=SV39, root_needs={dom: Need(cube(color="red"), size=0x1000, join=True)}))
        va = b.add_page(Page(space=space))
        pa = b.add_page(Page(space=b.phys, needs={dom: Need(cube(color="green"))}))
        exact = b.add_page(Page(space=b.phys, needs={dom: Need(cube(color="red"), exact_size=0x10000)}))
        mmio = b.add_page(Page(space=b.phys, addr=AddrSpec(qualifiers={RV.AddressQualifiers.ADDRESS_MMIO}), needs={dom: Need(cube(color="red"))}))
        b.add_mapping(Mapping(src=va, dst=pa, pt_nodes={LEAF: PTNode(attrs=LEAF_NODE)}))
        plan = b.resolve_domains()
        self.assertIsNone(plan.region_of((space, None), dom))
        result = b.build()
        self.assertIsNone(result.domain_region((space, None), dom))
        for page in (pa, exact, mmio):
            placed = result.domain_region(page, dom)
            self.assertFalse(placed.base <= result.space(space).root_addr < placed.base + placed.size)

    def test_join_picks_among_every_satisfying_region(self):
        picked = set()
        for seed in range(12):
            dom = domain()
            b = builder(seed)
            space = b.add_space(Space(paging_mode=SV39, root_needs={dom: Need(cube(color="green"), size=0x1000, join=True)}))
            va = b.add_page(Page(space=space))
            pages = [b.add_page(Page(space=b.phys, needs={dom: Need(cube(color=color))})) for color in ("green", "green", "red")]
            b.add_mapping(Mapping(src=va, dst=pages[0], pt_nodes={LEAF: PTNode(attrs=LEAF_NODE)}))
            plan = b.resolve_domains()
            picked.add(pages.index(plan.region_of((space, None), dom).members[0]))
        self.assertEqual(picked, {0, 1})


class DeclarationTest(unittest.TestCase):
    def test_identity_domain_takes_no_need(self):
        with self.assertRaises(TypeError):
            Page(space=Space(paging_mode=SV39), needs={AttrDomain(): Need(cube(color="green"))})

    def test_need_excludes_other_placement_modes(self):
        with self.assertRaises(ValueError):
            Page(space=Space(paging_mode=SV39), addr=AddrSpec(exact=0x1000), needs={domain(): Need(cube(color="green"))})

    def test_frame_need_gives_a_size_and_no_exact_size(self):
        dom = domain()
        with self.assertRaises(ValueError):
            PTNode(needs={dom: Need(cube(color="green"))})
        with self.assertRaises(ValueError):
            PTNode(needs={dom: Need(cube(color="green"), size=0x1000, exact_size=0x1000)})
        with self.assertRaises(ValueError):
            PTNode(needs={dom: Need(cube(color="green"), size=0x1000)}, within=(MemoryRegion(size=0x1000, base=DRAM),))
        with self.assertRaises(ValueError):
            Space(paging_mode=SV39, root_needs={dom: Need(cube(color="green"), size=0x1000)}, root_within=(MemoryRegion(size=0x1000, base=DRAM),))

    def test_domain_data_needs_a_label_space(self):
        with self.assertRaises(ValueError):
            AttrDomain(budget=1)
        with self.assertRaises(ValueError):
            Host(region=MemoryRegion(size=0x1000), label=label("green"))

    def test_join_and_plain_needs_do_not_mix(self):
        dom, other = domain(), side()
        b = builder()
        b.add_page(Page(space=b.phys, needs={dom: Need(cube(color="green"), join=True), other: Need(SIDE.universe())}))
        with self.assertRaises(ValueError):
            b.resolve_domains()


if __name__ == "__main__":
    unittest.main()
