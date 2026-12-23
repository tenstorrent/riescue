# SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC
# SPDX-License-Identifier: Apache-2.0

import unittest

from tests.cli_tests.riescued.base_riescued import BaseRiescuedTest


class ExplicitPlacementIoTest(BaseRiescuedTest):
    "Pages placed via custom_region= in a test_access=false IO range marked allow_explicit_placement"

    CPUCONFIG = "riescue/dtest_framework/tests/cpu_config_explicit_placement_io.json"

    def setUp(self):
        self.testname = "riescue/dtest_framework/tests/explicit_placement_io.s"
        super().setUp()

    def test_explicit_placement_io(self):
        cli_args = ["--run_iss", "--cpuconfig", self.CPUCONFIG]
        self.run_riescued(testname=self.testname, cli_args=cli_args, iterations=self.iterations)

    def test_explicit_placement_io_with_pmp(self):
        "allow_explicit_placement ranges get their own PMP entry, so no catch-all is needed"
        cli_args = ["--run_iss", "--cpuconfig", self.CPUCONFIG, "--setup_pmp"]
        self.run_riescued(testname=self.testname, cli_args=cli_args, iterations=self.iterations)


if __name__ == "__main__":
    unittest.main(verbosity=2)
