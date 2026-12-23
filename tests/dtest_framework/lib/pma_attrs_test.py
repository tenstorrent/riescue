# SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC
# SPDX-License-Identifier: Apache-2.0

"""Tests for the PMA attribute vocabulary (riescue.dtest_framework.lib.pma.attrs)."""

import unittest

from riescue.dtest_framework.lib.pma.attrs import (
    PMA_SPACE,
    WIDTHS,
    AmoClass,
    AmoOp,
    Misaligned,
    OpClass,
    PmaAttrs,
    PmaKind,
    RsrvClass,
    from_label,
    pma_space,
    to_label,
)
from riescue.riemap.labels import AttrField


class TestPmaAttrs(unittest.TestCase):
    def test_default_is_ordinary_main_memory(self):
        a = PmaAttrs()
        self.assertEqual(a.kind, PmaKind.MAIN)
        self.assertTrue(all(a.can_access(op, w) for op in "rwx" for w in WIDTHS))
        self.assertTrue(a.can_amo(AmoOp.CAS, 16))
        self.assertTrue(a.can_lrsc(8, need_eventual=True))
        self.assertTrue(a.pt_read and a.pt_write)

    def test_io_default_has_no_atomics_or_page_tables(self):
        a = PmaAttrs.io()
        self.assertEqual(a.kind, PmaKind.IO)
        self.assertFalse(a.can_amo(AmoOp.SWAP, 4))
        self.assertFalse(a.can_lrsc(4))
        self.assertFalse(a.pt_read or a.pt_write)
        self.assertFalse(a.idempotent_read or a.idempotent_write)

    def test_rejects_unknown_widths(self):
        with self.assertRaisesRegex(ValueError, "unsupported access widths \\[3\\]"):
            PmaAttrs(widths=frozenset({3, 4}))

    def test_access_needs_the_permission_and_the_width(self):
        a = PmaAttrs.io(read=True, write=True, execute=False, widths=frozenset({4}))
        self.assertTrue(a.can_access("r", 4))
        self.assertFalse(a.can_access("r", 1))
        self.assertFalse(a.can_access("x", 4))

    def test_amo_classes_nest(self):
        order = [AmoOp.SWAP, AmoOp.LOGICAL, AmoOp.ARITHMETIC]
        for i, cls in enumerate([AmoClass.SWAP, AmoClass.LOGICAL, AmoClass.ARITHMETIC]):
            a = PmaAttrs(amo=cls)
            self.assertEqual([a.can_amo(op, 4) for op in order], [j <= i for j in range(3)])
            self.assertFalse(a.can_amo(AmoOp.CAS, 4))

    def test_cas_needs_the_class_for_its_width(self):
        self.assertEqual([PmaAttrs(amo=AmoClass.CASW).can_amo(AmoOp.CAS, w) for w in (4, 8, 16)], [True, False, False])
        self.assertEqual([PmaAttrs(amo=AmoClass.CASD).can_amo(AmoOp.CAS, w) for w in (4, 8, 16)], [True, True, False])
        self.assertTrue(PmaAttrs(amo=AmoClass.CASQ).can_amo(AmoOp.CAS, 16))

    def test_atomics_need_read_and_write(self):
        self.assertFalse(PmaAttrs(write=False).can_amo(AmoOp.SWAP, 4))
        self.assertFalse(PmaAttrs(read=False).can_lrsc(4))

    def test_lrsc_levels(self):
        self.assertFalse(PmaAttrs(rsrv=RsrvClass.NONE).can_lrsc(4))
        self.assertTrue(PmaAttrs(rsrv=RsrvClass.NON_EVENTUAL).can_lrsc(4))
        self.assertFalse(PmaAttrs(rsrv=RsrvClass.NON_EVENTUAL).can_lrsc(4, need_eventual=True))

    def test_misaligned_by_op_class(self):
        a = PmaAttrs(misaligned_store=Misaligned.ACCESS_FAULT)
        self.assertEqual(a.misaligned(OpClass.LOAD), Misaligned.OK)
        self.assertEqual(a.misaligned(OpClass.STORE), Misaligned.ACCESS_FAULT)
        self.assertEqual(a.misaligned(OpClass.AMO), Misaligned.MISALIGNED_FAULT)


class TestLabels(unittest.TestCase):
    def test_round_trip_through_the_standard_space(self):
        for attrs in (PmaAttrs(), PmaAttrs.io(), PmaAttrs.io(channel=1, widths=frozenset({4, 8})), PmaAttrs(amo=AmoClass.SWAP, cacheable=False)):
            self.assertEqual(from_label(to_label(attrs)), attrs)

    def test_at_least_swap_admits_main_memory(self):
        cube = PMA_SPACE.cube({"amo": PMA_SPACE.at_least("amo", AmoClass.SWAP)})
        self.assertTrue(PMA_SPACE.satisfies(to_label(PmaAttrs()), cube))
        self.assertFalse(PMA_SPACE.satisfies(to_label(PmaAttrs.io()), cube))

    def test_width_fields_are_per_width(self):
        cube = PMA_SPACE.cube({"width1": [True]})
        self.assertFalse(PMA_SPACE.satisfies(to_label(PmaAttrs.io(widths=frozenset({4}))), cube))

    def test_custom_attributes_extend_the_space(self):
        space = pma_space([AttrField("bufferable", ("none", "partial", "full"), ordered=True)])
        attrs = PmaAttrs(custom=(("bufferable", "partial"),))
        label = to_label(attrs, space)
        self.assertEqual(from_label(label, space), attrs)
        self.assertTrue(space.satisfies(label, space.cube({"bufferable": space.at_least("bufferable", "partial")})))
        self.assertFalse(space.satisfies(label, space.cube({"bufferable": space.at_least("bufferable", "full")})))

    def test_unset_custom_attribute_takes_the_default_then_the_first_value(self):
        space = pma_space([AttrField("bufferable", ("none", "full"))])
        self.assertEqual(from_label(to_label(PmaAttrs(), space), space).custom_value("bufferable"), "none")
        self.assertEqual(from_label(to_label(PmaAttrs(), space, {"bufferable": "full"}), space).custom_value("bufferable"), "full")

    def test_undeclared_custom_attribute_is_an_error(self):
        with self.assertRaisesRegex(ValueError, "\\['bufferable'\\] are not declared"):
            to_label(PmaAttrs(custom=(("bufferable", "full"),)))

    def test_custom_name_may_not_shadow_a_standard_one(self):
        with self.assertRaisesRegex(ValueError, "\\['amo'\\] collide"):
            pma_space([AttrField("amo", (0, 1))])


if __name__ == "__main__":
    unittest.main()
