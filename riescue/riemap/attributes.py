# SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC
# SPDX-License-Identifier: Apache-2.0

"""Declarative schema for page-table entry attributes.

The walker attribute model and page defaults consume the same generated level
matrices. Keeping field policy here avoids hundreds of hand-maintained keys.
"""

from typing import Any, Dict, Iterable, List, Optional, Tuple

# Every software-controlled field in an Sv39/Sv48/Sv57 PTE. PPN is address
# geometry, not an attribute; ``secure`` and ``modify_pt`` are generator policy.
# Keep this as the one vocabulary from which parsers, resolvers, builders and the
# walker derive their accepted PTE names.
PTE_BASES = ("v", "r", "w", "x", "u", "g", "a", "d", "rsw", "reserved", "pbmt", "n")
PTE_FIELD_WIDTHS = {"rsw": 2, "reserved": 7, "pbmt": 2}
PTE_LEVELS = range(5)
_VS_G_LEVELS = tuple((vs, g) for vs in PTE_LEVELS for g in PTE_LEVELS)


def _level_values(base: str, leaf_value: int, pointer_value: int = 0) -> dict[str, int]:
    """Return ``base_levelN`` defaults, treating level zero as the default leaf."""
    return {f"{base}_level{level}": leaf_value if level == 0 else pointer_value for level in PTE_LEVELS}


def _gstage_values(base: str, leaf_value: int, pointer_value: int = 0) -> dict[str, int]:
    """Return the VS-level by G-level default matrix for ``base``."""
    return {f"{base}_level{vs}_glevel{g}": leaf_value if g == 0 else pointer_value for vs, g in _VS_G_LEVELS}


def _zero_levels(base: str) -> dict[str, int]:
    return {f"{base}_level{level}": 0 for level in PTE_LEVELS}


def _zero_gstage(base: str) -> dict[str, int]:
    return {f"{base}_level{vs}_glevel{g}": 0 for vs in PTE_LEVELS for g in PTE_LEVELS}


_ROLE_SPECIFIC_KEYS = {"v", "a_level0", "d_level0", "n", "u", "u_level0"}

COMMON_PTE_ATTRS: dict[str, Optional[int]] = {
    key: value
    for key, value in {
        "v": None,
        **_level_values("v", 1, 1),
        **_gstage_values("v", 1, 1),
        "a": None,
        **_zero_levels("a"),
        **_gstage_values("a", 1),
        "d": None,
        **_zero_levels("d"),
        **_gstage_values("d", 1),
        "r": 1,
        **_level_values("r", 1),
        **_gstage_values("r", 1),
        "w": 1,
        **_level_values("w", 1),
        **_gstage_values("w", 1),
        "x": 1,
        **_level_values("x", 1),
        **_gstage_values("x", 1),
        "u": 0,
        **_zero_levels("u"),
        **_gstage_values("u", 1),
        "g": 0,
        **_zero_levels("g"),
        **_zero_gstage("g"),
        "rsw": 0,
        **_zero_levels("rsw"),
        **_zero_gstage("rsw"),
        "reserved": 0,
        **_zero_levels("reserved"),
        **_zero_gstage("reserved"),
        "pbmt": 0,
        **_zero_levels("pbmt"),
        **_zero_gstage("pbmt"),
        "n": 0,
        **_zero_levels("n"),
        **{f"n_level{vs}_glevel{g}": None for vs, g in _VS_G_LEVELS},
        "secure": 0,
    }.items()
    if key not in _ROLE_SPECIFIC_KEYS
}

# The generic PTE model starts with invalid/accessed/dirty level-zero defaults.
_PTATTRS_OVERRIDES: dict[str, Optional[int]] = {
    "v": None,
    "a_level0": 0,
    "d_level0": 0,
    "n": 0,
    "u": 0,
    "u_level0": 0,
}


def pt_attrs_schema() -> dict[str, Optional[int]]:
    """Return an independent valid-attribute schema for ``PTAttrs``."""
    return {**COMMON_PTE_ATTRS, **_PTATTRS_OVERRIDES}


class PteBits:
    """The twelve PTE bases of one PTE position. Values may be ``None`` or a ``Choice``."""

    __slots__ = ("v", "a", "d", "r", "w", "x", "u", "g", "rsw", "reserved", "pbmt", "n")

    def __init__(self, v: Any, a: Any, d: Any, r: Any, w: Any, x: Any, u: Any, g: Any, rsw: Any, reserved: Any, pbmt: Any, n: Any):
        self.v = v
        self.a = a
        self.d = d
        self.r = r
        self.w = w
        self.x = x
        self.u = u
        self.g = g
        self.rsw = rsw
        self.reserved = reserved
        self.pbmt = pbmt
        self.n = n

    def copy(self) -> "PteBits":
        return PteBits(self.v, self.a, self.d, self.r, self.w, self.x, self.u, self.g, self.rsw, self.reserved, self.pbmt, self.n)

    def fields(self) -> Tuple[Any, ...]:
        return (self.v, self.a, self.d, self.r, self.w, self.x, self.u, self.g, self.rsw, self.reserved, self.pbmt, self.n)


# Slot descriptors, for bases named by data.
PTE_GET = {name: PteBits.__dict__[name].__get__ for name in PteBits.__slots__}
PTE_SET = {name: PteBits.__dict__[name].__set__ for name in PteBits.__slots__}


class _SharedPteBits(PteBits):
    """A record shared by every page; never written."""

    __slots__ = ()

    def __setattr__(self, name: str, value: Any) -> None:
        raise AttributeError(f"shared PTE bits are read-only (set {name})")


def _shared(bits: PteBits) -> _SharedPteBits:
    shared = object.__new__(_SharedPteBits)
    for name in PteBits.__slots__:
        PTE_SET[name](shared, PTE_GET[name](bits))
    return shared


# Unwritten g-level records, by g-level: the g-stage leaf (g=0) is a user RWX A/D PTE.
_GLEVEL_DEFAULTS: Tuple[_SharedPteBits, ...] = tuple(_shared(PteBits(1, 1, 1, 1, 1, 1, 1, 0, 0, 0, 0, None) if g == 0 else PteBits(1, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, None)) for g in PTE_LEVELS)
_GLEVEL_COUNT = len(PTE_LEVELS) * len(PTE_LEVELS)

# Shared g-level records by content, so compiled writes allocate nothing per page.
_INTERNED: Dict[Tuple[Any, ...], _SharedPteBits] = {}


def _interned_write(bits: PteBits, set_: Any, value: Any) -> _SharedPteBits:
    """The shared record equal to ``bits`` with one field set to ``value``."""
    new = bits.copy()
    set_(new, value)
    key = tuple((type(field), field) for field in new.fields())
    shared = _INTERNED.get(key)
    if shared is None:
        shared = _INTERNED[key] = _shared(new)
    return shared


# Flat key kinds.
_PAGE, _SECURE, _LEVEL, _GLEVEL = range(4)


# ``key -> (kind, index, base)``; ``index`` is the level, or ``vs * 5 + g`` for a g-level.
def _key_specs() -> Dict[str, Tuple[int, int, str]]:
    specs = {"secure": (_SECURE, 0, "secure")}
    for base in PTE_BASES:
        specs[base] = (_PAGE, 0, base)
        for level in PTE_LEVELS:
            specs[f"{base}_level{level}"] = (_LEVEL, level, base)
        for vs, g in _VS_G_LEVELS:
            specs[f"{base}_level{vs}_glevel{g}"] = (_GLEVEL, vs * len(PTE_LEVELS) + g, base)
    return specs


_KEY_SPECS = _key_specs()

# ``to_dict`` key names, grouped by record.
_PAGE_KEYS = tuple((base, PTE_GET[base]) for base in PTE_BASES)
_LEVEL_KEYS = tuple(tuple((f"{base}_level{level}", PTE_GET[base]) for base in PTE_BASES) for level in PTE_LEVELS)
_GLEVEL_KEYS = tuple(tuple((f"{base}_level{vs}_glevel{g}", PTE_GET[base]) for base in PTE_BASES) for vs, g in _VS_G_LEVELS)


def _new_glevels() -> List[Optional[PteBits]]:
    return [None] * _GLEVEL_COUNT


# A compiled write: ``(kind, index, setter, value, transitions)``. ``transitions`` maps a
# shared g-level record to the shared record this write turns it into.
PageAttrWrite = Tuple[int, int, Any, Any, Optional[Dict[_SharedPteBits, _SharedPteBits]]]


def compile_writes(items: Iterable[Tuple[str, Any]]) -> Tuple[PageAttrWrite, ...]:
    """Pre-parse flat ``(key, value)`` writes for :meth:`PageAttrs.apply`."""
    writes: List[PageAttrWrite] = []
    for key, value in items:
        kind, index, base = _KEY_SPECS[key]
        shareable = kind == _GLEVEL and (value is None or type(value) in (int, bool))
        writes.append((kind, index, PTE_SET.get(base), value, {} if shareable else None))
    return tuple(writes)


class PageAttrs:
    """A walker page's PTE attributes as per-level records.

    ``page`` holds the page-level scalars and ``level[n]`` the ``{base}_level{n}``
    bits. ``{base}_level{vs}_glevel{g}`` records stay shared until an uncompiled write
    copies one; compiled writes of plain ints swap in another shared record. The flat
    view (:meth:`to_dict`, :meth:`get`, item assignment) covers every schema key; keys
    outside the schema live in ``_extra``."""

    __slots__ = ("page", "secure", "level", "_glevel", "_extra")

    def __init__(self, ubit: int):
        self.page = PteBits(1, None, None, 1, 1, 1, ubit, 0, 0, 0, 0, None)
        self.secure: Any = 0
        self.level: Tuple[PteBits, ...] = (
            PteBits(1, 1, 1, 1, 1, 1, ubit, 0, 0, 0, 0, 0),
            PteBits(1, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0),
            PteBits(1, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0),
            PteBits(1, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0),
            PteBits(1, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0),
        )
        self._glevel: Optional[List[Optional[PteBits]]] = None
        self._extra: Optional[Dict[str, Any]] = None

    def glevel(self, vs: int, g: int) -> PteBits:
        """The ``_level{vs}_glevel{g}`` record; a shared record must not be written."""
        glevels = self._glevel
        if glevels is not None:
            bits = glevels[vs * len(PTE_LEVELS) + g]
            if bits is not None:
                return bits
        return _GLEVEL_DEFAULTS[g]

    def _glevel_at(self, index: int) -> PteBits:
        """The g-level record at ``index``, made private to this page."""
        glevels = self._glevel
        if glevels is None:
            glevels = self._glevel = _new_glevels()
        bits = glevels[index]
        if bits is None:
            bits = glevels[index] = _GLEVEL_DEFAULTS[index % len(PTE_LEVELS)].copy()
        elif type(bits) is _SharedPteBits:
            bits = glevels[index] = bits.copy()
        return bits

    def get(self, key: str, default: Any = None) -> Any:
        spec = _KEY_SPECS.get(key)
        if spec is None:
            extra = self._extra
            return default if extra is None else extra.get(key, default)
        kind, index, base = spec
        if kind == _LEVEL:
            return PTE_GET[base](self.level[index])
        if kind == _PAGE:
            return PTE_GET[base](self.page)
        if kind == _GLEVEL:
            return PTE_GET[base](self.glevel(index // len(PTE_LEVELS), index % len(PTE_LEVELS)))
        return self.secure

    def __setitem__(self, key: str, value: Any) -> None:
        spec = _KEY_SPECS.get(key)
        if spec is None:
            if self._extra is None:
                self._extra = {}
            self._extra[key] = value
            return
        kind, index, base = spec
        self.apply(((kind, index, PTE_SET.get(base), value, None),))

    def get_level(self, level: int, base: str, default: Any = None) -> Any:
        """``get(f"{base}_level{level}", default)``."""
        get = PTE_GET.get(base)
        if get is None:
            return self.get(f"{base}_level{level}", default)
        return get(self.level[level])

    def set_level(self, level: int, base: str, value: Any) -> None:
        """``self[f"{base}_level{level}"] = value``."""
        set_ = PTE_SET.get(base)
        if set_ is None:
            self[f"{base}_level{level}"] = value
        else:
            set_(self.level[level], value)

    def apply(self, writes: Iterable[PageAttrWrite]) -> None:
        """Apply :func:`compile_writes` output in order."""
        for kind, index, set_, value, transitions in writes:
            if kind == _GLEVEL:
                if transitions is None:
                    set_(self._glevel_at(index), value)
                    continue
                glevels = self._glevel
                if glevels is None:
                    glevels = self._glevel = _new_glevels()
                bits = glevels[index]
                if bits is None:
                    bits = _GLEVEL_DEFAULTS[index % len(PTE_LEVELS)]
                if type(bits) is _SharedPteBits:
                    shared = transitions.get(bits)
                    if shared is None:
                        shared = transitions[bits] = _interned_write(bits, set_, value)
                    glevels[index] = shared
                else:
                    set_(bits, value)
            elif kind == _LEVEL:
                set_(self.level[index], value)
            elif kind == _PAGE:
                set_(self.page, value)
            else:
                self.secure = value

    def update(self, items: "Dict[str, Any]") -> None:
        for key, value in items.items():
            self[key] = value

    def to_dict(self) -> Dict[str, Any]:
        """The flat ``{key: value}`` view."""
        out: Dict[str, Any] = {key: get(self.page) for key, get in _PAGE_KEYS}
        out["secure"] = self.secure
        for keys, bits in zip(_LEVEL_KEYS, self.level):
            for key, get in keys:
                out[key] = get(bits)
        for index, keys in enumerate(_GLEVEL_KEYS):
            bits = self.glevel(index // len(PTE_LEVELS), index % len(PTE_LEVELS))
            for key, get in keys:
                out[key] = get(bits)
        if self._extra:
            out.update(self._extra)
        return out
