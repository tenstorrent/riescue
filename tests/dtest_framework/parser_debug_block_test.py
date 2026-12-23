# SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC
# SPDX-License-Identifier: Apache-2.0
"""The ;#debug_block() directive: body collection and its errors."""
import pathlib
import tempfile
import unittest

from riescue.dtest_framework.parser import Parser
from riescue.dtest_framework.pool import Pool


class DebugBlockDirectiveTest(unittest.TestCase):
    def _parse(self, text: str) -> Pool:
        with tempfile.NamedTemporaryFile("w", suffix=".s", delete=False) as handle:
            handle.write(text)
            path = handle.name
        self.addCleanup(pathlib.Path(path).unlink)
        parser = Parser(filename=pathlib.Path(path), pool=Pool())
        parser.parse()
        return parser.pool

    def test_body_keeps_rom_directives_and_stops_at_section(self):
        pool = self._parse(';#debug_block(name=blk)\n    nop\n    ;#test_failed()\n;#dret\n.section .code, "ax"\n    nop\n')
        blocks = pool.get_parsed_debug_blocks()
        self.assertEqual(len(blocks), 1)
        self.assertEqual(blocks[0].name, "blk")
        self.assertEqual(blocks[0].body_lines, ["    nop", "    ;#test_failed()", ";#dret"])

    def test_body_stops_at_next_block_and_flushes_at_eof(self):
        pool = self._parse(";#debug_block()\n    nop\n;#debug_block(name=second)\n    addi x0, x0, 0\n")
        blocks = pool.get_parsed_debug_blocks()
        self.assertEqual([b.name for b in blocks], ["debug_block_0", "second"])
        self.assertEqual(blocks[0].body_lines, ["    nop"])
        self.assertEqual(blocks[1].body_lines, ["    addi x0, x0, 0"])

    def test_bare_directive_without_parentheses(self):
        blocks = self._parse(";#debug_block\n    nop\n;#dret\n").get_parsed_debug_blocks()
        self.assertEqual(len(blocks), 1)
        self.assertEqual(blocks[0].body_lines, ["    nop", ";#dret"])

    def test_foreign_directive_inside_block_is_an_error(self):
        with self.assertRaises(ValueError):
            self._parse(";#debug_block(name=blk)\n    nop\n;#random_data(name=d, type=bits32, and_mask=0xffffffff)\n")

    def test_legacy_spelling_is_gone(self):
        self.assertEqual(self._parse(";#discrete_debug_test()\n    nop\n").get_parsed_debug_blocks(), [])

    def test_body_keeps_the_arm_directives(self):
        blocks = self._parse(";#debug_block(name=blk)\n    ;#debug_arm(type=icount, count=5)\n    ;#debug_disarm(type=icount)\n    ;#debug_skip_dpc(size=4)\n;#dret\n").get_parsed_debug_blocks()
        self.assertEqual(blocks[0].body_lines, ["    ;#debug_arm(type=icount, count=5)", "    ;#debug_disarm(type=icount)", "    ;#debug_skip_dpc(size=4)", ";#dret"])

    def test_expect_cause_by_name_or_number(self):
        blocks = self._parse(";#debug_block(name=a, expect_cause=haltreq)\n    nop\n;#debug_block(name=b, expect_cause=2)\n    nop\n;#debug_block(name=c)\n    nop\n").get_parsed_debug_blocks()
        self.assertEqual([b.expect_cause for b in blocks], [3, 2, None])
        with self.assertRaises(ValueError):
            self._parse(";#debug_block(expect_cause=sometimes)\n    nop\n")

    def test_numeric_expect_cause_is_range_checked(self):
        for cause in ("0", "6", "9"):
            with self.assertRaisesRegex(ValueError, "not a dcsr.cause"):
                self._parse(f";#debug_block(expect_cause={cause})\n    nop\n")

    def test_expect_prv_dpc_and_trigger(self):
        text = ";#debug_block(name=a, expect_prv=vs, expect_dpc=halt_point+4, expect_trigger=8)\n    nop\n;#debug_block(name=b, expect_prv=M)\n    nop\n;#debug_block(name=c)\n    nop\n"
        blocks = self._parse(text).get_parsed_debug_blocks()
        self.assertEqual([b.expect_prv for b in blocks], [0x21, 0x3, None])
        self.assertEqual([b.expect_dpc for b in blocks], ["halt_point+4", None, None])
        self.assertEqual([b.expect_trigger for b in blocks], [8, None, None])
        for bad in ("expect_prv=hypervisor", "expect_trigger=first", "expect_trigger=-1"):
            with self.assertRaises(ValueError, msg=bad):
                self._parse(f";#debug_block({bad})\n    nop\n")

    def test_duplicate_name_and_unknown_argument(self):
        with self.assertRaises(ValueError):
            self._parse(";#debug_block(name=a)\n    nop\n;#debug_block(name=a)\n    nop\n")
        with self.assertRaises(ValueError):
            self._parse(";#debug_block(halt_at=spot)\n    nop\n")
        with self.assertRaises(ValueError):
            self._parse(";#debug_block(name=not-a-label)\n    nop\n")


if __name__ == "__main__":
    unittest.main()
