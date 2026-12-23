# SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC
# SPDX-License-Identifier: Apache-2.0
"""The ;#rand_code_breakpoint_pool() directive: code labels for --set_trigger execute breakpoints."""
import pathlib
import tempfile
import unittest

from riescue.dtest_framework.parser import Parser
from riescue.dtest_framework.pool import Pool


class RandCodeBreakpointPoolDirectiveTest(unittest.TestCase):
    def _parse(self, text: str) -> Pool:
        with tempfile.NamedTemporaryFile("w", suffix=".s", delete=False) as handle:
            handle.write(text)
            path = handle.name
        self.addCleanup(pathlib.Path(path).unlink)
        parser = Parser(filename=pathlib.Path(path), pool=Pool())
        parser.parse()
        return parser.pool

    def test_labels_accumulate_across_directives(self):
        pool = self._parse(";#rand_code_breakpoint_pool(addresses=[a, b])\n;#rand_code_breakpoint_pool(addresses=[c])\n")
        self.assertEqual(pool.get_parsed_rand_code_bp_pool(), ["a", "b", "c"])

    def test_separate_from_the_memory_pool(self):
        pool = self._parse(";#rand_mem_breakpoint_pool(addresses=[mem_a])\n;#rand_code_breakpoint_pool(addresses=[code_a])\n")
        self.assertEqual(pool.get_parsed_rand_mem_bp_pool(), ["mem_a"])
        self.assertEqual(pool.get_parsed_rand_code_bp_pool(), ["code_a"])

    def test_empty_list_is_ignored(self):
        self.assertEqual(self._parse(";#rand_code_breakpoint_pool(addresses=[])\n").get_parsed_rand_code_bp_pool(), [])

    def test_expect_all_fired_directive(self):
        self.assertFalse(self._parse(";#rand_code_breakpoint_pool(addresses=[a])\n").get_rand_breakpoint_expect_all_fired())
        self.assertTrue(self._parse(";#set_trigger_expect_all_fired\n").get_rand_breakpoint_expect_all_fired())
        self.assertTrue(self._parse("    ;#set_trigger_expect_all_fired()\n").get_rand_breakpoint_expect_all_fired())


if __name__ == "__main__":
    unittest.main()
