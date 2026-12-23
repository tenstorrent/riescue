# SPDX-FileCopyrightText: © 2025 Tenstorrent AI ULC
# SPDX-License-Identifier: Apache-2.0


import unittest
from pathlib import Path

from riescue.lib.toolchain import ToolchainError, ToolFailureType
from riescue.riescuec import RiescueC


class Rv32I(unittest.TestCase):

    def test_0(self):
        args = (
            "--json compliance/tests/rv_i/rv32i.json --cpuconfig dtest_framework/lib/config_spike.json --max_instrs 5000 "
            "--rpt_cnt 1 -cct 0 --fe_tb -tnt --user_config ./compliance/tests/configs/machine_rv64_IMFV.json --seed 0"
        )
        RiescueC.run_cli(args=args.split())

    def test_1(self):
        args = (
            "--json compliance/tests/rv_i/rv32i.json --cpuconfig dtest_framework/lib/config_spike.json --max_instrs 5000 "
            "--rpt_cnt 1 -cct 0 --fe_tb -tnt --user_config ./compliance/tests/configs/machine_rv64_IMFV.json --seed 0"
        )
        RiescueC.run_cli(args=args.split())

    def test_2(self):
        args = (
            "--json compliance/tests/rv_i/rv32i.json --cpuconfig dtest_framework/lib/config_spike.json --max_instrs "
            "5000 --rpt_cnt 1 -cct 1 --fe_tb --user_config ./compliance/tests/configs/machine_rv64_IMFV.json --seed 0"
        )
        RiescueC.run_cli(args=args.split())

    def test_3(self):
        args = (
            "--json compliance/tests/rv_i/rv32i.json --cpuconfig dtest_framework/lib/config_spike.json --max_instrs 5000 "
            "--rpt_cnt 1 -cct 1 --fe_tb -tnt --user_config ./compliance/tests/configs/machine_rv64_IMFV.json --seed 0"
        )
        RiescueC.run_cli(args=args.split())

    def test_4(self):
        args = (
            "--json compliance/tests/rv_i/rv32i.json --cpuconfig dtest_framework/lib/config_spike.json --max_instrs "
            "5000 --rpt_cnt 1 -cct 0 --fe_tb --user_config ./compliance/tests/configs/machine_rv64_IMFV.json --seed 0"
        )
        RiescueC.run_cli(args=args.split())

    def test_5(self):
        args = (
            "--json compliance/tests/rv_i/rv32i.json --cpuconfig dtest_framework/lib/config_spike.json --max_instrs "
            "5000 --rpt_cnt 1 -cct 0 --fe_tb --user_config ./compliance/tests/configs/machine_rv64_IMFV.json --seed 0"
        )
        RiescueC.run_cli(args=args.split())

    def test_6(self):
        args = (
            "--json compliance/tests/rv_i/rv32i.json --cpuconfig dtest_framework/lib/config_spike.json --max_instrs "
            "5000 --rpt_cnt 1 -cct 1 --fe_tb --user_config ./compliance/tests/configs/machine_rv64_IMFV.json --seed 0"
        )
        RiescueC.run_cli(args=args.split())

    def test_7(self):
        args = "--json compliance/tests/rv_i/rv32i.json --cpuconfig dtest_framework/lib/config_spike.json --max_instrs 5000 --rpt_cnt 5 --seed 0"
        RiescueC.run_cli(args=args.split())

    def test_8(self):
        args = (
            "--json compliance/tests/rv_i/rv32i.json --cpuconfig dtest_framework/lib/config_spike.json --max_instrs 5000 "
            "--rpt_cnt 1 -cct 1 --fe_tb -tnt --user_config ./compliance/tests/configs/machine_rv64_IMFV.json --seed 0"
        )
        RiescueC.run_cli(args=args.split())

    def test_9(self):
        args = "--json compliance/tests/rv_i/rv32i.json --cpuconfig dtest_framework/lib/config_spike.json --max_instrs 5000 --rpt_cnt 5 -cct 1 --seed 0"
        RiescueC.run_cli(args=args.split())

    def test_10(self):
        args = "--json compliance/tests/rv_i/rv32i_control_transfer_conditional.json --cpuconfig dtest_framework/lib/config_spike.json --max_instrs 5000 --rpt_cnt 5 -cct 1 --seed 0"
        RiescueC.run_cli(args=args.split())

    def test_11(self):
        args = (
            "--json compliance/tests/rv_i/rv32i_no_branches.json --cpuconfig dtest_framework/lib/config_spike.json --max_instrs "
            "5000 --rpt_cnt 1 -cct 1 --wysiwyg  -tnt --user_config ./compliance/tests/configs/machine_rv64_IMFV.json --seed 0"
        )
        RiescueC.run_cli(args=args.split())

    def test_12(self):
        args = "--json compliance/tests/rv_i/rv32i_compute_register_immediate.json --cpuconfig dtest_framework/lib/config_spike.json --max_instrs 5000 --rpt_cnt 5 --seed 0"
        RiescueC.run_cli(args=args.split())

    def test_13(self):
        args = "--json compliance/tests/rv_i/rv32i_load_store.json --cpuconfig dtest_framework/lib/config_spike.json --max_instrs 5000 --rpt_cnt 5 --seed 0"
        RiescueC.run_cli(args=args.split())

    def test_14(self):
        args = "--json compliance/tests/rv_i/rv32i_control_transfer_unconditional.json --cpuconfig dtest_framework/lib/config_spike.json --max_instrs 5000 --rpt_cnt 5 --seed 0"
        RiescueC.run_cli(args=args.split())

    def test_15(self):
        args = "--json compliance/tests/rv_i/rv32i_compute_register_register.json --cpuconfig dtest_framework/lib/config_spike.json --max_instrs 5000 --rpt_cnt 5 --seed 0"
        RiescueC.run_cli(args=args.split())

    def test_conf(self):
        "checks that conf gets passed through correctly; should raise max instruction limit exception"
        loop_conf = Path(__file__).parents[1] / "riescued/data/loop_conf.py"
        args = "--json compliance/tests/rv_i/rv32i.json --max_instrs 5000 --first_pass_iss whisper --rpt_cnt 5 --seed 0 --whisper_max_instr 2500 --conf " + str(loop_conf)

        with self.assertRaises(ToolchainError) as toolchain_error:
            RiescueC.run_cli(args=args.split())

        self.assertEqual(toolchain_error.exception.kind, ToolFailureType.MAX_INSTRUCTION_LIMIT, "Expected max instruction limit exception, got %s" % toolchain_error.exception.kind)


if __name__ == "__main__":
    unittest.main(verbosity=2)
