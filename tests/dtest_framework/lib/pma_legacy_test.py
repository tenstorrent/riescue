# SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC
# SPDX-License-Identifier: Apache-2.0

"""Older spellings of PMA options (riescue.dtest_framework.lib.pma.legacy)."""

import argparse
import pathlib
import tempfile
import unittest

from riescue.dtest_framework.config import cmdline
from riescue.dtest_framework.config.featmanager import FeatMgr
from riescue.dtest_framework.config.pma_config import PmaConfig, PmaRegionConfig
from riescue.dtest_framework.lib import pma as pma_lib
from riescue.dtest_framework.lib.pma.attrs import AmoClass, PmaAttrs, PmaKind, RsrvClass, from_label
from riescue.dtest_framework.lib.pma import legacy
from riescue.dtest_framework.lib.pma.legacy import translate_keys
from riescue.dtest_framework.lib.pma.request import choose_label, compile_keys
from riescue.dtest_framework.lib.pma.resolve import resolve_entries
from riescue.dtest_framework.lib.pma.tt_pmacfg import TtCore, tt_entries
from riescue.dtest_framework.parser import Parser
from riescue.dtest_framework.pool import Pool
from riescue.lib.rand import RandNum
from riescue.riemap.memory import DramRange, Memory

NCIO = tt_entries(TtCore.CURRENT, ncio_atomics=True)


def _chosen(keys, entries=NCIO) -> PmaAttrs:
    label = choose_label(compile_keys(translate_keys(keys), entries.space), entries.legal_labels(), entries.space)
    assert label is not None
    return from_label(label, entries.space)


class TestKeys(unittest.TestCase):
    def setUp(self):
        legacy.latch(NCIO)
        self.addCleanup(legacy.latch, None)

    def test_each_older_key_reads_as_the_current_one(self):
        self.assertEqual(translate_keys({"memory_type": "memory"}), {"kind": "main"})
        self.assertEqual(translate_keys({"memory_type": "io"}), {"kind": "io", "channel": "none"})
        self.assertEqual(translate_keys({"memory_type": "ch1"}), {"kind": "io", "channel": "1"})
        self.assertEqual(translate_keys({"cacheability": "'noncacheable'"}), {"cacheable": "0"})
        self.assertEqual(translate_keys({"memory_type": "io", "combining": "combining"})["x_combining"], "1")
        self.assertEqual(translate_keys({"combining": "noncombining"}), {})
        self.assertEqual(translate_keys({"routing_to": "noncoherent"}), {"x_routing": "noncoherent"})

    def test_current_keys_pass_through(self):
        keys = {"kind": "io", "min_amo": "swap", "read": True, "x_combining": "1", "combining": True}
        self.assertEqual(translate_keys(keys), keys)

    def test_amo_type_alone_names_amo_and_reservation_bits(self):
        nc = {"cacheability": "noncacheable"}
        for amo_type, amo, rsrv in (("none", AmoClass.NONE, RsrvClass.NONE), ("swap", AmoClass.CASQ, RsrvClass.NONE), ("logical", AmoClass.NONE, RsrvClass.NON_EVENTUAL)):
            attrs = _chosen({**nc, "amo_type": amo_type})
            self.assertEqual((attrs.amo, attrs.rsrv), (amo, rsrv), amo_type)
        for amo_type in ("arithmetic", "amocasq"):
            self.assertEqual(_chosen({**nc, "amo_type": amo_type}).rsrv, RsrvClass.NON_EVENTUAL)
            self.assertEqual(_chosen({"cacheability": "cacheable", "amo_type": amo_type}).rsrv, RsrvClass.EVENTUAL)

    def test_amo_type_beside_rsrv_names_amos_only(self):
        attrs = _chosen({"cacheability": "noncacheable", "amo_type": "none", "rsrv": "non_eventual"})
        self.assertEqual((attrs.amo, attrs.rsrv), (AmoClass.NONE, RsrvClass.NON_EVENTUAL))

    def test_atomics_the_core_cannot_carry_are_dropped(self):
        legacy.latch(tt_entries(TtCore.CURRENT))
        for keys in (
            {"cacheability": "noncacheable", "amo_type": "arithmetic"},
            {"memory_type": "io", "amo_type": "logical"},
            {"cacheability": "noncacheable", "amo_type": "amocasq", "rsrv": "non_eventual"},
        ):
            attrs = _chosen(keys, tt_entries(TtCore.CURRENT))
            self.assertEqual((attrs.amo, attrs.rsrv), (AmoClass.NONE, RsrvClass.NONE), keys)
        cacheable = _chosen({"amo_type": "arithmetic"}, tt_entries(TtCore.CURRENT))
        self.assertEqual((cacheable.cacheable, cacheable.amo, cacheable.rsrv), (True, AmoClass.CASQ, RsrvClass.EVENTUAL))

    def test_bad_value_names_the_key(self):
        with self.assertRaisesRegex(ValueError, "'dram' is not a value of 'memory_type'"):
            translate_keys({"memory_type": "dram"})


class TestDirectives(unittest.TestCase):
    def _parser(self, text: str) -> Pool:
        with tempfile.NamedTemporaryFile("w", suffix=".s", delete=False) as handle:
            handle.write(text)
        self.addCleanup(pathlib.Path(handle.name).unlink)
        pool = Pool()
        Parser(filename=pathlib.Path(handle.name), pool=pool).parse()
        return pool

    def test_random_addr_and_page_table_keys(self):
        pool = self._parser(
            ";#random_addr(name=lin, type=linear, size=0x1000, and_mask=0xfffffffffffff000)\n"
            ";#random_addr(name=phys, type=physical, size=0x1000, and_mask=0xfffffffffffff000, pma_cacheability='noncacheable', pma_memory_type=memory)\n"
            ";#page_mapping(lin_name=lin, phys_name=phys, v=1, r=1, w=1, pma_memory_type_nonleaf=memory, pma_cacheability_nonleaf=noncacheable, page_maps=['map_os'])\n"
        )
        self.assertEqual(pool.get_parsed_addr("phys").pma_keys, {"cacheable": "0", "kind": "main"})
        (keys,) = [ppm.pte_pma for ppm in pool.get_raw_parsed_page_mappings()]
        self.assertEqual(list(keys.values()), [{"kind": "main", "cacheable": "0"}])


class TestCpuConfig(unittest.TestCase):
    def test_region_attributes(self):
        region = PmaRegionConfig.from_dict({"name": "nc", "attributes": {"memory_type": "memory", "cacheability": "noncacheable", "amo_type": "none", "read": True}})
        self.assertEqual(region.attributes, {"kind": "main", "cacheable": "0", "amo": "none", "rsrv": "none", "read": True})

    def test_switches(self):
        self.assertEqual((PmaConfig().legacy_pma, PmaConfig().legacy_pbmt, PmaConfig().allow_amos_in_pma_ncio), (False, True, False))
        config = PmaConfig.from_dict({"legacy_pma": True, "legacy_pbmt": False, "allow_amos_in_pma_ncio": True})
        self.assertEqual((config.legacy_pma, config.legacy_pbmt, config.allow_amos_in_pma_ncio), (True, False, True))
        with self.assertRaisesRegex(ValueError, "mmap.pma.legacy_pbmt must be a JSON boolean"):
            PmaConfig.from_dict({"legacy_pbmt": "false"})


class TestSwitches(unittest.TestCase):
    def _resolve(self, **switches):
        featmgr = FeatMgr(**switches)
        featmgr.memory = Memory(dram_ranges=(DramRange(name="dram", start=0x8000_0000, size=0x8000_0000, cacheable=True),))
        entries, from_conf = resolve_entries([], featmgr, RandNum(seed=1))
        self.assertFalse(from_conf)
        return entries

    def test_the_switches_pick_the_tenstorrent_variant(self):
        self.assertIs(self._resolve().platform, TtCore.CURRENT)
        self.assertEqual((pma_lib.legacy_pma(), pma_lib.legacy_pbmt(), pma_lib.allow_amos_in_pma_ncio()), (False, True, False))
        self.assertIs(self._resolve(legacy_pma=True).platform, TtCore.LEGACY)
        self.assertTrue(pma_lib.legacy_pma())
        nc_amo = PmaAttrs(cacheable=False, amo=AmoClass.CASQ, rsrv=RsrvClass.NONE)
        self.assertTrue(self._resolve(allow_amos_in_pma_ncio=True).legal(nc_amo))
        self.assertTrue(pma_lib.allow_amos_in_pma_ncio())
        self.assertFalse(self._resolve().legal(nc_amo))
        self.assertEqual(self._resolve(legacy_pbmt=False).pte_rules, ())
        self.assertFalse(pma_lib.legacy_pbmt())

    def test_command_line(self):
        parser = argparse.ArgumentParser()
        cmdline.add_arguments(parser)
        self.assertEqual((parser.parse_args([]).legacy_pma, parser.parse_args([]).legacy_pbmt), (None, None))
        args = parser.parse_args(["--legacy_pma", "--no_legacy_pbmt"])
        self.assertEqual((args.legacy_pma, args.legacy_pbmt), (True, False))
        args = parser.parse_args(["--no_legacy_pma", "--legacy_pbmt"])
        self.assertEqual((args.legacy_pma, args.legacy_pbmt), (False, True))


if __name__ == "__main__":
    unittest.main()
