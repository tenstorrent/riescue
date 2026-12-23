# SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC
# SPDX-License-Identifier: Apache-2.0

import dataclasses
import re
import unittest

from riescue.dtest_framework.config import FeatMgr
import riescue.lib.enums as RV
from riescue.dtest_framework.page_maps import MAP_HS, MAP_HYP, MAP_OS, MapRole, MapStage, PageMapInfo
from riescue.dtest_framework.pool import Pool
from riescue.dtest_framework.runtime import Runtime
from riescue.dtest_framework.runtime.loader import Loader
from riescue.dtest_framework.lib.pma.attrs import PmaAttrs
from riescue.dtest_framework.lib.pma.entries import EntryKind, PmaEntries
from riescue.dtest_framework.parser import PmaInfo
from riescue.dtest_framework.lib.pma.tt_pmacfg import tt_entries
from riescue.dtest_framework.lib.pmp import PmpInfo
from riescue.lib.feature_discovery import FeatureDiscovery
from riescue.lib.rand import RandNum
from riescue.riemap.memory import CustomRange


def _program_memory_map(loader: Loader) -> None:
    loader.featmgr.memory = dataclasses.replace(loader.featmgr.memory, custom_ranges=(CustomRange(start=0x6000_0000, size=0x1000, name="window"),))


def _catchall_writes(code: str) -> list[str]:
    return re.findall(r"li t0, 0x1FFFFFFFFFFFF\s+csrw (pmpaddr\d+)", code)


def _group(pattern: str, text: str) -> str:
    m = re.search(pattern, text)
    assert m is not None, f"{pattern!r} not found"
    return m.group(1)


def make_loader(s: bool = True, h: bool = True, pma: bool = False, pmp: bool = False, paging: bool = False) -> Loader:
    sv39 = RV.RiscvPagingModes.SV39
    featmgr = FeatMgr(needs_pma=pma, setup_pmp=pmp, paging_mode=sv39 if paging else RV.RiscvPagingModes.DISABLE, paging_g_mode=sv39 if paging else RV.RiscvPagingModes.DISABLE)
    features = FeatureDiscovery({ext: {"supported": True, "enabled": True, "randomize": 0} for ext, on in (("s", s), ("h", h)) if on})
    featmgr.feature = features
    featmgr.cpu_config = dataclasses.replace(featmgr.cpu_config, features=features)
    featmgr.pma_entries = tt_entries()
    pool = Pool()
    if paging:
        pool.add_page_map(PageMapInfo(name=MAP_OS, paging_mode=sv39, sptbr=0x8000_0000, role=MapRole.RUNTIME, gstage=MAP_HYP))
        pool.add_page_map(PageMapInfo(name=MAP_HYP, paging_mode=sv39, sptbr=0x8000_0000, stage=MapStage.G, role=MapRole.DEFAULT_G))
    if pma:
        pool.pma_regions.add_region(0x8000_0000, 0x1000, PmaAttrs())
    if pmp:
        pool.pmp_regions.add_region(0x8000_0000, 0x1000)
    runtime = Runtime(rng=RandNum(seed=42), pool=pool, featmgr=featmgr)
    loader = runtime._modules["loader"]
    assert isinstance(loader, Loader)
    return loader


class LoaderPmaPmpFenceTest(unittest.TestCase):
    """PMP/PMA writes are followed by sfence.vma (S) and hfence.gvma (H)."""

    def test_fences_follow_pma_and_pmp_setup(self):
        loader = make_loader(pma=True, pmp=True)
        code = loader.initialize_runtime()
        self.assertIn(loader.setup_pma() + loader.setup_pmp() + loader.pma_pmp_fences(), code)
        self.assertLess(code.index("sfence.vma x0, x0"), code.index("hfence.gvma x0, x0"))
        self.assertEqual(code.count("sfence.vma x0, x0"), 1)

    def test_hardwired_map_window_takes_no_entry(self):
        loader = make_loader(pma=True)
        loader.featmgr.pma_entries = PmaEntries.hardwired()
        loader.pool.pma_regions.add_entry(PmaInfo(pma_name="pma_window", pma_address=0x9000_0000, pma_size=0x1000, attrs=PmaAttrs(), kind=EntryKind.MEMORY_MAP))
        self.assertEqual(loader.setup_pma().strip(), "")

    def test_pma_only_fences(self):
        code = make_loader(pma=True).initialize_runtime()
        self.assertIn("sfence.vma x0, x0", code)
        self.assertIn("hfence.gvma x0, x0", code)

    def test_pmp_only_fences(self):
        code = make_loader(pmp=True).initialize_runtime()
        self.assertLess(code.rindex("csrw pmpcfg14"), code.index("sfence.vma x0, x0"))

    def test_no_hfence_without_h(self):
        code = make_loader(h=False, pma=True, pmp=True).initialize_runtime()
        self.assertIn("sfence.vma x0, x0", code)
        self.assertNotIn("hfence.gvma", code)

    def test_no_fences_without_s(self):
        code = make_loader(s=False, h=False, pma=True, pmp=True).initialize_runtime()
        self.assertNotIn("sfence.vma", code)
        self.assertNotIn("hfence.gvma", code)

    def test_no_fences_without_pma_pmp_setup(self):
        code = make_loader().initialize_runtime()
        self.assertNotIn("sfence.vma x0, x0", code)
        self.assertNotIn("hfence.gvma x0, x0", code)


class LoaderTranslationFenceTest(unittest.TestCase):
    """Writes to satp, hgatp and vsatp are followed by sfence.vma, hfence.gvma and hfence.vvma."""

    def test_satp_write_is_followed_by_sfence_vma(self):
        code = make_loader(paging=True).enable_paging()
        self.assertRegex(code, r"csrw satp, x1\s+sfence\.vma x0, x0")

    def test_hgatp_write_is_followed_by_hfence_gvma(self):
        code = make_loader(paging=True).setup_hypervisor()
        self.assertRegex(code, r"csrw hgatp, t0\s+hfence\.gvma x0, x0")

    def test_vsatp_write_is_followed_by_hfence_vvma(self):
        code = make_loader(paging=True).setup_hypervisor()
        self.assertRegex(code, r"csrw vsatp, t0\s+hfence\.vvma x0, x0")


class LoaderPmpCatchallTest(unittest.TestCase):
    """PMP catchalls land on the last implemented entries, below every region entry."""

    def test_defaults_on_with_64_entries(self):
        featmgr = FeatMgr()
        self.assertTrue(featmgr.setup_pmp)
        self.assertTrue(featmgr.pmp_catchall)
        self.assertEqual(featmgr.num_pmp_entries, 64)

    def test_catchall_at_62_63(self):
        loader = make_loader(pmp=True)
        loader.featmgr.pmp_catchall = True
        code = loader.setup_pmp()
        self.assertIn("csrw pmpaddr62, t0", code)
        self.assertIn("csrw pmpaddr63, t0", code)
        self.assertIn("csrr t1, pmpcfg14", code)
        self.assertIn("li t0, 0x1f1f000000000000", code)
        self.assertNotIn("pmpaddr14", code)

    def test_catchall_tracks_num_pmp_entries(self):
        loader = make_loader(pmp=True)
        loader.featmgr.pmp_catchall = True
        loader.featmgr.num_pmp_entries = 16
        code = loader.setup_pmp()
        self.assertIn("csrw pmpaddr14, t0", code)
        self.assertIn("csrw pmpaddr15, t0", code)
        self.assertIn("csrr t1, pmpcfg2", code)

    def test_catchall_with_8_entries(self):
        loader = make_loader(pmp=True)
        loader.featmgr.pmp_catchall = True
        loader.featmgr.num_pmp_entries = 8
        code = loader.setup_pmp()
        self.assertEqual(_catchall_writes(code), ["pmpaddr6", "pmpaddr7"])
        self.assertIn("csrr t1, pmpcfg0", code)
        self.assertIn("li t0, 0x1f1f000000000000", code)

    def test_catchall_off_keeps_last_entry_catchall(self):
        loader = make_loader(pmp=True)
        loader.featmgr.pmp_catchall = False
        code = loader.setup_pmp()
        self.assertEqual(_catchall_writes(code), ["pmpaddr63"])
        self.assertIn("csrr t1, pmpcfg14", code)
        self.assertIn("li t0, 0x1f00000000000000", code)

    def test_secure_mode_keeps_last_entry_catchall(self):
        loader = make_loader(pmp=True)
        loader.featmgr.secure_mode = RV.RiscvSecureModes.SECURE
        self.assertEqual(_catchall_writes(loader.setup_pmp()), ["pmpaddr63"])

    def test_regions_pack_under_catchalls(self):
        loader = make_loader(pmp=True)
        _program_memory_map(loader)
        loader.featmgr.pmp_catchall = True
        code = loader.setup_pmp()
        self.assertIn("csrw pmpaddr61, t0", code)
        self.assertNotRegex(code, r"pmpaddr[0-9]\b|pmpcfg0\b")

    def test_low_entries_left_free_for_tests(self):
        loader = make_loader(pmp=True)
        _program_memory_map(loader)
        loader.featmgr.pmp_catchall = False
        for i in range(8):
            loader.pool.pmp_regions.add_region(0x9000_0000 + i * 0x1000, 0x1000)
        code = loader.setup_pmp()
        region_writes = sorted({int(n) for n in re.findall(r"csrw pmpaddr(\d+), t0", code)} - {63})
        self.assertEqual(region_writes, list(range(63 - len(loader.pool.pmp_regions), 63)))
        self.assertEqual(_catchall_writes(code), ["pmpaddr63"])

    def test_last_entry_reserved_with_catchall_off(self):
        loader = make_loader(pmp=True)
        _program_memory_map(loader)
        loader.featmgr.pmp_catchall = False
        loader.featmgr.num_pmp_entries = 16
        for i in range(15):
            loader.pool.pmp_regions.add_region(0x9000_0000 + i * 0x1000, 0x1000)
        with self.assertRaises(ValueError):
            loader.setup_pmp()

    def test_memory_map_skipped_without_secure_or_custom_ranges(self):
        loader = make_loader(pmp=True)
        for i in range(8):
            loader.pool.pmp_regions.add_region(0x9000_0000 + i * 0x1000, 0x1000)
        code = loader.setup_pmp()
        self.assertEqual(sorted(set(re.findall(r"csrw (pmpaddr\d+), t0", code))), ["pmpaddr62", "pmpaddr63"])

    def test_memory_map_from_entry_0_in_secure_mode(self):
        loader = make_loader(pmp=True)
        loader.featmgr.secure_mode = RV.RiscvSecureModes.SECURE
        code = loader.setup_pmp()
        self.assertIn("csrw pmpaddr0, t0", code)
        self.assertEqual(_catchall_writes(code), ["pmpaddr63"])

    def test_requested_regions_programmed_without_memory_map(self):
        loader = make_loader(pmp=True)
        loader.featmgr.pmp_catchall = False
        loader.pool.pmp_regions.add_entry(PmpInfo(pmp_name="req", pmp_address=0xA000_0000, pmp_size=0x1000, pmp_write=0))
        code = loader.setup_pmp()
        self.assertEqual(sorted(set(re.findall(r"csrw (pmpaddr\d+), t0", code))), ["pmpaddr0", "pmpaddr63"])
        self.assertEqual(_catchall_writes(code), ["pmpaddr63"])

    def test_requested_from_entry_0_memory_map_under_catchalls(self):
        loader = make_loader(pmp=True)
        loader.featmgr.pmp_catchall = False
        _program_memory_map(loader)
        loader.pool.pmp_regions.add_entry(PmpInfo(pmp_name="req", pmp_address=0xA000_0000, pmp_size=0x1000, pmp_write=0))
        code = loader.setup_pmp()
        self.assertEqual(sorted({int(n) for n in re.findall(r"csrw pmpaddr(\d+), t0", code)}), [0, 62, 63])
        self.assertIn("csrw pmpcfg0, t0", code)

    def test_regions_overflowing_catchall_slots_raise(self):
        loader = make_loader(pmp=True)
        _program_memory_map(loader)
        loader.featmgr.pmp_catchall = True
        loader.featmgr.num_pmp_entries = 16
        for i in range(14):
            loader.pool.pmp_regions.add_region(0x9000_0000 + i * 0x1000, 0x1000)
        with self.assertRaises(ValueError):
            loader.setup_pmp()


class LoaderAtpTest(unittest.TestCase):
    """satp/vsatp ASID sits in 59:44, hgatp VMID in 57:44."""

    def test_loader_csr_writes(self):
        loader = make_loader(paging=True)
        satp = int(_group(r"li x1, 0x([0-9a-f]+)\s+csrw satp", loader.enable_paging()), 16)
        code = loader.setup_hypervisor()
        hgatp = int(_group(r"li t0, (\d+)\s+csrw hgatp", code))
        vsatp = int(_group(r"li t0, (\d+)\s+csrw vsatp", code))
        for val in (satp, hgatp, vsatp):
            self.assertEqual(val >> 60, 8)
            self.assertEqual(val & ((1 << 44) - 1), 0x80000)
        self.assertEqual((hgatp >> 58) & 0x3, 0)
        self.assertLess((vsatp >> 44) & 0xFFFF, 2**9)


class LoaderHsMirrorTest(unittest.TestCase):
    """HS satp walks the HS mirror whenever it exists, including under a bare VS stage."""

    def _loader(self, vs_mode):
        loader = make_loader(paging=True)
        loader.paging_mode = vs_mode
        loader.featmgr.paging_mode = vs_mode
        loader.pool.add_page_map(PageMapInfo(name=MAP_HS, paging_mode=RV.RiscvPagingModes.SV48, sptbr=0x9000_0000, stage=MapStage.HS, role=MapRole.HS_MIRROR))
        return loader

    def _satp(self, code):
        return int(_group(r"li x1, 0x([0-9a-f]+)\s+csrw satp", code), 16)

    def test_satp_is_the_mirror(self):
        for vs_mode in (RV.RiscvPagingModes.SV39, RV.RiscvPagingModes.DISABLE):
            with self.subTest(vs_mode=vs_mode):
                code = self._loader(vs_mode).initialize_runtime()
                satp = self._satp(code)
                self.assertEqual((satp >> 60, satp & ((1 << 44) - 1)), (9, 0x90000))

    def test_no_mirror_uses_the_runtime_map(self):
        self.assertEqual(self._satp(make_loader(paging=True).enable_paging()) & ((1 << 44) - 1), 0x80000)


if __name__ == "__main__":
    unittest.main()


class LoaderSecureModeSwidTest(unittest.TestCase):
    "The loader writes featmgr.swid_init to matp (0x7c7) in secure mode, and touches matp only then."

    def _code(self, **featmgr_kwargs) -> str:
        loader = Runtime(rng=RandNum(seed=42), pool=Pool(), featmgr=FeatMgr(**featmgr_kwargs))._modules["loader"]
        assert isinstance(loader, Loader)
        return loader.setup_secure_mode()

    def test_writes_swid(self):
        for swid in RV.RiscvSwid:
            with self.subTest(swid=swid):
                code = self._code(secure_mode=RV.RiscvSecureModes.SECURE, swid_init=swid)
                self.assertRegex(code, rf"li t0, {swid.value}\s+csrw 0x7c7, t0")

    def test_no_matp_write_outside_secure_mode(self):
        loader = Runtime(rng=RandNum(seed=42), pool=Pool(), featmgr=FeatMgr())._modules["loader"]
        self.assertNotIn("loader__setup_secure_mode", loader.generate())


class LoaderMpSyncTest(unittest.TestCase):
    "With MP on, every hart meets at one barrier at loader exit; the schedulers decide any later syncs."

    def _loader(self, **featmgr_kwargs) -> Loader:
        loader = Runtime(rng=RandNum(seed=42), pool=Pool(), featmgr=FeatMgr(**featmgr_kwargs))._modules["loader"]
        assert isinstance(loader, Loader)
        return loader

    def test_single_hart_has_no_barrier(self):
        self.assertNotIn("loader__sync", self._loader().generate())

    def test_mp_barrier_right_before_scheduler(self):
        for mode in (RV.RiscvMPMode.MP_PARALLEL, RV.RiscvMPMode.MP_SIMULTANEOUS):
            with self.subTest(mode=mode):
                code = self._loader(num_cpus=2, mp=RV.RiscvMPEnablement.MP_ON, mp_mode=mode).generate()
                self.assertLess(code.index("loader__done:"), code.index("li a0, barrier_lock_pa"))
                self.assertLess(code.index("li a0, barrier_lock_pa"), code.index("j scheduler__init"))


class LoaderSecurePmpEquatesTest(unittest.TestCase):
    """In secure mode the loader names the secure region's PMP entry, which moves with the requested entries."""

    def _loader(self, requested: int) -> Loader:
        loader = make_loader()
        loader.featmgr.secure_mode = RV.RiscvSecureModes.SECURE
        loader.pool.pmp_regions.add_region(0, 0x4_0000_0000_0000)
        loader.pool.pmp_regions.add_region(0x4_0000_0000_0000, 0x4_0000_0000_0000, secure=True)
        for i in range(requested):
            loader.pool.pmp_regions.add_entry(PmpInfo(pmp_name=f"req{i}", pmp_address=0x9000_0000 + i * 0x1000, pmp_size=0x1000, pmp_read=0, pmp_write=0))
        return loader

    def _equates(self, loader: Loader) -> str:
        "Equates as the generator emits them: after the loader code"
        loader.setup_pmp()
        return loader.generate_equates()

    def test_secure_entry_1_without_requested(self):
        equates = self._equates(self._loader(0))
        self.assertIn(".equ pmpaddr_secure, 0x3b1", equates)
        self.assertIn(".equ pmpcfg_secure, 0x3a0", equates)
        self.assertIn(".equ pmpcfg_secure_byte, 0xff00", equates)
        # only the layout is named, not the entry index or a permission value
        self.assertNotIn("pmp_secure_entry", equates)
        self.assertNotIn("rwx_napot", equates)

    def test_secure_entry_shifts_with_requested(self):
        loader = self._loader(1)
        code = loader.setup_pmp()
        equates = loader.generate_equates()
        self.assertIn(".equ pmpaddr_secure, 0x3b2", equates)
        self.assertIn(".equ pmpcfg_secure_byte, 0xff0000", equates)
        # the loader programs the secure region on the entry the equates name
        self.assertIn("csrw pmpaddr2, t0", code)

    def test_secure_entry_in_second_pmpcfg(self):
        equates = self._equates(self._loader(7))
        self.assertIn(".equ pmpaddr_secure, 0x3b8", equates)
        self.assertIn(".equ pmpcfg_secure, 0x3a2", equates)
        self.assertIn(".equ pmpcfg_secure_byte, 0xff", equates)

    def test_no_secure_equates_without_secure_region(self):
        loader = make_loader()
        loader.featmgr.secure_mode = RV.RiscvSecureModes.NON_SECURE
        loader.pool.pmp_regions.add_region(0x8000_0000, 0x8000_0000)
        self.assertNotIn("pmpaddr_secure", self._equates(loader))


class LoaderWysiwygBigEndianTest(unittest.TestCase):
    "--big_endian assembles data big-endian, so the wysiwyg loader must also set mstatus.MBE/SBE/UBE."

    def _code(self, **featmgr_kwargs) -> str:
        loader = Runtime(rng=RandNum(seed=42), pool=Pool(), featmgr=FeatMgr(wysiwyg=True, **featmgr_kwargs))._modules["loader"]
        assert isinstance(loader, Loader)
        return loader.generate()

    def test_big_endian_sets_mstatus_be_bits(self):
        code = self._code(big_endian=True)
        self.assertRegex(code, r"li t0, 0x0000003000000040\s+csrrs t0, mstatus, t0")
        self.assertLess(code.index("set_mstatus_bigendian:"), code.index("loader__done:"))

    def test_little_endian_leaves_mstatus_alone(self):
        self.assertNotIn("set_mstatus_bigendian", self._code())
