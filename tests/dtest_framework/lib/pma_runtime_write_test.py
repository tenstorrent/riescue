# SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC
# SPDX-License-Identifier: Apache-2.0

""";#pma_write / ;#pma_clear expansion (riescue.dtest_framework.lib.pma.runtime_write)."""

import unittest
from dataclasses import replace

from riescue.dtest_framework.lib.pma.attrs import PmaAttrs, PmaKind
from riescue.dtest_framework.lib.pma.entries import PmaEntries
from riescue.dtest_framework.lib.pma.request import PmaUnsupportedError
from riescue.dtest_framework.lib.pma.runtime_write import expand
from riescue.dtest_framework.lib.pma.tt_pmacfg import TtCore, pmacfg_value, tt_entries


class _Recorded(unittest.TestCase):
    def setUp(self):
        self.written = []
        self.cleared = []

        def write_code(entry, regs):
            self.written.append((entry, tuple(regs)))
            return "write"

        def clear_code(index, regs):
            self.cleared.append((index, tuple(regs)))
            return "clear"

        self.entries = replace(tt_entries(), write_code=write_code, clear_code=clear_code)


class TestPmaWrite(_Recorded):
    def test_numeric_address(self):
        self.assertEqual(expand(";#pma_write(entry=3, pa=0x9000_0000, size=0x10000, pma_kind=io, pma_write=0, pma_execute=0)", self.entries), "write\n")
        ((entry, regs),) = self.written
        self.assertEqual((entry.index, entry.base, entry.size, entry.symbol, regs), (3, 0x9000_0000, 0x10000, "", ("t0", "t1")))
        self.assertEqual((entry.attrs.kind, entry.attrs.read, entry.attrs.write, entry.attrs.execute), (PmaKind.IO, True, False, False))

    def test_named_address_is_a_link_time_symbol(self):
        expand(";#pma_write(entry=0, addr=my_page_phys, pma_cacheable=0, regs=[s2, s3])", self.entries)
        ((entry, regs),) = self.written
        self.assertEqual((entry.base, entry.size, entry.symbol, regs), (0, 0x1000, "my_page_phys", ("s2", "s3")))
        self.assertFalse(entry.attrs.cacheable)

    def test_unnamed_attributes_take_the_default_for_the_kind(self):
        expand(";#pma_write(entry=0, pa=0x9000_0000)", self.entries)
        attrs = self.written[0][0].attrs
        self.assertEqual((attrs.kind, attrs.cacheable, attrs.read, attrs.write, attrs.execute), (PmaKind.MAIN, True, True, True, True))

    def test_tenstorrent_code(self):
        code = expand(";#pma_write(entry=2, pa=0x9000_0000, pma_kind=io, pma_write=0, pma_execute=0, regs=[t5,t6])", tt_entries())
        value = pmacfg_value(0x9000_0000, 0x1000, PmaAttrs.io(write=False, execute=False, custom=(("combining", False),)), TtCore.CURRENT)
        self.assertEqual(code.splitlines(), [f"li t5, 0x{value:x}", "csrw 0x7e2, t5"])

    def test_attributes_no_entry_can_take(self):
        with self.assertRaisesRegex(PmaUnsupportedError, ";#pma_write"):
            expand(";#pma_write(entry=0, pa=0x9000_0000, pma_kind=main, pma_read=1, pma_write=0)", tt_entries())

    def test_malformed(self):
        for line, message in (
            (";#pma_write(pa=0x1000)", "entry= is required"),
            (";#pma_write(entry=0)", "exactly one of addr="),
            (";#pma_write(entry=0, pa=0x1000, addr=x)", "exactly one of addr="),
            (";#pma_write(entry=64, pa=0x1000)", r"outside the core's PMA entries \[0, 64\)"),
            (";#pma_write(entry=0, pa=0x1000, bogus=1)", "unknown option"),
            (";#pma_write(entry=0, pa=0x1000, pma_bogus=1)", "pma_bogus"),
            (";#pma_write(entry=0, pa=0x1000, regs=t0)", "regs= must be a list"),
            (";#pma_write(entry=zero, pa=0x1000)", "entry= must be an integer"),
            (";#pma_write(entry=0, entry=1, pa=0x1000)", "given twice"),
        ):
            with self.subTest(line=line), self.assertRaisesRegex(ValueError, message):
                expand(line, self.entries)

    def test_core_without_run_time_writes(self):
        with self.assertRaisesRegex(ValueError, "no write_code"):
            expand(";#pma_write(entry=0, pa=0x1000)", PmaEntries.hardwired())
        with self.assertRaisesRegex(ValueError, "no clear_code"):
            expand(";#pma_clear(entry=0)", PmaEntries.hardwired())


class TestPmaClear(_Recorded):
    def test_clear(self):
        self.assertEqual(expand(";#pma_clear(entry=5)", self.entries), "clear\n")
        self.assertEqual(expand(";#pma_clear(entry=6, regs=[a0,a1])", self.entries), "clear\n")
        self.assertEqual(self.cleared, [(5, ("t0", "t1")), (6, ("a0", "a1"))])

    def test_tenstorrent_code(self):
        self.assertEqual(expand(";#pma_clear(entry=1)", tt_entries()).splitlines(), ["csrw 0x7e1, x0"])
        self.assertEqual(expand(";#pma_clear(entry=20, regs=[t5,t6])", tt_entries()).splitlines(), [f"li t5, 0x{0x8000000000000000 | 20:x}", "csrw miselect, t5", "csrw mireg, x0"])

    def test_takes_no_address(self):
        with self.assertRaisesRegex(ValueError, "unknown option"):
            expand(";#pma_clear(entry=5, pa=0x1000)", self.entries)


if __name__ == "__main__":
    unittest.main()
