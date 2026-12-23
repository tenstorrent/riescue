# SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC
# SPDX-License-Identifier: Apache-2.0

import unittest
from unittest.mock import MagicMock

from riescue.dtest_framework.config import FeatMgr
from riescue.dtest_framework.generator.assembly_writer import AssemblyWriter
import riescue.lib.enums as RV
from riescue.lib.enums import HookPoint
from riescue.riemap.request import Page, Space
from riescue.riemap.result import PageMeta


class HookPointEnumTest(unittest.TestCase):
    """The two new discrete-test hook points exist with the expected values."""

    def test_discrete_test_hookpoint_values(self):
        self.assertEqual(HookPoint.PRE_DISCRETE_TEST.value, "pre_discrete_test")
        self.assertEqual(HookPoint.POST_DISCRETE_TEST.value, "post_discrete_test")

    def test_call_hook_returns_registered_code(self):
        fm = FeatMgr()
        fm.register_hook(HookPoint.PRE_DISCRETE_TEST, lambda _: "# pre")
        fm.register_hook(HookPoint.POST_DISCRETE_TEST, lambda _: "# post")
        self.assertEqual(fm.call_hook(HookPoint.PRE_DISCRETE_TEST), "# pre")
        self.assertEqual(fm.call_hook(HookPoint.POST_DISCRETE_TEST), "# post")

    def test_call_hook_joins_multiple_hooks_with_newline(self):
        fm = FeatMgr()
        fm.register_hook(HookPoint.PRE_DISCRETE_TEST, lambda _: "# a")
        fm.register_hook(HookPoint.PRE_DISCRETE_TEST, lambda _: "# b")
        self.assertEqual(fm.call_hook(HookPoint.PRE_DISCRETE_TEST), "# a\n# b")

    def test_call_hook_unregistered_returns_empty(self):
        self.assertEqual(FeatMgr().call_hook(HookPoint.PRE_DISCRETE_TEST), "")


class ResolvePteLevelsTest(unittest.TestCase):
    def test_symbolic_level_uses_pages_own_map_mode(self):
        writer = AssemblyWriter.__new__(AssemblyWriter)
        writer.featmgr = FeatMgr()
        writer.featmgr.paging_mode = RV.RiscvPagingModes.SV39
        page = Page(
            space=Space(paging_mode=RV.RiscvPagingModes.SV48),
            pagesize=RV.RiscvPageSizes.S512GB,
        )
        writer._get_page_for_addr_name = lambda _name: page  # type: ignore[method-assign]
        writer.pool = MagicMock()
        writer.pool.allocation_result.page_meta.return_value = PageMeta(pagesize=page.pagesize)

        level, g_level = writer._resolve_pte_levels("mixed", "leaf", None)

        self.assertEqual(level, 0)
        self.assertIsNone(g_level)


class WeaveDiscreteTestHooksTest(unittest.TestCase):
    """
    Tests for the pure text weaver ``AssemblyWriter._weave_discrete_test_hooks``.

    Structure mirrors a real test section: a ``test_setup`` block, two discrete tests
    (the first with two ``;#test_passed()`` pass paths), and a ``test_cleanup`` block,
    followed by a data section. Both ``test_setup`` and ``test_cleanup`` contain their own
    ``;#test_passed()`` which must NOT be wrapped.
    """

    PRE = "# PRE_HOOK"
    POST = "# POST_HOOK"

    def _section(self):
        return [
            '.section .code, "ax"',
            "test_setup:",
            "    li x1, 0",
            "    ;#test_passed()",  # setup pass -- must NOT get POST
            ";#discrete_test(test=test01)",
            "test01:",  # PRE goes right after this label
            "    nop",
            "    ;#test_passed()",  # POST goes right before this
            "    li t0, 1",
            "    ;#test_passed()  # second pass path",  # POST goes right before this too
            ";#discrete_test(test=test02)",
            "test02:",  # PRE goes right after this label
            "    addi x0, x0, 0",
            "    ;#test_passed()",  # POST goes right before this
            "test_cleanup:",  # region ends here
            "    li x1, 2",
            "    ;#test_passed()",  # cleanup pass -- must NOT get POST
            ".section .data",
            "my_data:",
            "    .dword 0x1",
        ]

    def _weave(self, section=None, pre=None, post=None):
        return AssemblyWriter._weave_discrete_test_hooks(
            self._section() if section is None else section,
            self.PRE if pre is None else pre,
            self.POST if post is None else post,
        )

    def test_pre_inserted_immediately_after_each_label(self):
        result = self._weave()
        self.assertEqual(result.count(self.PRE + "\n"), 2, "one PRE per discrete test")
        for label in ("test01:", "test02:"):
            idx = result.index(label)
            self.assertEqual(result[idx + 1], self.PRE + "\n", f"PRE must be right after {label}")

    def test_post_inserted_immediately_before_every_test_passed(self):
        result = self._weave()
        self.assertEqual(result.count(self.POST + "\n"), 3, "one POST per pass path in a discrete test")
        for i, line in enumerate(result):
            if line == self.POST + "\n":
                self.assertTrue(
                    result[i + 1].strip().startswith(";#test_passed"),
                    "POST must be immediately before a ;#test_passed() line",
                )

    def test_setup_and_cleanup_are_not_wrapped(self):
        result = self._weave()
        # All five original ;#test_passed() lines survive (setup x1, test01 x2, test02 x1, cleanup x1);
        # only the three inside discrete tests get POST.
        passed_idxs = [i for i, l in enumerate(result) if l.strip().startswith(";#test_passed")]
        self.assertEqual(len(passed_idxs), 5)
        preceded_by_post = sum(1 for i in passed_idxs if result[i - 1] == self.POST + "\n")
        self.assertEqual(preceded_by_post, 3, "setup/cleanup ;#test_passed() must not get POST")
        # No PRE bleeds into setup/cleanup (which have no ;#discrete_test directive).
        self.assertEqual(result.count(self.PRE + "\n"), 2)

    def test_debug_block_is_not_wrapped(self):
        section = [
            ";#debug_block(name=body)",
            "    nop",
            ";#dret",
        ]
        result = self._weave(section=section)
        self.assertEqual(result, section, ";#debug_block must be left untouched")

    def test_only_pre_registered(self):
        result = self._weave(post="")
        self.assertEqual(result.count(self.PRE + "\n"), 2)
        self.assertNotIn(self.POST + "\n", result)

    def test_only_post_registered(self):
        result = self._weave(pre="")
        self.assertEqual(result.count(self.POST + "\n"), 3)
        self.assertNotIn(self.PRE + "\n", result)


class WrapDiscreteTestsMethodTest(unittest.TestCase):
    """
    Tests for the instance method ``AssemblyWriter._wrap_discrete_tests`` -- verifies the
    enum -> ``call_hook`` -> weaver path end to end. ``AssemblyWriter.__new__`` is used to build a
    bare instance (only ``featmgr`` is needed), avoiding a full Pool/Runtime construction.
    """

    def _writer(self):
        writer = AssemblyWriter.__new__(AssemblyWriter)
        writer.featmgr = FeatMgr()
        return writer

    def _section(self):
        return [
            '.section .code, "ax"',
            ";#discrete_test(test=test01)",
            "test01:",
            "    nop",
            "    ;#test_passed()",
            "test_cleanup:",
            "    ;#test_passed()",
        ]

    def test_noop_returns_input_unchanged_when_no_hooks(self):
        writer = self._writer()
        section = self._section()
        result = writer._wrap_discrete_tests(section)
        self.assertIs(result, section, "no hooks registered -> return the input list untouched")

    def test_uses_registered_hooks(self):
        writer = self._writer()
        writer.featmgr.register_hook(HookPoint.PRE_DISCRETE_TEST, lambda _: "# pre")
        writer.featmgr.register_hook(HookPoint.POST_DISCRETE_TEST, lambda _: "# post")
        result = writer._wrap_discrete_tests(self._section())

        # PRE right after the test01 label
        idx = result.index("test01:")
        self.assertEqual(result[idx + 1], "# pre\n")
        # Exactly one PRE and one POST (the cleanup ;#test_passed() is excluded)
        self.assertEqual(result.count("# pre\n"), 1)
        self.assertEqual(result.count("# post\n"), 1)
        # POST is right before the discrete test's ;#test_passed(), not the cleanup one
        post_idx = result.index("# post\n")
        self.assertTrue(result[post_idx + 1].strip().startswith(";#test_passed"))
        # The cleanup pass is not preceded by POST
        cleanup_idx = result.index("test_cleanup:")
        self.assertNotIn("# post\n", result[cleanup_idx:])


class ExtensionControlDirectiveTest(unittest.TestCase):
    def _writer(self, controls=None, wysiwyg=False, priv_mode=None):
        writer = AssemblyWriter.__new__(AssemblyWriter)
        writer.featmgr = FeatMgr()
        writer.featmgr.wysiwyg = wysiwyg
        if priv_mode is not None:
            writer.featmgr.priv_mode = priv_mode
        if controls is not None:
            writer.featmgr.extension_controls = controls
        return writer

    def test_supervisor_expands_to_syscall(self):
        writer = self._writer(
            {"zacas": {"enable": "ENABLE_ZACAS", "disable": "DISABLE_ZACAS"}},
            priv_mode=RV.RiscvPrivileges.SUPER,
        )
        enable = writer._expand_extension_control(";#enable_ext(zacas)")
        disable = writer._expand_extension_control(";#disable_ext(zacas)")
        self.assertIn("li t2, 0", enable)
        self.assertIn("li x31, 0xf0001009", enable)
        self.assertIn("ecall", enable)
        self.assertIn("li t2, 1", disable)

    def test_unknown_extension_expands_to_nothing(self):
        writer = self._writer({"zacas": {"enable": "ENABLE_ZACAS", "disable": "DISABLE_ZACAS"}})
        self.assertEqual(writer._expand_extension_control(";#enable_ext(zvbb)"), "")
        self.assertEqual(writer._expand_extension_control(";#disable_ext(unknown)"), "")

    def test_normalizes_ext_prefix_and_case(self):
        writer = self._writer(
            {"zacas": {"enable": "ENABLE_ZACAS", "disable": "DISABLE_ZACAS"}},
            priv_mode=RV.RiscvPrivileges.USER,
        )
        self.assertIn("0xf0001009", writer._expand_extension_control(";#enable_ext(ext_Zacas)"))

    def test_does_not_match_enable_ext_intr_id(self):
        writer = self._writer({"zacas": {"enable": "ENABLE_ZACAS", "disable": "DISABLE_ZACAS"}})
        self.assertEqual(writer._expand_extension_control(";#enable_ext_intr_id(intr=1)"), "")

    def test_machine_priv_inlines_snippet(self):
        writer = self._writer({"zacas": {"enable": "ENABLE_ZACAS", "disable": "DISABLE_ZACAS"}})
        self.assertEqual(writer.featmgr.priv_mode, RV.RiscvPrivileges.MACHINE)
        self.assertEqual(writer._expand_extension_control(";#enable_ext(zacas)"), "ENABLE_ZACAS\n")
        self.assertEqual(writer._expand_extension_control(";#disable_ext(zacas)"), "DISABLE_ZACAS\n")

    def test_wysiwyg_inlines_snippet(self):
        writer = self._writer({"zacas": {"enable": "ENABLE_ZACAS", "disable": "DISABLE_ZACAS"}}, wysiwyg=True)
        self.assertEqual(writer._expand_extension_control(";#enable_ext(zacas)"), "ENABLE_ZACAS\n")
        self.assertNotIn("ecall", writer._expand_extension_control(";#disable_ext(zacas)"))


class ExtensionControlSyscallTest(unittest.TestCase):
    def test_handler_embeds_snippets_and_returns_to_test(self):
        from riescue.dtest_framework.runtime.syscalls import SysCalls

        sc = SysCalls.__new__(SysCalls)
        sc.featmgr = FeatMgr()
        sc.featmgr.extension_controls = {"zacas": {"enable": "ENABLE_ZACAS", "disable": "DISABLE_ZACAS"}}
        sc.label_prefix = "syscalls__"
        sc.xepc = "mepc"
        sc.os_save_ecall_fn_epc = MagicMock()
        sc.os_save_ecall_fn_epc.store.return_value = "store_epc"
        code = sc.os_fn_f0001009()
        self.assertIn("ENABLE_ZACAS", code)
        self.assertIn("DISABLE_ZACAS", code)
        self.assertIn("os_fn_f0001004", code)
        self.assertIn("syscalls__ext_ctrl_0:", code)
        self.assertIn("syscalls__ext_ctrl_1:", code)


class InitMemoryZeroTest(unittest.TestCase):
    def test_zero_variant_emits_nobits_and_noload(self):
        from pathlib import Path
        from tempfile import TemporaryDirectory

        from riescue.dtest_framework.parser import ParsedRandomAddress
        from riescue.dtest_framework.page_maps import declare_page_maps
        from riescue.dtest_framework.pool import Pool, SectionInfo

        writer = AssemblyWriter.__new__(AssemblyWriter)
        writer.featmgr = FeatMgr()
        writer.pool = Pool()
        for page_map in declare_page_maps(writer.featmgr, {}, ()):
            writer.pool.add_page_map(page_map)
        writer.pool.add_parsed_init_mem_addr("shared", zero=True)
        writer.pool.add_parsed_init_mem_addr("rodata", zero=False)
        writer.pool.resolve_canonical_lin_name = lambda name, _map: name  # type: ignore[method-assign]
        writer.pool.parsed_page_mapping_exists = lambda *_args: False  # type: ignore[method-assign]
        writer.pool.prefix_hex_lin_name = writer.prefix_hex_lin_name  # type: ignore[attr-defined]
        writer.pool.get_parsed_page_mapping = MagicMock()
        writer.pool.add_parsed_addr(ParsedRandomAddress(name="shared", type=RV.AddressType.LINEAR, size=0x3000))
        text = "\n".join(
            [
                ";#init_memory.zero @shared",
                ";#init_memory @rodata",
                "    .dword 1",
            ]
        )
        out = "\n".join(writer.find_and_replace_assembly(text))
        self.assertIn('.section .shared, "aw", @nobits\n    .org 0x3000\n', out)
        self.assertIn('.section .rodata, "aw"', out)
        self.assertNotIn('.section .rodata, "aw", @nobits', out)

        writer.pool.sections = {
            "shared": SectionInfo(vma=0x1000, lma=0x2000, bss=True),
            "rodata": SectionInfo(vma=0x2000, lma=0x3000, bss=False),
            "code": SectionInfo(vma=0x0, lma=0x0, bss=False),
        }
        writer.code_offset = 0
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "t.ld"
            writer.create_linker_script(path)
            script = path.read_text()
        self.assertIn(".shared (NOLOAD) :", script)
        # No ". = size" in the stanza: ld.lld reads it as absolute, not section-relative.
        self.assertIn("{ *(.shared) }", script)
        self.assertIn("{ *(.rodata) }", script)
        self.assertNotIn(".rodata (NOLOAD) :", script)
        self.assertIn(".rodata :", script)
        # BSS and PROGBITS must not share a PT_LOAD even if they are 4 KiB apart.
        self.assertIn(":seg0", script)
        self.assertIn(":seg1", script)
        self.assertIn(":seg2", script)

    def test_zero_section_without_random_addr_is_rejected(self):
        from riescue.dtest_framework.pool import Pool

        with self.assertRaisesRegex(ValueError, "needs a ;#random_addr"):
            Pool().init_mem_zero_size("shared")


class PageMapRootCsrEquatesTest(unittest.TestCase):
    def _equates(self, env, paging_g=RV.RiscvPagingModes.SV48, paging=RV.RiscvPagingModes.SV39):
        from riescue.dtest_framework.page_maps import declare_page_maps
        from riescue.dtest_framework.parser import ParsedPageMap
        from riescue.dtest_framework.pool import Pool

        writer = AssemblyWriter.__new__(AssemblyWriter)
        writer.featmgr = FeatMgr()
        writer.featmgr.env = env
        writer.featmgr.paging_mode = paging
        writer.featmgr.paging_g_mode = paging_g
        writer.pool = Pool()
        parsed = {"g1": ParsedPageMap(name="g1", stage="g"), "vs1": ParsedPageMap(name="vs1", gstage="g1")}
        if env != RV.RiscvTestEnv.TEST_ENV_VIRTUALIZED:
            parsed = {"vs1": ParsedPageMap(name="vs1")}
        for i, page_map in enumerate(declare_page_maps(writer.featmgr, parsed, ())):
            page_map.sptbr = 0x8000_0000 + i * 0x1000
            writer.pool.add_page_map(page_map)
        return "\n".join(writer._generate_page_map_satp_equates())

    def test_virtualized(self):
        out = self._equates(RV.RiscvTestEnv.TEST_ENV_VIRTUALIZED)
        self.assertNotIn("map_os_satp", out)
        self.assertRegex(out, r"\.equ map_os_vsatp\s+, 0x8000000000080000")
        self.assertRegex(out, r"\.equ map_hyp_hgatp\s+, 0x9000000000080001")
        self.assertRegex(out, r"\.equ g1_hgatp\s+, 0x9000000000080002")
        self.assertRegex(out, r"\.equ vs1_vsatp\s+, 0x8000000000080003")
        self.assertRegex(out, r"\.equ map_os_hgatp\s+, 0x9000000000080001")
        self.assertRegex(out, r"\.equ vs1_hgatp\s+, 0x9000000000080002")
        self.assertRegex(out, r"\.equ map_hs_satp\s+, 0x8000000000080004")
        self.assertNotIn("map_hyp_satp", out)
        self.assertNotIn("map_hs_vsatp", out)

    def test_virtualized_bare_gstage_hgatp_is_bare(self):
        out = self._equates(RV.RiscvTestEnv.TEST_ENV_VIRTUALIZED, paging_g=RV.RiscvPagingModes.DISABLE)
        self.assertRegex(out, r"\.equ map_os_hgatp\s+, 0x0000000000000000")

    def test_virtualized_bare_vs_still_has_hgatp(self):
        out = self._equates(RV.RiscvTestEnv.TEST_ENV_VIRTUALIZED, paging=RV.RiscvPagingModes.DISABLE)
        self.assertRegex(out, r"\.equ map_os_vsatp\s+, 0x0000000000000000")
        self.assertRegex(out, r"\.equ map_os_hgatp\s+, 0x9000000000080001")
        self.assertRegex(out, r"\.equ vs1_vsatp\s+, 0x0000000000000000")
        self.assertRegex(out, r"\.equ vs1_hgatp\s+, 0x9000000000080002")

    def test_bare_metal(self):
        out = self._equates(RV.RiscvTestEnv.TEST_ENV_BARE_METAL, paging_g=RV.RiscvPagingModes.DISABLE)
        self.assertIn("map_os_satp", out)
        self.assertNotIn("map_hs", out)
        self.assertNotIn("_vsatp", out)
        self.assertNotIn("_hgatp", out)


class SectionAddressEquatesTest(unittest.TestCase):
    def test_gpa_only_for_sections_that_carry_one(self):
        from riescue.dtest_framework.pool import Pool, SectionInfo

        writer = AssemblyWriter.__new__(AssemblyWriter)
        writer.pool = Pool()
        writer.pool.sections = {
            "code": SectionInfo(vma=0x1000, lma=0x8000_1000, gpa=0x7000_1000),
            "runtime": SectionInfo(vma=0x8000_0000, lma=0x8000_0000),
            "__pagetable_map_os_0": SectionInfo(vma=0x9000_0000, lma=0x9000_0000, gpa=0x9000_0000),
        }
        out = "\n".join(writer._generate_section_address_equates())
        self.assertRegex(out, r"\.equ code_pa\s+, 0x0000000080001000")
        self.assertRegex(out, r"\.equ code_gpa\s+, 0x0000000070001000")
        self.assertRegex(out, r"\.equ runtime_pa\s+, 0x0000000080000000")
        self.assertNotIn("runtime_gpa", out)
        self.assertNotIn("__pagetable", out)


class FindAndReplaceOrdinaryLineSkipTest(unittest.TestCase):
    def test_reloc_lines_pass_through_and_directives_still_expand(self):
        from riescue.dtest_framework.pool import Pool

        writer = AssemblyWriter.__new__(AssemblyWriter)
        writer.featmgr = FeatMgr()
        writer.pool = Pool()
        writer.runtime = MagicMock()
        writer.runtime.test_passed.return_value = ["li x0, 0"]
        writer.runtime.test_failed.return_value = ["li x0, 1"]
        text = "\n".join(
            [
                "    .reloc 8, R_RISCV_64, foo",
                '.section .code, "ax"',
                "    nop",
                "    ;#test_passed()",
                "    .reloc 16, R_RISCV_64, bar",
            ]
        )
        out = writer.find_and_replace_assembly(text)
        joined = "\n".join(out)
        self.assertIn("    .reloc 8, R_RISCV_64, foo", out)
        self.assertIn("    .reloc 16, R_RISCV_64, bar", out)
        self.assertIn('.section .code, "ax"', out)
        self.assertIn("li x0, 0", joined)


class CsrRwDirectFallbackTest(unittest.TestCase):
    """``;#csr_rw`` on a CSR the csr_manager does not model (e.g. a custom CSR)
    falls back to a direct ``csr<op> <csr>, t2``. In M-mode nothing else loads t2, so the fallback has to load
    the integer ``value=`` itself; otherwise the CSR gets whatever t2 held."""

    def _writer(self):
        writer = AssemblyWriter.__new__(AssemblyWriter)
        writer.featmgr = FeatMgr()
        writer.pool = MagicMock()
        writer.pool.get_parsed_csr_access.return_value = MagicMock(priv_mode="machine", hypervisor=False, csr_id=0xBD0)
        csr_manager = MagicMock()
        csr_manager.lookup_csr_by_address.return_value = None  # not modeled
        writer.runtime = MagicMock()
        writer.runtime.modules.get.return_value = MagicMock(csr_manager=csr_manager)
        return writer

    def test_write_loads_the_value_before_the_csr_write(self):
        out = self._writer()._expand_csr_rw(";#csr_rw(0xbd0, write, value=0x400000000, force_machine=true)")
        self.assertIn("li t2, 17179869184", out)
        self.assertIn("csrw 0xbd0, t2", out)
        self.assertLess(out.index("li t2, 17179869184"), out.index("csrw 0xbd0, t2"))

    def test_set_and_clear_load_the_value(self):
        writer = self._writer()
        self.assertIn("li t2, 3", writer._expand_csr_rw(";#csr_rw(0xbd0, set, value=0x3)"))
        self.assertIn("li t2, 4", writer._expand_csr_rw(";#csr_rw(0xbd0, clear, value=0x4)"))

    def test_write_without_value_keeps_t2(self):
        out = self._writer()._expand_csr_rw(";#csr_rw(0xbd0, write)")
        self.assertNotIn("li t2", out)
        self.assertIn("csrw 0xbd0, t2", out)


class SplitRasmSectionsTest(unittest.TestCase):
    def test_splits_at_first_code_section_without_scanning_the_rest(self):
        from pathlib import Path
        from tempfile import NamedTemporaryFile

        writer = AssemblyWriter.__new__(AssemblyWriter)
        with NamedTemporaryFile("w", suffix=".rasm", delete=False) as handle:
            handle.write(';#test.author name=x\n.section .code, "ax"\n    nop\n.section .code_super_0, "ax"\n')
            path = Path(handle.name)
        self.addCleanup(path.unlink)
        header, test = writer.split_rasm_sections(path)
        self.assertTrue(header[0].startswith(";#test.author"))
        self.assertTrue(test[0].startswith(".section .code,"))

    def test_repeated_code_sections_split_at_the_first_one(self):
        from pathlib import Path
        from tempfile import NamedTemporaryFile

        writer = AssemblyWriter.__new__(AssemblyWriter)
        with NamedTemporaryFile("w", suffix=".rasm", delete=False) as handle:
            handle.write('.section .a\n.section .code, "ax"\n.section .b\n.section .code, "ax"\n')
            path = Path(handle.name)
        self.addCleanup(path.unlink)
        header, test = writer.split_rasm_sections(path)
        self.assertEqual([line.strip() for line in header], [".section .a"])
        self.assertEqual(len(test), 3)

    def test_code_super_0_before_code_wins(self):
        from pathlib import Path
        from tempfile import NamedTemporaryFile

        writer = AssemblyWriter.__new__(AssemblyWriter)
        with NamedTemporaryFile("w", suffix=".rasm", delete=False) as handle:
            handle.write('.section .code_super_0, "ax"\n    nop\n.section .code, "ax"\n')
            path = Path(handle.name)
        self.addCleanup(path.unlink)
        header, test = writer.split_rasm_sections(path)
        self.assertEqual(header, [])
        self.assertTrue(test[0].startswith(".section .code_super_0"))

    def test_code_user_0_before_code_wins(self):
        from pathlib import Path
        from tempfile import NamedTemporaryFile

        writer = AssemblyWriter.__new__(AssemblyWriter)
        with NamedTemporaryFile("w", suffix=".rasm", delete=False) as handle:
            handle.write(';#test.author name=x\n.section .code_user_0, "ax"\n    nop\n.section .code, "ax"\n')
            path = Path(handle.name)
        self.addCleanup(path.unlink)
        header, test = writer.split_rasm_sections(path)
        self.assertEqual(len(header), 1)
        self.assertTrue(test[0].startswith(".section .code_user_0"))


class FindAndReplaceParseControlTest(unittest.TestCase):
    """``;#parse_off`` spans reach the output verbatim, with no rewriting attempted."""

    def _writer(self):
        from riescue.dtest_framework.pool import Pool

        writer = AssemblyWriter.__new__(AssemblyWriter)
        writer.featmgr = FeatMgr()
        writer.pool = Pool()
        runtime = MagicMock()
        writer.runtime = runtime
        return writer, runtime

    def test_span_is_copied_through_untouched(self):
        writer, runtime = self._writer()
        text = "\n".join(
            [
                ";#parse_off",
                "    ;#test_passed()",
                "    .zero 80",
                ";#parse_on",
            ]
        )
        self.assertEqual(writer.find_and_replace_assembly(text), text.splitlines())
        runtime.test_passed.assert_not_called()

    def test_directives_outside_the_span_still_expand(self):
        writer, runtime = self._writer()
        runtime.test_passed.return_value = ["li x0, 0"]
        text = "\n".join([";#parse_off", "    .zero 80", ";#parse_on", "    ;#test_passed()"])
        joined = "\n".join(writer.find_and_replace_assembly(text))
        self.assertIn("    .zero 80", joined)
        self.assertIn("li x0, 0", joined)

    def test_unmatched_parse_control_is_rejected(self):
        writer, runtime = self._writer()
        with self.assertRaisesRegex(ValueError, "no matching ;#parse_on"):
            writer.find_and_replace_assembly(";#parse_off\n    nop")
        with self.assertRaisesRegex(ValueError, ";#parse_on without ;#parse_off"):
            writer.find_and_replace_assembly(";#parse_on")


if __name__ == "__main__":
    unittest.main()
