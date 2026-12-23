# SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC
# SPDX-License-Identifier: Apache-2.0

"""``;#page_mapping(..., pma_<attr>[<sel>]=...)`` parsing."""

import pathlib
import tempfile
import unittest

from riescue.dtest_framework.parser import Parser
from riescue.dtest_framework.pool import Pool


class PtePmaParseTest(unittest.TestCase):
    def _mapping(self, options: str):
        with tempfile.NamedTemporaryFile("w", suffix=".s", delete=False) as handle:
            handle.write(";#random_addr(name=lin1, type=linear, size=0x1000, and_mask=0xfffffffffffff000)\n")
            handle.write(f";#page_mapping(lin_name=lin1, phys_name=&random, v=1, r=1, w=1, pagesize=['4kb'], {options})\n")
            path = handle.name
        self.addCleanup(pathlib.Path(path).unlink)
        pool = Pool()
        Parser(filename=pathlib.Path(path), pool=pool).parse()
        (ppm,) = pool.get_raw_parsed_page_mappings()
        return ppm

    def test_keys_by_level_and_glevel(self):
        ppm = self._mapping("pma_cacheable_level0=0, pma_read_glevel2=0, pma_min_amo_level1_glevel0=swap")
        self.assertEqual(
            ppm.pte_pma,
            {
                (0, None): {"cacheable": "0"},
                (None, 2): {"read": "0"},
                (1, 0): {"min_amo": "swap"},
            },
        )

    def test_symbolic_selectors(self):
        ppm = self._mapping("pma_kind=io, pma_read_nonleaf=0, pma_execute_nonleaf_gleaf=0, pma_execute_nonleaf_gnonleaf=1, pma_cacheable_leaf_gleaf=0, pma_x_combining_leaf_gnonleaf=1")
        self.assertEqual(
            ppm.pte_pma,
            {
                "leaf": {"kind": "io"},
                "nonleaf": {"read": "0"},
                "nonleaf_gleaf": {"execute": "0"},
                "nonleaf_gnonleaf": {"execute": "1"},
                "leaf_gleaf": {"cacheable": "0"},
                "leaf_gnonleaf": {"x_combining": "1"},
            },
        )

    def test_suffix_never_reads_as_a_pte_bit_option(self):
        # pma_read_nonleaf holds "d_nonleaf=", pma_rsrv_nonleaf "v_nonleaf=", pma_x_combining_leaf_gnonleaf "g_leaf_gnonleaf=".
        ppm = self._mapping("pma_read_nonleaf=0, pma_rsrv_nonleaf=none, pma_x_combining_leaf_gnonleaf=1")
        self.assertEqual((ppm.d_nonleaf, ppm.v_nonleaf, ppm.g_leaf_gnonleaf), (True, True, False))
        self.assertEqual(ppm.pte_pma, {"nonleaf": {"read": "0", "rsrv": "none"}, "leaf_gnonleaf": {"x_combining": "1"}})

    def test_attributes_accumulate_per_key(self):
        ppm = self._mapping("pma_kind_level0=main, pma_cacheable_level0=0")
        self.assertEqual(ppm.pte_pma, {(0, None): {"kind": "main", "cacheable": "0"}})

    def test_bounds_and_alternatives_stay_raw(self):
        ppm = self._mapping("pma_max_rsrv_nonleaf=non_eventual, pma_kind=main|io")
        self.assertEqual(ppm.pte_pma, {"nonleaf": {"max_rsrv": "non_eventual"}, "leaf": {"kind": "main|io"}})

    def test_mapping_without_pte_pma_is_untouched(self):
        ppm = self._mapping("a=1, d=1")
        self.assertEqual(ppm.pte_pma, {})
        self.assertEqual(ppm.pte_needs, {})

    def test_level_no_paging_mode_has_rejected(self):
        with self.assertRaisesRegex(ValueError, "no paging mode has"):
            self._mapping("pma_cacheable_glevel5=0")

    def test_unknown_selector_reads_as_part_of_the_attribute(self):
        # The platform's attributes are not known yet; the generator rejects these names
        ppm = self._mapping("pma_read_gleaf=0, pma_read_nonleaf_level0=0")
        self.assertEqual(ppm.pte_pma, {"leaf": {"read_gleaf": "0"}, (0, None): {"read_nonleaf": "0"}})


if __name__ == "__main__":
    unittest.main()
