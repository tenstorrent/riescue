# SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC
# SPDX-License-Identifier: Apache-2.0

"""Drive the riemap builder from a real RiescueD parse and check the allocation.

This *runs* the build through :func:`build_page_tables` -- the composition seam wired
into ``generate()`` -- and checks the resulting allocation is internally consistent:
every translated name resolves to an address, page relations hold (aliases share a
physical page, linked children sit at parent+offset), physical spans do not overlap,
and PMA region members land inside their placed region.

It stops short of populating the pool / emitting assembly; it validates the
builder-driven allocation in isolation.
"""

import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import riescue.lib.enums as RV
from riescue.lib.rand import RandNum
from riescue.dtest_framework.generator.generator import Generator
from riescue.dtest_framework.generator.pt_request_builder import SectionSpec, _Placement, build_page_tables, pte_root_target, _root_entry_span
from riescue.dtest_framework.pool import Pool
from riescue.dtest_framework.parser import Parser, pte_key_name
from riescue.dtest_framework.config import FeatMgr
from tests.dtest_framework.generator.featmgr_mock import wire_allocated_section_pages
from riescue.dtest_framework.lib.discrete_test import DiscreteTest
from riescue.dtest_framework.lib.pma import PmaInfo
from riescue.dtest_framework.lib.pma.attrs import AmoClass, PmaKind, RsrvClass
from riescue.dtest_framework.lib.pma.request import PmaUnsupportedError
from riescue.dtest_framework.lib.pma.tt_pmacfg import tt_entries
from riescue.riemap import resolve
from riescue.riemap.errors import AllocationConflict, FailureKind
from riescue.riemap.memory import CustomRange, Memory, DramRange
from riescue.riemap.request import Page, Stage

_TESTS = Path(__file__).resolve().parents[3] / "riescue" / "dtest_framework" / "tests"


def _featmgr(paging_mode=RV.RiscvPagingModes.SV39, paging_g_mode=RV.RiscvPagingModes.DISABLE, env=RV.RiscvTestEnv.TEST_ENV_BARE_METAL):
    fm = MagicMock(spec=FeatMgr)
    fm.pmp_granule = 4
    fm.memory = Memory(dram_ranges=(DramRange(start=0x80000000, size=0x100000000, name="dram"),))
    fm.cpu_config = None
    fm.addrgen_limit_indices = False
    fm.addrgen_limit_way_predictor_multihit = False
    fm.feature = MagicMock()
    fm.feature.is_enabled = MagicMock(return_value=True)
    fm.num_cpus = 1
    fm.hart_ids = None
    fm.get_hart_ids.return_value = [0]
    fm.discontiguous_hartids.return_value = False
    fm.paging_mode = paging_mode
    fm.paging_g_mode = paging_g_mode
    fm.env = env
    fm.xlen = RV.Xlen.XLEN64
    fm.enable_pma_randomization = False
    fm.pma_random_regions = 8
    fm.pma_random_mask_pct = 25
    fm.pma_carveout_mask_pct = 0
    fm.pte_in_pma_pct = 0
    fm.user_programmable_pmacfg = 0
    fm.needs_pma = False
    fm.pma_entries = tt_entries()
    fm.configure_mock(bringup_pagetables=False)
    fm.private_maps = False
    fm.reserve_partial_phys_memory = False
    fm.physical_addr_bits = 56
    fm.priv_mode = RV.RiscvPrivileges.SUPER
    fm.pbmt_ncio = False
    fm.all_4kb_pages = False
    fm.svadu = False
    fm.secure_mode = RV.RiscvSecureModes.NON_SECURE
    fm.secure_pt_probability = 0
    fm.secure_access_probability = 0
    fm.setup_pmp = True
    fm.pmp_catchall = True
    fm.num_pmp_entries = 64
    fm.runtime_address_ranges = []
    wire_allocated_section_pages(fm)
    return fm


def _secure_memory() -> Memory:
    return Memory.from_dict(
        {
            "dram": {
                "normal": {"address": "0x80000000", "size": "0x3ffff80000000", "cacheable": True, "configurable": True},
                "secure": {"address": "0x4000000000000", "size": "0x4000000000000", "cacheable": True, "configurable": True, "secure": True},
            }
        }
    )


def _featmgr_custom(**kw):
    """A featmgr carrying the test_custom_mem.s custom regions (mmap.custom)."""
    fm = _featmgr(**kw)
    fm.memory = Memory(
        dram_ranges=(DramRange(start=0x80000000, size=0x100000000, name="dram"),),
        custom_ranges=(
            CustomRange(name="probe_buf", start=0x60000000, size=0x1000000),
            CustomRange(name="probe_buf_io", start=0x9C00000, size=0x10000),
            CustomRange(name="probe_buf_rw", start=0x61000000, size=0x100000),
            CustomRange(name="probe_buf_ro", start=0x62000000, size=0x100000),
        ),
    )
    return fm


def _prepare(test_path: Path, fm):
    """Parse and resolve pagesizes up front; return the generator and its pool."""
    pool = Pool()
    pool.discrete_tests["dummy"] = DiscreteTest(name="dummy", priv=RV.RiscvPrivileges.MACHINE)
    Parser(test_path, pool).parse()
    gen = Generator(RandNum(seed=1), pool, fm)
    gen.process_raw_parsed_page_mappings()
    gen.add_page_maps()
    # Pagesize policy stays in RiescueD and is resolved up front (the switch runs
    # this pass before translating; the translator reads the resolved fields).
    for ppm in pool.get_parsed_page_mappings().values():
        gen.randomize_pagesize(ppm)
    return gen, pool


def _build(test_path: Path, fm):
    """Parse, resolve pagesizes up front, then drive the riemap builder."""
    gen, pool = _prepare(test_path, fm)
    result, translation = build_page_tables(pool, fm, RandNum(seed=1))
    return result, translation


def _build_and_readback(test_path: Path, fm):
    """As :func:`_build`, plus the pool read-back ``generate()`` performs next."""
    gen, pool = _prepare(test_path, fm)
    result, translation = build_page_tables(pool, fm, RandNum(seed=1))
    gen._readback_allocation(result, translation)
    return pool, result, translation


def _spans_overlap(spans):
    ordered = sorted(spans)
    for (_, e1), (s2, _) in zip(ordered, ordered[1:]):
        if s2 < e1:
            return True
    return False


class TestBuildDriver(unittest.TestCase):
    def _check_consistent(self, test_path: Path, fm):
        result, translation = _build(test_path, fm)

        # Every mapped page resolves to a concrete VA and PA.
        # A linked child (OffsetFrom the parent, on the source page's own addr) and a
        # bare-VS/g-stage identity page deliberately sit inside their anchor's reserved
        # span; skip those (the source page's own relation shows it). A cross-map/alias
        # share instead ties the PA on an unnamed *destination* page, invisible from the
        # source alone -- rather than trying to detect that structurally, dedupe by the
        # resolved PA value itself: two spans starting at the exact same address are
        # always legitimate sharing, never the overlap bug this guards against.
        #
        # ``page`` here is the SOURCE/VA-side declaration -- its own ``reserve_size`` is
        # the *linear*-side reservation (e.g. a modify_pt page widens its VA span to
        # isolate its own PT nodes, independent of its physical footprint), not the PA
        # span. The destination page (holding the real physical reservation) isn't named
        # by ``Translation``, so use the leaf's actual pagesize -- the true minimum
        # physical footprint every real leaf occupies -- to bound the physical check.
        reserved_by_pa: dict = {}
        for page in translation.page_names:
            va, pa = result.address_of(page)
            self.assertIsNotNone(va, f"{translation.page_names[page]} VA unresolved")
            self.assertIsNotNone(pa, f"{translation.page_names[page]} PA unresolved")
            if page.addr.relation is not None:
                continue
            reserved = RV.RiscvPageSizes.memory(page.pagesize)
            reserved_by_pa[pa] = max(reserved_by_pa.get(pa, 0), reserved)
        pa_spans = [(pa, pa + reserved) for pa, reserved in reserved_by_pa.items()]
        self.assertFalse(_spans_overlap(pa_spans), f"physical spans overlap in {test_path.name}")

        # Every bare address resolves.
        for page, name in translation.addr_names.items():
            self.assertIsNotNone(result.address(page), f"{name} unresolved")

    def _check_region_members_inside(self, test_path: Path, fm):
        # Every custom_region page lands inside its declared region.
        result, translation = _build(test_path, fm)
        self.assertTrue(translation.page_regions, "expected region-constrained pages")
        for page, region in translation.page_regions.items():
            base = result.region_base(region)
            addr = result.address(page)
            self.assertTrue(base <= addr < base + region.size, f"page outside its region [0x{base:x}, 0x{base + region.size:x})")

    def _check_need_members_inside(self, result, translation):
        # Every page with a pma_* / pmp_* need lands inside the region serving it.
        pages = [member for member in translation.need_owners if isinstance(member, Page)]
        self.assertTrue(pages, "expected pages with pma_* / pmp_* needs")
        for page in pages:
            for domain in page.needs:
                placed = result.domain_region(page, domain)
                assert placed is not None, f"{translation.need_owners[page].name} has no region"
                span = result.span_of(page)
                addr = result.address(page) if span is None else span[0]
                self.assertTrue(placed.base <= addr < placed.base + placed.size, f"page outside its region [0x{placed.base:x}, 0x{placed.base + placed.size:x})")

    def test_explicit_lin_phys_pairs(self):
        self._check_consistent(_TESTS / "test_macros.s", _featmgr())

    def test_random_fixed_linked(self):
        self._check_consistent(_TESTS / "bfs.s", _featmgr())

    def test_user_page_maps_and_fanout(self):
        self._check_consistent(_TESTS / "skip_instr.s", _featmgr())

    def test_two_stage(self):
        self._check_consistent(_TESTS / "test_vs.s", _featmgr(paging_g_mode=RV.RiscvPagingModes.SV39, env=RV.RiscvTestEnv.TEST_ENV_VIRTUALIZED))

    def test_bare_os_map_with_enabled_private_maps_two_stage(self):
        # map_os bare-VS (guest walks hgatp directly) while user page_maps run enabled
        # VS modes: a page shared into both kinds targets the bare owner's GPA-domain
        # page directly -- the bare owner has no separate __gpa page to reference.
        fm = _featmgr(paging_mode=RV.RiscvPagingModes.DISABLE, paging_g_mode=RV.RiscvPagingModes.SV39, env=RV.RiscvTestEnv.TEST_ENV_VIRTUALIZED)
        self._check_consistent(_TESTS / "test.s", fm)

    def test_in_pma_regions(self):
        self._check_consistent(_TESTS / "test_in_pma.s", _featmgr())
        fm = _featmgr()
        gen, pool = _prepare(_TESTS / "test_in_pma.s", fm)
        result, translation = build_page_tables(pool, fm, RandNum(seed=1))
        self._check_need_members_inside(result, translation)
        self.assertTrue(result.domain_regions(gen.domains.pma), "expected PMA regions serving the pma_* needs")

    def test_in_pma_readback_registers_new_regions_exactly_once(self):
        # test_in_pma.s mixes regions RieMap creates (some shared by several addresses)
        # with existing pool regions it reuses as hosts. Read-back must add every created
        # region exactly once and must never re-insert a host.
        fm = _featmgr()
        gen, pool = _prepare(_TESTS / "test_in_pma.s", fm)
        pre_readback_ids = [id(r) for r in pool.pma_regions.consolidated_entries(merge_named=False)]
        self.assertEqual(len(pre_readback_ids), len(set(pre_readback_ids)), "pre-allocation must not itself duplicate a region")

        gen._place([])

        assert pool.allocation_result is not None
        placed = pool.allocation_result.domain_regions(gen.domains.pma)
        created = [region for region in placed if region.created]
        hosts = [region.host.tag for region in placed if region.host is not None and isinstance(region.host.tag, PmaInfo)]
        self.assertTrue(created, "expected at least one created in_pma region")
        self.assertTrue(hosts or any(len(region.members) > 1 for region in created), "expected at least one reused/shared in_pma region")
        self.assertTrue({id(info) for info in hosts}.issubset(pre_readback_ids), "a reused host must already be tracked before read-back")

        post = pool.pma_regions.consolidated_entries(merge_named=False)
        post_ids = [id(r) for r in post]
        self.assertEqual(len(post_ids), len(set(post_ids)), "read-back must not duplicate any region")
        for region in created:
            entries = [info for info in post if (info.pma_address, info.pma_size) == (region.base, region.size)]
            self.assertEqual(len(entries), 1, "every created region must be registered exactly once after read-back")
            self.assertNotIn(id(entries[0]), pre_readback_ids, "a created region must not already be in the pool before read-back")
        for info in hosts:
            self.assertEqual(post_ids.count(id(info)), 1, "a reused host must not be re-inserted on read-back")

    # -- modify_pt / modify_nonleaf_pt declarative pins ---------------------------
    #
    # These tests preserve slot-precise read-back, frame exclusivity, and requested PTE
    # permission bits. Allocation addresses may vary.
    # Scenarios live as inline asm here rather than mutating shared algorithm .s fixtures.

    # Leaf permission bits (low byte of a PTE): V R W X U G A D.
    _V, _R, _W, _X, _U, _G, _A, _D = (1 << i for i in range(8))

    def _asm_path(self, asm: str) -> Path:
        with tempfile.NamedTemporaryFile(mode="w", suffix=".s", delete=False) as fh:
            fh.write(asm)
            path = Path(fh.name)
        self.addCleanup(lambda: path.unlink(missing_ok=True))
        return path

    def _single_stage_modify_pt(self):
        """Free-VA modify_pt page (``lin6``) plus an unrelated plain sibling."""
        asm = """
;#test.name       single_stage_modify_pt
;#test.author     ysohail@tenstorrent.com
;#test.arch       rv64
;#test.priv       supervisor
;#test.env        bare_metal
;#test.cpus       1
;#test.paging     sv39
;#test.category   arch
;#test.class      paging
;#test.tags       paging

;#random_addr(name=lin6, type=linear, size=0x1000, and_mask=0xfffffffffffff000)
;#page_mapping(lin_name=lin6, phys_name=&random, v=1, r=1, w=1, a=1, d=1, pagesize=['4kb'], modify_pt=1)

;#random_addr(name=plain, type=linear, size=0x1000, and_mask=0xfffffffffffff000)
;#page_mapping(lin_name=plain, phys_name=&random, v=1, r=1, w=1, x=1, a=1, d=1, pagesize=['4kb'])

.section .code, "ax"
    nop
"""
        return _build(self._asm_path(asm), _featmgr())

    def _leaf_perm_bits(self, result, translation, lin_name: str) -> int:
        """Low-byte permission bits of ``lin_name``'s leaf PTE (its own source space)."""
        for space in result.spaces():
            pte_by_addr = dict(space.pte_entries())
            for page, names in translation.page_names.items():
                if names[0] != lin_name or page.space is not space.space:
                    continue
                va, _pa = result.address_of(page)
                steps, _ = space.walk(va)
                leaf = next((s for s in steps if s.leaf), None)
                if leaf is not None and leaf.pte_addr in pte_by_addr:
                    return pte_by_addr[leaf.pte_addr] & 0xFF
        raise AssertionError(f"no leaf PTE found for {lin_name}")

    def test_modify_pt_readback_and_leaf_bits(self):
        result, translation = self._single_stage_modify_pt()
        levels_by_name: dict = {}
        for src_page, windows in translation.pt_windows.items():
            name = translation.page_names.get(src_page, ("?",))[0]
            for level, _window_page, _frame_page in windows:
                levels_by_name.setdefault(name, set()).add(level)
        # F1: the free-VA modify_pt page has a per-level window at every SV39 walk level.
        self.assertEqual(levels_by_name.get("lin6"), {0, 1, 2}, "modify_pt F1 read-back must fire at every level")
        # Leaf PTE bits: v/r/w/a/d set (lin6 declares v=r=w=a=d=1, no x).
        bits = self._leaf_perm_bits(result, translation, "lin6")
        for name, bit in (("V", self._V), ("R", self._R), ("W", self._W), ("A", self._A), ("D", self._D)):
            self.assertTrue(bits & bit, f"lin6 leaf {name} bit must be set (0x{bits:x})")

    def test_single_stage_modify_pt_full_walk_is_exclusive(self):
        result, translation = self._single_stage_modify_pt()
        space = self._space_of(result, gstage=False)
        owner = self._page_named(translation, "lin6", space)
        owner_va, _ = result.address_of(owner)
        unrelated = []
        for page, names in translation.page_names.items():
            if page.space is not space.space or page is owner:
                continue
            va, _ = result.address_of(page)
            unrelated.append((names[0], va))
        self._assert_walk_exclusive(space, owner_va, unrelated, "lin6")

    def test_two_stage_modify_pt_vs_walk_is_exclusive(self):
        result, translation = self._two_stage_modify_nonleaf()
        vs = self._space_of(result, gstage=False)
        owner = self._page_named(translation, "lin_b", vs)
        owner_va, _ = result.address_of(owner)
        unrelated = []
        for page, names in translation.page_names.items():
            if page.space is not vs.space or page is owner:
                continue
            va, _ = result.address_of(page)
            unrelated.append((names[0], va))
        self._assert_walk_exclusive(vs, owner_va, unrelated, "lin_b")

    def test_pinned_pa_declared_lin_modify_pt_avoids_index0_collision(self):
        # Nightly svpbmt1: pinned phys_addr + declared free linear random_addr + modify_pt
        # under SV57 must not force VA==PA. An exact OS-style page at L4 index 0 with the
        # default signature would otherwise collide with the modify_pt child_frame signature
        # when the VA is wrongly pinned at 0x200c000.
        asm = """
;#test.name       pinned_pa_declared_lin
;#test.author     ysohail@tenstorrent.com
;#test.arch       rv64
;#test.priv       supervisor
;#test.env        bare_metal
;#test.cpus       1
;#test.paging     sv57
;#test.category   arch
;#test.class      paging
;#test.tags       paging

;#page_mapping(lin_addr=0x1080000, phys_addr=0x1080000, v=1, r=1, w=1, x=1, a=1, d=1, pagesize=['4kb'])

;#random_addr(name=lin3, type=linear, size=0x1000, and_mask=0xfffffffffffff000)
;#reserve_memory(start_addr=0x200c000, addr_type=physical, size=0x1000)
;#page_mapping(lin_name=lin3, phys_addr=0x200c000, v=1, r=1, w=1, x=1, a=1, d=1, pagesize=['4kb'], g=1, modify_pt=1)

.section .code, "ax"
    nop
"""
        path = self._asm_path(asm)
        fm = _featmgr(paging_mode=RV.RiscvPagingModes.SV57)
        result, translation = _build(path, fm)
        lin3 = next(page for page, names in translation.page_names.items() if names[0] == "lin3")
        va, pa = result.address_of(lin3)
        self.assertEqual(pa, 0x200C000)
        self.assertNotEqual(va, 0x200C000, "declared linear random_addr must remain movable")
        # SV57 L4 index uses bits [55:48]; index 0 would collide with the exact OS page.
        self.assertNotEqual((va >> 48) & 0xFF, 0, "modify_pt page must color away from L4 index 0")

    def test_modify_nonleaf_two_stage_builds_with_stable_leaf_bits(self):
        # Two-stage modify_nonleaf_pt + modify_pt + a plain page: builds under color=True and
        # the modify_nonleaf leaf keeps its declared permissions (v/r/w/x/a/d).
        # Use the same featmgr as the other two-stage modify_nonleaf cases: 2MB g-stage
        # frames need more than the default 4 GiB DRAM once root-entry granules retire.
        result, translation = self._two_stage_modify_nonleaf()
        bits = self._leaf_perm_bits(result, translation, "lin_a")
        for name, bit in (("V", self._V), ("R", self._R), ("W", self._W), ("X", self._X), ("A", self._A), ("D", self._D)):
            self.assertTrue(bits & bit, f"lin_a leaf {name} bit must be set (0x{bits:x})")

    # -- modify_nonleaf_pt g-stage forcing on the pinned PT-node frames ----------
    #
    # A ``{base}_nonleaf_g*`` force names a VS PT-node FRAME by the level of the pointer PTE
    # that targets it, so ``v_nonleaf_gleaf=0`` on a 4 KiB page invalidates the g-stage leaf
    # of the frame holding that page's LEAF VS-stage PTE -- the implicit-PTW fault shape. That
    # frame is pinned (``modify_nonleaf_pt``), so the force cannot ride the VS node's PTGPage
    # (RieMap synthesizes no identity for a GPA a consumer already translates, and the pinned
    # frame occupies the single ``PTNode.page`` slot): it rides the frame's OWN GPA -> HPA
    # mapping. These pin that behaviour, the frame's exclusivity, and its g-stage geometry.

    def _space_of(self, result, gstage: bool):
        spaces = [s for s in result.spaces() if s.is_gstage is gstage]
        return next((s for s in spaces if s.space.stage is Stage.VS), spaces[0])  # a VS space over the HS mirror

    def _page_named(self, translation, lin_name: str, space):
        for page, names in translation.page_names.items():
            if names[0] == lin_name and page.space is space.space:
                return page
        raise AssertionError(f"no page named {lin_name} in {'g-stage' if space.is_gstage else 'VS'} space")

    def _leaf_step(self, space, addr: int):
        steps, _ = space.walk(addr)
        for step in steps:
            if step.leaf:
                return step
        raise AssertionError(f"no leaf PTE reached for 0x{addr:x}")

    def _leaf_pte_frame(self, result, translation, lin_name: str) -> int:
        """The GPA of the 4 KiB VS-stage table frame that holds ``lin_name``'s leaf PTE."""
        vs = self._space_of(result, gstage=False)
        va, _pa = result.address_of(self._page_named(translation, lin_name, vs))
        return self._leaf_step(vs, va).pte_addr & ~0xFFF

    @staticmethod
    def _walk_pte_addrs(space, address: int, *, max_level: "int | None" = None):
        """PTE addresses on ``address``'s walk, optionally capped at ``max_level``.

        ``modify_leaf_pt`` / ``modify_nonleaf_pt`` own one G-stage level above the leaf
        (a next-level granule), so only levels ``<= leaf.level + 1`` must be exclusive;
        ancestors above that (e.g. the Sv39 root for a 4 KiB leaf) may still be shared.
        ``modify_pt`` owns a full root-entry span, so callers leave ``max_level`` unset.
        """
        steps, _ = space.walk(address)
        return {step.pte_addr for step in steps if max_level is None or step.level <= max_level}

    def _assert_walk_exclusive(
        self,
        space,
        owner_address: int,
        unrelated_addresses,
        owner_name: str,
        *,
        max_level: "int | None" = None,
    ):
        owner_ptes = self._walk_pte_addrs(space, owner_address, max_level=max_level)
        self.assertTrue(owner_ptes, f"{owner_name} has no walk")
        for other_name, other_address in unrelated_addresses:
            if other_address == owner_address:
                continue
            shared = owner_ptes & self._walk_pte_addrs(space, other_address, max_level=max_level)
            self.assertFalse(
                shared,
                f"{owner_name} shares PTE addresses with {other_name}: " f"{sorted(hex(address) for address in shared)}",
            )

    def _gstage_leaf(self, result, gpa: int):
        """``(pte_value, level)`` of the g-stage leaf PTE translating ``gpa``."""
        g = self._space_of(result, gstage=True)
        step = self._leaf_step(g, gpa)
        return dict(g.pte_entries())[step.pte_addr], step.level

    def _two_stage_modify_nonleaf(self):
        fm = _featmgr(paging_g_mode=RV.RiscvPagingModes.SV39, env=RV.RiscvTestEnv.TEST_ENV_VIRTUALIZED)
        # The MagicMock featmgr would otherwise report a truthy --all_4kb_pages and flatten
        # every declared g-stage non-leaf superpage back to 4KB. A superpage g-stage non-leaf
        # frame also needs more than the default 4 GiB of DRAM to align in.
        fm.all_4kb_pages = False
        fm.memory = Memory(dram_ranges=(DramRange(start=0x80000000, size=0x8000000000, name="dram"),))
        asm = """
;#test.name       modify_nonleaf
;#test.author     ysohail@tenstorrent.com
;#test.arch       rv64
;#test.priv       machine super
;#test.env        virtualized
;#test.cpus       1
;#test.paging     sv39
;#test.category   arch
;#test.class      paging
;#test.tags       paging

;#random_addr(name=lin_a, type=linear, size=0x1000, and_mask=0xfffffffffffff000)
;#page_mapping(lin_name=lin_a, phys_name=&random, v=1, r=1, w=1, x=1, a=1, d=1, pagesize=['4kb'], modify_nonleaf_pt=1)

;#random_addr(name=lin_b, type=linear, size=0x1000, and_mask=0xfffffffffffff000)
;#page_mapping(lin_name=lin_b, phys_name=&random, v=1, r=1, w=1, x=1, a=1, d=1, pagesize=['4kb'], modify_pt=1)

;#random_addr(name=lin_c, type=linear, size=0x1000, and_mask=0xfffffffffffff000)
;#page_mapping(lin_name=lin_c, phys_name=&random, v=1, r=1, w=1, a=1, d=1, pagesize=['4kb'])

;#random_addr(name=lin_d, type=linear, size=0x1000, and_mask=0xfffffffffffff000)
;#page_mapping(lin_name=lin_d, phys_name=&random, v=1, r=1, w=1, x=1, a=1, d=1, pagesize=['4kb'], gstage_vs_nonleaf_pagesize=['4kb'], modify_nonleaf_pt=1, v_leaf_gleaf=1, r_leaf_gleaf=1, w_leaf_gleaf=1, a_leaf_gleaf=1, d_leaf_gleaf=1, v_nonleaf_gleaf=0)  # noqa: E501

;#random_addr(name=lin_e, type=linear, size=0x1000, and_mask=0xfffffffffffff000)
;#page_mapping(lin_name=lin_e, phys_name=&random, v=1, r=1, w=1, x=1, a=1, d=1, pagesize=['4kb'], modify_nonleaf_pt=1, gstage_vs_nonleaf_pagesize=['2mb'])

.section .code, "ax"
    nop
"""
        return _build(self._asm_path(asm), fm)

    def test_modify_nonleaf_gleaf_force_invalidates_the_leaf_pte_frame(self):
        # v_nonleaf_gleaf=0 must reach the g-stage leaf of lin_d's leaf-PTE frame...
        result, translation = self._two_stage_modify_nonleaf()
        pte, _level = self._gstage_leaf(result, self._leaf_pte_frame(result, translation, "lin_d"))
        self.assertFalse(pte & self._V, f"lin_d leaf-PTE frame g-stage leaf must be invalid (0x{pte:x})")
        # ...and only there: the data page's own g-stage leaf keeps v_leaf_gleaf=1, else the
        # access would fault on the data leaf instead of during the implicit VS-stage walk.
        vs = self._space_of(result, gstage=False)
        va, _pa = result.address_of(self._page_named(translation, "lin_d", vs))
        _steps, gpa = vs.walk(va)
        self.assertIsNotNone(gpa, "lin_d's VS-stage walk must translate")
        data_pte, _ = self._gstage_leaf(result, gpa or 0)
        self.assertTrue(data_pte & self._V, f"lin_d data page g-stage leaf must stay valid (0x{data_pte:x})")

    def test_modify_nonleaf_leaf_pte_frame_holds_no_other_leaf(self):
        # The forced-invalid frame must hold no other page's leaf PTE -- else invalidating it
        # faults unrelated pages. (The declarative pin that guarantees this is asserted in
        # pt_request_builder_test.TestModifyPtNodeFrames; this checks the built tree.)
        result, translation = self._two_stage_modify_nonleaf()
        frame = self._leaf_pte_frame(result, translation, "lin_d")
        vs = self._space_of(result, gstage=False)
        for page, names in translation.page_names.items():
            if names[0] == "lin_d" or page.space is not vs.space:
                continue
            va, _pa = result.address_of(page)
            steps, _ = vs.walk(va)
            leaf = next((s for s in steps if s.leaf), None)
            if leaf is None:
                continue
            self.assertNotEqual(leaf.pte_addr & ~0xFFF, frame, f"{names[0]} shares lin_d's exclusive leaf-PTE frame")

    def test_modify_nonleaf_frame_owned_gstage_levels_are_exclusive(self):
        # modify_nonleaf_pt owns one G-stage level above the frame's leaf geometry -- not
        # the whole walk. A 4 KiB frame shares the Sv39 root with siblings in the same 1 GiB.
        result, translation = self._two_stage_modify_nonleaf()
        vs = self._space_of(result, gstage=False)
        gstage = self._space_of(result, gstage=True)
        frame_gpa = self._leaf_pte_frame(result, translation, "lin_d")
        unrelated = []
        for page, names in translation.page_names.items():
            if page.space is not vs.space:
                continue
            va, _ = result.address_of(page)
            _steps, gpa = vs.walk(va)
            if gpa is not None:
                unrelated.append((f"{names[0]} data", gpa))
        for identity in gstage.gstage_identities():
            unrelated.append((f"frame {identity.gpa:#x}", identity.gpa))
        owned = self._leaf_step(gstage, frame_gpa).level + 1
        self._assert_walk_exclusive(
            gstage,
            frame_gpa,
            unrelated,
            "lin_d leaf-PTE frame",
            max_level=owned,
        )

    def test_modify_nonleaf_frame_keeps_gstage_nonleaf_pagesize(self):
        # A pinned frame keeps the page's g-stage non-leaf geometry (what the PTGPage's
        # ``size`` carried): lin_e asks for 2MB g-stage non-leaf leaves, so the leaf PTE
        # translating its leaf-PTE frame sits at g-stage level 1, not level 0. A
        # misaligned-superpage g-stage test misaligns that very PTE's PPN.
        result, translation = self._two_stage_modify_nonleaf()
        _pte, level = self._gstage_leaf(result, self._leaf_pte_frame(result, translation, "lin_e"))
        self.assertEqual(level, 1, "lin_e's PT-node frame must be fronted by a 2MB g-stage leaf")
        # A page that declared 4KB keeps a 4KB (level-0) g-stage leaf.
        _pte, level = self._gstage_leaf(result, self._leaf_pte_frame(result, translation, "lin_d"))
        self.assertEqual(level, 0, "lin_d's PT-node frame must keep its declared 4KB g-stage leaf")

    def test_modify_leaf_owned_gstage_levels_are_exclusive(self):
        # modify_leaf_pt owns one G-stage level above the data leaf (2 MiB for a 4 KiB
        # leaf under Sv39). The root PTE may still be shared with siblings in the same
        # 1 GiB -- that is intentional, not a granule miss.
        asm = """
;#test.name       modify_leaf_owned_levels
;#test.author     ysohail@tenstorrent.com
;#test.arch       rv64
;#test.priv       supervisor
;#test.env        virtualized
;#test.cpus       1
;#test.paging     sv39
;#test.category   arch
;#test.class      paging
;#test.tags       paging

;#page_mapping(lin_name=target, phys_name=&random, v=1, r=1, w=1, x=1, a=1, d=1, pagesize=['4kb'], modify_leaf_pt=1)
;#page_mapping(lin_name=plain, phys_name=&random, v=1, r=1, w=1, x=1, a=1, d=1, pagesize=['4kb'])

.section .code, "ax"
    nop
"""
        with tempfile.NamedTemporaryFile(mode="w", suffix=".s", delete=False) as fh:
            fh.write(asm)
            path = Path(fh.name)
        self.addCleanup(lambda: path.unlink(missing_ok=True))
        fm = _featmgr(
            paging_g_mode=RV.RiscvPagingModes.SV39,
            env=RV.RiscvTestEnv.TEST_ENV_VIRTUALIZED,
        )
        result, translation = _build(path, fm)
        vs = self._space_of(result, gstage=False)
        gstage = self._space_of(result, gstage=True)
        owner = self._page_named(translation, "target", vs)
        owner_va, _ = result.address_of(owner)
        _steps, owner_gpa = vs.walk(owner_va)
        self.assertIsNotNone(owner_gpa)
        unrelated = []
        for page, names in translation.page_names.items():
            if page.space is not vs.space or page is owner:
                continue
            va, _ = result.address_of(page)
            _steps, gpa = vs.walk(va)
            if gpa is not None:
                unrelated.append((names[0], gpa))
        for identity in gstage.gstage_identities():
            unrelated.append((f"frame {identity.gpa:#x}", identity.gpa))
        owned = self._leaf_step(gstage, owner_gpa or 0).level + 1
        self._assert_walk_exclusive(
            gstage,
            owner_gpa or 0,
            unrelated,
            "target GPA",
            max_level=owned,
        )

    # -- the __vsleaf{N} / __vslevel{N} g-stage equate families -------------------
    #
    # A hypervisor test names the guest physical addresses its own VS-stage walk touches:
    # its data page's GPA (``__vsleaf{leaf}``) and every VS-stage table frame's GPA
    # (``__vslevel{L}``). test_excp.s:342 compares ``htval`` against
    # ``lin8__vsleaf0__gpa``, so a missing family is an assembler failure, not a wrong
    # PTE -- and it is invisible to every other test here because ``paging_g_mode``
    # defaults to a singleton DISABLE.

    def _two_stage_pool(self):
        fm = _featmgr(paging_g_mode=RV.RiscvPagingModes.SV39, env=RV.RiscvTestEnv.TEST_ENV_VIRTUALIZED)
        return _build_and_readback(_TESTS / "test_vs.s", fm)

    def test_gstage_equate_families_are_registered(self):
        pool, _result, _translation = self._two_stage_pool()
        names = pool.random_addrs
        leaves = [n for n in names if "__vsleaf" in n]
        levels = [n for n in names if "__vslevel" in n]
        self.assertTrue(leaves, "no __vsleaf equates registered for a two-stage build")
        self.assertTrue(levels, "no __vslevel equates registered for a two-stage build")
        # The exact name test_excp.s:342 assembles against.
        self.assertIn("lin1_io__vsleaf0__gpa", names)

    def test_gstage_equates_publish_a_gpa_phys_pair(self):
        pool, _result, _translation = self._two_stage_pool()
        names = pool.random_addrs
        pairs = [n for n in names if ("__vsleaf" in n or "__vslevel" in n) and n.endswith("__gpa")]
        self.assertTrue(pairs)
        differ = 0
        for gpa_equate in pairs:
            phys_name = gpa_equate[: -len("__gpa")] + "__phys"
            self.assertIn(phys_name, names, f"{gpa_equate} has no __phys sibling")
            self.assertEqual(names[gpa_equate].type, RV.AddressType.GUEST_PHYSICAL)
            self.assertEqual(names[phys_name].type, RV.AddressType.PHYSICAL)
            differ += names[gpa_equate].address != names[phys_name].address
        self.assertGreater(differ, 0, "GPAs are drawn apart from HPAs")

    def test_gstage_level_equates_name_the_pointed_to_frame(self):
        # Each __vslevel{L} value is the frame GPA the level-L pointer PTE targets, masked to the
        # alignment of the g-stage page fronting it (what the pre-refactor generator
        # published, and the GPA the test's g-stage forcing acts on). The frame itself is
        # recomputed here from the walk with a literal 4 KiB mask -- the production code
        # derives that width from index_bits -- and cross-checked against the tree's real
        # table bases.
        pool, result, translation = self._two_stage_pool()
        vs = self._space_of(result, gstage=False)
        table_bases = {view.input_base for view in vs.tables()}
        checked = 0
        for page, names in translation.page_names.items():
            if page.space is not vs.space:
                continue
            base = names[0].replace("+", "_")
            nonleaf_ps = result.page_meta(page).gstage_vs_nonleaf_pagesize or RV.RiscvPageSizes.S4KB
            va, _pa = result.address_of(page)
            steps, _ = vs.walk(va)
            for step, child in zip(steps, steps[1:]):
                name = f"{base}__vslevel{step.level}__gpa"
                if name not in pool.random_addrs:
                    continue  # another map registered this name first (--private_maps)
                frame = child.pte_addr & ~0xFFF
                self.assertIn(frame, table_bases, f"{name} does not name a real table frame")
                self.assertEqual(pool.random_addrs[name].address, frame & RV.RiscvPageSizes.address_mask(nonleaf_ps), name)
                checked += 1
        self.assertGreater(checked, 0, "no __vslevel equate was cross-checked")

    def test_builder_records_the_vs_frame_gpas_the_equates_use(self):
        # The read-back takes each page's frame GPAs from the builder's own walk; they must be
        # exactly what walking the emitted tree again derives.
        _pool, result, translation = self._two_stage_pool()
        vs = self._space_of(result, gstage=False)
        checked = 0
        for page in translation.page_names:
            if page.space is not vs.space:
                continue
            recorded = result.page_meta(page).vs_frame_gpas
            self.assertIsNotNone(recorded)
            va, _pa = result.address_of(page)
            steps, _ = vs.walk(va)
            expected = {step.level: child.pte_addr & ~0xFFF for step, child in zip(steps, steps[1:])}
            self.assertEqual(recorded, expected)
            checked += 1
        self.assertGreater(checked, 0)

    def test_gstage_leaf_equate_is_the_pages_gpa(self):
        pool, result, translation = self._two_stage_pool()
        vs = self._space_of(result, gstage=False)
        checked = 0
        for page, names in translation.page_names.items():
            if page.space is not vs.space:
                continue
            leaf_level = RV.RiscvPageSizes.pt_leaf_level(result.page_meta(page).pagesize)
            name = f"{names[0].replace('+', '_')}__vsleaf{leaf_level}__gpa"
            if name not in pool.random_addrs:
                continue
            _va, gpa = result.address_of(page)
            leaf_ps = result.page_meta(page).gstage_vs_leaf_pagesize or RV.RiscvPageSizes.S4KB
            self.assertEqual(pool.random_addrs[name].address, gpa & RV.RiscvPageSizes.address_mask(leaf_ps), name)
            checked += 1
        self.assertGreater(checked, 0, "no __vsleaf equate was cross-checked")

    def test_no_gstage_equates_without_a_gstage(self):
        pool, _result, _translation = _build_and_readback(_TESTS / "test_vs.s", _featmgr())
        self.assertFalse([n for n in pool.random_addrs if "__vsleaf" in n or "__vslevel" in n])

    # -- GPA vs HPA read-back ---------------------------------------------------

    def _two_stage_excp(self):
        fm = _featmgr(paging_g_mode=RV.RiscvPagingModes.SV39, env=RV.RiscvTestEnv.TEST_ENV_VIRTUALIZED)
        return _build_and_readback(_TESTS / "test_excp.s", fm)

    def test_pages_publish_hpa_as_phys_and_gpa_as_lin_gpa(self):
        pool, result, translation = self._two_stage_excp()
        g = self._space_of(result, gstage=True)
        checked = 0
        for page, (lin_name, phys_name) in translation.page_names.items():
            if "+" in lin_name or page not in translation.page_source:
                continue
            gpa = result.address(translation.page_gpa[page])
            hpa = result.address(translation.page_hpa[page])
            self.assertEqual(g.walk(gpa)[1], hpa, lin_name)
            self.assertEqual(pool.random_addrs[f"{lin_name}__gpa"].address, gpa, lin_name)
            if "+" not in phys_name:
                self.assertEqual(pool.random_addrs[phys_name].address, hpa, phys_name)
            checked += 1
        self.assertGreater(checked, 0)

    def test_section_lma_reads_the_hpa_page(self):
        fm = _featmgr(paging_g_mode=RV.RiscvPagingModes.SV39, env=RV.RiscvTestEnv.TEST_ENV_VIRTUALIZED)
        gen, pool = _prepare(_TESTS / "test_excp.s", fm)
        for name in ("sec_free", "sec_identity"):
            pool.section_specs.append(SectionSpec(name=name, phys_name=f"{name}_phys", size=0x1000, phys=_Placement(), lin=_Placement(), identity=name == "sec_identity"))
        result, translation = build_page_tables(pool, fm, RandNum(seed=1))
        gen._readback_allocation(result, translation)
        sections = pool.get_sections()
        checked = 0
        for spec, page, is_page in translation.sections:
            if not is_page or spec.skip_linker:
                continue
            info = sections[spec.name]
            self.assertEqual(info.lma, result.address(translation.page_hpa[page]), spec.name)
            self.assertEqual(info.gpa, result.address(translation.page_gpa[page]), spec.name)
            checked += 1
        self.assertEqual(checked, 2)

    def test_multi_page_section_alias_shares_its_gpa_window(self):
        # hart_context spans two pages and hart_context_user aliases its physical pages at a
        # fresh VA (generator.py). Each alias page's GPA follows the primary's GPA, so page 1's
        # two GPA pages both sit at primary + 0x1000; the primary's GPA must reserve the whole
        # section for them to share it rather than collide on every candidate.
        fm = _featmgr(paging_g_mode=RV.RiscvPagingModes.SV39, env=RV.RiscvTestEnv.TEST_ENV_VIRTUALIZED)
        gen, pool = _prepare(_TESTS / "test_excp.s", fm)
        page = 0x1000
        pool.section_specs += [
            SectionSpec(name="ctx", phys_name="ctx_phys", size=2 * page, phys=_Placement(), lin=_Placement()),
            SectionSpec(name="ctx_1", phys_name="ctx_1_phys", size=page, phys=_Placement(anchor="ctx", offset=page), lin=_Placement(anchor="ctx", offset=page), skip_linker=True),
            SectionSpec(name="ctx_user", phys_name="ctx_user_phys", size=2 * page, phys=_Placement(anchor="ctx"), lin=_Placement(), skip_linker=True, always_user=True),
            SectionSpec(
                name="ctx_user_1",
                phys_name="ctx_user_1_phys",
                size=page,
                phys=_Placement(anchor="ctx", offset=page),
                lin=_Placement(anchor="ctx_user", offset=page),
                skip_linker=True,
                always_user=True,
            ),
        ]
        result, translation = build_page_tables(pool, fm, RandNum(seed=1))
        pages = {spec.name: page_ for spec, page_, is_page in translation.sections if is_page}
        gpa = {name: result.address(translation.page_gpa[pages[name]]) for name in pages}
        hpa = {name: result.address(translation.page_hpa[pages[name]]) for name in pages}
        self.assertEqual(gpa["ctx_1"], gpa["ctx"] + page)
        self.assertEqual(gpa["ctx_user"], gpa["ctx"])
        self.assertEqual(gpa["ctx_user_1"], gpa["ctx"] + page)
        self.assertEqual(hpa["ctx_user_1"], hpa["ctx"] + page)

    def test_no_gpa_handles_single_stage(self):
        pool, _result, translation = _build_and_readback(_TESTS / "test_excp.s", _featmgr())
        self.assertFalse(translation.page_gpa)
        self.assertFalse([n for n in pool.random_addrs if n.endswith("__gpa")])
        self.assertFalse([name for name, info in pool.get_sections().items() if info.gpa is not None])

    def test_two_stage_modify_pt_publishes_a_gpa_phys_pair(self):
        pool, result, translation = self._two_stage_excp()
        lin6 = next(page for page in translation.pt_windows if translation.page_names[page][0] == "lin6")
        steps, _ = result.space(lin6.space).walk(result.address_of(lin6)[0])
        for step in steps:
            name = f"lin6__pt_level{step.level}"
            self.assertEqual(pool.random_addrs[f"{name}__gpa"].address, step.pte_addr, name)
            self.assertEqual(pool.random_addrs[f"{name}__phys"].address, step.pte_backing_addr, name)

    def test_bare_gstage_modify_pt_gpa_is_the_phys(self):
        fm = _featmgr(paging_g_mode=RV.RiscvPagingModes.DISABLE, env=RV.RiscvTestEnv.TEST_ENV_VIRTUALIZED)
        pool, result, translation = _build_and_readback(_TESTS / "test_excp.s", fm)
        lin6 = next(page for page in translation.pt_windows if translation.page_names[page][0] == "lin6")
        steps, _ = result.space(lin6.space).walk(result.address_of(lin6)[0])
        for step in steps:
            name = f"lin6__pt_level{step.level}"
            self.assertEqual(pool.random_addrs[f"{name}__gpa"].address, pool.random_addrs[f"{name}__phys"].address, name)

    # -- --pbmt_ncio on the g-stage leaf of a two-stage page --------------------
    #
    # Master applied the NC/IO roll in _create_pt_leaf, after PTAttrs.__init__, so it beat
    # every pbmt_level* for every leaf in every map. RiescueD now has to declare those bits,
    # and the only proof is the built g-stage tree. The identities fronting the VS-stage
    # PT-node frames are deliberately NOT covered -- see _roll_gstage_pbmt for why.

    def test_policy_leaves_the_gstage_data_leaf_untyped(self):
        fm = _featmgr(paging_g_mode=RV.RiscvPagingModes.SV39, env=RV.RiscvTestEnv.TEST_ENV_VIRTUALIZED)
        fm.pbmt_ncio = True
        result, translation = _build(_TESTS / "test_vs.s", fm)
        vs = self._space_of(result, gstage=False)
        g = self._space_of(result, gstage=True)
        g_ptes = dict(g.pte_entries())
        checked = 0
        for page, names in translation.page_names.items():
            if page.space is not vs.space:
                continue
            _va, gpa = result.address_of(page)
            pbmt = (g_ptes[self._leaf_step(g, gpa).pte_addr] >> 61) & 3
            self.assertEqual(pbmt, 0, f"{names[0]}'s g-stage data leaf was typed by policy; only its generator may type it")
            checked += 1
        self.assertGreater(checked, 0)

    def test_pbmt_ncio_reaches_frame_identities_with_variety(self):
        fm = _featmgr(paging_g_mode=RV.RiscvPagingModes.SV39, env=RV.RiscvTestEnv.TEST_ENV_VIRTUALIZED)
        fm.pbmt_ncio = True
        result, _translation = _build(_TESTS / "test_vs.s", fm)
        g = self._space_of(result, gstage=True)
        identities = list(g.gstage_identities())
        self.assertGreater(len(identities), 0, "no synthesized VS-frame identities were emitted")
        values = {(dict(g.pte_entries())[self._leaf_step(g, identity.gpa).pte_addr] >> 61) & 3 for identity in identities}
        self.assertTrue(
            values & {1, 2},
            f"frame identities lost NC/IO typing: {values}",
        )

        leaves = [entry for space in result.spaces() for table in space.tables() for entry in table.entries if entry.leaf]
        typed = [entry for entry in leaves if ((entry.value >> 61) & 3) in (1, 2)]
        self.assertEqual(
            {(entry.value >> 61) & 3 for entry in leaves} & {1, 2},
            {1, 2},
            "emitted leaves lost NC/IO variety",
        )
        self.assertGreaterEqual(len(typed), len(leaves) // 4, "too few emitted leaves carry NC/IO PBMT")

    def test_policy_leaves_the_vs_stage_data_leaf_untyped(self):
        fm = _featmgr(paging_g_mode=RV.RiscvPagingModes.SV39, env=RV.RiscvTestEnv.TEST_ENV_VIRTUALIZED)
        fm.pbmt_ncio = True
        result, translation = _build(_TESTS / "test_vs.s", fm)
        vs = self._space_of(result, gstage=False)
        vs_ptes = dict(vs.pte_entries())
        checked = 0
        for page, names in translation.page_names.items():
            if page.space is not vs.space or names[0].startswith("sec::"):
                continue
            va, _gpa = result.address_of(page)
            pbmt = (vs_ptes[self._leaf_step(vs, va).pte_addr] >> 61) & 3
            self.assertEqual(pbmt, 0, f"{names[0]}'s VS-stage leaf was typed by policy; only its generator may type it")
            checked += 1
        self.assertGreater(checked, 0)

    def test_pbmt_stays_zero_on_every_gstage_non_leaf(self):
        # PBMT is a leaf-only field; a pointer PTE must never carry one.
        fm = _featmgr(paging_g_mode=RV.RiscvPagingModes.SV39, env=RV.RiscvTestEnv.TEST_ENV_VIRTUALIZED)
        fm.pbmt_ncio = True
        result, _translation = _build(_TESTS / "test_vs.s", fm)
        for space in result.spaces():
            for view in space.tables():
                for entry in view.entries:
                    if not entry.leaf:
                        self.assertEqual((entry.value >> 61) & 3, 0, f"non-leaf PTE at {view.addr:#x}[{entry.index}] carries a PBMT")

    def test_no_pbmt_anywhere_with_the_knob_off(self):
        result, _translation = _build(_TESTS / "test_vs.s", _featmgr(paging_g_mode=RV.RiscvPagingModes.SV39, env=RV.RiscvTestEnv.TEST_ENV_VIRTUALIZED))
        for space in result.spaces():
            for view in space.tables():
                for entry in view.entries:
                    self.assertEqual((entry.value >> 61) & 3, 0)

    def test_custom_region_pages_land_in_region(self):
        # A page whose phys_name references a custom_region random_addr must place its PA
        # inside the named region (the CASE 4a bug: it used to draw freely). Also asserts
        # the two-pages-per-region cases (test02/test04) do not overlap.
        self._check_consistent(_TESTS / "test_custom_mem.s", _featmgr_custom())
        self._check_region_members_inside(_TESTS / "test_custom_mem.s", _featmgr_custom())
        # Custom regions are always fixed (base pinned to the named range); a floating
        # PMA region has no base until placed. Sanity-check we actually exercised the
        # custom-region path rather than silently placing nothing.
        fm = _featmgr_custom()
        gen, pool = _prepare(_TESTS / "test_custom_mem.s", fm)
        result, translation = build_page_tables(pool, fm, RandNum(seed=1))
        custom_pages = sum(1 for region in translation.page_regions.values() if region.base is not None)
        self.assertGreaterEqual(custom_pages, 6, "expected every custom-region page mapping to be placed in_region")
        # A custom_region page declares no need -- its PMA setup is the consumer's own
        # responsibility -- so no attribute region serves it; only test06/test07's in_pmp regions exist.
        self.assertFalse(set(translation.page_regions) & set(translation.need_owners))
        self.assertEqual(result.domain_regions(gen.domains.pma), ())
        pmp_names = sorted(f"pmp_{translation.need_owners[region.members[0]].name}" for region in result.domain_regions(gen.domains.pmp))
        self.assertEqual(pmp_names, ["pmp_probe_ro_phys", "pmp_probe_rw_phys"])

    def test_disable_bare_linear_addr_builds(self):
        # Nightly floatingpoint2: paging DISABLE collapses mapped pages into phys (no
        # Mapping whose src is map_os), but a bare linear random_addr still lives in
        # map_os. The builder must create a pool for that non-source space.
        asm = """
;#test.name       disable_bare_linear
;#test.author     ysohail@tenstorrent.com
;#test.arch       rv64
;#test.priv       machine
;#test.env        bare_metal
;#test.cpus       1
;#test.paging     disable
;#test.category   arch
;#test.class      paging
;#test.tags       paging

;#random_addr(name=lin1, type=linear, size=0x1000, and_mask=0xfffffffffffff000)
;#random_addr(name=phys1, type=physical, size=0x1000, and_mask=0xfffffffffffff000)
;#page_mapping(lin_name=lin1, phys_name=phys1, v=1, r=1, w=1, x=1, a=1, d=1, pagesize=['4kb'])

;#random_addr(name=reset_regs_location, type=linear, size=0x1000, and_mask=0xfffffffffffff000)

.section .code, "ax"
    nop
"""
        with tempfile.NamedTemporaryFile(mode="w", suffix=".s", delete=False) as fh:
            fh.write(asm)
            path = Path(fh.name)
        self.addCleanup(lambda: path.unlink(missing_ok=True))
        fm = _featmgr(paging_mode=RV.RiscvPagingModes.DISABLE)
        pool, result, translation = _build_and_readback(path, fm)
        bare = next(page for page, name in translation.addr_names.items() if name == "reset_regs_location")
        self.assertIsNotNone(result.address(bare))
        self.assertIn("reset_regs_location", pool.random_addrs)

    def test_disable_bare_linear_addr_with_io_builds(self):
        # A bare LINEAR random_addr declared io=1 (e.g. an MMIO-adjacent scratch VA) must
        # not carry ADDRESS_MMIO into its AddressConstraint: the LINEAR address space
        # defines no MMIO segment (only PHYSICAL does), so a constraint requesting
        # type=LINEAR + ADDRESS_MMIO has nothing to draw from and build() raises. io is a
        # physical address-map claim only (mirrors master's handle_random_addr, which
        # stamps ADDRESS_MMIO/ADDRESS_SECURE solely in its PHYSICAL branch).
        asm = """
;#test.name       disable_bare_linear_io
;#test.author     ysohail@tenstorrent.com
;#test.arch       rv64
;#test.priv       machine
;#test.env        bare_metal
;#test.cpus       1
;#test.paging     disable
;#test.category   arch
;#test.class      paging
;#test.tags       paging

;#random_addr(name=lin1, type=linear, size=0x1000, and_mask=0xfffffffffffff000)
;#random_addr(name=phys1, type=physical, size=0x1000, and_mask=0xfffffffffffff000)
;#page_mapping(lin_name=lin1, phys_name=phys1, v=1, r=1, w=1, x=1, a=1, d=1, pagesize=['4kb'])

;#random_addr(name=reset_regs_location, type=linear, size=0x1000, and_mask=0xfffffffffffff000, io=1)

.section .code, "ax"
    nop
"""
        with tempfile.NamedTemporaryFile(mode="w", suffix=".s", delete=False) as fh:
            fh.write(asm)
            path = Path(fh.name)
        self.addCleanup(lambda: path.unlink(missing_ok=True))
        fm = _featmgr(paging_mode=RV.RiscvPagingModes.DISABLE)
        pool, result, translation = _build_and_readback(path, fm)
        bare = next(page for page, name in translation.addr_names.items() if name == "reset_regs_location")
        self.assertIsNotNone(result.address(bare))
        self.assertIn("reset_regs_location", pool.random_addrs)

    def test_randomize_pagesize_prefers_a_size_the_exact_addr_already_satisfies(self):
        # lin_addr=0x805001000 is 4KB- but not 2MB-aligned; with both offered, the picker
        # must not choose 2MB (align-down in pt_request_builder would then silently move
        # the declared address to 0x805000000).
        asm = """
;#test.name       exact_addr_pagesize_pref
;#test.author     ysohail@tenstorrent.com
;#test.arch       rv64
;#test.priv       machine
;#test.env        bare_metal
;#test.cpus       1
;#test.paging     sv39
;#test.category   arch
;#test.class      paging
;#test.tags       paging

;#page_mapping(lin_addr=0x805001000, phys_addr=0x900000000, v=1, r=1, w=1, x=1, a=1, d=1, pagesize=['2mb', '4kb'])

.section .code, "ax"
    nop
"""
        with tempfile.NamedTemporaryFile(mode="w", suffix=".s", delete=False) as fh:
            fh.write(asm)
            path = Path(fh.name)
        self.addCleanup(lambda: path.unlink(missing_ok=True))
        fm = _featmgr(paging_mode=RV.RiscvPagingModes.SV39)
        _gen, pool = _prepare(path, fm)
        (ppm,) = pool.get_parsed_page_mappings().values()
        self.assertEqual(ppm.final_pagesize, RV.RiscvPageSizes.S4KB)

    def test_pgx_style_random_addr_offset_pages_allocate(self):
        # Cluster pgx_hetero / pgx_v2 4KB→2MB crosser: window random_addrs with only
        # ``lin_name=base+offset`` page_mappings (no base page_mapping for the bare
        # name). Parse → process_raw → build must place both leaves inside the window.
        asm = """
;#test.name       pgx_style_offset
;#test.author     ysohail@tenstorrent.com
;#test.arch       rv64
;#test.priv       super
;#test.env        bare_metal
;#test.cpus       1
;#test.paging     sv57
;#test.category   arch
;#test.class      paging
;#test.tags       paging

;#random_addr(name=px4kb2mb, type=linear, size=0x400000, and_mask=0xffffffffffe00000)
;#random_addr(name=px4kb2mb_p, type=physical, size=0x400000, and_mask=0xffffffffffe00000)
;#page_mapping(lin_name=px4kb2mb+0x1ff000, phys_name=px4kb2mb_p+0x1ff000, v=1, r=1, w=1, x=1, a=1, d=1, pagesize=['4kb'])
;#page_mapping(lin_name=px4kb2mb+0x200000, phys_name=px4kb2mb_p+0x200000, v=1, r=1, w=1, x=1, a=1, d=1, pagesize=['2mb'])

.section .code, "ax"
    nop
"""
        with tempfile.NamedTemporaryFile(mode="w", suffix=".s", delete=False) as fh:
            fh.write(asm)
            path = Path(fh.name)
        self.addCleanup(lambda: path.unlink(missing_ok=True))
        fm = _featmgr(paging_mode=RV.RiscvPagingModes.SV57)
        pool, result, translation = _build_and_readback(path, fm)

        ppms = list(pool.get_parsed_page_mappings().values())
        self.assertEqual(len(ppms), 2)
        by_lin = {ppm.lin_name: ppm for ppm in ppms}
        self.assertEqual(by_lin["px4kb2mb+0x1ff000"].lin_addr_link, ("px4kb2mb", 0x1FF000))
        self.assertEqual(by_lin["px4kb2mb+0x1ff000"].phys_addr_link, ("px4kb2mb_p", 0x1FF000))
        self.assertEqual(by_lin["px4kb2mb+0x200000"].lin_addr_link, ("px4kb2mb", 0x200000))

        base_va = pool.random_addrs["px4kb2mb"].address
        base_pa = pool.random_addrs["px4kb2mb_p"].address
        self.assertEqual(base_va & 0x1FFFFF, 0)
        self.assertEqual(base_pa & 0x1FFFFF, 0)

        pages = {names[0]: page for page, names in translation.page_names.items()}
        va4k, pa4k = result.address_of(pages["px4kb2mb+0x1ff000"])
        va2m, pa2m = result.address_of(pages["px4kb2mb+0x200000"])
        self.assertEqual(va4k, base_va + 0x1FF000)
        self.assertEqual(pa4k, base_pa + 0x1FF000)
        self.assertEqual(va2m, base_va + 0x200000)
        self.assertEqual(pa2m, base_pa + 0x200000)
        self.assertNotIn("px4kb2mb+0x1ff000", pool.random_addrs)
        self.assertIn("px4kb2mb", pool.random_addrs)

    def test_secure_bare_root_and_mapping_promotion_emit_secure_ptes(self):
        # Both declaration directions lower to one root-owned qualifier:
        # (1) random_addr secure=1 with a plain mapping, and
        # (2) page_mapping secure=1 promoting an otherwise-plain bare physical root.
        asm = """
;#test.name       secure_root_ownership
;#test.author     ysohail@tenstorrent.com
;#test.arch       rv64
;#test.priv       super
;#test.env        bare_metal
;#test.cpus       1
;#test.paging     sv39
;#test.category   arch
;#test.class      paging
;#test.tags       paging

;#random_addr(name=from_root, type=linear, size=0x1000, and_mask=0xfffffffffffff000)
;#random_addr(name=from_root_pa, type=physical, size=0x1000, and_mask=0xfffffffffffff000, secure=1)
;#page_mapping(lin_name=from_root, phys_name=from_root_pa, v=1, r=1, w=1, x=1, a=1, d=1, pagesize=['4kb'])

;#random_addr(name=from_mapping, type=linear, size=0x1000, and_mask=0xfffffffffffff000)
;#random_addr(name=from_mapping_pa, type=physical, size=0x1000, and_mask=0xfffffffffffff000)
;#page_mapping(lin_name=from_mapping, phys_name=from_mapping_pa, v=1, r=1, w=1, x=1, a=1, d=1, secure=1, pagesize=['4kb'])

.section .code, "ax"
    nop
"""
        with tempfile.NamedTemporaryFile(mode="w", suffix=".s", delete=False) as fh:
            fh.write(asm)
            path = Path(fh.name)
        self.addCleanup(lambda: path.unlink(missing_ok=True))
        fm = _featmgr()
        fm.memory = _secure_memory()
        pool, result, translation = _build_and_readback(path, fm)
        pages = {names[0]: page for page, names in translation.page_names.items()}
        space_result = result.space(pages["from_root"].space)
        secure_bit = 1 << 55
        for name in ("from_root", "from_mapping"):
            va, _pa = result.address_of(pages[name])
            translated = space_result.walk(va)[1]
            self.assertIsNotNone(translated, f"{name} did not translate")
            assert translated is not None
            self.assertTrue(
                translated & secure_bit,
                f"{name} leaf did not encode the secure address bit",
            )
            # A physical name reaches the page by PA, bypassing the leaf: it must be the PA the leaf emits.
            for equate in (f"{name}__phys", f"{name}_pa"):
                self.assertEqual(pool.random_addrs[equate].address, translated, equate)

    def test_non_secure_pin_blocks_secure_access_probability_promotion(self):
        # secure_access_probability=100 promotes every free physical draw to secure,
        # except a phys random_addr with non_secure=1 (pages that must stay reachable
        # after the test leaves the secure world, e.g. CSR save/restore slots).
        asm = """
;#test.name       non_secure_pin
;#test.author     lelmiladi@tenstorrent.com
;#test.arch       rv64
;#test.priv       super
;#test.env        bare_metal
;#test.cpus       1
;#test.paging     sv39
;#test.category   arch
;#test.class      paging
;#test.tags       paging

;#random_addr(name=promoted, type=linear, size=0x1000, and_mask=0xfffffffffffff000)
;#random_addr(name=promoted_pa, type=physical, io=0, secure=0, size=0x1000, and_mask=0xfffffffffffff000)
;#page_mapping(lin_name=promoted, phys_name=promoted_pa, v=1, r=1, w=1, x=1, a=1, d=1, pagesize=['4kb'])

;#random_addr(name=pinned, type=linear, size=0x1000, and_mask=0xfffffffffffff000)
;#random_addr(name=pinned_pa, type=physical, io=0, secure=0, non_secure=1, size=0x1000, and_mask=0xfffffffffffff000)
;#page_mapping(lin_name=pinned, phys_name=pinned_pa, v=1, r=1, w=1, x=1, a=1, d=1, pagesize=['4kb'])

.section .code, "ax"
    nop
"""
        with tempfile.NamedTemporaryFile(mode="w", suffix=".s", delete=False) as fh:
            fh.write(asm)
            path = Path(fh.name)
        self.addCleanup(lambda: path.unlink(missing_ok=True))
        fm = _featmgr()
        fm.secure_mode = RV.RiscvSecureModes.SECURE
        fm.secure_access_probability = 100
        fm.memory = _secure_memory()
        _pool, result, translation = _build_and_readback(path, fm)
        pages = {names[0]: page for page, names in translation.page_names.items()}
        space_result = result.space(pages["promoted"].space)
        secure_bit = 1 << 55
        promoted_pa = space_result.walk(result.address_of(pages["promoted"])[0])[1]
        pinned_pa = space_result.walk(result.address_of(pages["pinned"])[0])[1]
        assert promoted_pa is not None and pinned_pa is not None
        self.assertTrue(promoted_pa & secure_bit, "secure_access_probability=100 did not promote the plain page")
        self.assertFalse(pinned_pa & secure_bit, "non_secure=1 page was promoted to secure")

    def test_htif_section_coexists_with_a_free_modify_pt_page(self):
        # Coverage-only: an exact identity HTIF section (VA==PA pinned at io_htif_addr)
        # must stay pinned there when an unrelated, independently free-drawn modify_pt=1
        # page mapping is also in the test. modify_pt's existing collision-avoidance
        # (root-entry coloring) must keep the two out of the same root PT slot; no
        # ordering/extra_reserved_spans/riemap change is exercised here.
        asm = """
;#test.name       htif_and_modify_pt
;#test.author     ysohail@tenstorrent.com
;#test.arch       rv64
;#test.priv       machine
;#test.env        bare_metal
;#test.cpus       1
;#test.paging     sv39
;#test.category   arch
;#test.class      paging
;#test.tags       paging

;#random_addr(name=mp_lin, type=linear, size=0x1000, and_mask=0xfffffffffffff000)
;#random_addr(name=mp_phys, type=physical, size=0x1000, and_mask=0xfffffffffffff000)
;#page_mapping(lin_name=mp_lin, phys_name=mp_phys, v=1, r=1, w=1, x=1, a=1, d=1, pagesize=['4kb'], modify_pt=1)

.section .code, "ax"
    nop
"""
        with tempfile.NamedTemporaryFile(mode="w", suffix=".s", delete=False) as fh:
            fh.write(asm)
            path = Path(fh.name)
        self.addCleanup(lambda: path.unlink(missing_ok=True))
        fm = _featmgr(paging_mode=RV.RiscvPagingModes.SV39)
        fm.io_htif_addr = 0x70000000
        gen, pool = _prepare(path, fm)
        # Same call the generator's own ``handle_sections("io_htif")`` branch makes.
        gen.add_section_handler(
            name="io_htif",
            size=0x80,
            iscode=False,
            identity_map=True,
            start_addr=fm.io_htif_addr,
        )
        result, translation = build_page_tables(pool, fm, RandNum(seed=1))

        htif_page = next(page for page, names in translation.page_names.items() if names[0] == "io_htif")
        htif_va, htif_pa = result.address_of(htif_page)
        self.assertEqual(htif_va, fm.io_htif_addr)
        self.assertEqual(htif_pa, fm.io_htif_addr)

        mp_page = next(page for page, names in translation.page_names.items() if names[0] == "mp_lin")
        mp_va, _mp_pa = result.address_of(mp_page)

        root_span = _root_entry_span(RV.RiscvPagingModes.SV39)
        self.assertIsNotNone(root_span)
        assert root_span is not None
        self.assertNotEqual(mp_va // root_span, htif_va // root_span, "modify_pt page must color away from the HTIF section's root PT slot")


class TestMultipleGMaps(unittest.TestCase):
    """A VS map bound to a user G map walks its own G tree; a shared page has a GPA in both."""

    ASM = """
;#test.name       multi_gmap
;#test.author     ysohail@tenstorrent.com
;#test.arch       rv64
;#test.priv       super
;#test.env        virtualized
;#test.cpus       1
;#test.paging     sv39
;#test.paging_g   sv39
;#test.category   arch
;#test.class      paging
;#test.tags       paging

;#page_map(name=g1, stage=g, mode=testmode)
;#page_map(name=vs1, gstage=g1)
;#random_addr(name=both_lin, type=linear, size=0x1000, and_mask=0xfffffffffffff000)
;#random_addr(name=both_phys, type=physical, size=0x1000, and_mask=0xfffffffffffff000)
;#page_mapping(lin_name=both_lin, phys_name=both_phys, v=1, r=1, w=1, a=1, d=1, pagesize=['4kb'], page_maps=['map_os', 'vs1'])
;#random_addr(name=os_lin, type=linear, size=0x1000, and_mask=0xfffffffffffff000)
;#page_mapping(lin_name=os_lin, phys_name=&random, v=1, r=1, w=1, a=1, d=1, pagesize=['4kb'])

.section .code, "ax"
    nop
"""

    def _build(self, paging_mode=RV.RiscvPagingModes.SV39):
        with tempfile.NamedTemporaryFile(mode="w", suffix=".s", delete=False) as fh:
            fh.write(self.ASM)
            path = Path(fh.name)
        self.addCleanup(lambda: path.unlink(missing_ok=True))
        fm = _featmgr(paging_mode=paging_mode, paging_g_mode=RV.RiscvPagingModes.SV39, env=RV.RiscvTestEnv.TEST_ENV_VIRTUALIZED)
        return _build_and_readback(path, fm)

    @staticmethod
    def _spaces(translation):
        return {name: space for space, name in translation.space_names.items()}

    @staticmethod
    def _pages(translation, lin_name):
        return {source[0]: page for page, source in translation.page_source.items() if translation.page_names[page][0] == lin_name}

    def test_shared_page_walks_both_gstage_trees(self):
        pool, result, translation = self._build()
        spaces = self._spaces(translation)
        self.assertEqual(set(spaces), {"map_os", "map_hyp", "vs1", "g1", "map_hs"})
        gstage = pool.gstage_of("vs1")
        assert gstage is not None
        self.assertEqual(gstage.name, "g1")
        self.assertNotEqual(pool.get_page_map("g1").sptbr, pool.get_page_map("map_hyp").sptbr)
        both = self._pages(translation, "both_lin")
        self.assertEqual(set(both), {"map_os", "vs1"})
        addrs = {name: result.address_of(page) for name, page in both.items()}
        self.assertEqual(addrs["map_os"], addrs["vs1"])
        va, gpa = addrs["map_os"]
        hpa = result.address(translation.page_hpa[both["map_os"]])
        for vs_name, g_name in (("map_os", "map_hyp"), ("vs1", "g1")):
            self.assertEqual(result.space(spaces[vs_name]).walk(va)[1], gpa, vs_name)
            self.assertEqual(result.space(spaces[g_name]).walk(gpa)[1], hpa, g_name)

    def test_gstage_leaf_mode_fits_every_bound_gmap(self):
        with tempfile.NamedTemporaryFile(mode="w", suffix=".s", delete=False) as fh:
            fh.write(self.ASM.replace("mode=testmode", "mode=sv39"))
            path = Path(fh.name)
        self.addCleanup(lambda: path.unlink(missing_ok=True))
        fm = _featmgr(paging_g_mode=RV.RiscvPagingModes.SV48, env=RV.RiscvTestEnv.TEST_ENV_VIRTUALIZED)
        gen, pool = _prepare(path, fm)
        ppms = {ppm.lin_name: ppm for ppm in pool.get_parsed_page_mappings().values()}
        self.assertEqual(gen._gstage_mode_of(ppms["both_lin"]), RV.RiscvPagingModes.SV39)
        self.assertEqual(gen._gstage_mode_of(ppms["os_lin"]), RV.RiscvPagingModes.SV48)

    def test_runtime_only_page_is_absent_from_the_user_map(self):
        _pool, result, translation = self._build()
        spaces = self._spaces(translation)
        page = self._pages(translation, "os_lin")["map_os"]
        va, gpa = result.address_of(page)
        self.assertEqual(result.space(spaces["map_hyp"]).walk(gpa)[1], result.address(translation.page_hpa[page]))
        self.assertIsNone(result.space(spaces["vs1"]).walk(va)[1])

    def test_bare_vs_sources_each_map_in_its_own_gstage(self):
        _pool, result, translation = self._build(paging_mode=RV.RiscvPagingModes.DISABLE)
        spaces = self._spaces(translation)
        both = self._pages(translation, "both_lin")
        self.assertIs(both["map_os"].space, spaces["map_hyp"])
        self.assertIs(both["vs1"].space, spaces["g1"])
        gpa, hpa = result.address_of(both["vs1"])
        self.assertEqual(result.address_of(both["map_os"]), (gpa, hpa))
        self.assertEqual(result.space(spaces["g1"]).walk(gpa)[1], hpa)


class TestGpaHandles(unittest.TestCase):
    """``guest_phys_name`` / ``guest_phys_addr`` are published and checked against the page's GPA."""

    ASM = """
;#test.name       gpa_handles
;#test.author     ysohail@tenstorrent.com
;#test.arch       rv64
;#test.priv       super
;#test.env        virtualized
;#test.cpus       1
;#test.paging     sv39
;#test.paging_g   sv39
;#test.category   arch
;#test.class      paging
;#test.tags       paging

;#random_addr(name=lin_a, type=linear, size=0x1000, and_mask=0xfffffffffffff000)
;#page_mapping(lin_name=lin_a, phys_addr=0x90000000, guest_phys_name=gpa_a, guest_phys_addr={gpa_addr}, v=1, r=1, w=1, a=1, d=1, pagesize=['4kb'])
;#random_addr(name=lin_b, type=linear, size=0x1000, and_mask=0xfffffffffffff000)
;#random_addr(name=phys_b, type=physical, size=0x1000, and_mask=0xfffffffffffff000)
;#page_mapping(lin_name=lin_b, phys_name=phys_b, guest_phys_name=gpa_b, v=1, r=1, w=1, a=1, d=1, pagesize=['4kb'])
;#random_addr(name=lin_c, type=linear, size=0x1000, and_mask=0xfffffffffffff000)
;#page_mapping(lin_name=lin_c, phys_name={phys_c}, guest_phys_name=gpa_b, v=1, r=1, w=1, a=1, d=1, pagesize=['4kb'])

.section .code, "ax"
    nop
"""

    def _build(self, gpa_addr="0x90000000", phys_c="phys_b", g_mode=RV.RiscvPagingModes.SV39, env=RV.RiscvTestEnv.TEST_ENV_VIRTUALIZED):
        with tempfile.NamedTemporaryFile(mode="w", suffix=".s", delete=False) as fh:
            fh.write(self.ASM.format(gpa_addr=gpa_addr, phys_c=phys_c))
            path = Path(fh.name)
        self.addCleanup(lambda: path.unlink(missing_ok=True))
        return _build_and_readback(path, _featmgr(paging_g_mode=g_mode, env=env))

    def test_guest_phys_name_is_the_pages_gpa(self):
        pool, _result, _translation = self._build()
        addrs = pool.random_addrs
        self.assertEqual(addrs["gpa_a"].address, 0x90000000)
        self.assertEqual(addrs["gpa_b"].address, addrs["lin_b__gpa"].address)
        self.assertEqual(addrs["gpa_b"].address, addrs["lin_c__gpa"].address)

    def test_guest_phys_addr_is_exact(self):
        pool, _result, _translation = self._build(gpa_addr="0x90200000")
        self.assertEqual(pool.random_addrs["gpa_a"].address, 0x90200000)
        self.assertEqual(pool.random_addrs["lin_a__gpa"].address, 0x90200000)

    def test_bare_gstage_gpa_is_the_hpa(self):
        pool, _result, _translation = self._build(g_mode=RV.RiscvPagingModes.DISABLE)
        addrs = pool.random_addrs
        self.assertEqual(addrs["gpa_a"].address, 0x90000000)
        self.assertEqual(addrs["gpa_b"].address, addrs["phys_b"].address)

    def test_bare_gstage_secure_gpa_carries_the_secure_bit(self):
        # Bare G-stage: the GPA is the HPA, so every GPA handle of a secure page carries bit 55, as its VS leaf does.
        asm = self.ASM.replace("phys_name=phys_b, guest_phys_name=gpa_b,", "phys_name=phys_b, guest_phys_name=gpa_b, secure=1,")
        with tempfile.NamedTemporaryFile(mode="w", suffix=".s", delete=False) as fh:
            fh.write(asm.format(gpa_addr="0x90000000", phys_c="phys_b"))
            path = Path(fh.name)
        self.addCleanup(lambda: path.unlink(missing_ok=True))
        fm = _featmgr(paging_g_mode=RV.RiscvPagingModes.DISABLE, env=RV.RiscvTestEnv.TEST_ENV_VIRTUALIZED)
        fm.memory = _secure_memory()
        pool, result, translation = _build_and_readback(path, fm)
        addrs = pool.random_addrs
        page = next(page for page, names in translation.page_names.items() if names[0] == "lin_b")
        translated = result.space(page.space).walk(result.address_of(page)[0])[1]
        assert translated is not None
        self.assertTrue(translated & (1 << 55))
        for name in ("phys_b", "gpa_b", "lin_b__gpa", "lin_c__gpa", "lin_b__phys", "lin_c__phys"):
            self.assertEqual(addrs[name].address, translated, name)

    def test_bare_vs_gpa_is_the_va(self):
        pool, _result, _translation = self._build_bare_vs()
        addrs = pool.random_addrs
        self.assertEqual(addrs["gpa_a"].address, 0x90000000)
        self.assertEqual(addrs["gpa_b"].address, addrs["lin_b"].address)
        self.assertEqual(addrs["gpa_c"].address, addrs["lin_c"].address)

    def _build_bare_vs(self):
        # Bare VS: GPA == VA, so pin lin_a where guest_phys_addr says, and lin_c (another VA) gets its own guest_phys_name.
        asm = self.ASM.replace("lin_name=lin_a,", "lin_addr=0x90000000,").replace("guest_phys_addr={gpa_addr}", "guest_phys_addr=0x90000000")
        asm = asm.replace("phys_name={phys_c}, guest_phys_name=gpa_b", "phys_name={phys_c}, guest_phys_name=gpa_c")
        with tempfile.NamedTemporaryFile(mode="w", suffix=".s", delete=False) as fh:
            fh.write(asm.format(phys_c="phys_b"))
            path = Path(fh.name)
        self.addCleanup(lambda: path.unlink(missing_ok=True))
        fm = _featmgr(paging_mode=RV.RiscvPagingModes.DISABLE, paging_g_mode=RV.RiscvPagingModes.SV39, env=RV.RiscvTestEnv.TEST_ENV_VIRTUALIZED)
        return _build_and_readback(path, fm)

    def test_guest_phys_addr_must_fit_the_gstage(self):
        with self.assertRaisesRegex(ValueError, "page_mapping lin_a fixes GPA 0x200000000000, wider than the 39-bit GPA space"):
            self._build(gpa_addr="0x200000000000")

    def test_bare_vs_fixed_section_must_fit_the_gstage(self):
        fm = _featmgr(paging_mode=RV.RiscvPagingModes.DISABLE, paging_g_mode=RV.RiscvPagingModes.SV39, env=RV.RiscvTestEnv.TEST_ENV_VIRTUALIZED)
        _gen, pool = _prepare(_TESTS / "test.s", fm)
        pool.section_specs.append(SectionSpec(name="mmio", phys_name="mmio_phys", size=0x1000, phys=_Placement(exact=1 << 40), lin=_Placement(), identity=True))
        with self.assertRaisesRegex(ValueError, "section mmio fixes GPA 0x10000000000"):
            build_page_tables(pool, fm, RandNum(seed=1))

    def _build_mmio_redeclared(self, paging_mode=RV.RiscvPagingModes.SV39, priv_mode=RV.RiscvPrivileges.SUPER):
        # --map_imsic_pages declares the generator's own IMSIC section page again, with guest_phys_addr.
        asm = self.ASM.replace("lin_name=lin_a, phys_addr=0x90000000,", "lin_name=mmio_lin, phys_addr=0x90000000,").replace(";#random_addr(name=lin_a,", ";#random_addr(name=unused_a,")
        with tempfile.NamedTemporaryFile(mode="w", suffix=".s", delete=False) as fh:
            fh.write(asm.format(gpa_addr="0x90000000", phys_c="phys_b"))
            path = Path(fh.name)
        self.addCleanup(lambda: path.unlink(missing_ok=True))
        fm = _featmgr(paging_mode=paging_mode, paging_g_mode=RV.RiscvPagingModes.SV39, env=RV.RiscvTestEnv.TEST_ENV_VIRTUALIZED)
        fm.priv_mode = priv_mode
        _gen, pool = _prepare(path, fm)
        pool.section_specs.append(SectionSpec(name="mmio", phys_name="mmio_phys", size=0x1000, phys=_Placement(exact=0x90000000), lin=_Placement(), identity=True))
        result, translation = build_page_tables(pool, fm, RandNum(seed=1))
        page = next(page for spec, page, _is_page in translation.sections if spec.name == "mmio")
        self.assertEqual(result.address_of(page)[0], 0x90000000)
        self.assertEqual(result.address(translation.page_gpa[page]), 0x90000000)
        return result, translation

    def test_mmio_section_takes_a_page_mappings_fixed_gpa(self):
        self._build_mmio_redeclared()

    def test_bare_vs_mmio_section_and_page_mapping_share_one_hs_leaf(self):
        # Bare VS: the page_mapping's G-stage u=1 seed must not reach its map_hs mirror leaf.
        for priv_mode, u in ((RV.RiscvPrivileges.SUPER, 0), (RV.RiscvPrivileges.USER, 1)):
            with self.subTest(priv=priv_mode.name):
                result, translation = self._build_mmio_redeclared(RV.RiscvPagingModes.DISABLE, priv_mode)
                hs = result.space(next(space for space, name in translation.space_names.items() if name == "map_hs"))
                steps, hpa = hs.walk(0x90000000)
                self.assertEqual(hpa, 0x90000000)
                self.assertEqual(dict(hs.pte_entries())[steps[-1].pte_addr] >> 4 & 1, u)

    def test_shared_guest_phys_name_needs_a_shared_hpa(self):
        with self.assertRaisesRegex(ValueError, "guest_phys_name=gpa_b maps one GPA to two HPAs"):
            self._build(phys_c="&random")

    def _build_private(self, phys_b):
        # --private_maps copies lin_b per private map, suffixing lin/phys/guest_phys_name with .map1.
        asm = self.ASM.replace(";#test.paging_g   sv39\n", ";#test.paging_g   sv39\n;#page_map(name=map0, mode=sv39)\n;#page_map(name=map1, mode=sv39)\n")
        asm = asm.replace(
            "phys_name=phys_b, guest_phys_name=gpa_b, v=1, r=1, w=1, a=1, d=1, pagesize=['4kb'])",
            f"phys_name={phys_b}, guest_phys_name=gpa_b, v=1, r=1, w=1, a=1, d=1, pagesize=['4kb'], page_maps=['map0', 'map1'])",
        )
        asm = asm.replace("phys_name={phys_c}, guest_phys_name=gpa_b", "phys_name={phys_c}, guest_phys_name=gpa_c")
        with tempfile.NamedTemporaryFile(mode="w", suffix=".s", delete=False) as fh:
            fh.write(asm.format(gpa_addr="0x90000000", phys_c="&random"))
            path = Path(fh.name)
        self.addCleanup(lambda: path.unlink(missing_ok=True))
        fm = _featmgr(paging_g_mode=RV.RiscvPagingModes.SV39, env=RV.RiscvTestEnv.TEST_ENV_VIRTUALIZED)
        fm.private_maps = True
        pool, _result, _translation = _build_and_readback(path, fm)
        return pool.random_addrs

    def test_private_map_copies_of_a_named_phys_share_the_gpa(self):
        addrs = self._build_private("phys_b")
        self.assertEqual(addrs["gpa_b"].address, addrs["lin_b.map0__gpa"].address)
        self.assertEqual(addrs["gpa_b"].address, addrs["lin_b.map1__gpa"].address)

    def test_private_map_copies_of_a_random_phys_get_their_own_gpa(self):
        addrs = self._build_private("&random")
        self.assertEqual(addrs["gpa_b"].address, addrs["lin_b.map0__gpa"].address)
        self.assertEqual(addrs["gpa_b.map1"].address, addrs["lin_b.map1__gpa"].address)
        self.assertNotEqual(addrs["gpa_b"].address, addrs["gpa_b.map1"].address)

    def test_ignored_without_virtualization(self):
        pool, _result, _translation = self._build(gpa_addr="0x90200000", phys_c="&random", g_mode=RV.RiscvPagingModes.DISABLE, env=RV.RiscvTestEnv.TEST_ENV_BARE_METAL)
        self.assertNotIn("gpa_a", pool.random_addrs)
        self.assertNotIn("gpa_b", pool.random_addrs)


_GPA_G = ";#random_addr(name=g, type=guest_physical, size=0x1000)\n"


def _mapping(names: str) -> str:
    return f";#page_mapping(lin_name=l, {names}, v=1, r=1, w=1, a=1, d=1, pagesize=['4kb'])\n"


class TestGuestPhysRandomAddr(unittest.TestCase):
    """``guest_phys_name`` resolves like ``phys_name``: a declared ``type=guest_physical`` address, ``name+offset``, ``&random``."""

    HEADER = """
;#test.name       guest_phys_random_addr
;#test.author     ysohail@tenstorrent.com
;#test.arch       rv64
;#test.priv       super
;#test.env        virtualized
;#test.cpus       1
;#test.paging     sv39
;#test.paging_g   sv39
;#test.category   arch
;#test.class      paging
;#test.tags       paging
"""
    BODY = """
;#random_addr(name=win_gpa, type=guest_physical, size=0x4000, and_mask=0xffffffffffffc000)
;#page_mapping(lin_name=lin_0, phys_name=&random, guest_phys_name=win_gpa, v=1, r=1, w=1, a=1, d=1, pagesize=['4kb'])
;#page_mapping(lin_name=lin_1, phys_name=&random, guest_phys_name=win_gpa+0x1000, v=1, r=1, w=1, a=1, d=1, pagesize=['4kb'])
;#page_mapping(lin_name=lin_2, phys_name=&random, guest_phys_name=&random, v=1, r=1, w=1, a=1, d=1, pagesize=['4kb'])
"""

    def _build(self, body=BODY, paging_mode=RV.RiscvPagingModes.SV39, g_mode=RV.RiscvPagingModes.SV39, env=RV.RiscvTestEnv.TEST_ENV_VIRTUALIZED):
        with tempfile.NamedTemporaryFile(mode="w", suffix=".s", delete=False) as fh:
            fh.write(self.HEADER + body + '\n.section .code, "ax"\n    nop\n')
            path = Path(fh.name)
        self.addCleanup(lambda: path.unlink(missing_ok=True))
        return _build_and_readback(path, _featmgr(paging_mode=paging_mode, paging_g_mode=g_mode, env=env))

    def test_pages_follow_the_declared_gpa(self):
        pool, _result, _translation = self._build()
        addrs = pool.random_addrs
        base = addrs["win_gpa"].address
        self.assertEqual(addrs["win_gpa"].type, RV.AddressType.GUEST_PHYSICAL)
        self.assertEqual(base & 0x3FFF, 0)
        self.assertEqual(addrs["lin_0__gpa"].address, base)
        self.assertEqual(addrs["lin_1__gpa"].address, base + 0x1000)
        self.assertLess(base, 1 << resolve.gpa_draw_bits(RV.RiscvPagingModes.SV39))
        self.assertNotIn("&random", addrs)

    def test_bare_gstage_hpa_is_the_declared_gpa(self):
        pool, _result, _translation = self._build(g_mode=RV.RiscvPagingModes.DISABLE)
        addrs = pool.random_addrs
        self.assertEqual(addrs["__auto_phys_lin_0"].address, addrs["win_gpa"].address)
        self.assertEqual(addrs["__auto_phys_lin_1"].address, addrs["win_gpa"].address + 0x1000)

    def test_bare_vs_va_is_the_declared_gpa(self):
        pool, _result, _translation = self._build(paging_mode=RV.RiscvPagingModes.DISABLE)
        addrs = pool.random_addrs
        self.assertEqual(addrs["lin_0"].address, addrs["win_gpa"].address)
        self.assertEqual(addrs["lin_1"].address, addrs["win_gpa"].address + 0x1000)

    def test_bare_vs_rejects_a_declared_lin_too(self):
        body = _GPA_G + ";#random_addr(name=l, type=linear, size=0x1000)\n" + _mapping("phys_name=&random, guest_phys_name=g")
        with self.assertRaisesRegex(ValueError, "bare VS-stage"):
            self._build(body, paging_mode=RV.RiscvPagingModes.DISABLE)

    def test_bare_gstage_rejects_a_declared_phys_too(self):
        body = _GPA_G + ";#random_addr(name=p, type=physical, size=0x1000)\n" + _mapping("phys_name=p, guest_phys_name=g")
        with self.assertRaisesRegex(ValueError, "bare G-stage"):
            self._build(body, g_mode=RV.RiscvPagingModes.DISABLE)

    def test_type_mismatches_are_errors(self):
        cases = {
            "not type=guest_physical": ";#random_addr(name=p, type=physical, size=0x1000)\n" + _mapping("phys_name=&random, guest_phys_name=p"),
            "use guest_phys_name": ";#random_addr(name=g, type=guest_physical, size=0x1000)\n;#page_mapping(lin_name=l, phys_name=g, v=1, r=1, w=1, a=1, d=1, pagesize=['4kb'])\n",
            "property of the backing HPA": ";#random_addr(name=g, type=guest_physical, io=1, size=0x1000)\n",
            "is not a G map": ";#random_addr(name=g, type=guest_physical, gstage=nope, size=0x1000)\n",
        }
        for message, body in cases.items():
            with self.subTest(message=message), self.assertRaisesRegex(ValueError, message):
                self._build(body)

    def test_guest_phys_addr_and_a_declared_name_conflict(self):
        body = _GPA_G + _mapping("phys_name=&random, guest_phys_name=g, guest_phys_addr=0x80000000")
        with self.assertRaisesRegex(ValueError, "both fix its GPA"):
            self._build(body)

    def test_unknown_random_addr_type_is_an_error(self):
        with self.assertRaisesRegex(ValueError, "must be one of"):
            self._build(";#random_addr(name=g, type=guest_linear, size=0x1000)\n")


class TestNonIdentityReadback(unittest.TestCase):
    """The read-back keeps GPA and HPA apart when they differ (fake allocation results)."""

    VA, WINDOW_VA, FRAME_GPA, FRAME_HPA, OFFSET = 0x4000_0000, 0x5000_0000, 0x8010_0000, 0x9020_0000, 0x18

    def _gen(self):
        gen = Generator.__new__(Generator)
        gen.pool = Pool()
        gen.featmgr = _featmgr(paging_g_mode=RV.RiscvPagingModes.SV39, env=RV.RiscvTestEnv.TEST_ENV_VIRTUALIZED)
        return gen

    def test_modify_pt_window_offsets_within_the_frame(self):
        src = MagicMock()
        src.space.stage = Stage.VS
        window, frame = object(), object()
        step = SimpleNamespace(level=0, pte_addr=self.FRAME_GPA + self.OFFSET, pte_backing_addr=self.FRAME_HPA + self.OFFSET)
        space = SimpleNamespace(walk=lambda va: ([step], None))
        addresses = {src: (self.VA, 0), window: (self.WINDOW_VA, self.FRAME_GPA), frame: (self.FRAME_GPA, self.FRAME_HPA)}
        result = SimpleNamespace(space=lambda _s: space, address_of=addresses.__getitem__, address=lambda p: addresses[p][0])
        translation = SimpleNamespace(pt_windows={src: [(0, window, frame)]}, page_names={src: ("lin1", "phys1")})
        gen = self._gen()
        gen._register_pt_window_equates(result, translation)
        addrs = gen.pool.random_addrs
        self.assertEqual(addrs["lin1__pt_level0"].address, self.WINDOW_VA + self.OFFSET)
        self.assertEqual(addrs["lin1__pt_level0__gpa"].address, self.FRAME_GPA + self.OFFSET)
        self.assertEqual(addrs["lin1__pt_level0__phys"].address, self.FRAME_HPA + self.OFFSET)

    def _gstage_pt_equates(self, frame_gpa: int, nonleaf_ps):
        """Register a page's g-stage equates; 4 KiB G leaves map FRAME_GPA's 1 MiB to FRAME_HPA."""
        gpa, hpa = 0x8000_3000, 0xA000_3000
        page = MagicMock()
        page.space.paging_mode = RV.RiscvPagingModes.SV39
        space = SimpleNamespace(is_gstage=False)
        meta = SimpleNamespace(pagesize=RV.RiscvPageSizes.S4KB, gstage_vs_leaf_pagesize=None, gstage_vs_nonleaf_pagesize=nonleaf_ps, vs_frame_gpas={1: frame_gpa})

        def g_walk(addr):
            mapped = self.FRAME_GPA <= addr < self.FRAME_GPA + 0x10_0000
            return [SimpleNamespace(level=0)], self.FRAME_HPA + addr - self.FRAME_GPA if mapped else None

        g_space = SimpleNamespace(paging_mode=RV.RiscvPagingModes.SV39, walk=g_walk)
        gpa_page = SimpleNamespace(space=g_space)
        result = SimpleNamespace(space=lambda s: g_space if s is g_space else space, page_meta=lambda _p: meta, address_of=lambda _p: (self.VA, gpa))
        translation = SimpleNamespace(page_gpa={page: gpa_page})
        gen = self._gen()
        gen._register_gstage_pt_equates(result, translation, page, "lin1", gpa, hpa)
        addrs = gen.pool.random_addrs
        self.assertEqual(addrs["lin1__vsleaf0__gpa"].address, gpa)
        self.assertEqual(addrs["lin1__vsleaf0__phys"].address, hpa)
        return addrs["lin1__vslevel1__gpa"].address, addrs["lin1__vslevel1__phys"].address

    def test_gstage_pt_equates_split_gpa_and_hpa(self):
        self.assertEqual(self._gstage_pt_equates(self.FRAME_GPA, None), (self.FRAME_GPA, self.FRAME_HPA))

    def test_gstage_pt_equates_name_the_g_leaf_smaller_than_declared(self):
        frame = self.FRAME_GPA + 0x5000
        self.assertEqual(self._gstage_pt_equates(frame, RV.RiscvPageSizes.S2MB), (frame, self.FRAME_HPA + 0x5000))


class TestGleafPieceCap(unittest.TestCase):
    """A VS leaf is never split into more than MAX_GLEAF_PIECES G leaves."""

    ASM = """
;#test.name       gleaf_cap
;#test.author     ysohail@tenstorrent.com
;#test.arch       rv64
;#test.priv       super
;#test.env        virtualized
;#test.cpus       1
;#test.paging     sv39
;#test.paging_g   sv39
;#test.category   arch
;#test.class      paging
;#test.tags       paging

;#random_addr(name=lin_big, type=linear, size=0x40000000, and_mask=0xffffffffc0000000)
;#page_mapping(lin_name=lin_big, phys_name=&random, v=1, r=1, w=1, a=1, d=1, pagesize=['1gb'], gstage_vs_leaf_pagesize={gleaf})

.section .code, "ax"
    nop
"""

    def _build(self, gleaf):
        with tempfile.NamedTemporaryFile(mode="w", suffix=".s", delete=False) as fh:
            fh.write(self.ASM.format(gleaf=gleaf))
            path = Path(fh.name)
        self.addCleanup(lambda: path.unlink(missing_ok=True))
        fm = _featmgr(paging_g_mode=RV.RiscvPagingModes.SV39, env=RV.RiscvTestEnv.TEST_ENV_VIRTUALIZED)
        _gen, pool = _prepare(path, fm)
        return pool

    def test_too_small_g_leaves_are_not_picked(self):
        pool = self._build("['4kb', '2mb']")
        ppm = next(p for p in pool.get_parsed_page_mappings().values() if p.lin_name == "lin_big")
        self.assertEqual(ppm.gstage_vs_leaf_final_pagesize, RV.RiscvPageSizes.S2MB)

    def test_only_too_small_g_leaves_is_an_error(self):
        with self.assertRaisesRegex(ValueError, "lin_big: a 1gb VS leaf needs more than 512 G leaves"):
            self._build("['4kb']")


class TestNonIdentityGpa(unittest.TestCase):
    """Every VS page's GPA is drawn apart from its HPA, and the built trees still translate
    VA -> GPA -> HPA to exactly what the equates publish."""

    SEEDS = range(1, 9)

    ASM = """
;#test.name       nonidentity_gpa
;#test.author     ysohail@tenstorrent.com
;#test.arch       rv64
;#test.priv       super
;#test.env        virtualized
;#test.cpus       1
;#test.paging     sv39
;#test.paging_g   sv39
;#test.category   arch
;#test.class      paging
;#test.tags       paging

;#random_addr(name=lin_a, type=linear, size=0x1000, and_mask=0xfffffffffffff000)
;#random_addr(name=phys_a, type=physical, size=0x1000, and_mask=0xfffffffffffff000)
;#page_mapping(lin_name=lin_a, phys_name=phys_a, v=1, r=1, w=1, a=1, d=1, pagesize=['4kb'])
;#random_addr(name=lin_alias, type=linear, size=0x1000, and_mask=0xfffffffffffff000)
;#page_mapping(lin_name=lin_alias, phys_name=phys_a, v=1, r=1, w=1, a=1, d=1, pagesize=['4kb'])
;#random_addr(name=lin_sh, type=linear, size=0x1000, and_mask=0xfffffffffffff000)
;#page_mapping(lin_name=lin_sh, phys_name=phys_a, guest_phys_name=gpa_sh, v=1, r=1, w=1, a=1, d=1, pagesize=['4kb'])
;#random_addr(name=lin_sh2, type=linear, size=0x1000, and_mask=0xfffffffffffff000)
;#page_mapping(lin_name=lin_sh2, phys_name=phys_a, guest_phys_name=gpa_sh, v=1, r=1, w=1, a=1, d=1, pagesize=['4kb'])
;#page_mapping(lin_name=mmio_pg, phys_addr=0x90000000, v=1, r=1, w=1, a=1, d=1, pagesize=['4kb'])
;#random_addr(name=lin_pin, type=linear, size=0x1000, and_mask=0xfffffffffffff000)
;#page_mapping(lin_name=lin_pin, phys_name=&random, guest_phys_addr=0x1234560000, v=1, r=1, w=1, a=1, d=1, pagesize=['4kb'])
;#random_addr(name=lin_blk, type=linear, size=0x10000, and_mask=0xffffffffffff0000)
;#random_addr(name=phys_blk, type=physical, size=0x10000, and_mask=0xffffffffffff0000)
;#page_mapping(lin_name=lin_blk, phys_name=phys_blk, v=1, r=1, w=1, a=1, d=1, pagesize=['4kb'])
;#page_mapping(lin_name=lin_blk+0x1000, phys_name=phys_blk+0x1000, v=1, r=1, w=1, a=1, d=1, pagesize=['4kb'])
;#page_mapping(lin_name=lin_blk+0x2000, phys_name=phys_blk+0x2000, v=1, r=1, w=1, a=1, d=1, pagesize=['4kb'])
;#page_mapping(lin_name=lin_blk+0xf000, phys_name=phys_blk+0xf000, v=1, r=1, w=1, a=1, d=1, pagesize=['4kb'])
;#random_addr(name=lin_ablk, type=linear, size=0x10000, and_mask=0xffffffffffff0000)
;#page_mapping(lin_name=lin_ablk, phys_name=phys_blk, v=1, r=1, w=1, a=1, d=1, pagesize=['4kb'])
;#page_mapping(lin_name=lin_ablk+0x1000, phys_name=phys_blk+0x1000, v=1, r=1, w=1, a=1, d=1, pagesize=['4kb'])
;#page_mapping(lin_name=lin_ablk+0x2000, phys_name=phys_blk+0x2000, v=1, r=1, w=1, a=1, d=1, pagesize=['4kb'])
;#random_addr(name=lin_big, type=linear, size=0x200000, and_mask=0xffffffffffe00000)
;#page_mapping(lin_name=lin_big, phys_name=&random, v=1, r=1, w=1, a=1, d=1, pagesize=['2mb'], gstage_vs_leaf_pagesize=['4kb'])
;#random_addr(name=lin_huge, type=linear, size=0x40000000, and_mask=0xffffffffc0000000)
;#page_mapping(lin_name=lin_huge, phys_name=&random, v=1, r=1, w=1, a=1, d=1, pagesize=['1gb'], gstage_vs_leaf_pagesize=['2mb'])
;#random_addr(name=lin_2m, type=linear, size=0x200000, and_mask=0xffffffffffe00000)
;#page_mapping(lin_name=lin_2m, phys_name=&random, v=1, r=1, w=1, a=1, d=1, pagesize=['2mb'])

.section .code, "ax"
    nop
"""

    def _path(self, asm):
        with tempfile.NamedTemporaryFile(mode="w", suffix=".s", delete=False) as fh:
            fh.write(asm)
            path = Path(fh.name)
        self.addCleanup(lambda: path.unlink(missing_ok=True))
        return path

    @staticmethod
    def _fm(paging_mode=RV.RiscvPagingModes.SV39, paging_g_mode=RV.RiscvPagingModes.SV39):
        fm = _featmgr(paging_mode=paging_mode, paging_g_mode=paging_g_mode, env=RV.RiscvTestEnv.TEST_ENV_VIRTUALIZED)
        fm.memory = Memory(dram_ranges=(DramRange(start=0x80000000, size=0x400000000, name="dram"),))
        return fm

    @staticmethod
    def _build(path, fm, seed, layout=None):
        pool = Pool()
        pool.discrete_tests["dummy"] = DiscreteTest(name="dummy", priv=RV.RiscvPrivileges.MACHINE)
        Parser(path, pool).parse()
        gen = Generator(RandNum(seed=seed), pool, fm)
        gen.process_raw_parsed_page_mappings()
        if layout is not None:
            layout(gen)
        gen.add_page_maps()
        for ppm in pool.get_parsed_page_mappings().values():
            gen.randomize_pagesize(ppm)
        result, translation = build_page_tables(pool, fm, RandNum(seed=seed))
        gen._readback_allocation(result, translation)
        return pool, result, translation

    @staticmethod
    def _two_stage_pages(translation):
        """(lin_name, va page, gpa page, hpa page) for every VS-enabled two-stage page."""
        for page, (lin_name, _phys) in translation.page_names.items():
            gpa_page = translation.page_gpa.get(page)
            if gpa_page is not None and gpa_page is not page:
                yield lin_name, page, gpa_page, translation.page_hpa[page]

    def _check_walks(self, pool, result, translation):
        """Every page walks VA -> GPA -> HPA to its published equates, aligned and non-identity."""
        differ = total = 0
        for lin_name, page, gpa_page, hpa_page in self._two_stage_pages(translation):
            va, _ = result.address_of(page)
            gpa, hpa = result.address(gpa_page), result.address(hpa_page)
            meta = result.page_meta(page)
            vs_bytes = RV.RiscvPageSizes.memory(meta.pagesize)
            g_bytes = RV.RiscvPageSizes.memory(meta.gstage_vs_leaf_pagesize or RV.RiscvPageSizes.S4KB)
            self.assertEqual(result.space(page.space).walk(va + 0x18)[1], gpa + 0x18, lin_name)
            self.assertEqual(result.space(gpa_page.space).walk(gpa + 0x18)[1], hpa + 0x18, lin_name)
            self.assertEqual(gpa % max(vs_bytes, g_bytes), 0, lin_name)
            self.assertEqual(gpa % g_bytes, hpa % g_bytes, lin_name)
            if vs_bytes > g_bytes:
                # The G-leaf pieces back one VS-aligned, contiguous HPA block.
                self.assertEqual(hpa % vs_bytes, 0, lin_name)
                last = vs_bytes // g_bytes - 1
                self.assertEqual(result.space(page.space).walk(va + last * g_bytes)[1], gpa + last * g_bytes, lin_name)
                self.assertEqual(result.space(gpa_page.space).walk(gpa + last * g_bytes)[1], hpa + last * g_bytes, lin_name)
            if "+" not in lin_name:
                self.assertEqual(pool.random_addrs[f"{lin_name}__gpa"].address, gpa, lin_name)
            total += 1
            differ += gpa != hpa
        self.assertGreater(total, 0)
        self.assertGreater(differ, total * 3 // 4, "GPAs are mostly not the HPA")

    def _check_tables(self, result, translation):
        """VS PTE PPNs name GPAs and G PTE PPNs HPAs: every VS table's GPA walks to its frame."""
        g_of = {page.space: gpa_page.space for _l, page, gpa_page, _h in self._two_stage_pages(translation)}
        frames = differ = 0
        for vs_space, g_space in g_of.items():
            vs, g = result.space(vs_space), result.space(g_space)
            views = list(vs.tables())
            gpas = {view.input_base for view in views}
            self.assertNotEqual(views[0].input_base, views[0].backing_addr, "VS root GPA is its HPA")
            for view in views:
                self.assertEqual(g.walk(view.input_base)[1], view.backing_addr)
                frames += 1
                differ += view.input_base != view.backing_addr
                for entry in view.entries:
                    if not entry.leaf:
                        self.assertIn((entry.value >> 10) << 12, gpas, "a VS pointer PPN names no VS table GPA")
            for view in g.tables():
                self.assertEqual(view.input_base, view.backing_addr)
        self.assertGreater(differ, frames // 2, "VS table frames are mostly non-identity")

    _G_INVALID_KNOBS = tuple(k for k in resolve.GSTAGE_LEAF_NONLEAF_ATTRS if k.startswith("v_"))

    def _check_valid_walks(self, result, translation):
        """Each page's implicit walk (its VS PTEs' GPAs, then its leaf GPA) crosses only V=1 G PTEs,
        unless the page itself forced a G PTE invalid."""
        ptes = {}
        checked = 0
        for lin_name, page, gpa_page, _hpa in self._two_stage_pages(translation):
            declared = vars(translation.page_source[page][1])
            if any(declared.get(k) == 0 for k in self._G_INVALID_KNOBS):
                continue
            vs, g = result.space(page.space), result.space(gpa_page.space)
            vs_ptes = ptes.setdefault(page.space, dict(vs.pte_entries()))
            g_ptes = ptes.setdefault(gpa_page.space, dict(g.pte_entries()))
            steps, gpa = vs.walk(result.address(page))
            accessed = []
            for step in steps:
                accessed.append(step.pte_addr)
                if not vs_ptes.get(step.pte_addr, 1) & 1:
                    break
            else:
                accessed.append(gpa)
            for addr in accessed:
                invalid = [s for s in g.walk(addr)[0] if not g_ptes.get(s.pte_addr, 1) & 1]
                self.assertFalse(invalid, f"{lin_name}: GPA 0x{addr:x} crosses an invalid G PTE at 0x{invalid[0].pte_addr:x}" if invalid else "")
            checked += 1
        self.assertGreater(checked, 0)

    def test_walks_cross_only_valid_gstage_ptes(self):
        # test_vs.s forces G PTEs invalid (v_leaf_gnonleaf=0, v_nonleaf_gnonleaf=0, ...) for single pages.
        for vs_mode, g_mode in ((RV.RiscvPagingModes.SV39, RV.RiscvPagingModes.SV48), (RV.RiscvPagingModes.SV48, RV.RiscvPagingModes.SV39)):
            for name in ("test_vs.s", "test_vs_gstage.s"):
                for seed in self.SEEDS:
                    with self.subTest(test=name, vs=vs_mode.name, g=g_mode.name, seed=seed):
                        try:
                            _pool, result, translation = self._build(_TESTS / name, self._fm(paging_mode=vs_mode, paging_g_mode=g_mode), seed)
                        except ValueError as error:
                            if "is the root level" not in str(error):
                                raise
                            continue
                        self._check_valid_walks(result, translation)

    def test_sv57_gpas_fit_a_pte_ppn(self):
        sv57 = RV.RiscvPagingModes.SV57
        for name in ("test.s", "test_vs.s"):
            for seed in self.SEEDS:
                with self.subTest(test=name, seed=seed):
                    _pool, result, translation = self._build(_TESTS / name, self._fm(paging_mode=sv57, paging_g_mode=sv57), seed)
                    for lin_name, page, gpa_page, _hpa in self._two_stage_pages(translation):
                        self.assertLess(result.address(gpa_page), 1 << 56, lin_name)
                    vs_spaces = {page.space for _l, page, _g, _h in self._two_stage_pages(translation)}
                    for space in vs_spaces:
                        for view in result.space(space).tables():
                            self.assertLess(view.input_base, 1 << 56)
                            for entry in view.entries:
                                self.assertEqual((entry.value >> 54) & 0x7F, 0, f"VS PTE 0x{entry.value:x} sets reserved bits")

    def test_test_files_walk_through_random_gpas(self):
        for name in ("test_vs.s", "test_excp.s", "test_vs_gstage.s", "test_vs_multi_gstage.s"):
            for seed in self.SEEDS:
                with self.subTest(test=name, seed=seed):
                    try:
                        pool, result, translation = self._build(_TESTS / name, self._fm(), seed)
                    except ValueError as error:
                        if "is the root level" not in str(error):
                            raise
                        continue  # a pagesize pick this harness does not exclude; fails with the flag off too
                    self._check_walks(pool, result, translation)
                    self._check_tables(result, translation)
                    self._check_valid_walks(result, translation)

    def test_sv48_vs_over_sv39_g(self):
        for seed in self.SEEDS:
            with self.subTest(seed=seed):
                pool, result, translation = self._build(_TESTS / "test_vs.s", self._fm(paging_mode=RV.RiscvPagingModes.SV48), seed)
                self._check_walks(pool, result, translation)

    def test_directed_shapes(self):
        for seed in self.SEEDS:
            with self.subTest(seed=seed):
                pool, result, translation = self._build(self._path(self.ASM), self._fm(), seed)
                self._check_walks(pool, result, translation)
                self._check_tables(result, translation)
                pages = {names[0]: page for page, names in translation.page_names.items() if page in translation.page_source}
                gpa = {lin: result.address(translation.page_gpa[page]) for lin, page in pages.items()}
                hpa = {lin: result.address(translation.page_hpa[page]) for lin, page in pages.items()}
                # Aliases share the HPA; GPAs are independent unless they share a guest_phys_name.
                self.assertEqual(len({hpa[n] for n in ("lin_a", "lin_alias", "lin_sh", "lin_sh2")}), 1)
                self.assertEqual(len({gpa[n] for n in ("lin_a", "lin_alias", "lin_sh")}), 3)
                self.assertEqual(gpa["lin_sh"], gpa["lin_sh2"])
                self.assertEqual(pool.random_addrs["gpa_sh"].address, gpa["lin_sh"])
                # Fixed phys keeps VA == HPA; its GPA is free.
                self.assertEqual(hpa["mmio_pg"], 0x90000000)
                self.assertEqual(pool.random_addrs["mmio_pg"].address, 0x90000000)
                self.assertNotEqual(gpa["mmio_pg"], 0x90000000)
                self.assertEqual(gpa["lin_pin"], 0x1234560000)
                # A num_pages block is contiguous and 64 KiB aligned in GPA; an alias block in its own GPAs.
                for base, other in (("lin_blk", "lin_ablk"), ("lin_ablk", "lin_blk")):
                    self.assertEqual(gpa[base] % 0x10000, 0, base)
                    for k in (1, 2):
                        self.assertEqual(gpa[f"{base}+0x{k}000"], gpa[base] + k * 0x1000, base)
                        self.assertEqual(hpa[f"{base}+0x{k}000"], hpa[other] + k * 0x1000, base)
                    self.assertNotEqual(gpa[base], gpa[other])
                self.assertEqual(gpa["lin_blk+0xf000"], gpa["lin_blk"] + 0xF000)

    def test_bare_vs_gpa_is_the_va(self):
        for seed in self.SEEDS:
            with self.subTest(seed=seed):
                pool, result, translation = self._build(_TESTS / "test_vs.s", self._fm(paging_mode=RV.RiscvPagingModes.DISABLE), seed)
                checked = 0
                for page, (lin_name, _phys) in translation.page_names.items():
                    if page not in translation.page_source or "+" in lin_name:
                        continue
                    gpa, hpa = result.address_of(page)
                    self.assertIs(translation.page_gpa[page], page)
                    self.assertEqual(pool.random_addrs[f"{lin_name}__gpa"].address, pool.random_addrs[lin_name].address)
                    self.assertEqual(result.space(page.space).walk(gpa)[1], hpa)
                    checked += 1
                self.assertGreater(checked, 0)

    def test_bare_gstage_gpa_is_the_phys(self):
        fm = self._fm(paging_g_mode=RV.RiscvPagingModes.DISABLE)
        pool, _result, translation = self._build(self._path(self.ASM.replace(", guest_phys_addr=0x1234560000", "")), fm, 1)
        self.assertFalse(translation.page_gpa)
        self.assertEqual(pool.random_addrs["lin_a__gpa"].address, pool.random_addrs["phys_a"].address)

    def test_guest_phys_name_across_gstages(self):
        extra = (
            ";#random_addr(name=g1_lin, type=linear, size=0x1000, and_mask=0xfffffffffffff000)\n"
            ";#page_mapping(lin_name=g1_lin, phys_name=both_phys, guest_phys_name=gx, v=1, r=1, w=1, a=1, d=1, pagesize=['4kb'], page_maps=['vs1'])\n"
            ";#random_addr(name=os_lin2, type=linear, size=0x1000, and_mask=0xfffffffffffff000)\n"
            ";#page_mapping(lin_name=os_lin2, phys_name=both_phys, guest_phys_name=gx, v=1, r=1, w=1, a=1, d=1, pagesize=['4kb'])\n"
        )
        asm = TestMultipleGMaps.ASM.replace("\n.section .code", extra + "\n.section .code")
        for seed in self.SEEDS:
            with self.subTest(seed=seed):
                pool, result, translation = self._build(self._path(asm), self._fm(), seed)
                self._check_walks(pool, result, translation)
                by_map = {(names[0], translation.page_source[p][0]): p for p, names in translation.page_names.items() if p in translation.page_source}
                both = {result.address(translation.page_gpa[by_map[("both_lin", m)]]) for m in ("map_os", "vs1")}
                self.assertEqual(len(both), 1, "a page's GPA agrees across G maps")
                gx = {result.address(translation.page_gpa[by_map[k]]) for k in (("g1_lin", "vs1"), ("os_lin2", "map_os"))}
                self.assertEqual(gx, {pool.random_addrs["gx"].address})

    def test_guest_phys_name_needs_one_hpa(self):
        asm = self.ASM.replace("lin_name=lin_sh2, phys_name=phys_a", "lin_name=lin_sh2, phys_name=&random")
        with self.assertRaisesRegex(ValueError, "guest_phys_name=gpa_sh maps one GPA to two HPAs"):
            self._build(self._path(asm), self._fm(), 1)


class TestHsMirror(unittest.TestCase):
    """``map_hs``: HS's satp walk of every runtime-map VA lands on the same HPA as the guest's two-stage walk."""

    SEEDS = range(1, 5)
    FILES = ("test_vs.s", "test_excp.s", "test_vs_gstage.s", "test_vs_multi_gstage.s")

    @staticmethod
    def _space(translation, name):
        return next(space for space, n in translation.space_names.items() if n == name)

    def _runtime_pages(self, translation):
        """Every runtime-map source page: page mappings, sections and modify_pt windows."""
        pages = {p for p, (map_name, _ppm) in translation.page_source.items() if map_name == "map_os"}
        pages |= {page for _spec, page, is_page in translation.sections if is_page}
        pages |= {window for windows in translation.pt_windows.values() for _lvl, window, _frame in windows if window.space == self._space(translation, "map_os")}
        return pages

    def _check(self, result, translation, bare_vs):
        hs = result.space(self._space(translation, "map_hs"))
        g = result.space(self._space(translation, "map_hyp"))
        vs = None if bare_vs else result.space(self._space(translation, "map_os"))
        checked = 0
        for page in self._runtime_pages(translation):
            base = result.address(page)
            size = RV.RiscvPageSizes.memory(page.pagesize)
            for off in sorted({0x18, size // 2 + 0x18, size - 0x1000 + 0x18}):
                va = base + off
                gpa = va if vs is None else vs.walk(va)[1]
                hpa = None if gpa is None else g.walk(gpa)[1]
                if hpa is None:
                    continue  # past the G leaves a VS leaf is split into
                self.assertEqual(hs.walk(va)[1], hpa, f"VA 0x{va:x}")
                checked += 1
        self.assertGreater(checked, 0)

    @staticmethod
    def _with_sections(fm):
        """Lay out the runtime/code/io_htif/test_execution_data sections as ``handle_sections`` does."""
        fm.reset_pc = 0x80000000
        fm.supported_priv_modes = [RV.RiscvPrivileges.MACHINE, RV.RiscvPrivileges.SUPER, RV.RiscvPrivileges.USER]
        fm.configure_mock(more_os_pages=False, randomize_code_location=False, identity_map_code=False)
        fm.uses_link_sections.return_value = False
        fm.io_htif_addr = 0x70000000

        def layout(gen):
            # The mock's truthy wysiwyg keeps the Runtime minimal; the layout needs it off.
            fm.wysiwyg = False
            for section in ("runtime", "code", "io_htif", "test_execution_data"):
                gen.handle_sections(section)

        return layout

    def _run(self, name, paging_mode, seed, sections=False):
        fm = TestNonIdentityGpa._fm(paging_mode=paging_mode)
        layout = self._with_sections(fm) if sections else None
        try:
            _pool, result, translation = TestNonIdentityGpa._build(_TESTS / name, fm, seed, layout=layout)
        except ValueError as error:
            if "is the root level" not in str(error):
                raise
            return
        self._check(result, translation, paging_mode == RV.RiscvPagingModes.DISABLE)
        if sections:
            self.assertTrue(any(is_page for _spec, _page, is_page in translation.sections))

    def test_paged_vs(self):
        for name in self.FILES:
            for seed in self.SEEDS:
                with self.subTest(test=name, seed=seed):
                    self._run(name, RV.RiscvPagingModes.SV39, seed)

    def test_bare_vs(self):
        for name in ("test_vs.s", "test_excp.s"):
            for seed in self.SEEDS:
                with self.subTest(test=name, seed=seed):
                    self._run(name, RV.RiscvPagingModes.DISABLE, seed, sections=True)

    def test_split_pieces(self):
        with tempfile.NamedTemporaryFile(mode="w", suffix=".s", delete=False) as fh:
            fh.write(TestNonIdentityGpa.ASM)
        path = Path(fh.name)
        self.addCleanup(lambda: path.unlink(missing_ok=True))
        for seed in self.SEEDS:
            with self.subTest(seed=seed):
                _pool, result, translation = TestNonIdentityGpa._build(path, TestNonIdentityGpa._fm(), seed)
                self._check(result, translation, False)
                hs = self._space(translation, "map_hs")
                big = next(p for p, names in translation.page_names.items() if names[0] == "lin_big" and p in translation.page_source)
                hpa = result.address(translation.page_hpa[big])
                va = result.address(big)
                # 2 MiB VS over 4 KiB G: piece k of the mirror lands k pages into the contiguous HPA block.
                for k in (0, 1, 511):
                    self.assertEqual(result.space(hs).walk(va + k * 0x1000 + 0x8)[1], hpa + k * 0x1000 + 0x8)

    def test_no_mirror_without_gstage(self):
        fm = TestNonIdentityGpa._fm(paging_g_mode=RV.RiscvPagingModes.DISABLE)
        _pool, _result, translation = TestNonIdentityGpa._build(_TESTS / "test_vs.s", fm, 1)
        self.assertNotIn("map_hs", translation.space_names.values())


class TestUpperHalfLinAddr(unittest.TestCase):
    """``lin_addr`` is the architectural VA a test executes against, so an upper-half
    (sign-extended) one places the page at the top of the address space -- and the same
    literal does so in every paging mode, since sv39/48/57 share the canonical form."""

    TOP_PAGE = 0xFFFFFFFFFFFFF000

    def _build_top_page(self, paging_mode, lin_addr=None):
        asm = f"""
;#test.name       upper_half_lin_addr
;#test.author     ysohail@tenstorrent.com
;#test.arch       rv64
;#test.priv       supervisor
;#test.env        bare_metal
;#test.cpus       1
;#test.paging     sv39
;#test.category   arch
;#test.class      paging
;#test.tags       paging

;#page_mapping(lin_addr={self.TOP_PAGE if lin_addr is None else lin_addr:#x}, phys_name=&random, v=1, r=1, w=1, a=1, d=1, pagesize=['4kb'])

.section .code, "ax"
    nop
"""
        with tempfile.NamedTemporaryFile(mode="w", suffix=".s", delete=False) as fh:
            fh.write(asm)
            path = Path(fh.name)
        self.addCleanup(lambda: path.unlink(missing_ok=True))
        result, translation = _build(path, _featmgr(paging_mode=paging_mode))
        page = next(page for page, names in translation.page_names.items() if names[0].startswith("__auto_lin_"))
        return result, page

    def test_top_page_maps_and_translates_in_every_mode(self):
        for mode in (RV.RiscvPagingModes.SV39, RV.RiscvPagingModes.SV48, RV.RiscvPagingModes.SV57):
            with self.subTest(mode=mode.name):
                result, page = self._build_top_page(mode)
                va, pa = result.address_of(page)
                self.assertEqual(va, self.TOP_PAGE)
                self.assertEqual(result.space(page.space).walk(va)[1], pa)

    def test_a_non_canonical_lin_addr_is_rejected(self):
        with self.assertRaisesRegex(ValueError, "not a canonical SV39 address"):
            self._build_top_page(RV.RiscvPagingModes.SV39, lin_addr=0x0000FFFFFFFFF000)


class TestFailureReports(unittest.TestCase):
    """A RieMap failure raised through build_page_tables names RiescueD's directives."""

    def test_overlapping_pinned_mappings_name_both_directives_and_the_shared_span(self):
        asm = """
;#test.name       overlapping_pins
;#test.author     ysohail@tenstorrent.com
;#test.arch       rv64
;#test.priv       supervisor
;#test.env        bare_metal
;#test.cpus       1
;#test.paging     sv39
;#test.category   arch
;#test.class      paging
;#test.tags       paging

;#page_mapping(lin_addr=0x50000000, phys_name=&random, v=1, r=1, w=1, x=1, a=1, d=1, pagesize=['2mb'])
;#page_mapping(lin_addr=0x50001000, phys_name=&random, v=1, r=1, w=1, x=1, a=1, d=1, pagesize=['4kb'])

.section .code, "ax"
    nop
"""
        with tempfile.NamedTemporaryFile(mode="w", suffix=".s", delete=False) as fh:
            fh.write(asm)
            path = Path(fh.name)
        self.addCleanup(lambda: path.unlink(missing_ok=True))
        with self.assertRaises(AllocationConflict) as raised:
            _build(path, _featmgr())
        text = str(raised.exception)
        self.assertEqual(raised.exception.kind, FailureKind.CLAIM_OVERLAP)
        self.assertIn("cannot be placed: page::map_os::__auto_lin_0x50001000 (__auto_lin_0x50001000 -> ", text)
        self.assertIn("pins: page::map_os::__auto_lin_0x50000000 (__auto_lin_0x50000000 -> ", text)
        self.assertIn("both claim [0x50001000, 0x50002000)", text)
        self.assertNotIn("Page(", text)


class TestPtePma(unittest.TestCase):
    """``pma_*``: the frames holding a mapping's PTEs land inside the requested PMA.

    The fixture's DRAM range is non-cacheable, so a cacheable request takes an entry of its own."""

    _LIN1 = ";#random_addr(name=lin1, type=linear, size=0x1000, and_mask=0xfffffffffffff000)\n"
    _MAP1 = ";#page_mapping(lin_name=lin1, phys_name=&random, v=1, r=1, w=1, a=1, d=1, pagesize=['4kb'], "

    @staticmethod
    def _two_stage():
        return _featmgr(paging_mode=RV.RiscvPagingModes.SV39, paging_g_mode=RV.RiscvPagingModes.SV39, env=RV.RiscvTestEnv.TEST_ENV_VIRTUALIZED)

    @staticmethod
    def _bare_vs():
        return _featmgr(paging_mode=RV.RiscvPagingModes.DISABLE, paging_g_mode=RV.RiscvPagingModes.SV39, env=RV.RiscvTestEnv.TEST_ENV_VIRTUALIZED)

    @staticmethod
    def _randomized(fm):
        fm.enable_pma_randomization = True
        fm.num_pmas = 64
        fm.shift_pma_on_load = 0
        fm.io_htif_addr = fm.io_imsic_mfile_addr = fm.io_imsic_sfile_addr = fm.io_imsic_vsfile_addr = None
        fm.io_maplic_addr = fm.io_maplic_size = fm.io_saplic_addr = fm.io_saplic_size = None
        fm.debug_rom_address = fm.debug_rom_size = fm.debug_rom_data_address = None
        fm.reset_pc = 0x8000_0000
        return fm

    def _build(self, mappings: str, fm, seed: int = 1):
        asm = f"""
;#test.name       pte_pma
;#test.author     ysohail@tenstorrent.com
;#test.arch       rv64
;#test.priv       supervisor
;#test.env        bare_metal
;#test.cpus       1
;#test.paging     sv39
;#test.category   arch
;#test.class      paging
;#test.tags       paging

;#random_addr(name=plain, type=linear, size=0x1000, and_mask=0xfffffffffffff000)
;#page_mapping(lin_name=plain, phys_name=&random, v=1, r=1, w=1, a=1, d=1, pagesize=['4kb'])
{mappings}

.section .code, "ax"
    nop
"""
        with tempfile.NamedTemporaryFile(mode="w", suffix=".s", delete=False) as fh:
            fh.write(asm)
            path = Path(fh.name)
        self.addCleanup(lambda: path.unlink(missing_ok=True))
        gen, pool = _prepare(path, fm)
        self._gens[id(pool)] = gen
        gen.rng = RandNum(seed=seed)
        gen._place([])
        assert pool.allocation_result is not None and pool.page_translation is not None
        return pool, pool.allocation_result, pool.page_translation

    def setUp(self):
        self._gens: dict = {}

    def _regions(self, pool, lin_name: str) -> dict:
        """``{(level, glevel): PmaInfo}`` of the PMA region serving each of ``lin_name``'s ``pma_*`` frames."""
        domain = self._gens[id(pool)].domains.pma
        ppm = next(ppm for ppm in pool.get_parsed_page_mappings().values() if ppm.lin_name == lin_name)
        keys = {f"pte_{lin_name}_{pte_key_name(key)}": key for key, needs in ppm.pte_needs.items() if domain in needs}
        regions: dict = {}
        for placed in pool.allocation_result.domain_regions(domain):
            if placed.host is not None and isinstance(placed.host.tag, PmaInfo):
                info = placed.host.tag
            else:
                info = next(info for info in pool.pma_regions.entries() if (info.pma_address, info.pma_size) == (placed.base, placed.size))
            for member in placed.members:
                owner = pool.page_translation.need_owners.get(member)
                if owner is not None and owner.name in keys:
                    regions.setdefault(keys[owner.name], info)
        # A space-wide root is one frame named by the first key asking for it; its other keys share its region.
        gen = self._gens[id(pool)]
        for map_name in pool.maps_for_mapping(ppm, gen.featmgr.private_maps):
            mode, g_mode, gmap = gen._map_modes(map_name)
            roots: dict = {}
            for key in keys.values():
                roots.setdefault(pte_root_target(key, map_name, gmap, mode, g_mode), []).append(key)
            roots.pop(None, None)
            for group in roots.values():
                found = next((regions[key] for key in group if key in regions), None)
                if found is not None:
                    for key in group:
                        regions.setdefault(key, found)
        return regions

    @staticmethod
    def _steps(result, translation, lin_name: str, gstage: bool = False) -> dict:
        """``{level: WalkStep}`` of ``lin_name``'s own (VS / single-stage) walk."""
        name = "map_hyp" if gstage else "map_os"
        space = next(s for s in result.spaces() if translation.space_names.get(s.space) == name)
        page = next(page for page, names in translation.page_names.items() if names[0] == lin_name and page.space is space.space)
        va, _pa = result.address_of(page)
        steps, _ = space.walk(va)
        return {step.level: step for step in steps}

    def _walk(self, result, translation, lin_name: str, gstage: bool = False) -> dict:
        """``{level: pte_addr}`` of ``lin_name``'s own walk."""
        return {level: step.pte_addr for level, step in self._steps(result, translation, lin_name, gstage).items()}

    @staticmethod
    def _gwalk(result, gpa: int) -> dict:
        g = next(s for s in result.spaces() if s.is_gstage)
        steps, _ = g.walk(gpa)
        return {step.level: step.pte_addr for step in steps}

    def _assert_in(self, info, addr: int, what: str):
        self.assertTrue(info.pma_name.startswith("pma_pte_"), f"{what}: {info!r} is not a region created for page tables")
        self.assertTrue(info.pma_size and info.contains_address(addr), f"{what} PTE at 0x{addr:x} is outside {info!r}")

    _ALL_LEVELS = "pma_kind=main, pma_cacheable=1, pma_kind_nonleaf=main, pma_cacheable_nonleaf=1"

    def test_leaf_and_nonleaf_place_every_level(self):
        for fm in (_featmgr(), self._randomized(_featmgr())):
            with self.subTest(randomized=fm.enable_pma_randomization):
                pool, result, translation = self._build(self._LIN1 + self._MAP1 + self._ALL_LEVELS + ")", fm)
                regions = self._regions(pool, "lin1")
                self.assertEqual(set(regions), {(0, None), (1, None), (2, None)})
                region = regions[(0, None)]
                self.assertTrue(all(info is region for info in regions.values()), "frames with equal attributes share one region")
                self.assertEqual((region.attrs.kind, region.attrs.cacheable, region.attrs.pt_read, region.attrs.pt_write), (PmaKind.MAIN, True, True, True))
                self.assertIn(region, pool.pma_regions.entries(), "a new PTE region is registered for pmacfg emission")
                walk = self._walk(result, translation, "lin1")
                self.assertEqual(set(walk), {0, 1, 2})
                for level, addr in walk.items():
                    self._assert_in(region, addr, f"lin1 level {level}")
                # The root is shared by the map; an unconstrained mapping never shares a constrained table.
                for level, addr in self._walk(result, translation, "plain").items():
                    if level < 2:
                        self.assertFalse(region.contains_address(addr), f"plain level {level} PTE landed in lin1's PTE region")

    def test_plain_places_leaf_table(self):
        for pagesize, leaf in (("4kb", 0), ("2mb", 1)):
            with self.subTest(pagesize=pagesize):
                pool, result, translation = self._build(
                    ";#random_addr(name=lin1, type=linear, size=0x200000, and_mask=0xffffffffffe00000)\n"
                    f";#page_mapping(lin_name=lin1, phys_name=&random, v=1, r=1, w=1, a=1, d=1, pagesize=['{pagesize}'], pma_cacheable=1)",
                    _featmgr(),
                )
                regions = self._regions(pool, "lin1")
                self.assertEqual(set(regions), {(leaf, None)})
                walk = self._walk(result, translation, "lin1")
                self._assert_in(regions[(leaf, None)], walk[leaf], f"lin1 leaf table (level {leaf})")
                for level in walk:
                    if level != leaf:
                        self.assertFalse(regions[(leaf, None)].contains_address(walk[level]), f"non-leaf level {level} stays out")

    def test_nonleaf_places_tables_above_leaf(self):
        pool, result, translation = self._build(self._LIN1 + self._MAP1 + "pma_cacheable_nonleaf=1)", _featmgr())
        regions = self._regions(pool, "lin1")
        self.assertEqual(set(regions), {(1, None), (2, None)})
        walk = self._walk(result, translation, "lin1")
        self.assertFalse(regions[(1, None)].contains_address(walk[0]), "the leaf table stays out")
        for level in (1, 2):
            self._assert_in(regions[(level, None)], walk[level], f"lin1 level {level}")

    def test_per_level_regions(self):
        pool, result, translation = self._build(
            self._LIN1 + self._MAP1 + "pma_cacheable_level0=1, pma_kind_level1=io)",
            _featmgr(),
        )
        regions = self._regions(pool, "lin1")
        self.assertIsNot(regions[(0, None)], regions[(1, None)])
        self.assertIs(regions[(1, None)].attrs.kind, PmaKind.IO)
        walk = self._walk(result, translation, "lin1")
        self._assert_in(regions[(0, None)], walk[0], "lin1 level 0")
        self._assert_in(regions[(1, None)], walk[1], "lin1 level 1")
        for info in regions.values():
            self.assertFalse(info.contains_address(walk[2]), "an unrequested root stays out of the PTE regions")

    def test_level_key_overlays_symbolic(self):
        pool, _result, _translation = self._build(self._LIN1 + self._MAP1 + "pma_cacheable=1, pma_read=0, pma_read_level0=1)", _featmgr())
        regions = self._regions(pool, "lin1")
        self.assertEqual(set(regions), {(0, None)})
        self.assertTrue(regions[(0, None)].pma_name.startswith("pma_pte_"))
        level0 = regions[(0, None)].attrs
        self.assertEqual((level0.cacheable, level0.read), (True, True))

    def test_same_pma_shares_a_frame(self):
        # lin1 and lin2 sit in one 2 MiB window, so they share every table of their walk.
        pool, result, translation = self._build(
            ";#random_addr(name=lin1, type=linear, size=0x2000, and_mask=0xffffffffffe00000)\n"
            ";#page_mapping(lin_name=lin1, phys_name=&random, v=1, r=1, w=1, a=1, d=1, pagesize=['4kb'], pma_cacheable_level0=1)\n"
            ";#page_mapping(lin_name=lin1+0x1000, phys_name=&random, v=1, r=1, w=1, a=1, d=1, pagesize=['4kb'], pma_cacheable_level0=1)",
            _featmgr(),
        )
        region = self._regions(pool, "lin1")[(0, None)]
        first = self._walk(result, translation, "lin1")[0]
        second = self._walk(result, translation, "lin1+0x1000")[0]
        self.assertEqual(first & ~0xFFF, second & ~0xFFF, "mappings with the same pma_* share the leaf table")
        self._assert_in(region, first, "shared level 0")

    def test_unrequested_level_shared_with_unconstrained_mapping(self):
        # Same 1 GiB window, different 2 MiB windows: the level-1 table is shared, the leaf tables are not.
        _pool, result, translation = self._build(
            ";#random_addr(name=lin1, type=linear, size=0x400000, and_mask=0xffffffffffe00000)\n"
            ";#page_mapping(lin_name=lin1, phys_name=&random, v=1, r=1, w=1, a=1, d=1, pagesize=['4kb'], pma_cacheable_level0=1)\n"
            ";#page_mapping(lin_name=lin1+0x200000, phys_name=&random, v=1, r=1, w=1, a=1, d=1, pagesize=['4kb'])",
            _featmgr(),
        )
        constrained = self._walk(result, translation, "lin1")
        other = self._walk(result, translation, "lin1+0x200000")
        self.assertEqual(constrained[1] & ~0xFFF, other[1] & ~0xFFF, "an unrequested level stays shareable")
        self.assertNotEqual(constrained[0] & ~0xFFF, other[0] & ~0xFFF)

    def test_constrained_frame_never_shared_with_unconstrained_mapping(self):
        # Exact VAs in one 2 MiB window force one leaf table; only one of the two asks for its PMA.
        with self.assertRaisesRegex(ValueError, "conflicting signatures"):
            self._build(
                ";#page_mapping(lin_addr=0x40000000, phys_name=&random, v=1, r=1, w=1, a=1, d=1, pagesize=['4kb'], pma_cacheable_level0=1)\n"
                ";#page_mapping(lin_addr=0x40001000, phys_name=&random, v=1, r=1, w=1, a=1, d=1, pagesize=['4kb'])",
                _featmgr(),
            )

    def test_forced_follower_with_different_pma_rejected(self):
        # lin1 is 2 MiB-aligned, so lin1+0x1000 always shares its leaf table.
        with self.assertRaisesRegex(ValueError, r"(?s)level-0 page-table frame must declare the same within.*lin1.*lin1\+0x1000"):
            self._build(
                ";#random_addr(name=lin1, type=linear, size=0x2000, and_mask=0xffffffffffe00000)\n"
                ";#page_mapping(lin_name=lin1, phys_name=&random, v=1, r=1, w=1, a=1, d=1, pagesize=['4kb'], pma_cacheable_level0=1)\n"
                ";#page_mapping(lin_name=lin1+0x1000, phys_name=&random, v=1, r=1, w=1, a=1, d=1, pagesize=['4kb'])",
                _featmgr(),
            )

    def test_free_mappings_keep_constrained_frames_apart(self):
        lins = "".join(
            f";#random_addr(name=p{i}, type=linear, size=0x1000, and_mask=0xfffffffffffff000)\n" f";#page_mapping(lin_name=p{i}, phys_name=&random, v=1, r=1, w=1, a=1, d=1, pagesize=['4kb'])\n"
            for i in range(4)
        )
        for seed in range(1, 5):
            with self.subTest(seed=seed):
                pool, result, translation = self._build(lins + self._LIN1 + self._MAP1 + "pma_cacheable_level0=1, pma_cacheable_level1=1)", _featmgr(), seed=seed)
                region = self._regions(pool, "lin1")[(0, None)]
                for name in ("plain", "p0", "p1", "p2", "p3"):
                    for level, addr in self._walk(result, translation, name).items():
                        if level < 2:
                            self.assertFalse(region.contains_address(addr), f"{name} level {level} shares a constrained table")

    def test_modify_pt_windows_survive(self):
        pool, result, translation = self._build(self._LIN1 + self._MAP1 + "modify_pt=1, pma_cacheable_level0=1)", _featmgr())
        levels = {level for windows in translation.pt_windows.values() for level, _w, _f in windows}
        self.assertEqual(levels, {0, 1, 2})
        self._assert_in(self._regions(pool, "lin1")[(0, None)], self._walk(result, translation, "lin1")[0], "lin1 level 0")
        self.assertIsNotNone(pool.get_random_addr("lin1__pt_level0__phys"))

    def test_modify_pt_root_takes_another_mappings_pma(self):
        # lin2 pins the map root through modify_pt; lin1 places that root in its PMA.
        pool, result, translation = self._build(
            self._LIN1 + self._MAP1 + "pma_cacheable=1, pma_cacheable_nonleaf=1)\n"
            ";#random_addr(name=lin2, type=linear, size=0x1000, and_mask=0xfffffffffffff000)\n"
            ";#page_mapping(lin_name=lin2, phys_name=&random, v=1, r=1, w=1, a=1, d=1, pagesize=['4kb'], modify_pt=1)",
            _featmgr(),
        )
        region = self._regions(pool, "lin1")[(2, None)]
        for level, addr in self._walk(result, translation, "lin1").items():
            self._assert_in(region, addr, f"lin1 level {level}")
        self._assert_in(region, self._walk(result, translation, "lin2")[2], "pinned root")

    def test_without_modify_pt_no_windows(self):
        _pool, _result, translation = self._build(self._LIN1 + self._MAP1 + "pma_cacheable_level0=1)", _featmgr())
        self.assertEqual(translation.pt_windows, {})

    def test_two_stage_vs_levels_place_hpa(self):
        for fm in (self._two_stage(), self._randomized(self._two_stage())):
            with self.subTest(randomized=fm.enable_pma_randomization):
                pool, result, translation = self._build(self._LIN1 + self._MAP1 + "pma_cacheable=1, pma_cacheable_nonleaf=1)", fm)
                regions = self._regions(pool, "lin1")
                self.assertEqual(set(regions), {(0, None), (1, None), (2, None)})
                for level, step in self._steps(result, translation, "lin1").items():
                    self._assert_in(regions[(level, None)], step.pte_backing_addr, f"lin1 VS level {level} HPA")

    def test_two_stage_modify_pt_places_hpa(self):
        pool, result, translation = self._build(
            self._LIN1 + self._MAP1 + "modify_pt=1, pma_cacheable_level0=1, pma_cacheable_level0_glevel0=1, pma_cacheable_level2=1, pma_read_level2_glevel0=0)",
            self._two_stage(),
        )
        regions = self._regions(pool, "lin1")
        steps = self._steps(result, translation, "lin1")
        self._assert_in(regions[(0, None)], steps[0].pte_backing_addr, "pinned VS leaf frame HPA")
        self._assert_in(regions[(0, 0)], self._gwalk(result, steps[0].pte_addr & ~0xFFF)[0], "pinned VS leaf frame g-level 0")
        self._assert_in(regions[(2, None)], steps[2].pte_backing_addr, "pinned VS root HPA")
        self._assert_in(regions[(2, 0)], self._gwalk(result, steps[2].pte_addr & ~0xFFF)[0], "pinned VS root g-level 0")
        self.assertFalse(regions[(0, None)].contains_address(steps[1].pte_backing_addr), "an unrequested pinned frame stays out")

    def test_two_stage_gstage_levels(self):
        pool, result, translation = self._build(
            self._LIN1 + self._MAP1 + "pma_cacheable_glevel0=1, pma_cacheable_glevel2=1, " " pma_cacheable_level0_glevel1=1, pma_cacheable_level2_glevel0=1, pma_read_level2_glevel0=0)",
            self._two_stage(),
        )
        regions = self._regions(pool, "lin1")
        space = next(s for s in result.spaces() if translation.space_names.get(s.space) == "map_os")
        page = next(page for page, names in translation.page_names.items() if names[0] == "lin1" and page.space is space.space)
        _va, gpa = result.address_of(page)
        data = self._gwalk(result, gpa)
        self._assert_in(regions[(None, 0)], data[0], "lin1 GPA g-level 0")
        self._assert_in(regions[(None, 2)], data[2], "lin1 GPA g-level 2 (hgatp root)")
        self.assertFalse(regions[(None, 0)].contains_address(data[1]), "an unrequested g-level stays out")
        walk = self._walk(result, translation, "lin1")
        self._assert_in(regions[(0, 1)], self._gwalk(result, walk[0] & ~0xFFF)[1], "lin1 VS leaf frame g-level 1")
        self._assert_in(regions[(2, 0)], self._gwalk(result, walk[2] & ~0xFFF)[0], "lin1 VS root g-level 0")

    def test_mixed_gstage_placements_in_one_region(self):
        # Every key resolves to one region; the two mappings' VS tables place different g-levels.
        for seed in range(1, 5):
            with self.subTest(seed=seed):
                pool, result, translation = self._build(
                    self._LIN1 + self._MAP1 + "pma_cacheable_level0=1, pma_cacheable_level0_glevel0=1)\n"
                    ";#random_addr(name=lin2, type=linear, size=0x1000, and_mask=0xfffffffffffff000)\n"
                    ";#page_mapping(lin_name=lin2, phys_name=&random, v=1, r=1, w=1, a=1, d=1, pagesize=['4kb'], gstage_vs_nonleaf_pagesize=['4kb'],"
                    " pma_cacheable_level0=1, pma_cacheable_level1=1, pma_cacheable_level0_glevel1=1, pma_cacheable_level1_glevel1=1)",
                    self._two_stage(),
                    seed=seed,
                )
                region = self._regions(pool, "lin1")[(0, None)]
                self.assertIs(region, self._regions(pool, "lin2")[(1, 1)])
                one = self._steps(result, translation, "lin1")
                self._assert_in(region, one[0].pte_backing_addr, "lin1 VS level 0 HPA")
                self._assert_in(region, self._gwalk(result, one[0].pte_addr & ~0xFFF)[0], "lin1 VS level 0 g-level 0")
                two = self._steps(result, translation, "lin2")
                for level in (0, 1):
                    self._assert_in(region, two[level].pte_backing_addr, f"lin2 VS level {level} HPA")
                    self._assert_in(region, self._gwalk(result, two[level].pte_addr & ~0xFFF)[1], f"lin2 VS level {level} g-level 1")

    def test_bare_vs_gstage_levels(self):
        for fm in (self._bare_vs(), self._randomized(self._bare_vs())):
            with self.subTest(randomized=fm.enable_pma_randomization):
                pool, result, translation = self._build(self._LIN1 + self._MAP1 + "pma_cacheable_leaf_gleaf=1, pma_cacheable_leaf_gnonleaf=1)", fm)
                regions = self._regions(pool, "lin1")
                self.assertEqual(set(regions), {(None, 0), (None, 1), (None, 2)})
                walk = self._walk(result, translation, "lin1", gstage=True)
                self.assertEqual(set(walk), {0, 1, 2})
                for level, addr in walk.items():
                    self._assert_in(regions[(None, level)], addr, f"lin1 g-level {level}")

    def test_bare_vs_vs_selectors_skipped(self):
        for options in ("pma_cacheable=0", "pma_cacheable_nonleaf=0", "pma_cacheable_nonleaf_gleaf=0", "pma_cacheable_nonleaf_gnonleaf=0"):
            with self.subTest(options=options), self.assertLogs("riescue.dtest_framework.generator.generator", "WARNING") as logs:
                pool, _result, _translation = self._build(self._LIN1 + self._MAP1 + options + ")", self._bare_vs())
                self.assertEqual(self._regions(pool, "lin1"), {})
                self.assertIn("names no page-table frame", "".join(logs.output))

    def test_pma_randomization_places_every_level(self):
        for seed_attrs in ("pma_kind=io, pma_execute=0", "pma_cacheable=1"):
            with self.subTest(attrs=seed_attrs):
                nonleaf = seed_attrs.replace("=", "_nonleaf=")
                pool, result, translation = self._build(self._LIN1 + self._MAP1 + f"{seed_attrs}, {nonleaf})", self._randomized(_featmgr()))
                region = self._regions(pool, "lin1")[(0, None)]
                for level, addr in self._walk(result, translation, "lin1").items():
                    self._assert_in(region, addr, f"lin1 level {level}")

    def test_conflicting_root_regions_rejected(self):
        with self.assertRaisesRegex(ValueError, "root table of address space 'map_os' in different attribute regions"):
            self._build(
                self._LIN1 + self._MAP1 + "pma_cacheable_level2=0)\n"
                ";#random_addr(name=lin2, type=linear, size=0x1000, and_mask=0xfffffffffffff000)\n"
                ";#page_mapping(lin_name=lin2, phys_name=&random, v=1, r=1, w=1, a=1, d=1, pagesize=['4kb'], pma_kind_level2=io)",
                _featmgr(),
            )

    def test_level_outside_walk_skipped(self):
        for options in (
            "pagesize=['4kb'], pma_cacheable_level3=0",
            "pagesize=['2mb'], pma_cacheable_level0=1",
            "pagesize=['4kb'], pma_cacheable_leaf_gleaf=0",
        ):
            with self.subTest(options=options), self.assertLogs("riescue.dtest_framework.generator.generator", "WARNING") as logs:
                pool, _result, _translation = self._build(
                    ";#random_addr(name=lin1, type=linear, size=0x200000, and_mask=0xffffffffffe00000)\n" f";#page_mapping(lin_name=lin1, phys_name=&random, v=1, r=1, w=1, a=1, d=1, {options})",
                    _featmgr(),
                )
                self.assertEqual(self._regions(pool, "lin1"), {})
                self.assertIn("names no page-table frame", "".join(logs.output))

    def test_glevel_without_two_stage_skipped(self):
        with self.assertLogs("riescue.dtest_framework.generator.generator", "WARNING"):
            pool, _result, _translation = self._build(self._LIN1 + self._MAP1 + "pma_cacheable_glevel0=0, pma_cacheable_level0=1)", _featmgr())
        self.assertEqual(set(self._regions(pool, "lin1")), {(0, None)})

    def test_selectors_stand_alone(self):
        pool, _result, _translation = self._build(self._LIN1 + self._MAP1 + "pma_kind=io, pma_execute=0, pma_cacheable_leaf_gleaf=1)", self._two_stage())
        regions = self._regions(pool, "lin1")
        self.assertEqual(set(regions), {(0, None), (None, 0)})
        self.assertIs(regions[(0, None)].attrs.kind, PmaKind.IO)
        self.assertEqual((regions[(None, 0)].attrs.kind, regions[(None, 0)].attrs.execute), (PmaKind.MAIN, True))

    def test_two_stage_symbolic_selectors(self):
        # gstage_vs_*_pagesize=4kb: every g-walk is three 4 KiB levels deep.
        selectors = {
            "leaf": {(0, None)},
            "nonleaf": {(1, None), (2, None)},
            "nonleaf_gleaf": {(0, 0), (1, 0), (2, 0)},
            "nonleaf_gnonleaf": {(0, 1), (0, 2), (1, 1), (1, 2), (2, 1), (2, 2)},
            "leaf_gleaf": {(None, 0)},
            "leaf_gnonleaf": {(None, 1), (None, 2)},
        }
        for selector, frames in selectors.items():
            with self.subTest(selector=selector):
                option = "pma_cacheable" if selector == "leaf" else f"pma_cacheable_{selector}"
                pool, result, translation = self._build(self._LIN1 + self._MAP1 + f"gstage_vs_leaf_pagesize=['4kb'], gstage_vs_nonleaf_pagesize=['4kb'], {option}=1)", self._two_stage())
                regions = self._regions(pool, "lin1")
                self.assertEqual(set(regions), frames)
                steps = self._steps(result, translation, "lin1")
                space = next(s for s in result.spaces() if translation.space_names.get(s.space) == "map_os")
                page = next(page for page, names in translation.page_names.items() if names[0] == "lin1" and page.space is space.space)
                _va, gpa = result.address_of(page)
                for level, glevel in frames:
                    if glevel is None:
                        addr = steps[level].pte_backing_addr
                    else:
                        addr = self._gwalk(result, gpa if level is None else steps[level].pte_addr & ~0xFFF)[glevel]
                    self._assert_in(regions[(level, glevel)], addr, f"lin1 frame ({level}, {glevel})")

    def test_vs_frame_keeps_gstage_nonleaf_pagesize(self):
        pool, result, translation = self._build(self._LIN1 + self._MAP1 + "gstage_vs_nonleaf_pagesize=['2mb'], pma_cacheable_level0=1)", self._two_stage())
        region = self._regions(pool, "lin1")[(0, None)]
        self.assertGreaterEqual(region.pma_size, 0x400000, "a 2 MiB-aligned frame plus one frame of slack")
        step = self._steps(result, translation, "lin1")[0]
        self._assert_in(region, step.pte_backing_addr, "lin1 VS level 0 HPA")
        frame = step.pte_addr & ~0xFFF
        g = next(s for s in result.spaces() if s.is_gstage)
        steps, _ = g.walk(frame)
        self.assertEqual(next(step.level for step in steps if step.leaf), 1, "the PMA-placed VS frame keeps its 2 MiB g-stage leaf")

    def test_region_sized_for_frames_plus_slack(self):
        pool, _result, _translation = self._build(self._LIN1 + self._MAP1 + "pma_cacheable=1, pma_cacheable_nonleaf=1)", _featmgr())
        region = self._regions(pool, "lin1")[(0, None)]
        self.assertGreaterEqual(region.pma_size, 4 * 0x1000, "three 4 KiB tables plus one of slack")
        self.assertEqual(region.pma_size & (region.pma_size - 1), 0, "a NAPOT region")

    def test_bare_vs_keys_share_a_region(self):
        pool, _result, _translation = self._build(self._LIN1 + self._MAP1 + "pma_cacheable_glevel0=1, pma_cacheable_glevel1=1)", self._bare_vs())
        regions = self._regions(pool, "lin1")
        self.assertIs(regions[(None, 0)], regions[(None, 1)])

    def test_io_in_pma_region_not_shared(self):
        pool, _result, _translation = self._build(
            ";#random_addr(name=dev, type=physical, size=0x1000, and_mask=0xfffffffffffff000, io=1, pma_kind=io, pma_execute=0)\n"
            + self._LIN1
            + self._MAP1
            + "pma_kind_level0=io, pma_execute_level0=0)",
            _featmgr(),
        )
        self.assertIsNot(self._regions(pool, "lin1")[(0, None)], pool.get_parsed_addr("dev").pma_info)

    def test_out_of_pma_entries_rejected(self):
        with self.assertRaisesRegex(ValueError, "no PMA entry is left"), patch.object(Generator, "_max_pma_regions", return_value=0):
            self._build(self._LIN1 + self._MAP1 + "pma_cacheable_level0=1)", _featmgr())

    def test_illegal_pma_rejected(self):
        with self.assertRaisesRegex(PmaUnsupportedError, r"page_mapping\(lin1\) pma_\* level0.*no programmable entry"):
            self._build(self._LIN1 + self._MAP1 + "pma_cacheable_level0=1, pma_amo_level0=none)", _featmgr())

    def test_atomics_off_cacheable_memory_need_entries_that_hold_them(self):
        request = "pma_cacheable_level0=0, pma_min_amo_level0=swap, pma_rsrv_level0=non_eventual)"
        with self.assertRaisesRegex(PmaUnsupportedError, "amo"):
            self._build(self._LIN1 + self._MAP1 + request, _featmgr())
        fm = _featmgr()
        fm.pma_entries = tt_entries(ncio_atomics=True)
        pool, _result, _translation = self._build(self._LIN1 + self._MAP1 + request, fm)
        level0 = self._regions(pool, "lin1")[(0, None)].attrs
        self.assertEqual((level0.cacheable, level0.amo, level0.rsrv), (False, AmoClass.CASQ, RsrvClass.NON_EVENTUAL))

    def test_unknown_attribute_rejected(self):
        # A misspelt selector reads as part of the attribute name
        for option in ("pma_colour=red", "pma_read_gleaf=0", "pma_x_routing=coherent"):
            with self.subTest(option=option), self.assertRaisesRegex(ValueError, "page_mapping lin1.*" + option.split("=")[0]):
                self._build(self._LIN1 + self._MAP1 + option + ")", _featmgr())


if __name__ == "__main__":
    unittest.main()
