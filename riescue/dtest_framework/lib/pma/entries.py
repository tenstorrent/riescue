# SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC
# SPDX-License-Identifier: Apache-2.0

"""A core's programmable PMA entries: what they can do and how to program them.

A core whose attributes are set at run time returns one :class:`PmaEntries` from
``Conf.get_pma_entries``. It says which entries exist and what address shapes they
match, decides which attribute sets are legal, and supplies the code that programs the
entries RiESCUE chooses. Nothing here names a register or assumes a CSR.
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from enum import Enum
from itertools import product
from typing import TYPE_CHECKING, Callable, Dict, Hashable, List, Mapping, Optional, Sequence, Tuple, Union

from riescue.dtest_framework.lib.pma.attrs import PmaAttrs, PmaKind, pma_space, to_label
from riescue.riemap.labels import AttrField, Label, LabelSpace

if TYPE_CHECKING:
    from riescue.dtest_framework.config.featmanager import FeatMgr


def _power_of_two(value: int) -> bool:
    return value > 0 and not value & (value - 1)


@dataclass(frozen=True)
class Masked:
    """An aligned power-of-two block of at least ``min_size``.

    ``free_mask`` lets an entry also ignore address bits above its size, so it matches
    the block at every setting of those bits.
    """

    min_size: int = 0x1000
    free_mask: bool = False

    def __post_init__(self) -> None:
        if not _power_of_two(self.min_size):
            raise ValueError(f"min_size must be a power of two, got 0x{self.min_size:x}")


@dataclass(frozen=True)
class Range:
    """Any ``[lo, hi)`` aligned to ``granule``."""

    granule: int = 0x1000

    def __post_init__(self) -> None:
        if not _power_of_two(self.granule):
            raise ValueError(f"granule must be a power of two, got 0x{self.granule:x}")


@dataclass(frozen=True)
class Fixed:
    """A constant region: slot ``i`` of its range covers ``size`` bytes at ``first + i * size``."""

    first: int
    size: int

    def __post_init__(self) -> None:
        if self.size <= 0 or self.first < 0:
            raise ValueError(f"not a region: first 0x{self.first:x}, size 0x{self.size:x}")


Shape = Union[Masked, Range, Fixed]


class SlotState(Enum):
    RW = "rw"  #: RiESCUE may set it
    CONST = "const"  #: hardwired to ``Slot.attrs`` over its ``Fixed`` match
    OPAQUE = "opaque"  #: RiESCUE neither sets it nor reasons about it


@dataclass(frozen=True)
class Slot:
    """What the entries of one index range are.

    ``attrs`` pins the attributes: required on a ``CONST`` slot, optional on an ``RW``
    slot whose address is programmable but whose type is not.
    """

    state: SlotState
    match: Union[Shape, Tuple[Shape, ...]] = ()
    attrs: Optional[PmaAttrs] = None

    def __post_init__(self) -> None:
        if self.state is SlotState.RW and not self.shapes:
            raise ValueError("an RW slot needs a match shape")
        if self.state is SlotState.CONST:
            if self.attrs is None or len(self.shapes) != 1 or not isinstance(self.shapes[0], Fixed):
                raise ValueError("a CONST slot needs attrs and exactly one Fixed match")

    @property
    def shapes(self) -> Tuple[Shape, ...]:
        "``match`` as a tuple"
        return self.match if isinstance(self.match, tuple) else (self.match,)


class EntryKind(Enum):
    REQUESTED = "requested"  #: a test asked for these attributes
    MEMORY_MAP = "memory_map"  #: covers a memory-map range
    DECOY = "decoy"  #: programmed over unused memory to stress matching


@dataclass(frozen=True)
class PmaEntry:
    """One entry RiESCUE chose. ``mask`` holds the extra don't-care address bits of a ``Masked`` match."""

    index: int
    base: int
    size: int
    attrs: PmaAttrs
    kind: EntryKind = EntryKind.REQUESTED
    mask: int = 0
    name: str = ""  # the region's name, for comments
    symbol: str = ""  # run-time writes: the assembly symbol holding a base known only at link time (``base`` is then 0)


class Rank(Enum):
    LOWEST_INDEX = "lowest_index"
    HIGHEST_INDEX = "highest_index"


class Overlap(Enum):
    RANK = "rank"  #: overlapping entries are resolved by rank
    ILLEGAL = "illegal"  #: entries may never overlap


class Stage(Enum):
    S = "s"
    VS = "vs"
    G = "g"


class PteBase(Enum):
    PMA = "pma"  #: the rule adjusts the PMA's attributes
    NONE = "none"  #: the rule replaces them; the PMA is ignored


@dataclass(frozen=True)
class PteRule:
    """What a leaf PTE encoding does to the attributes of the memory it maps.

    ``when`` selects the rule by PTE field value and ``gate`` by CSR field value.
    ``set`` overrides attributes; ``meet`` lowers ordered attributes to at most the
    given value and never raises them.
    """

    stage: Tuple[Stage, ...]
    when: Mapping[str, Hashable]
    gate: Mapping[str, Hashable] = field(default_factory=dict)
    set: Mapping[str, Hashable] = field(default_factory=dict)
    meet: Mapping[str, Hashable] = field(default_factory=dict)
    base: PteBase = PteBase.PMA

    def __post_init__(self) -> None:
        object.__setattr__(self, "stage", tuple(self.stage))
        for name, value in (("when", self.when), ("gate", self.gate), ("set", self.set), ("meet", self.meet)):
            object.__setattr__(self, name, dict(value))

    def apply(self, label: Label, space: LabelSpace) -> Label:
        "The label of memory with ``label`` seen through a PTE this rule selects"
        changes: Dict[str, Hashable] = dict(self.set)
        values = space.values(label)
        for name, ceiling in self.meet.items():
            allowed = space.at_most(name, ceiling)
            if values[name] not in allowed:
                changes[name] = ceiling
        return space.replace(label, changes)


#: The attributes an entry is assumed able to set when :attr:`PmaEntries.varies` is left alone
DEFAULT_VARIES = ("read", "write", "execute", "amo", "rsrv", "cacheable")

BootCode = Callable[[Sequence[PmaEntry], "FeatMgr"], str]
WriteCode = Callable[[PmaEntry, Sequence[str]], str]
ClearCode = Callable[[int, Sequence[str]], str]


@dataclass(frozen=True, eq=False)
class PmaEntries:
    """A core's programmable entries.

    :param slots: what each index range is
    :param legal: whether an ``RW`` slot may take an attribute set
    :param boot_code: M-mode assembly that programs every chosen entry. It owns the
        registers, bit encoding, write order, enable bits and flushes. A core set from
        outside the test returns ``""``.
    :param write_code: assembly that programs one entry while a test runs, given scratch registers
    :param clear_code: assembly that invalidates one entry while a test runs
    :param rank: which entry wins where entries overlap
    :param fixed_wins: the fixed memory map outranks the entries, instead of the reverse
    :param program_memory_map: the memory map is not hardwired: each of its ranges is programmed into an entry too
    :param attr_fields: the core's own attributes
    :param pte_rules: the core's own page-table rules, checked before the built-in Svpbmt ones
    :param varies: the attributes an entry can set; ``kind`` and ``attr_fields`` always vary,
        and every other attribute takes its default for the kind
    """

    slots: Mapping[range, Slot]
    legal: Callable[[PmaAttrs], bool]
    boot_code: BootCode
    write_code: Optional[WriteCode] = None
    clear_code: Optional[ClearCode] = None
    rank: Rank = Rank.LOWEST_INDEX
    overlap: Overlap = Overlap.RANK
    fixed_wins: bool = False
    program_memory_map: bool = False
    #: An opaque tag a consumer written for this platform can recognise the entries by
    platform: Hashable = None
    attr_fields: Tuple[AttrField, ...] = ()
    pte_rules: Tuple[PteRule, ...] = ()
    varies: Tuple[str, ...] = DEFAULT_VARIES
    #: The standard attributes plus this core's own
    space: LabelSpace = field(init=False, repr=False)
    _legal_labels: Optional[Tuple[Label, ...]] = field(init=False, repr=False, default=None)

    def __post_init__(self) -> None:
        ordered = sorted(self.slots.items(), key=lambda item: item[0].start)
        end = 0
        for indices, _ in ordered:
            if indices.step != 1 or len(indices) == 0:
                raise ValueError(f"slot ranges must be non-empty with step 1, got {indices!r}")
            if indices.start < end:
                raise ValueError(f"slot range {indices!r} overlaps an earlier one")
            end = indices.stop
        object.__setattr__(self, "slots", dict(ordered))
        object.__setattr__(self, "attr_fields", tuple(self.attr_fields))
        object.__setattr__(self, "pte_rules", tuple(self.pte_rules))
        object.__setattr__(self, "varies", tuple(self.varies))
        object.__setattr__(self, "space", pma_space(self.attr_fields))
        for name in self.varies:
            self.space.attr(name)

    @property
    def count(self) -> int:
        "One past the highest entry index"
        return max((indices.stop for indices in self.slots), default=0)

    def slot(self, index: int) -> Slot:
        for indices, slot in self.slots.items():
            if index in indices:
                return slot
        raise IndexError(f"entry {index} is in no slot range")

    def indices(self, state: SlotState) -> List[int]:
        return [i for indices, slot in self.slots.items() if slot.state is state for i in indices]

    @classmethod
    def hardwired(cls) -> "PmaEntries":
        "A core with no programmable entries: the memory map is all there is"
        return cls(slots={}, legal=lambda attrs: False, boot_code=lambda entries, featmgr: "")

    def legal_labels(self) -> Tuple[Label, ...]:
        """Every label an ``RW`` slot may take: ``legal`` asked once per candidate, in a fixed order.

        Unless ``varies`` lists them, ``pt_read`` / ``pt_write`` are the kind's default limited by
        ``read`` / ``write``: memory that cannot be read cannot be walked.
        """
        if self._legal_labels is not None:
            return self._legal_labels
        space = self.space
        names = [name for name in self.varies if name != "kind"] + [f.name for f in self.attr_fields]
        names = list(dict.fromkeys(names))
        fields = [space.attr(name) for name in names]
        own = [f.name for f in self.attr_fields]
        widths = [name for name in names if name not in own and name not in PmaAttrs.__dataclass_fields__]
        labels: List[Label] = []
        for kind in PmaKind:
            base = PmaAttrs() if kind is PmaKind.MAIN else PmaAttrs.io()
            for combo in product(*(f.values for f in fields)):
                values = dict(zip(names, combo))
                custom = tuple((name, values.pop(name)) for name in own)
                if widths:
                    values["widths"] = frozenset(w for w in base.widths if values.pop(f"width{w}", True))
                if "pt_read" not in values:
                    values["pt_read"] = base.pt_read and values.get("read", base.read)
                if "pt_write" not in values:
                    values["pt_write"] = base.pt_write and values.get("write", base.write)
                attrs = replace(base, custom=custom, **values)
                if self.legal(attrs):
                    labels.append(to_label(attrs, space))
        result = tuple(labels)
        object.__setattr__(self, "_legal_labels", result)
        return result
