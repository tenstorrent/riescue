# SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC
# SPDX-License-Identifier: Apache-2.0

# pyright: reportOptionalMemberAccess=false, reportOptionalOperand=false, reportArgumentType=false

"""PMA requests against cores that are not Tenstorrent's: a hardwired map, settable slices, priority order."""

import unittest

from riescue.dtest_framework.lib.pma.attrs import PmaAttrs, PmaKind
from riescue.dtest_framework.lib.pma.entries import Fixed, Masked, PmaEntries, Rank, Slot, SlotState
from riescue.dtest_framework.lib.pma.request import PmaUnsupportedError
from riescue.dtest_framework.runtime.loader import free_pma_entries
from riescue.riemap.errors import RieMapError
from riescue.riemap.memory import DramRange, IoRange, Memory
from tests.dtest_framework.generator.pmp_alloc_test import PmpAllocFixture, _page
from tests.dtest_framework.generator.pt_request_builder_driver_test import _featmgr

_DRAM = DramRange(name="dram", start=0x8000_0000, size=0x1_0000_0000, cacheable=True)
_SLICE = 0x1000_0000


def _no_code(entries, featmgr) -> str:
    return ""


def _featmgr_with(entries: PmaEntries, io=()):
    fm = _featmgr()
    fm.memory = Memory(dram_ranges=(_DRAM,), io_ranges=tuple(io))
    fm.pma_entries = entries
    return fm


def _slices() -> PmaEntries:
    return PmaEntries(slots={range(32): Slot(SlotState.RW, Fixed(first=0, size=_SLICE))}, legal=lambda a: a.kind is PmaKind.MAIN or not a.cacheable, boot_code=_no_code, varies=("cacheable",))


class TestHardwiredMap(PmpAllocFixture):
    UART = IoRange(name="uart", start=0x1000_0000, size=0x1_0000, test_access=True, attrs=(("execute", False),))

    def test_a_range_that_satisfies_the_request_hosts_the_page(self):
        fm = _featmgr_with(PmaEntries.hardwired(), io=(self.UART,))
        pool, _result, _translation = self._build(_page("lin_dev", "phys_dev", "pma_kind=io, pma_execute=0"), fm)
        region = pool.get_parsed_addr("phys_dev").pma_info
        self.assertEqual((region.pma_address, region.pma_size), (self.UART.start, self.UART.size))
        self.assertTrue(self.UART.start <= self._equ(pool, "phys_dev") < self.UART.start + self.UART.size)

    def test_page_lands_in_a_declared_range_not_between_two(self):
        far = IoRange(name="far", start=0x2000_0000, size=0x1000, test_access=True, attrs=self.UART.attrs)
        near = IoRange(name="near", start=0x1000_0000, size=0x1000, test_access=True, attrs=self.UART.attrs)
        for seed in range(8):
            fm = _featmgr_with(PmaEntries.hardwired(), io=(near, far))
            pool, _result, _translation = self._build(_page("lin_dev", "phys_dev", "pma_kind=io, pma_execute=0"), fm, seed=seed)
            self.assertIn(self._equ(pool, "phys_dev"), (near.start, far.start))

    def test_nothing_to_create_an_entry_with(self):
        fm = _featmgr_with(PmaEntries.hardwired(), io=(self.UART,))
        with self.assertRaisesRegex(PmaUnsupportedError, "no existing region has kind=main, read=true, write=true, cacheable=false with room, and no PMA entry is left"):
            self._build(_page("lin_nc", "phys_nc", "pma_cacheable=0"), fm)

    def test_an_alias_range_is_never_drawn_from(self):
        mirror = IoRange(name="mirror", start=0x2000_0000, size=0x1_0000, test_access=True, alias_of="uart")
        fm = _featmgr_with(PmaEntries.hardwired(), io=(self.UART, mirror))
        gen, _pool = self._generator("", fm)
        self.assertEqual([(r.overlaps(mirror.start, mirror.size), r.overlaps(self.UART.start, self.UART.size)) for r in gen._alias_exclusions], [(True, False)])

    def test_a_request_never_lands_in_an_alias(self):
        # One page of real storage and a larger alias of it: the second request has nowhere to go.
        uart = IoRange(name="uart", start=0x1000_0000, size=0x1000, test_access=True, attrs=(("execute", False),))
        # The alias satisfies the request too: on a channel it is a region of its own, with equal attributes it is merged into the uart's.
        for mirror_attrs, mirror_start in (((*uart.attrs, ("channel", 0)), 0x0800_0000), (uart.attrs, uart.start + uart.size)):
            with self.subTest(mirror_attrs=mirror_attrs):
                mirror = IoRange(name="mirror", start=mirror_start, size=0x1_0000, test_access=True, attrs=mirror_attrs, alias_of="uart")
                fm = _featmgr_with(PmaEntries.hardwired(), io=(mirror, uart))
                for seed in range(4):
                    pool, _result, _translation = self._build(_page("lin_a", "phys_a", "pma_kind=io, pma_execute=0"), fm, seed=seed)
                    self.assertEqual(self._equ(pool, "phys_a"), uart.start)
                with self.assertRaises((PmaUnsupportedError, RieMapError)):
                    self._build(_page("lin_a", "phys_a", "pma_kind=io, pma_execute=0") + _page("lin_b", "phys_b", "pma_kind=io, pma_execute=0"), fm)

    def test_fixed_map_that_outranks_entries_gets_no_new_entry(self):
        entries = PmaEntries(slots={range(8): Slot(SlotState.RW, Masked())}, legal=lambda a: True, boot_code=_no_code, fixed_wins=True)
        with self.assertRaisesRegex(PmaUnsupportedError, "the fixed memory map outranks any entry"):
            self._build(_page("lin_nc", "phys_nc", "pma_cacheable=0"), _featmgr_with(entries))


class TestSettableSlices(PmpAllocFixture):
    def _slices_claimed(self, pool) -> list:
        """Entry indices of the fixed slices the solve claimed."""
        return [placed.host.tag for placed in pool.allocation_result.domain_regions(self.gen.domains.pma) if placed.host is not None and isinstance(placed.host.tag, int)]

    def _slices_offered(self) -> list:
        return [host.tag for host in self.gen.domains.pma.hosts if isinstance(host.tag, int)]

    def test_a_request_claims_a_slice_over_memory_and_lands_inside_it(self):
        pool, _result, _translation = self._build(_page("lin_nc", "phys_nc", "pma_cacheable=0"), _featmgr_with(_slices()))
        region = pool.get_parsed_addr("phys_nc").pma_info
        self.assertEqual(region.pma_name, f"pma_slice_{region.entry_index}")
        self.assertEqual((region.pma_address, region.pma_size), (region.entry_index * _SLICE, _SLICE))
        self.assertEqual(region.attrs, PmaAttrs(cacheable=False))
        self.assertGreaterEqual(region.pma_address, _DRAM.start)
        self.assertTrue(region.pma_address <= self._equ(pool, "phys_nc") < region.pma_address + _SLICE)

    def test_a_second_request_it_satisfies_shares_the_slice(self):
        body = _page("lin_a", "phys_a", "pma_cacheable=0") + _page("lin_b", "phys_b", "pma_cacheable=0")
        pool, _result, _translation = self._build(body, _featmgr_with(_slices()))
        region = pool.get_parsed_addr("phys_a").pma_info
        self.assertIs(region, pool.get_parsed_addr("phys_b").pma_info)
        self.assertEqual(self._slices_claimed(pool), [region.entry_index], "one slice claimed")
        self.assertGreater(len(self._slices_offered()), 1)
        self.assertEqual([r.pma_name for r in pool.pma_regions.entries() if r.pma_name.startswith("pma_slice_")], [f"pma_slice_{region.entry_index}"], "the other slices stay free")

    def test_a_request_the_memory_map_satisfies_takes_no_slice(self):
        pool, _result, _translation = self._build(_page("lin_a", "phys_a", "pma_min_amo=swap"), _featmgr_with(_slices()))
        self.assertEqual(self._slices_claimed(pool), [])
        self.assertFalse(any(r.pma_name.startswith("pma_slice_") for r in pool.pma_regions.entries()))
        self.assertEqual(pool.get_parsed_addr("phys_a").pma_info.pma_address, _DRAM.start)

    def test_an_exact_size_cannot_be_met_by_a_slice(self):
        with self.assertRaisesRegex(PmaUnsupportedError, "no PMA entry is left"):
            self._build(_page("lin_a", "phys_a", "pma_cacheable=0, pma_size=0x2000"), _featmgr_with(_slices()))


class TestEntryOrder(unittest.TestCase):
    def _entries(self, rank) -> PmaEntries:
        slots = {range(0, 2): Slot(SlotState.OPAQUE), range(2, 6): Slot(SlotState.RW, Masked()), range(6, 8): Slot(SlotState.RW, Fixed(0, _SLICE))}
        return PmaEntries(slots=slots, legal=lambda a: True, boot_code=_no_code, rank=rank)

    def test_best_priority_first_and_slices_left_out(self):
        self.assertEqual(free_pma_entries(self._entries(Rank.LOWEST_INDEX)), [2, 3, 4, 5])
        self.assertEqual(free_pma_entries(self._entries(Rank.HIGHEST_INDEX)), [5, 4, 3, 2])


if __name__ == "__main__":
    unittest.main()
