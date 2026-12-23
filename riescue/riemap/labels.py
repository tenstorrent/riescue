# SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC
# SPDX-License-Identifier: Apache-2.0

"""Structured attribute labels and the requirements placed on them.

A :class:`LabelSpace` is a tuple of finite fields. A *label* picks one value per field
and a *cube* allows a set of values per field, so whether a label satisfies a cube is a
per-field bit test: no callback
ever decides them. A cube with an empty field is unsatisfiable, and the empty field is
the reason.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Dict, Hashable, Iterable, Mapping, Tuple


def _show(value: Hashable) -> str:
    return value.name.lower() if isinstance(value, Enum) else str(value).lower()


#: One value index per field of a :class:`LabelSpace`.
Label = Tuple[int, ...]

#: One allowed-value bitmask per field of a :class:`LabelSpace`; all ones is "don't care".
Cube = Tuple[int, ...]


@dataclass(frozen=True)
class AttrField:
    """A named attribute with a finite value set.

    ``ordered`` means ``values`` is listed weakest first, which is what gives
    :meth:`LabelSpace.at_least` and :meth:`LabelSpace.at_most` a meaning.
    """

    name: str
    values: Tuple[Hashable, ...]
    ordered: bool = False

    def __post_init__(self) -> None:
        if not self.values:
            raise ValueError(f"attribute {self.name!r} has no values")
        if len(set(self.values)) != len(self.values):
            raise ValueError(f"attribute {self.name!r} repeats a value: {self.values!r}")

    @property
    def full(self) -> int:
        return (1 << len(self.values)) - 1

    def index(self, value: Hashable) -> int:
        try:
            return self.values.index(value)
        except ValueError:
            raise ValueError(f"{value!r} is not a value of attribute {self.name!r}; expected one of {self.values!r}") from None


@dataclass(frozen=True)
class LabelSpace:
    """The fields a domain's labels are made of."""

    fields: Tuple[AttrField, ...]
    _index: Dict[str, int] = field(init=False, repr=False, compare=False)

    def __post_init__(self) -> None:
        index = {f.name: i for i, f in enumerate(self.fields)}
        if len(index) != len(self.fields):
            raise ValueError(f"label space repeats a field name: {[f.name for f in self.fields]}")
        object.__setattr__(self, "_index", index)

    def attr(self, name: str) -> AttrField:
        try:
            return self.fields[self._index[name]]
        except KeyError:
            raise ValueError(f"unknown attribute {name!r}; expected one of {[f.name for f in self.fields]}") from None

    def extended(self, extra: Iterable[AttrField]) -> "LabelSpace":
        return LabelSpace(self.fields + tuple(extra))

    # -- labels --

    def label(self, values: Mapping[str, Hashable]) -> Label:
        """The label holding ``values``, which must name every field."""
        missing = [f.name for f in self.fields if f.name not in values]
        if missing:
            raise ValueError(f"label is missing attributes {missing}")
        for name in values:
            self.attr(name)
        return tuple(f.index(values[f.name]) for f in self.fields)

    def values(self, label: Label) -> Dict[str, Hashable]:
        return {f.name: f.values[i] for f, i in zip(self.fields, label)}

    def replace(self, label: Label, values: Mapping[str, Hashable]) -> Label:
        out = list(label)
        for name, value in values.items():
            out[self._index_of(name)] = self.attr(name).index(value)
        return tuple(out)

    # -- cubes --

    def universe(self) -> Cube:
        return tuple(f.full for f in self.fields)

    def cube(self, allowed: Mapping[str, Iterable[Hashable]]) -> Cube:
        """The cube allowing the listed values in each named field and anything elsewhere."""
        out = list(self.universe())
        for name, values in allowed.items():
            f = self.attr(name)
            mask = 0
            for value in values:
                mask |= 1 << f.index(value)
            out[self._index_of(name)] = mask
        return tuple(out)

    def at_least(self, name: str, value: Hashable) -> Tuple[Hashable, ...]:
        """``value`` and every stronger value of an ordered field."""
        f = self._ordered(name)
        return f.values[f.index(value) :]

    def at_most(self, name: str, value: Hashable) -> Tuple[Hashable, ...]:
        """``value`` and every weaker value of an ordered field."""
        f = self._ordered(name)
        return f.values[: f.index(value) + 1]

    def satisfies(self, label: Label, cube: Cube) -> bool:
        return all((mask >> i) & 1 for i, mask in zip(label, cube))

    def empty_fields(self, cube: Cube) -> Tuple[str, ...]:
        """The fields a cube leaves no value for; non-empty means unsatisfiable."""
        return tuple(f.name for f, mask in zip(self.fields, cube) if not mask)

    def constrained(self, cube: Cube) -> Tuple[str, ...]:
        return tuple(f.name for f, mask in zip(self.fields, cube) if mask != f.full)

    def describe(self, cube: Cube) -> str:
        """The constrained fields of a cube, for messages."""
        parts = []
        for f, mask in zip(self.fields, cube):
            if mask == f.full:
                continue
            allowed = [_show(v) for i, v in enumerate(f.values) if (mask >> i) & 1]
            parts.append(f"{f.name}=" + ("|".join(allowed) if allowed else "<nothing>"))
        return ", ".join(parts) if parts else "any"

    # -- helpers --

    def _index_of(self, name: str) -> int:
        self.attr(name)
        return self._index[name]

    def _ordered(self, name: str) -> AttrField:
        f = self.attr(name)
        if not f.ordered:
            raise ValueError(f"attribute {name!r} is not ordered, so it has no at-least or at-most")
        return f
