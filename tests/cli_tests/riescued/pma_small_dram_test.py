# SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC
# SPDX-License-Identifier: Apache-2.0

import unittest

from tests.cli_tests.riescued.base_riescued import BaseRiescuedTest


class PmaSmallDramTest(BaseRiescuedTest):
    """
    pma_* pages and a 1 GiB page on a DRAM window with a single 1 GiB-aligned slot.
    """

    CPUCONFIG = "riescue/dtest_framework/tests/cpu_config_small_dram.json"

    def setUp(self):
        self.testname = "riescue/dtest_framework/tests/test_pma_small_dram.s"
        super().setUp()

    def test_needs_pma(self):
        cli_args = ["--run_iss", "--cpuconfig", self.CPUCONFIG, "--needs_pma"]
        self.run_riescued(testname=self.testname, cli_args=cli_args, iterations=self.iterations)

    def test_pma_randomization(self):
        cli_args = ["--run_iss", "--cpuconfig", self.CPUCONFIG, "--enable_pma_randomization"]
        self.run_riescued(testname=self.testname, cli_args=cli_args, iterations=self.iterations)


if __name__ == "__main__":
    unittest.main(verbosity=2)
