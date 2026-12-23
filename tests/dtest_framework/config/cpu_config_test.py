# SPDX-FileCopyrightText: © 2025 Tenstorrent AI ULC
# SPDX-License-Identifier: Apache-2.0

import unittest
import tempfile
import json
from pathlib import Path

from riescue.dtest_framework.config import CpuConfig, Memory
from riescue.riemap.memory import IoRange, DramRange
from riescue.dtest_framework.config.cpu_config import AllocatedCodePages, InterruptsSupported, TestGeneration, VectorConfig
import riescue.lib.enums as RV


class TestTestGeneration(unittest.TestCase):
    """Test suite for :class:`riescue.dtest_framework.config.cpu_config.TestGeneration`."""

    def test_default_values(self):
        """TestGeneration builds without arguments."""
        TestGeneration()

    def test_custom_values(self):
        """TestGeneration accepts custom values."""
        tg = TestGeneration(
            secure_access_probability=50,
            secure_pt_probability=20,
            a_d_bit_randomization=10,
            pbmt_ncio_randomization=5,
            fs_randomization=40,
            fs_randomization_values=[1, 2],
            vs_randomization=60,
            vs_randomization_values=[2],
        )
        self.assertEqual(tg.secure_access_probability, 50)
        self.assertEqual(tg.secure_pt_probability, 20)
        self.assertEqual(tg.a_d_bit_randomization, 10)
        self.assertEqual(tg.pbmt_ncio_randomization, 5)
        self.assertEqual(tg.fs_randomization, 40)
        self.assertEqual(tg.fs_randomization_values, [1, 2])
        self.assertEqual(tg.vs_randomization, 60)
        self.assertEqual(tg.vs_randomization_values, [2])

    def test_from_dict(self):
        """TestGeneration.from_dict handles custom values."""
        tg = TestGeneration.from_dict(
            {
                "secure_access_probability": 50,
                "secure_pt_probability": 20,
                "a_d_bit_randomization": 10,
                "pbmt_ncio_randomization": 5,
                "fs_randomization": 40,
                "fs_randomization_values": [1, 2],
                "vs_randomization": 60,
                "vs_randomization_values": [2],
            }
        )
        self.assertEqual(tg.secure_access_probability, 50)
        self.assertEqual(tg.secure_pt_probability, 20)
        self.assertEqual(tg.a_d_bit_randomization, 10)
        self.assertEqual(tg.pbmt_ncio_randomization, 5)
        self.assertEqual(tg.fs_randomization, 40)
        self.assertEqual(tg.fs_randomization_values, [1, 2])
        self.assertEqual(tg.vs_randomization, 60)
        self.assertEqual(tg.vs_randomization_values, [2])

    def test_from_dict_empty(self):
        """TestGeneration.from_dict handles empty dict."""
        TestGeneration.from_dict({})

    def test_from_dict_missing_fields(self):
        """TestGeneration.from_dict handles missing fields."""
        tg = TestGeneration.from_dict({"secure_access_probability": 50})
        self.assertEqual(tg.secure_access_probability, 50)

    def test_from_dict_allocated_code_pages(self):
        tg = TestGeneration.from_dict({"allocated_code_pages": {"runtime": 32, "machine_pte": 2}})
        assert tg.allocated_code_pages is not None  # Type narrowing for pyright
        self.assertEqual(tg.allocated_code_pages.runtime, 32)
        self.assertEqual(tg.allocated_code_pages.machine_pte, 2)
        self.assertEqual(tg.allocated_code_pages.code, 128)

    def test_from_dict_allocated_data_pages(self):
        tg = TestGeneration.from_dict({"allocated_data_pages": {"data": 4}})
        assert tg.allocated_data_pages is not None  # Type narrowing for pyright
        self.assertEqual(tg.allocated_data_pages.data, 4)
        self.assertEqual(tg.allocated_data_pages.link_data, 512)
        self.assertEqual(tg.allocated_data_pages.link_rodata, 512)

    def test_from_dict_allocated_data_pages_link_data(self):
        tg = TestGeneration.from_dict({"allocated_data_pages": {"link_data": 1024}})
        assert tg.allocated_data_pages is not None  # Type narrowing for pyright
        self.assertEqual(tg.allocated_data_pages.link_data, 1024)
        self.assertEqual(tg.allocated_data_pages.data, 2)

    def test_allocated_code_pages_resolve_runtime(self):
        ucp = AllocatedCodePages()
        self.assertEqual(ucp.resolve_runtime_user(RV.RiscvPrivileges.MACHINE), 0)
        self.assertEqual(ucp.resolve_runtime_user(RV.RiscvPrivileges.USER), 1)
        self.assertEqual(ucp.resolve_runtime_s({RV.RiscvPrivileges.MACHINE}), 0)
        self.assertEqual(ucp.resolve_runtime_s({RV.RiscvPrivileges.MACHINE, RV.RiscvPrivileges.SUPER}), 4)

    def test_from_dict_ignore_underscore_fields(self):
        """
        TestGeneration.from_dict ignores fields starting with underscore.
        """
        tg = TestGeneration.from_dict({"secure_access_probability": 50, "_comment": "test"})
        self.assertEqual(tg.secure_access_probability, 50)

    def test_from_dict_invalid_fields(self):
        """TestGeneration.from_dict raises ValueError for invalid fields."""
        with self.assertRaises(ValueError):
            TestGeneration.from_dict({"invalid_field": 50})


class TestCpuConfig(unittest.TestCase):
    """Test suite for :class:`riescue.dtest_framework.config.CpuConfig`."""

    def test_default_construction(self):
        """CpuConfig default construction sets expected values."""
        cfg = CpuConfig()
        self.assertEqual(cfg.reset_pc, 0x8000_0000)
        self.assertEqual(cfg.isa, [])
        self.assertIsInstance(cfg.memory, Memory)
        self.assertIsInstance(cfg.test_gen, TestGeneration)

    def test_debug_rom_data_window(self):
        """mmap.io.debug_rom.data gives the ROM's data its own page-aligned physical window."""
        rom = {"address": "0x42190000", "size": "0x1000"}
        dram = {"dram0": {"address": "0x8000_0000", "size": "0x1000_0000"}}
        self.assertIsNone(CpuConfig.from_dict({"mmap": {"dram": dram, "io": {"debug_rom": dict(rom)}}}).debug_rom_data_address)
        cfg = CpuConfig.from_dict({"mmap": {"dram": dram, "io": {"debug_rom": {**rom, "data": {"address": "0x42191000"}}}}})
        self.assertEqual((cfg.debug_rom_data_address, cfg.debug_rom_data_size), (0x42191000, 0x1000))
        for bad in ({"size": "0x1000"}, {"address": "0x42191008"}, {"address": "0x42191000", "size": "0x800"}):
            with self.assertRaises(ValueError, msg=str(bad)):
                CpuConfig.from_dict({"mmap": {"dram": dram, "io": {"debug_rom": {**rom, "data": bad}}}})

    def test_from_dict_empty(self):
        """CpuConfig.from_dict handles empty dict."""
        cfg = CpuConfig.from_dict({})
        self.assertEqual(cfg.reset_pc, 0x8000_0000)
        self.assertEqual(cfg.isa, [])

    def test_from_dict_full(self):
        """CpuConfig.from_dict handles full configuration."""
        config = {
            "mmap": {"dram": {"dram0": {"address": "0x8000_0000", "size": "0x1000_0000"}}},
            "features": {"zba": {"enabled": True}},
            "isa": ["c", "m"],
            "mp": "on",
            "mp_mode": "simultaneous",
            "reset_pc": "0x1000",
            "test_generation": {"secure_access_probability": 50, "secure_pt_probability": 20},
        }
        cfg = CpuConfig.from_dict(config)
        self.assertEqual(cfg.reset_pc, 0x1000)
        self.assertEqual(cfg.isa, ["c", "m"])
        self.assertEqual(cfg.test_gen.secure_access_probability, 50)
        self.assertEqual(cfg.test_gen.secure_pt_probability, 20)

    def test_from_json(self):
        """CpuConfig.from_json loads configuration from JSON file."""
        config = {
            "mmap": {"dram": {"dram0": {"address": "0x8000_0000", "size": "0x1000_0000"}}},
            "features": {"zba": {"enabled": True}},
            "isa": ["c"],
            "mp": "on",
            "mp_mode": "simultaneous",
            "reset_pc": "0x1000",
        }
        with tempfile.NamedTemporaryFile(mode="w") as f:
            json.dump(config, f)
            f.flush()
            cfg = CpuConfig.from_json(Path(f.name))
            self.assertEqual(cfg.reset_pc, 0x1000)
            self.assertEqual(cfg.isa, ["c"])

    def test_reset_pc_formats(self):
        """CpuConfig handles different reset_pc formats."""
        test_cases = [("0x1000", 0x1000), ("0x8000_0000", 0x80000000), (0x2000, 0x2000)]
        for input_val, expected in test_cases:
            cfg = CpuConfig.from_dict({"reset_pc": input_val})
            self.assertEqual(cfg.reset_pc, expected)

    def test_feature_overrides(self):
        """CpuConfig handles feature overrides."""
        config = {"features": {"zba": {"enabled": False}}}
        overrides = "ext_v.enable ext_f.disable"
        cfg = CpuConfig.from_dict(config, overrides)
        self.assertTrue(cfg.features.is_feature_enabled("v"))
        self.assertFalse(cfg.features.is_feature_enabled("f"))

    def test_pma_config_loading(self):
        """CpuConfig loads PMA config from mmap.pma."""
        config = {
            "mmap": {
                "dram": {"dram0": {"address": "0x8000_0000", "size": "0x1000_0000"}},
                "pma": {
                    "max_regions": 15,
                    "regions": [{"name": "region1", "base": "0x80000000", "size": "0x1000000", "attributes": {"kind": "main", "cacheable": True}}],
                },
            }
        }
        cfg = CpuConfig.from_dict(config)
        self.assertIsNotNone(cfg.pma_config)
        assert cfg.pma_config is not None  # Type narrowing for pyright
        self.assertEqual(cfg.pma_config.max_regions, 15)
        self.assertEqual(len(cfg.pma_config.regions), 1)
        self.assertEqual(cfg.pma_config.regions[0].name, "region1")

    def test_pma_config_optional(self):
        """CpuConfig handles missing PMA config gracefully."""
        config = {"mmap": {"dram": {"dram0": {"address": "0x8000_0000", "size": "0x1000_0000"}}}}
        cfg = CpuConfig.from_dict(config)
        self.assertIsNone(cfg.pma_config)

    def test_pma_config_invalid_handling(self):
        """An invalid mmap.pma section fails instead of being dropped."""
        config = {"mmap": {"dram": {"dram0": {"address": "0x8000_0000", "size": "0x1000_0000"}}, "pma": {"regions": "invalid"}}}  # Should be a list
        with self.assertRaisesRegex(ValueError, "Invalid mmap.pma configuration"):
            CpuConfig.from_dict(config)

    def test_pma_config_with_adjacent_regions(self):
        """CpuConfig loads PMA config with adjacent regions."""
        config = {
            "mmap": {
                "dram": {"dram0": {"address": "0x8000_0000", "size": "0x1000_0000"}},
                "pma": {
                    "regions": [
                        {"name": "region1", "base": "0x80000000", "size": "0x1000000", "attributes": {"kind": "main"}},
                        {"name": "region2", "adjacent_to": "region1", "attributes": {"kind": "main"}},
                    ]
                },
            }
        }
        cfg = CpuConfig.from_dict(config)
        self.assertIsNotNone(cfg.pma_config)
        assert cfg.pma_config is not None  # Type narrowing for pyright
        self.assertEqual(len(cfg.pma_config.regions), 2)
        self.assertEqual(cfg.pma_config.regions[1].adjacent_to, "region1")

    def test_interrupts_supported_default(self):
        """Missing ``interrupts_supported`` block defaults all six causes to True."""
        cfg = CpuConfig.from_dict({})
        for name in ("msi", "mei", "mti", "ssi", "sei", "sti"):
            self.assertTrue(getattr(cfg.interrupts_supported, name))
            self.assertTrue(cfg.interrupts_supported.is_cause_supported(name))
            self.assertTrue(cfg.interrupts_supported.is_cause_supported(name.upper()))
        # Out-of-set causes pass through as supported.
        self.assertTrue(cfg.interrupts_supported.is_cause_supported("COI"))
        self.assertTrue(cfg.interrupts_supported.is_cause_supported("PLATFORM"))

    def test_interrupts_supported_full(self):
        """Full block round-trips through ``CpuConfig.from_dict``."""
        block = {"msi": False, "mei": True, "mti": False, "ssi": True, "sei": False, "sti": True}
        cfg = CpuConfig.from_dict({"interrupts_supported": block})
        for name, expected in block.items():
            self.assertEqual(getattr(cfg.interrupts_supported, name), expected)
            self.assertEqual(cfg.interrupts_supported.is_cause_supported(name), expected)

    def test_interrupts_supported_partial(self):
        """Omitted subfields default to True; only specified ones flip."""
        cfg = CpuConfig.from_dict({"interrupts_supported": {"msi": False}})
        self.assertFalse(cfg.interrupts_supported.msi)
        for name in ("mei", "mti", "ssi", "sei", "sti"):
            self.assertTrue(getattr(cfg.interrupts_supported, name))

    def test_interrupts_supported_unknown_field(self):
        """Unknown subfield raises ``ValueError`` (matches ``TestGeneration.from_dict``)."""
        with self.assertRaises(ValueError):
            InterruptsSupported.from_dict({"foo": True})
        with self.assertRaises(ValueError):
            CpuConfig.from_dict({"interrupts_supported": {"foo": True}})

    def test_vector_config_default(self):
        """Missing ``vector_config`` block defaults to vlen=256, elen=64."""
        cfg = CpuConfig.from_dict({})
        self.assertEqual(cfg.vector_config.vlen, 256)
        self.assertEqual(cfg.vector_config.elen, 64)

    def test_vector_config_vlen_1024_elen_64(self):
        """``vector_config`` with vlen=1024, elen=64 round-trips through ``CpuConfig.from_json``."""
        with tempfile.NamedTemporaryFile(mode="w", suffix=".json", delete=False) as f:
            json.dump({"vector_config": {"vlen": 1024, "elen": 64}}, f)
            path = Path(f.name)
        try:
            cfg = CpuConfig.from_json(path)
        finally:
            path.unlink()
        self.assertEqual(cfg.vector_config, VectorConfig(vlen=1024, elen=64))

    def test_vector_config_partial(self):
        """Omitted subfield keeps its default."""
        cfg = CpuConfig.from_dict({"vector_config": {"vlen": 512}})
        self.assertEqual(cfg.vector_config.vlen, 512)
        self.assertEqual(cfg.vector_config.elen, 64)

    def test_vector_config_unknown_field(self):
        """Unknown subfield raises ``ValueError``."""
        with self.assertRaises(ValueError):
            CpuConfig.from_dict({"vector_config": {"vlenb": 32}})


class TestCpuConfigMmrs(unittest.TestCase):
    """MMR helpers on :class:`riescue.dtest_framework.config.CpuConfig`."""

    DRAM = {"dram0": {"address": "0x8000_0000", "size": "0x1000_0000"}}

    def _cfg(self, io, mmrs):
        return CpuConfig.from_dict({"mmap": {"dram": self.DRAM, "io": io}, "mmrs": mmrs})

    def test_addresses_add_trace_cfg_base(self):
        """Offsets are added to the trace_cfg range address; hex strings and ints both parse."""
        cfg = self._cfg({"trace_cfg": {"address": "0x4200_0000", "size": "0x10_0000"}}, {"a": "0x1234", "b": 0x10})
        self.assertEqual(cfg.mmr_addresses(), {"a": 0x4200_1234, "b": 0x4200_0010})

    def test_trace_cfg_preferred_over_mmr_base(self):
        """trace_cfg wins when both base ranges are present."""
        io = {"mmr_base": {"address": "0x5000_0000", "size": "0x1000"}, "trace_cfg": {"address": "0x4200_0000", "size": "0x10_0000"}}
        self.assertEqual(self._cfg(io, {"a": "0x4"}).mmr_addresses(), {"a": 0x4200_0004})

    def test_mmr_base_fallback(self):
        """mmr_base is used when trace_cfg is absent."""
        self.assertEqual(self._cfg({"mmr_base": {"address": "0x5000_0000", "size": "0x1000"}}, {"a": "0x4"}).mmr_addresses(), {"a": 0x5000_0004})

    def test_no_base_range_means_no_addresses(self):
        """Without trace_cfg or mmr_base no MMR resolves."""
        cfg = CpuConfig.from_dict({"mmap": {"dram": self.DRAM}, "mmrs": {"a": "0x4"}})
        self.assertIsNone(cfg.mmr_base_range())
        self.assertEqual(cfg.mmr_addresses(), {})

    def test_mmr_equate(self):
        self.assertEqual(CpuConfig.mmr_equate("trTeControl"), "MMR_trTeControl")


class TestCpuConfigExplicitPlacementIo(unittest.TestCase):
    """``allow_explicit_placement`` on a reserved io range"""

    MMAP = {
        "dram": {"dram0": {"address": "0x8000_0000", "size": "0x1000_0000"}},
        "io": {
            "dev": {"address": "0x4000_0000", "size": "0x4_0000", "allow_explicit_placement": True, "tags": ["aia"]},
            "blocked": {"address": "0x5000_0000", "size": "0x1_0000"},
        },
    }

    def test_range_stays_reserved_and_becomes_targetable(self):
        mem = CpuConfig.from_dict({"mmap": self.MMAP}).memory
        self.assertEqual(mem.io_ranges, ())
        self.assertEqual([r.name for r in mem.reserved_ranges], ["dev", "blocked"])
        self.assertEqual([r.name for r in mem.custom_ranges], ["dev"])
        self.assertEqual([r.name for r in mem.resolve_custom_region("dev")], ["dev"])
        self.assertEqual([r.name for r in mem.resolve_custom_region("aia")], ["dev"])
        self.assertEqual(mem.resolve_custom_region("blocked"), ())
        self.assertEqual(mem.address_qualifier_of(mem.custom_ranges[0]), RV.AddressQualifiers.ADDRESS_CUSTOM)

    def test_default_adds_no_overlay(self):
        mmap = {"dram": self.MMAP["dram"], "io": {"blocked": self.MMAP["io"]["blocked"]}}
        self.assertEqual(CpuConfig.from_dict({"mmap": mmap}).memory.custom_ranges, ())

    def test_rejects_test_access(self):
        mmap = {"dram": self.MMAP["dram"], "io": {"dev": {"address": "0x4000_0000", "size": "0x1000", "test_access": True, "allow_explicit_placement": True}}}
        with self.assertRaisesRegex(ValueError, "allow_explicit_placement"):
            CpuConfig.from_dict({"mmap": mmap})

    def test_rejects_non_bool(self):
        mmap = {"dram": self.MMAP["dram"], "io": {"dev": {"address": "0x4000_0000", "size": "0x1000", "allow_explicit_placement": 1}}}
        with self.assertRaisesRegex(ValueError, "allow_explicit_placement"):
            CpuConfig.from_dict({"mmap": mmap})

    def test_rejects_custom_name_clash(self):
        mmap = dict(self.MMAP, custom={"dev": {"address": "0x6000_0000", "size": "0x1000"}})
        with self.assertRaisesRegex(ValueError, "clashes"):
            CpuConfig.from_dict({"mmap": mmap})

    def test_rejects_pma_fixed_name_clash(self):
        dram = dict(self.MMAP["dram"], dev={"address": "0x1_0000_0000", "size": "0x1_0000", "pma_randomization": False})
        with self.assertRaisesRegex(ValueError, "clashes"):
            CpuConfig.from_dict({"mmap": dict(self.MMAP, dram=dram)})
