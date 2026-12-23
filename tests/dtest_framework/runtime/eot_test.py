# SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC
# SPDX-License-Identifier: Apache-2.0

"""Unit tests for the optional per-hart private EOT halt loops."""

import unittest

import riescue.lib.enums as RV
from riescue.dtest_framework.config import FeatMgr
from riescue.dtest_framework.pool import Pool
from riescue.dtest_framework.runtime import Runtime
from riescue.dtest_framework.runtime.eot import Eot
from riescue.lib.rand import RandNum


class EotPrivateHaltTest(unittest.TestCase):
    def _halt(self, **featmgr_kwargs) -> str:
        runtime = Runtime(rng=RandNum(seed=1), pool=Pool(), featmgr=FeatMgr(**featmgr_kwargs))
        eot = runtime._modules["eot"]
        assert isinstance(eot, Eot)
        return eot.halt()

    def test_default_is_shared_loop_only(self):
        code = self._halt(num_cpus=2)
        self.assertIn("eot__halt_loop:", code)
        self.assertNotIn("eot__halt_loop_hart", code)
        self.assertNotIn("mhartid", code)

    def test_single_hart_ignores_flag(self):
        self.assertEqual(self._halt(num_cpus=1, eot_private_halt=True), self._halt(num_cpus=1))

    def test_private_loops_one_per_hart_128b_aligned(self):
        code = self._halt(num_cpus=3, eot_private_halt=True)
        self.assertIn("csrr t0, mhartid", code)
        for idx in range(3):
            self.assertIn(f"beq t0, t1, eot__halt_loop_hart{idx}", code)
            self.assertIn(f".balign 128\neot__halt_loop_hart{idx}:\n    wfi\n    j eot__halt_loop_hart{idx}", code)
        # trailing pad keeps the last hart's line + next line private from the shared fallback loop
        self.assertLess(code.rindex(".balign 128"), code.index("eot__halt_loop:"))
        self.assertGreater(code.rindex(".balign 128"), code.index("j eot__halt_loop_hart2"))

    def test_pre_mp_done_runs_before_hart_counts_itself_ended(self):
        featmgr = FeatMgr(num_cpus=2)
        featmgr.register_hook(RV.HookPoint.PRE_MP_DONE, lambda _: "pre_mp_done_marker:\n")
        runtime = Runtime(rng=RandNum(seed=1), pool=Pool(), featmgr=featmgr)
        eot = runtime._modules["eot"]
        assert isinstance(eot, Eot)
        code = eot._mp_end_test()
        self.assertLess(code.index("pre_mp_done_marker:"), code.index("eot__mark_done:"))

    def test_discontiguous_hart_ids_dispatch_on_mhartid(self):
        code = self._halt(num_cpus=2, hart_ids=[4, 9], eot_private_halt=True)
        self.assertIn("li t1, 4\n    beq t0, t1, eot__halt_loop_hart0", code)
        self.assertIn("li t1, 9\n    beq t0, t1, eot__halt_loop_hart1", code)


if __name__ == "__main__":
    unittest.main()
