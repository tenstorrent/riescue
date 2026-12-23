# SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC
# SPDX-License-Identifier: Apache-2.0

"""Tenstorrent pmacfg/pmamask entries as a :class:`PmaEntries`.

The first ``PMA_DIRECT_CSR_ENTRIES`` entries are direct CSRs (pmacfg ``0x7E0+i``,
pmamask ``0x7F0+i``); every entry is also reachable with ``miselect =
PMA_INDIRECT_SELECT_BASE | entry``, ``mireg = pmacfg[entry]``, ``mireg2 =
pmamask[entry]``. The lowest-numbered matching entry wins, and the last two entries
are catch-alls.
"""

from __future__ import annotations

import logging
from enum import Enum
from typing import TYPE_CHECKING, Callable, Dict, List, Optional, Sequence

from riescue.lib.rand import RandNum
import riescue.lib.common as common
from riescue.dtest_framework.lib.pma.attrs import AmoClass, PmaAttrs, PmaKind, RsrvClass
from riescue.dtest_framework.lib.pma.entries import Fixed, Masked, PmaEntries, PmaEntry, PteRule, Slot, SlotState, Stage
from riescue.riemap.labels import AttrField

if TYPE_CHECKING:
    from riescue.dtest_framework.config.featmanager import FeatMgr

log = logging.getLogger(__name__)

PMA_INDIRECT_SELECT_BASE = 0x8000000000000000
PMA_DIRECT_CSR_ENTRIES = 16
PMACFG_CSR = 0x7E0
PMAMASK_CSR = 0x7F0
#: pmacfg bit 8, the routing bit (1 coherent, 0 non-coherent). Live only on a legacy core
PMACFG_ROUTING_BIT = 1 << 8
#: pmamask address-compare field covers physical address bits [51:12]
PMAMASK_ADDR_BITS = 0x000F_FFFF_FFFF_F000
PMA_IO_CATCHALL = 0x7C00000000000007  # IO/non-cacheable 0-2GB (pmacfg14 boot reset value)
PMA_DRAM_CATCHALL = 0xE0000000000001E7  # cacheable-coherent RWX 0-2^56, amo type 0b11 (pmacfg15 boot reset value)
PMA_DRAM_CATCHALL_NO_ROUTING = PMA_DRAM_CATCHALL & ~PMACFG_ROUTING_BIT  # same entry with bit 8 held at its reserved 0
PMA_NUM_CATCHALLS = 2  # the last two entries (lowest priority) re-established as IO/DRAM catchalls


class TtCore(Enum):
    LEGACY = "legacy"  #: atomics only on cacheable memory; pmacfg bit 8 carries routing
    CURRENT = "current"  #: NC/IO carry their own AMO and reservation bits; bit 8 reads zero


class TtRouting(Enum):
    COHERENT = "coherent"
    NONCOHERENT = "noncoherent"


#: I/O write combining (pmacfg bit 7 on an I/O entry)
COMBINING = AttrField("combining", (False, True))
#: Coherent or non-coherent routing (pmacfg bit 8), a legacy-core attribute
ROUTING = AttrField("routing", (TtRouting.COHERENT, TtRouting.NONCOHERENT))

_TYPE_BITS = {None: 1, 0: 2, 1: 3}
_CHANNEL_OF = {bits: channel for channel, bits in _TYPE_BITS.items()}


def _required_routing(attrs: PmaAttrs) -> Optional[TtRouting]:
    "The one routing a shape accepts; None where either is legal"
    if attrs.kind is PmaKind.IO:
        return TtRouting.NONCOHERENT
    return TtRouting.COHERENT if attrs.cacheable else None


def tt_legal(core: TtCore, ncio_atomics: bool) -> Callable[[PmaAttrs], bool]:
    """Which attribute sets a pmacfg entry can hold on ``core``.

    ``ncio_atomics`` is whether non-cacheable memory and I/O may carry atomics at all;
    a legacy core never does.
    """
    atomics_off_cacheable = ncio_atomics and core is TtCore.CURRENT

    def legal(a: PmaAttrs) -> bool:
        custom = dict(a.custom)
        if core is TtCore.LEGACY:
            required = _required_routing(a)
            if required is not None and custom.get("routing", required) is not required:
                return False
        if a.kind is PmaKind.MAIN:
            if a.channel is not None or custom.get("combining"):
                return False
            if (a.read, a.write, a.execute) not in ((True, True, True), (False, False, False)):
                return False
            if (a.pt_read, a.pt_write) != (a.read, a.write):
                return False
            if a.cacheable:
                return a.amo is AmoClass.CASQ and a.rsrv is RsrvClass.EVENTUAL
        else:
            if a.cacheable or (a.write and not a.read) or a.pt_read or a.pt_write:
                return False
        if a.rsrv is RsrvClass.EVENTUAL or a.amo not in (AmoClass.NONE, AmoClass.CASQ):
            return False
        return atomics_off_cacheable or (a.amo is AmoClass.NONE and a.rsrv is RsrvClass.NONE)

    return legal


def pmacfg_value(base: int, size: int, attrs: PmaAttrs, core: TtCore) -> int:
    """The pmacfg value of a region.

    ====== =====================================================================
    2:0    permission: read, write, execute
    4:3    0 memory, 1 io, 2 io channel 0, 3 io channel 1
    5      AMOs supported
    6      reservations supported
    7      memory: cacheable; io: write combining
    8      legacy core: 1 coherent, 0 non-coherent routing; otherwise reads zero
    51:12  address
    63:58  log2(size); 0 is an invalid entry
    ====== =====================================================================

    Cacheable memory always carries ``0b11`` in bits 6:5. A size that is not a power
    of two is rounded up, as the entry can only hold a power of two.
    """
    custom = dict(attrs.custom)
    memory = attrs.kind is PmaKind.MAIN
    value = int(attrs.read) | int(attrs.write) << 1 | int(attrs.execute) << 2
    value |= (0 if memory else _TYPE_BITS[attrs.channel]) << 3
    if memory and attrs.cacheable:
        value |= 0b11 << 5
    else:
        value |= int(attrs.amo is not AmoClass.NONE) << 5 | int(attrs.rsrv is not RsrvClass.NONE) << 6
    value |= int(attrs.cacheable if memory else bool(custom.get("combining"))) << 7
    if core is TtCore.LEGACY:
        routing = custom.get("routing") or _required_routing(attrs) or TtRouting.COHERENT
        value |= int(routing is TtRouting.COHERENT) << 8
    value |= (base >> 12) << 12
    size_bits = common.msb(size) if size > 0 and not size & (size - 1) else common.msb(size) + 1
    return value | size_bits << 58


def pmamask_value(mask: int) -> int:
    return mask & PMAMASK_ADDR_BITS


def pmacfg_attrs(value: int, core: TtCore) -> PmaAttrs:
    "The attributes a pmacfg value grants"
    kind_bits = (value >> 3) & 3
    custom: Dict[str, object] = {"combining": bool(kind_bits and value & 0x80)}
    if core is TtCore.LEGACY:
        custom["routing"] = TtRouting.COHERENT if value & PMACFG_ROUTING_BIT else TtRouting.NONCOHERENT
    cacheable_memory = not kind_bits and bool(value & 0x80)
    common_attrs = dict(
        read=bool(value & 1),
        write=bool(value & 2),
        execute=bool(value & 4),
        amo=AmoClass.CASQ if value & 0x20 else AmoClass.NONE,
        rsrv=RsrvClass.NONE if not value & 0x40 else (RsrvClass.EVENTUAL if cacheable_memory else RsrvClass.NON_EVENTUAL),
        custom=tuple(custom.items()),
    )
    if not kind_bits:
        return PmaAttrs(cacheable=bool(value & 0x80), pt_read=bool(value & 1), pt_write=bool(value & 2), **common_attrs)  # type: ignore[arg-type]
    return PmaAttrs.io(channel=_CHANNEL_OF[kind_bits], **common_attrs)


# -- boot code --


def _indirect(index: int, indirect_pct: int, rng: Optional[RandNum]) -> bool:
    if index >= PMA_DIRECT_CSR_ENTRIES:
        return True
    return indirect_pct > 0 and rng is not None and rng.with_probability_of(indirect_pct)


def entry_code(index: int, value: int, mask_value: int = 0, what: str = "", indirect_pct: int = 0, rng: Optional[RandNum] = None) -> str:
    """Emit one pmacfg/pmamask entry; indirect via miselect/mireg/mireg2 above 15, rolled per indirect_pct below."""
    if _indirect(index, indirect_pct, rng):
        code = f"""
                # Setting up pmacfg{index} (indirect, miselect=0x{PMA_INDIRECT_SELECT_BASE + index:x}) for {what}
                li t1, 0x{PMA_INDIRECT_SELECT_BASE + index:x}
                csrw miselect, t1
                li t0, 0x{value:x}
                csrw mireg, t0
"""
        if mask_value:
            # pmacfg write reset the mask; program pmamask strictly after pmacfg
            code += f"""                # Set pmamask{index}
                li t0, 0x{mask_value:x}
                csrw mireg2, t0
            """
        else:
            code += f"""                # Clear pmamask{index}
                csrw mireg2, x0
            """
        return code
    code = f"""
                # Setting up pmacfg{index} for {what}
                li t0, 0x{value:x}
                csrw 0x{PMACFG_CSR + index:x}, t0
            """
    if mask_value:
        code += f"""
                # Set pmamask{index}
                li t0, 0x{mask_value:x}
                csrw 0x{PMAMASK_CSR + index:x}, t0
            """
    else:
        code += f"""
                # Clear pmamask{index}
                csrw 0x{PMAMASK_CSR + index:x}, x0
            """
    return code


def _read_code(index: int, direct_csr: int, indirect_reg: str) -> str:
    """Read pmacfg/pmamask ``index`` into t0: direct CSR below 16, miselect + indirect reg above."""
    if index >= PMA_DIRECT_CSR_ENTRIES:
        return f"""
                li t1, 0x{PMA_INDIRECT_SELECT_BASE + index:x}
                csrw miselect, t1
                csrr t0, {indirect_reg}
            """
    return f"""
                csrr t0, 0x{direct_csr + index:x}
            """


def _write_code(index: int, direct_csr: int, indirect_reg: str) -> str:
    """Write t0 to pmacfg/pmamask ``index``: direct CSR below 16, miselect + indirect reg above."""
    if index >= PMA_DIRECT_CSR_ENTRIES:
        return f"""
                li t1, 0x{PMA_INDIRECT_SELECT_BASE + index:x}
                csrw miselect, t1
                csrw {indirect_reg}, t0
            """
    return f"""
                csrw 0x{direct_csr + index:x}, t0
            """


def move_code(count: int, dest_base: int) -> str:
    """Copy the bootrom's pmacfg/pmamask entries [0, count) to [dest_base, dest_base + count).

    Emitted before every other PMA write, since everything after it clobbers the low entries the
    bootrom left behind. At each destination the pmamask write follows the pmacfg write, which
    resets the mask.
    """
    code = ""
    for i in range(count):
        dest = dest_base + i
        code += f"""
                # Move bootrom pmacfg{i}/pmamask{i} to entry {dest}
            """
        code += _read_code(i, PMACFG_CSR, "mireg")
        code += _write_code(dest, PMACFG_CSR, "mireg")
        code += _read_code(i, PMAMASK_CSR, "mireg2")
        code += _write_code(dest, PMAMASK_CSR, "mireg2")
    return code


def invalidate_code(indices: Sequence[int], indirect_pct: int = 0, rng: Optional[RandNum] = None) -> str:
    """Write pmacfg=0 (and clear pmamask) for stale entries; kills boot 14/15 shadows."""
    code = ""
    for index in indices:
        if _indirect(index, indirect_pct, rng):
            code += f"""
                # Invalidate pmacfg{index} (indirect)
                li t1, 0x{PMA_INDIRECT_SELECT_BASE + index:x}
                csrw miselect, t1
                csrw mireg, x0
                csrw mireg2, x0
            """
        else:
            code += f"""
                # Invalidate pmacfg{index}
                csrw 0x{PMACFG_CSR + index:x}, x0
                csrw 0x{PMAMASK_CSR + index:x}, x0
            """
    return code


def catchall_code(catchall_base: int, routing: bool, clear_masks: bool = True) -> str:
    """Re-establish the boot catchalls at the two lowest-priority entries.

    clear_masks=False skips the pmamask writes: an explicit pmamask write flips whisper's 2^56 DRAM
    region to masked-compare on bits [51:12], collapsing it to page 0. The pmacfg write already
    zeroes the PMAMASK CSR without that side effect.
    """
    code = ""
    dram_catchall = PMA_DRAM_CATCHALL if routing else PMA_DRAM_CATCHALL_NO_ROUTING
    for idx, value, desc in ((catchall_base, PMA_IO_CATCHALL, "IO 0-2GB"), (catchall_base + 1, dram_catchall, "DRAM 0-2^56")):
        if idx >= PMA_DIRECT_CSR_ENTRIES:
            code += f"""
                # PMA catchall pmacfg{idx} ({desc})
                li t1, 0x{PMA_INDIRECT_SELECT_BASE + idx:x}
                csrw miselect, t1
                li t0, 0x{value:x}
                csrw mireg, t0
            """
            if clear_masks:
                code += """    csrw mireg2, x0
            """
        else:
            code += f"""
                # PMA catchall pmacfg{idx} ({desc})
                li t0, 0x{value:x}
                csrw 0x{PMACFG_CSR + idx:x}, t0
            """
            if clear_masks:
                code += f"""    csrw 0x{PMAMASK_CSR + idx:x}, x0
            """
    return code


# -- the entries object --


def write_code(core: TtCore) -> Callable[[PmaEntry, Sequence[str]], str]:
    """Run-time pmacfg write of one entry, through two scratch registers (value, address)."""

    def code(entry: PmaEntry, regs: Sequence[str]) -> str:
        value, addr = regs[0], regs[1]
        lines = [f"li {value}, 0x{pmacfg_value(entry.base, entry.size, entry.attrs, core):x}"]
        if entry.symbol:
            lines += [f"li {addr}, {entry.symbol}", f"or {value}, {value}, {addr}"]
        return "\n".join(lines + _runtime_write(entry.index, value, addr))

    return code


def clear_code(index: int, regs: Sequence[str]) -> str:
    "Run-time invalidation of one pmacfg entry"
    return "\n".join(_runtime_write(index, "x0", regs[0]))


def _runtime_write(index: int, value: str, select: str) -> List[str]:
    if index < PMA_DIRECT_CSR_ENTRIES:
        return [f"csrw 0x{PMACFG_CSR + index:x}, {value}"]
    return [f"li {select}, 0x{PMA_INDIRECT_SELECT_BASE | index:x}", f"csrw miselect, {select}", f"csrw mireg, {value}"]


def tt_entries(
    core: TtCore = TtCore.CURRENT,
    *,
    ncio_atomics: bool = False,
    pbmt_strips_atomics: bool = True,
    num_pmas: int = 64,
    user_programmable: int = 0,
    shift_on_load: int = 0,
    indirect_pct: int = 0,
    zero_user_entries: bool = False,
    rng: Optional[RandNum] = None,
) -> PmaEntries:
    """The pmacfg entries of a Tenstorrent core.

    :param ncio_atomics: non-cacheable memory and I/O may carry atomics (current core only)
    :param pbmt_strips_atomics: a PBMT NC or IO leaf removes atomics from the memory it maps
    :param user_programmable: entries ``[0, n)`` are left for the test to program
    :param shift_on_load: the bootrom's first ``n`` entries are moved to just under the catch-alls
    :param indirect_pct: how often an entry below 16 is written through miselect/mireg
    :param zero_user_entries: clear the user-programmable entries at boot
    """
    routing = core is TtCore.LEGACY
    catchall_base = num_pmas - PMA_NUM_CATCHALLS
    move_base = catchall_base - shift_on_load
    if user_programmable > move_base:
        raise ValueError(f"{user_programmable} user-programmable + {shift_on_load} moved + {PMA_NUM_CATCHALLS} catch-all entries exceed {num_pmas} PMA entries")

    def boot_code(entries: Sequence[PmaEntry], featmgr: "FeatMgr") -> str:
        programmed = sorted(entries, key=lambda e: e.index)
        if not programmed and not shift_on_load:
            return ""
        outside = [e.index for e in programmed if not user_programmable <= e.index < move_base]
        if outside:
            raise ValueError(f"PMA entries {outside} are outside the programmable entries [{user_programmable}, {move_base})")
        code = "\nloader__setup_pma:\n"
        # The move reads entries [0, shift) first: every later pass clobbers them
        code += move_code(shift_on_load, move_base)
        # Catchalls first: boot entries 14/15 still hold catchall values, so coverage never lapses while lower entries change
        code += catchall_code(catchall_base, routing, clear_masks=False)
        if zero_user_entries and user_programmable:
            # Boot pmacfg14/15 catchalls left in a user entry would outrank every real entry
            code += invalidate_code(range(user_programmable), indirect_pct, rng)
        for entry in programmed:
            value = pmacfg_value(entry.base, entry.size, entry.attrs, core)
            what = f"{entry.kind.value} {entry.name} base:0x{entry.base:x}, size:0x{entry.size:x}".replace("  ", " ")
            code += entry_code(entry.index, value, pmamask_value(entry.mask), what, indirect_pct=indirect_pct, rng=rng)
        used = {e.index for e in programmed}
        code += invalidate_code([i for i in range(user_programmable, move_base) if i not in used], indirect_pct, rng)
        return code

    slots: Dict[range, Slot] = {}
    if user_programmable:
        slots[range(0, user_programmable)] = Slot(SlotState.OPAQUE)
    if move_base > user_programmable:
        slots[range(user_programmable, move_base)] = Slot(SlotState.RW, Masked(min_size=0x1000, free_mask=True))
    if shift_on_load:
        slots[range(move_base, catchall_base)] = Slot(SlotState.OPAQUE)
    # The catch-alls are what boot code writes: uncached memory over the low 2 GiB, then cacheable memory over everything
    high = PMA_DRAM_CATCHALL if routing else PMA_DRAM_CATCHALL_NO_ROUTING
    slots[range(catchall_base, catchall_base + 1)] = Slot(SlotState.CONST, Fixed(0, 1 << 31), attrs=pmacfg_attrs(PMA_IO_CATCHALL, core))
    slots[range(catchall_base + 1, num_pmas)] = Slot(SlotState.CONST, Fixed(0, 1 << 56), attrs=pmacfg_attrs(high, core))

    pte_rules: List[PteRule] = []
    if pbmt_strips_atomics:
        for pbmt in (1, 2):
            pte_rules.append(PteRule(stage=(Stage.S, Stage.VS, Stage.G), when={"pbmt": pbmt}, meet={"amo": AmoClass.NONE, "rsrv": RsrvClass.NONE}))

    return PmaEntries(
        slots=slots,
        legal=tt_legal(core, ncio_atomics),
        boot_code=boot_code,
        write_code=write_code(core),
        clear_code=clear_code,
        attr_fields=(COMBINING, ROUTING) if routing else (COMBINING,),
        pte_rules=tuple(pte_rules),
        program_memory_map=True,
        platform=core,
        varies=("read", "write", "execute", "amo", "rsrv", "cacheable", "channel"),
    )


def featmgr_entries(core: TtCore, featmgr: "FeatMgr", rng: Optional[RandNum], *, ncio_atomics: bool = False, pbmt_strips_atomics: bool = True) -> PmaEntries:
    "``tt_entries`` sized from the cpuconfig and command-line PMA settings"
    randomize = featmgr.enable_pma_randomization
    indirect_pct = featmgr.pma_indirect_access_pct
    if indirect_pct < 0:
        indirect_pct = 50 if randomize else 0  # auto: split direct/indirect for entries 0-15 when randomizing
    return tt_entries(
        core,
        ncio_atomics=ncio_atomics,
        pbmt_strips_atomics=pbmt_strips_atomics,
        num_pmas=featmgr.num_pmas,
        user_programmable=featmgr.user_programmable_pmacfg,
        shift_on_load=featmgr.shift_pma_on_load,
        indirect_pct=indirect_pct,
        zero_user_entries=randomize,
        rng=rng,
    )
