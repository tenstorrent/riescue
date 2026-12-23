# SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC
# SPDX-License-Identifier: Apache-2.0

import unittest

from tests.cli_tests.riescued.base_riescued import BaseRiescuedTest


class PmaPmpCrossTest(BaseRiescuedTest):
    """
    Exact pma_size / pmp_size entries crossed with page size: each span lies in exact
    entries while its page may be larger or smaller than them.
    """

    testname = "riescue/dtest_framework/tests/test_pma_pmp_cross.s"
    # (span name, span size, region equate prefix, exact region size, page bytes)
    SPANS = (
        ("a", 0x40, "pmp_a_phys", 0x40, 0x1000),
        ("b", 0x40, "pmp_b_phys", 0x40, 0x200000),
        ("b", 0x40, "pma_b_phys", 0x1000, 0x200000),
        ("c", 0x40, "pma_c_phys", 0x1000, 0x200000),
        ("d", 0x1000, "pmp_d_phys", 0x10000, 0x1000),
        ("e", 0x40, "pmp_e_phys", 0x2000, 0x200000),
        ("e", 0x40, "pma_e_phys", 0x1000, 0x200000),
    )

    def _run(self, *cli_args: str):
        for i, _result in enumerate(self.run_riescued_generator(testname=self.testname, cli_args=["--run_iss", "--needs_pma", *cli_args], iterations=self.iterations)):
            equates = dict(self.equates_regex.findall((self.test_dir / f"seed_{i}" / "test_pma_pmp_cross_equates.inc").read_text()))
            for span, span_size, region, region_size, page in self.SPANS:
                pa, va = int(equates[f"{span}_phys"], 0), int(equates[f"{span}_lin"], 0)
                base, size = int(equates[f"{region}_base"], 0), int(equates[f"{region}_size"], 0)
                self.assertEqual(size, region_size, region)
                self.assertEqual(base % size, 0, f"{region} is NAPOT")
                self.assertTrue(base <= pa and pa + span_size <= base + size, f"{span}_phys in {region}")
                self.assertEqual(pa % span_size, 0, f"{span}_phys aligned")
                self.assertEqual(pa % page, va % page, f"{span} VA/PA page offset")

    def test_super(self):
        self._run("--test_priv_mode", "super", "--test_env", "bare_metal")

    def test_user(self):
        self._run("--test_priv_mode", "user", "--test_env", "bare_metal")

    def test_virtualized(self):
        self._run("--test_priv_mode", "super", "--test_env", "virtualized")


if __name__ == "__main__":
    unittest.main(verbosity=2)
