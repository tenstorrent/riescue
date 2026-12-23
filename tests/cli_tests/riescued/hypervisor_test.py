# SPDX-FileCopyrightText: © 2025 Tenstorrent AI ULC
# SPDX-License-Identifier: Apache-2.0
#
import unittest

from elftools.elf.elffile import ELFFile

import riescue.lib.enums as RV
from riescue import RiescueD
from tests.cli_tests.riescued.base_riescued import BaseRiescuedTest

_PPN_MASK = (1 << 44) - 1
# Bare-VS sections the guest reaches by literal address keep GPA == HPA.
_IDENTITY_SECTIONS = ("saplic_", "imsic_sfile_")


def _gstage_leaves(space) -> list[tuple[int, int]]:
    """(GPA, HPA) of every G-stage leaf, by descending the tree from its root."""
    tables = {view.addr: view for view in space.tables()}
    leaves = []

    def descend(addr: int, prefix: int):
        view = tables[addr]
        for entry in view.entries:
            gpa = prefix | (entry.index << (12 + 9 * entry.level))
            target = ((entry.value >> 10) & _PPN_MASK) << 12
            if entry.leaf:
                leaves.append((gpa, target))
            elif target in tables:
                descend(target, gpa)

    descend(space.root_addr, 0)
    return leaves


class HypervisorTests(BaseRiescuedTest):

    def test_virtualized_env(self):
        "Default test with Virtualized environment"
        self.testname = "dtest_framework/tests/test.s"
        cli_args = ["--run_iss", "--test_env", "virtualized"]
        self.run_riescued(testname=self.testname, cli_args=cli_args, iterations=self.iterations)

    def test_vs_basic(self):
        args = [
            "--run_iss",
            "--test_env",
            "virtualized",
        ]
        self.testname = "dtest_framework/tests/test_vs.s"
        self.run_riescued(testname=self.testname, cli_args=args, iterations=self.iterations)

    # def test_vs_gstage_super(self):
    # RVTOOLS-4732
    #     args = [
    #         "--run_iss",
    #         "--test_env",
    #         "virtualized",
    #         "--deleg_excp_to",
    #         "super",
    #     ]
    #     testname = "dtest_framework/tests/test_vs_gstage.s"
    #     self.run_riescued(testname=testname, cli_args=args, iterations=self.iterations)

    # def test_vs_gstage_super_no_svadu(self):
    # RVTOOLS-4732
    #     args = [
    #         "--run_iss",
    #         "--test_env",
    #         "virtualized",
    #         "--deleg_excp_to",
    #         "super",
    #         "--a_d_bit_randomization",
    #         "0",
    #     ]
    #     testname = "dtest_framework/tests/test_vs_gstage.s"
    #     self.run_riescued(testname=testname, cli_args=args, iterations=self.iterations)  # FIXME: Fails on seed 2, 3

    # def test_vs_gstage_super_with_svadu(self):
    # RVTOOLS-4732
    #     args = [
    #         "--run_iss",
    #         "--test_env",
    #         "virtualized",
    #         "--deleg_excp_to",
    #         "super",
    #         "--a_d_bit_randomization",
    #         "100",
    #     ]
    #     testname = "dtest_framework/tests/test_vs_gstage.s"
    #     self.run_riescued(testname=testname, cli_args=args, iterations=1)  # FIXME: Fails on seed 2, 3


class BareVsLayoutTests(BaseRiescuedTest):
    """Bare VS over a G-stage: section GPAs (VMAs) are not their HPAs (LMAs)."""

    CONFIGS = (("test.s", "super", "sv39"), ("test_vs.s", "user", "sv48"), ("test.s", "user", "sv57"))

    def check_layout(self, result: RiescueD):
        pool = result.pool
        alloc, translation = pool.allocation_result, pool.page_translation
        equates = self.get_all_equates(result)
        g_space = next(space for space in alloc.spaces() if space.is_gstage)
        identity_vmas = set()
        spans = []
        for spec, page, is_page in translation.sections:
            vma = alloc.address_of(page)[0] if is_page else alloc.address(page)
            spans.append((vma, vma + 0x1000, spec.name))
            if spec.name.startswith(_IDENTITY_SECTIONS):
                identity_vmas.add(vma)
            if spec.skip_linker:
                continue
            info = pool.get_section(spec.name)
            self.assertEqual(info.vma, vma, spec.name)
            if is_page:
                self.assertEqual(info.gpa, info.vma, spec.name)
                if not spec.name.startswith(_IDENTITY_SECTIONS):
                    self.assertNotEqual(info.vma, info.lma, f"{spec.name} GPA == HPA")
                if not spec.name.startswith("__"):
                    self.assertEqual(equates[f"{spec.name}_gpa"], info.vma, spec.name)
                    self.assertEqual(equates[f"{spec.name}_pa"], info.lma, spec.name)
            else:
                self.assertEqual(info.vma, info.lma, spec.name)
                self.assertIsNone(g_space.walk(info.vma)[1], f"untranslated {spec.name} has a G leaf")
        spans.sort()
        for (_lo, hi, a), (lo, _hi, b) in zip(spans, spans[1:]):
            self.assertLessEqual(hi, lo, f"section VMAs overlap: {a}, {b}")

        # Only sections are checked: a page_mapping's free VA and HPA draws may coincide.
        section_vmas = {lo for lo, _hi, _name in spans}
        for gpa, hpa in _gstage_leaves(g_space):
            if gpa == hpa and gpa in section_vmas:
                self.assertIn(gpa, identity_vmas, f"G leaf 0x{gpa:x} is identity")

        with open(result.generated_files.elf, "rb") as fh:
            tohost = ELFFile(fh).get_section_by_name(".symtab").get_symbol_by_name("tohost")[0]["st_value"]
        self.assertEqual(tohost, pool.get_section("io_htif").lma)

        runtime = pool.get_section("runtime").vma
        for name in ("runtime_s", "code"):
            self.assertLess(abs(pool.get_section(name).vma - runtime), 1 << 31, f"{name} out of PC-relative reach of runtime")

    def test_bare_vs_over_gstage_layout(self):
        for testname, priv, g_mode in self.CONFIGS:
            args = ["--test_env", "virtualized", "--test_priv_mode", priv, "--test_paging_mode", "disable", "--test_paging_g_mode", g_mode]
            for seed in range(self.iterations):
                with self.subTest(test=testname, priv=priv, g_mode=g_mode, seed=seed):
                    test_dir = self.test_dir / f"{testname[:-2]}_{priv}_{g_mode}_seed_{seed}"
                    command = ["--testname", f"dtest_framework/tests/{testname}"] + args + ["--seed", str(seed), "--run_dir", str(test_dir)]
                    self.check_layout(self.run_riescued_cli(command))


if __name__ == "__main__":
    unittest.main(verbosity=2)
