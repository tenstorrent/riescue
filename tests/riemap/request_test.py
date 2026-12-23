# SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC
# SPDX-License-Identifier: Apache-2.0

import dataclasses
import unittest

import riescue.lib.enums as RV
from riescue.riemap.request import Choice, MemoryRegion, Page, PTGPage, PTNode, Space, Span, Stage


class TestInternedNodeAttrs(unittest.TestCase):
    def test_equal_attrs_share_one_frozen_view(self):
        first = PTNode(attrs={"v": 1, "a": 0})
        second = PTNode(attrs={"v": 1, "a": 0})
        self.assertIs(first.attrs, second.attrs)
        self.assertEqual(dict(first.attrs), {"v": 1, "a": 0})

    def test_value_types_stay_distinct(self):
        as_int = PTNode(attrs={"v": 1})
        as_bool = PTNode(attrs={"v": True})
        self.assertIsNot(as_int.attrs, as_bool.attrs)
        self.assertIs(type(as_bool.attrs["v"]), bool)

    def test_key_order_is_kept(self):
        self.assertEqual(list(PTNode(attrs={"a": 0, "v": 1}).attrs), ["a", "v"])

    def test_refrozen_view_is_reused(self):
        node = PTNode(attrs={"d": 1})
        self.assertIs(PTNode(attrs=node.attrs).attrs, node.attrs)
        self.assertIs(dataclasses.replace(node, choice=None).attrs, node.attrs)

    def test_source_dict_changes_do_not_leak(self):
        source = {"w": 1}
        node = PTNode(attrs=source)
        source["w"] = 0
        self.assertEqual(node.attrs["w"], 1)
        self.assertEqual(PTNode(attrs={"w": 1}).attrs["w"], 1)

    def test_unhashable_values_are_copied_instead(self):
        node = PTNode(attrs={"pbmt": [1, 2]})
        self.assertEqual(node.attrs["pbmt"], [1, 2])
        self.assertIsNot(PTNode(attrs={"pbmt": [1, 2]}).attrs, node.attrs)

    def test_frozen_attrs_pass_through(self):
        node = PTNode(attrs={"w": 1})
        self.assertIs(PTNode(attrs=node.attrs).attrs, node.attrs)

    def test_choice_values_intern(self):
        choice = Choice(preferred=1, alternatives=(0,))
        self.assertIs(PTNode(attrs={"pbmt": choice}).attrs, PTNode(attrs={"pbmt": Choice(preferred=1, alternatives=(0,))}).attrs)


if __name__ == "__main__":
    unittest.main(verbosity=2)


class TestWithinDeclarations(unittest.TestCase):
    _REGION = MemoryRegion(size=0x1000, base=0x9000_0000)

    def test_ptnode_within_is_a_tuple(self):
        self.assertEqual(PTNode(within=[self._REGION]).within, (self._REGION,))  # type: ignore[arg-type]
        self.assertEqual(PTNode(page=PTGPage(), within=(self._REGION,)).within, (self._REGION,))

    def test_ptnode_within_rejects_a_pinned_page(self):
        phys = Space(paging_mode=RV.RiscvPagingModes.DISABLE)
        with self.assertRaises(ValueError):
            PTNode(page=Page(space=phys), within=(self._REGION,))

    def test_space_root_within(self):
        space = Space(paging_mode=RV.RiscvPagingModes.SV39, stage=Stage.VS, root_within=[self._REGION], root_g_within={0: [self._REGION], 1: ()})  # type: ignore[arg-type]
        self.assertEqual(space.root_within, (self._REGION,))
        self.assertEqual(dict(space.root_g_within), {0: (self._REGION,)})
        with self.assertRaises(TypeError):
            space.root_g_within[1] = ()  # type: ignore[index]

    def test_space_root_within_validation(self):
        phys = Space(paging_mode=RV.RiscvPagingModes.DISABLE)
        with self.assertRaises(ValueError):
            Space(paging_mode=RV.RiscvPagingModes.SV39, root_frame=Page(space=phys), root_within=(self._REGION,))
        with self.assertRaises(ValueError):
            Space(paging_mode=RV.RiscvPagingModes.SV39, root_g_within={0: (self._REGION,)})
        with self.assertRaises(ValueError):
            Space(paging_mode=RV.RiscvPagingModes.SV39, stage=Stage.VS, root_g_within={-1: (self._REGION,)})


class TestSpanDeclarations(unittest.TestCase):
    _PHYS = Space(paging_mode=RV.RiscvPagingModes.DISABLE)

    def test_span_validation(self):
        for kwargs in ({"size": 0}, {"size": 8, "align": 3}, {"size": 8, "align": 8, "offset": 4}, {"size": 8, "offset": -8}, {"size": True}):
            with self.subTest(**kwargs), self.assertRaises(ValueError):
                Span(**kwargs)
        self.assertEqual(Span(size=0x40, align=0x40, offset=0x80).offset, 0x80)

    def test_span_must_fit_the_footprint(self):
        Page(space=self._PHYS, span=Span(size=0x40, offset=0xFC0))
        with self.assertRaises(ValueError):
            Page(space=self._PHYS, span=Span(size=0x40, offset=0x1000))
        with self.assertRaises(ValueError):
            Page(space=self._PHYS, span=Span(size=0x2000))
        # reserve_size grows the footprint past the pagesize.
        page = Page(space=self._PHYS, reserve_size=0x3000, span=Span(size=0x1000, offset=0x2000))
        self.assertEqual(page.footprint, 0x3000)
