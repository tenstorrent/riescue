# SPDX-FileCopyrightText: © 2025 Tenstorrent AI ULC
# SPDX-License-Identifier: Apache-2.0

import unittest

from tests.cli_tests.riescued.base_riescued import BaseRiescuedTest


class InPmaTest(BaseRiescuedTest):
    """
    Tests for ;#random_addr(pma_*) region allocation
    """

    def setUp(self):
        self.testname = "riescue/dtest_framework/tests/test_in_pma.s"
        super().setUp()

    def test_in_pma(self):
        cli_args = ["--run_iss", "--needs_pma"]
        self.run_riescued(testname=self.testname, cli_args=cli_args, iterations=self.iterations)


if __name__ == "__main__":
    unittest.main(verbosity=2)
