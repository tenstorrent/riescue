# SPDX-FileCopyrightText: © 2025 Tenstorrent AI ULC
# SPDX-License-Identifier: Apache-2.0


import unittest

from riescue.riescuec import RiescueC


class IncludeInsns(unittest.TestCase):

    def test_0(self):
        args = (
            "--json compliance/tests/rv_d/include_insns.json --cpuconfig dtest_framework/lib/config_spike.json "
            "--max_instrs 2500 --user_config ./compliance/tests/configs/d_ext_bare.json --rpt_cnt 2 -cct 1 --seed 0"
        )
        RiescueC.run_cli(args=args.split())

    def test_1(self):
        args = (
            "--json compliance/tests/rv_d/include_insns.json --cpuconfig dtest_framework/lib/config_spike.json "
            "--max_instrs 2500 --user_config ./compliance/tests/configs/d_ext_bare.json --rpt_cnt 2 --seed 0"
        )
        RiescueC.run_cli(args=args.split())

    def test_2(self):
        args = (
            "--json compliance/tests/rv_d/include_insns.json --cpuconfig dtest_framework/lib/config_spike.json "
            "--max_instrs 2500 --user_config ./compliance/tests/configs/d_ext_minimal.json --rpt_cnt 2 -cct 1 --seed 0"
        )
        RiescueC.run_cli(args=args.split())

    def test_3(self):
        args = (
            "--json compliance/tests/rv_d/include_insns.json --cpuconfig dtest_framework/lib/config_spike.json "
            "--max_instrs 2500 --user_config ./compliance/tests/configs/d_ext_minimal.json --rpt_cnt 2 --seed 0"
        )
        RiescueC.run_cli(args=args.split())


if __name__ == "__main__":
    unittest.main(verbosity=2)
