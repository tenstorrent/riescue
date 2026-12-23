# SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC
# SPDX-License-Identifier: Apache-2.0

# pyright: reportOptionalMemberAccess=false, reportOptionalOperand=false, reportArgumentType=false

"""Tests for the Tenstorrent pmacfg entries (riescue.dtest_framework.lib.pma.tt_pmacfg)."""

import unittest

from riescue.lib.rand import RandNum
from riescue.dtest_framework.lib.pma.attrs import AmoClass, PmaAttrs, PmaKind, RsrvClass, from_label, to_label
from riescue.dtest_framework.lib.pma.entries import PmaEntry, SlotState
from riescue.dtest_framework.lib.pma.tt_pmacfg import (
    PMA_DRAM_CATCHALL,
    PMA_DRAM_CATCHALL_NO_ROUTING,
    PMA_IO_CATCHALL,
    PMACFG_ROUTING_BIT,
    PMAMASK_ADDR_BITS,
    TtCore,
    TtRouting,
    entry_code,
    pmacfg_attrs,
    pmacfg_value,
    pmamask_value,
    tt_entries,
)


class _Core(unittest.TestCase):
    core = TtCore.CURRENT
    ncio_atomics = False

    def entries(self, **kw):
        return tt_entries(self.core, ncio_atomics=self.ncio_atomics, **kw)

    def legal_attrs(self):
        e = self.entries()
        return [from_label(label, e.space) for label in e.legal_labels()]

    def assert_round_trips(self):
        e = self.entries()
        for label in e.legal_labels():
            attrs = from_label(label, e.space)
            value = pmacfg_value(0x9000_0000, 0x1_0000, attrs, self.core)
            self.assertEqual(to_label(pmacfg_attrs(value, self.core), e.space), label, attrs)


class TestCurrentLegality(_Core):
    def test_cacheable_memory_is_pinned_to_full_atomics(self):
        cacheable = [a for a in self.legal_attrs() if a.kind is PmaKind.MAIN and a.cacheable]
        self.assertTrue(cacheable)
        self.assertTrue(all(a.amo is AmoClass.CASQ and a.rsrv is RsrvClass.EVENTUAL for a in cacheable))

    def test_memory_permissions_are_all_or_nothing(self):
        perms = {(a.read, a.write, a.execute) for a in self.legal_attrs() if a.kind is PmaKind.MAIN}
        self.assertEqual(perms, {(True, True, True), (False, False, False)})

    def test_io_never_writes_without_read_and_is_never_cacheable(self):
        io = [a for a in self.legal_attrs() if a.kind is PmaKind.IO]
        self.assertTrue(io)
        self.assertFalse(any(a.cacheable or (a.write and not a.read) for a in io))
        self.assertEqual({a.channel for a in io}, {None, 0, 1})

    def test_no_atomics_off_cacheable_memory_by_default(self):
        others = [a for a in self.legal_attrs() if not (a.kind is PmaKind.MAIN and a.cacheable)]
        self.assertTrue(all(a.amo is AmoClass.NONE and a.rsrv is RsrvClass.NONE for a in others))

    def test_combining_is_an_io_attribute(self):
        self.assertFalse(any(a.custom_value("combining") for a in self.legal_attrs() if a.kind is PmaKind.MAIN))
        self.assertTrue(any(a.custom_value("combining") for a in self.legal_attrs() if a.kind is PmaKind.IO))

    def test_there_is_no_routing_attribute(self):
        self.assertEqual([f.name for f in self.entries().attr_fields], ["combining"])

    def test_every_legal_set_round_trips_through_the_encoding(self):
        self.assert_round_trips()


class TestNcioAtomics(_Core):
    ncio_atomics = True

    def test_nc_and_io_choose_amo_and_reservation_independently(self):
        nc = {(a.amo, a.rsrv) for a in self.legal_attrs() if a.kind is PmaKind.MAIN and not a.cacheable}
        expected = {(amo, rsrv) for amo in (AmoClass.NONE, AmoClass.CASQ) for rsrv in (RsrvClass.NONE, RsrvClass.NON_EVENTUAL)}
        self.assertEqual(nc, expected)
        self.assertEqual({(a.amo, a.rsrv) for a in self.legal_attrs() if a.kind is PmaKind.IO}, expected)

    def test_every_legal_set_round_trips_through_the_encoding(self):
        self.assert_round_trips()


class TestLegacy(_Core):
    core = TtCore.LEGACY

    def test_atomics_only_on_cacheable_memory(self):
        for a in self.legal_attrs():
            cacheable_memory = a.kind is PmaKind.MAIN and a.cacheable
            self.assertEqual(a.amo is not AmoClass.NONE, cacheable_memory)

    def test_routing_follows_the_shape(self):
        for a in self.legal_attrs():
            routing = a.custom_value("routing")
            if a.kind is PmaKind.IO:
                self.assertIs(routing, TtRouting.NONCOHERENT)
            elif a.cacheable:
                self.assertIs(routing, TtRouting.COHERENT)
        nc = {a.custom_value("routing") for a in self.legal_attrs() if a.kind is PmaKind.MAIN and not a.cacheable}
        self.assertEqual(nc, set(TtRouting))

    def test_every_legal_set_round_trips_through_the_encoding(self):
        self.assert_round_trips()


class TestSlots(_Core):
    def test_default_layout(self):
        e = self.entries()
        self.assertEqual(e.count, 64)
        self.assertEqual(e.indices(SlotState.RW), list(range(62)))
        self.assertEqual(e.indices(SlotState.CONST), [62, 63])
        self.assertFalse(e.slot(62).attrs.cacheable)
        self.assertIs(e.slot(63).attrs.kind, PmaKind.MAIN)

    def test_user_and_moved_entries_are_opaque(self):
        e = self.entries(num_pmas=32, user_programmable=4, shift_on_load=3)
        self.assertEqual(e.indices(SlotState.OPAQUE), [0, 1, 2, 3, 27, 28, 29])
        self.assertEqual(e.indices(SlotState.RW), list(range(4, 27)))

    def test_too_many_reserved_entries_is_an_error(self):
        with self.assertRaises(ValueError):
            self.entries(num_pmas=8, user_programmable=5, shift_on_load=2)

    def test_pbmt_rule_strips_atomics(self):
        e = self.entries()
        self.assertEqual(len(e.pte_rules), 2)
        stripped = from_label(e.pte_rules[0].apply(to_label(PmaAttrs(custom=(("combining", False),)), e.space), e.space), e.space)
        self.assertIs(stripped.amo, AmoClass.NONE)
        self.assertEqual(self.entries(pbmt_strips_atomics=False).pte_rules, ())


class TestBootCode(_Core):
    def io(self, index, base, size, **kw):
        return PmaEntry(index, base, size, PmaAttrs.io(custom=(("combining", False),), **kw))

    def test_nothing_to_program_emits_nothing(self):
        self.assertEqual(self.entries().boot_code([], None), "")

    def test_each_entry_is_written_with_its_pmacfg_value(self):
        entry = self.io(3, 0x9000_0000, 0x1_0000, execute=False)
        code = self.entries(num_pmas=16).boot_code([entry], None)
        value = pmacfg_value(0x9000_0000, 0x1_0000, entry.attrs, self.core)
        self.assertEqual(value, 16 << 58 | 0x9000_0000 | 1 << 3 | 0b011)
        self.assertIn(f"li t0, 0x{value:x}\n                csrw 0x7e3, t0", code)

    def test_catchalls_come_first_and_unused_entries_are_invalidated(self):
        code = self.entries(num_pmas=16).boot_code([self.io(3, 0x9000_0000, 0x1000)], None)
        self.assertLess(code.index(f"0x{PMA_IO_CATCHALL:x}"), code.index("csrw 0x7e3, t0"))
        self.assertIn(f"0x{PMA_DRAM_CATCHALL_NO_ROUTING:x}", code)
        for index in range(14):
            self.assertEqual(f"# Invalidate pmacfg{index}\n" in code, index != 3, index)
        self.assertNotIn("# Invalidate pmacfg14", code)

    def test_user_entries_are_left_alone_unless_zeroed(self):
        entry = self.io(4, 0x9000_0000, 0x1000)
        self.assertNotIn("# Invalidate pmacfg0\n", self.entries(num_pmas=16, user_programmable=2).boot_code([entry], None))
        self.assertIn("# Invalidate pmacfg0\n", self.entries(num_pmas=16, user_programmable=2, zero_user_entries=True).boot_code([entry], None))

    def test_entry_outside_the_programmable_range_is_an_error(self):
        with self.assertRaisesRegex(ValueError, "outside the programmable entries"):
            self.entries(num_pmas=16, user_programmable=2).boot_code([self.io(1, 0x9000_0000, 0x1000)], None)

    def test_moved_bootrom_entries_are_copied_first(self):
        code = self.entries(num_pmas=16, shift_on_load=2).boot_code([], None)
        self.assertIn("# Move bootrom pmacfg0/pmamask0 to entry 12", code)
        self.assertLess(code.index("Move bootrom pmacfg1"), code.index("PMA catchall"))

    def test_entries_above_fifteen_are_indirect_and_masks_follow_cfg(self):
        entry = PmaEntry(20, 0x9000_0000, 0x1000, PmaAttrs.io(custom=(("combining", True),)), mask=0xF000_0000)
        code = self.entries().boot_code([entry], None)
        self.assertIn("csrw miselect, t1", code)
        self.assertLess(code.index("csrw mireg, t0"), code.index("csrw mireg2, t0"))

    def test_indirect_roll_uses_the_given_rng(self):
        entry = self.io(3, 0x9000_0000, 0x1000)
        a = self.entries(num_pmas=16, indirect_pct=50, rng=RandNum(seed=7)).boot_code([entry], None)
        b = self.entries(num_pmas=16, indirect_pct=50, rng=RandNum(seed=7)).boot_code([entry], None)
        self.assertEqual(a, b)


class TestLegacyBootCode(_Core):
    core = TtCore.LEGACY

    def test_dram_catchall_keeps_the_routing_bit(self):
        entry = PmaEntry(3, 0x9000_0000, 0x1000, PmaAttrs.io(custom=(("combining", False), ("routing", TtRouting.NONCOHERENT))))
        self.assertIn(f"0x{PMA_DRAM_CATCHALL:x}", self.entries(num_pmas=16).boot_code([entry], None))

    def test_boot_code_emits_the_entry_code_of_each_value(self):
        attrs = PmaAttrs(cacheable=False, amo=AmoClass.NONE, rsrv=RsrvClass.NONE, custom=(("combining", False), ("routing", TtRouting.NONCOHERENT)))
        code = self.entries(num_pmas=16).boot_code([PmaEntry(5, 0x8000_0000, 0x2000, attrs)], None)
        value = pmacfg_value(0x8000_0000, 0x2000, attrs, self.core)
        self.assertFalse(value & PMACFG_ROUTING_BIT)
        self.assertIn(entry_code(5, value, 0, "requested base:0x80000000, size:0x2000"), code)


class TestRuntimeCode(unittest.TestCase):
    IO_RO = PmaAttrs.io(write=False, execute=False)
    REGS = ("t5", "t6")

    def setUp(self):
        entries = tt_entries()
        assert entries.write_code is not None and entries.clear_code is not None
        self.write_code, self.clear_code = entries.write_code, entries.clear_code

    def test_numeric_base_is_one_constant(self):
        code = self.write_code(PmaEntry(3, 0x9000_0000, 0x1000, self.IO_RO), self.REGS)
        self.assertEqual(code.splitlines(), [f"li t5, 0x{pmacfg_value(0x9000_0000, 0x1000, self.IO_RO, TtCore.CURRENT):x}", "csrw 0x7e3, t5"])

    def test_link_time_base_is_ored_in(self):
        code = self.write_code(PmaEntry(0, 0, 0x1000, self.IO_RO, symbol="page_phys"), self.REGS)
        self.assertEqual(code.splitlines()[1:], ["li t6, page_phys", "or t5, t5, t6", "csrw 0x7e0, t5"])

    def test_entries_above_the_direct_csrs_go_through_miselect(self):
        select = f"0x{0x8000000000000000 | 20:x}"
        self.assertEqual(self.write_code(PmaEntry(20, 0x9000_0000, 0x1000, self.IO_RO), self.REGS).splitlines()[1:], [f"li t6, {select}", "csrw miselect, t6", "csrw mireg, t5"])
        self.assertEqual(self.clear_code(20, self.REGS).splitlines(), [f"li t5, {select}", "csrw miselect, t5", "csrw mireg, x0"])
        self.assertEqual(self.clear_code(1, self.REGS), "csrw 0x7e1, x0")


class TestEncoding(unittest.TestCase):
    NC = PmaAttrs(cacheable=False, amo=AmoClass.NONE, rsrv=RsrvClass.NONE)

    def value(self, attrs, core=TtCore.CURRENT, size=0x1000):
        return pmacfg_value(0x8000_0000, size, attrs, core)

    def atomics(self, attrs):
        return (self.value(attrs) >> 5) & 3

    def test_legacy_routing_defaults_to_coherent(self):
        self.assertTrue(self.value(PmaAttrs(), TtCore.LEGACY) & PMACFG_ROUTING_BIT)
        self.assertTrue(self.value(self.NC, TtCore.LEGACY) & PMACFG_ROUTING_BIT)
        self.assertFalse(self.value(PmaAttrs.io(), TtCore.LEGACY) & PMACFG_ROUTING_BIT)

    def test_legacy_routing_is_bit_8(self):
        for routing in TtRouting:
            value = self.value(self.NC.replace(custom=(("routing", routing),)), TtCore.LEGACY)
            self.assertEqual(bool(value & PMACFG_ROUTING_BIT), routing is TtRouting.COHERENT)
            self.assertIs(pmacfg_attrs(value, TtCore.LEGACY).custom_value("routing"), routing)

    def test_cacheable_memory_holds_only_full_atomics(self):
        legal = tt_entries().legal
        full = self.value(PmaAttrs())
        self.assertTrue(legal(pmacfg_attrs(full, TtCore.CURRENT)))
        for atomics in (0b00, 0b01, 0b10):
            self.assertFalse(legal(pmacfg_attrs(full & ~(0b11 << 5) | atomics << 5, TtCore.CURRENT)), atomics)

    def test_legality_of_attributes_without_the_custom_fields(self):
        for core in TtCore:
            self.assertTrue(tt_entries(core).legal(PmaAttrs()))

    def test_current_core_never_sets_bit_8(self):
        for attrs in (PmaAttrs(), self.NC, PmaAttrs.io(), PmaAttrs.io(channel=0), PmaAttrs.io(channel=1)):
            self.assertFalse(self.value(attrs) & PMACFG_ROUTING_BIT, attrs)

    def test_kind_and_channel_are_bits_4_3(self):
        kinds = {0: PmaAttrs(), 1: PmaAttrs.io(), 2: PmaAttrs.io(channel=0), 3: PmaAttrs.io(channel=1)}
        for bits, attrs in kinds.items():
            self.assertEqual((self.value(attrs) >> 3) & 3, bits, attrs)

    def test_cacheable_memory_encodes_full_atomics(self):
        self.assertEqual(self.atomics(PmaAttrs()), 0b11)

    def test_amo_and_reservation_are_separate_bits_off_cacheable_memory(self):
        for base in (self.NC, PmaAttrs.io()):
            self.assertEqual(self.atomics(base), 0b00)
            self.assertEqual(self.atomics(base.replace(amo=AmoClass.CASQ)), 0b01)
            self.assertEqual(self.atomics(base.replace(rsrv=RsrvClass.NON_EVENTUAL)), 0b10)
            self.assertEqual(self.atomics(base.replace(amo=AmoClass.CASQ, rsrv=RsrvClass.NON_EVENTUAL)), 0b11)

    def test_bit_7_is_cacheable_on_memory_and_combining_on_io(self):
        self.assertTrue(self.value(PmaAttrs()) & 0x80)
        self.assertFalse(self.value(self.NC) & 0x80)
        self.assertFalse(self.value(PmaAttrs.io()) & 0x80)
        self.assertTrue(self.value(PmaAttrs.io(custom=(("combining", True),))) & 0x80)

    def test_size_is_exact_log2_rounded_up(self):
        self.assertEqual(self.value(PmaAttrs()) >> 58, 12)
        self.assertEqual(self.value(PmaAttrs(), size=0x3000) >> 58, 14)

    def test_pmamask_keeps_only_address_bits(self):
        self.assertEqual(pmamask_value(0xFFFF_FFFF_FFFF_FFFF), PMAMASK_ADDR_BITS)


if __name__ == "__main__":
    unittest.main()
