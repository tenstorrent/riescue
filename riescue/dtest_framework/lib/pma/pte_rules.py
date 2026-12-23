# SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC
# SPDX-License-Identifier: Apache-2.0

"""The attributes of memory seen through a leaf PTE."""

from __future__ import annotations

from typing import Hashable, Mapping, Optional, Tuple

from riescue.dtest_framework.lib.pma.attrs import PmaAttrs, PmaKind, from_label, to_label
from riescue.dtest_framework.lib.pma.entries import PmaEntries, PteBase, PteRule, Stage
from riescue.dtest_framework.lib.pma.fixed_map import kind_default


#: Svpbmt: an NC leaf makes main memory non-cacheable; an IO leaf makes it non-cacheable and non-idempotent
SVPBMT_RULES: Tuple[PteRule, ...] = (
    PteRule(stage=tuple(Stage), when={"pbmt": 1}, set={"cacheable": False}),
    PteRule(stage=tuple(Stage), when={"pbmt": 2}, set={"cacheable": False, "idempotent_read": False, "idempotent_write": False}),
)


def apply_pte_rules(
    entries: PmaEntries,
    attrs: Optional[PmaAttrs],
    pte: Mapping[str, Hashable],
    csrs: Mapping[str, Hashable] = {},
    stage: Stage = Stage.S,
) -> Optional[PmaAttrs]:
    """``attrs`` seen through a leaf PTE: every rule the PTE and CSR fields select, the core's own before Svpbmt's.

    A rule with ``base=NONE`` starts from the default for the memory's kind (main memory when
    nothing matched), so it also gives attributes to an address no PMA rule covers.
    """
    space = entries.space
    for rule in (*entries.pte_rules, *SVPBMT_RULES):
        if stage not in rule.stage:
            continue
        if any(pte.get(name) != value for name, value in rule.when.items()) or any(csrs.get(name) != value for name, value in rule.gate.items()):
            continue
        if rule.base is PteBase.NONE:
            attrs = kind_default(attrs.kind if attrs is not None else PmaKind.MAIN)
        if attrs is None:
            continue
        attrs = from_label(rule.apply(to_label(attrs, space, dict(attrs.custom)), space), space)
    return attrs
