# SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC
# SPDX-License-Identifier: Apache-2.0

"""PTE packing: the inlined ``PTAttrs.get_value``, its cache, and ``packed_level_attrs``."""

import random
import unittest

import riescue.lib.common as common
import riescue.lib.enums as RV
from riescue.lib.rand import RandNum
from riescue.riemap.attributes import PTE_BASES, PTE_FIELD_WIDTHS, PTE_LEVELS
from riescue.riemap.config import PagingParams
from riescue.riemap.errors import ConstraintConflict, FailureKind
from riescue.riemap.page_map import Page, PageMap
from riescue.riemap.pagetables import PTAttrs, packed_level_attrs


def _reference_value(attrs: PTAttrs) -> int:
    """The bit-by-bit packing ``PTAttrs.get_value`` used to do."""
    value = 0
    for bit, name in enumerate(("v", "r", "w", "x", "u", "g", "a", "d")):
        value = common.set_bitn(value, bit, bool(getattr(attrs, name)))
    value = common.set_bits(value, 9, 8, attrs.rsw)
    value = common.set_bits(value, 60, 54, attrs.reserved)
    value = common.set_bits(value, 62, 61, attrs.pbmt)
    return common.set_bitn(value, 63, bool(attrs.n))


class PTAttrsPackingTest(unittest.TestCase):
    def setUp(self):
        self.config = PagingParams()
        self.page_map = PageMap(RV.RiscvPagingModes.SV57, self.config, None, paging_g_mode=RV.RiscvPagingModes.SV57)

    def _random_page(self, rnd: random.Random) -> Page:
        page = Page(self.page_map, self.config, None)
        for base in PTE_BASES:
            for level in PTE_LEVELS:
                roll = rnd.random()
                if roll < 0.3:
                    page.attrs[f"{base}_level{level}"] = None
                elif roll < 0.7:
                    # Out-of-range values exercise the field masks.
                    page.attrs[f"{base}_level{level}"] = rnd.randrange(0, 1 << (PTE_FIELD_WIDTHS.get(base, 1) + 1))
        return page

    def test_packing_matches_bitwise_reference(self):
        rnd = random.Random(7)
        for _ in range(300):
            page = self._random_page(rnd)
            for level in PTE_LEVELS:
                attrs = PTAttrs(level=level, page=page)
                self.assertEqual(attrs.get_value(), _reference_value(attrs))
                self.assertEqual(packed_level_attrs(page.attrs, level), attrs.get_value())

    def test_packing_without_page_uses_schema_defaults(self):
        for level in PTE_LEVELS:
            attrs = PTAttrs(level=level)
            self.assertEqual(attrs.get_value(), _reference_value(attrs))

    def test_writes_invalidate_cached_value(self):
        attrs = PTAttrs(level=0)
        before = attrs.get_value()
        attrs.n = 1
        self.assertEqual(attrs.get_value(), before | (1 << 63))
        attrs.pbmt = 2
        self.assertEqual((attrs.get_value() >> 61) & 0x3, 2)
        attrs.w = 0
        self.assertEqual((attrs.get_value() >> 2) & 1, 0)
        self.assertEqual(attrs.get_value(), _reference_value(attrs))

    def test_only_own_fields_exist(self):
        attrs = PTAttrs(level=0)
        with self.assertRaises(AttributeError):
            attrs.bogus = 1
        with self.assertRaises(AttributeError):
            attrs.x_level0 = 1
        with self.assertRaises(AttributeError):
            attrs.x_level0
        self.assertEqual(attrs.get_value(), _reference_value(attrs))


class NonLeafReuseTest(unittest.TestCase):
    """Walks sharing a pointer PTE: restate, upgrade a default, or conflict."""

    def _build(self, *pointer_attrs):
        page_map = PageMap(paging_mode=RV.RiscvPagingModes.SV39, featmgr=PagingParams(), addrgen=None)  # type: ignore[arg-type]
        page_map.pinned_sptbr = 0x100000
        page_map.initialize()
        for i, attrs in enumerate(pointer_attrs):
            page = Page(page_map=page_map, featmgr=PagingParams(), addrgen=None)  # type: ignore[arg-type]
            page.lin_addr = 0x40200000 + i * 0x1000
            page.phys_addr = 0x80010000 + i * 0x1000
            page.pinned_frame_bases.update({2: 0x110000, 1: 0x120000})
            page.attrs.update({f"{base}_level1": value for base, value in attrs.items()})
            page_map.add_page(page)
        page_map.create_pagetables()
        return page_map.tables_by_base[0x110000].get_entry(1)

    def test_restated_pointer_is_shared(self):
        entry = self._build({}, {})
        self.assertEqual(entry.pt_attr.get_value(), 0x1)

    def test_default_pointer_upgrades_to_forced(self):
        entry = self._build({}, {"a": 1})
        self.assertEqual(entry.pt_attr.get_value(), 0x41)
        self.assertEqual(entry.pt_attr.a, 1)

    def test_forced_pointer_survives_default_restatement(self):
        entry = self._build({"a": 1}, {})
        self.assertEqual(entry.pt_attr.get_value(), 0x41)

    def test_matching_forces_share(self):
        entry = self._build({"d": 1}, {"d": 1})
        self.assertEqual(entry.pt_attr.get_value(), 0x81)

    def test_unequal_forces_conflict(self):
        with self.assertRaises(ConstraintConflict) as ctx:
            self._build({"a": 1}, {"d": 1})
        self.assertIs(ctx.exception.kind, FailureKind.PTE_SLOT)
        self.assertIn("attr 0x41) vs new (base 0x120000, attr 0x81)", str(ctx.exception))


if __name__ == "__main__":
    unittest.main()
