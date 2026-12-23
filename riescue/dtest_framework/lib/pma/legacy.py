# SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC
# SPDX-License-Identifier: Apache-2.0

"""Older spellings of PMA options, read as the current ones.

Attribute names follow the pmacfg fields (``memory_type``, ``cacheability``, ``amo_type``,
``combining``, ``routing_to``); the core's variant is three switches (``legacy_pma``,
``legacy_pbmt``, ``allow_amos_in_pma_ncio``) in place of a ``--conf`` file.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, Dict, Mapping, Optional, Tuple, TypeVar

from riescue.dtest_framework.lib.pma.attrs import AmoClass, PmaAttrs, PmaKind, RsrvClass
from riescue.dtest_framework.lib.pma.entries import PmaEntries
from riescue.dtest_framework.lib.pma.pte_rules import apply_pte_rules
from riescue.dtest_framework.lib.pma.tt_pmacfg import TtCore

if TYPE_CHECKING:
    from riescue.dtest_framework.config.featmanager import FeatMgr

T = TypeVar("T")

#: ``memory_type`` -> (kind, I/O channel)
MEMORY_TYPE: Dict[str, Tuple[PmaKind, Optional[int]]] = {"memory": (PmaKind.MAIN, None), "io": (PmaKind.IO, None), "ch0": (PmaKind.IO, 0), "ch1": (PmaKind.IO, 1)}
CACHEABILITY = {"cacheable": True, "noncacheable": False}
COMBINING = {"combining": True, "noncombining": False}
#: ``amo_type`` -> pmacfg[6:5]
_AMO_BITS = {"none": 0, "swap": 1, "logical": 2, "arithmetic": 3, "amocasq": 3}


def _text(raw: Any) -> str:
    return str(raw).strip("'\"").lower()


def lookup(table: Mapping[str, T], name: str, raw: Any) -> T:
    try:
        return table[_text(raw)]
    except KeyError:
        raise ValueError(f"{raw!r} is not a value of {name!r}; expected one of {sorted(table)}") from None


def atomics(amo_type: Optional[Any], rsrv: Optional[Any]) -> Tuple[Optional[bool], Optional[bool]]:
    """Whether ``amo_type`` and ``rsrv`` ask for AMOs and for reservations; ``None`` where they do not say.

    Alone, ``amo_type`` names two bits: AMOs (bit 0) and reservations (bit 1). Beside ``rsrv`` it names AMOs only.
    """
    bits = None if amo_type is None else lookup(_AMO_BITS, "amo_type", amo_type)
    amo = None if bits is None else bool(bits & 1)
    if rsrv is not None:
        return amo, _text(rsrv) != "none"
    return amo, None if bits is None else bool(bits & 2)


def translate_keys(keys: Mapping[str, Any]) -> Dict[str, Any]:
    """``keys`` (attribute name without ``pma_`` -> value) with each older spelling replaced by the current one."""
    out: Dict[str, Any] = {}
    io = "memory_type" in keys and lookup(MEMORY_TYPE, "memory_type", keys["memory_type"])[0] is PmaKind.IO
    for name, raw in keys.items():
        if name == "memory_type":
            kind, channel = lookup(MEMORY_TYPE, name, raw)
            out["kind"] = kind.value
            if kind is PmaKind.IO:
                out["channel"] = "none" if channel is None else str(channel)
        elif name == "cacheability":
            out["cacheable"] = str(int(lookup(CACHEABILITY, name, raw)))
        elif name == "combining" and _text(raw) in COMBINING:
            # Main memory has no combining to turn off
            if io or COMBINING[_text(raw)]:
                out["x_combining"] = str(int(COMBINING[_text(raw)]))
        elif name in ("routing_to", "routing"):
            out["x_routing"] = _text(raw)
        elif name != "amo_type":
            out[name] = raw
    if "amo_type" in keys:
        amo, rsrv = atomics(keys["amo_type"], keys.get("rsrv"))
        cacheable_memory = out.get("kind", "main") == "main" and _text(out.get("cacheable", "1")) in ("1", "true")
        if not cacheable_memory and not allow_amos_in_pma_ncio():
            # Atomics the core cannot carry there are dropped, not refused
            amo = rsrv = False
        out["amo"] = "casq" if amo else "none"
        out["rsrv"] = "none" if not rsrv else ("eventual" if cacheable_memory else "non_eventual")
    return out


def tt_core(featmgr: "FeatMgr") -> TtCore:
    return TtCore.LEGACY if featmgr.legacy_pma else TtCore.CURRENT


# -- the resolved core, asked the way the switches were --

_entries: Optional[PmaEntries] = None


def latch(entries: T) -> T:
    "Remember the run's entries for :func:`legacy_pma`, :func:`legacy_pbmt` and :func:`allow_amos_in_pma_ncio`"
    global _entries
    _entries = entries if isinstance(entries, PmaEntries) else None
    return entries


def legacy_pma() -> bool:
    "The core's entries are a legacy Tenstorrent core's"
    return _entries is not None and _entries.platform is TtCore.LEGACY


def legacy_pbmt() -> bool:
    "A PBMT NC leaf removes AMOs from the memory it maps"
    if _entries is None:
        return True
    seen = apply_pte_rules(_entries, PmaAttrs(), {"pbmt": 1})
    return seen is not None and seen.amo is AmoClass.NONE


def allow_amos_in_pma_ncio() -> bool:
    "An entry over non-cacheable memory may carry AMOs"
    return _entries is not None and _entries.legal(PmaAttrs(cacheable=False, amo=AmoClass.CASQ, rsrv=RsrvClass.NONE))
