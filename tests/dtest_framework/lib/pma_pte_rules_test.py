# SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC
# SPDX-License-Identifier: Apache-2.0

# pyright: reportOptionalMemberAccess=false, reportOptionalOperand=false, reportArgumentType=false

"""Attributes seen through a leaf PTE (riescue.dtest_framework.lib.pma.pte_rules)."""

import unittest

from riescue.dtest_framework.lib.pma.attrs import AmoClass, PmaAttrs, RsrvClass
from riescue.dtest_framework.lib.pma.entries import Masked, PmaEntries, PteBase, PteRule, Slot, SlotState, Stage
from riescue.dtest_framework.lib.pma.pte_rules import apply_pte_rules


def _entries(**kw) -> PmaEntries:
    slots = kw.pop("slots", {range(0, 8): Slot(SlotState.RW, Masked())})
    return PmaEntries(slots=slots, legal=kw.pop("legal", lambda a: True), boot_code=lambda entries, featmgr: "", **kw)


class TestPteRules(unittest.TestCase):
    def test_rule_applies_only_when_selected(self):
        rule = PteRule(stage=(Stage.S,), when={"pbmt": 1}, gate={"menvcfg.PBMTE": 1}, meet={"amo": AmoClass.NONE, "rsrv": RsrvClass.NONE})
        entries = _entries(pte_rules=(rule,))
        hit = apply_pte_rules(entries, PmaAttrs(), {"pbmt": 1}, {"menvcfg.PBMTE": 1})
        self.assertIs(hit.amo, AmoClass.NONE)
        self.assertIs(apply_pte_rules(entries, PmaAttrs(), {"pbmt": 0}, {"menvcfg.PBMTE": 1}).amo, AmoClass.CASQ)
        self.assertIs(apply_pte_rules(entries, PmaAttrs(), {"pbmt": 1}).amo, AmoClass.CASQ)
        self.assertIs(apply_pte_rules(entries, PmaAttrs(), {"pbmt": 1}, {"menvcfg.PBMTE": 1}, Stage.G).amo, AmoClass.CASQ)

    def test_replace_mode_ignores_the_pma_and_covers_unmatched_memory(self):
        rule = PteRule(stage=(Stage.S,), when={"vendor_nc": 1}, set={"cacheable": False}, base=PteBase.NONE)
        entries = _entries(pte_rules=(rule,))
        replaced = apply_pte_rules(entries, PmaAttrs(amo=AmoClass.NONE, execute=False), {"vendor_nc": 1})
        self.assertEqual(replaced, PmaAttrs(cacheable=False))
        self.assertEqual(apply_pte_rules(entries, None, {"vendor_nc": 1}), PmaAttrs(cacheable=False))
        self.assertIsNone(apply_pte_rules(entries, None, {"vendor_nc": 0}))


if __name__ == "__main__":
    unittest.main()
