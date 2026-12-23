# SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC
# SPDX-License-Identifier: Apache-2.0

"""Tests for ``pma_*`` requests (riescue.dtest_framework.lib.pma.request)."""

import unittest

from riescue.dtest_framework.lib.pma.attrs import PMA_SPACE, AmoClass, PmaAttrs, PmaKind, RsrvClass, from_label, to_label
from riescue.dtest_framework.lib.pma.request import PmaUnsupportedError, choose_label, compile_keys, configured_attrs, describe, explain_unsupported
from riescue.dtest_framework.lib.pma.tt_pmacfg import TtCore, TtRouting, tt_entries

MEMORY = PmaAttrs()
NC_MEMORY = PmaAttrs(cacheable=False, amo=AmoClass.NONE, rsrv=RsrvClass.NONE)
IO = PmaAttrs.io()


class TestCompileKeys(unittest.TestCase):
    def satisfies(self, keys, attrs, space=PMA_SPACE):
        return space.satisfies(to_label(attrs, space), compile_keys(keys, space))

    def test_exact_value(self):
        self.assertTrue(self.satisfies({"cacheable": "0"}, NC_MEMORY))
        self.assertFalse(self.satisfies({"cacheable": "0"}, MEMORY))

    def test_unnamed_attributes_are_dont_care(self):
        for attrs in (MEMORY, NC_MEMORY, MEMORY.replace(read=False, write=False, execute=False)):
            self.assertTrue(self.satisfies({}, attrs), attrs)

    def test_kind_defaults_to_main(self):
        self.assertFalse(self.satisfies({}, IO))
        self.assertFalse(self.satisfies({"execute": "1"}, IO))
        self.assertTrue(self.satisfies({"kind": "io"}, IO))
        self.assertFalse(self.satisfies({"kind": "io"}, MEMORY))

    def test_alternatives(self):
        for attrs in (MEMORY, IO):
            self.assertTrue(self.satisfies({"kind": "main|io"}, attrs), attrs)
        keys = {"amo": "none|casq"}
        self.assertTrue(self.satisfies(keys, MEMORY))
        self.assertTrue(self.satisfies(keys, NC_MEMORY))
        self.assertFalse(self.satisfies(keys, MEMORY.replace(amo=AmoClass.SWAP)))

    def test_min_is_the_value_or_stronger(self):
        keys = {"min_amo": "logical"}
        self.assertFalse(self.satisfies(keys, MEMORY.replace(amo=AmoClass.SWAP)))
        for amo in (AmoClass.LOGICAL, AmoClass.ARITHMETIC, AmoClass.CASQ):
            self.assertTrue(self.satisfies(keys, MEMORY.replace(amo=amo)), amo)

    def test_max_is_the_value_or_weaker(self):
        keys = {"max_rsrv": "non_eventual"}
        self.assertFalse(self.satisfies(keys, MEMORY))
        for rsrv in (RsrvClass.NONE, RsrvClass.NON_EVENTUAL):
            self.assertTrue(self.satisfies(keys, MEMORY.replace(rsrv=rsrv)), rsrv)

    def test_bounds_on_one_attribute_intersect(self):
        keys = {"min_amo": "swap", "max_amo": "arithmetic"}
        allowed = {amo for amo in AmoClass if self.satisfies(keys, MEMORY.replace(amo=amo))}
        self.assertEqual(allowed, {AmoClass.SWAP, AmoClass.LOGICAL, AmoClass.ARITHMETIC})

    def test_values_are_parsed_like_the_memory_map(self):
        self.assertTrue(self.satisfies({"read": "false", "amo": "CASQ", "channel": "none"}, MEMORY.replace(read=False)))
        self.assertTrue(self.satisfies({"kind": "io", "channel": "1"}, PmaAttrs.io(channel=1)))

    def test_custom_attribute(self):
        space = tt_entries(TtCore.LEGACY).space
        coherent = NC_MEMORY.replace(custom=(("combining", False), ("routing", TtRouting.COHERENT)))
        noncoherent = NC_MEMORY.replace(custom=(("combining", False), ("routing", TtRouting.NONCOHERENT)))
        keys = {"cacheable": "0", "x_routing": "noncoherent"}
        self.assertTrue(self.satisfies(keys, noncoherent, space))
        self.assertFalse(self.satisfies(keys, coherent, space))

    def test_bound_on_ordered_custom_attribute(self):
        from riescue.dtest_framework.lib.pma.attrs import pma_space
        from riescue.riemap.labels import AttrField

        space = pma_space((AttrField("level", (0, 1, 2), ordered=True),))
        allowed = {level for level in (0, 1, 2) if self.satisfies({"min_x_level": "1"}, MEMORY.replace(custom=(("level", level),)), space)}
        self.assertEqual(allowed, {1, 2})

    def test_unknown_key(self):
        with self.assertRaisesRegex(ValueError, "unknown option pma_colour"):
            compile_keys({"colour": "red"}, PMA_SPACE)

    def test_custom_attribute_needs_the_x_prefix(self):
        with self.assertRaisesRegex(ValueError, r"unknown option pma_combining.*pma_x_<name>.*combining"):
            compile_keys({"combining": "1"}, tt_entries().space)

    def test_standard_attribute_rejects_the_x_prefix(self):
        with self.assertRaisesRegex(ValueError, "pma_x_read: 'read' is a standard attribute; write pma_read"):
            compile_keys({"x_read": "1"}, PMA_SPACE)
        with self.assertRaisesRegex(ValueError, "write pma_min_amo"):
            compile_keys({"min_x_amo": "swap"}, PMA_SPACE)

    def test_undeclared_custom_attribute(self):
        with self.assertRaisesRegex(ValueError, "pma_x_routing=coherent"):
            compile_keys({"x_routing": "coherent"}, tt_entries().space)

    def test_bad_value_names_the_key(self):
        with self.assertRaisesRegex(ValueError, "pma_amo=bogus.*not a value of 'amo'"):
            compile_keys({"amo": "bogus"}, PMA_SPACE)

    def test_bound_on_unordered_attribute(self):
        for key, value in (("min_kind", "io"), ("max_cacheable", "1"), ("min_channel", "0")):
            with self.subTest(key=key), self.assertRaisesRegex(ValueError, f"pma_{key}={value}"):
                compile_keys({key: value}, PMA_SPACE)

    def test_bound_takes_one_value(self):
        with self.assertRaisesRegex(ValueError, "pma_min_amo takes one value"):
            compile_keys({"min_amo": "swap|casq"}, PMA_SPACE)

    def test_context_prefixes_the_error(self):
        with self.assertRaisesRegex(ValueError, r"^;#random_addr\(a\): unknown option pma_colour"):
            compile_keys({"colour": "red"}, PMA_SPACE, ";#random_addr(a)")


class TestChooseLabel(unittest.TestCase):
    def chosen(self, keys, **entries_kw):
        entries = tt_entries(**entries_kw)
        label = choose_label(compile_keys(keys, entries.space), entries.legal_labels(), entries.space)
        return None if label is None else from_label(label, entries.space)

    def custom(self, attrs, **custom):
        return attrs.replace(custom=tuple({"combining": False, **custom}.items()))

    def test_no_constraint_is_the_kind_default(self):
        self.assertEqual(self.chosen({}), self.custom(MEMORY))
        self.assertEqual(self.chosen({"kind": "io"}), self.custom(IO))

    def test_changes_as_little_as_legality_allows(self):
        # noncacheable memory cannot keep the default atomics, but keeps its permissions
        self.assertEqual(self.chosen({"cacheable": "0"}), self.custom(NC_MEMORY))
        self.assertEqual(self.chosen({"kind": "io", "write": "0"}), self.custom(IO.replace(write=False)))
        self.assertEqual(self.chosen({"kind": "io", "x_combining": "1"}), self.custom(IO, combining=True))

    def test_keeps_the_default_where_the_entries_allow_it(self):
        chosen = self.chosen({"cacheable": "0"}, ncio_atomics=True)
        assert chosen is not None
        self.assertIs(chosen.amo, AmoClass.CASQ)

    def test_main_memory_without_execute_has_no_access(self):
        # memory is RWX or nothing, so the one legal label has no read or write either
        chosen = self.chosen({"execute": "0"})
        assert chosen is not None
        self.assertEqual((chosen.kind, chosen.read, chosen.write, chosen.execute), (PmaKind.MAIN, False, False, False))

    def test_bound_is_met_by_the_closest_label(self):
        chosen = self.chosen({"cacheable": "0", "min_amo": "swap"}, ncio_atomics=True)
        assert chosen is not None
        self.assertEqual((chosen.cacheable, chosen.amo), (False, AmoClass.CASQ))

    def test_nothing_legal(self):
        self.assertIsNone(self.chosen({"cacheable": "0", "amo": "casq"}))
        self.assertIsNone(self.chosen({"read": "1", "write": "0"}))
        self.assertIsNone(self.chosen({"kind": "io", "cacheable": "1"}))


class TestExplainUnsupported(unittest.TestCase):
    def explain(self, keys):
        entries = tt_entries()
        return explain_unsupported(compile_keys(keys, entries.space), entries.legal_labels(), entries.space)

    def test_contradiction(self):
        self.assertEqual(self.explain({"min_amo": "casq", "max_amo": "none"}), "the request contradicts itself on amo")

    def test_value_no_entry_can_take(self):
        self.assertEqual(self.explain({"cacheable": "0", "rsrv": "non_eventual"}), "no programmable entry can take the requested rsrv")
        self.assertEqual(self.explain({"amo": "swap", "min_rsrv": "non_eventual", "max_rsrv": "non_eventual"}), "no programmable entry can take the requested amo, rsrv")

    def test_combination_no_entry_can_take(self):
        self.assertEqual(self.explain({"read": "1", "write": "0"}), "no programmable entry can take this combination of attributes")


class TestConfiguredAttrs(unittest.TestCase):
    """A region the cpuconfig declares takes the legal set closest to the default, or is rejected."""

    def setUp(self):
        entries = tt_entries()
        self.legal, self.space = entries.legal_labels(), entries.space

    def test_named_attributes_and_the_rest_from_the_default(self):
        attrs = configured_attrs({"cacheable": False}, self.legal, self.space, "mmap.pma region 'r'")
        self.assertEqual((attrs.kind, attrs.cacheable, attrs.read, attrs.write, attrs.amo), (PmaKind.MAIN, False, True, True, AmoClass.NONE))

    def test_own_attribute_is_named_bare(self):
        attrs = configured_attrs({"kind": "io", "combining": True}, self.legal, self.space, "mmap.pma region 'r'")
        self.assertTrue(attrs.custom_value("combining"))

    def test_combination_no_entry_can_take_is_rejected(self):
        with self.assertRaisesRegex(PmaUnsupportedError, "mmap.pma region 'ro': no programmable entry can take this combination"):
            configured_attrs({"read": True, "write": False}, self.legal, self.space, "mmap.pma region 'ro'")


class TestDescribe(unittest.TestCase):
    def test_only_what_differs_from_the_kind_default(self):
        space = tt_entries().space
        self.assertEqual(describe(MEMORY, space), "kind=main")
        self.assertEqual(describe(NC_MEMORY, space), "kind=main, amo=none, rsrv=none, cacheable=false")
        self.assertEqual(describe(PmaAttrs.io(execute=False, channel=1), space), "kind=io, execute=false, channel=1")

    def test_custom_attributes(self):
        space = tt_entries(TtCore.LEGACY).space
        attrs = PmaAttrs.io(custom=(("combining", True), ("routing", TtRouting.NONCOHERENT)))
        self.assertEqual(describe(attrs, space), "kind=io, combining=true, routing=noncoherent")


if __name__ == "__main__":
    unittest.main()
