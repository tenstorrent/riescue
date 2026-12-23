# SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC
# SPDX-License-Identifier: Apache-2.0

import unittest

from riescue import RiescueD
from tests.cli_tests.riescued.base_riescued import BaseRiescuedTest


class HypervisorMultiGmapTests(BaseRiescuedTest):
    """A user G map plus a VS map bound to it generate their own trees and root-CSR equates."""

    def setUp(self):
        self.testname = "dtest_framework/tests/test_vs_multi_gstage.s"
        super().setUp()

    def _pagetables(self, result: RiescueD) -> str:
        elf = result.generated_files.elf
        return elf.with_name(f"{elf.stem}_pagetables.inc").read_text()

    def test_vs_and_g_paging(self):
        args = ["--run_iss", "--test_env", "virtualized", "--test_paging_mode", "sv39", "--test_paging_g_mode", "sv48"]
        for result in self.run_riescued(testname=self.testname, cli_args=args, iterations=self.iterations):
            equates = self.get_all_equates(result)
            for name in ("map_os_vsatp", "map_hyp_hgatp", "g1_hgatp", "vs1_vsatp"):
                self.assertIn(name, equates)
            self.assertNotIn("map_hyp_satp", equates)
            self.assertNotEqual(equates["g1_hgatp"], equates["map_hyp_hgatp"])
            self.assertEqual(equates["g1_hgatp"], (9 << 60) | (equates["g1_sptbr"] >> 12))
            # GPAs are drawn apart from HPAs.
            pairs = (("lin_both__gpa", "phys_both"), ("lin_os__gpa", "__auto_phys_lin_os"), ("lin_vs1__gpa", "__auto_phys_lin_vs1"))
            self.assertTrue(any(equates[gpa] != equates[hpa] for gpa, hpa in pairs))
            tables = self._pagetables(result)
            self.assertIn("__pagetable_vs1_", tables)
            self.assertIn("__pagetable_g1_", tables)

    def test_bare_vs(self):
        args = ["--run_iss", "--test_env", "virtualized", "--test_paging_mode", "disable", "--test_paging_g_mode", "sv39"]
        for result in self.run_riescued(testname=self.testname, cli_args=args, iterations=self.iterations):
            equates = self.get_all_equates(result)
            self.assertEqual(equates["vs1_vsatp"], 0)
            self.assertEqual(equates["vs1_hgatp"], equates["g1_hgatp"])
            # Bare VS-stage: GPA == VA.
            self.assertEqual(equates["lin_both__gpa"], equates["lin_both"])
            self.assertEqual(equates["lin_vs1__gpa"], equates["lin_vs1"])
            self.assertIn("__pagetable_g1_", self._pagetables(result))

    def test_random_modes(self):
        self.run_riescued(testname=self.testname, cli_args=["--run_iss", "--test_env", "virtualized"], iterations=self.iterations)


if __name__ == "__main__":
    unittest.main(verbosity=2)
