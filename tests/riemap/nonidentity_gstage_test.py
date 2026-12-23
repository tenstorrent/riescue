# SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC
# SPDX-License-Identifier: Apache-2.0

"""Non-identity G-stage shapes a two-stage consumer needs: GPAs drawn independently of
HPAs, several G spaces, and a SINGLE-stage tree that mirrors the composed VS + G walk."""

import unittest

import riescue.lib.enums as RV
from riescue.lib.rand import RandNum
from riescue.riemap.builder import PageTableBuilder
from riescue.riemap.memory import Memory
from riescue.riemap.request import LEAF, AddrSpec, Mapping, OffsetFrom, Page, PTGPage, PTNode, SameAs, Space, Stage

SV39 = RV.RiscvPagingModes.SV39
SV48 = RV.RiscvPagingModes.SV48
SV57 = RV.RiscvPagingModes.SV57
S4KB = RV.RiscvPageSizes.S4KB
S2MB = RV.RiscvPageSizes.S2MB
DRAM = RV.AddressQualifiers.ADDRESS_DRAM
SEEDS = range(60)


def _memory():
    return Memory.from_dict({"dram": {"dram0": {"address": "0x80000000", "size": "0x80000000000000", "cacheable": True, "configurable": True}}})


def _attrs(**extra):
    return {"v": 1, "r": 1, "w": 1, "x": 1, "a": 1, "d": 1, **extra}


def _g_leaf():
    return {LEAF: PTNode(attrs=_attrs(u=1))}


def _vs_nodes(mode, pagesize):
    """Leaf bits plus a non-identity PTGPage on every VS level below the root."""
    leaf = RV.RiscvPageSizes.pt_leaf_level(pagesize)
    nodes = {level: PTNode(page=PTGPage(identity=False)) for level in range(leaf + 1, RV.RiscvPagingModes.max_levels(mode) - 1)}
    nodes[leaf] = PTNode(page=PTGPage(identity=False), attrs=_attrs())
    return nodes


def _size(pagesize):
    return RV.RiscvPageSizes.memory(pagesize)


def _vs_space(b, mode, g_space):
    """A VS space whose root GPA is a free draw backed by an independent HPA."""
    root_hpa = b.add_page(Page(space=b.phys, addr=AddrSpec(qualifiers={DRAM})))
    root_gpa = b.add_page(Page(space=g_space))
    b.add_mapping(Mapping(src=root_gpa, dst=root_hpa, pt_nodes=_g_leaf()))
    return b.add_space(Space(paging_mode=mode, stage=Stage.VS, root_frame=root_gpa)), root_gpa, root_hpa


class _Checks(unittest.TestCase):
    def assert_disjoint(self, spans, what):
        spans = sorted(spans)
        for (a, a_end, a_tag), (b, _b_end, b_tag) in zip(spans, spans[1:]):
            self.assertLessEqual(a_end, b, f"{what}: {a_tag} [0x{a:x}, 0x{a_end:x}) overlaps {b_tag} at 0x{b:x}")

    def gpa_spans(self, result, g_space, pages):
        """Declared GPA pages plus every synthesized frame GPA in ``g_space``."""
        spans = [(result.address(p), result.address(p) + _size(p.pagesize), f"page {i}") for i, p in enumerate(pages)]
        spans += [(f.gpa, f.gpa + _size(f.pagesize), "frame") for f in result.space(g_space).gstage_identities()]
        return spans

    def assert_two_stage(self, result, vs_space, g_space, va, gpa, hpa, offset=0):
        _s, walked_gpa = result.space(vs_space).walk(va + offset)
        self.assertEqual(walked_gpa, gpa + offset)
        _s, walked_hpa = result.space(g_space).walk(gpa + offset)
        self.assertEqual(walked_hpa, hpa + offset)

    def assert_tables_backed(self, result, vs_space, g_space):
        """Every VS table's input address (GPA) translates through G to its backing HPA."""
        for view in result.space(vs_space).tables():
            _s, backed = result.space(g_space).walk(view.input_base)
            self.assertEqual(backed, view.backing_addr, f"VS table GPA 0x{view.input_base:x}")


class TestMixedGpaDraws(_Checks):
    """SameAs-HPA GPAs, free GPAs, and non-identity frame GPAs share one isolated G pool."""

    def test_no_gpa_overlap_and_walks_resolve(self):
        for seed in SEEDS:
            with self.subTest(seed=seed):
                rng = RandNum(seed=seed)
                b = PageTableBuilder(rng=RandNum(seed=seed), memory=_memory())
                g = b.add_space(Space(paging_mode=SV39, stage=Stage.G))
                vs, root_gpa, _ = _vs_space(b, SV39, g)
                triples = []
                for i in range(24):
                    pagesize = S2MB if rng.random_in_range(0, 5) == 0 else S4KB
                    va = b.add_page(Page(space=vs, pagesize=pagesize))
                    hpa = b.add_page(Page(space=b.phys, pagesize=pagesize, addr=AddrSpec(qualifiers={DRAM})))
                    identity = i % 4 == 0
                    gpa = b.add_page(Page(space=g, pagesize=pagesize, addr=AddrSpec(relation=SameAs(hpa)) if identity else AddrSpec()))
                    b.add_mapping(Mapping(src=va, dst=gpa, pt_nodes=_vs_nodes(SV39, pagesize)))
                    b.add_mapping(Mapping(src=gpa, dst=hpa, pt_nodes=_g_leaf()))
                    triples.append((va, gpa, hpa, identity))
                result = b.build()

                gpas = [gpa for _va, gpa, _hpa, _id in triples] + [root_gpa]
                self.assert_disjoint(self.gpa_spans(result, g, gpas), f"seed {seed} GPA")
                for va, gpa, hpa, identity in triples:
                    if identity:
                        self.assertEqual(result.address(gpa), result.address(hpa))
                    self.assert_two_stage(result, vs, g, result.address(va), result.address(gpa), result.address(hpa), offset=0x123)
                self.assert_tables_backed(result, vs, g)
                frames = list(result.space(g).gstage_identities())
                self.assertTrue(frames)
                self.assertTrue(any(f.gpa != f.hpa for f in frames))


class TestCrossGSpaceSameAs(_Checks):
    """A GPA in g1 pinned SameAs a GPA in g0."""

    def test_switch_hgatp_same_gpa_different_hpa(self):
        # One VS tree walked under g0 and g1: the root and every PTGPage frame GPA
        # resolve in both G trees, the data GPA maps to a different HPA in each.
        for seed in SEEDS:
            with self.subTest(seed=seed):
                b = PageTableBuilder(rng=RandNum(seed=seed), memory=_memory())
                g0 = b.add_space(Space(paging_mode=SV39, stage=Stage.G))
                g1 = b.add_space(Space(paging_mode=SV39, stage=Stage.G))
                root_hpa = b.add_page(Page(space=b.phys, addr=AddrSpec(qualifiers={DRAM})))
                root0 = b.add_page(Page(space=g0))
                root1 = b.add_page(Page(space=g1, addr=AddrSpec(relation=SameAs(root0))))
                b.add_mapping(Mapping(src=root0, dst=root_hpa, pt_nodes=_g_leaf()))
                b.add_mapping(Mapping(src=root1, dst=root_hpa, pt_nodes=_g_leaf()))
                vs = b.add_space(Space(paging_mode=SV39, stage=Stage.VS, root_frame=root0))
                pairs = []
                for _ in range(8):
                    va = b.add_page(Page(space=vs))
                    gpa0 = b.add_page(Page(space=g0))
                    gpa1 = b.add_page(Page(space=g1, addr=AddrSpec(relation=SameAs(gpa0))))
                    hpa0 = b.add_page(Page(space=b.phys))
                    hpa1 = b.add_page(Page(space=b.phys))
                    nodes = _vs_nodes(SV39, S4KB)
                    b.add_mapping(Mapping(src=va, dst=gpa0, pt_nodes=nodes))
                    b.add_mapping(Mapping(src=va, dst=gpa1, pt_nodes=nodes))
                    b.add_mapping(Mapping(src=gpa0, dst=hpa0, pt_nodes=_g_leaf()))
                    b.add_mapping(Mapping(src=gpa1, dst=hpa1, pt_nodes=_g_leaf()))
                    pairs.append((va, gpa0, gpa1, hpa0, hpa1))
                result = b.build()

                self.assertEqual(result.address(root0), result.address(root1))
                for va, gpa0, gpa1, hpa0, hpa1 in pairs:
                    self.assertEqual(result.address(gpa0), result.address(gpa1))
                    self.assertNotEqual(result.address(hpa0), result.address(hpa1))
                    self.assert_two_stage(result, vs, g0, result.address(va), result.address(gpa0), result.address(hpa0))
                    self.assert_two_stage(result, vs, g1, result.address(va), result.address(gpa1), result.address(hpa1))
                self.assert_tables_backed(result, vs, g0)
                self.assert_tables_backed(result, vs, g1)
                for g, gpas in ((g0, [p[1] for p in pairs] + [root0]), (g1, [p[2] for p in pairs] + [root1])):
                    self.assert_disjoint(self.gpa_spans(result, g, gpas), f"seed {seed} GPA")

    def test_two_vs_spaces_share_gpa_across_gstages(self):
        # vs0 under g0 and vs1 under g1 share one page: its g1 GPA is SameAs its g0 GPA
        # and both G trees map it to the one shared HPA.
        for seed in SEEDS:
            with self.subTest(seed=seed):
                b = PageTableBuilder(rng=RandNum(seed=seed), memory=_memory())
                g0 = b.add_space(Space(paging_mode=SV39, stage=Stage.G))
                g1 = b.add_space(Space(paging_mode=SV48, stage=Stage.G))
                vs0, r0, _ = _vs_space(b, SV39, g0)
                vs1, r1, _ = _vs_space(b, SV48, g1)
                shared = []
                for _ in range(6):
                    va0 = b.add_page(Page(space=vs0))
                    va1 = b.add_page(Page(space=vs1, addr=AddrSpec(relation=SameAs(va0))))
                    gpa0 = b.add_page(Page(space=g0))
                    gpa1 = b.add_page(Page(space=g1, addr=AddrSpec(relation=SameAs(gpa0))))
                    hpa = b.add_page(Page(space=b.phys))
                    b.add_mapping(Mapping(src=va0, dst=gpa0, pt_nodes=_vs_nodes(SV39, S4KB)))
                    b.add_mapping(Mapping(src=va1, dst=gpa1, pt_nodes=_vs_nodes(SV48, S4KB)))
                    b.add_mapping(Mapping(src=gpa0, dst=hpa, pt_nodes=_g_leaf()))
                    b.add_mapping(Mapping(src=gpa1, dst=hpa, pt_nodes=_g_leaf()))
                    shared.append((va0, gpa0, gpa1, hpa))
                result = b.build()

                for va0, gpa0, gpa1, hpa in shared:
                    gpa = result.address(gpa0)
                    self.assertEqual(result.address(gpa1), gpa)
                    self.assert_two_stage(result, vs0, g0, result.address(va0), gpa, result.address(hpa))
                    self.assert_two_stage(result, vs1, g1, result.address(va0), gpa, result.address(hpa))
                self.assert_disjoint(self.gpa_spans(result, g0, [p[1] for p in shared] + [r0]), f"seed {seed} g0")
                self.assert_disjoint(self.gpa_spans(result, g1, [p[2] for p in shared] + [r1]), f"seed {seed} g1")


class TestSingleVsTwoGBuild(_Checks):
    """SINGLE + two VS spaces, each bound to its own G space, all non-identity."""

    def test_combined_build(self):
        for seed in SEEDS:
            with self.subTest(seed=seed):
                b = PageTableBuilder(rng=RandNum(seed=seed), memory=_memory())
                hs = b.add_space(Space(paging_mode=SV39))
                g0 = b.add_space(Space(paging_mode=SV39, stage=Stage.G))
                g1 = b.add_space(Space(paging_mode=SV48, stage=Stage.G))
                vs0, r0_gpa, r0_hpa = _vs_space(b, SV39, g0)
                vs1, r1_gpa, r1_hpa = _vs_space(b, SV48, g1)
                single = []
                for _ in range(8):
                    va = b.add_page(Page(space=hs))
                    pa = b.add_page(Page(space=b.phys))
                    b.add_mapping(Mapping(src=va, dst=pa, pt_nodes={LEAF: PTNode(attrs=_attrs())}))
                    single.append((va, pa))
                guests = []
                for vs, g, mode in ((vs0, g0, SV39), (vs1, g1, SV48)):
                    for _ in range(8):
                        va = b.add_page(Page(space=vs))
                        gpa = b.add_page(Page(space=g))
                        hpa = b.add_page(Page(space=b.phys))
                        b.add_mapping(Mapping(src=va, dst=gpa, pt_nodes=_vs_nodes(mode, S4KB)))
                        b.add_mapping(Mapping(src=gpa, dst=hpa, pt_nodes=_g_leaf()))
                        guests.append((vs, g, va, gpa, hpa))
                result = b.build()

                for va, pa in single:
                    self.assertEqual(result.space(hs).walk(result.address(va))[1], result.address(pa))
                for vs, g, va, gpa, hpa in guests:
                    self.assert_two_stage(result, vs, g, result.address(va), result.address(gpa), result.address(hpa))
                for vs, g, r_gpa, r_hpa in ((vs0, g0, r0_gpa, r0_hpa), (vs1, g1, r1_gpa, r1_hpa)):
                    self.assertEqual(result.space(vs).root_addr, result.address(r_gpa))
                    root_view = next(result.space(vs).tables())
                    self.assertEqual(root_view.input_base, result.address(r_gpa))
                    self.assertEqual(root_view.backing_addr, result.address(r_hpa))
                    self.assert_tables_backed(result, vs, g)
                    self.assertTrue(any(v.input_base != v.backing_addr for v in result.space(vs).tables()))
                for space in (hs, g0, g1):
                    for view in result.space(space).tables():
                        self.assertEqual(view.input_base, view.backing_addr)
                # Every HPA RieMap placed (pages, VS + G + SINGLE table frames) is disjoint.
                self.assert_disjoint([(s, e, "phys") for s, e in result.physical_intervals()], f"seed {seed} HPA")


class TestHsMirror(_Checks):
    """A SINGLE tree whose leaves reproduce the composed VS + G translation."""

    def test_mirror_finer_than_vs_leaf(self):
        # VS 2 MiB leaf over four 4 KiB G leaves, each backed by an unrelated HPA. The
        # mirror is four 4 KiB SINGLE pages at the VS VA (+k*4K), each mapped to the HPA
        # behind the matching G leaf.
        pieces = 4
        for seed in SEEDS:
            with self.subTest(seed=seed):
                b = PageTableBuilder(rng=RandNum(seed=seed), memory=_memory())
                hs = b.add_space(Space(paging_mode=SV39))
                g = b.add_space(Space(paging_mode=SV39, stage=Stage.G))
                vs, _, _ = _vs_space(b, SV39, g)
                va = b.add_page(Page(space=vs, pagesize=S2MB))
                gpa0 = b.add_page(Page(space=g))
                b.add_mapping(Mapping(src=va, dst=gpa0, pt_nodes=_vs_nodes(SV39, S2MB)))
                gpas = [gpa0] + [b.add_page(Page(space=g, addr=AddrSpec(relation=OffsetFrom(gpa0, k * 0x1000)))) for k in range(1, pieces)]
                hpas = [b.add_page(Page(space=b.phys)) for _ in range(pieces)]
                mirrors = []
                for k, (gpa, hpa) in enumerate(zip(gpas, hpas)):
                    b.add_mapping(Mapping(src=gpa, dst=hpa, pt_nodes=_g_leaf()))
                    rel = SameAs(va) if k == 0 else OffsetFrom(va, k * 0x1000)
                    mirror = b.add_page(Page(space=hs, addr=AddrSpec(relation=rel)))
                    b.add_mapping(Mapping(src=mirror, dst=hpa, pt_nodes={LEAF: PTNode(attrs=_attrs())}))
                    mirrors.append(mirror)
                others = [b.add_page(Page(space=hs)) for _ in range(6)]
                for other in others:
                    b.add_mapping(Mapping(src=other, dst=b.add_page(Page(space=b.phys)), pt_nodes={LEAF: PTNode(attrs=_attrs())}))
                result = b.build()

                base = result.address(va)
                self.assertEqual(result.address(gpa0) % _size(S2MB), 0)
                for k, hpa in enumerate(hpas):
                    addr = base + k * 0x1000 + 0x234
                    _s, gpa = result.space(vs).walk(addr)
                    _s, two_stage = result.space(g).walk(gpa)
                    _s, mirrored = result.space(hs).walk(addr)
                    self.assertEqual(two_stage, result.address(hpa) + 0x234)
                    self.assertEqual(mirrored, two_stage)
                hs_pages = mirrors + others
                self.assert_disjoint([(result.address(p), result.address(p) + 0x1000, i) for i, p in enumerate(hs_pages)], f"seed {seed} HS VA")

    def test_bare_vs_mirror(self):
        # Bare VS: the guest's VA is the GPA. The mirror page is SameAs the G-space page
        # and maps that VA straight to the HPA behind it.
        for seed in SEEDS:
            with self.subTest(seed=seed):
                b = PageTableBuilder(rng=RandNum(seed=seed), memory=_memory())
                hs = b.add_space(Space(paging_mode=SV39))
                g = b.add_space(Space(paging_mode=SV39, stage=Stage.G))
                triples = []
                for i in range(12):
                    pagesize = S2MB if i % 5 == 0 else S4KB
                    gpa = b.add_page(Page(space=g, pagesize=pagesize))
                    hpa = b.add_page(Page(space=b.phys, pagesize=pagesize))
                    b.add_mapping(Mapping(src=gpa, dst=hpa, pt_nodes=_g_leaf()))
                    mirror = b.add_page(Page(space=hs, pagesize=pagesize, addr=AddrSpec(relation=SameAs(gpa))))
                    b.add_mapping(Mapping(src=mirror, dst=hpa, pt_nodes={LEAF: PTNode(attrs=_attrs())}))
                    triples.append((gpa, hpa, mirror))
                others = [b.add_page(Page(space=hs)) for _ in range(6)]
                for other in others:
                    b.add_mapping(Mapping(src=other, dst=b.add_page(Page(space=b.phys)), pt_nodes={LEAF: PTNode(attrs=_attrs())}))
                result = b.build()

                for gpa, hpa, mirror in triples:
                    addr = result.address(gpa)
                    self.assertEqual(result.address(mirror), addr)
                    self.assertLess(addr, 1 << RV.RiscvPagingModes.linear_addr_bits(SV39) - 1, "mirror VA must be canonical-low")
                    self.assertEqual(result.space(g).walk(addr + 0x10)[1], result.address(hpa) + 0x10)
                    self.assertEqual(result.space(hs).walk(addr + 0x10)[1], result.address(hpa) + 0x10)
                spans = [(result.address(m), result.address(m) + _size(m.pagesize), "mirror") for _g, _h, m in triples]
                spans += [(result.address(p), result.address(p) + 0x1000, "other") for p in others]
                self.assert_disjoint(spans, f"seed {seed} HS VA")


class TestGpaGeometry(_Checks):
    def test_sv57_gpas_fit_a_pte_ppn(self):
        # A VS PTE PPN encodes at most a 56-bit GPA, narrower than the sv57 G-stage input.
        for seed in range(20):
            with self.subTest(seed=seed):
                b = PageTableBuilder(rng=RandNum(seed=seed), memory=_memory())
                g = b.add_space(Space(paging_mode=SV57, stage=Stage.G))
                vs, root_gpa, _ = _vs_space(b, SV57, g)
                gpas = [root_gpa]
                for _ in range(8):
                    va = b.add_page(Page(space=vs))
                    gpa = b.add_page(Page(space=g))
                    hpa = b.add_page(Page(space=b.phys, addr=AddrSpec(qualifiers={DRAM})))
                    b.add_mapping(Mapping(src=va, dst=gpa, pt_nodes=_vs_nodes(SV57, S4KB)))
                    b.add_mapping(Mapping(src=gpa, dst=hpa, pt_nodes=_g_leaf()))
                    gpas.append(gpa)
                result = b.build()
                for start, _end, tag in self.gpa_spans(result, g, gpas):
                    self.assertLess(start, 1 << 56, f"{tag} GPA 0x{start:x}")
                for view in result.space(vs).tables():
                    for entry in view.entries:
                        self.assertEqual((entry.value >> 54) & 0x7F, 0, f"VS PTE 0x{entry.value:x} sets reserved bits")
                self.assert_tables_backed(result, vs, g)

    def test_gpa_alignment_coarser_than_gstage_leaf(self):
        # The G leaf is 4 KiB but the consumer asks for a 2 MiB-aligned GPA (and HPA).
        mask = ~(_size(S2MB) - 1) & 0xFFFFFFFFFFFFFFFF
        for seed in SEEDS:
            with self.subTest(seed=seed):
                b = PageTableBuilder(rng=RandNum(seed=seed), memory=_memory())
                g = b.add_space(Space(paging_mode=SV39, stage=Stage.G))
                vs, _, _ = _vs_space(b, SV39, g)
                triples = []
                for _ in range(6):
                    va = b.add_page(Page(space=vs, addr=AddrSpec(and_mask=mask)))
                    gpa = b.add_page(Page(space=g, addr=AddrSpec(and_mask=mask)))
                    hpa = b.add_page(Page(space=b.phys, addr=AddrSpec(and_mask=mask)))
                    b.add_mapping(Mapping(src=va, dst=gpa, pt_nodes=_vs_nodes(SV39, S4KB)))
                    b.add_mapping(Mapping(src=gpa, dst=hpa, pt_nodes=_g_leaf()))
                    triples.append((va, gpa, hpa))
                result = b.build()
                for va, gpa, hpa in triples:
                    for page in (va, gpa, hpa):
                        self.assertEqual(result.address(page) % _size(S2MB), 0)
                    self.assert_two_stage(result, vs, g, result.address(va), result.address(gpa), result.address(hpa))

    def test_contiguous_gpa_block(self):
        # A 16 x 4 KiB block, 64 KiB-aligned and contiguous in VA, GPA and HPA, chained
        # by OffsetFrom from each domain's base page.
        count = 16
        mask = ~0xFFFF & 0xFFFFFFFFFFFFFFFF
        for seed in SEEDS:
            with self.subTest(seed=seed):
                b = PageTableBuilder(rng=RandNum(seed=seed), memory=_memory())
                g = b.add_space(Space(paging_mode=SV39, stage=Stage.G))
                vs, root_gpa, _ = _vs_space(b, SV39, g)
                va0 = b.add_page(Page(space=vs, addr=AddrSpec(and_mask=mask)))
                gpa0 = b.add_page(Page(space=g, addr=AddrSpec(and_mask=mask)))
                hpa0 = b.add_page(Page(space=b.phys, addr=AddrSpec(and_mask=mask)))
                chain = [(va0, gpa0, hpa0)]
                for k in range(1, count):
                    chain.append(tuple(b.add_page(Page(space=base.space, addr=AddrSpec(relation=OffsetFrom(base, k * 0x1000)))) for base in (va0, gpa0, hpa0)))
                loose = [b.add_page(Page(space=g)) for _ in range(8)]
                for va, gpa, hpa in chain:
                    b.add_mapping(Mapping(src=va, dst=gpa, pt_nodes=_vs_nodes(SV39, S4KB)))
                    b.add_mapping(Mapping(src=gpa, dst=hpa, pt_nodes=_g_leaf()))
                for gpa in loose:
                    b.add_mapping(Mapping(src=gpa, dst=b.add_page(Page(space=b.phys)), pt_nodes=_g_leaf()))
                result = b.build()

                bases = [result.address(p) for p in chain[0]]
                for base in bases:
                    self.assertEqual(base % 0x10000, 0)
                for k, (va, gpa, hpa) in enumerate(chain):
                    self.assertEqual([result.address(p) for p in (va, gpa, hpa)], [base + k * 0x1000 for base in bases])
                    self.assert_two_stage(result, vs, g, result.address(va), result.address(gpa), result.address(hpa))
                self.assert_disjoint(self.gpa_spans(result, g, [p[1] for p in chain] + loose + [root_gpa]), f"seed {seed} GPA")


class TestBareVsSplitChain(_Checks):
    """Bare VS with GPA != HPA: a guest chain anchored on a fixed PHYS page plus G shadows."""

    def test_guest_chain_anchored_on_phys(self):
        # A fixed PHYS block at reset_pc holds M pages; the guest chain's GPAs continue it
        # (G pages OffsetFrom the PHYS anchor) over free HPAs. A bare G shadow SameAs the
        # PHYS anchor keeps free GPAs off the M pages' addresses.
        reset_pc, m_pages, chain_pages = 0x8000_0000, 4, 8
        for seed in SEEDS:
            with self.subTest(seed=seed):
                b = PageTableBuilder(rng=RandNum(seed=seed), memory=_memory())
                g = b.add_space(Space(paging_mode=SV39, stage=Stage.G))
                runtime = b.add_page(Page(space=b.phys, addr=AddrSpec(exact=reset_pc), reserve_size=(m_pages + chain_pages) * 0x1000))
                m_tail = b.add_page(Page(space=b.phys, addr=AddrSpec(relation=OffsetFrom(runtime, (m_pages - 1) * 0x1000))))
                b.add_page(Page(space=g, addr=AddrSpec(relation=SameAs(runtime)), reserve_size=m_pages * 0x1000))
                gpa0 = b.add_page(Page(space=g, addr=AddrSpec(relation=OffsetFrom(runtime, m_pages * 0x1000)), reserve_size=chain_pages * 0x1000))
                hpa0 = b.add_page(Page(space=b.phys, addr=AddrSpec(qualifiers={DRAM}), reserve_size=chain_pages * 0x1000))
                chain = [(gpa0, hpa0)]
                for k in range(1, chain_pages):
                    chain.append(tuple(b.add_page(Page(space=base.space, addr=AddrSpec(relation=OffsetFrom(base, k * 0x1000)))) for base in (gpa0, hpa0)))
                # M page past the guest chain, in the PHYS block.
                m_after = b.add_page(Page(space=b.phys, addr=AddrSpec(relation=OffsetFrom(runtime, (m_pages + chain_pages - 1) * 0x1000))))
                for gpa, hpa in chain:
                    b.add_mapping(Mapping(src=gpa, dst=hpa, pt_nodes=_g_leaf()))
                loose = []
                for _ in range(16):
                    # Near reset_pc, so the shadow and chain are what keep these out.
                    gpa = b.add_page(Page(space=g, addr=AddrSpec(and_mask=0x800FF000, or_mask=reset_pc)))
                    hpa = b.add_page(Page(space=b.phys, addr=AddrSpec(qualifiers={DRAM})))
                    b.add_mapping(Mapping(src=gpa, dst=hpa, pt_nodes=_g_leaf()))
                    loose.append((gpa, hpa))
                result = b.build()

                block_end = reset_pc + (m_pages + chain_pages) * 0x1000
                self.assertEqual(result.address(m_tail), reset_pc + (m_pages - 1) * 0x1000)
                self.assertEqual(result.address(m_after), block_end - 0x1000)
                for k, (gpa, hpa) in enumerate(chain):
                    self.assertEqual(result.address(gpa), reset_pc + (m_pages + k) * 0x1000)
                    self.assertEqual(result.address(hpa), result.address(hpa0) + k * 0x1000)
                    self.assertEqual(result.space(g).walk(result.address(gpa) + 0x10)[1], result.address(hpa) + 0x10)
                self.assertFalse(reset_pc <= result.address(hpa0) < block_end, "guest HPA inside the PHYS block")
                for gpa, hpa in loose:
                    addr = result.address(gpa)
                    self.assertFalse(reset_pc <= addr < block_end, f"seed {seed}: free GPA 0x{addr:x} inside the shadowed block")
                    self.assertFalse(reset_pc <= result.address(hpa) < block_end)
                    self.assertEqual(result.space(g).walk(addr)[1], result.address(hpa))
                self.assert_disjoint(self.gpa_spans(result, g, [p for p, _h in chain + loose]), f"seed {seed} GPA")


if __name__ == "__main__":
    unittest.main()
