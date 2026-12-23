# SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC
# SPDX-License-Identifier: Apache-2.0

# pyright: reportOptionalMemberAccess=false

"""``--pte_in_pma_pct``: page-table frames without a page_mapping ``pma_*`` key placed in existing test PMAs."""

import unittest

from tests.dtest_framework.generator.pmp_alloc_test import PmpAllocFixture, _LIN, _MAP, _page, _two_stage
from tests.dtest_framework.generator.pt_request_builder_driver_test import _featmgr

# cacheable=1 keeps the region off the driver featmgr's noncacheable DRAM and its io regions.
_DATA = _page("lin_d", "phys_d", "pma_cacheable=1")


def _fm(pct: int, two_stage: bool = False):
    fm = _two_stage() if two_stage else _featmgr()
    fm.pte_in_pma_pct = pct
    return fm


class TestPteInPma(PmpAllocFixture):
    def _map(self, opts: str = "", lin: str = "lin1") -> str:
        return _LIN.format(lin=lin) + _MAP.format(lin=lin, phys="&random", opts=", " + opts if opts else "")

    @staticmethod
    def _walk(result, translation, space_name: str, lin: str = "lin1") -> dict:
        space = next(s for s in result.spaces() if translation.space_names.get(s.space) == space_name)
        page = next(page for page, names in translation.page_names.items() if names[0] == lin and page.space is space.space)
        steps, _ = space.walk(result.address_of(page)[0])
        return {step.level: step for step in steps}

    def _data(self, pool):
        """The PMA region phys_d was placed in."""
        placed = self._placed(pool, "phys_d", self.gen.domains.pma)
        assert placed is not None and pool.get_parsed_addr("phys_d").pma_info is not None
        return placed

    def _frame_regions(self, pool, lin: str = "lin1") -> dict:
        """Each page-table frame of ``lin``'s walk with a need -> the PMA region it was placed in, or None."""
        return {frame: self._placed(pool, self._frame_name(lin, frame), self.gen.domains.pma) for frame in self._pte_needs(pool, lin)}

    def _root_regions(self, pool, space: str) -> list:
        """The PMA region of every root frame of ``space`` drawn by ``--pte_in_pma_pct`` (None: not placed in one)."""
        domain = self.gen.domains.pma
        return [pool.allocation_result.domain_region(member, domain) for member in self._members(pool, f"pte_root_{space}")]

    @staticmethod
    def _inside(pma, addr: int) -> bool:
        return pma.pma_address <= addr < pma.pma_address + pma.pma_size

    def test_every_frame_and_the_root_in_the_existing_pma(self):
        pool, result, translation = self._build(_DATA + self._map(), _fm(100))
        data = self._data(pool)
        regions = self._frame_regions(pool)
        self.assertEqual(set(regions), {(0, None), (1, None)}, "the root draws per address space, not per mapping")
        self.assertTrue(all(placed is data for placed in regions.values()))
        self.assertIn(("map_os", None), pool.pte_root_needs)
        self.assertEqual(self._root_regions(pool, "map_os"), [data])
        pma = self._pma_of(pool, "phys_d")
        for level, step in self._walk(result, translation, "map_os").items():
            self.assertTrue(self._inside(pma, step.pte_addr), f"level {level}")

    def test_explicit_key_keeps_its_region(self):
        pool, result, translation = self._build(_DATA + self._map("pma_cacheable_level0=1"), _fm(100))
        level0 = self._pma_of(pool, self._frame_name("lin1", (0, None)))
        self.assertEqual(level0.pma_name, "pma_pte_lin1_level0", "an entry of its own, not the data page's")
        self.assertIsNot(level0, self._pma_of(pool, "phys_d"))
        self.assertIs(self._frame_regions(pool)[(1, None)], self._data(pool), "the unnamed level still rides with the data")
        self.assertTrue(self._inside(level0, self._walk(result, translation, "map_os")[0].pte_addr))
        self.assertIn((1, None), self._frame_regions(pool))

    def test_explicit_root_wins(self):
        pool, _result, _translation = self._build(_DATA + self._map("pma_cacheable_level2=1"), _fm(100))
        self.assertNotIn(("map_os", None), pool.pte_root_needs)
        root = self._pma_of(pool, self._frame_name("lin1", (2, None)))
        self.assertEqual(root.pma_name, "pma_pte_lin1_level2")
        self.assertIsNot(root, self._pma_of(pool, "phys_d"))

    def test_zero_pct_binds_nothing(self):
        pool, _result, _translation = self._build(_DATA + self._map(), _fm(0))
        self.assertEqual(self._pte_needs(pool, "lin1"), {})
        self.assertEqual(pool.pte_root_needs, {})

    def test_walk_illegal_region_never_chosen(self):
        pool, _result, _translation = self._build(_page("lin_d", "phys_d", "pma_write=0, pma_execute=0") + self._map(), _fm(100))
        self.assertFalse(self._pma_of(pool, "phys_d").attrs.pt_read, "the only created region cannot be walked")
        self.assertEqual(self._frame_regions(pool), {(0, None): None, (1, None): None}, "the frames drew, but no region a walk can use exists")
        self.assertIn(("map_os", None), pool.pte_root_needs)
        self.assertEqual(self._root_regions(pool, "map_os"), [None])

    def test_fixed_va_mapping_skipped(self):
        fixed = ";#random_addr(name=lin_fixed, type=linear, size=0x1000, and_mask=0xfffffffffffff000, fixed_addr=0x5000000000)\n"
        fixed += _MAP.format(lin="lin_fixed", phys="&random", opts="")
        pool, _result, _translation = self._build(_DATA + fixed, _fm(100))
        self.assertEqual(self._pte_needs(pool, "lin_fixed"), {})

    def test_linked_family_draws_once(self):
        # lin_name=base+offset members share the base's page-table frames: one draw per family,
        # otherwise two sharers of a frame can disagree on whether it rides in a test region
        base = ";#random_addr(name=lin_pair, type=linear, size=0x2000, and_mask=0xffffffffffffe000)\n"
        base += _MAP.format(lin="lin_pair", phys="&random", opts="")
        base += ";#page_mapping(lin_name=lin_pair+0x1000, phys_name=&random, v=1, r=1, w=1, a=1, d=1, pagesize=['4kb'])\n"
        for pct in (100, 50):
            with self.subTest(pct=pct):
                pool, _result, _translation = self._build(_DATA + base, _fm(pct))
                ppms = [ppm for ppm in pool.get_parsed_page_mappings().values() if ppm.lin_name == "lin_pair" or ppm.lin_addr_link == ("lin_pair", 0x1000)]
                self.assertEqual(len(ppms), 2)
                self.assertEqual(set(ppms[0].pte_needs), set(ppms[1].pte_needs))
                if pct == 100:
                    self.assertTrue(ppms[0].pte_needs, "pct=100 declares every frame of the family")

    def test_derived_buddy_draws_with_its_source(self):
        # a derive_from buddy (source ^ 0x1000) shares the source's page-table frames too
        base = ";#random_addr(name=lin_src, type=linear, size=0x1000, and_mask=0xffffffffffffe000)\n"
        base += _MAP.format(lin="lin_src", phys="&random", opts="")
        base += (
            ";#random_addr(name=lin_bud, type=linear, size=0x1000, and_mask=0xffffffffffffe000, derive_from=lin_src, derive_and_mask=0xffffffffffffffff, derive_or_mask=0x0, derive_not_mask=0x1000)\n"
        )
        base += _MAP.format(lin="lin_bud", phys="&random", opts="")
        for pct in (100, 50):
            with self.subTest(pct=pct):
                pool, _result, _translation = self._build(_DATA + base, _fm(pct))
                self.assertEqual(set(self._pte_needs(pool, "lin_src")), set(self._pte_needs(pool, "lin_bud")))
                if pct == 100:
                    self.assertTrue(self._pte_needs(pool, "lin_src"), "pct=100 declares every frame of the family")

    def test_two_stage_gstage_root_and_vs_tables(self):
        pool, result, translation = self._build(_DATA + self._map(), _fm(100, two_stage=True))
        data = self._data(pool)
        self.assertTrue(all(placed is data for placed in self._frame_regions(pool).values()))
        self.assertEqual(set(pool.pte_root_needs), {("map_os", None), ("map_os", 0), ("map_os", 1), ("map_hyp", None)})
        roots = self._root_regions(pool, "map_os") + self._root_regions(pool, "map_hyp")
        self.assertEqual(len(roots), len(pool.pte_root_needs))
        self.assertTrue(all(placed is data for placed in roots))
        pma = self._pma_of(pool, "phys_d")
        g = next(s for s in result.spaces() if s.is_gstage)
        for level, step in self._walk(result, translation, "map_os").items():
            self.assertTrue(self._inside(pma, step.pte_backing_addr), f"VS level {level} HPA")
            gsteps, _ = g.walk(step.pte_addr & ~0xFFF)
            for gstep in gsteps:
                self.assertTrue(self._inside(pma, gstep.pte_addr), f"VS level {level} g-level {gstep.level}")

    def test_gstage_frames_draw_once_per_level(self):
        body = _DATA + "".join(self._map(lin=f"lin{i}") for i in range(4))
        fixed = ";#random_addr(name=lin_fixed, type=linear, size=0x1000, and_mask=0xfffffffffffff000, fixed_addr=0x5000000000)\n"
        body += fixed + _MAP.format(lin="lin_fixed", phys="&random", opts="")
        for seed in range(8):
            gen, pool = self._generator(body, _fm(50, two_stage=True), seed=seed)
            gen._draw_pte_in_pma()
            by_level: dict = {}
            for lin in [f"lin{i}" for i in range(4)] + ["lin_fixed"]:
                for g in (0, 1):
                    keys = {key for key in self._pte_needs(pool, lin) if key[1] == g}
                    by_level.setdefault(g, set()).add(bool(keys))
            self.assertTrue(all(len(drawn) == 1 for drawn in by_level.values()), f"seed {seed}: {by_level}")
            self.assertFalse(any(key[1] is None for key in self._pte_needs(pool, "lin_fixed")), "a fixed VA keeps its VS frames in default memory")


if __name__ == "__main__":
    unittest.main(verbosity=2)
