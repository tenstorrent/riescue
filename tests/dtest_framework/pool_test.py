# SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC
# SPDX-License-Identifier: Apache-2.0

import unittest
from unittest.mock import MagicMock

from riescue.dtest_framework.lib.pma import PmaInfo
from riescue.dtest_framework.parser import ParsedPageMap, ParsedPageMapping
import riescue.lib.enums as RV
from riescue.dtest_framework.page_maps import MapRole
from riescue.dtest_framework.pool import PageInfo, PageMapInfo, Pool, gpa_equate_name
from riescue.lib.address import Address


def _scan(pool, phys_name):
    return sorted(id(ppm) for ppm in pool.get_parsed_page_mappings().values() if ppm.phys_name == phys_name)


class TestParsedPhysNameIndex(unittest.TestCase):
    def test_index_tracks_adds_overwrites_and_private_maps(self):
        pool = Pool()
        for name in ("map_a", "map_b"):
            pool.add_parsed_page_map(ParsedPageMap(name=name, mode="sv39"))
        names = ("p0", "p1", "p2", "p3")
        steps = [
            ParsedPageMapping(lin_name="l0", phys_name="p0"),
            ParsedPageMapping(lin_name="l1", phys_name="p0"),
            # Same key as l0: replaces it, so p0 survives only through l1.
            ParsedPageMapping(lin_name="l0", phys_name="p1"),
            ParsedPageMapping(lin_name="l4", phys_name="p2"),
            ParsedPageMapping(lin_name="l1", phys_name="p2"),
            ParsedPageMapping(lin_name="l2.map_a", phys_name="p3.map_a", page_maps=["map_a"], in_private_map=True),
            ParsedPageMapping(lin_name="l3", phys_name="p3", page_maps=["map_a", "map_b"], in_private_map=True),
            ParsedPageMapping(lin_name="l3", phys_name="p0", page_maps=["map_a"], in_private_map=True),
            # l0 joins p2 after l4 and l1 though its parsed_page_mappings slot is older.
            ParsedPageMapping(lin_name="l0", phys_name="p2"),
            ParsedPageMapping(lin_name="l4", phys_name="p2", page_maps=["map_a"]),
        ]
        for ppm in steps:
            pool.add_parsed_page_mapping(ppm)
            for name in names + ("p3.map_a",):
                expected = _scan(pool, name)
                self.assertEqual(pool.parsed_phys_name_exists(name), bool(expected), (ppm.lin_name, name))
                got = list(pool.get_parsed_page_mappings_with_phys_name(name))
                self.assertEqual(sorted(id(m) for m in got), expected, (ppm.lin_name, name))
        self.assertEqual([m.lin_name for m in pool.get_parsed_page_mappings_with_phys_name("p2")], ["l4", "l1", "l0"])
        self.assertFalse(pool.parsed_phys_name_exists("missing"))
        self.assertEqual(list(pool.get_parsed_page_mappings_with_phys_name("missing")), [])


class TestPageMappingForName(unittest.TestCase):
    def setUp(self):
        self.pool = Pool()
        self.page = ParsedPageMapping(lin_name="page_va", phys_name="page_pa")
        self.other = ParsedPageMapping(lin_name="other_va", phys_name="page_va")
        self.pool.add_parsed_page_mapping(self.page)
        self.pool.add_parsed_page_mapping(self.other)

    def test_phys_name_finds_its_mapping(self):
        self.assertIs(self.pool.page_mapping_for_name("page_pa"), self.page)

    def test_lin_name_wins_over_phys_name(self):
        self.assertIs(self.pool.page_mapping_for_name("page_va"), self.page)

    def test_shared_phys_name_finds_the_first_mapping(self):
        self.pool.add_parsed_page_mapping(ParsedPageMapping(lin_name="alias_va", phys_name="page_pa"))
        self.assertIs(self.pool.page_mapping_for_name("page_pa"), self.page)

    def test_unmapped_name_has_no_mapping(self):
        self.assertIsNone(self.pool.page_mapping_for_name("nowhere"))

    def test_private_map_names_resolve(self):
        pool = self.pool
        pool.add_parsed_page_map(ParsedPageMap(name="map1", mode="sv39"))
        priv = ParsedPageMapping(lin_name="priv_va.map1", phys_name="priv_pa.map1", page_maps=["map1"], in_private_map=True)
        dotted = ParsedPageMapping(lin_name="vzext.vf4_va", phys_name="vzext.vf4_pa")
        pool.add_parsed_page_mapping(priv)
        pool.add_parsed_page_mapping(dotted)
        pool.page_maps["map1"] = MagicMock(spec=PageMapInfo)
        self.assertIs(pool.page_mapping_for_name("priv_va"), priv)
        self.assertIs(pool.page_mapping_for_name("priv_pa.map1"), priv)
        self.assertIsNone(pool.page_mapping_for_name("priv_va.map1"))
        self.assertIs(pool.page_mapping_for_name("vzext.vf4_va"), dotted)
        self.assertIsNone(pool.page_mapping_for_name("vzext"))

    def test_lin_name_stored_only_suffixed_resolves(self):
        # map2 is unknown when the mapping is added, so its lin_name stays suffixed.
        pool = self.pool
        late = ParsedPageMapping(lin_name="late_va.map2", phys_name="late_pa", page_maps=["map2"], in_private_map=True)
        pool.add_parsed_page_mapping(late)
        self.assertFalse(pool.parsed_page_mapping_with_lin_name_exists("late_va"))
        self.assertIsNone(pool.page_mapping_for_name("late_va"))
        pool.page_maps["map2"] = MagicMock(spec=PageMapInfo)
        self.assertTrue(pool.parsed_page_mapping_with_lin_name_exists("late_va"))
        self.assertEqual(pool.get_parsed_page_mapping_with_lin_name("late_va"), ["map2"])
        self.assertIs(pool.page_mapping_for_name("late_va"), late)
        self.assertIs(pool.page_mapping_for_name("late_va.map2"), late)

    def test_overwrite_lists_each_map_once(self):
        self.pool.add_parsed_page_mapping(ParsedPageMapping(lin_name="page_va", phys_name="new_pa"))
        self.assertEqual(self.pool.get_parsed_page_mapping_with_lin_name("page_va"), ["map_os"])


class TestResolveCanonicalLinName(unittest.TestCase):
    def test_alias_resolves_to_the_first_non_alias_sharing_its_phys_name(self):
        pool = Pool()
        pool.add_parsed_page_map(ParsedPageMap(name="map_a", mode="sv39"))
        pool.add_parsed_page_mapping(ParsedPageMapping(lin_name="first_alias", phys_name="pa", alias=True))
        pool.add_parsed_page_mapping(ParsedPageMapping(lin_name="other_map", phys_name="pa", page_maps=["map_a"], in_private_map=True))
        pool.add_parsed_page_mapping(ParsedPageMapping(lin_name="canonical", phys_name="pa"))
        pool.add_parsed_page_mapping(ParsedPageMapping(lin_name="later", phys_name="pa"))
        pool.add_parsed_page_mapping(ParsedPageMapping(lin_name="lone_alias", phys_name="qa", alias=True))
        self.assertEqual(pool.resolve_canonical_lin_name("first_alias", "map_os"), "canonical")
        self.assertEqual(pool.resolve_canonical_lin_name("later", "map_os"), "later")
        self.assertEqual(pool.resolve_canonical_lin_name("lone_alias", "map_os"), "lone_alias")
        self.assertEqual(pool.resolve_canonical_lin_name("missing", "map_os"), "missing")


class TestMirroredGpaHandles(unittest.TestCase):
    def test_os_shared_page_mirrors_its_gpa_equates_into_a_private_map(self):
        pool = Pool()
        pool.add_page_map(PageMapInfo(name="map_os", paging_mode=RV.RiscvPagingModes.SV39, role=MapRole.RUNTIME))
        pool.add_page_map(PageMapInfo(name="map_a", paging_mode=RV.RiscvPagingModes.SV39))
        page = PageInfo(name="lin1", phys_name="phys1", lin_addr=0x1000, phys_addr=0x80001000, guest_phys_name="gpa1", guest_phys_addr=0x80001000)
        for name, addr_type, addr in (
            ("lin1", RV.AddressType.LINEAR, 0x1000),
            ("phys1", RV.AddressType.PHYSICAL, 0x80001000),
            ("gpa1", RV.AddressType.LINEAR, 0x80001000),
            (gpa_equate_name("lin1"), RV.AddressType.LINEAR, 0x80001000),
        ):
            pool.add_random_addr(name, Address(name=name, type=addr_type, address=addr))
        pool.add_page(page, ["map_a"])
        mirror = pool.get_page("lin1.map_a", "map_a")
        self.assertEqual(mirror.guest_phys_name, "gpa1.map_a")
        self.assertEqual(pool.get_random_addr("gpa1.map_a").address, 0x80001000)
        self.assertEqual(pool.get_random_addr(gpa_equate_name("lin1.map_a")).address, 0x80001000)


class TestTruncatePmaRandomRegions(unittest.TestCase):
    def _decoys(self, count):
        pool = Pool()
        decoys = [PmaInfo(pma_name=f"pma_rand_{i}", pma_address=0x1_0000_0000 + i * 0x10_0000, pma_size=0x1000, pma_randomized=True) for i in range(count)]
        pool.set_pma_random_regions(decoys)
        return pool, decoys

    def test_kept_decoys_survive_truncation(self):
        pool, decoys = self._decoys(4)
        pool.truncate_pma_random_regions(2, keep=[decoys[3]])
        self.assertEqual(pool.pma_random_regions, [decoys[3], decoys[0]])
        self.assertEqual(pool.pma_random_exclusions, [decoys[3].excluded_region(), decoys[0].excluded_region()])

    def test_too_many_kept_decoys_rejected(self):
        pool, decoys = self._decoys(3)
        with self.assertRaisesRegex(ValueError, "adopted decoy"):
            pool.truncate_pma_random_regions(1, keep=decoys[1:])


if __name__ == "__main__":
    unittest.main()
