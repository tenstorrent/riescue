# SPDX-FileCopyrightText: © 2025 Tenstorrent AI ULC
# SPDX-License-Identifier: Apache-2.0

# pyright: strict

from __future__ import annotations
import logging
from dataclasses import dataclass
from typing import Optional


from riescue.lib.enums import Xlen, RiscvPmpAddressMatchingModes, PmpAttributes
from riescue.riemap.labels import AttrField, Cube, Label, LabelSpace

"""
Package containing PMP related classes. Used to generate ``pmpcfg`` and ``pmpaddr`` CSRs.
"""

log = logging.getLogger(__name__)

#: The permissions of a PMP entry, as a RieMap label space.
PMP_SPACE = LabelSpace((AttrField("read", (0, 1), ordered=True), AttrField("write", (0, 1), ordered=True), AttrField("execute", (0, 1), ordered=True)))


def pmp_legal_labels() -> tuple[Label, ...]:
    """Every permission set an entry can hold (write needs read), most permissive first."""
    perms = [(read, write, execute) for read in (1, 0) for write in (1, 0) for execute in (1, 0) if read or not write]
    return tuple(PMP_SPACE.label({"read": read, "write": write, "execute": execute}) for read, write, execute in perms)


@dataclass
class PmpCfg:
    """
    Model of a pmpcfg register.

    :param Xlen xlen: the XLEN of the PMP configuration, used to determine number of entries
    """

    name: str
    value: int
    xlen: Xlen = Xlen.XLEN64

    def __post_init__(self):
        self.num_entries = self.xlen // 8


@dataclass
class PmpAddr:
    """
    Model of a pmpaddr register.

    :param int address: the address of the PMP entry
    :param Xlen xlen:  XLEN used to validate address bits
    """

    name: str
    address: int
    xlen: Xlen = Xlen.XLEN64
    addr_matching: RiscvPmpAddressMatchingModes = RiscvPmpAddressMatchingModes.OFF

    def __str__(self):
        return f"{self.name}: 0x{self.address:x} (A={self.addr_matching.name}, )"

    def range(self) -> tuple[int, int]:
        "Return range for debug and testing"
        if self.addr_matching == RiscvPmpAddressMatchingModes.NAPOT:
            mask = self.address
            ones = 0
            while mask & 1:
                ones += 1
                mask >>= 1
            size = 1 << (ones + 3)  # 4-byte granule × 2^{ones}
            base = (self.address & ~((1 << ones) - 1)) << 2
            return base, size
        elif self.addr_matching == RiscvPmpAddressMatchingModes.NA4:
            return self.address * PmpEntry.PMP_GRANULE, 4
        elif self.addr_matching == RiscvPmpAddressMatchingModes.OFF:
            return 0, 0
        elif self.addr_matching == RiscvPmpAddressMatchingModes.TOR:
            raise ValueError("TOR mode not supported for PmpAddr.range()")
        else:
            raise ValueError(f"unsupported mode {self.addr_matching}")


@dataclass
class PmpRegisters:
    """
    Holds the concrete CSR values for a single PMP entry.

    :param PmpCfg cfg: the PMP configuration
    :param list[PmpAddr] addr: the PMP address registers
    """

    cfg: PmpCfg
    addr: list[PmpAddr]


@dataclass
class PmpEntry:
    """
    A single logical PMP entry. Contains logic to generate pmpaddr and pmpcfg values.

    Can be expanded later to optimize PMP region overlaps.

    :param int base: region start address
    :param int size: region size in bytes: 4 for NA4, a power of two ≥ 8 for NAPOT
    :param PmpAttributes perms: PMP attributes of the range. E.g. "rwx", "rw", "r"
    :param PmpAddrMatching addr_matching: the address matching mode
    """

    PMP_GRANULE = 4  # pmpaddr holds address bits [..:2]; not the implementation grain

    base: int
    size: int
    perms: PmpAttributes | int
    addr_matching: RiscvPmpAddressMatchingModes = RiscvPmpAddressMatchingModes.OFF

    def to_pmpaddr(self, idx: int) -> PmpAddr:
        """
        generate a PmpAddr object from this entry

        :param int idx: the index of the PMP entry
        """
        return PmpAddr(
            name=f"pmpaddr{idx}",
            address=self.encode_addr(),
            xlen=Xlen.XLEN64,
            addr_matching=self.addr_matching,
        )

    def encode_addr(self) -> int:
        """
        Encode *pmpaddrN* for this entry.

        :returns: encoded address field
        :rtype: int
        :raises ValueError: if ``base``, ``size`` or ``addr_matching`` are inconsistent
        """
        gran = self.PMP_GRANULE

        if self.addr_matching == RiscvPmpAddressMatchingModes.OFF:
            return 0
        elif self.addr_matching == RiscvPmpAddressMatchingModes.TOR:
            return (self.base + self.size) // gran  # field holds (top-of-range >> 2)
        elif self.addr_matching == RiscvPmpAddressMatchingModes.NA4:
            if self.size != 4 or self.base % 4:
                raise ValueError("NA4 requires a 4-byte aligned 4-byte region")
            return self.base // gran
        elif self.addr_matching == RiscvPmpAddressMatchingModes.NAPOT:
            if self.size < 8 or (self.size & (self.size - 1)):
                raise ValueError("NAPOT size must be power-of-two ≥ 8 bytes")
            size_gran = self.size // gran
            mask = (size_gran - 1) >> 1
            return (self.base // gran) | mask
        else:
            raise ValueError(f"unsupported mode {self.addr_matching}")

    def to_pmpcfg(self, idx: int) -> PmpCfg:
        """
        generate a PmpCfg object from this entry

        :param int idx: the index of the PMP entry
        """
        return PmpCfg(
            name=f"pmpcfg{idx}",
            value=self.encode_cfg(),
            xlen=Xlen.XLEN64,
        )

    def encode_cfg(self) -> int:
        """
        Encode the entry into the eight-bit chunk written to *pmpcfgN*.

        :returns: encoded cfg byte
        :rtype: int
        """
        perm_bits = self.perms if isinstance(self.perms, int) else self.perms.bits()
        log.debug(f"permission bits for base = 0x{self.base:x} {perm_bits:b} | {self.addr_matching.encode():b}")
        return perm_bits | self.addr_matching.encode()


@dataclass(eq=False)
class PmpInfo:
    """
    A PMP entry a test requests (random_addr or page_mapping ``pmp_*``). Its NAPOT region is placed by RieMap, so
    ``pmp_address`` stays 0 until read-back. Identity-compared: sharers hold the same object.

    :param str pmp_name: region name; ``<pmp_name>_base`` / ``<pmp_name>_size`` equates are published under it
    :param int pmp_size: region size in bytes; rounded up to a power of two when placed (NA4 for 4 bytes)
    """

    pmp_name: str = ""
    pmp_address: int = 0
    pmp_size: int = 0
    pmp_read: int = 1
    pmp_write: int = 1
    pmp_execute: int = 1

    def __post_init__(self) -> None:
        for field in ("pmp_read", "pmp_write", "pmp_execute"):
            if getattr(self, field) not in (0, 1):
                raise ValueError(f"{field} must be 0 or 1, got {getattr(self, field)}")
        if self.pmp_write and not self.pmp_read:
            raise ValueError("pmp_write=1 needs pmp_read=1 (R=0,W=1 is reserved)")

    def perm_key(self) -> tuple[int, int, int]:
        """The permissions as ``(read, write, execute)``."""
        return (self.pmp_read, self.pmp_write, self.pmp_execute)

    def cube(self) -> Cube:
        """The requirement for exactly these permissions."""
        return PMP_SPACE.cube({"read": [self.pmp_read], "write": [self.pmp_write], "execute": [self.pmp_execute]})

    @classmethod
    def placed(cls, name: str, address: int, size: int, label: Label) -> "PmpInfo":
        """The entry of a placed region with ``label``'s permissions."""
        read, write, execute = label
        return cls(pmp_name=name, pmp_address=address, pmp_size=size, pmp_read=read, pmp_write=write, pmp_execute=execute)

    def bits(self) -> int:
        """pmpcfg R/W/X bits."""
        return self.pmp_read | self.pmp_write << 1 | self.pmp_execute << 2


class PmpRegion:
    """
    Incrementally build PMP configuration and generate CSR values

    :param bool pad_napot: if True, then the region will be padded to the pervious region or 0
    :param int granule: implementation PMP grain in bytes (2^(G+2)); NA4 only exists when it is 4

    Usage:
    .. code-block:: python

        builder = PmpRegion()
        builder.add_region(0x80000000, 0x1000, "rx")

        for reg in builder.encode():
            print(f"pmpcfg{reg.cfg.name}: 0x{reg.cfg.value:x}")
            for addr in reg.addr:
                print(f"pmpaddr{addr.name}: 0x{addr.address:x}")

    """

    PMP_NAPOT_GRANULE = 8  # smallest NAPOT region size the encoding allows

    def __init__(self, pad_napot: bool = True, xlen: Xlen = Xlen.XLEN64, granule: int = 4) -> None:
        self.pad_napot = pad_napot
        self._entries: list[PmpEntry] = []
        self._requested: list[PmpInfo] = []
        self.xlen = xlen
        self.granule = granule

    @property
    def granule(self) -> int:
        return self._granule

    @granule.setter
    def granule(self, value: int) -> None:
        if value < 4 or value & (value - 1):
            raise ValueError(f"PMP granule must be a power of two >= 4, got {value}")
        self._granule = value

    @property
    def min_napot(self) -> int:
        """Smallest NAPOT region this implementation can match."""
        return max(self.PMP_NAPOT_GRANULE, self._granule)

    def min_region(self) -> int:
        """Smallest requested region: 4 (NA4) when the grain is 4 bytes, else :attr:`min_napot`."""
        return 4 if self._granule == 4 else self.min_napot

    def is_na4(self, base: int, size: int) -> bool:
        """``True`` if [base, base + size) is a 4-byte NA4 region this implementation can match."""
        return size == 4 and self._granule == 4 and base % 4 == 0

    def __len__(self) -> int:
        return len(self._requested) + len(self._entries)

    def entry_count(self, memory_map: bool = True) -> int:
        """Entries :meth:`encode` produces: requested regions, plus the memory-map regions when ``memory_map``."""
        return len(self._requested) + (len(self._entries) if memory_map else 0)

    def secure_offset(self) -> Optional[int]:
        """
        Position of the first secure (PA bit 55) region among the memory-map entries. Where those entries start is the
        loader's choice (:meth:`encode_layout`), so the PMP entry index is that start plus this offset.

        :returns: the position, or None without a secure memory-map region
        """
        return next((i for i, e in enumerate(self._entries) if e.base & PmpRegion.SECURE_BIT), None)

    @property
    def requested(self) -> list[PmpInfo]:
        """Requested entries, in priority order."""
        return list(self._requested)

    def add_entry(self, info: PmpInfo) -> PmpRegion:
        """
        Add a placed requested entry. Requested entries encode ahead of every :meth:`add_region` entry, so their
        permissions win over the memory-map entries that also cover them.
        """
        if not (self.is_napot(info.pmp_address, info.pmp_size) or self.is_na4(info.pmp_address, info.pmp_size)):
            raise ValueError(f"PMP region {info.pmp_name} [0x{info.pmp_address:x}, +0x{info.pmp_size:x}) is not NAPOT or NA4 at a {self._granule}-byte grain")
        self._requested.append(info)
        return self

    def is_napot(self, base: int, size: int) -> bool:
        """
        Return ``True`` if the region [base, base + size) can be encoded as a
        NAPOT PMP entry.

        A NAPOT region must satisfy two constraints:

            -  ``size`` is a power of two not smaller than the hardware granule
            - ``base`` is naturally aligned to that ``size``

        :param int base: region start address
        :param int size: region length in bytes
        """
        if size < self.min_napot:
            return False
        if size & (size - 1):  # not a power of two
            return False
        return (base & (size - 1)) == 0  # naturally aligned

    def align_napot(self, base: int, size: int) -> list[tuple[int, int]]:
        """
        Strategies for aligning a region to a NAPOT region
        if ``pad_napot`` is set, then the region will be padded to the pervious region or 0
        otherwise will attempt to cover the region NAPOT regions. This can raise an error if all regions cannot be covered by NAPOT regions.

        """
        if self.pad_napot:
            return self.napot_pad(base, size)
        else:
            return self.napot_cover(base, size, self.min_napot)

    def napot_pad(self, base: int, size: int) -> list[tuple[int, int]]:
        # expand down to the previous aligned boundary and up to the next
        # power-of-two so that the whole interval fits into one NAPOT entry
        cover_size = max(1 << (base + size - 1).bit_length(), self.min_napot)
        cover_base = base & ~(cover_size - 1)
        return [(cover_base, cover_size)]

    @staticmethod
    def napot_cover(base: int, size: int, min_size: int = PMP_NAPOT_GRANULE) -> list[tuple[int, int]]:
        """
        Return a list of (base, size) NAPOT regions that exactly cover
        ``[base, base + size)`` with the fewest entries.

        Breaks down the range into the largest power-of-two chunks that are naturally aligned.
        Throws an error if any chunks have a size less than ``min_size``.

        :param int base: range start
        :param int size: range length in bytes
        :param int min_size: smallest NAPOT region the implementation can match
        :returns: list of (addr, length) pairs
        :rtype: list[tuple[int, int]]
        :raises ValueError: if any of the chunks are smaller than ``min_size``
        """
        out: list[tuple[int, int]] = []
        addr, rem = base, size
        while rem:
            align = addr & -addr  # largest power-of-two divisor of addr
            span = 1 << (rem.bit_length() - 1)  # largest power-of-two ≤ rem
            if span <= align or align == 0:
                chunk = span
            else:
                chunk = align
            if chunk < min_size:
                raise ValueError(f"chunk size {chunk} is less than the smallest NAPOT region {min_size}")
            out.append((addr, chunk))
            addr += chunk
            rem -= chunk
        return out

    SECURE_BIT = 1 << 55

    def add_region(self, base: int, size: int, secure: bool = False) -> PmpRegion:
        """
        Append RWX NAPOT entries covering ``[base, base + size)``. Overlaps are not merged.

        :param bool secure: set bit 55 of the base (secure world address)
        :returns: self to allow chaining
        """
        if secure:
            base |= PmpRegion.SECURE_BIT
        perms = PmpAttributes.R_W_X
        if self.xlen == Xlen.XLEN32:
            # RV32 pmpaddr holds PA[33:2]; clip regions to the 34-bit physical space
            pa_limit = 1 << 34
            if base >= pa_limit:
                return self
            size = min(size, pa_limit - base)
        log.debug(f"Adding region {base:x} {size:x} {perms} bit55={base & 0x0080000000000000:x}")
        if self.is_napot(base, size):
            napot_regions = [(base, size)]
        else:
            napot_regions = self.align_napot(base, size)
            log.debug(f"Split region into {len(napot_regions)} NAPOT regions")

        for napot_start, napot_size in napot_regions:
            log.debug(f"Adding NAPOT region {napot_start:x} {napot_size:x} {perms}")
            self._entries.append(PmpEntry(napot_start, napot_size, perms, addr_matching=RiscvPmpAddressMatchingModes.NAPOT))

        return self

    @staticmethod
    def catchall_entries(num_entries: int, loader_catchall: bool) -> list[int]:
        """
        Entries the loader reserves for RWX catchalls over all memory: always the last implemented entry,
        plus the one below it when ``pmp_catchall`` is on.

        The last entry has the lowest priority, so a catchall there never overrides an entry a test programs.
        """
        return [num_entries - 2, num_entries - 1] if loader_catchall else [num_entries - 1]

    @staticmethod
    def cfg_slot(idx: int, xlen: Xlen) -> tuple[str, int]:
        """
        Return the ``pmpcfgN`` CSR name and bit shift holding entry ``idx``'s config byte.

        RV64 packs 8 entries per even-numbered pmpcfg; RV32 packs 4 per pmpcfg.
        """
        per_cfg = xlen // 8
        cfg_num = idx // per_cfg
        if xlen == Xlen.XLEN64:
            cfg_num *= 2
        return f"pmpcfg{cfg_num}", 8 * (idx % per_cfg)

    def encode(self, first_entry: int = 0, memory_map: bool = True) -> list[PmpRegisters]:
        """
        Produce the CSR register values, requested regions first and the memory-map regions right after them.

        :param int first_entry: PMP entry index the first region lands on; later regions follow in order
        :param bool memory_map: include the memory-map regions after the requested regions
        :returns: concrete register values
        :rtype: PmpRegisters
        """
        memory_map_first = first_entry + len(self._requested)
        return self.encode_layout(first_entry, memory_map_first if memory_map else None)

    def encode_layout(self, requested_first: int, memory_map_first: Optional[int]) -> list[PmpRegisters]:
        """
        Produce the CSR register values with the requested and memory-map regions each placed as a block.

        Each ``pmpcfgN`` that holds a placed entry is written once with every placed byte it holds, so the two blocks
        may share a register.

        :param int requested_first: PMP entry index of the first requested region
        :param memory_map_first: PMP entry index of the first memory-map region; None leaves them out
        :returns: concrete register values, in entry order
        :raises ValueError: when nothing is placed or the blocks overlap
        """
        requested = [
            PmpEntry(
                info.pmp_address,
                info.pmp_size,
                info.bits(),
                addr_matching=RiscvPmpAddressMatchingModes.NA4 if self.is_na4(info.pmp_address, info.pmp_size) else RiscvPmpAddressMatchingModes.NAPOT,
            )
            for info in self._requested
        ]
        placed = {requested_first + offset: entry for offset, entry in enumerate(requested)}
        if memory_map_first is not None:
            for offset, entry in enumerate(self._entries):
                idx = memory_map_first + offset
                if idx in placed:
                    raise ValueError(f"PMP entry {idx} holds both a requested and a memory-map region")
                placed[idx] = entry
        if not placed:
            raise ValueError("no PMP entries but Pmp requsted")

        groups: dict[str, PmpRegisters] = {}
        for idx in sorted(placed):
            entry = placed[idx]
            cfg_name, shift = self.cfg_slot(idx, self.xlen)
            group = groups.setdefault(cfg_name, PmpRegisters(cfg=PmpCfg(name=cfg_name, value=0, xlen=self.xlen), addr=[]))
            group.cfg.value |= entry.encode_cfg() << shift
            group.addr.append(entry.to_pmpaddr(idx))
            log.debug(f"encoding cfg for base = 0x{entry.base:x} has {entry.encode_cfg():x} 0x{group.cfg.value:x}")
        return list(groups.values())
