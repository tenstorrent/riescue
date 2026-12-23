# SPDX-FileCopyrightText: © 2025 Tenstorrent AI ULC
# SPDX-License-Identifier: Apache-2.0

import unittest

from riescue.dtest_framework.config.pma_config import (
    MAX_PMA_REGIONS,
    PmaRegionConfig,
    PmaConfig,
)


class PmaRegionConfigTest(unittest.TestCase):
    """Test PmaRegionConfig class"""

    def test_basic_region(self):
        """Test basic region configuration"""
        region = PmaRegionConfig(name="test_region")
        self.assertEqual(region.name, "test_region")
        self.assertIsNone(region.base)
        self.assertIsNone(region.size)

    def test_region_with_address(self):
        """Test region with base address"""
        region = PmaRegionConfig(name="test_region", base=0x80000000, size=0x1000000)
        self.assertEqual(region.base, 0x80000000)
        self.assertEqual(region.size, 0x1000000)

    def test_region_name_validation(self):
        """Test region name validation"""
        with self.assertRaises(ValueError):
            PmaRegionConfig(name="")

    def test_region_size_validation(self):
        """Test region size validation"""
        with self.assertRaises(ValueError):
            PmaRegionConfig(name="test", size=-1)

        with self.assertRaises(ValueError):
            PmaRegionConfig(name="test", size=0)

    def test_region_base_validation(self):
        """Test region base validation"""
        with self.assertRaises(ValueError):
            PmaRegionConfig(name="test", base=-1)

    def test_from_dict(self):
        """Test creating from dictionary"""
        cfg = {
            "name": "test_region",
            "base": "0x80000000",
            "size": "0x1000000",
            "attributes": {"kind": "main", "cacheable": True},
            "adjacent_to": "other_region",
        }
        region = PmaRegionConfig.from_dict(cfg)
        self.assertEqual(region.name, "test_region")
        self.assertEqual(region.base, 0x80000000)
        self.assertEqual(region.size, 0x1000000)
        self.assertEqual(region.attributes, {"kind": "main", "cacheable": True})
        self.assertEqual(region.adjacent_to, "other_region")

    def test_from_dict_integer_addresses(self):
        """Test creating from dictionary with integer addresses"""
        cfg = {"name": "test_region", "base": 2147483648, "size": 16777216, "attributes": {}}  # 0x80000000  # 0x1000000
        region = PmaRegionConfig.from_dict(cfg)
        self.assertEqual(region.base, 0x80000000)
        self.assertEqual(region.size, 0x1000000)
        self.assertEqual(region.attributes, {})

    def test_from_dict_attributes_must_be_a_mapping(self):
        with self.assertRaisesRegex(ValueError, "test_region"):
            PmaRegionConfig.from_dict({"name": "test_region", "attributes": ["io"]})


class PmaConfigTest(unittest.TestCase):
    """Test PmaConfig class"""

    def test_empty_config(self):
        """Test empty configuration"""
        config = PmaConfig()
        self.assertEqual(len(config.regions), 0)
        self.assertEqual(config.max_regions, MAX_PMA_REGIONS)

    def test_config_with_regions(self):
        """Test configuration with regions"""
        regions = [PmaRegionConfig(name="region1"), PmaRegionConfig(name="region2")]
        config = PmaConfig(regions=regions)
        self.assertEqual(len(config.regions), 2)

    def test_max_regions_validation(self):
        """Test max_regions validation"""
        # Valid range
        for max_regions in [1, 10, MAX_PMA_REGIONS]:
            config = PmaConfig(max_regions=max_regions)
            self.assertEqual(config.max_regions, max_regions)

        # Invalid: too low
        with self.assertRaises(ValueError):
            PmaConfig(max_regions=0)

        # Invalid: too high
        with self.assertRaises(ValueError):
            PmaConfig(max_regions=MAX_PMA_REGIONS + 1)

    def test_user_programmable_pmacfg_validation(self):
        """Test user_programmable_pmacfg bounds"""
        self.assertEqual(PmaConfig().user_programmable_pmacfg, 0)
        for value in [0, 4, MAX_PMA_REGIONS - 2]:
            self.assertEqual(PmaConfig(user_programmable_pmacfg=value).user_programmable_pmacfg, value)

        with self.assertRaises(ValueError):
            PmaConfig(user_programmable_pmacfg=-1)

        with self.assertRaises(ValueError):
            PmaConfig(user_programmable_pmacfg=MAX_PMA_REGIONS - 1)

        with self.assertRaises(ValueError):
            PmaConfig(max_regions=8, user_programmable_pmacfg=7)

    def test_user_programmable_pmacfg_from_dict(self):
        """Test user_programmable_pmacfg parsing supports int and hex strings"""
        self.assertEqual(PmaConfig.from_dict({}).user_programmable_pmacfg, 0)
        self.assertEqual(PmaConfig.from_dict({"user_programmable_pmacfg": 4}).user_programmable_pmacfg, 4)
        self.assertEqual(PmaConfig.from_dict({"user_programmable_pmacfg": "0x8"}).user_programmable_pmacfg, 8)

    def test_shift_pma_on_load_validation(self):
        """shift_pma_on_load bounds: non-negative, and the moved block must not overlap its own [0, N) sources"""
        self.assertEqual(PmaConfig().shift_pma_on_load, 0)
        for value in [0, 2, (MAX_PMA_REGIONS - 2) // 2]:
            self.assertEqual(PmaConfig(shift_pma_on_load=value).shift_pma_on_load, value)

        with self.assertRaises(ValueError):
            PmaConfig(shift_pma_on_load=-1)

        # Moved block would overlap the [0, N) sources it copies from
        with self.assertRaises(ValueError):
            PmaConfig(shift_pma_on_load=(MAX_PMA_REGIONS - 2) // 2 + 1)

        # Bound derives from num_pmas when set
        self.assertEqual(PmaConfig(num_pmas=16, shift_pma_on_load=7).shift_pma_on_load, 7)
        with self.assertRaises(ValueError):
            PmaConfig(num_pmas=16, shift_pma_on_load=8)

    def test_shift_pma_on_load_from_dict(self):
        """Test shift_pma_on_load parsing supports int and hex strings"""
        self.assertEqual(PmaConfig.from_dict({}).shift_pma_on_load, 0)
        self.assertEqual(PmaConfig.from_dict({"shift_pma_on_load": 2}).shift_pma_on_load, 2)
        self.assertEqual(PmaConfig.from_dict({"shift_pma_on_load": "0x4"}).shift_pma_on_load, 4)

    def test_duplicate_region_names(self):
        """Test duplicate region name detection"""
        regions = [PmaRegionConfig(name="duplicate"), PmaRegionConfig(name="duplicate")]
        with self.assertRaises(ValueError):
            PmaConfig(regions=regions)

    def test_from_dict(self):
        """Test creating from dictionary"""
        cfg = {
            "regions": [{"name": "region1", "base": "0x80000000", "size": "0x1000000", "attributes": {"kind": "main", "cacheable": True}}],
            "max_regions": 10,
        }
        config = PmaConfig.from_dict(cfg)
        self.assertEqual(len(config.regions), 1)
        self.assertEqual(config.max_regions, 10)

    def test_from_dict_invalid_regions(self):
        """Test error handling for invalid regions"""
        cfg = {"regions": "not_a_list"}
        with self.assertRaises(ValueError):
            PmaConfig.from_dict(cfg)

    def test_from_dict_missing_name(self):
        """Test error handling for missing name in region"""
        cfg = {"regions": [{"base": "0x80000000"}]}  # Missing name
        with self.assertRaises(ValueError):
            PmaConfig.from_dict(cfg)

    def test_from_dict_string_max_regions(self):
        """Test parsing max_regions as string"""
        cfg = {"max_regions": "10"}
        config = PmaConfig.from_dict(cfg)
        self.assertEqual(config.max_regions, 10)

        cfg = {"max_regions": "0xf"}
        config = PmaConfig.from_dict(cfg)
        self.assertEqual(config.max_regions, 15)

    def test_num_pmas(self):
        """num_pmas defaults to None, parses int/hex strings, and rejects values outside [2, 64]"""
        self.assertIsNone(PmaConfig().num_pmas)
        self.assertIsNone(PmaConfig.from_dict({}).num_pmas)
        self.assertEqual(PmaConfig.from_dict({"num_pmas": 16}).num_pmas, 16)
        self.assertEqual(PmaConfig.from_dict({"num_pmas": "0x40"}).num_pmas, 64)
        for bad in (0, 1, MAX_PMA_REGIONS + 1):
            with self.assertRaises(ValueError):
                PmaConfig(num_pmas=bad)

    def test_unknown_key_is_an_error(self):
        with self.assertRaisesRegex(ValueError, "mmap.pma: unknown key\\(s\\) bogus, other; expected one of .*num_pmas"):
            PmaConfig.from_dict({"num_pmas": 16, "other": 1, "bogus": True})
        self.assertEqual(PmaConfig.from_dict({"_comment": "kept", "num_pmas": 16}).num_pmas, 16)


if __name__ == "__main__":
    unittest.main()
