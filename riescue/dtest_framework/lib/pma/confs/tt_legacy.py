# SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC
# SPDX-License-Identifier: Apache-2.0

"""Legacy Tenstorrent pmacfg entries: atomics only on cacheable memory; pmacfg bit 8 carries coherent or non-coherent routing."""

from __future__ import annotations

from typing import TYPE_CHECKING, Optional

from riescue.lib.rand import RandNum
from riescue.dtest_framework.config.conf import Conf
from riescue.dtest_framework.lib.pma.entries import PmaEntries
from riescue.dtest_framework.lib.pma.tt_pmacfg import TtCore, featmgr_entries

if TYPE_CHECKING:
    from riescue.dtest_framework.config.featmanager import FeatMgr


class TtLegacyConf(Conf):
    def get_pma_entries(self, featmgr: FeatMgr) -> Optional[PmaEntries]:
        return featmgr_entries(TtCore.LEGACY, featmgr, self.rng)


def setup(rng: RandNum) -> Conf:
    return TtLegacyConf(rng)
