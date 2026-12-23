# SPDX-FileCopyrightText: © 2025 Tenstorrent AI ULC
# SPDX-License-Identifier: Apache-2.0

import unittest
from tests.cli_tests.riescued.base_riescued import BaseRiescuedTest


class Rv32Tests(BaseRiescuedTest):
    """
    RV32 test generation across privilege modes, Sv32 paging, MP, and virtualization.
    """

    def setUp(self):
        self.testname = "dtest_framework/tests/rv32_min.s"
        self.default_args = ["--run_iss", "--whisper_max_instr", "100000"]
        super().setUp()

    def test_rv32_minimal_cpuconfig(self):
        minimal = ["--cpuconfig", "dtest_framework/tests/cpu_config_rv32.json", "--whisper_config_json", "dtest_framework/lib/whisper_rv32_minimal_config.json"]
        args = self.default_args + minimal + ["--test_priv_mode", "machine"]
        self.run_riescued(testname=self.testname, cli_args=args, iterations=1)

    def test_rv32_all_priv_paging(self):
        for test_priv in ["machine", "super", "user"]:
            for paging in ["disable", "sv32"]:
                args = self.default_args + ["--test_priv_mode", test_priv, "--test_paging_mode", paging]
                self.run_riescued(testname=self.testname, cli_args=args, iterations=1)

    def test_rv32_deleg_to_super(self):
        args = self.default_args + ["--test_priv_mode", "user", "--test_paging_mode", "sv32", "--deleg_excp_to", "super"]
        self.run_riescued(testname=self.testname, cli_args=args, iterations=1)

    def test_rv32_mp(self):
        for mp_mode in ["parallel", "simultaneous"]:
            args = self.default_args + ["--num_cpus", "2", "--mp_mode", mp_mode, "--test_priv_mode", "super", "--test_paging_mode", "sv32"]
            self.run_riescued(testname=self.testname, cli_args=args, iterations=1)

    def test_rv32_virtualized(self):
        args = self.default_args + ["--test_env", "virtualized", "--test_priv_mode", "super", "--test_paging_mode", "sv32", "--test_paging_g_mode", "sv32"]
        self.run_riescued(testname=self.testname, cli_args=args, iterations=1)

    def test_rv32_test_arch_override(self):
        "--test_arch rv32 retargets tests whose bodies are XLEN-agnostic"
        for testname in ["end_test.s", "check_excp.s", "test_interrupts.s", "test_macros.s"]:
            args = self.default_args + ["--test_arch", "rv32"]
            self.run_riescued(testname=f"dtest_framework/tests/{testname}", cli_args=args, iterations=1)


if __name__ == "__main__":
    unittest.main(verbosity=2)
