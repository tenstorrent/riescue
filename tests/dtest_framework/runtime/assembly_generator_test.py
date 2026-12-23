# SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC
# SPDX-License-Identifier: Apache-2.0

"""Unit tests for AssemblyGenerator.switch_test_privilege."""

import unittest

import riescue.lib.enums as RV
from riescue.dtest_framework.config import FeatMgr
from riescue.dtest_framework.pool import Pool
from riescue.dtest_framework.runtime import Runtime
from riescue.dtest_framework.runtime.assembly_generator import AssemblyGenerator
from riescue.lib.rand import RandNum

PRE_XRET = "fence rw, rw # pre_xret marker"


class SwitchTestPrivilegeTest(unittest.TestCase):
    def setUp(self):
        runtime = Runtime(rng=RandNum(seed=1), pool=Pool(), featmgr=FeatMgr())
        self.gen = runtime._modules["eot"]
        assert isinstance(self.gen, AssemblyGenerator)

    def _assert_pre_xret_before(self, code: str, xret: str, after: str):
        self.assertIn(PRE_XRET, code)
        self.assertEqual(code.count(PRE_XRET), 1)
        self.assertLess(code.index(after), code.index(PRE_XRET))
        self.assertLess(code.index(PRE_XRET), code.rindex(xret))
        self.assertTrue(code.rstrip().endswith(xret))

    def test_pre_xret_machine_to_super(self):
        code = self.gen.switch_test_privilege(RV.RiscvPrivileges.MACHINE, RV.RiscvPrivileges.SUPER, jump_label="foo", pre_xret=PRE_XRET)
        self._assert_pre_xret_before(code, "mret", "csrw mepc, t0")

    def test_pre_xret_super_to_user_jump_register(self):
        code = self.gen.switch_test_privilege(RV.RiscvPrivileges.SUPER, RV.RiscvPrivileges.USER, jump_register="t1", pre_xret=PRE_XRET)
        self._assert_pre_xret_before(code, "sret", "csrw sepc, t1")

    def test_pre_xret_after_hstatus_for_vs(self):
        code = self.gen.switch_test_privilege(RV.RiscvPrivileges.SUPER, RV.RiscvPrivileges.SUPER, jump_register="t1", pre_xret=PRE_XRET, switch_to_vs=True)
        self._assert_pre_xret_before(code, "sret", "csrrs x0, hstatus, x1")

    def test_no_pre_xret_unchanged(self):
        code = self.gen.switch_test_privilege(RV.RiscvPrivileges.MACHINE, RV.RiscvPrivileges.USER, jump_label="foo")
        self.assertNotIn(PRE_XRET, code)
        self.assertTrue(code.startswith("# Switch from machine to user mode\n"))
        self.assertTrue(code.rstrip().endswith("mret"))


if __name__ == "__main__":
    unittest.main()
