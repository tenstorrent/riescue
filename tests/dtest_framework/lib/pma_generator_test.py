# SPDX-FileCopyrightText: © 2025 Tenstorrent AI ULC
# SPDX-License-Identifier: Apache-2.0

import unittest

from riescue.dtest_framework.lib.pma_generator import PmaGenerator
from riescue.dtest_framework.lib.pma import PmaInfo
from riescue.dtest_framework.lib.pma.attrs import PmaAttrs
from riescue.dtest_framework.config.pma_config import PmaConfig, PmaRegionConfig
from riescue.riemap.memory import Memory, DramRange, IoRange
from riescue.lib.rand import RandNum


class PmaGeneratorTest(unittest.TestCase):
    """Test PmaGenerator class"""

    def setUp(self):
        """Set up test fixtures"""
        self.rng = RandNum(seed=42)
        self.memory = Memory(dram_ranges=(DramRange(start=0x80000000, size=0x10000000),), io_ranges=(IoRange(start=0x10000000, size=0x1000000),))

    def test_generate_from_config(self):
        """Test generating from config regions"""
        region_cfg = PmaRegionConfig(name="config_region", base=0x90000000, size=0x2000000, attributes={"kind": "main", "cacheable": True})

        pma_config = PmaConfig(regions=[region_cfg])
        generator = PmaGenerator(pma_config, self.memory, self.rng)

        regions = generator.generate_all()
        self.assertEqual(len(regions), 1)
        self.assertEqual(regions[0].pma_name, "config_region")
        self.assertEqual(regions[0].pma_address, 0x90000000)
        self.assertEqual(regions[0].pma_size, 0x2000000)
        self.assertEqual(regions[0].attrs, PmaAttrs())

    def test_attributes_start_from_the_kind_default(self):
        io = PmaRegionConfig(name="io_region", base=0x10000000, size=0x1000, attributes={"kind": "io", "execute": False})
        regions = PmaGenerator(PmaConfig(regions=[io]), self.memory, self.rng).generate_all()
        self.assertEqual(regions[0].attrs, PmaAttrs.io(execute=False))

    def test_unknown_attribute_names_the_region(self):
        bad = PmaRegionConfig(name="bad_region", base=0x90000000, size=0x1000, attributes={"colour": "red"})
        with self.assertRaisesRegex(ValueError, "bad_region"):
            PmaGenerator(PmaConfig(regions=[bad]), self.memory, self.rng).generate_all()

    def test_adjacent_to_config(self):
        """Test adjacent_to in config"""
        region1 = PmaRegionConfig(name="region1", base=0x90000000, size=0x1000000, attributes={"kind": "main"})

        region2 = PmaRegionConfig(name="region2", adjacent_to="region1", size=0x1000000, attributes={"kind": "main"})

        pma_config = PmaConfig(regions=[region1, region2])
        generator = PmaGenerator(pma_config, self.memory, self.rng)

        regions = generator.generate_all()
        self.assertEqual(len(regions), 2)

        # Find regions by name (order may vary)
        region1_info = next(r for r in regions if r.pma_name == "region1")
        region2_info = next(r for r in regions if r.pma_name == "region2")

        # Check that region2 is adjacent to region1
        expected_base = (region1_info.pma_address + region1_info.pma_size + 0xFFF) & ~0xFFF
        self.assertEqual(region2_info.pma_address, expected_base)

    def test_find_free_space(self):
        """Test finding free address space"""
        generator = PmaGenerator(None, self.memory, self.rng)

        # Add a region
        region1 = PmaInfo(pma_name="region1", pma_address=0x80000000, pma_size=0x1000000)
        generator.generated_regions = [region1]

        # Find space after region1
        base = generator._find_free_space(0x80000000, 0x10000000, 0x1000000)
        self.assertGreaterEqual(base, 0x81000000)

    def test_floating_config_region_is_napot_inside_dram(self):
        region_cfg = PmaRegionConfig(name="floating", size=0x100000, attributes={"kind": "main", "cacheable": False, "amo": "none", "rsrv": "none"})
        regions = PmaGenerator(PmaConfig(regions=[region_cfg]), self.memory, self.rng).generate_all()
        self.assertEqual(len(regions), 1)
        self.assertEqual(regions[0].pma_address % 0x100000, 0)
        self.assertGreaterEqual(regions[0].pma_address, 0x80000000)
        self.assertLessEqual(regions[0].pma_address + 0x100000, 0x90000000)

    def test_regions_keep_listed_order(self):
        second = PmaRegionConfig(name="second", base=0x88000000, size=0x1000000, attributes={"kind": "main"})
        first = PmaRegionConfig(name="first", base=0x90000000, size=0x1000000, attributes={"kind": "main"})
        regions = PmaGenerator(PmaConfig(regions=[first, second]), self.memory, self.rng).generate_all()
        self.assertEqual([r.pma_name for r in regions], ["first", "second"])


if __name__ == "__main__":
    unittest.main()
