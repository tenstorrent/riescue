# SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC
# SPDX-License-Identifier: Apache-2.0

import copy
import dataclasses
import sys
import tempfile
import unittest
from pathlib import Path

import riescue.lib.enums as RV
from riescue.dtest_framework.generator.generator import Generator
from riescue.dtest_framework.parser import ParsedPageMapping
from riescue.dtest_framework.generator.pt_request_builder import PageTableRequestBuilder
from riescue.riemap import resolve
from riescue.riemap.config import PagingParams
from tests.dtest_framework.generator.pt_request_builder_driver_test import _featmgr, _prepare

_TESTS = Path(__file__).resolve().parents[3] / "riescue" / "dtest_framework" / "tests"


def _old_gstage_expansion(gen, ppm):
    """The G-stage expansion ``randomize_pagesize`` used to run for every two-stage page."""
    fm = gen.featmgr
    leaf = ppm.gstage_vs_leaf_final_pagesize
    nonleaf = ppm.gstage_vs_nonleaf_final_pagesize
    ppm.__dict__.update(resolve.uwrx_bit_writes(fm.paging_mode, fm.paging_g_mode, ppm.final_pagesize, leaf, nonleaf))
    for attr in resolve.GSTAGE_LEAF_NONLEAF_ATTRS:
        resolve.randomize_gstage_pt_attrs(attr, ppm.__dict__, fm.paging_g_mode, fm.paging_mode, fm.priv_mode, ppm.final_pagesize, leaf, nonleaf)


def _expanded(builder, fm, ppm):
    """``ppm``'s request attrs after the request builder's g-stage forcing expansion."""
    config = PagingParams(physical_addr_bits=fm.physical_addr_bits, priv_mode=fm.priv_mode)
    leaf = ppm.gstage_vs_leaf_final_pagesize or RV.RiscvPageSizes.S4KB
    nonleaf = ppm.gstage_vs_nonleaf_final_pagesize or RV.RiscvPageSizes.S4KB
    out = []
    for attrs in (builder._attrs(ppm), builder._gstage_forced_attrs(ppm)):
        resolve.apply_gstage_leaf_nonleaf_attrs(attrs, config, fm.paging_mode, fm.paging_g_mode, ppm.final_pagesize, leaf, nonleaf)
        out.append(attrs)
    return out


class TestGstageExpansion(unittest.TestCase):
    """The request builder alone expands g-stage forcing to what the generator's extra pass gave."""

    def _check(self, fm):
        gen, pool = _prepare(_TESTS / "test_vs_gstage.s", fm)
        builder = PageTableRequestBuilder(pool, fm)
        ppms = list(pool.get_parsed_page_mappings().values())
        self.assertTrue(ppms)
        for ppm in ppms:
            ref = copy.deepcopy(ppm)
            _old_gstage_expansion(gen, ref)
            self.assertEqual(_expanded(builder, fm, ppm), _expanded(builder, fm, ref), ppm.lin_name)

    def test_vs_enabled_request_attrs_unchanged(self):
        self._check(_featmgr(paging_mode=RV.RiscvPagingModes.SV39, paging_g_mode=RV.RiscvPagingModes.SV39, env=RV.RiscvTestEnv.TEST_ENV_VIRTUALIZED))

    def test_bare_vs_request_attrs_unchanged(self):
        self._check(_featmgr(paging_mode=RV.RiscvPagingModes.DISABLE, paging_g_mode=RV.RiscvPagingModes.SV48, env=RV.RiscvTestEnv.TEST_ENV_VIRTUALIZED))


class TestParsedPageMappingKeys(unittest.TestCase):
    """Generation writes only declared fields, so every mapping's ``__dict__`` stays key-sharing."""

    _FIELDS = {f.name for f in dataclasses.fields(ParsedPageMapping)}

    def _check(self, fm):
        _gen, pool = _prepare(_TESTS / "test_vs_gstage.s", fm)
        ppms = list(pool.get_parsed_page_mappings().values())
        self.assertTrue(ppms)
        for ppm in ppms:
            self.assertEqual(set(vars(ppm)) - self._FIELDS, set(), ppm.lin_name)
            # A key-sharing dict stores only values, so it is smaller than a plain copy of itself.
            self.assertLess(sys.getsizeof(vars(ppm)), sys.getsizeof(dict(vars(ppm))), ppm.lin_name)

    def test_two_stage(self):
        self._check(_featmgr(paging_mode=RV.RiscvPagingModes.SV57, paging_g_mode=RV.RiscvPagingModes.SV57, env=RV.RiscvTestEnv.TEST_ENV_VIRTUALIZED))

    def test_single_stage(self):
        self._check(_featmgr(paging_mode=RV.RiscvPagingModes.SV39))


class TestPickPagesize(unittest.TestCase):
    def test_cached_tables_survive_per_call_filtering(self):
        fm = _featmgr(paging_mode=RV.RiscvPagingModes.SV57)
        fm.is_feature_enabled.return_value = False
        gen, pool = _prepare(_TESTS / "test_vs_gstage.s", fm)
        ppm = next(iter(pool.get_parsed_page_mappings().values()))
        ppm.lin_addr_specified = ppm.phys_addr_specified = False
        for _ in range(2):
            self.assertEqual(gen.pick_pagesize(["4kb"], RV.RiscvPagingModes.SV57, ppm)[0], RV.RiscvPageSizes.S4KB)
            self.assertEqual(gen.pick_pagesize(["1gb"], RV.RiscvPagingModes.SV57, ppm)[0], RV.RiscvPageSizes.S1GB)
        self.assertIn(RV.RiscvPageSizes.S256TB, RV.RiscvPagingModes.pickable_pagesizes(RV.RiscvPagingModes.SV57))
        self.assertEqual(gen.pick_pagesize(["2mb"], RV.RiscvPagingModes.DISABLE, ppm)[0], RV.RiscvPageSizes.S4KB)

    def test_named_zero_weight_pagesize_is_honored(self):
        fm = _featmgr(paging_mode=RV.RiscvPagingModes.SV57)
        fm.is_feature_enabled.return_value = False
        gen, pool = _prepare(_TESTS / "test_vs_gstage.s", fm)
        ppm = next(iter(pool.get_parsed_page_mappings().values()))
        ppm.lin_addr_specified = ppm.phys_addr_specified = False
        self.assertEqual(RV.RiscvPageSizes.weights(RV.RiscvPageSizes.S512GB), 0)
        for _ in range(4):
            self.assertEqual(gen.pick_pagesize(["512gb"], RV.RiscvPagingModes.SV48, ppm)[0], RV.RiscvPageSizes.S512GB)
            self.assertEqual(gen.pick_pagesize(["256tb"], RV.RiscvPagingModes.SV57, ppm)[0], RV.RiscvPageSizes.S256TB)

    def _ppm(self):
        fm = _featmgr(paging_mode=RV.RiscvPagingModes.SV39)
        fm.is_feature_enabled.return_value = False
        gen, pool = _prepare(_TESTS / "test_vs_gstage.s", fm)
        ppm = next(iter(pool.get_parsed_page_mappings().values()))
        ppm.lin_addr_specified = ppm.phys_addr_specified = False
        return gen, ppm

    def test_only_excluded_named_pagesize_keeps_the_request(self):
        "Sv39 1 GB is the root-level leaf; when it is the only named size it is still picked (pre-exclusion behavior)"
        gen, ppm = self._ppm()
        self.assertEqual(gen.pick_pagesize(["1gb"], RV.RiscvPagingModes.SV39, ppm, exclude_largest=True)[0], RV.RiscvPageSizes.S1GB)

    def test_root_level_exclusion_applies_to_weighted_named_pick(self):
        "With a weighted named size left, the excluded root-level size is never picked"
        gen, ppm = self._ppm()
        for _ in range(20):
            self.assertEqual(gen.pick_pagesize(["1gb", "4kb"], RV.RiscvPagingModes.SV39, ppm, exclude_largest=True)[0], RV.RiscvPageSizes.S4KB)
        picks = {gen.pick_pagesize(["1gb", "4kb"], RV.RiscvPagingModes.SV39, ppm)[0] for _ in range(40)}
        self.assertIn(RV.RiscvPageSizes.S1GB, picks)

    def test_exclude_after_bump_applies_to_named_pick(self):
        "Sv39 2 MB bumps to the 1 GB root level: excluded while another named size is left"
        gen, ppm = self._ppm()
        for _ in range(20):
            self.assertEqual(gen.pick_pagesize(["2mb", "4kb"], RV.RiscvPagingModes.SV39, ppm, exclude_after_bump=True)[0], RV.RiscvPageSizes.S4KB)

    def test_misaligned_gstage_superpage_request_still_generates(self):
        "hypervisor_paging_faults_g_misaligned: 2mb/1gb both excluded in Sv39 (leaf forcing) -> one of them is picked, no error"
        gen, ppm = self._ppm()
        picks = {gen.pick_pagesize(["2mb", "1gb", "512gb", "256tb"], RV.RiscvPagingModes.SV39, ppm, exclude_largest=True, exclude_after_bump=True)[0] for _ in range(20)}
        self.assertTrue(picks <= {RV.RiscvPageSizes.S2MB, RV.RiscvPageSizes.S1GB}, picks)

    def test_pinned_address_alignment_does_not_raise(self):
        "A pinned address smaller-aligned than the named size still falls back to align-down, not an error"
        gen, ppm = self._ppm()
        ppm.lin_addr_specified = True
        ppm.lin_addr = "0x80001000"
        self.assertEqual(gen.pick_pagesize(["2mb"], RV.RiscvPagingModes.SV39, ppm)[0], RV.RiscvPageSizes.S2MB)


_ALIAS_ASM = """
;#test.name       alias
;#test.author     ysohail@tenstorrent.com
;#test.arch       rv64
;#test.priv       super
;#test.env        bare_metal
;#test.cpus       1
;#test.paging     sv39
;#test.category   arch
;#test.class      paging
;#test.tags       paging

;#page_map(name=map1, mode=sv39)
;#page_map(name=map2, mode=sv39)
;#random_addr(name=lin_a, type=linear, size=0x1000, and_mask=0xfffffffffffff000)
;#random_addr(name=lin_b, type=linear, size=0x1000, and_mask=0xfffffffffffff000)
;#random_addr(name=lin_c, type=linear, size=0x1000, and_mask=0xfffffffffffff000)
;#random_addr(name=lin_d, type=linear, size=0x1000, and_mask=0xfffffffffffff000)
;#random_addr(name=phys_s, type=physical, size=0x1000, and_mask=0xfffffffffffff000)
;#page_mapping(lin_name=lin_a, phys_name=phys_s, v=1, r=1, w=1, a=1, d=1, page_maps=['map1', 'map2'])
;#page_mapping(lin_name=lin_b, phys_name=phys_s, v=1, r=1, w=1, a=1, d=1, page_maps=['map1'])
;#page_mapping(lin_name=lin_c, phys_name=&random, v=1, r=1, w=1, a=1, d=1)
;#page_mapping(lin_name=lin_d, phys_name=&random, v=1, r=1, w=1, a=1, d=1)

.section .code, "ax"
    nop
"""


class TestPhysNameAlias(unittest.TestCase):
    def _aliases(self, private_maps):
        with tempfile.NamedTemporaryFile(mode="w", suffix=".s", delete=False) as fh:
            fh.write(_ALIAS_ASM)
            path = Path(fh.name)
        self.addCleanup(lambda: path.unlink(missing_ok=True))
        fm = _featmgr()
        fm.private_maps = private_maps
        _gen, pool = _prepare(path, fm)
        return {key: ppm.alias for key, ppm in pool.get_parsed_page_mappings().items()}

    def test_shared_phys_name_marks_later_mapping_alias(self):
        for private_maps in (False, True):
            aliases = self._aliases(private_maps)
            by_lin = {}
            for (lin, _map), alias in aliases.items():
                by_lin.setdefault(lin, set()).add(alias)
            with self.subTest(private_maps=private_maps):
                self.assertEqual(by_lin["lin_a"], {False})
                self.assertEqual(by_lin["lin_b"], {True})
                self.assertEqual(by_lin["lin_c"], {False})
                self.assertEqual(by_lin["lin_d"], {False})


if __name__ == "__main__":
    unittest.main()
