# SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC
# SPDX-License-Identifier: Apache-2.0

"""An invented core with 16 PMA entries, one CSR each at 0xBC0-0xBCF.

Each entry covers an aligned power-of-two block of at least 4 KiB, and the
lowest-numbered matching entry wins. RiESCUE may program entries 0-13; entries 14
and 15 hold reset values it must leave alone. One entry register is laid out as:

====== ==========================================
2:0    read, write, execute
3      0 main memory, 1 I/O
5      AMOs and LR/SC supported
7      cacheable
51:12  base address
63:58  log2(size); 0 disables the entry
====== ==========================================
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Optional, Sequence

from riescue.lib.rand import RandNum
from riescue.dtest_framework.config.conf import Conf
from riescue.dtest_framework.lib.pma.attrs import AmoClass, PmaAttrs, PmaKind, RsrvClass
from riescue.dtest_framework.lib.pma.entries import Masked, PmaEntries, PmaEntry, Rank, Slot, SlotState

if TYPE_CHECKING:
    from riescue.dtest_framework.config.featmanager import FeatMgr

ENTRY_CSR = 0xBC0


def legal(attrs: PmaAttrs) -> bool:
    "Atomics exist on cacheable main memory and nowhere else"
    if attrs.kind is PmaKind.MAIN and attrs.cacheable:
        return attrs.amo is AmoClass.CASQ and attrs.rsrv is RsrvClass.EVENTUAL
    if attrs.kind is PmaKind.IO and attrs.cacheable:
        return False
    return attrs.amo is AmoClass.NONE and attrs.rsrv is RsrvClass.NONE


def entry_value(entry: PmaEntry) -> int:
    attrs = entry.attrs
    value = int(attrs.read) | int(attrs.write) << 1 | int(attrs.execute) << 2
    value |= int(attrs.kind is PmaKind.IO) << 3
    value |= int(attrs.amo is not AmoClass.NONE) << 5
    value |= int(attrs.cacheable) << 7
    value |= entry.base
    return value | (entry.size.bit_length() - 1) << 58


def boot_code(entries: Sequence[PmaEntry], featmgr: FeatMgr) -> str:
    code = []
    for entry in entries:
        code.append(f"# PMA entry {entry.index}: {entry.kind.value}, base 0x{entry.base:x}, size 0x{entry.size:x}")
        code.append(f"li t0, 0x{entry_value(entry):x}")
        code.append(f"csrw 0x{ENTRY_CSR + entry.index:x}, t0")
    return "\n".join(code)


def write_code(entry: PmaEntry, scratch: Sequence[str]) -> str:
    value, addr = scratch[0], scratch[1]
    code = [f"li {value}, 0x{entry_value(entry):x}"]
    if entry.symbol:  # the base is a link-time symbol; entry.base is 0
        code += [f"li {addr}, {entry.symbol}", f"or {value}, {value}, {addr}"]
    return "\n".join(code + [f"csrw 0x{ENTRY_CSR + entry.index:x}, {value}"])


def clear_code(index: int, scratch: Sequence[str]) -> str:
    return f"csrw 0x{ENTRY_CSR + index:x}, x0"


class Pow2EntriesConf(Conf):
    def get_pma_entries(self, featmgr: FeatMgr) -> Optional[PmaEntries]:
        return PmaEntries(
            slots={
                range(0, 14): Slot(SlotState.RW, Masked(min_size=0x1000)),
                range(14, 16): Slot(SlotState.OPAQUE),
            },
            rank=Rank.LOWEST_INDEX,
            legal=legal,
            boot_code=boot_code,
            write_code=write_code,
            clear_code=clear_code,
        )


def setup(rng: RandNum) -> Conf:
    return Pow2EntriesConf(rng)
