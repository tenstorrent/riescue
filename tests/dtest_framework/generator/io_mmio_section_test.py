# SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC
# SPDX-License-Identifier: Apache-2.0

import tempfile
import unittest
from pathlib import Path

import riescue.lib.enums as RV
from riescue.dtest_framework.generator.generator import Generator
from riescue.dtest_framework.generator.pt_request_builder import build_page_tables
from riescue.lib.rand import RandNum
from tests.dtest_framework.generator.pma_integration_test import GeneratorFixture


class MmioPageMappingTest(GeneratorFixture):
    """APLIC/IMSIC windows are identity-mapped leaves, and stay out of the linker script.

    The pages carry no ELF payload. An empty output section per page is what lld
    groups into a file-backed PT_LOAD over the register window.
    """

    def test_mmio_windows_map_without_linker_sections(self):
        self.featmgr.paging_mode = RV.RiscvPagingModes.SV39
        self.featmgr.priv_mode = RV.RiscvPrivileges.SUPER
        self.featmgr.supported_priv_modes = [RV.RiscvPrivileges.MACHINE, RV.RiscvPrivileges.SUPER]
        self.featmgr.more_os_pages = False
        self.featmgr.uses_link_sections.return_value = False
        self.featmgr.secure_mode = False
        self.featmgr.secure_pt_probability = 0
        self.featmgr.secure_access_probability = 0
        self.featmgr.pbmt_ncio = False
        self.featmgr.all_4kb_pages = False
        self.featmgr.svadu = False
        self.featmgr.private_maps = False
        self.featmgr.reserve_partial_phys_memory = False
        self.featmgr.num_cpus = 2
        self.featmgr.get_hart_ids.return_value = [0, 1]
        self.featmgr.io_htif_addr = 0x70000000
        self.featmgr.io_maplic_addr = 0x10800000
        self.featmgr.io_maplic_size = 0x3000
        self.featmgr.io_saplic_addr = 0x20800000
        self.featmgr.io_saplic_size = 0x2000
        self.featmgr.io_imsic_mfile_addr = 0x24000000
        self.featmgr.io_imsic_mfile_stride = 0x1000
        self.featmgr.io_imsic_sfile_addr = 0x28000000
        self.featmgr.io_imsic_sfile_stride = 0x2000
        self.featmgr.debug_mode = False
        self.featmgr.debug_rom_address = None
        self.featmgr.debug_rom_data_address = None
        self.featmgr.debug_rom_size = None

        gen = Generator(self.rng, self.pool, self.featmgr)
        for section in ("io_htif", "maplic", "saplic", "imsic_mfile", "imsic_sfile"):
            gen.handle_sections(section)

        by_name = {spec.name: spec for spec in self.pool.section_specs}
        self.assertFalse(by_name["io_htif"].skip_linker)
        expected = {
            "maplic_0": 0x10800000,
            "maplic_1": 0x10801000,
            "maplic_2": 0x10802000,
            "saplic_0": 0x20800000,
            "saplic_1": 0x20801000,
            "imsic_mfile_0": 0x24000000,
            "imsic_mfile_1": 0x24001000,
            "imsic_sfile_0": 0x28000000,
            "imsic_sfile_1": 0x28002000,
        }
        for name, addr in expected.items():
            spec = by_name[name]
            self.assertTrue(spec.skip_linker, name)
            self.assertTrue(spec.identity, name)
            self.assertEqual(spec.phys.exact, addr)

        gen.add_page_maps()
        result, translation = build_page_tables(self.pool, self.featmgr, RandNum(seed=1))
        gen._readback_allocation(result, translation)

        sections = self.pool.get_sections()
        self.assertIn("io_htif", sections)
        for name in expected:
            self.assertNotIn(name, sections)
            page = next(page for page, names in translation.page_names.items() if names[0] == name)
            va, pa = result.address_of(page)
            self.assertEqual(va, expected[name])
            self.assertEqual(pa, expected[name])
            self.assertEqual(self.pool.get_random_addr(name).address, expected[name])

        with tempfile.TemporaryDirectory() as tmp:
            ld_path = Path(tmp) / "mmio.ld"
            gen.writer.create_linker_script(ld_path)
            script = ld_path.read_text()
        self.assertIn(".io_htif", script)
        for name in expected:
            self.assertNotIn(f".{name}", script)


if __name__ == "__main__":
    unittest.main()
