# SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC
# SPDX-License-Identifier: Apache-2.0

import unittest

import riescue.lib.enums as RV
from riescue.dtest_framework.config import FeatMgr
from riescue.dtest_framework.pool import Pool
from riescue.dtest_framework.runtime import Runtime
from riescue.dtest_framework.runtime.macros import Macros
from riescue.lib.rand import RandNum


def force_supervisor_code(num_cpus: int, mp: RV.RiscvMPEnablement) -> str:
    featmgr = FeatMgr(num_cpus=num_cpus, mp=mp, mp_mode=RV.RiscvMPMode.MP_SIMULTANEOUS, paging_mode=RV.RiscvPagingModes.SV39)
    macros = Runtime(rng=RandNum(seed=1), pool=Pool(), featmgr=featmgr)._modules["macros"]
    assert isinstance(macros, Macros)
    code = macros.get_hart_context_with_override()
    lines = [line.strip() for line in code.splitlines()]
    return lines[lines.index(".elseif \\__force_supervisor") + 1]


class ForceSupervisorHartContextTest(unittest.TestCase):
    """__force_supervisor resolves the running hart's context, not hart 0's."""

    def test_single_hart_uses_sscratch(self):
        self.assertEqual(force_supervisor_code(1, RV.RiscvMPEnablement.MP_OFF), "csrr tp, sscratch")

    def test_multi_hart_uses_sscratch(self):
        for num_cpus in (1, 2, 8):
            self.assertEqual(force_supervisor_code(num_cpus, RV.RiscvMPEnablement.MP_ON), "csrr tp, sscratch")


if __name__ == "__main__":
    unittest.main()
