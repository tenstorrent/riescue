# SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC
# SPDX-License-Identifier: Apache-2.0

"""Tests for the fixed memory map's attributes (riescue.dtest_framework.lib.pma.fixed_map)."""

import unittest

from riescue.dtest_framework.lib.pma.attrs import PMA_SPACE, AmoClass, Misaligned, PmaAttrs, PmaKind, RsrvClass, pma_space
from riescue.dtest_framework.lib.pma.fixed_map import fixed_regions, parse_attrs, parse_value
from riescue.riemap.labels import AttrField
from riescue.riemap.memory import Memory

MMAP = {
    "dram": {
        "dram": {"address": "0x8000_0000", "size": "0x4000_0000", "cacheable": True},
        "nc": {"address": "0xC000_0000", "size": "0x1000_0000"},
    },
    "io": {
        "rom": {"address": "0x1_0000", "size": "0x1_0000", "pma": {"read": False, "write": False, "execute": True}},
        "uart0": {"address": "0x1000_0000", "size": "0x1000", "pma": {"widths": [4], "execute": False}},
        "sram": {"address": "0x2000_0000", "size": "0x10_0000", "pma": {"kind": "main", "pt_read": False, "pt_write": False}},
        "mirror": {"address": "0x3000_0000", "size": "0x10_0000", "alias_of": "sram", "pma": {"kind": "main"}},
    },
}


class TestParseValue(unittest.TestCase):
    def test_booleans(self):
        f = PMA_SPACE.attr("read")
        for raw in (True, 1, "1", "true", "TRUE"):
            self.assertIs(parse_value(f, raw), True)
        for raw in (False, 0, "0", "false"):
            self.assertIs(parse_value(f, raw), False)

    def test_enums_by_name_in_any_case(self):
        self.assertIs(parse_value(PMA_SPACE.attr("amo"), "swap"), AmoClass.SWAP)
        self.assertIs(parse_value(PMA_SPACE.attr("rsrv"), "Non_Eventual"), RsrvClass.NON_EVENTUAL)
        self.assertIs(parse_value(PMA_SPACE.attr("kind"), "io"), PmaKind.IO)
        self.assertIs(parse_value(PMA_SPACE.attr("misaligned_load"), "access_fault"), Misaligned.ACCESS_FAULT)

    def test_channel_values(self):
        f = PMA_SPACE.attr("channel")
        self.assertIsNone(parse_value(f, "none"))
        self.assertIsNone(parse_value(f, None))
        self.assertEqual(parse_value(f, "1"), 1)
        self.assertEqual(parse_value(f, 0), 0)

    def test_unknown_value_lists_the_choices(self):
        with self.assertRaisesRegex(ValueError, "'fast' is not a value of 'amo'; expected one of \\['none', 'swap'"):
            parse_value(PMA_SPACE.attr("amo"), "fast")

    def test_custom_string_values(self):
        f = AttrField("bufferable", ("none", "partial", "full"), ordered=True)
        self.assertEqual(parse_value(f, "Partial"), "partial")


class TestParseAttrs(unittest.TestCase):
    def test_changes_only_the_named_attributes(self):
        a = parse_attrs({"execute": False, "widths": [4]}, PmaAttrs.io())
        self.assertEqual(a, PmaAttrs.io(execute=False, widths=frozenset({4})))

    def test_changing_kind_starts_from_that_kinds_default(self):
        self.assertEqual(parse_attrs({"kind": "main", "pt_read": False}, PmaAttrs.io()), PmaAttrs(pt_read=False))

    def test_unknown_attribute_and_bad_width_name_the_range(self):
        with self.assertRaisesRegex(ValueError, "unknown attribute 'speed'.* in io range 'x'"):
            parse_attrs({"speed": 3}, PmaAttrs.io(), context="io range 'x'")
        with self.assertRaisesRegex(ValueError, "unsupported access widths \\[3\\] in io range 'x'"):
            parse_attrs({"widths": [3]}, PmaAttrs.io(), context="io range 'x'")

    def test_custom_attribute(self):
        space = pma_space([AttrField("bufferable", ("none", "full"))])
        self.assertEqual(parse_attrs({"bufferable": "full"}, PmaAttrs(), space).custom_value("bufferable"), "full")


class TestFixedRegions(unittest.TestCase):
    def setUp(self):
        self.regions = {r.name: r for r in fixed_regions(Memory.from_dict(MMAP))}

    def test_dram_is_main_memory_and_cacheable_only_if_it_says_so(self):
        self.assertEqual(self.regions["dram"].attrs, PmaAttrs())
        nc = self.regions["nc"].attrs
        self.assertFalse(nc.cacheable)
        self.assertIs(nc.amo, AmoClass.NONE)
        self.assertEqual((self.regions["dram"].start, self.regions["dram"].size), (0x8000_0000, 0x4000_0000))

    def test_io_ranges_take_the_io_default_and_their_pma_key(self):
        rom = self.regions["rom"].attrs
        self.assertEqual((rom.read, rom.write, rom.execute), (False, False, True))
        self.assertIs(rom.kind, PmaKind.IO)
        self.assertEqual(self.regions["uart0"].attrs.widths, frozenset({4}))
        sram = self.regions["sram"].attrs
        self.assertIs(sram.kind, PmaKind.MAIN)
        self.assertFalse(sram.pt_read or sram.pt_write)
        self.assertTrue(sram.cacheable)

    def test_alias_names_its_target(self):
        self.assertEqual(self.regions["mirror"].alias_of, "sram")

    def test_alias_of_an_unknown_range_is_an_error(self):
        bad = {"dram": MMAP["dram"], "io": {"m": {"address": "0x3000_0000", "size": "0x1000", "alias_of": "nope"}}}
        with self.assertRaisesRegex(ValueError, "alias of 'nope'"):
            fixed_regions(Memory.from_dict(bad))

    def test_ranges_round_trip_their_pma_key(self):
        memory = Memory.from_dict(MMAP)
        uart = next(r for r in memory.io_ranges + memory.reserved_ranges if r.name == "uart0")
        self.assertEqual(uart.to_dict()["pma"], {"execute": False, "widths": [4]})


if __name__ == "__main__":
    unittest.main()
