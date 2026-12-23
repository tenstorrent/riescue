# SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC
# SPDX-License-Identifier: Apache-2.0

"""A core that cuts the address space into fixed slices with settable bits.

Sixteen 256 MiB slices cover the low 4 GiB. One CSR at 0x7C0 holds two bits per
slice: ``00`` uncached main memory, ``01`` cacheable main memory, ``10`` I/O.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Optional, Sequence

from riescue.lib.rand import RandNum
from riescue.dtest_framework.config.conf import Conf
from riescue.dtest_framework.lib.pma.attrs import PmaAttrs, PmaKind
from riescue.dtest_framework.lib.pma.entries import Fixed, PmaEntries, PmaEntry, Slot, SlotState

if TYPE_CHECKING:
    from riescue.dtest_framework.config.featmanager import FeatMgr

SLICE_CSR = 0x7C0
SLICE_SIZE = 0x1000_0000


def legal(attrs: PmaAttrs) -> bool:
    "Main memory is cacheable or not; I/O is never cacheable"
    return attrs.kind is PmaKind.MAIN or not attrs.cacheable


def boot_code(entries: Sequence[PmaEntry], featmgr: FeatMgr) -> str:
    value = 0
    for entry in entries:
        bits = 0b10 if entry.attrs.kind is PmaKind.IO else int(entry.attrs.cacheable)
        value |= bits << (2 * entry.index)
    return f"li t0, 0x{value:x}\ncsrw 0x{SLICE_CSR:x}, t0"


class SlicesConf(Conf):
    def get_pma_entries(self, featmgr: FeatMgr) -> Optional[PmaEntries]:
        return PmaEntries(
            slots={range(16): Slot(SlotState.RW, Fixed(first=0x0, size=SLICE_SIZE))},
            legal=legal,
            boot_code=boot_code,
            varies=("cacheable",),
        )


def setup(rng: RandNum) -> Conf:
    return SlicesConf(rng)
