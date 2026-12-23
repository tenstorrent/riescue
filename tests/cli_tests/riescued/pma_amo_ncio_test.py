# SPDX-FileCopyrightText: © 2025 Tenstorrent AI ULC
# SPDX-License-Identifier: Apache-2.0

import unittest
from pathlib import Path

from tests.cli_tests.riescued.base_riescued import BaseRiescuedTest


class PmaAmoNcioTest(BaseRiescuedTest):
    """
    Atomics on noncacheable memory and I/O, run through the ISS.

    pma_amo_ncio.s asks for AMOs and reservations on a noncacheable and an io region, which
    the tt_ncio_atomics Conf's entries can hold.
    """

    CPUCONFIG = "riescue/dtest_framework/tests/cpu_config_pma_amo_ncio.json"
    CONF = str(Path(__file__).resolve().parents[3] / "riescue/dtest_framework/lib/pma/confs/tt_ncio_atomics.py")

    def setUp(self):
        self.testname = "riescue/dtest_framework/tests/pma_amo_ncio.s"
        super().setUp()

    def test_amos_allowed_in_ncio(self):
        "NC/IO regions carry AMOs and reservations and the atomics succeed"
        cli_args = ["--run_iss", "--needs_pma", "--cpuconfig", self.CPUCONFIG, "--conf", self.CONF]
        self.run_riescued(testname=self.testname, cli_args=cli_args, iterations=self.iterations)


if __name__ == "__main__":
    unittest.main(verbosity=2)
