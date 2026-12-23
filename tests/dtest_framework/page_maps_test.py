# SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC
# SPDX-License-Identifier: Apache-2.0

import unittest
from types import SimpleNamespace

import riescue.lib.enums as RV
from riescue.dtest_framework.page_maps import ASID_BITS, MAP_HS, MAP_HYP, MAP_OS, VMID_BITS, MapRole, MapStage, PageMapInfo, atp_value, declare_page_maps
from riescue.dtest_framework.parser import ParsedPageMap
from riescue.dtest_framework.pool import Pool

SV39 = RV.RiscvPagingModes.SV39
SV48 = RV.RiscvPagingModes.SV48
SV57 = RV.RiscvPagingModes.SV57
BARE = RV.RiscvPagingModes.DISABLE
VIRT = RV.RiscvTestEnv.TEST_ENV_VIRTUALIZED
BARE_METAL = RV.RiscvTestEnv.TEST_ENV_BARE_METAL


def _fm(env=BARE_METAL, paging=SV39, paging_g=BARE, arch=RV.RiscvBaseArch.ARCH_RV64I):
    xlen = RV.Xlen.XLEN32 if arch == RV.RiscvBaseArch.ARCH_RV32I else RV.Xlen.XLEN64
    return SimpleNamespace(env=env, paging_mode=paging, paging_g_mode=paging_g, arch=arch, xlen=xlen)


def _declare(fm, *parsed, referenced=()):
    maps = declare_page_maps(fm, {p.name: p for p in parsed}, referenced)
    return {m.name: m for m in maps}


class DeclarePageMapsTest(unittest.TestCase):
    def test_non_virtualized(self):
        maps = _declare(_fm())
        self.assertEqual(list(maps), [MAP_OS])
        os_map = maps[MAP_OS]
        self.assertEqual((os_map.stage, os_map.role, os_map.gstage, os_map.paging_mode), (MapStage.FIRST, MapRole.RUNTIME, None, SV39))
        self.assertEqual(os_map.root_csr(virtualized=False), "satp")

    def test_virtualized_vs_and_g(self):
        maps = _declare(_fm(VIRT, SV39, SV48))
        self.assertEqual(list(maps), [MAP_OS, MAP_HYP, MAP_HS])
        hyp = maps[MAP_HYP]
        self.assertEqual((hyp.stage, hyp.role, hyp.paging_mode), (MapStage.G, MapRole.DEFAULT_G, SV48))
        self.assertEqual(maps[MAP_OS].gstage, MAP_HYP)
        self.assertEqual(maps[MAP_OS].root_csr(virtualized=True), "vsatp")
        self.assertEqual(hyp.root_csr(virtualized=True), "hgatp")

    def test_bare_vs(self):
        maps = _declare(_fm(VIRT, BARE, SV39))
        self.assertEqual(maps[MAP_HYP].paging_mode, SV39)
        self.assertEqual(maps[MAP_OS].gstage, MAP_HYP)

    def test_bare_g(self):
        maps = _declare(_fm(VIRT, SV39, BARE))
        self.assertEqual(list(maps), [MAP_OS])
        self.assertIsNone(maps[MAP_OS].gstage)

    def test_both_bare_declares_disabled_default_g(self):
        maps = _declare(_fm(VIRT, BARE, BARE))
        self.assertEqual(maps[MAP_HYP].paging_mode, BARE)
        self.assertIsNone(maps[MAP_OS].gstage)

    def test_hs_mirror_matrix(self):
        # (vs mode, g mode) -> HS satp mode; None: no mirror
        cases = {
            (SV39, SV48): SV39,
            (SV48, SV39): SV48,
            (SV57, SV57): SV57,
            (BARE, SV39): SV39,
            (BARE, SV48): SV48,
            (BARE, SV57): SV57,
            (SV39, BARE): None,
            (BARE, BARE): None,
        }
        for (vs, g), want in cases.items():
            with self.subTest(vs=vs, g=g):
                maps = _declare(_fm(VIRT, vs, g))
                if want is None:
                    self.assertNotIn(MAP_HS, maps)
                    continue
                hs = maps[MAP_HS]
                self.assertEqual((hs.stage, hs.role, hs.paging_mode, hs.gstage), (MapStage.HS, MapRole.HS_MIRROR, want, None))
                self.assertTrue(hs.is_os_shared)
                self.assertEqual(hs.root_csr(virtualized=True), "satp")
        for vs in (SV39, BARE):
            self.assertNotIn(MAP_HS, _declare(_fm(BARE_METAL, vs, SV39)))

    def test_hs_mirror_follows_redeclared_runtime_mode(self):
        maps = _declare(_fm(VIRT, SV39, SV39), ParsedPageMap(name=MAP_OS, mode="sv57"))
        self.assertEqual(maps[MAP_HS].paging_mode, SV57)

    def test_hs_mirror_bare_vs_uses_bound_g_map(self):
        maps = _declare(_fm(VIRT, BARE, SV39), ParsedPageMap(name="g1", stage="g", mode="sv57x4"), ParsedPageMap(name=MAP_OS, gstage="g1"))
        self.assertEqual(maps[MAP_HS].paging_mode, SV57)

    def test_hs_mirror_takes_no_pages(self):
        for fm in (_fm(VIRT, SV39, SV39), _fm()):
            with self.assertRaisesRegex(ValueError, "HS mirror"):
                _declare(fm, referenced=[MAP_HS])
            with self.assertRaisesRegex(ValueError, "reserved"):
                _declare(fm, ParsedPageMap(name=MAP_HS))

    def test_user_maps_and_binding(self):
        fm = _fm(VIRT, SV39, SV48)
        maps = _declare(
            fm,
            ParsedPageMap(name="g1", stage="g", mode="sv57x4"),
            ParsedPageMap(name="g2", stage="g"),
            ParsedPageMap(name="vs1", gstage="g1"),
            ParsedPageMap(name="vs2", mode="sv48"),
        )
        self.assertEqual((maps["g1"].stage, maps["g1"].role, maps["g1"].paging_mode), (MapStage.G, MapRole.USER, SV57))
        self.assertEqual(maps["g2"].paging_mode, SV48)
        self.assertEqual((maps["vs1"].gstage, maps["vs1"].paging_mode), ("g1", SV39))
        self.assertEqual((maps["vs2"].gstage, maps["vs2"].paging_mode), (MAP_HYP, SV48))
        self.assertTrue(maps["g1"].is_os_shared)
        self.assertFalse(maps["vs1"].is_os_shared)

    def test_g_mode_without_x4(self):
        maps = _declare(_fm(VIRT, SV39, SV39), ParsedPageMap(name="g1", stage="g", mode="sv48"))
        self.assertEqual(maps["g1"].paging_mode, SV48)

    def test_referenced_only_maps(self):
        maps = _declare(_fm(), referenced=[MAP_OS, "map_a"])
        self.assertEqual(list(maps), [MAP_OS, "map_a"])
        self.assertEqual((maps["map_a"].stage, maps["map_a"].role, maps["map_a"].paging_mode), (MapStage.FIRST, MapRole.USER, SV39))

    def test_g_maps_and_gstage_need_virtualized(self):
        for parsed in (ParsedPageMap(name="g1", stage="g"), ParsedPageMap(name="vs1", gstage="map_hyp")):
            with self.assertRaisesRegex(ValueError, "need a virtualized test"):
                _declare(_fm(), parsed)

    def test_gstage_off_drops_binding(self):
        maps = _declare(_fm(VIRT, SV39, BARE), ParsedPageMap(name="g1", stage="g"), ParsedPageMap(name="vs1", gstage="g1"))
        self.assertIsNone(maps["vs1"].gstage)
        self.assertEqual(maps["g1"].paging_mode, BARE)

    def test_gstage_must_name_a_g_map(self):
        fm = _fm(VIRT, SV39, SV39)
        with self.assertRaisesRegex(ValueError, "does not name a G map"):
            _declare(fm, ParsedPageMap(name="vs1", gstage="nope"))
        with self.assertRaisesRegex(ValueError, "does not name a G map"):
            _declare(fm, ParsedPageMap(name="vs0"), ParsedPageMap(name="vs1", gstage="vs0"))

    def test_g_map_in_page_maps_is_an_error(self):
        fm = _fm(VIRT, SV39, SV39)
        with self.assertRaisesRegex(ValueError, "only first-stage maps take pages"):
            _declare(fm, referenced=[MAP_HYP])
        with self.assertRaisesRegex(ValueError, "only first-stage maps take pages"):
            _declare(fm, ParsedPageMap(name="g1", stage="g"), referenced=["g1"])

    def test_x4_mode_needs_g_stage(self):
        with self.assertRaisesRegex(ValueError, "stage=g"):
            _declare(_fm(), ParsedPageMap(name="vs1", mode="sv39x4"))

    def test_bad_stage(self):
        with self.assertRaisesRegex(ValueError, "stage"):
            _declare(_fm(), ParsedPageMap(name="m", stage="hs"))

    def test_g_map_takes_no_gstage(self):
        with self.assertRaisesRegex(ValueError, "no gstage"):
            _declare(_fm(VIRT, SV39, SV39), ParsedPageMap(name="g1", stage="g", gstage=MAP_HYP))

    def test_redeclaring_runtime_map_overrides_mode(self):
        maps = _declare(_fm(), ParsedPageMap(name=MAP_OS, mode="sv57"))
        self.assertEqual((maps[MAP_OS].role, maps[MAP_OS].paging_mode), (MapRole.RUNTIME, SV57))

    def test_mode_unsupported_for_xlen(self):
        with self.assertRaisesRegex(ValueError, "not supported on rv32"):
            _declare(_fm(paging=RV.RiscvPagingModes.SV32, arch=RV.RiscvBaseArch.ARCH_RV32I), ParsedPageMap(name="m1", mode="sv39"))
        with self.assertRaisesRegex(ValueError, "not supported on rv64"):
            _declare(_fm(), ParsedPageMap(name="m1", mode="sv32"))


class AtpValueTest(unittest.TestCase):
    """satp/vsatp ASID sits in 59:44, hgatp VMID in 57:44."""

    def test_satp_fields(self):
        val = atp_value(0x8000_3000, RV.RiscvPagingModes.SV48, 0xFFFF, ASID_BITS)
        self.assertEqual(val, (9 << 60) | (0xFFFF << 44) | 0x80003)

    def test_hgatp_fields(self):
        val = atp_value(0x1_2340_0000, RV.RiscvPagingModes.SV57, 0x3FFF, VMID_BITS)
        self.assertEqual(val, (10 << 60) | (0x3FFF << 44) | 0x123400)
        self.assertEqual((val >> 58) & 0x3, 0)

    def test_sv32_fields(self):
        self.assertEqual(atp_value(0x2_8000_3000, RV.RiscvPagingModes.SV32, 0x1FF, ASID_BITS), (1 << 31) | (0x1FF << 22) | 0x280003)
        self.assertEqual(atp_value(0x8000_3000, RV.RiscvPagingModes.SV32, 0x7F, VMID_BITS), (1 << 31) | (0x7F << 22) | 0x80003)
        with self.assertRaises(ValueError):
            atp_value(0, RV.RiscvPagingModes.SV32, 0x80, VMID_BITS)

    def test_id_out_of_range(self):
        with self.assertRaises(ValueError):
            atp_value(0, RV.RiscvPagingModes.SV39, 1 << VMID_BITS, VMID_BITS)

    def test_bare_mode_rejected(self):
        with self.assertRaises(ValueError):
            atp_value(0, RV.RiscvPagingModes.DISABLE, 0, ASID_BITS)


class PoolMapHelpersTest(unittest.TestCase):
    def _pool(self, fm, *parsed):
        pool = Pool()
        for m in declare_page_maps(fm, {p.name: p for p in parsed}, ()):
            pool.add_page_map(m)
        return pool

    def test_runtime_and_gstage_of(self):
        pool = self._pool(_fm(VIRT, SV39, SV39), ParsedPageMap(name="g1", stage="g"), ParsedPageMap(name="vs1", gstage="g1"))
        self.assertEqual(pool.runtime_map().name, MAP_OS)
        gstage = pool.gstage_of(MAP_OS)
        assert gstage is not None
        self.assertEqual(gstage.name, MAP_HYP)
        g1 = pool.gstage_of("vs1")
        assert g1 is not None
        self.assertEqual(g1.name, "g1")
        self.assertIsNone(pool.gstage_of("g1"))

    def test_is_os_shared_map(self):
        pool = self._pool(_fm(VIRT, SV39, SV39), ParsedPageMap(name="vs1"))
        self.assertTrue(pool.is_os_shared_map(MAP_OS))
        self.assertTrue(pool.is_os_shared_map(MAP_HYP))
        self.assertTrue(pool.is_os_shared_map(MAP_HS))
        self.assertFalse(pool.is_os_shared_map("vs1"))

    def test_hs_map(self):
        hs = self._pool(_fm(VIRT, BARE, SV48)).hs_map()
        assert hs is not None
        self.assertEqual((hs.name, hs.paging_mode), (MAP_HS, SV48))
        self.assertIsNone(self._pool(_fm(VIRT, SV39, BARE)).hs_map())
        self.assertIsNone(self._pool(_fm()).hs_map())

    def test_is_os_shared_map_before_declaration(self):
        pool = Pool()
        self.assertTrue(pool.is_os_shared_map(MAP_OS))
        self.assertTrue(pool.is_os_shared_map(MAP_HYP))
        self.assertFalse(pool.is_os_shared_map("map_hart_0"))

    def test_user_map_with_predeclared_role_is_not_private(self):
        info = PageMapInfo(name="x", paging_mode=SV39, role=MapRole.RUNTIME)
        self.assertTrue(info.is_os_shared)


if __name__ == "__main__":
    unittest.main()
