# SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

import re
import unittest

import riescue.lib.enums as RV
from riescue.dtest_framework.config import FeatMgr
from riescue.dtest_framework.pool import Pool
from riescue.dtest_framework.runtime import Runtime
from riescue.dtest_framework.runtime.syscalls import SysCalls
from riescue.lib.rand import RandNum

SV39 = RV.RiscvPagingModes.SV39
DISABLE = RV.RiscvPagingModes.DISABLE
VIRTUALIZED = RV.RiscvTestEnv.TEST_ENV_VIRTUALIZED
BARE_METAL = RV.RiscvTestEnv.TEST_ENV_BARE_METAL
GPA_TO_HPA = "syscalls__pte_walk_gpa_to_hpa"


def make_syscalls(env=VIRTUALIZED, paging_mode=SV39, paging_g_mode=SV39) -> SysCalls:
    featmgr = FeatMgr(env=env, paging_mode=paging_mode, paging_g_mode=paging_g_mode)
    runtime = Runtime(rng=RandNum(seed=1), pool=Pool(), featmgr=featmgr)
    syscalls = runtime._modules["syscalls"]
    assert isinstance(syscalls, SysCalls)
    return syscalls


def section(code: str, start: str, end: str | None = None) -> str:
    begin = code.index(start)
    return code[begin : code.index(end, begin) if end else len(code)]


class PteWalkTest(unittest.TestCase):
    """The G-stage root index is 11 bits (x4), every other level index is 9 bits."""

    def test_gstage_root_index_mask(self):
        for paging_mode in (SV39, DISABLE):
            for is_write in (False, True):
                code = make_syscalls(paging_mode=paging_mode)._generate_pte_walk(is_write=is_write)
                rw = "write" if is_write else "read"
                gstage = section(code, f"pte_walk_gstage_{rw}:", f"pte_walk_final_{rw}:")
                self.assertRegex(gstage, rf"andi t6, t6, 0x7ff\s+j \S*pte_walk_g?index_{rw}")
                self.assertEqual(re.findall(r"andi t6, t6, (0x[0-9a-f]+)", gstage), ["0x7ff", "0x1ff"] if paging_mode == SV39 else ["0x7ff"])
                loop = section(code, f"pte_walk_loop_{rw}:", f"pte_walk_gstage_{rw}:")
                self.assertEqual(re.findall(r"andi t6, t6, (0x[0-9a-f]+)", loop), ["0x1ff"])
                self.assertRegex(loop, rf"andi t6, t6, 0x1ff[^\n]*\n\s*\S*pte_walk_index_{rw}:")

    def test_gpa_to_hpa_root_index_mask(self):
        sub = make_syscalls().pte_walk_gpa_to_hpa()
        self.assertEqual(re.findall(r"andi t4, t4, (0x[0-9a-f]+)", sub), ["0x7ff", "0x1ff"])
        self.assertIn("csrr t1, hgatp", sub)
        self.assertIn("jr t6", sub)

    def test_gpa_to_hpa_svnapot_leaf(self):
        sub = make_syscalls().pte_walk_gpa_to_hpa()
        # A leaf with N set composes a 64K offset
        self.assertRegex(sub, r"beqz t5, \S+_ppn\s+bgez t4, \S+_ppn\s+addi t3, t3, 4")


class PteWalkVirtualizedTest(unittest.TestCase):
    """VS + G: walk from vsatp, translate every VS PTE GPA before it is accessed."""

    def setUp(self):
        self.syscalls = make_syscalls()

    def test_vs_root_is_vsatp(self):
        for is_write in (False, True):
            code = self.syscalls._generate_pte_walk(is_write=is_write)
            self.assertIn("csrr t1, vsatp", code)
            self.assertNotIn("csrr t1, satp", code)

    def test_translate_call_sites(self):
        for is_write in (False, True):
            rw = "write" if is_write else "read"
            code = self.syscalls._generate_pte_walk(is_write=is_write)
            vs_loop = section(code, f"pte_walk_loop_{rw}:", f"pte_walk_done_{rw}:")
            done = section(code, f"pte_walk_done_{rw}:", f"pte_walk_gstage_{rw}:")
            g_loop = section(code, f"pte_walk_gloop_{rw}:", f"pte_walk_final_{rw}:")
            # Intermediate VS PTE: translate, then load at the HPA
            self.assertRegex(vs_loop, rf"jal t6, {GPA_TO_HPA}[\s\S]*ld t6, 0\(t1\)")
            # Target VS PTE (g_level == -1): translate, then the final op
            self.assertRegex(done, rf"bne t3, t6, \S*pte_walk_gstage_{rw}\s+jal t6, {GPA_TO_HPA}")
            # G tables are at HPAs
            self.assertNotIn(GPA_TO_HPA, g_loop)
            self.assertIn(f"beq t5, t0, syscalls__pte_walk_final_{rw}", g_loop)
            self.assertEqual(code.count(f"jal t6, {GPA_TO_HPA}"), 2)

    def test_walk_state_spilled_to_slots(self):
        code = self.syscalls._generate_pte_walk(is_write=False)
        vs_loop = section(code, "pte_walk_loop_read:", "pte_walk_done_read:")
        for slot, reg in ((5, "t3"), (6, "t4"), (7, "t5")):
            self.assertRegex(vs_loop, rf"sd {reg}, \d+\(tp\)\s+# pte_access_flags\[{slot}\]")
            self.assertRegex(vs_loop, rf"ld {reg}, \d+\(tp\)\s+# pte_access_flags\[{slot}\]")
        sub = self.syscalls.pte_walk_gpa_to_hpa()
        self.assertRegex(sub, r"sd t1, \d+\(tp\)\s+# pte_access_flags\[4\]")
        self.assertNotIn("t0", sub)
        self.assertNotIn("t2", sub)

    def test_subroutine_emitted_once(self):
        code = self.syscalls.generate()
        self.assertEqual(code.count(f"{GPA_TO_HPA}:"), 1)

    def test_pte_access_flags_slots(self):
        self.assertEqual(self.syscalls.variable_manager.get_variable("pte_access_flags").element_count, 8)


class PteWalkNoTranslateTest(unittest.TestCase):
    """Configurations where every walked PTE is already at an HPA."""

    def assert_no_translate(self, syscalls: SysCalls):
        self.assertNotIn(GPA_TO_HPA, syscalls.generate())
        self.assertNotIn("pte_walk_gloop", syscalls._generate_pte_walk(is_write=True))

    def test_not_virtualized(self):
        syscalls = make_syscalls(env=BARE_METAL, paging_g_mode=DISABLE)
        code = syscalls._generate_pte_walk(is_write=False)
        self.assertIn("csrr t1, satp", code)
        self.assertNotIn("vsatp", code)
        self.assertNotIn("hgatp", code.split("pte_walk_gstage_read:")[0])
        self.assert_no_translate(syscalls)

    def test_bare_vs(self):
        syscalls = make_syscalls(paging_mode=DISABLE)
        code = syscalls._generate_pte_walk(is_write=False)
        self.assertNotIn("satp", code.replace("hgatp", ""))
        self.assertRegex(code, r"beq t3, t6, \S*pte_walk_fail_read\s+# bare VS")
        self.assert_no_translate(syscalls)

    def test_virtualized_bare_g(self):
        syscalls = make_syscalls(paging_g_mode=DISABLE)
        self.assertIn("csrr t1, vsatp", syscalls._generate_pte_walk(is_write=False))
        self.assert_no_translate(syscalls)


class HartContextTest(unittest.TestCase):
    """os_get_hart_context returns the pointer the caller can dereference: the PA only when it is untranslated."""

    def source(self, **kwargs) -> str:
        code = make_syscalls(**kwargs).os_get_hart_context()
        return "sscratch" if "csrr a0, sscratch" in code else "tp" if "mv a0, tp" in code else "?"

    def test_paged(self):
        self.assertEqual(self.source(), "sscratch")

    def test_bare_metal_bare(self):
        self.assertEqual(self.source(env=BARE_METAL, paging_mode=DISABLE, paging_g_mode=DISABLE), "tp")

    def test_bare_vs(self):
        self.assertEqual(self.source(paging_mode=DISABLE), "sscratch")

    def test_bare_vs_bare_g(self):
        self.assertEqual(self.source(paging_mode=DISABLE, paging_g_mode=DISABLE), "tp")


if __name__ == "__main__":
    unittest.main()


class PteReadSaveRestoreGprsTest(unittest.TestCase):
    """With save_restore_gprs the trap exit restores t2 from gpr_save_area, so a PTE read must land in its x7 slot."""

    def _final(self, save_restore_gprs: bool, is_write: bool) -> str:
        syscalls = make_syscalls(env=BARE_METAL, paging_g_mode=DISABLE)
        syscalls.featmgr.save_restore_gprs = save_restore_gprs
        rw = "write" if is_write else "read"
        return section(syscalls._generate_pte_walk(is_write=is_write), f"pte_walk_final_{rw}:", "os_fn_f0001004")

    def test_read_stores_t2_slot(self):
        final = self._final(save_restore_gprs=True, is_write=False)
        self.assertRegex(final, r"ld t2, 0\(t1\)[\s\S]*sd t2, \d+\(tp\)\s+# gpr_save_area\[7\]")

    def test_read_without_save_restore_untouched(self):
        self.assertNotIn("sd t2", self._final(save_restore_gprs=False, is_write=False))

    def test_write_untouched(self):
        self.assertNotIn("gpr_save_area[7]", self._final(save_restore_gprs=True, is_write=True))
