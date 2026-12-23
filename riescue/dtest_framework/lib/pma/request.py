# SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC
# SPDX-License-Identifier: Apache-2.0

"""What a test asks of the memory under a page: ``pma_*`` keys compiled to a cube.

``pma_<attr>=v`` asks for exactly ``v`` (``a|b`` for either), ``pma_min_<attr>=v`` for
``v`` or stronger and ``pma_max_<attr>=v`` for ``v`` or weaker. A core's own attribute
is spelled ``x_<name>``. A request that does not name ``kind`` is for main memory.
"""

from __future__ import annotations

import re
from enum import Enum
from typing import Any, List, Mapping, Optional, Sequence, Tuple

from riescue.dtest_framework.lib.pma.attrs import PMA_SPACE, PmaAttrs, PmaKind, from_label, to_label
from riescue.dtest_framework.lib.pma.fixed_map import kind_default, parse_value
from riescue.riemap.labels import Cube, Label, LabelSpace

_KEY = re.compile(r"^(min_|max_)?(x_)?(\w+)$")
_STANDARD = {f.name for f in PMA_SPACE.fields}


class PmaUnsupportedError(ValueError):
    """No region of this platform can have the requested attributes."""


def compile_keys(keys: Mapping[str, Any], space: LabelSpace, context: str = "") -> Cube:
    """The cube of ``keys``: the part of each ``pma_*`` key after ``pma_`` mapped to its value text."""
    where = f"{context}: " if context else ""
    allowed = {}
    for key, raw in keys.items():
        match = _KEY.match(key)
        assert match is not None
        bound, custom, name = match.groups()
        if custom and name in _STANDARD:
            raise ValueError(f"{where}pma_{key}: {name!r} is a standard attribute; write pma_{bound or ''}{name}")
        if not custom and name not in _STANDARD:
            declared = [f.name for f in space.fields if f.name not in _STANDARD]
            hint = f"; this platform's own attributes are pma_x_<name> with <name> one of {declared}" if declared else ""
            raise ValueError(f"{where}unknown option pma_{key}; expected an attribute from {sorted(_STANDARD)}{hint}")
        try:
            field = space.attr(name)
            values = [parse_value(field, text) for text in str(raw).split("|")]
            if bound:
                if len(values) != 1:
                    raise ValueError(f"pma_{key} takes one value, got {raw!r}")
                values = list(space.at_least(name, values[0]) if bound == "min_" else space.at_most(name, values[0]))
        except ValueError as e:
            raise ValueError(f"{where}pma_{key}={raw}: {e}") from None
        previous = allowed.get(name)
        allowed[name] = values if previous is None else [v for v in values if v in previous]
    allowed.setdefault("kind", [PmaKind.MAIN])
    return space.cube(allowed)


def by_preference(legal: Sequence[Label], space: LabelSpace) -> Tuple[Label, ...]:
    """``legal`` ordered so the first label satisfying a cube departs least from the default for its kind."""

    def distance(label: Label) -> int:
        attrs = from_label(label, space)
        default = to_label(kind_default(attrs.kind), space, dict(attrs.custom))
        return sum(1 for a, b in zip(label, default) if a != b)

    return tuple(sorted(legal, key=distance))


def choose_label(cube: Cube, legal: Sequence[Label], space: LabelSpace) -> Optional[Label]:
    """The legal label satisfying ``cube`` that departs least from the default for its kind."""
    return next((label for label in by_preference(legal, space) if space.satisfies(label, cube)), None)


def configured_attrs(attributes: Mapping[str, Any], legal: Sequence[Label], space: LabelSpace, source: str) -> PmaAttrs:
    """The attributes a region the cpuconfig declares is programmed with: the legal set closest to the default that has what it names."""
    # The cpuconfig names a core's own attribute bare; a request spells it x_<name>
    own = {f.name for f in space.fields} - _STANDARD
    cube = compile_keys({(f"x_{name}" if name in own else name): value for name, value in attributes.items()}, space, source)
    label = choose_label(cube, legal, space)
    if label is None:
        raise PmaUnsupportedError(f"{source}: {explain_unsupported(cube, legal, space)}")
    return from_label(label, space)


def explain_unsupported(cube: Cube, legal: Sequence[Label], space: LabelSpace) -> str:
    """Why no legal label satisfies ``cube``: the attributes whose requested values no entry can take."""
    empty = space.empty_fields(cube)
    if empty:
        return f"the request contradicts itself on {', '.join(empty)}"
    blocked: List[str] = []
    for name in space.constrained(cube):
        index = [f.name for f in space.fields].index(name)
        if not any((cube[index] >> label[index]) & 1 for label in legal):
            blocked.append(name)
    if blocked:
        return f"no programmable entry can take the requested {', '.join(blocked)}"
    return "no programmable entry can take this combination of attributes"


def _show(name: str, value: Any) -> str:
    return f"{name}={value.name if isinstance(value, Enum) else value}".lower()


def describe(attrs: PmaAttrs, space: LabelSpace) -> str:
    "The attributes that differ from the default for their kind"
    label = to_label(attrs, space, dict(attrs.custom))
    default = to_label(kind_default(attrs.kind), space)
    values, defaults = space.values(label), space.values(default)
    parts = [f"kind={attrs.kind.value}"] + [_show(name, v) for name, v in values.items() if name != "kind" and v != defaults[name]]
    return ", ".join(parts)
