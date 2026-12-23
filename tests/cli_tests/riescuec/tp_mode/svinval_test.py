# SPDX-FileCopyrightText: © 2025 Tenstorrent AI ULC
# SPDX-License-Identifier: Apache-2.0


import unittest

from tests.cli_tests.riescuec.base import BaseRiescueCTest


class SvinvalTest(BaseRiescueCTest):
    "Runs svinval test plan"

    def test_cli(self):
        self.run_tp_mode(plan="svinval", cli_args=["--test_paging_mode", "sv39", "--test_priv_mode", "super", "--repeat_times", "1", "--deleg_excp_to", "machine"])
        self.run_tp_mode(plan="svinval", cli_args=["--test_paging_mode", "sv39", "--test_priv_mode", "user", "--repeat_times", "1", "--deleg_excp_to", "machine"])
        self.run_tp_mode(plan="svinval", cli_args=["--test_paging_mode", "sv48", "--test_priv_mode", "super", "--repeat_times", "1", "--deleg_excp_to", "machine"])
        self.run_tp_mode(plan="svinval", cli_args=["--test_paging_mode", "sv48", "--test_priv_mode", "user", "--repeat_times", "1", "--deleg_excp_to", "machine"])
        self.run_tp_mode(plan="svinval", cli_args=["--test_paging_mode", "sv57", "--test_priv_mode", "super", "--repeat_times", "1", "--deleg_excp_to", "machine"])
        self.run_tp_mode(plan="svinval", cli_args=["--test_paging_mode", "sv57", "--test_priv_mode", "user", "--repeat_times", "1", "--deleg_excp_to", "machine"])

    def test_cli_virtualized(self):
        for paging_mode in ("sv39", "sv48", "sv57"):
            self.run_tp_mode(
                plan="svinval",
                cli_args=["--test_paging_mode", paging_mode, "--test_paging_g_mode", paging_mode, "--test_priv_mode", "super", "--test_env", "virtualized", "--repeat_times", "1"],
            )


if __name__ == "__main__":
    unittest.main(verbosity=2)
