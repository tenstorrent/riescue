# SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC
# SPDX-License-Identifier: Apache-2.0

"""Which programmable PMA entries a run has."""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Optional, Sequence, Tuple

from riescue.lib.rand import RandNum
from riescue.dtest_framework.lib.pma import legacy
from riescue.dtest_framework.lib.pma.entries import PmaEntries
from riescue.dtest_framework.lib.pma.tt_pmacfg import featmgr_entries

if TYPE_CHECKING:
    from riescue.dtest_framework.config.conf import Conf
    from riescue.dtest_framework.config.featmanager import FeatMgr

log = logging.getLogger(__name__)


def resolve_entries(confs: Sequence["Conf"], featmgr: "FeatMgr", rng: Optional[RandNum]) -> Tuple[PmaEntries, bool]:
    """The core's programmable PMA entries, and whether a conf supplied them.

    The one a ``--conf`` file supplies. Without one, a memory map that states its own attributes
    (a ``pma`` key on a range) is hardwired and there are no entries; otherwise the Tenstorrent pmacfg ones.
    """
    supplied = [entries for entries in (conf.get_pma_entries(featmgr) for conf in confs) if entries is not None]
    if len(supplied) > 1:
        raise ValueError("more than one --conf file supplies PMA entries (get_pma_entries)")
    if supplied:
        return legacy.latch(supplied[0]), True
    memory = featmgr.memory
    ranges = (*memory.dram_ranges, *memory.io_ranges, *memory.secure_ranges, *memory.pma_fixed_ranges, *memory.reserved_ranges, *memory.custom_ranges)
    if any(range_.attrs for range_ in ranges):
        log.info("The memory map states its own PMA attributes and no --conf supplies entries: taking the map as hardwired, with no programmable PMA entries")
        return legacy.latch(PmaEntries.hardwired()), False
    # The legacy_pma / legacy_pbmt / allow_amos_in_pma_ncio switches pick the variant a conf file otherwise would
    entries = featmgr_entries(legacy.tt_core(featmgr), featmgr, rng, ncio_atomics=featmgr.allow_amos_in_pma_ncio, pbmt_strips_atomics=featmgr.legacy_pbmt)
    return legacy.latch(entries), False
