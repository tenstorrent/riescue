# SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC
# SPDX-License-Identifier: Apache-2.0

# pyright: reportOptionalMemberAccess=false, reportOptionalOperand=false, reportArgumentType=false

"""Tests for the programmable-entries description (riescue.dtest_framework.lib.pma.entries)."""

import unittest

from riescue.dtest_framework.lib.pma.attrs import AmoClass, PmaAttrs, PmaKind, RsrvClass, from_label, to_label
from riescue.dtest_framework.lib.pma.entries import Fixed, Masked, PmaEntries, PteBase, PteRule, Range, Slot, SlotState, Stage
from riescue.riemap.labels import AttrField


def _legal(a: PmaAttrs) -> bool:
    if a.kind is PmaKind.MAIN and a.cacheable:
        return a.amo is AmoClass.CASQ and a.rsrv is RsrvClass.EVENTUAL
    return a.amo is AmoClass.NONE and a.rsrv is RsrvClass.NONE


def _boot(entries, featmgr) -> str:
    return "\n".join(f"csrw {0xBC0 + e.index:#x}, t0" for e in entries)


def _entries(**kw) -> PmaEntries:
    slots = {range(0, 14): Slot(SlotState.RW, Masked()), range(14, 16): Slot(SlotState.OPAQUE)}
    return PmaEntries(slots=kw.pop("slots", slots), legal=kw.pop("legal", _legal), boot_code=_boot, **kw)


class TestShapes(unittest.TestCase):
    def test_masked_min_size_must_be_a_power_of_two(self):
        with self.assertRaises(ValueError):
            Masked(min_size=0x1800)

    def test_range_granule_must_be_a_power_of_two(self):
        with self.assertRaises(ValueError):
            Range(granule=3)

    def test_fixed_needs_a_size(self):
        with self.assertRaises(ValueError):
            Fixed(first=0, size=0)


class TestSlot(unittest.TestCase):
    def test_single_shape_becomes_a_tuple(self):
        self.assertEqual(Slot(SlotState.RW, Masked()).shapes, (Masked(),))
        self.assertEqual(Slot(SlotState.RW, (Masked(), Range())).shapes, (Masked(), Range()))

    def test_rw_needs_a_shape(self):
        with self.assertRaisesRegex(ValueError, "RW slot needs a match shape"):
            Slot(SlotState.RW)

    def test_const_needs_attrs_and_a_fixed_match(self):
        with self.assertRaises(ValueError):
            Slot(SlotState.CONST, Fixed(0, 0x1000))
        with self.assertRaises(ValueError):
            Slot(SlotState.CONST, Masked(), attrs=PmaAttrs())
        Slot(SlotState.CONST, Fixed(0, 0x1000), attrs=PmaAttrs.io())


class TestPmaEntries(unittest.TestCase):
    def test_slot_lookup_and_count(self):
        e = _entries()
        self.assertEqual(e.count, 16)
        self.assertIs(e.slot(3).state, SlotState.RW)
        self.assertIs(e.slot(15).state, SlotState.OPAQUE)
        self.assertEqual(e.indices(SlotState.OPAQUE), [14, 15])
        with self.assertRaises(IndexError):
            e.slot(16)

    def test_overlapping_slot_ranges_are_rejected(self):
        with self.assertRaisesRegex(ValueError, "overlaps an earlier one"):
            _entries(slots={range(0, 8): Slot(SlotState.RW, Masked()), range(4, 12): Slot(SlotState.OPAQUE)})

    def test_boot_code_is_called_with_the_chosen_entries(self):
        from riescue.dtest_framework.lib.pma.entries import PmaEntry

        self.assertEqual(_entries().boot_code([PmaEntry(3, 0x9000_0000, 0x1_0000, PmaAttrs.io())], None), "csrw 0xbc3, t0")

    def test_legal_labels_are_exactly_what_legal_accepts(self):
        e = _entries()
        attrs = [from_label(label, e.space) for label in e.legal_labels()]
        self.assertTrue(attrs)
        self.assertTrue(all(_legal(a) for a in attrs))
        # cacheable main memory with every permission combination, and nothing with atomics off-cacheable
        cacheable = [a for a in attrs if a.kind is PmaKind.MAIN and a.cacheable]
        self.assertEqual(len(cacheable), 8)
        self.assertTrue(all(a.amo is AmoClass.CASQ for a in cacheable))
        self.assertIn(PmaAttrs(), attrs)
        self.assertIn(PmaAttrs.io(), attrs)

    def test_attributes_that_do_not_vary_keep_the_default_for_the_kind(self):
        attrs = [from_label(label, _entries().space) for label in _entries().legal_labels()]
        self.assertTrue(all(a.idempotent_read == (a.kind is PmaKind.MAIN) for a in attrs))
        self.assertTrue(all(a.coherent for a in attrs))

    def test_page_table_access_follows_read_and_write_unless_it_varies(self):
        attrs = [from_label(label, _entries().space) for label in _entries().legal_labels()]
        self.assertTrue(all((a.pt_read, a.pt_write) == (a.kind is PmaKind.MAIN and a.read, a.kind is PmaKind.MAIN and a.write) for a in attrs))
        self.assertTrue(any(not a.pt_read for a in attrs if a.kind is PmaKind.MAIN))
        free = _entries(varies=("read", "pt_read"))
        self.assertTrue(any(a.pt_read and not a.read for a in (from_label(label, free.space) for label in free.legal_labels())))

    def test_legal_is_asked_once_per_candidate(self):
        calls = []

        def legal(a):
            calls.append(a)
            return True

        e = _entries(legal=legal, varies=("read",))
        first = e.legal_labels()
        self.assertEqual(len(calls), 2 * 2)
        self.assertIs(e.legal_labels(), first)
        self.assertEqual(len(calls), 4)

    def test_custom_attributes_always_vary(self):
        e = _entries(legal=lambda a: True, varies=(), attr_fields=(AttrField("bufferable", ("none", "full")),))
        values = {from_label(label, e.space).custom_value("bufferable") for label in e.legal_labels()}
        self.assertEqual(values, {"none", "full"})

    def test_unknown_varies_name_is_an_error(self):
        with self.assertRaisesRegex(ValueError, "unknown attribute 'speed'"):
            _entries(varies=("speed",))


class TestPteRule(unittest.TestCase):
    def test_meet_lowers_and_never_raises(self):
        e = _entries()
        rule = PteRule(stage=(Stage.S, Stage.VS), when={"pbmt": 1}, meet={"amo": AmoClass.NONE, "rsrv": RsrvClass.NONE})
        lowered = from_label(rule.apply(to_label(PmaAttrs(), e.space), e.space), e.space)
        self.assertIs(lowered.amo, AmoClass.NONE)
        self.assertIs(lowered.rsrv, RsrvClass.NONE)
        swap = PteRule(stage=(Stage.S,), when={"pbmt": 1}, meet={"amo": AmoClass.SWAP})
        self.assertIs(from_label(swap.apply(to_label(PmaAttrs.io(), e.space), e.space), e.space).amo, AmoClass.NONE)

    def test_set_overrides(self):
        e = _entries()
        rule = PteRule(stage=(Stage.S,), when={"vendor_nc": 1}, gate={"mxstatus.MAEE": 1}, set={"cacheable": False}, base=PteBase.NONE)
        self.assertFalse(from_label(rule.apply(to_label(PmaAttrs(), e.space), e.space), e.space).cacheable)
        self.assertEqual(rule.gate, {"mxstatus.MAEE": 1})

    def test_meet_on_an_unordered_attribute_is_an_error(self):
        e = _entries()
        rule = PteRule(stage=(Stage.S,), when={}, meet={"cacheable": False})
        with self.assertRaisesRegex(ValueError, "'cacheable' is not ordered"):
            rule.apply(to_label(PmaAttrs(), e.space), e.space)


if __name__ == "__main__":
    unittest.main()
