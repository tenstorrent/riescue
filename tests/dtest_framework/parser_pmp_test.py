# SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC
# SPDX-License-Identifier: Apache-2.0

"""``;#random_addr(..., pmp_*=...)`` and ``;#page_mapping(..., pmp_*=...)`` parsing."""

import pathlib
import tempfile
import unittest

from riescue.dtest_framework.lib.pmp import PmpInfo
from riescue.dtest_framework.parser import PAGE_PMA_KEY, PAGE_PMP_KEY, Parser, pte_key_name, pte_option_suffix
from riescue.dtest_framework.pool import Pool


def _parse(text: str, test: unittest.TestCase) -> Pool:
    with tempfile.NamedTemporaryFile("w", suffix=".s", delete=False) as handle:
        handle.write(text)
        path = handle.name
    test.addCleanup(pathlib.Path(path).unlink)
    pool = Pool()
    Parser(filename=pathlib.Path(path), pool=pool).parse()
    return pool


class RandomAddrPmpParseTest(unittest.TestCase):
    def _addr(self, options: str):
        return _parse(f";#random_addr(name=p1, {options})\n", self).get_parsed_addr("p1")

    def test_in_pmp_defaults(self):
        addr = self._addr("type=physical, size=0x1000, pmp_read=1")
        self.assertEqual(addr.in_pmp, 1)
        assert isinstance(addr.pmp_info, PmpInfo)
        self.assertEqual(addr.pmp_info.perm_key(), (1, 1, 1))
        self.assertEqual(addr.pmp_info.pmp_size, 0)
        self.assertEqual(addr.needs, {})
        self.assertIsNone(addr.pma_info)

    def test_pma_keys_are_kept_raw(self):
        addr = self._addr("type=physical, size=0x1000, pma_kind=io, pma_min_amo=swap, pma_x_combining=1, pma_size=0x2000, pma_masked=1")
        self.assertTrue(addr.in_pma)
        self.assertEqual(addr.pma_keys, {"kind": "io", "min_amo": "swap", "x_combining": "1"})
        self.assertEqual((addr.pma_size, addr.exact_pma_size, addr.pma_masked), (0x2000, 0x2000, 1))
        self.assertIsNone(addr.pma_info)

    def test_no_pmp(self):
        addr = self._addr("type=physical, size=0x1000")
        self.assertEqual(addr.in_pmp, 0)
        self.assertIsNone(addr.pmp_info)

    def test_explicit_perms_and_size(self):
        addr = self._addr("type=physical, size=0x1000, pmp_read=1, pmp_write=0, pmp_execute=0, pmp_size=0x2000")
        assert addr.pmp_info is not None
        self.assertEqual(addr.pmp_info.perm_key(), (1, 0, 0))
        self.assertEqual(addr.pmp_info.pmp_size, 0x2000)

    def test_arg_order_independent(self):
        addr = self._addr("pmp_execute=0, pmp_size=0x4000, size=0x1000, type=physical")
        assert addr.pmp_info is not None
        self.assertEqual(addr.pmp_info.perm_key(), (1, 1, 0))
        self.assertEqual(addr.pmp_info.pmp_size, 0x4000)

    def test_pmp_key_implies_pmp(self):
        addr = self._addr("type=physical, size=0x1000, pmp_read=1")
        self.assertTrue(addr.in_pmp)
        assert addr.pmp_info is not None
        self.assertEqual(addr.pmp_info.perm_key(), (1, 1, 1))

    def test_derived_fields_are_not_options(self):
        for key in ("in_pmp", "in_pma", "needs"):
            with self.subTest(key=key), self.assertRaisesRegex(ValueError, f"p1.*unknown option '{key}'"):
                self._addr(f"type=physical, size=0x1000, {key}=1")

    def test_pmp_keys_need_physical(self):
        with self.assertRaisesRegex(ValueError, "p1.*pmp_\\* keys need type=physical"):
            self._addr("type=linear, size=0x1000, pmp_read=1")

    def test_unknown_pmp_key_rejected(self):
        with self.assertRaisesRegex(ValueError, "p1.*pmp_colour"):
            self._addr("type=physical, size=0x1000, pmp_colour=1")

    def test_in_pmp_on_linear_rejected(self):
        with self.assertRaisesRegex(ValueError, "p1.*type=physical"):
            self._addr("type=linear, size=0x1000, pmp_write=0")

    def test_write_without_read_rejected(self):
        with self.assertRaisesRegex(ValueError, "p1.*pmp_write=1 needs pmp_read=1"):
            self._addr("type=physical, size=0x1000, pmp_read=0, pmp_write=1")


class PtePmpParseTest(unittest.TestCase):
    def _mapping(self, options: str):
        pool = _parse(
            ";#random_addr(name=lin1, type=linear, size=0x1000, and_mask=0xfffffffffffff000)\n" f";#page_mapping(lin_name=lin1, phys_name=&random, v=1, r=1, w=1, pagesize=['4kb'], {options})\n",
            self,
        )
        (ppm,) = pool.get_raw_parsed_page_mappings()
        return ppm

    def test_keys_by_selector(self):
        ppm = self._mapping("pmp_read=1, pmp_write_level0=0, pmp_execute_glevel2=0, pmp_read_level1_glevel0=0, pmp_read_nonleaf=0, pmp_write_leaf_gnonleaf=0")
        self.assertEqual(
            ppm.pte_pmp,
            {
                "leaf": {"pmp_read": 1},
                (0, None): {"pmp_write": 0},
                (None, 2): {"pmp_execute": 0},
                (1, 0): {"pmp_read": 0},
                "nonleaf": {"pmp_read": 0},
                "leaf_gnonleaf": {"pmp_write": 0},
            },
        )
        self.assertEqual(ppm.pte_pma, {})
        self.assertEqual(ppm.pte_needs, {})
        self.assertTrue(ppm.d_nonleaf, "pmp_read_nonleaf is not d_nonleaf")

    def test_coexists_with_pma(self):
        ppm = self._mapping("pma_kind=io, pmp_write=0, pmp_read=1")
        self.assertEqual(ppm.pte_pma, {"leaf": {"kind": "io"}})
        self.assertEqual(ppm.pte_pmp, {"leaf": {"pmp_write": 0, "pmp_read": 1}})

    def test_bad_level_rejected(self):
        with self.assertRaisesRegex(ValueError, "no paging mode has"):
            self._mapping("pmp_read_level5=1")

    def test_bad_value_rejected(self):
        with self.assertRaisesRegex(ValueError, "lin1.*must be 0 or 1"):
            self._mapping("pmp_read=2")

    def test_unknown_perm_rejected(self):
        for option in ("pmp_lock=1", "pmp_size=0x1000", "pmp_read_gleaf=1"):
            with self.subTest(option=option), self.assertRaisesRegex(ValueError, f"unknown option '{option.split('=')[0]}'"):
                self._mapping(option)


class PublicNamesTest(unittest.TestCase):
    def test_key_regexes(self):
        pma = PAGE_PMA_KEY.match("pma_cacheable_level1_glevel0")
        pmp = PAGE_PMP_KEY.match("pmp_write_glevel3")
        sym = PAGE_PMP_KEY.match("pmp_read_nonleaf_gleaf")
        assert pma is not None and pmp is not None and sym is not None
        self.assertEqual(pma.groups(), ("cacheable", None, "1", "0"))
        self.assertEqual(pmp.groups(), ("write", None, None, "3"))
        self.assertEqual(sym.groups(), ("read", "nonleaf_gleaf", None, None))
        self.assertIsNone(PAGE_PMP_KEY.match("pmp_size"))

    def test_pte_key_name(self):
        self.assertEqual(pte_key_name("nonleaf"), "nonleaf")
        self.assertEqual(pte_key_name((2, None)), "level2")
        self.assertEqual(pte_key_name((1, 0)), "level1_glevel0")
        self.assertEqual(pte_option_suffix("leaf"), "")
        self.assertEqual(pte_option_suffix((None, 1)), "_glevel1")


if __name__ == "__main__":
    unittest.main()
