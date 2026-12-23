# SPDX-FileCopyrightText: © 2025 Tenstorrent AI ULC
# SPDX-License-Identifier: Apache-2.0

import unittest
import json
import tempfile
from pathlib import Path

import riescue.lib.enums as RV
from riescue.dtest_framework.config.builder import FeatMgrBuilder
from riescue.dtest_framework.config.adapaters import CpuConfigAdapter
from riescue.riemap.memory import Memory, DramRange
from riescue.lib.rand import RandNum


class CpuConfigAdapterTest(unittest.TestCase):
    """Test the CpuConfigAdapter module."""

    def setUp(self):
        self.adapter = CpuConfigAdapter()
        self.rng = RandNum(seed=0)
        self.builder = FeatMgrBuilder()
        self.temp_dir = tempfile.mkdtemp()

    def test_apply_with_valid_config(self):
        """Test apply method with valid CPU configuration."""
        config_data = {"mmap": {"dram": {"dram0": {"address": "0x8000_0000", "size": "0x1000_0000"}}}, "reset_pc": "0x8000_0000"}
        with tempfile.NamedTemporaryFile(mode="w") as f:
            json.dump(config_data, f)
            f.flush()
            result_builder = self.adapter.apply(self.builder, Path(f.name))
        self.assertIsInstance(result_builder, FeatMgrBuilder)
        feat_mgr = result_builder.featmgr
        self.assertIsInstance(feat_mgr.memory, Memory)
        self.assertEqual(len(feat_mgr.memory.dram_ranges), 1)
        dram_range = feat_mgr.memory.dram_ranges[0]
        self.assertIsInstance(dram_range, DramRange)
        self.assertEqual(dram_range.start, 0x80000000)
        self.assertEqual(dram_range.size, 0x10000000)
        self.assertEqual(feat_mgr.reset_pc, 0x80000000)

    def test_apply_with_empty_config(self):
        """Test apply method with empty configuration."""
        config_data = {}
        with tempfile.NamedTemporaryFile(mode="w") as f:
            json.dump(config_data, f)
            f.flush()
            result_builder = self.adapter.apply(self.builder, Path(f.name))

        # Should use default memory configuration
        feat_mgr = result_builder.featmgr
        self.assertIsInstance(feat_mgr.memory, Memory)
        self.assertEqual(len(feat_mgr.memory.dram_ranges), 1)
        default_dram = feat_mgr.memory.dram_ranges[0]
        self.assertEqual(default_dram.start, 0x80000000)
        self.assertEqual(default_dram.size, 2**56)
        self.assertEqual(feat_mgr.reset_pc, 0x80000000)

    def test_apply_with_missing_file(self):
        """Test apply method with non-existent file."""
        non_existent_path = Path(self.temp_dir) / "non_existent.json"

        with self.assertRaises(FileNotFoundError):
            self.adapter.apply(self.builder, non_existent_path)

    def test_apply_with_invalid_json(self):
        """Test apply method with invalid JSON content."""
        invalid_json_path = Path(self.temp_dir) / "invalid.json"
        with open(invalid_json_path, "w") as f:
            f.write("invalid json content")

        with self.assertRaises(json.JSONDecodeError):
            self.adapter.apply(self.builder, invalid_json_path)

    def test_apply_with_full_config(self):
        """Test apply method with full CPU configuration."""
        config_data = {
            "mmap": {
                "dram": {"dram0": {"address": "0x8000_0000", "size": "0x2000_0000"}},
                "io": {"io0": {"address": "0x0", "size": "0x1000_0000"}},
            },
            "reset_pc": "0x8000_0000",
            "features": {"zba": {"enabled": True}},
            "isa": ["c", "m"],
        }
        with tempfile.NamedTemporaryFile(mode="w") as f:
            json.dump(config_data, f)
            f.flush()
            result_builder = self.adapter.apply(self.builder, Path(f.name))

        self.assertIsInstance(result_builder, FeatMgrBuilder)
        feat_mgr = result_builder.featmgr
        self.assertIsInstance(feat_mgr.memory, Memory)

        # Check other config
        self.assertEqual(feat_mgr.reset_pc, 0x80000000)
        self.assertIsNotNone(feat_mgr.cpu_config)

    def test_apply_user_programmable_pmacfg(self):
        """mmap.pma.user_programmable_pmacfg lands in FeatMgr; absent pma block keeps default 0."""
        config_data = {
            "mmap": {
                "dram": {"dram0": {"address": "0x8000_0000", "size": "0x2000_0000"}},
                "pma": {"user_programmable_pmacfg": 4},
            },
            "reset_pc": "0x8000_0000",
        }
        with tempfile.NamedTemporaryFile(mode="w") as f:
            json.dump(config_data, f)
            f.flush()
            result_builder = self.adapter.apply(self.builder, Path(f.name))
        self.assertEqual(result_builder.featmgr.user_programmable_pmacfg, 4)

        config_data = {"mmap": {"dram": {"dram0": {"address": "0x8000_0000", "size": "0x2000_0000"}}}, "reset_pc": "0x8000_0000"}
        with tempfile.NamedTemporaryFile(mode="w") as f:
            json.dump(config_data, f)
            f.flush()
            result_builder = self.adapter.apply(FeatMgrBuilder(), Path(f.name))
        self.assertEqual(result_builder.featmgr.user_programmable_pmacfg, 0)

    def test_apply_num_pmas(self):
        """mmap.pma.num_pmas lands in FeatMgr; absent key keeps the FeatMgr default."""
        config_data = {
            "mmap": {
                "dram": {"dram0": {"address": "0x8000_0000", "size": "0x2000_0000"}},
                "pma": {"num_pmas": 16},
            },
            "reset_pc": "0x8000_0000",
        }
        with tempfile.NamedTemporaryFile(mode="w") as f:
            json.dump(config_data, f)
            f.flush()
            result_builder = self.adapter.apply(self.builder, Path(f.name))
        self.assertEqual(result_builder.featmgr.num_pmas, 16)

        config_data = {
            "mmap": {
                "dram": {"dram0": {"address": "0x8000_0000", "size": "0x2000_0000"}},
                "pma": {"user_programmable_pmacfg": 1},
            },
            "reset_pc": "0x8000_0000",
        }
        with tempfile.NamedTemporaryFile(mode="w") as f:
            json.dump(config_data, f)
            f.flush()
            result_builder = self.adapter.apply(FeatMgrBuilder(), Path(f.name))
        self.assertEqual(result_builder.featmgr.num_pmas, 64)

    def _apply_test_gen(self, test_gen: dict):
        config_data = {"mmap": {"dram": {"dram0": {"address": "0x8000_0000", "size": "0x2000_0000"}}}, "reset_pc": "0x8000_0000", "test_generation": test_gen}
        with tempfile.NamedTemporaryFile(mode="w") as f:
            json.dump(config_data, f)
            f.flush()
            return self.adapter.apply(FeatMgrBuilder(), Path(f.name)).featmgr

    def test_apply_allocated_code_pages(self):
        fm = self._apply_test_gen({"allocated_code_pages": {"runtime": 8, "super_code": 64}}).allocated_code_pages
        self.assertEqual(fm.runtime, 8)
        self.assertEqual(fm.super_code, 64)
        self.assertEqual(fm.code, 128)

    def test_apply_allocated_data_pages(self):
        fm = self._apply_test_gen({"allocated_data_pages": {"data": 4}}).allocated_data_pages
        self.assertEqual(fm.data, 4)
        self.assertEqual(fm.link_data, 512)

    def test_apply_allocated_data_pages_link_data(self):
        fm = self._apply_test_gen({"allocated_data_pages": {"link_data": 1024}}).allocated_data_pages
        self.assertEqual(fm.link_data, 1024)
        self.assertEqual(fm.data, 2)

    def test_apply_pmp_granule(self):
        self.assertEqual(self._apply_test_gen({}).pmp_granule, 4)
        self.assertEqual(self._apply_test_gen({"pmp_granule": 4096}).pmp_granule, 4096)
        self.assertEqual(self._apply_test_gen({"pmp_granule": "0x40"}).pmp_granule, 0x40)
        for bad in (2, 12, 0):
            with self.assertRaisesRegex(ValueError, "pmp_granule"):
                self._apply_test_gen({"pmp_granule": bad})

    def test_apply_num_pmp_entries(self):
        self.assertEqual(self._apply_test_gen({}).num_pmp_entries, 64)
        for n in (0, 8, 16, 64):
            self.assertEqual(self._apply_test_gen({"num_pmp_entries": n}).num_pmp_entries, n)
        for bad in (-1, 65):
            with self.assertRaisesRegex(ValueError, "num_pmp_entries"):
                self._apply_test_gen({"num_pmp_entries": bad})

    def test_apply_shift_pma_on_load(self):
        """mmap.pma.shift_pma_on_load lands in FeatMgr and implies needs_pma; absent pma block keeps 0."""
        config_data = {
            "mmap": {
                "dram": {"dram0": {"address": "0x8000_0000", "size": "0x2000_0000"}},
                "pma": {"shift_pma_on_load": 2},
            },
            "reset_pc": "0x8000_0000",
        }
        with tempfile.NamedTemporaryFile(mode="w") as f:
            json.dump(config_data, f)
            f.flush()
            result_builder = self.adapter.apply(self.builder, Path(f.name))
        self.assertEqual(result_builder.featmgr.shift_pma_on_load, 2)
        self.assertTrue(result_builder.featmgr.needs_pma)  # setup_pma must run to perform the move

        config_data = {"mmap": {"dram": {"dram0": {"address": "0x8000_0000", "size": "0x2000_0000"}}}, "reset_pc": "0x8000_0000"}
        with tempfile.NamedTemporaryFile(mode="w") as f:
            json.dump(config_data, f)
            f.flush()
            result_builder = self.adapter.apply(FeatMgrBuilder(), Path(f.name))
        self.assertEqual(result_builder.featmgr.shift_pma_on_load, 0)
        self.assertFalse(result_builder.featmgr.needs_pma)
