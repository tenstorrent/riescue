# SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC
# SPDX-License-Identifier: Apache-2.0

"""``;#pma_write`` and ``;#pma_clear``: one PMA entry reprogrammed while the test runs.

Both expand to the core's ``write_code`` / ``clear_code``, so they need machine mode.
"""

from __future__ import annotations

import re
from typing import Dict, Tuple

from riescue.dtest_framework.lib.pma.attrs import from_label
from riescue.dtest_framework.lib.pma.entries import PmaEntries, PmaEntry
from riescue.dtest_framework.lib.pma.request import PmaUnsupportedError, choose_label, compile_keys, explain_unsupported

DEFAULT_REGS = ("t0", "t1")

_DIRECTIVE = re.compile(r"^;#(pma_write|pma_clear)\((.*)\)\s*$")
_COMMA = re.compile(r",(?![^\[]*\])")  # not inside regs=[a,b]


def _args(text: str, source: str) -> Dict[str, str]:
    args: Dict[str, str] = {}
    for item in filter(None, (part.strip() for part in _COMMA.split(text))):
        name, eq, value = (piece.strip() for piece in item.partition("="))
        if not eq or not name or not value:
            raise ValueError(f"{source}: expected key=value, got {item!r}")
        if name in args:
            raise ValueError(f"{source}: {name} is given twice")
        args[name] = value
    return args


def _int(args: Dict[str, str], name: str, source: str) -> int:
    try:
        return int(args.pop(name), 0)
    except KeyError:
        raise ValueError(f"{source}: {name}= is required") from None
    except ValueError:
        raise ValueError(f"{source}: {name}= must be an integer") from None


def _regs(args: Dict[str, str], source: str) -> Tuple[str, ...]:
    raw = args.pop("regs", None)
    if raw is None:
        return DEFAULT_REGS
    if not (raw.startswith("[") and raw.endswith("]")):
        raise ValueError(f"{source}: regs= must be a list such as [t0,t1]")
    return tuple(reg.strip() for reg in raw[1:-1].split(",") if reg.strip())


def _entry(args: Dict[str, str], entries: PmaEntries, source: str) -> int:
    index = _int(args, "entry", source)
    if not 0 <= index < entries.count:
        raise ValueError(f"{source}: entry {index} is outside the core's PMA entries [0, {entries.count})")
    return index


def expand(line: str, entries: PmaEntries) -> str:
    """The assembly ``line`` (a ``;#pma_write(...)`` or ``;#pma_clear(...)``) stands for.

    :raises ValueError: a malformed directive, or a core whose entries cannot be written while a test runs
    :raises PmaUnsupportedError: attributes no entry of the core can take
    """
    match = _DIRECTIVE.match(line.strip())
    if match is None:
        raise ValueError(f"malformed directive: {line.strip()}")
    source = f";#{match.group(1)}"
    args = _args(match.group(2), source)
    code = _write(args, entries, source) if match.group(1) == "pma_write" else _clear(args, entries, source)
    if args:
        raise ValueError(f"{source}: unknown option(s) {', '.join(sorted(args))}")
    return code + "\n"


def _write(args: Dict[str, str], entries: PmaEntries, source: str) -> str:
    if entries.write_code is None:
        raise ValueError(f"{source}: this core's PMA entries cannot be written while a test runs (its entries supply no write_code)")
    index = _entry(args, entries, source)
    regs = _regs(args, source)
    symbol = args.pop("addr", "")
    if bool(symbol) == ("pa" in args):
        raise ValueError(f"{source}: give exactly one of addr= (a random_addr name) or pa= (a number)")
    base = 0 if symbol else _int(args, "pa", source)
    size = _int(args, "size", source) if "size" in args else 0x1000
    keys = {name[len("pma_") :]: args.pop(name) for name in [name for name in args if name.startswith("pma_")]}
    cube = compile_keys(keys, entries.space, source)
    label = choose_label(cube, entries.legal_labels(), entries.space)
    if label is None:
        raise PmaUnsupportedError(f"{source}: {explain_unsupported(cube, entries.legal_labels(), entries.space)}")
    return entries.write_code(PmaEntry(index, base, size, from_label(label, entries.space), symbol=symbol), regs)


def _clear(args: Dict[str, str], entries: PmaEntries, source: str) -> str:
    if entries.clear_code is None:
        raise ValueError(f"{source}: this core's PMA entries cannot be cleared while a test runs (its entries supply no clear_code)")
    index = _entry(args, entries, source)
    return entries.clear_code(index, _regs(args, source))
