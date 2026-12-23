# SPDX-FileCopyrightText: © 2025 Tenstorrent AI ULC
# SPDX-License-Identifier: Apache-2.0
#
import unittest

from riescue.riescuec import RiescueC


class ZfhArith0Test(unittest.TestCase):
    def test_1(self):
        args = "--json compliance/tests/rv_zfh/fp_bringup/zfh_arith.json --cpuconfig dtest_framework/lib/config_spike.json --max_instrs 2500 --rpt_cnt 2 --seed 0"
        RiescueC.run_cli(args=args.split())

    def test_2(self):
        args = "--json compliance/tests/rv_zfh/fp_bringup/zfh_compare.json --cpuconfig dtest_framework/lib/config_spike.json --max_instrs 2500 --rpt_cnt 2 --seed 0"
        RiescueC.run_cli(args=args.split())

    def test_4(self):
        args = "--json compliance/tests/rv_zfh/fp_bringup/zfh_convert_moves.json --cpuconfig dtest_framework/lib/config_spike.json --max_instrs 2500 --rpt_cnt 2 --seed 0"
        RiescueC.run_cli(args=args.split())

    def test_5(self):
        args = "--json compliance/tests/rv_zfh/fp_bringup/zfh_fma.json --cpuconfig dtest_framework/lib/config_spike.json --max_instrs 2500 --rpt_cnt 2 --seed 0"
        RiescueC.run_cli(args=args.split())

    def test_6(self):
        args = "--json compliance/tests/rv_zfh/fp_bringup/zfh_load.json --cpuconfig dtest_framework/lib/config_spike.json --max_instrs 2500 --rpt_cnt 2 --seed 0"
        RiescueC.run_cli(args=args.split())

    def test_7(self):
        args = "--json compliance/tests/rv_zfh/fp_bringup/zfh_sqrt.json --cpuconfig dtest_framework/lib/config_spike.json --max_instrs 2500 --rpt_cnt 2 --seed 0"
        RiescueC.run_cli(args=args.split())

    def test_8(self):
        args = "--json compliance/tests/rv_zfh/fp_bringup/zfh_conversion.json --cpuconfig dtest_framework/lib/config_spike.json --max_instrs 2500 --rpt_cnt 2 --seed 0"
        RiescueC.run_cli(args=args.split())


if __name__ == "__main__":
    unittest.main(verbosity=2)
