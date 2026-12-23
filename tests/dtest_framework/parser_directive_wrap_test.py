# SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC
# SPDX-License-Identifier: Apache-2.0

"""Multi-line ``;#directive(...)`` folding (Parser._join_wrapped_directives).

Every ``parse_*`` matches its directive with a single-line regex, so a wrapped directive used to match
nothing and be dropped silently -- which is how six wrapped directives in one test never ran.
"""

import pathlib
import tempfile
import unittest

from riescue.dtest_framework.parser import Parser
from riescue.dtest_framework.pool import Pool


class DirectiveWrapTest(unittest.TestCase):
    def _addrs(self, text: str) -> dict:
        with tempfile.NamedTemporaryFile("w", suffix=".s", delete=False) as handle:
            handle.write(text)
            path = handle.name
        self.addCleanup(pathlib.Path(path).unlink)
        parser = Parser(filename=pathlib.Path(path), pool=Pool())
        parser.parse()
        return parser.pool.get_parsed_addrs()

    def test_wrapped_directive_is_parsed(self):
        addrs = self._addrs(";#random_addr(name=w,\n    type=physical,\n    size=0x2000\n)\n")
        self.assertEqual(list(addrs), ["w"])
        self.assertEqual(addrs["w"].size, 0x2000)

    def test_single_line_directive_unchanged(self):
        addrs = self._addrs(";#random_addr(name=s, type=physical, size=0x3000)\n")
        self.assertEqual(addrs["s"].size, 0x3000)

    def test_comment_inside_wrap_is_not_folded_in(self):
        addrs = self._addrs(";#random_addr(name=c,\n    # explain\n    size=0x2000\n)\n")
        self.assertEqual(addrs["c"].size, 0x2000)

    def test_prose_directive_with_stray_paren_is_left_alone(self):
        """;#test.summary text may carry an unbalanced '(' -- it must not swallow the next directive"""
        addrs = self._addrs(";#test.summary uses a 2MB page (largest that fits\n;#random_addr(name=p, type=physical)\n")
        self.assertEqual(list(addrs), ["p"])

    def test_unterminated_directive_does_not_swallow_the_file(self):
        addrs = self._addrs(';#random_addr(name=u,\n    type=physical\n.section .code, "ax"\n')
        self.assertEqual(list(addrs), [])


class InitMemoryZeroParseTest(unittest.TestCase):
    def test_zero_flag_is_recorded(self):
        with tempfile.NamedTemporaryFile("w", suffix=".s", delete=False) as handle:
            handle.write(";#init_memory.zero @shared\n    .zero 8\n;#init_memory @rodata\n    .dword 1\n")
            path = handle.name
        self.addCleanup(pathlib.Path(path).unlink)
        pool = Pool()
        Parser(filename=pathlib.Path(path), pool=pool).parse()
        self.assertEqual(pool.get_parsed_init_mem_addrs(), ["shared", "rodata"])
        self.assertTrue(pool.is_parsed_init_mem_zero("shared"))
        self.assertFalse(pool.is_parsed_init_mem_zero("rodata"))


class OrdinaryLineSkipTest(unittest.TestCase):
    def test_reloc_lines_do_not_hide_sections_or_directives(self):
        text = (
            "    .reloc 8, R_RISCV_64, foo\n"
            '.section .code, "ax"\n'
            "    .reloc 16, R_RISCV_64, bar\n"
            "    .section .data\n"
            ";#random_addr(name=h, type=physical)\n"
            "    ;#csr_rw(mstatus, read)\n"
        )
        with tempfile.NamedTemporaryFile("w", suffix=".s", delete=False) as handle:
            handle.write(text)
            path = handle.name
        self.addCleanup(pathlib.Path(path).unlink)
        pool = Pool()
        Parser(filename=pathlib.Path(path), pool=pool).parse()
        self.assertEqual(pool.get_parsed_sections(), ["code", "data"])
        self.assertEqual(list(pool.get_parsed_addrs()), ["h"])
        self.assertIn("mstatus", pool.get_parsed_csr_accesses())


class ParseControlDirectiveTest(unittest.TestCase):
    """``;#parse_off`` / ``;#parse_on`` bracket a span the parser must not interpret."""

    def _parse(self, text: str) -> Pool:
        with tempfile.NamedTemporaryFile("w", suffix=".s", delete=False) as handle:
            handle.write(text)
            path = handle.name
        self.addCleanup(pathlib.Path(path).unlink)
        pool = Pool()
        Parser(filename=pathlib.Path(path), pool=pool).parse()
        return pool

    def test_directives_inside_the_span_are_ignored(self):
        pool = self._parse(
            '.section .code, "ax"\n'
            ";#parse_off\n"
            "    .section .ignored\n"
            ";#random_addr(name=ignored, type=physical)\n"
            ";#parse_on\n"
            "    .section .data\n"
            ";#random_addr(name=kept, type=physical)\n"
        )
        self.assertEqual(pool.get_parsed_sections(), ["code", "data"])
        self.assertEqual(list(pool.get_parsed_addrs()), ["kept"])

    def test_wrapped_directive_inside_the_span_is_not_folded(self):
        pool = self._parse(";#parse_off\n;#random_addr(name=ignored,\n    type=physical)\n;#parse_on\n")
        self.assertEqual(list(pool.get_parsed_addrs()), [])

    def test_unmatched_parse_off_is_rejected(self):
        with self.assertRaisesRegex(ValueError, "no matching ;#parse_on"):
            self._parse(";#parse_off\n    nop\n")

    def test_parse_on_as_the_last_line_without_a_newline_closes_the_span(self):
        pool = self._parse(";#parse_off\n;#random_addr(name=ignored, type=physical)\n;#parse_on")
        self.assertEqual(list(pool.get_parsed_addrs()), [])

    def test_unmatched_parse_on_is_rejected(self):
        with self.assertRaisesRegex(ValueError, ";#parse_on without ;#parse_off"):
            self._parse(";#parse_on\n")


if __name__ == "__main__":
    unittest.main(verbosity=2)
