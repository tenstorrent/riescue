# SPDX-FileCopyrightText: © 2025 Tenstorrent AI ULC
# SPDX-License-Identifier: Apache-2.0


import unittest

from riescue.riescuec import RiescueC

# The default cpuconfig has no Zbc, so this test runs on a cpuconfig/whisper pair that enables it. Spike cannot model that config, so both passes run on whisper
ZBC_CONFIG = (
    "--json compliance/tests/rv_zbc/rv32zbc.json --cpuconfig dtest_framework/lib/config_scalar_crypto.json "
    "--whisper_config_json dtest_framework/lib/whisper_config_scalar_crypto.json --first_pass_iss whisper"
)


class Rv32Zbc(unittest.TestCase):

    def test_0(self):
        args = f"{ZBC_CONFIG} --max_instrs 10000           --rpt_cnt 5  -cct 1 --seed 0"
        RiescueC.run_cli(args=args.split())

    def test_1(self):
        args = f"{ZBC_CONFIG} --num_cpus 2 --mp_mode simultaneous --max_instrs 5000 --rpt_cnt 5 --seed 0"
        RiescueC.run_cli(args=args.split())

    def test_2(self):
        args = f"{ZBC_CONFIG} --max_instrs 10000           --rpt_cnt 5 --seed 0"
        RiescueC.run_cli(args=args.split())

    def test_3(self):
        args = f"{ZBC_CONFIG} --num_cpus 2 --mp_mode parallel --max_instrs 5000 --rpt_cnt 5 --seed 0"
        RiescueC.run_cli(args=args.split())


if __name__ == "__main__":
    unittest.main(verbosity=2)
