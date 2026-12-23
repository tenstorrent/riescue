# SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC
# SPDX-License-Identifier: Apache-2.0

"""``in_pmp`` / page_mapping ``pmp_*``: per-address PMP regions placed by RieMap, read back into ``pool.pmp_regions``."""

import tempfile
import unittest
from unittest import mock
from pathlib import Path
from typing import Optional

import riescue.lib.enums as RV
from riescue.lib.rand import RandNum
from riescue.dtest_framework.generator.generator import Generator
from riescue.dtest_framework.lib.discrete_test import DiscreteTest
from riescue.dtest_framework.lib.attr_region import RegionShare
from riescue.dtest_framework.parser import Parser, pte_key_name
from riescue.dtest_framework.lib.pma import PmaInfo
from riescue.dtest_framework.lib.pma.attrs import PmaAttrs, to_label
from riescue.dtest_framework.lib.pmp import PmpInfo
from riescue.riemap.domains import PlacedRegion
from riescue.riemap.errors import FailureParticipant, RieMapError
from riescue.riemap.request import AttrDomain
from riescue.dtest_framework.pool import Pool
from tests.dtest_framework.generator.pt_request_builder_driver_test import _featmgr, _featmgr_custom


def _two_stage():
    return _featmgr(paging_mode=RV.RiscvPagingModes.SV39, paging_g_mode=RV.RiscvPagingModes.SV39, env=RV.RiscvTestEnv.TEST_ENV_VIRTUALIZED)


_LIN = ";#random_addr(name={lin}, type=linear, size=0x1000, and_mask=0xfffffffffffff000)\n"
_PHYS = ";#random_addr(name={phys}, type=physical, size=0x1000, and_mask=0xfffffffffffff000, {opts})\n"
_MAP = ";#page_mapping(lin_name={lin}, phys_name={phys}, v=1, r=1, w=1, a=1, d=1, pagesize=['4kb']{opts})\n"


def _page(lin: str, phys: str, phys_opts: str) -> str:
    return _LIN.format(lin=lin) + _PHYS.format(phys=phys, opts=phys_opts) + _MAP.format(lin=lin, phys=phys, opts="")


class PmpAllocFixture(unittest.TestCase):
    def _source(self, body: str) -> Path:
        asm = f"""
;#test.name       pmp_alloc
;#test.author     ysohail@tenstorrent.com
;#test.arch       rv64
;#test.priv       super
;#test.env        bare_metal
;#test.cpus       1
;#test.paging     sv39
;#test.category   arch
;#test.class      pmp

;#random_addr(name=plain, type=linear, size=0x1000, and_mask=0xfffffffffffff000)
;#page_mapping(lin_name=plain, phys_name=&random, v=1, r=1, w=1, a=1, d=1, pagesize=['4kb'])
{body}

.section .code, "ax"
    nop
"""
        with tempfile.NamedTemporaryFile(mode="w", suffix=".s", delete=False) as fh:
            fh.write(asm)
            path = Path(fh.name)
        self.addCleanup(lambda: path.unlink(missing_ok=True))
        return path

    def _generator(self, body: str, fm, mutate=None, seed: int = 1):
        pool = Pool()
        pool.discrete_tests["dummy"] = DiscreteTest(name="dummy", priv=RV.RiscvPrivileges.MACHINE)
        Parser(self._source(body), pool).parse()
        if mutate is not None:
            mutate(pool)
        gen = Generator(RandNum(seed=seed), pool, fm)
        gen.process_raw_parsed_page_mappings()
        gen.add_page_maps()
        for ppm in pool.get_parsed_page_mappings().values():
            gen.randomize_pagesize(ppm)
        return gen, pool

    def _build(self, body: str, fm=None, seed: int = 1, mutate=None):
        fm = fm or _featmgr()
        gen, pool = self._generator(body, fm, mutate, seed)
        gen._place([])
        self.gen = gen
        assert pool.allocation_result is not None and pool.page_translation is not None
        return pool, pool.allocation_result, pool.page_translation

    def _placed(self, pool: Pool, name: str, domain: AttrDomain) -> Optional[PlacedRegion]:
        """The RieMap region serving the need of the member named ``name`` (an address, or ``pte_<lin>_<frame>``) in ``domain``, or None."""
        assert pool.allocation_result is not None
        found = [pool.allocation_result.domain_region(member, domain) for member in self._members(pool, name)]
        return next((placed for placed in found if placed is not None), None)

    def _served(self, pool: Pool, name: str, domain: AttrDomain) -> PlacedRegion:
        placed = self._placed(pool, name, domain)
        assert placed is not None, f"{name} was not placed in a region"
        return placed

    def _pma_of(self, pool: Pool, name: str) -> PmaInfo:
        """The PMA entry of the region ``name`` was placed in."""
        placed = self._served(pool, name, self.gen.domains.pma)
        if placed.host is not None and isinstance(placed.host.tag, PmaInfo):
            return placed.host.tag
        return next(entry for entry in pool.pma_regions.entries() if (entry.pma_address, entry.pma_size) == (placed.base, placed.size) and entry.pma_name.startswith("pma_"))

    def _pmp_of(self, pool: Pool, name: str) -> PmpInfo:
        """The PMP entry of the region ``name`` was placed in."""
        placed = self._served(pool, name, self.gen.domains.pmp)
        return next(entry for entry in pool.pmp_regions.requested if (entry.pmp_address, entry.pmp_size) == (placed.base, placed.size))

    def _members(self, pool: Pool, name: str) -> list:
        """The RieMap members whose need ``name`` owns."""
        assert pool.page_translation is not None
        return [member for member, owner in pool.page_translation.need_owners.items() if owner.name == name]

    @staticmethod
    def _frame_name(lin: str, frame) -> str:
        """The need-owner name of page-table frame ``frame`` (``(level, glevel)``) of ``lin``'s walk."""
        return f"pte_{lin}_{pte_key_name(frame)}"

    @staticmethod
    def _pte_needs(pool, lin: str) -> dict:
        return next(ppm.pte_needs for ppm in pool.get_parsed_page_mappings().values() if ppm.lin_name == lin)

    @staticmethod
    def _contains(pmp, addr: int) -> bool:
        return pmp.pmp_address <= addr < pmp.pmp_address + pmp.pmp_size

    @staticmethod
    def _equ(pool, name: str) -> int:
        return pool.get_random_addr(name).address


class TestInPmp(PmpAllocFixture):
    def test_pmp_only_region_declared_and_placed(self):
        pool, _result, _translation = self._build(_page("lin_ro", "phys_ro", "pmp_write=0, pmp_execute=0"))
        parsed = pool.get_parsed_addr("phys_ro")
        self.assertEqual(set(parsed.needs), {self.gen.domains.pmp})
        self.assertIsNone(parsed.pma_info)
        self.assertIsNone(self._placed(pool, "phys_ro", self.gen.domains.pma))
        pmp = self._pmp_of(pool, "phys_ro")
        self.assertEqual((pmp.pmp_name, pmp.perm_key()), ("pmp_phys_ro", (1, 0, 0)))
        self.assertEqual(parsed.needs[self.gen.domains.pmp].cube, pmp.cube())
        placed = self._served(pool, "phys_ro", self.gen.domains.pmp)
        self.assertTrue(placed.created and placed.host is None, "a region RieMap created")
        self.assertEqual((placed.region.align, placed.size), (placed.size, 0x1000), "NAPOT region")
        self.assertEqual((pmp.pmp_size, pmp.pmp_address % pmp.pmp_size), (0x1000, 0))
        self.assertTrue(self._contains(pmp, self._equ(pool, "phys_ro")))
        self.assertFalse(any(entry is pmp for entry in pool.pma_regions.entries()))

    def test_readback_registers_entry_and_equates(self):
        pool, _result, _translation = self._build(_page("lin_ro", "phys_ro", "pmp_write=0, pmp_execute=0"))
        pmp = self._pmp_of(pool, "phys_ro")
        self.assertEqual(len(pool.pmp_regions.requested), 1)
        self.assertIs(pool.pmp_regions.requested[0], pmp)
        self.assertEqual(self._equ(pool, "pmp_phys_ro_base"), pmp.pmp_address)
        self.assertEqual(self._equ(pool, "pmp_phys_ro_size"), pmp.pmp_size)
        first = pool.pmp_regions.encode()[0]
        self.assertEqual(first.addr[0].range(), (pmp.pmp_address, pmp.pmp_size), "requested entries encode first")
        self.assertEqual(first.cfg.value & 0xFF, 0x18 | pmp.bits(), "NAPOT with the requested R/W/X")

    def test_region_grows_to_the_mapped_page(self):
        big = 0x20_0000
        body = (
            f";#random_addr(name=lin_a, type=linear, size=0x{big:x}, and_mask=0xffffffffffe00000)\n"
            f";#random_addr(name=phys_a, type=physical, size=0x{big:x}, and_mask=0xffffffffffe00000, {{opts}})\n"
            ";#page_mapping(lin_name=lin_a, phys_name=phys_a, v=1, r=1, w=1, a=1, d=1, pagesize=['2mb'])\n"
        )
        for opts, domain_of in (("pma_cacheable=1", lambda gen: gen.domains.pma), ("pmp_write=0", lambda gen: gen.domains.pmp)):
            with self.subTest(opts=opts):
                pool, _result, _translation = self._build(body.format(opts=opts))
                placed = self._served(pool, "phys_a", domain_of(self.gen))
                self.assertTrue(placed.created)
                self.assertEqual((placed.size, placed.base % big), (big, 0))
                self.assertEqual(self._equ(pool, "phys_a"), placed.base)

    def test_equal_perms_share_a_region(self):
        pool, _result, _translation = self._build(_page("lin_a", "phys_a", "pmp_execute=0") + _page("lin_b", "phys_b", "pmp_execute=0"))
        a, b = self._pmp_of(pool, "phys_a"), self._pmp_of(pool, "phys_b")
        self.assertIs(a, b)
        self.assertEqual(len(pool.pmp_regions.requested), 1)
        self.assertGreaterEqual(a.pmp_size, 0x2000)
        for name in ("phys_a", "phys_b"):
            self.assertTrue(self._contains(a, self._equ(pool, name)), name)

    def test_different_perms_do_not_share(self):
        pool, _result, _translation = self._build(_page("lin_a", "phys_a", "pmp_execute=0") + _page("lin_b", "phys_b", "pmp_write=0"))
        a, b = self._pmp_of(pool, "phys_a"), self._pmp_of(pool, "phys_b")
        self.assertIsNot(a, b)
        self.assertEqual(len(pool.pmp_regions.requested), 2)
        self.assertFalse(self._contains(a, b.pmp_address) or self._contains(b, a.pmp_address))

    def test_combined_skips_reuse_and_carries_both(self):
        # Alone, the in_pma request reuses the matching (noncacheable) memory-map DRAM PMA.
        pool, _r, _t = self._build(_page("lin_a", "phys_a", "pma_cacheable=0"))
        self.assertEqual(self._pma_of(pool, "phys_a").pma_address, 0x8000_0000)

        pool, _r, _t = self._build(_page("lin_a", "phys_a", "pma_cacheable=0, pmp_execute=0"))
        pma, pmp = self._pma_of(pool, "phys_a"), self._pmp_of(pool, "phys_a")
        self.assertIs(pool.get_parsed_addr("phys_a").pma_info, pma)
        self.assertEqual((pma.pma_name, pmp.pmp_name), ("pma_phys_a", "pmp_phys_a"))
        self.assertFalse(pma.attrs.cacheable)
        self.assertEqual((pmp.pmp_address, pmp.pmp_size), (pma.pma_address, pma.pma_size), "the PMP entry covers exactly the region")
        self.assertIn(pma, pool.pma_regions.entries())
        self.assertEqual(pool.pmp_regions.requested, [pmp])
        self.assertTrue(self._contains(pmp, self._equ(pool, "phys_a")))

    def test_combined_shares_only_with_equal_perms(self):
        body = _page("lin_a", "phys_a", "pmp_execute=0") + _page("lin_b", "phys_b", "pmp_execute=0")
        body += _page("lin_c", "phys_c", "pmp_write=0")
        pool, _r, _t = self._build(body)
        a, b, c = (self._placed(pool, n, self.gen.domains.pmp) for n in ("phys_a", "phys_b", "phys_c"))
        self.assertIs(a, b)
        self.assertIsNot(a, c)

    def test_budget_overflow_raises(self):
        gen, _pool = self._generator("", _featmgr())
        fm = _featmgr()
        fm.num_pmp_entries = len(gen.pool.pmp_regions) + 2 + 1
        body = _page("lin_a", "phys_a", "pmp_execute=0")
        self._build(body, fm)  # one fits
        with self.assertRaisesRegex(ValueError, r"random_addr\(phys_b\).*no PMP entry left"):
            self._build(body + _page("lin_b", "phys_b", "pmp_write=0"), fm)

    def test_riemap_failure_names_the_domains(self):
        gen, _pool = self._generator(_page("lin_a", "phys_a", "pmp_execute=0"), _featmgr())
        failure = RieMapError("clash", participants=(FailureParticipant(gen.domains.pma), FailureParticipant(gen.domains.pmp)))
        with mock.patch("riescue.dtest_framework.generator.generator.build_page_tables", side_effect=failure), self.assertRaises(RieMapError) as raised:
            gen._place([])
        self.assertIn("the PMA domain", str(raised.exception))
        self.assertIn("the PMP domain", str(raised.exception))

    def test_setup_pmp_off_raises(self):
        fm = _featmgr()
        fm.setup_pmp = False
        with self.assertRaisesRegex(ValueError, "PMP setup is off"):
            self._generator(_page("lin_a", "phys_a", "pmp_read=1"), fm)
        with self.assertRaisesRegex(ValueError, "PMP setup is off"):
            self._build(_LIN.format(lin="lin1") + _MAP.format(lin="lin1", phys="&random", opts=", pmp_read_level0=0"), fm)

    def test_pmp_size_below_granule_raises(self):
        fm = _featmgr()
        fm.pmp_granule = 0x1000
        with self.assertRaisesRegex(ValueError, r"pmp_size=0x40 is below the smallest PMP region 0x1000"):
            self._generator(";#random_addr(name=phys_a, type=physical, size=0x40, and_mask=0xffffffffffffffc0, pmp_size=0x40)\n", fm)

    def test_custom_region_rejected(self):
        fm = _featmgr_custom()
        body = ";#random_addr(name=phys_a, type=physical, size=0x1000, and_mask=0xfffffffffffff000, pmp_read=1, custom_region=probe_buf)\n"
        with self.assertRaisesRegex(ValueError, "pmp_\\* keys cannot be combined with custom_region"):
            self._build(body, fm)

    def test_fixed_address_rejected(self):
        body = ";#random_addr(name=phys_a, type=physical, size=0x1000, and_mask=0xfffffffffffff000, pmp_read=1, fixed_addr=0x90000000)\n"
        with self.assertRaisesRegex(ValueError, "cannot be combined with a fixed or derived address"):
            self._generator(body, _featmgr())

    def test_derived_address_rejected(self):
        body = (
            ";#random_addr(name=phys_a, type=physical, size=0x1000, and_mask=0xfffffffffffff000)\n"
            ";#random_addr(name=phys_b, type=physical, size=0x1000, and_mask=0xfffffffffffff000, pma_cacheable=0, derive_from=phys_a, derive_and_mask=0xfffffffffffff000)\n"
        )
        with self.assertRaisesRegex(ValueError, r"random_addr\(phys_b\).*cannot be combined with a fixed or derived address"):
            self._generator(body, _featmgr())

    def test_guest_physical_rejected(self):
        def to_guest_phys(pool):
            pool.get_parsed_addr("gpa").type = "guest_physical"

        body = ";#random_addr(name=gpa, type=physical, size=0x1000, and_mask=0xfffffffffffff000, pmp_read=1)\n"
        with self.assertRaisesRegex(ValueError, "pmp_\\* does not apply to type=guest_physical"):
            self._build(body, _two_stage(), mutate=to_guest_phys)


def _span_page(lin: str, phys: str, phys_opts: str, size: int = 0x40, pagesize: str = "4kb", lin_opts: str = "") -> str:
    mask = 0xFFFFFFFFFFFFFFFF & ~(size - 1)
    lin_opts = lin_opts or f"size=0x{size:x}, and_mask=0x{mask:x}"
    return (
        f";#random_addr(name={lin}, type=linear, {lin_opts})\n"
        f";#random_addr(name={phys}, type=physical, size=0x{size:x}, and_mask=0x{mask:x}, {phys_opts})\n"
        f";#page_mapping(lin_name={lin}, phys_name={phys}, v=1, r=1, w=1, a=1, d=1, pagesize=['{pagesize}'])\n"
    )


class TestExactSize(PmpAllocFixture):
    """Explicit pma_size / pmp_size: dedicated exact entries around a span that may be smaller than its page."""

    def test_sub_page_pmp_is_exact_and_holds_the_span(self):
        pool, _result, _translation = self._build(_span_page("lin_a", "phys_a", "pmp_size=0x40, pmp_write=0"))
        pmp = self._pmp_of(pool, "phys_a")
        needs = pool.get_parsed_addr("phys_a").needs
        self.assertEqual(set(needs), {self.gen.domains.pmp})
        self.assertEqual((needs[self.gen.domains.pmp].exact_size, needs[self.gen.domains.pmp].share), (0x40, RegionShare.SPAN_MEMBER))
        self.assertEqual(pmp.pmp_size, 0x40)
        self.assertEqual(pmp.pmp_address % 0x40, 0)
        pa, va = self._equ(pool, "phys_a"), self._equ(pool, "lin_a")
        self.assertTrue(pmp.pmp_address <= pa and pa + 0x40 <= pmp.pmp_address + 0x40)
        self.assertEqual(pa & 0xFFF, va & 0xFFF, "VA and PA share the page offset")
        self.assertEqual(self._equ(pool, "pmp_phys_a_size"), 0x40)

    def test_na4_entry(self):
        pool, _result, _translation = self._build(_span_page("lin_a", "phys_a", "pmp_size=4, pmp_write=0", size=4))
        pmp = self._pmp_of(pool, "phys_a")
        self.assertEqual((pmp.pmp_size, self._equ(pool, "phys_a")), (4, pmp.pmp_address))
        (first,) = pool.pmp_regions.encode()[:1]
        self.assertEqual(first.cfg.value & 0x18, 0x10, "NA4")

    def test_exact_regions_are_not_shared(self):
        body = _span_page("lin_a", "phys_a", "pmp_size=0x40, pmp_write=0") + _span_page("lin_b", "phys_b", "pmp_size=0x40, pmp_write=0")
        pool, _result, _translation = self._build(body)
        a, b = self._pmp_of(pool, "phys_a"), self._pmp_of(pool, "phys_b")
        self.assertIsNot(a, b)
        self.assertNotEqual(a.pmp_address, b.pmp_address)

    def test_pma_and_pmp_cross_inside_a_superpage(self):
        opts = "pma_size=0x1000, pma_kind=main, pma_cacheable=0, pma_amo=none, pmp_size=0x40, pmp_write=0"
        pool, _result, _translation = self._build(_span_page("lin_a", "phys_a", opts, pagesize="2mb"))
        pma, pmp = self._pma_of(pool, "phys_a"), self._pmp_of(pool, "phys_a")
        self.assertEqual((pma.pma_size, pmp.pmp_size), (0x1000, 0x40))
        pa = self._equ(pool, "phys_a")
        self.assertTrue(pma.pma_address <= pmp.pmp_address <= pa < pmp.pmp_address + 0x40 <= pma.pma_address + 0x1000)
        self.assertEqual(pa & 0x1FFFFF, self._equ(pool, "lin_a") & 0x1FFFFF)
        self.assertTrue(any(entry is pma for entry in pool.pma_regions.entries()), "new exact PMA registered once")

    def test_pmp_larger_than_page(self):
        pool, _result, _translation = self._build(_span_page("lin_a", "phys_a", "pmp_size=0x10000, pmp_write=0", size=0x1000))
        pmp = self._pmp_of(pool, "phys_a")
        self.assertEqual(pmp.pmp_size, 0x10000)
        pa = self._equ(pool, "phys_a")
        self.assertTrue(pmp.pmp_address <= pa < pmp.pmp_address + 0x10000)

    def test_two_stage_span_offset(self):
        pool, _result, _translation = self._build(_span_page("lin_a", "phys_a", "pmp_size=0x40, pmp_write=0"), fm=_two_stage())
        pa, va = self._equ(pool, "phys_a"), self._equ(pool, "lin_a")
        pmp = self._pmp_of(pool, "phys_a")
        self.assertTrue(pmp.pmp_address <= pa < pmp.pmp_address + 0x40)
        self.assertEqual(pa & 0xFFF, va & 0xFFF)

    def test_masks_hold_inside_a_superpage(self):
        opts = "pma_size=0x10000, pma_kind=main, pma_cacheable=0, pma_amo=none"
        body = _span_page("lin_a", "phys_a", opts, size=0x1000, pagesize="2mb").replace("and_mask=0xfffffffffffff000, pma_size", "and_mask=0xffffffffffff0000, or_mask=0x3000, pma_size")
        for seed in range(6):
            pool, _result, _translation = self._build(body, seed=seed)
            pa, va = self._equ(pool, "phys_a"), self._equ(pool, "lin_a")
            self.assertEqual(pa & 0xFFFF, 0x3000)
            self.assertEqual(pa & 0x1FFFFF, va & 0x1FFFFF)

    def test_linear_masks_and_size_bound_the_offset(self):
        page_aligned = "size=0x200000, and_mask=0xffffffffffe00000"
        pool, _result, _translation = self._build(_span_page("lin_a", "phys_a", "pmp_size=0x40, pmp_write=0", pagesize="2mb", lin_opts=page_aligned))
        self.assertEqual(self._equ(pool, "lin_a") & 0x1FFFFF, 0, "a page-sized lin pins the span to the page start")
        for seed in range(6):
            pool, _result, _translation = self._build(_span_page("lin_a", "phys_a", "pmp_size=0x40, pmp_write=0", pagesize="2mb", lin_opts="size=0x1000, and_mask=0xfffffffffffff000"), seed=seed)
            va = self._equ(pool, "lin_a")
            self.assertEqual(va & 0xFFF, 0)
            self.assertLessEqual((va & 0x1FFFFF) + 0x1000, 0x200000)

    def test_size_larger_than_region_rejected(self):
        with self.assertRaisesRegex(ValueError, "does not fit in pmp_size"):
            self._generator(_span_page("lin_a", "phys_a", "pmp_size=0x40", size=0x80), _featmgr())

    def test_exact_pma_takes_no_page_tables(self):
        fm = _featmgr()
        fm.pte_in_pma_pct = 100
        pool, _result, translation = self._build(_span_page("lin_a", "phys_a", "pma_size=0x1000, pma_kind=main"), fm)
        placed = self._served(pool, "phys_a", self.gen.domains.pma)
        self.assertEqual([translation.need_owners[member].name for member in placed.members], ["phys_a"], "no page-table frame rides in it")
        self.assertEqual(self._pma_of(pool, "phys_a").pma_size, 0x1000)

    def test_shared_pma_with_exact_pmp_respects_pma_slots(self):
        with mock.patch.object(Generator, "_max_pma_regions", return_value=0), self.assertRaisesRegex(ValueError, "no PMA entry is left"):
            self._build(_span_page("lin_a", "phys_a", "pma_kind=io, pma_write=0, pmp_size=0x40, pmp_write=0"))

    def test_span_members_do_not_share_with_plain_addresses(self):
        attrs = "pma_kind=main, pma_cacheable=0, pma_amo=none, pma_write=0"
        body = _page("lin_p", "phys_p", attrs) + _span_page("lin_q", "phys_q", attrs + ", pmp_size=0x100000, pmp_write=0")
        pool, _result, _translation = self._build(body)
        self.assertIsNot(self._pma_of(pool, "phys_p"), self._pma_of(pool, "phys_q"))

    def test_pma_below_4k_rejected(self):
        with self.assertRaisesRegex(ValueError, "below the 4 KiB PMA minimum"):
            self._generator(_span_page("lin_a", "phys_a", "pma_size=0x800"), _featmgr())


class TestPtePmp(PmpAllocFixture):
    _LIN1 = _LIN.format(lin="lin1")

    def _map(self, opts: str) -> str:
        return self._LIN1 + _MAP.format(lin="lin1", phys="&random", opts=", " + opts)

    def _frame_pmp(self, pool, frame):
        """The PMP entry of the region page-table frame ``frame`` of lin1's walk was placed in."""
        return self._pmp_of(pool, self._frame_name("lin1", frame))

    def _frame_pma(self, pool, frame):
        return self._pma_of(pool, self._frame_name("lin1", frame))

    @staticmethod
    def _steps(result, translation, two_stage: bool = False) -> dict:
        name = "map_hyp" if two_stage else "map_os"
        space = next(s for s in result.spaces() if translation.space_names.get(s.space) == name)
        page = next(page for page, names in translation.page_names.items() if names[0] == "lin1" and page.space is space.space)
        va, _pa = result.address_of(page)
        steps, _ = space.walk(va)
        return {step.level: step for step in steps}

    def test_plain_and_nonleaf_cover_own_walk(self):
        pool, result, translation = self._build(self._map("pmp_write=0, pmp_execute=0, pmp_write_nonleaf=0, pmp_execute_nonleaf=0"))
        frames = self._pte_needs(pool, "lin1")
        self.assertEqual(set(frames), {(0, None), (1, None), (2, None)})
        self.assertNotIn(self.gen.domains.pma, frames[(0, None)])
        self.assertIsNone(self._placed(pool, self._frame_name("lin1", (0, None)), self.gen.domains.pma))
        pmp = self._frame_pmp(pool, (0, None))
        self.assertEqual((pmp.pmp_name, pmp.perm_key()), ("pmp_pte_lin1_level0", (1, 0, 0)))
        self.assertTrue(all(self._frame_pmp(pool, frame) is pmp for frame in frames), "frames with equal permissions share one region")
        self.assertIn(pmp, pool.pmp_regions.requested)
        for level, step in self._steps(result, translation).items():
            self.assertTrue(self._contains(pmp, step.pte_addr), f"level {level}")

    def test_plain_names_the_leaf_table(self):
        pool, result, translation = self._build(self._map("pmp_read=0"))
        self.assertEqual(set(self._pte_needs(pool, "lin1")), {(0, None)})
        pmp = self._frame_pmp(pool, (0, None))
        self.assertEqual(pmp.perm_key(), (0, 0, 1), "execute defaults to 1; write follows the read")
        steps = self._steps(result, translation)
        self.assertTrue(self._contains(pmp, steps[0].pte_addr))
        self.assertFalse(self._contains(pmp, steps[1].pte_addr))

    def test_level_key_overlays_symbolic(self):
        pool, result, translation = self._build(self._map("pmp_execute_nonleaf=0, pmp_read_level1=0"))
        self.assertEqual(set(self._pte_needs(pool, "lin1")), {(1, None), (2, None)})
        root, level1 = self._frame_pmp(pool, (2, None)), self._frame_pmp(pool, (1, None))
        self.assertEqual(level1.perm_key(), (0, 0, 0), "execute from _nonleaf; write follows the read")
        self.assertEqual(level1.pmp_name, "pmp_pte_lin1_level1")
        self.assertEqual(root.perm_key(), (1, 1, 0))
        steps = self._steps(result, translation)
        self.assertTrue(self._contains(level1, steps[1].pte_addr))
        self.assertFalse(self._contains(root, steps[1].pte_addr))
        self.assertTrue(self._contains(root, steps[2].pte_addr))

    def test_combined_with_pma_on_one_key(self):
        pool, result, translation = self._build(self._map("pma_cacheable_level0=0, pmp_execute_level0=0"))
        pma, pmp = self._frame_pma(pool, (0, None)), self._frame_pmp(pool, (0, None))
        self.assertEqual((pma.pma_name, pmp.pmp_name), ("pma_pte_lin1_level0", "pmp_pte_lin1_level0"))
        self.assertEqual((pmp.pmp_address, pmp.pmp_size), (pma.pma_address, pma.pma_size))
        self.assertTrue(self._contains(pmp, self._steps(result, translation)[0].pte_addr))

    def test_pma_frame_stays_walkable_unless_the_key_says_otherwise(self):
        pool, _result, _translation = self._build(self._map("pma_cacheable_level0=0"))
        space = self.gen._pma_space
        leaf = self._pte_needs(pool, "lin1")[(0, None)][self.gen.domains.pma].cube
        self.assertEqual(set(space.constrained(leaf)), {"kind", "cacheable", "read", "write", "pt_read", "pt_write"})
        plain = to_label(PmaAttrs(), space)
        self.assertTrue(space.satisfies(space.replace(plain, {"cacheable": False}), leaf))
        self.assertFalse(space.satisfies(space.replace(plain, {"cacheable": False, "read": False}), leaf))
        self.assertTrue(self._frame_pma(pool, (0, None)).attrs.pt_read)

    def test_pma_frame_takes_the_access_its_keys_name(self):
        pool, _result, _translation = self._build(self._map("pma_read_level0=0, pma_pt_read_level0=0"))
        attrs = self._frame_pma(pool, (0, None)).attrs
        self.assertFalse(attrs.read or attrs.write or attrs.pt_read or attrs.pt_write)

    def test_symbolic_pmp_and_level_pma_resolve_to_one_frame(self):
        pool, _result, _translation = self._build(self._map("pmp_execute=0, pma_cacheable_level0=0"))
        self.assertEqual(set(self._pte_needs(pool, "lin1")), {(0, None)})
        self.assertEqual(self._frame_pmp(pool, (0, None)).perm_key(), (1, 1, 0), "the leaf frame takes the plain pmp_*")
        self.assertIsNotNone(self._placed(pool, self._frame_name("lin1", (0, None)), self.gen.domains.pma))

    def test_gstage_selectors(self):
        pool, result, translation = self._build(self._map("pmp_write=0, pmp_execute_nonleaf_gleaf=0, pmp_execute_level0_glevel0=1, pmp_read_level0_glevel0=0"), _two_stage())
        self.assertEqual(self._frame_pmp(pool, (0, None)).perm_key(), (1, 0, 1))
        self.assertEqual(self._frame_pmp(pool, (0, 0)).perm_key(), (0, 0, 1), "the concrete key overlays _nonleaf_gleaf")
        steps = self._steps(result, translation)
        g = next(s for s in result.spaces() if s.is_gstage)
        for level, step in steps.items():
            gsteps, _ = g.walk(step.pte_addr & ~0xFFF)
            gleaf = next(s for s in gsteps if s.leaf)
            self.assertTrue(self._contains(self._frame_pmp(pool, (level, gleaf.level)), gleaf.pte_addr), f"VS level {level} g-leaf table")
        self.assertTrue(self._contains(self._frame_pmp(pool, (0, None)), steps[0].pte_backing_addr), "VS leaf table HPA")

    def test_illegal_perms_raise(self):
        with self.assertRaisesRegex(ValueError, r"illegal pmp_\*"):
            self._build(self._map("pmp_read=0, pmp_write=1"))


if __name__ == "__main__":
    unittest.main(verbosity=2)
