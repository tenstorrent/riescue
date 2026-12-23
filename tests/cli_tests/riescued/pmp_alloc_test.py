# SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC
# SPDX-License-Identifier: Apache-2.0

import re
import unittest

from tests.cli_tests.riescued.base_riescued import BaseRiescuedTest


class PmpAllocTest(BaseRiescuedTest):
    """
    Tests for random_addr in_pmp and page_mapping pmp_* (per-address PMP entries)
    """

    testname = "riescue/dtest_framework/tests/test_pmp_alloc.s"

    def _run(self, *cli_args: str):
        for i, _result in enumerate(self.run_riescued_generator(testname=self.testname, cli_args=["--run_iss", *cli_args], iterations=self.iterations)):
            self._assert_requested_first(self.test_dir / f"seed_{i}")

    def _assert_requested_first(self, test_dir):
        "Each requested region is pmpaddr0.. in equate order, ahead of the memory-map entries, with its _base/_size equates"
        equates = dict(self.equates_regex.findall((test_dir / "test_pmp_alloc_equates.inc").read_text()))
        loader = (test_dir / "test_pmp_alloc_loader.inc").read_text()
        ranges = re.findall(r"# Setup pmpaddr(\d+) covering \[0x([0-9a-f]+), 0x([0-9a-f]+)\]", loader)
        names = ["pmp_ro_phys", "pmp_nx_phys", "pmp_combo_phys", "pmp_pte_walk_lin_level0"]
        for idx, name in enumerate(names):
            base, size = int(equates[f"{name}_base"], 0), int(equates[f"{name}_size"], 0)
            self.assertEqual((int(ranges[idx][0]), int(ranges[idx][1], 16), int(ranges[idx][2], 16)), (idx, base, base + size), name)

    def test_super(self):
        self._run("--test_priv_mode", "super", "--test_env", "bare_metal")

    def test_user(self):
        self._run("--test_priv_mode", "user", "--test_env", "bare_metal")

    def test_virtualized_super(self):
        self._run("--test_priv_mode", "super", "--test_env", "virtualized")

    def test_virtualized_user(self):
        self._run("--test_priv_mode", "user", "--test_env", "virtualized")


if __name__ == "__main__":
    unittest.main(verbosity=2)
