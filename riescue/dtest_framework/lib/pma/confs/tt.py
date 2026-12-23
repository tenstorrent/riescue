# SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC
# SPDX-License-Identifier: Apache-2.0

"""Tenstorrent pmacfg entries: non-cacheable memory and I/O have their own AMO and reservation bits, left off; pmacfg bit 8 reads zero."""

from __future__ import annotations

from typing import TYPE_CHECKING, Optional

from riescue.lib.rand import RandNum
from riescue.dtest_framework.config.conf import Conf
from riescue.dtest_framework.lib.pma.entries import PmaEntries
from riescue.dtest_framework.lib.pma.tt_pmacfg import TtCore, featmgr_entries

if TYPE_CHECKING:
    from riescue.dtest_framework.config.featmanager import FeatMgr


class TtConf(Conf):
    def get_pma_entries(self, featmgr: FeatMgr) -> Optional[PmaEntries]:
        return featmgr_entries(TtCore.CURRENT, featmgr, self.rng)


def setup(rng: RandNum) -> Conf:
    return TtConf(rng)
