# SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC
# SPDX-License-Identifier: Apache-2.0

"""Physical memory attributes in the RISC-V privileged spec's vocabulary.

:class:`PmaAttrs` is what a region of physical memory supports. It is a typed view of
a label in :data:`PMA_SPACE`, the label space RieMap places PMA requests in; a core's
own attributes extend that space with more fields.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from enum import Enum, IntEnum
from typing import Dict, FrozenSet, Hashable, Iterable, Mapping, Optional, Tuple

from riescue.riemap.labels import AttrField, Label, LabelSpace

#: Access widths in bytes that an attribute set states support for.
WIDTHS = (1, 2, 4, 8, 16)


class PmaKind(Enum):
    MAIN = "main"
    IO = "io"


class AmoClass(IntEnum):
    "Weakest first; each class supports every AMO of the classes below it"

    NONE = 0
    SWAP = 1
    LOGICAL = 2
    ARITHMETIC = 3
    CASW = 4
    CASD = 5
    CASQ = 6


class RsrvClass(IntEnum):
    NONE = 0
    NON_EVENTUAL = 1
    EVENTUAL = 2


class Misaligned(IntEnum):
    "What a misaligned access does. Both faults rank below OK"

    ACCESS_FAULT = 0
    MISALIGNED_FAULT = 1
    OK = 2


class OpClass(Enum):
    LOAD = "load"
    STORE = "store"
    AMO = "amo"
    LRSC = "lrsc"


class AmoOp(Enum):
    "The weakest :class:`AmoClass` that supports the operation"

    SWAP = AmoClass.SWAP
    LOGICAL = AmoClass.LOGICAL
    ARITHMETIC = AmoClass.ARITHMETIC
    CAS = AmoClass.CASW


#: The CAS class each access width needs
_CAS_CLASS = {1: AmoClass.CASW, 2: AmoClass.CASW, 4: AmoClass.CASW, 8: AmoClass.CASD, 16: AmoClass.CASQ}


@dataclass(frozen=True)
class PmaAttrs:
    """What one region of physical memory supports. Defaults describe ordinary main memory."""

    kind: PmaKind = PmaKind.MAIN
    read: bool = True
    write: bool = True
    execute: bool = True
    widths: FrozenSet[int] = frozenset(WIDTHS)
    amo: AmoClass = AmoClass.CASQ
    rsrv: RsrvClass = RsrvClass.EVENTUAL
    cacheable: bool = True
    coherent: bool = True
    idempotent_read: bool = True
    idempotent_write: bool = True
    pt_read: bool = True
    pt_write: bool = True
    channel: Optional[int] = None
    misaligned_load: Misaligned = Misaligned.OK
    misaligned_store: Misaligned = Misaligned.OK
    misaligned_amo: Misaligned = Misaligned.MISALIGNED_FAULT
    misaligned_lrsc: Misaligned = Misaligned.MISALIGNED_FAULT
    custom: Tuple[Tuple[str, Hashable], ...] = ()

    def __post_init__(self) -> None:
        unknown = sorted(set(self.widths) - set(WIDTHS))
        if unknown:
            raise ValueError(f"unsupported access widths {unknown}; expected a subset of {WIDTHS}")
        object.__setattr__(self, "widths", frozenset(self.widths))
        object.__setattr__(self, "custom", tuple(sorted(dict(self.custom).items())))

    @classmethod
    def io(cls, **changes: object) -> "PmaAttrs":
        "Ordinary I/O: non-idempotent, uncached, no atomics, no page tables"
        base = cls(
            kind=PmaKind.IO,
            amo=AmoClass.NONE,
            rsrv=RsrvClass.NONE,
            cacheable=False,
            idempotent_read=False,
            idempotent_write=False,
            pt_read=False,
            pt_write=False,
            misaligned_load=Misaligned.ACCESS_FAULT,
            misaligned_store=Misaligned.ACCESS_FAULT,
        )
        return replace(base, **changes)  # type: ignore[arg-type]

    def replace(self, **changes: object) -> "PmaAttrs":
        return replace(self, **changes)  # type: ignore[arg-type]

    def custom_value(self, name: str) -> Hashable:
        return dict(self.custom)[name]

    def can_access(self, op: str, width: int) -> bool:
        "``op`` is one of ``r``, ``w``, ``x``"
        allowed = {"r": self.read, "w": self.write, "x": self.execute}[op]
        return allowed and width in self.widths

    def can_amo(self, op: AmoOp, width: int) -> bool:
        if not (self.can_access("r", width) and self.can_access("w", width)):
            return False
        needed = _CAS_CLASS[width] if op is AmoOp.CAS else op.value
        return self.amo >= needed

    def can_lrsc(self, width: int, need_eventual: bool = False) -> bool:
        if not (self.can_access("r", width) and self.can_access("w", width)):
            return False
        return self.rsrv >= (RsrvClass.EVENTUAL if need_eventual else RsrvClass.NON_EVENTUAL)

    def misaligned(self, op: OpClass) -> Misaligned:
        return {
            OpClass.LOAD: self.misaligned_load,
            OpClass.STORE: self.misaligned_store,
            OpClass.AMO: self.misaligned_amo,
            OpClass.LRSC: self.misaligned_lrsc,
        }[op]


_BOOL = (False, True)
_MISALIGNED = tuple(Misaligned)

#: Channels a description may name; ``None`` is "no I/O channel"
CHANNELS = (None, 0, 1)

#: The standard fields, in label order. Per-width support is one boolean field per width.
_STANDARD: Tuple[AttrField, ...] = (
    AttrField("kind", tuple(PmaKind)),
    AttrField("read", _BOOL, ordered=True),
    AttrField("write", _BOOL, ordered=True),
    AttrField("execute", _BOOL, ordered=True),
    *(AttrField(f"width{w}", _BOOL, ordered=True) for w in WIDTHS),
    AttrField("amo", tuple(AmoClass), ordered=True),
    AttrField("rsrv", tuple(RsrvClass), ordered=True),
    AttrField("cacheable", _BOOL),
    AttrField("coherent", _BOOL),
    AttrField("idempotent_read", _BOOL),
    AttrField("idempotent_write", _BOOL),
    AttrField("pt_read", _BOOL, ordered=True),
    AttrField("pt_write", _BOOL, ordered=True),
    AttrField("channel", CHANNELS),
    AttrField("misaligned_load", _MISALIGNED, ordered=True),
    AttrField("misaligned_store", _MISALIGNED, ordered=True),
    AttrField("misaligned_amo", _MISALIGNED, ordered=True),
    AttrField("misaligned_lrsc", _MISALIGNED, ordered=True),
)

#: The label space of the standard attributes
PMA_SPACE = LabelSpace(_STANDARD)


def pma_space(custom: Iterable[AttrField] = ()) -> LabelSpace:
    "The standard space plus a core's own attributes"
    custom = tuple(custom)
    clash = sorted({f.name for f in custom} & {f.name for f in _STANDARD})
    if clash:
        raise ValueError(f"custom attributes {clash} collide with standard attribute names")
    return PMA_SPACE.extended(custom)


def to_label(attrs: PmaAttrs, space: LabelSpace = PMA_SPACE, defaults: Mapping[str, Hashable] = {}) -> Label:
    """``attrs`` as a label of ``space``. A custom field ``attrs`` leaves out takes ``defaults``, else its first value."""
    values: Dict[str, Hashable] = {
        "kind": attrs.kind,
        "read": attrs.read,
        "write": attrs.write,
        "execute": attrs.execute,
        "amo": attrs.amo,
        "rsrv": attrs.rsrv,
        "cacheable": attrs.cacheable,
        "coherent": attrs.coherent,
        "idempotent_read": attrs.idempotent_read,
        "idempotent_write": attrs.idempotent_write,
        "pt_read": attrs.pt_read,
        "pt_write": attrs.pt_write,
        "channel": attrs.channel,
        "misaligned_load": attrs.misaligned_load,
        "misaligned_store": attrs.misaligned_store,
        "misaligned_amo": attrs.misaligned_amo,
        "misaligned_lrsc": attrs.misaligned_lrsc,
    }
    for w in WIDTHS:
        values[f"width{w}"] = w in attrs.widths
    custom = dict(attrs.custom)
    for f in space.fields[len(_STANDARD) :]:
        values[f.name] = custom.pop(f.name) if f.name in custom else defaults.get(f.name, f.values[0])
    if custom:
        raise ValueError(f"attributes {sorted(custom)} are not declared by this platform")
    return space.label(values)


def from_label(label: Label, space: LabelSpace = PMA_SPACE) -> PmaAttrs:
    values = space.values(label)
    widths = frozenset(w for w in WIDTHS if values.pop(f"width{w}"))
    custom = tuple((f.name, values.pop(f.name)) for f in space.fields[len(_STANDARD) :])
    return PmaAttrs(widths=widths, custom=custom, **values)  # type: ignore[arg-type]
