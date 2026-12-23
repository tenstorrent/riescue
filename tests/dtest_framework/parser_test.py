# SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC
# SPDX-License-Identifier: Apache-2.0

import pathlib
import tempfile
import unittest

from riescue.dtest_framework.parser import ParsedPageMap, Parser
from riescue.dtest_framework.pool import Pool


class ParsePageMapTest(unittest.TestCase):
    def _maps(self, text: str) -> dict[str, ParsedPageMap]:
        with tempfile.NamedTemporaryFile("w", suffix=".s", delete=False) as handle:
            handle.write(text)
            path = handle.name
        self.addCleanup(pathlib.Path(path).unlink)
        pool = Pool()
        Parser(filename=pathlib.Path(path), pool=pool).parse()
        return pool.get_parsed_page_maps()

    def test_defaults(self):
        maps = self._maps(";#page_map(name=map1)\n")
        self.assertEqual(maps["map1"], ParsedPageMap(name="map1", mode="testmode", stage="first", gstage=""))

    def test_g_map_and_binding(self):
        maps = self._maps(";#page_map(name=g1, stage=g, mode=sv48x4)\n;#page_map(name=vs1, gstage=g1)\n")
        self.assertEqual(maps["g1"], ParsedPageMap(name="g1", mode="sv48x4", stage="g"))
        self.assertEqual(maps["vs1"], ParsedPageMap(name="vs1", gstage="g1"))

    def test_trailing_semicolon(self):
        maps = self._maps(";#page_map(name=map_hart_0, mode=sv39);\n")
        self.assertEqual(maps["map_hart_0"].mode, "sv39")

    def test_keys_match_exactly(self):
        with self.assertRaisesRegex(ValueError, "Unknown ;#page_map key 'gstages'"):
            self._maps(";#page_map(name=vs1, gstages=g1)\n")
        with self.assertRaisesRegex(ValueError, "Unknown ;#page_map key 'names'"):
            self._maps(";#page_map(names=vs1)\n")


class ParsePageMappingGpaTest(unittest.TestCase):
    def _mappings(self, text: str):
        with tempfile.NamedTemporaryFile("w", suffix=".s", delete=False) as handle:
            handle.write(text)
            path = handle.name
        self.addCleanup(pathlib.Path(path).unlink)
        pool = Pool()
        Parser(filename=pathlib.Path(path), pool=pool).parse()
        return pool.get_raw_parsed_page_mappings()

    def test_defaults(self):
        (ppm,) = self._mappings(";#page_mapping(lin_name=lin1, phys_name=phys1, v=1, r=1, w=1)\n")
        self.assertEqual(ppm.guest_phys_name, "")
        self.assertIsNone(ppm.guest_phys_addr)

    def test_guest_phys_name_and_addr(self):
        (ppm,) = self._mappings(";#page_mapping(lin_name=lin1, phys_addr=0x80200000, guest_phys_name=gpa1, guest_phys_addr=0x80200000, v=1, r=1, w=1)\n")
        self.assertEqual(ppm.guest_phys_name, "gpa1")
        self.assertEqual(ppm.guest_phys_addr, 0x80200000)
        self.assertEqual(ppm.phys_addr, "0x80200000")

    def test_guest_phys_addr_must_be_number(self):
        with self.assertRaisesRegex(ValueError, "guest_phys_addr=gpa1 must be a number"):
            self._mappings(";#page_mapping(lin_name=lin1, phys_name=phys1, guest_phys_addr=gpa1, v=1)\n")


if __name__ == "__main__":
    unittest.main()
