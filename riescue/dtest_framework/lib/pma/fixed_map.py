# SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC
# SPDX-License-Identifier: Apache-2.0

"""The attributes of the fixed memory map, read from the cpuconfig.

Every memory-map range has attributes: a default for its kind, changed by the range's
own ``pma`` key. :func:`parse_value` turns one written value into the attribute's own
type and is shared with the ``pma_*`` directive keys.
"""

from __future__ import annotations

from dataclasses import dataclass, field as dataclass_field
from enum import Enum
from typing import Any, Dict, Hashable, List, Mapping, Optional

from riescue.dtest_framework.lib.pma.attrs import PMA_SPACE, WIDTHS, AmoClass, PmaAttrs, PmaKind, RsrvClass, from_label, to_label
from riescue.riemap.labels import AttrField, LabelSpace
from riescue.riemap.memory import BaseMem, Memory

_TRUE = {"1", "true", "yes"}
_FALSE = {"0", "false", "no"}


def parse_value(field: AttrField, raw: Any) -> Hashable:
    """``raw`` (a JSON value or directive text) as a value of ``field``.

    Booleans accept ``true``/``false``/``1``/``0``; enumerations accept the member's
    name in any case or its value; ``none`` names a ``None`` value.
    """
    text = raw.strip().lower() if isinstance(raw, str) else None
    for value in field.values:
        if isinstance(value, bool):
            if raw is value or (not isinstance(raw, bool) and raw == int(value)) or (text in (_TRUE if value else _FALSE)):
                return value
        elif isinstance(value, Enum):
            if raw is value or text == value.name.lower() or (text is not None and text == str(value.value).lower()):
                return value
        elif value is None:
            if raw is None or text == "none":
                return value
        elif raw == value and not isinstance(raw, bool):
            return value
        elif text is not None and text == str(value).lower():
            return value
    choices = [v.name.lower() if isinstance(v, Enum) else str(v).lower() for v in field.values]
    raise ValueError(f"{raw!r} is not a value of {field.name!r}; expected one of {choices}")


def kind_default(kind: PmaKind) -> PmaAttrs:
    return PmaAttrs() if kind is PmaKind.MAIN else PmaAttrs.io()


def parse_attrs(raw: Mapping[str, Any], base: PmaAttrs, space: LabelSpace = PMA_SPACE, context: str = "") -> PmaAttrs:
    """``base`` changed by a ``pma`` mapping. A ``kind`` that differs from the base's starts from that kind's default."""
    where = f" in {context}" if context else ""
    raw = dict(raw)
    if "kind" in raw:
        kind = parse_value(space.attr("kind"), raw.pop("kind"))
        if kind is not base.kind:
            base = kind_default(kind)  # type: ignore[arg-type]
    widths = raw.pop("widths", None)
    label = to_label(base, space, dict(base.custom))
    changes: Dict[str, Hashable] = {}
    if widths is not None:
        unknown = sorted(set(widths) - set(WIDTHS))
        if unknown:
            raise ValueError(f"unsupported access widths {unknown}{where}; expected a subset of {list(WIDTHS)}")
        changes.update({f"width{w}": w in widths for w in WIDTHS})
    for name, value in raw.items():
        try:
            changes[name] = parse_value(space.attr(name), value)
        except ValueError as e:
            raise ValueError(f"{e}{where}") from None
    attrs = from_label(space.replace(label, changes), space)
    # A core's own attribute stays unset unless the mapping or the base names it
    named = set(changes) | {name for name, _ in base.custom}
    return attrs.replace(custom=tuple((name, value) for name, value in attrs.custom if name in named))


@dataclass(frozen=True)
class FixedRegion:
    """One memory-map range and the attributes it has before any entry is programmed."""

    name: str
    start: int
    size: int
    attrs: PmaAttrs
    alias_of: str = ""
    #: The memory-map range this came from
    source: Optional[BaseMem] = dataclass_field(default=None, compare=False, repr=False)


def _region(range_: BaseMem, base: PmaAttrs, space: LabelSpace, what: str) -> FixedRegion:
    attrs = parse_attrs(dict(range_.attrs), base, space, f"{what} range {range_.name!r}")
    return FixedRegion(range_.name, range_.start, range_.size, attrs, range_.alias_of, range_)


def fixed_regions(memory: Memory, space: LabelSpace = PMA_SPACE) -> List[FixedRegion]:
    """The memory map as attribute regions, in declaration order within each group.

    A DRAM range is main memory, cacheable if the range says so and otherwise without
    atomics (secure and fixed-window ranges are always cacheable); I/O and reserved ranges are I/O. A custom range has attributes only when
    it carries a ``pma`` key.
    """
    regions: List[FixedRegion] = []
    for dram in memory.dram_ranges:
        base = PmaAttrs() if dram.cacheable else PmaAttrs(cacheable=False, amo=AmoClass.NONE, rsrv=RsrvClass.NONE)
        regions.append(_region(dram, base, space, "dram"))
    for dram in memory.secure_ranges + memory.pma_fixed_ranges:
        regions.append(_region(dram, PmaAttrs(), space, "dram"))
    for io in memory.io_ranges:
        regions.append(_region(io, PmaAttrs.io(), space, "io"))
    for reserved in memory.reserved_ranges:
        regions.append(_region(reserved, PmaAttrs.io(), space, "reserved"))
    for custom in memory.custom_ranges:
        if custom.attrs:
            regions.append(_region(custom, PmaAttrs(), space, "custom"))
    names = {r.name for r in regions}
    for region in regions:
        if region.alias_of and region.alias_of not in names:
            raise ValueError(f"range {region.name!r} is an alias of {region.alias_of!r}, which is not a memory-map range")
    return regions
