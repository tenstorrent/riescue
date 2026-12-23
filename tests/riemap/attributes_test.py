# SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC
# SPDX-License-Identifier: Apache-2.0

"""Regression tests for the shared PTE attribute schema (riescue.riemap.attributes).

These lock in the split of the historically-duplicated PTAttrs.base_attrs and
Page.attrs dictionaries into one COMMON source plus small explicit overlays, so
that a future edit cannot silently reintroduce drift between the two roles.
"""

import random
import unittest

from riescue.riemap.attributes import (
    _GLEVEL_DEFAULTS,
    COMMON_PTE_ATTRS,
    PTE_BASES,
    PTE_GET,
    PageAttrs,
    PteBits,
    compile_writes,
    pt_attrs_schema,
)
from riescue.riemap.pagetables import PTAttrs


def _old_page_template(ubit):
    """The flat per-page default dict walker pages held before ``PageAttrs``."""
    return {**COMMON_PTE_ATTRS, "v": 1, "a_level0": 1, "d_level0": 1, "n": None, "u": ubit, "u_level0": ubit}


def _snapshot(bits):
    return tuple(PTE_GET[name](bits) for name in PteBits.__slots__)


class TestPteAttributeSchema(unittest.TestCase):
    # The six keys whose default differs between the PTAttrs model and the Page default set.
    DIFFERING_KEYS = {"v", "a_level0", "d_level0", "n", "u", "u_level0"}

    def test_generated_level_matrices_are_complete(self):
        schema = pt_attrs_schema()
        for base in PTE_BASES:
            for level in range(5):
                self.assertIn(f"{base}_level{level}", schema)
        for base in PTE_BASES:
            for vs_level in range(5):
                for g_level in range(5):
                    self.assertIn(
                        f"{base}_level{vs_level}_glevel{g_level}",
                        schema,
                    )

    def test_common_excludes_differing_keys(self):
        for key in self.DIFFERING_KEYS:
            self.assertNotIn(key, COMMON_PTE_ATTRS, f"{key} must be a per-role overlay, not COMMON")

    def test_ptattrs_class_uses_schema(self):
        # The class attribute must be exactly what the builder produces.
        self.assertEqual(PTAttrs.base_attrs, pt_attrs_schema())

    def test_ptattrs_specific_values(self):
        pt = pt_attrs_schema()
        self.assertIsNone(pt["v"])
        self.assertEqual(pt["a_level0"], 0)
        self.assertEqual(pt["d_level0"], 0)
        self.assertEqual(pt["n"], 0)
        self.assertEqual(pt["u"], 0)
        self.assertEqual(pt["u_level0"], 0)

    def test_page_specific_values(self):
        pg = PageAttrs(1).to_dict()
        self.assertEqual(pg["v"], 1)
        self.assertEqual(pg["a_level0"], 1)
        self.assertEqual(pg["d_level0"], 1)
        self.assertIsNone(pg["n"])

    def test_page_ubit_is_parameterized(self):
        for ubit in (0, 1):
            attrs = PageAttrs(ubit).to_dict()
            self.assertEqual(attrs["u"], ubit)
            self.assertEqual(attrs["u_level0"], ubit)


class TestPageAttrs(unittest.TestCase):
    def assertSameValues(self, actual, expected):
        # None and 0 are distinct values for n and page-level a/d.
        self.assertEqual(set(actual), set(expected))
        for key, value in expected.items():
            self.assertEqual((actual[key] is None, actual[key]), (value is None, value), key)

    def test_defaults_match_old_template(self):
        for ubit in (0, 1):
            with self.subTest(ubit=ubit):
                self.assertSameValues(PageAttrs(ubit).to_dict(), _old_page_template(ubit))

    def test_to_dict_round_trip(self):
        rnd = random.Random(3)
        keys = list(_old_page_template(0))
        for _ in range(50):
            attrs = PageAttrs(1)
            expected = attrs.to_dict()
            for key in rnd.sample(keys, 40):
                value = rnd.choice((None, 0, 1, 2, 5))
                attrs[key] = value
                expected[key] = value
            self.assertSameValues(attrs.to_dict(), expected)
            for key, value in expected.items():
                self.assertEqual(attrs.get(key), value)
            copy = PageAttrs(0)
            copy.update(attrs.to_dict())
            self.assertSameValues(copy.to_dict(), expected)

    def test_records_back_the_flat_keys(self):
        attrs = PageAttrs(0)
        attrs.level[2].w = 1
        attrs.page.n = 0
        attrs.secure = 1
        attrs["x_level3_glevel1"] = 1
        flat = attrs.to_dict()
        self.assertEqual((flat["w_level2"], flat["n"], flat["secure"], flat["x_level3_glevel1"]), (1, 0, 1, 1))
        attrs["pbmt_level1"] = 2
        self.assertEqual(attrs.level[1].pbmt, 2)
        self.assertEqual(attrs.get_level(1, "pbmt"), 2)
        attrs.set_level(0, "rsw", 3)
        self.assertEqual(attrs.level[0].rsw, 3)

    def test_unknown_keys_are_kept_verbatim(self):
        attrs = PageAttrs(0)
        self.assertEqual(attrs.get("_gstage_leaf_u_level0", 7), 7)
        self.assertNotIn("_gstage_leaf_u_level0", attrs.to_dict())
        attrs.set_level(0, "_gstage_leaf_u", 1)
        self.assertEqual(attrs.get_level(0, "_gstage_leaf_u"), 1)
        self.assertEqual(attrs.to_dict()["_gstage_leaf_u_level0"], 1)

    def test_glevel_reads_share_defaults(self):
        attrs = PageAttrs(0)
        for vs in range(5):
            for g in range(5):
                self.assertIs(attrs.glevel(vs, g), _GLEVEL_DEFAULTS[g])
        self.assertIsNone(attrs._glevel)

    def test_glevel_write_is_private(self):
        before = [_snapshot(bits) for bits in _GLEVEL_DEFAULTS]
        first, second = PageAttrs(0), PageAttrs(0)
        first["u_level2_glevel0"] = 0
        bits = first.glevel(2, 0)
        self.assertIs(type(bits), PteBits)
        first["x_level2_glevel0"] = 1
        self.assertIs(first.glevel(2, 0), bits)
        first["r_level1_glevel3"] = 1
        self.assertEqual(first.get("u_level2_glevel0"), 0)
        self.assertEqual(first.get("r_level1_glevel3"), 1)
        self.assertEqual(second.get("u_level2_glevel0"), 1)
        self.assertEqual(second.get("r_level1_glevel3"), 0)
        self.assertEqual([_snapshot(bits) for bits in _GLEVEL_DEFAULTS], before)

    def test_compiled_writes_share_records_copy_on_write(self):
        before = [_snapshot(bits) for bits in _GLEVEL_DEFAULTS]
        writes = compile_writes([("u_level1_glevel2", 1), ("r_level1_glevel2", 1), ("w_level0", 0), ("n", 1), ("secure", 1)])
        first, second = PageAttrs(0), PageAttrs(0)
        first.apply(writes)
        second.apply(writes)
        self.assertIs(first.glevel(1, 2), second.glevel(1, 2))
        self.assertIsNot(first.glevel(1, 2), _GLEVEL_DEFAULTS[2])
        self.assertEqual((first.level[0].w, first.page.n, first.secure), (0, 1, 1))
        first["w_level1_glevel2"] = 1
        self.assertEqual(first.get("w_level1_glevel2"), 1)
        self.assertEqual(second.get("w_level1_glevel2"), 0)
        self.assertEqual(second.get("u_level1_glevel2"), 1)
        # A private record takes later compiled writes in place.
        private = first.glevel(1, 2)
        first.apply(compile_writes([("u_level1_glevel2", 0)]))
        self.assertIs(first.glevel(1, 2), private)
        self.assertEqual((private.u, private.w), (0, 1))
        self.assertEqual([_snapshot(bits) for bits in _GLEVEL_DEFAULTS], before)

    def test_shared_records_reject_literal_writes(self):
        attrs = PageAttrs(0)
        attrs.apply(compile_writes([("a_level0_glevel1", 1)]))
        for bits in (attrs.glevel(0, 1), attrs.glevel(4, 4)):
            with self.assertRaises(AttributeError):
                bits.v = 0


if __name__ == "__main__":
    unittest.main()
