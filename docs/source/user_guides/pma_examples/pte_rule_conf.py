# SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC
# SPDX-License-Identifier: Apache-2.0

"""A core whose vendor PTE bits decide cacheability in place of the PMA.

With ``mxstatus.maee`` set, a leaf PTE's ``c`` bit says whether the page is cached
and its ``b`` bit whether writes to it may be buffered, whatever the memory under
the page says. The core has no programmable entries.
"""

from __future__ import annotations

from itertools import product
from typing import TYPE_CHECKING, Optional, Sequence

from riescue.lib.rand import RandNum
from riescue.dtest_framework.config.conf import Conf
from riescue.dtest_framework.lib.pma.attrs import AmoClass, PmaAttrs, RsrvClass
from riescue.dtest_framework.lib.pma.entries import PmaEntries, PmaEntry, PteBase, PteRule, Stage
from riescue.riemap.labels import AttrField

if TYPE_CHECKING:
    from riescue.dtest_framework.config.featmanager import FeatMgr

BUFFERABLE = AttrField("bufferable", (False, True))


def legal(attrs: PmaAttrs) -> bool:
    return False


def boot_code(entries: Sequence[PmaEntry], featmgr: FeatMgr) -> str:
    return ""


def pte_rules() -> Sequence[PteRule]:
    rules = []
    for cached, buffered in product((0, 1), repeat=2):
        attrs = {"cacheable": bool(cached), "bufferable": bool(buffered)}
        if not cached:
            attrs.update(amo=AmoClass.NONE, rsrv=RsrvClass.NONE)
        rules.append(
            PteRule(
                stage=(Stage.S, Stage.VS),
                when={"c": cached, "b": buffered},
                gate={"mxstatus.maee": 1},
                set=attrs,
                base=PteBase.NONE,
            )
        )
    return rules


class PteRuleConf(Conf):
    def get_pma_entries(self, featmgr: FeatMgr) -> Optional[PmaEntries]:
        return PmaEntries(
            slots={},
            legal=legal,
            boot_code=boot_code,
            attr_fields=(BUFFERABLE,),
            pte_rules=tuple(pte_rules()),
        )


def setup(rng: RandNum) -> Conf:
    return PteRuleConf(rng)
