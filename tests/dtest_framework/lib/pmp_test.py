# SPDX-FileCopyrightText: © 2025 Tenstorrent AI ULC
# SPDX-License-Identifier: Apache-2.0

import unittest

import riescue.lib.enums as RV
from riescue.dtest_framework.lib.pmp import PmpRegisters, PmpRegion, PmpCfg, PmpAddr, PmpInfo, RiscvPmpAddressMatchingModes


class PmpTest(unittest.TestCase):
    """
    Test the PMP module.
    """

    def test_pmp_region_napot(self):
        "Tests a PMP range that is NAPOT"
        start = 0x8000_0000
        size = 0x8000_0000
        pmp_region = PmpRegion()
        pmp_region.add_region(start, size)

        registers = pmp_region.encode()
        self.assertEqual(len(registers), 1)
        for pmp in registers:
            self.assertIsInstance(pmp.cfg, PmpCfg)
            self.assertIsInstance(pmp.addr, list)
            for addr in pmp.addr:
                self.assertIsInstance(addr, PmpAddr)
                addr_start, addr_size = addr.range()
                self.assertEqual(addr.addr_matching, RiscvPmpAddressMatchingModes.NAPOT)
                self.assertEqual(addr_start, start, f"Mismatch in start address: {start:x} != {addr_start:x}")
                self.assertEqual(addr_size, size, f"Mismatch in size: {size:x} != {addr_size:x}")

        # self.assertEqual(regs.cfg[0], 0x1F)
        # self.assertEqual(regs.addr[0], 0x80000000)
        # self.assertEqual(regs.cfg[1], 0x1F)

    def test_pmp_builder_not_napot(self):
        """
        Tests a PMP range that is not NAPOT. This should split cleanly into 2 regions
        0x8000_0000 - 0x10_0000_0000
        0x10_0000_0000 - 0x14_0000_0000
        """
        start = 0x8000_0000
        size = 0xC000_0000

        pmp_region = PmpRegion(pad_napot=False)
        pmp_region.add_region(start, size)
        registers = pmp_region.encode()
        self.assertEqual(len(registers), 1, "Expected 1 PmpRegister with 2 PmpAddr and 1 PmpCfg")
        for pmp in registers:
            self.assertIsInstance(pmp.cfg, PmpCfg)
            self.assertIsInstance(pmp.addr, list)
            self.assertEqual(len(pmp.addr), 2, "Expected 2 PmpAddr")

            pmpaddr0 = pmp.addr[0]
            pmpaddr1 = pmp.addr[1]
            addr_start, addr_size = pmpaddr0.range()
            self.assertEqual(pmpaddr0.name, "pmpaddr0")
            self.assertEqual(addr_start, 0x80000000)
            self.assertEqual(addr_size, 0x80000000)
            addr_start, addr_size = pmpaddr1.range()
            self.assertEqual(pmpaddr1.name, "pmpaddr1")
            self.assertEqual(addr_start, 0x100000000)
            self.assertEqual(addr_size, 0x40000000)

            self.assertEqual(pmp.cfg.name, "pmpcfg0")
            self.assertEqual(pmp.cfg.value, (0x1F << 8) | 0x1F, "Expected 2 NAPOT regions")

    def test_multiple_napot_regions(self):
        """
        Tests that 16 NAPOT regions for XLEN=64 generates 16 pmpaddr and 2 pmpcfg registers
        """
        one_gb = 0x4000_0000
        two_gb = 0x8000_0000
        pmp_region = PmpRegion(pad_napot=False)
        for i in range(16):
            pmp_region.add_region(two_gb + i * one_gb, one_gb)
        registers = pmp_region.encode()
        self.assertEqual(len(registers), 2, "Expected 2 PmpRegister with 1 PmpAddr and 1 PmpCfg")

        total_addr_regs = 0
        total_cfg_regs = 0
        for pmp in registers:
            self.assertIsInstance(pmp.cfg, PmpCfg)
            self.assertIsInstance(pmp.addr, list)
            self.assertEqual(len(pmp.addr), 8, "Expected 8 PmpAddr")
            total_addr_regs += len(pmp.addr)
            total_cfg_regs += 1
        self.assertEqual(total_addr_regs, 16, "Expected 16 PmpAddr")  # 16 NAPOT regions
        self.assertEqual(total_cfg_regs, 2, "Expected 2 PmpCfg")  # 2 PmpCfg

    def test_pmp_region_napot_4_byte_offset(self):
        """
        Tests a PMP range that is not NAPOT. Naturally aligned, but >= 8 bytes

        Currently raises an error because the range is not NAPOT.
        In the future the PmpBuilder can instead increase the samllest region to a size of 8 bytes
        """

        with self.assertRaises(ValueError):
            pmp_region = PmpRegion(pad_napot=False)
            pmp_region.add_region(0x8000_0000, 0x24)

    def test_pmp_region_large_range(self):
        """
        Tests a handful of large regions that are not all NAPOT
        """

        regions = [
            (0x8000_0000, 0x3_8000_0000_0000),  # 128GB, unaligneed
            (0x4_0000_0000_0000, 0x4_0000_0000_0000),  # 16GB, aligned
            (0x8_0000_0000_0000, 0x4_0000_0000_0000),  # 16GB, aligned
            (0xC_0000_0000_0000, 0x4_0000_0000_0000),  # 16GB, aligned
        ]

        pmp_region = PmpRegion(pad_napot=False)
        for start, size in regions:
            pmp_region.add_region(start, size)
        registers = pmp_region.encode()
        self.assertEqual(len(registers), 3, "Expected 3 PmpRegisters")
        for reg in registers:
            self.assertNotEqual(reg.cfg.name, "pmpcfg1", "Odd pmcfg csr names are illegal in XLEN=6")

    def test_fills_64_entries(self):
        "All 64 entries encode into the even pmpcfg0-14 on RV64"
        pmp_region = PmpRegion()
        for i in range(64):
            pmp_region.add_region(0x8000_0000 + i * 0x1000, 0x1000)
        registers = pmp_region.encode()
        self.assertEqual([r.cfg.name for r in registers], [f"pmpcfg{n}" for n in range(0, 16, 2)])
        self.assertEqual(registers[-1].addr[-1].name, "pmpaddr63")

    def test_encode_first_entry_offset(self):
        "encode(first_entry) numbers entries from first_entry and splits pmpcfg CSRs on their boundaries"
        pmp_region = PmpRegion()
        for i in range(3):
            pmp_region.add_region(0x8000_0000 + i * 0x1000, 0x1000)
        registers = pmp_region.encode(first_entry=6)
        self.assertEqual([r.cfg.name for r in registers], ["pmpcfg0", "pmpcfg2"])
        self.assertEqual([[a.name for a in r.addr] for r in registers], [["pmpaddr6", "pmpaddr7"], ["pmpaddr8"]])
        self.assertEqual(registers[0].cfg.value & 0xFFFF_FFFF_FFFF, 0)
        self.assertEqual(registers[1].cfg.value >> 8, 0)

    def test_encode_first_entry_rv32(self):
        "RV32 packs four entries per pmpcfg"
        pmp_region = PmpRegion(xlen=RV.Xlen.XLEN32)
        for i in range(2):
            pmp_region.add_region(0x8000_0000 + i * 0x1000, 0x1000)
        registers = pmp_region.encode(first_entry=3)
        self.assertEqual([r.cfg.name for r in registers], ["pmpcfg0", "pmpcfg1"])
        self.assertEqual([[a.name for a in r.addr] for r in registers], [["pmpaddr3"], ["pmpaddr4"]])

    def test_encode_layout_shared_cfg(self):
        "Two blocks in one pmpcfg CSR encode into a single register write"
        pmp_region = PmpRegion()
        pmp_region.add_region(0x8000_0000, 0x1000)
        pmp_region.add_entry(PmpInfo(pmp_name="req", pmp_address=0x9000_0000, pmp_size=0x1000, pmp_write=0))
        registers = pmp_region.encode_layout(0, 5)
        self.assertEqual([r.cfg.name for r in registers], ["pmpcfg0"])
        self.assertEqual([a.name for a in registers[0].addr], ["pmpaddr0", "pmpaddr5"])
        self.assertNotEqual(registers[0].cfg.value & 0xFF, 0)
        self.assertNotEqual((registers[0].cfg.value >> 40) & 0xFF, 0)

    def test_encode_layout_overlap_raises(self):
        "A requested and a memory-map region on the same entry is rejected"
        pmp_region = PmpRegion()
        pmp_region.add_region(0x8000_0000, 0x1000)
        pmp_region.add_entry(PmpInfo(pmp_name="req", pmp_address=0x9000_0000, pmp_size=0x1000, pmp_write=0))
        with self.assertRaises(ValueError):
            pmp_region.encode_layout(0, 0)

    def test_cfg_slot(self):
        "cfg_slot maps an entry index to its pmpcfg CSR and byte shift"
        self.assertEqual(PmpRegion.cfg_slot(62, RV.Xlen.XLEN64), ("pmpcfg14", 48))
        self.assertEqual(PmpRegion.cfg_slot(14, RV.Xlen.XLEN64), ("pmpcfg2", 48))
        self.assertEqual(PmpRegion.cfg_slot(62, RV.Xlen.XLEN32), ("pmpcfg15", 16))
        self.assertEqual(PmpRegion.cfg_slot(14, RV.Xlen.XLEN32), ("pmpcfg3", 16))


class PmpInfoTest(unittest.TestCase):
    """Requested PMP entries."""

    def test_bits(self):
        self.assertEqual(PmpInfo(pmp_read=1, pmp_write=0, pmp_execute=0).bits(), 0b001)
        self.assertEqual(PmpInfo(pmp_read=0, pmp_write=0, pmp_execute=1).bits(), 0b100)
        self.assertEqual(PmpInfo().bits(), 0b111)

    def test_write_without_read_rejected(self):
        with self.assertRaises(ValueError):
            PmpInfo(pmp_read=0, pmp_write=1)

    def test_requested_entries_encode_first(self):
        region = PmpRegion()
        region.add_region(0x8000_0000, 0x8000_0000)
        region.add_entry(PmpInfo(pmp_name="ro", pmp_address=0x9000_0000, pmp_size=0x1000, pmp_read=1, pmp_write=0, pmp_execute=0))
        self.assertEqual(len(region), 2)
        (reg,) = region.encode()
        self.assertEqual(reg.addr[0].range(), (0x9000_0000, 0x1000))
        self.assertEqual(reg.addr[1].range(), (0x8000_0000, 0x8000_0000))
        self.assertEqual(reg.cfg.value & 0xFF, 0x19)  # NAPOT | R
        self.assertEqual((reg.cfg.value >> 8) & 0xFF, 0x1F)

    def test_unaligned_entry_rejected(self):
        with self.assertRaises(ValueError):
            PmpRegion().add_entry(PmpInfo(pmp_name="bad", pmp_address=0x9000_0800, pmp_size=0x1000))


class PmpGranuleTest(unittest.TestCase):
    """Implementation PMP grain (2^(G+2) bytes)."""

    def test_na4_entry_encodes_as_na4(self):
        region = PmpRegion()
        region.add_entry(PmpInfo(pmp_name="w", pmp_address=0x9000_0004, pmp_size=4, pmp_read=1, pmp_write=0, pmp_execute=0))
        (reg,) = region.encode()
        self.assertEqual(reg.addr[0].address, 0x9000_0004 >> 2)
        self.assertEqual(reg.addr[0].range(), (0x9000_0004, 4))
        self.assertEqual(reg.cfg.value & 0xFF, 0x11)  # NA4 | R

    def test_napot_8_bytes(self):
        region = PmpRegion()
        region.add_entry(PmpInfo(pmp_name="d", pmp_address=0x9000_0008, pmp_size=8))
        (reg,) = region.encode()
        self.assertEqual(reg.addr[0].range(), (0x9000_0008, 8))

    def test_na4_needs_grain_4(self):
        region = PmpRegion(granule=8)
        with self.assertRaises(ValueError):
            region.add_entry(PmpInfo(pmp_name="w", pmp_address=0x9000_0004, pmp_size=4))
        region.add_entry(PmpInfo(pmp_name="d", pmp_address=0x9000_0008, pmp_size=8))

    def test_grain_rejects_finer_napot(self):
        region = PmpRegion(granule=0x1000)
        self.assertEqual(region.min_napot, 0x1000)
        self.assertEqual(region.min_region(), 0x1000)
        with self.assertRaises(ValueError):
            region.add_entry(PmpInfo(pmp_name="s", pmp_address=0x9000_0000, pmp_size=0x800))
        region.add_entry(PmpInfo(pmp_name="p", pmp_address=0x9000_0000, pmp_size=0x1000))

    def test_min_region(self):
        self.assertEqual(PmpRegion().min_region(), 4)
        self.assertEqual(PmpRegion(granule=8).min_region(), 8)
        self.assertEqual(PmpRegion(granule=16).min_region(), 16)

    def test_bad_granule(self):
        for bad in (0, 2, 12):
            with self.assertRaises(ValueError):
                PmpRegion(granule=bad)

    def test_napot_cover_min_size(self):
        self.assertEqual(PmpRegion.napot_cover(0x1000, 0x3000, 0x1000), [(0x1000, 0x1000), (0x2000, 0x2000)])
        with self.assertRaises(ValueError):
            PmpRegion.napot_cover(0x800, 0x1000, 0x1000)

    def test_memory_map_pad_respects_grain(self):
        region = PmpRegion(granule=0x1000)
        region.add_region(0, 0x10)
        (reg,) = region.encode()
        self.assertEqual(reg.addr[0].range(), (0, 0x1000))

    def test_secure_offset_among_memory_map_entries(self):
        "The secure region's position among the memory-map entries does not depend on the requested entries"
        region = PmpRegion()
        region.add_region(0, 0x4_0000_0000_0000)
        region.add_region(0x4_0000_0000_0000, 0x4_0000_0000_0000, secure=True)
        self.assertEqual(region.secure_offset(), 1)
        region.add_entry(PmpInfo(pmp_name="req", pmp_address=0x9000_0000, pmp_size=0x1000, pmp_read=0, pmp_write=0))
        self.assertEqual(region.secure_offset(), 1)

    def test_secure_offset_none_without_secure_region(self):
        region = PmpRegion()
        region.add_region(0x8000_0000, 0x8000_0000)
        self.assertIsNone(region.secure_offset())
