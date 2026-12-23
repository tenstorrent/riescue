# SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC
# SPDX-License-Identifier: Apache-2.0

import unittest

from tests.cli_tests.riescued.base_riescued import BaseRiescuedTest


class PtePmaTest(BaseRiescuedTest):
    """
    Tests for page_mapping pma_* (page-table frames placed in a PMA)
    """

    def test_pte_pma(self):
        "VS / single-stage levels, per-level PMAs, and modify_pt read-back"
        cli_args = ["--run_iss", "--needs_pma"]
        self.run_riescued(testname="riescue/dtest_framework/tests/test_pte_pma.s", cli_args=cli_args, iterations=self.iterations)

    def test_pte_pma_randomized(self):
        "As test_pte_pma, with PMA randomization programming the regions"
        cli_args = ["--run_iss", "--needs_pma", "--enable_pma_randomization"]
        self.run_riescued(testname="riescue/dtest_framework/tests/test_pte_pma.s", cli_args=cli_args, iterations=self.iterations)

    def test_pte_pma_gstage(self):
        "g-stage tables of a page's GPA and of its VS leaf table"
        cli_args = ["--run_iss", "--needs_pma", "--enable_pma_randomization"]
        self.run_riescued(testname="riescue/dtest_framework/tests/test_pte_pma_gstage.s", cli_args=cli_args, iterations=self.iterations)

    def test_pte_in_pma(self):
        "--pte_in_pma_pct places un-keyed tables (and roots) in the test's existing PMAs"
        cli_args = ["--run_iss", "--needs_pma", "--enable_pma_randomization", "--pte_in_pma_pct", "100"]
        self.run_riescued(testname="riescue/dtest_framework/tests/test_pte_pma.s", cli_args=cli_args, iterations=self.iterations)

    def test_pte_in_pma_gstage(self):
        "--pte_in_pma_pct with a G-stage: VS tables, their g-stage walks and the hgatp root"
        cli_args = ["--run_iss", "--needs_pma", "--enable_pma_randomization", "--pte_in_pma_pct", "50"]
        self.run_riescued(testname="riescue/dtest_framework/tests/test_pte_pma_gstage.s", cli_args=cli_args, iterations=self.iterations)


if __name__ == "__main__":
    unittest.main(verbosity=2)
