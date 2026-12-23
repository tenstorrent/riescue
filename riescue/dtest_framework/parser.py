# SPDX-FileCopyrightText: © 2025 Tenstorrent AI ULC
# SPDX-License-Identifier: Apache-2.0

import functools
import re
import logging
from typing import Any, Dict, Iterator, Optional, Set, TYPE_CHECKING, Tuple, Union
from dataclasses import dataclass, field, fields
from pathlib import Path

import riescue.lib.common as common
import riescue.lib.enums as RV
from riescue.dtest_framework.lib.pma import PmaInfo
from riescue.dtest_framework.lib.pma.legacy import translate_keys
from riescue.dtest_framework.lib.pmp import PmpInfo
from riescue.dtest_framework.lib.sdtrig import TriggerType, TriggerAction, TriggerMatch, legal_slots_for, slot_supports

if TYPE_CHECKING:
    from riescue.dtest_framework.pool import Pool
    from riescue.riemap.request import AttrDomain, Need

log = logging.getLogger(__name__)

#: ``;#parse_off`` / ``;#parse_on`` bracket a span RiescueD must not interpret. Matched as whole
#: lines so a span can be skipped with one C-level list search instead of a per-line test.
_PARSE_OFF = ";#parse_off\n"
_PARSE_ON = ";#parse_on\n"

# ;#random_addr() arguments that stay string literals (not int(..., 0) parsed).
_RANDOM_ADDR_STRING_KEYS = re.compile(r"name|type|custom_region|derive_from|gstage")
#: ;#random_addr() ``pma_*`` keys that are not attribute requests.
_RND_ADDR_PMA_OPTIONS = ("pma_size", "pma_masked")
#: ;#random_addr(type=...) values.
_RANDOM_ADDR_TYPES = ("linear", "physical", "guest_physical")

# ;#page_mapping() ``pma_<attr><sel>``: the PMA of the page-table frames holding this mapping's
# PTEs. ``<attr>`` is an attribute request as on ;#random_addr (``amo``, ``min_amo``, ``x_<name>``, ...).
#: Symbolic ``<sel>`` frame selectors, as the PTE bit options name them; plain (no suffix) is ``leaf``.
PTE_SELECTORS = ("leaf", "nonleaf", "nonleaf_gleaf", "nonleaf_gnonleaf", "leaf_gleaf", "leaf_gnonleaf")
# ``<sel>``: a symbolic suffix, or ``[_level<N>][_glevel<G>]`` naming one concrete frame.
_PTE_SEL = r"(?:_(" + "|".join(PTE_SELECTORS[1:]) + r")|(?:_level(\d))?(?:_glevel(\d))?)$"
PAGE_PMA_KEY = re.compile(r"^pma_(\w+?)" + _PTE_SEL)
# ;#page_mapping() ``pmp_<perm><sel>``: the PMP entry over those frames.
PAGE_PMP_KEY = re.compile(r"^pmp_(read|write|execute)" + _PTE_SEL)
# A ``pma_*`` / ``pmp_*`` page_mapping option: ``(name, value)``.
_PAGE_PT_OPTION = re.compile(r"(?<![\w])(pm[ap]_\w+)\s*=\s*([^,)\s]+)")
# Sv57 / Sv57x4 have five levels, the most any paging mode has.
_PTE_MAX_LEVELS = 5
#: ;#random_addr() ``pmp_*`` keys, all PmpInfo fields.
_RND_ADDR_PMP_KEYS = ("pmp_read", "pmp_write", "pmp_execute", "pmp_size")

#: A page-table frame selector: a PTE_SELECTORS name or a concrete ``(level, glevel)`` frame.
PteKey = Union[str, Tuple[Optional[int], Optional[int]]]


def pte_key_name(key: PteKey) -> str:
    """The name of a ``pma_*`` / ``pmp_*`` selector: its symbolic name, or ``level<N>[_glevel<G>]``."""
    if isinstance(key, str):
        return key
    level, glevel = key
    return "_".join(([] if level is None else [f"level{level}"]) + ([] if glevel is None else [f"glevel{glevel}"]))


def pte_option_suffix(key: PteKey) -> str:
    """The option suffix selecting ``key`` (empty for plain ``leaf``)."""
    return "" if key == "leaf" else "_" + pte_key_name(key)


def _pte_key(lin_name: str, var: str, selector: Optional[str], level: Optional[str], glevel: Optional[str]) -> PteKey:
    """The selector of a ``pma_*`` / ``pmp_*`` option; a concrete frame is range-checked."""
    if selector is not None:
        return selector
    if level is None and glevel is None:
        return "leaf"
    key = (None if level is None else int(level), None if glevel is None else int(glevel))
    if any(n is not None and n >= _PTE_MAX_LEVELS for n in key):
        raise ValueError(f"page_mapping {lin_name or '?'}: {var!r} names a page-table level no paging mode has (levels are 0..{_PTE_MAX_LEVELS - 1})")
    return key


class Parser:
    """
    Parser module parses the .S file for the custom RiESCUE syntaxes and stores
    information into thier relative class instances.

    Currently, we allow these syntaxes:
    - ;#test.
                {name, author, priv, env, secure_mode, arch, category, class, features,
                tags, projects, paging
                }
    - ;#random()
    - ;#random_addr()
    - ;#page_mapping()
    - ;#page_map()
    - ;#test.<headers>

    FIXME: If required parameters are missing from the header, the parser will continue. There should be a validate method and/or better type checking to error handle missing parameters.
    e.g.
    """

    def __init__(self, filename: Path, pool: "Pool"):
        self.filename = filename
        self.reserve_memory = dict()
        self.random_data = dict()
        self.random_addrs = dict()
        self.test_header = ParsedTestHeader()
        self.discrete_tests = dict()
        self.parsed_trigger_id = 1
        self.parsed_csr_id = 1  # Monotonic id for ;#csr_rw ParsedCsrAccess labels/csr_id

        self.pool = pool

        # State for collecting a ;#debug_block() body (lines up to the next directive or .section)
        self._collecting_debug_block: Optional[ParsedDebugBlock] = None

    #: A paren-form directive: the name is glued to its opening paren, e.g. ";#random_addr(". Prose directives like
    #: ";#test.summary ... (see below" never match, so their unbalanced parens are left alone.
    _PAREN_DIRECTIVE = re.compile(r"^;#\w+\(")

    def _parse_on_index(self, contents: list[str], start: int) -> int:
        """Index of the ``;#parse_on`` closing the ``;#parse_off`` before ``start``."""
        try:
            return contents.index(_PARSE_ON, start)
        except ValueError:
            raise ValueError(f"{self.filename}: ;#parse_off has no matching ;#parse_on") from None

    def _active_parse_lines(self, contents: list[str]) -> Iterator[str]:
        """Yield parse-enabled lines, jumping over ``;#parse_off`` spans."""
        index = 0
        while index < len(contents):
            line = contents[index]
            if line == _PARSE_OFF:
                index = self._parse_on_index(contents, index + 1) + 1
                continue
            if line == _PARSE_ON:
                raise ValueError(f"{self.filename}, line {index + 1}: ;#parse_on without ;#parse_off")
            yield line
            index += 1

    def _join_wrapped_directives(self, contents: list[str]) -> list[str]:
        """
        Fold a paren-form directive that wraps across lines back into one logical line.

        Every ``parse_*`` matches its directive with a single-line regex that needs the closing paren, so a
        wrapped ``;#random_addr(name=x,\n  pma_read=1)`` used to match nothing and be dropped without a
        word. Continuation lines are joined with a space (the arg parsers all strip), and the consumed lines
        are replaced by blanks so line numbering downstream is unchanged.

        A directive that never balances is left exactly as it was and warned about, rather than swallowing
        the rest of the file.
        """
        joined: list[str] = []
        index = 0
        while index < len(contents):
            line = contents[index]
            if line == _PARSE_OFF:
                parse_on = self._parse_on_index(contents, index + 1)
                joined.extend(contents[index : parse_on + 1])
                index = parse_on + 1
                continue
            # Ordinary assembly (the bulk of large tests) cannot start a paren-form directive.
            if not line.startswith(";#"):
                joined.append(line)
                index += 1
                continue
            depth = line.count("(") - line.count(")")
            if not (self._PAREN_DIRECTIVE.match(line) and depth > 0):
                joined.append(line)
                index += 1
                continue

            parts = [line.rstrip("\n").rstrip()]
            scan = index + 1
            while scan < len(contents) and depth > 0:
                nxt = contents[scan]
                # A new directive or a section marker means the open one was never closed; stop before consuming it
                if self._PAREN_DIRECTIVE.match(nxt) or nxt.strip().startswith(".section"):
                    break
                stripped = nxt.strip()
                scan += 1
                if stripped.startswith("#"):
                    continue  # a comment line inside the wrap would otherwise be folded into the argument string
                parts.append(stripped)
                depth += nxt.count("(") - nxt.count(")")

            if depth != 0:
                log.warning(f"Unterminated directive in {self.filename}, line {index + 1}: {line.strip()!r} -- missing ')', left unparsed")
                joined.append(line)
                index += 1
                continue

            joined.append(" ".join(part for part in parts if part) + "\n")
            joined.extend("\n" for _ in range(scan - index - 1))  # keep the total line count stable
            index = scan
        return joined

    def parse(self):
        with open(self.filename, "r") as file:
            contents = file.readlines()
        # Every line ends in a newline, including a last line the file left without one.
        if contents and not contents[-1].endswith("\n"):
            contents[-1] += "\n"
        contents = self._join_wrapped_directives(contents)

        for line in self._active_parse_lines(contents):
            # Inside a ;#debug_block() body: lines up to the next directive or .section belong to the block,
            # except the directives that expand inside the ROM (;#dret, ;#test_passed, ;#test_failed)
            if self._collecting_debug_block is not None:
                stripped = line.strip()
                if stripped.startswith(".section") or self.DEBUG_BLOCK_START_RE.match(stripped):
                    self._finish_debug_block()
                elif stripped.startswith(";#") and not self.DEBUG_BLOCK_BODY_DIRECTIVE_RE.match(stripped):
                    raise ValueError(f"{stripped.split('(')[0]} is not allowed inside ;#debug_block(name={self._collecting_debug_block.name}); close the block with a .section line first")
                else:
                    self._collecting_debug_block.body_lines.append(line.rstrip("\n"))
                    continue  # do not process this line as a directive

            if self.DEBUG_BLOCK_START_RE.match(line.strip()):
                self._parse_debug_block_start(line)
                continue

            # Skip ordinary assembly. Directives are ``;#...`` (optionally indented);
            # ``.section`` markers are the only other lines parse() consumes.
            if not self._line_may_need_parse(line):
                continue

            # Match the ;#random(), ;#random_addr(), ;#page_mapping() and ;#page_map() syntax
            # ;#random(name=lin1, data_type=32bits, and_mask=0xfffff000, or_mask=0x00000001)
            # ;#random_addr(name=lin1, type=linear32, size=0x1000, and_mask=0xfffff000)
            # ;#page_mapping(lin_name=lin1, phys_name=phys1, v=1, r=1, w=1)
            # ;#page_map(name=map1, mode=sv57)
            # ;#page_map(name=g1, stage=g, mode=sv48x4) / ;#page_map(name=vs1, gstage=g1)
            if line.startswith(";#reserve_memory("):
                self.parse_reserve_memory(line)

            if line.startswith(";#random_data("):
                self.parse_random_data(line)

            if line.startswith(";#random_addr("):
                self.parse_random_addr(line)

            if line.startswith(";#page_mapping("):
                self.parse_page_mappings(line)

            if line.startswith(";#page_map("):
                self.parse_page_maps(line)

            if line.startswith(";#test."):
                self.parse_test_header(line)

            if line.startswith(";#discrete_test"):
                self.parse_discrete_test(line)

            if line.startswith(";#init_memory"):
                self.parse_init_mem(line, zero=line.startswith(";#init_memory.zero"))

            if line.startswith(";#vectored_interrupt"):
                self.parse_vectored_interrupt(line)

            if line.startswith(";#custom_handler"):
                self.parse_custom_handler(line)

            if line.startswith(";#vector_delegation"):
                self.parse_vector_delegation(line)

            if line.startswith(";#enable_ext_intr_id"):
                self.parse_enable_ext_intr_id(line)

            if line.startswith(";#set_aplic_attr"):
                self.parse_set_aplic_attr(line)

            if line.strip().startswith(";#trigger_config("):
                self.parse_trigger_config(line.strip())
            if line.strip().startswith(";#trigger_disable("):
                self.parse_trigger_disable(line.strip())
            if line.strip().startswith(";#trigger_enable("):
                self.parse_trigger_enable(line.strip())
            if line.strip().startswith(";#rand_mem_breakpoint_pool("):
                self.parse_rand_mem_breakpoint_pool(line.strip())
            if line.strip().startswith(";#rand_code_breakpoint_pool("):
                self.parse_rand_code_breakpoint_pool(line.strip())
            if line.strip().startswith(";#set_trigger_expect_all_fired"):
                self.pool.set_rand_breakpoint_expect_all_fired()


            # Only consider strip after all non-riscv directives are removed
            line = line.strip()

            if line.startswith(".section"):
                self.parse_sections(line)
            if line.startswith(";#csr_rw"):
                self.parse_csr_rw(line)

        # End of file: flush an open ;#debug_block() body
        if self._collecting_debug_block is not None:
            self._finish_debug_block()

    @staticmethod
    def _line_may_need_parse(line: str) -> bool:
        """True if ``line`` might be a ``;#`` directive or a ``.section`` marker."""
        if line.startswith(";#"):
            return True
        j = 0
        n = len(line)
        while j < n and line[j] in " \t":
            j += 1
        return j < n and (line.startswith(";#", j) or line.startswith(".section", j))

    # ;#debug_block(name=NAME)
    DEBUG_BLOCK_START_RE = re.compile(r"^;#debug_block\s*(?:\((?P<args>.*)\))?\s*$")
    # Directives that stay inside a block body and expand in the debug ROM
    DEBUG_BLOCK_BODY_DIRECTIVE_RE = re.compile(r"^;#(dret|test_passed|test_failed|debug_arm|debug_disarm|debug_skip_dpc)\b")
    DEBUG_BLOCK_ARGS = ("name", "expect_cause", "expect_prv", "expect_dpc", "expect_trigger")

    def _parse_debug_block_start(self, line: str) -> None:
        """
        Parse ``;#debug_block(name=NAME, expect_cause=CAUSE, expect_prv=MODE, expect_dpc=LABEL, expect_trigger=N)``
        and start collecting the block body, which ends at the next ``.section`` line, the next block or
        the end of the file. ``name`` labels the block (``debug_block_<n>`` when omitted). The
        ``expect_*`` arguments are checked on entry and fail the test on a mismatch: ``expect_cause``
        is ``dcsr.cause`` (``ebreak``/1, ``trigger``/2, ``haltreq``/3, ``step``/4, ``resethaltreq``/5),
        ``expect_prv`` the mode debug mode was entered from (``m``, ``s``, ``u``, ``vs``, ``vu``),
        ``expect_dpc`` a label or expression ``dpc`` must equal and ``expect_trigger`` the trigger slot
        whose hit bit must be set.
        """
        match = self.DEBUG_BLOCK_START_RE.match(line.strip())
        if match is None:
            raise ValueError(f"malformed debug block directive: {line.strip()}")
        args = self._parse_directive_args(match.group("args") or "")
        unknown = set(args) - set(self.DEBUG_BLOCK_ARGS)
        if unknown:
            raise ValueError(f";#debug_block() does not take {sorted(unknown)}; allowed: {', '.join(self.DEBUG_BLOCK_ARGS)}")
        name = args.get("name") or f"debug_block_{len(self.pool.get_parsed_debug_blocks())}"
        if not re.match(r"^[A-Za-z_][A-Za-z0-9_]*$", name):
            raise ValueError(f";#debug_block() name must be a valid label, got {name!r}")
        expect_cause: Optional[int] = None
        if "expect_cause" in args:
            raw = str(args["expect_cause"]).strip().lower()
            expect_cause = DEBUG_CAUSE_NAMES.get(raw)
            if expect_cause is None:
                try:
                    expect_cause = int(raw, 0)
                except ValueError:
                    raise ValueError(f";#debug_block(expect_cause={raw}) is neither a dcsr.cause number nor one of {sorted(DEBUG_CAUSE_NAMES)}")
                if expect_cause not in DEBUG_CAUSE_NAMES.values():
                    raise ValueError(f";#debug_block(expect_cause={raw}) is not a dcsr.cause a debug-mode entry reports; use one of {DEBUG_CAUSE_NAMES}")
        expect_prv: Optional[int] = None
        if "expect_prv" in args:
            raw = str(args["expect_prv"]).strip().lower()
            if raw not in DEBUG_PRV_NAMES:
                raise ValueError(f";#debug_block(expect_prv={raw}) is not one of {sorted(DEBUG_PRV_NAMES)}")
            expect_prv = DEBUG_PRV_NAMES[raw]
        expect_dpc: Optional[str] = None
        if "expect_dpc" in args:
            expect_dpc = str(args["expect_dpc"]).strip()
            if not expect_dpc:
                raise ValueError(";#debug_block(expect_dpc=) needs a label or an address expression")
        expect_trigger: Optional[int] = None
        if "expect_trigger" in args:
            try:
                expect_trigger = int(str(args["expect_trigger"]).strip(), 0)
            except ValueError:
                raise ValueError(f";#debug_block(expect_trigger={args['expect_trigger']}) is not a trigger slot number")
            if expect_trigger < 0:
                raise ValueError(f";#debug_block(expect_trigger={expect_trigger}) is not a trigger slot number")
        self._collecting_debug_block = ParsedDebugBlock(name=name, body_lines=[], expect_cause=expect_cause, expect_prv=expect_prv, expect_dpc=expect_dpc, expect_trigger=expect_trigger)

    def _finish_debug_block(self) -> None:
        assert self._collecting_debug_block is not None
        self.pool.add_parsed_debug_block(self._collecting_debug_block)
        self._collecting_debug_block = None

    def parse_reserve_memory(self, line):
        pattern = r"^;#(reserve_memory)\((.+)\)"
        match = re.match(pattern, line)
        if match:
            res_mem = ParsedReserveMemory()
            args = match.group(2).replace(" ", "")
            args = args.split(",")
            for arg in args:
                var = arg.split("=")[0]
                val = arg.split("=")[1]
                if re.match(r"(size)", var):
                    val = int(val, 0)
                res_mem.__setattr__(var, val)
            res_mem.name = f"__res_mem_{(res_mem.addr_type)}{res_mem.start_addr}"
            self.reserve_memory[res_mem.name] = [res_mem]
            self.pool.add_parsed_res_mem(res_mem)

    def parse_random_data(self, line):
        pattern = r"^;#(random_data)\((.+)\)"
        match = re.match(pattern, line)
        if match:
            rnd_inst = ParsedRandomData()
            args = match.group(2).replace(" ", "")
            args = args.split(",")
            for arg in args:
                var = arg.split("=")[0]
                val = arg.split("=")[1]
                if not (re.match(r"(name|type)", var)):
                    val = int(val, 0)
                rnd_inst.__setattr__(var, val)
            self.random_data[rnd_inst.name] = [rnd_inst]
            self.pool.add_parsed_data(rnd_inst)

    def parse_random_addr(self, line):
        pattern = r"^;#(random_addr)\((.+)\)"
        match = re.match(pattern, line)
        if match:
            rnd_inst = ParsedRandomAddress()
            pmp_args: Dict[str, Any] = {}
            args = match.group(2).replace(" ", "")
            args = args.split(",")
            for arg in args:
                var = arg.split("=")[0]
                val = arg.split("=")[1]
                if var in _derived_random_addr_fields():
                    raise ValueError(f"random_addr {rnd_inst.name or '?'}: unknown option {var!r}")
                if var.startswith("pma_") and var not in _RND_ADDR_PMA_OPTIONS:
                    rnd_inst.in_pma = True
                    rnd_inst.pma_keys[var[len("pma_") :]] = val
                    continue
                if not _RANDOM_ADDR_STRING_KEYS.match(var):
                    val = int(val, 0)
                if var.startswith("pmp_"):
                    if var not in _RND_ADDR_PMP_KEYS:
                        raise ValueError(f"random_addr {rnd_inst.name or '?'}: unknown option {var!r}; expected one of {', '.join(_RND_ADDR_PMP_KEYS)}")
                    pmp_args[var] = val
                    continue
                if var in _RND_ADDR_PMA_OPTIONS and val:
                    rnd_inst.in_pma = True
                if re.match(r"(type)", var):
                    # linear|physical|guest_physical, optionally suffixed with a draw width (physical48)
                    type_match = re.fullmatch(r"([a-z_]+?)(\d*)", str(val))
                    if type_match is None or type_match.group(1) not in _RANDOM_ADDR_TYPES:
                        raise ValueError(f"random_addr type={val} must be one of {', '.join(_RANDOM_ADDR_TYPES)}: {line.strip()}")
                    if type_match.group(2):
                        rnd_inst.__setattr__("addr_bits", int(type_match.group(2)))
                    val = type_match.group(1)
                rnd_inst.__setattr__(var, val)
            rnd_inst.in_pmp = int(bool(pmp_args))
            rnd_inst.pma_keys = translate_keys(rnd_inst.pma_keys)
            for kind, present in (("pma", rnd_inst.in_pma), ("pmp", rnd_inst.in_pmp)):
                if present and rnd_inst.type != "physical":
                    raise ValueError(f"random_addr {rnd_inst.name}: {kind}_* keys need type=physical, got type={rnd_inst.type}")
            if rnd_inst.pma_size:
                rnd_inst.exact_pma_size = rnd_inst.pma_size
                if rnd_inst.exact_pma_size < 0x1000:
                    raise ValueError(f"random_addr {rnd_inst.name}: pma_size=0x{rnd_inst.exact_pma_size:x} is below the 4 KiB PMA minimum")
            if rnd_inst.in_pmp and pmp_args.get("pmp_size"):
                rnd_inst.exact_pmp_size = pmp_args["pmp_size"]
            for key, exact in (("pma_size", rnd_inst.exact_pma_size), ("pmp_size", rnd_inst.exact_pmp_size)):
                if exact is not None and rnd_inst.size > exact:
                    raise ValueError(f"random_addr {rnd_inst.name}: size=0x{rnd_inst.size:x} does not fit in {key}=0x{exact:x}")
            if rnd_inst.in_pmp:
                try:
                    rnd_inst.pmp_info = PmpInfo(**pmp_args)
                except ValueError as e:
                    raise ValueError(f"random_addr {rnd_inst.name}: {e}") from e
            self.random_addrs[rnd_inst.name] = [rnd_inst]
            log.debug(f"Adding random_addr: {rnd_inst.name} to pool")
            self.pool.add_parsed_addr(rnd_inst)

    def parse_page_mappings(self, line):
        pattern = r"^;#(page_mapping)\((.+)\)"
        pagemap_str = ""
        pagesize_str = ""
        gstage_vs_leaf_pagesize_str = ""
        gstage_vs_nonleaf_pagesize_str = ""
        # Also add gstage_vs attributes for v, r, w, x, u, g, a, d, pbmt, n, rsw, reserved
        v_nonleaf_str = ""
        v_leaf_gleaf_str = ""
        v_leaf_gnonleaf_str = ""
        v_nonleaf_gleaf_str = ""
        v_nonleaf_gnonleaf_str = ""
        a_nonleaf_str = ""
        a_leaf_gleaf_str = ""
        a_leaf_gnonleaf_str = ""
        a_nonleaf_gleaf_str = ""
        a_nonleaf_gnonleaf_str = ""
        d_nonleaf_str = ""
        d_leaf_gleaf_str = ""
        d_leaf_gnonleaf_str = ""
        d_nonleaf_gleaf_str = ""
        d_nonleaf_gnonleaf_str = ""
        g_nonleaf_str = ""
        g_nonleaf_str = ""
        g_leaf_gleaf_str = ""
        g_leaf_gnonleaf_str = ""
        g_nonleaf_gleaf_str = ""
        g_nonleaf_gnonleaf_str = ""
        u_nonleaf_str = ""
        u_leaf_gleaf_str = ""
        u_leaf_gnonleaf_str = ""
        u_nonleaf_gleaf_str = ""
        u_nonleaf_gnonleaf_str = ""
        r_nonleaf_str = ""
        r_leaf_gleaf_str = ""
        r_leaf_gnonleaf_str = ""
        r_nonleaf_gleaf_str = ""
        r_nonleaf_gnonleaf_str = ""
        w_nonleaf_str = ""
        w_leaf_gleaf_str = ""
        w_leaf_gnonleaf_str = ""
        w_nonleaf_gleaf_str = ""
        w_nonleaf_gnonleaf_str = ""
        x_nonleaf_str = ""
        x_leaf_gleaf_str = ""
        x_leaf_gnonleaf_str = ""
        x_nonleaf_gleaf_str = ""
        x_nonleaf_gnonleaf_str = ""
        pbmt_nonleaf_str = ""
        pbmt_nonleaf_gleaf_str = ""
        pbmt_nonleaf_gnonleaf_str = ""
        pbmt_leaf_gleaf_str = ""
        pbmt_leaf_gnonleaf_str = ""
        n_nonleaf_str = ""
        n_nonleaf_gleaf_str = ""
        n_nonleaf_gnonleaf_str = ""
        n_leaf_gleaf_str = ""
        n_leaf_gnonleaf_str = ""
        secure_str = ""

        # Lift the page-table options out first: their names end in PTE bit option names
        # (pma_read_nonleaf holds "d_nonleaf="), which the substring scans below would take.
        pte_args = _PAGE_PT_OPTION.findall(line)
        line = _PAGE_PT_OPTION.sub("", line)

        if "pagesize=" in line:
            pagesize_str = re.findall(r" pagesize=\[.*?\]", line)[0]
        if "gstage_vs_leaf_pagesize=" in line:
            gstage_vs_leaf_pagesize_str = re.findall(r"gstage_vs_leaf_pagesize=\[.*?\]", line)[0]
        if "gstage_vs_nonleaf_pagesize=" in line:
            gstage_vs_nonleaf_pagesize_str = re.findall(r"gstage_vs_nonleaf_pagesize=\[.*?\]", line)[0]
        if "v_nonleaf=" in line:
            v_nonleaf_str = re.findall(r"v_nonleaf=(\d+)", line)[0]
        if "v_leaf_gleaf=" in line:
            v_leaf_gleaf_str = re.findall(r"v_leaf_gleaf=(\d+)", line)[0]
        if "v_leaf_gnonleaf=" in line:
            v_leaf_gnonleaf_str = re.findall(r"v_leaf_gnonleaf=(\d+)", line)[0]
        if "v_nonleaf_gleaf=" in line:
            v_nonleaf_gleaf_str = re.findall(r"v_nonleaf_gleaf=(\d+)", line)[0]
        if "v_nonleaf_gnonleaf=" in line:
            v_nonleaf_gnonleaf_str = re.findall(r"v_nonleaf_gnonleaf=(\d+)", line)[0]
        if "a_nonleaf=" in line:
            a_nonleaf_str = re.findall(r"a_nonleaf=(\d+)", line)[0]
        if "a_leaf_gleaf=" in line:
            a_leaf_gleaf_str = re.findall(r"a_leaf_gleaf=(\d+)", line)[0]
        if "a_leaf_gnonleaf=" in line:
            a_leaf_gnonleaf_str = re.findall(r"a_leaf_gnonleaf=(\d+)", line)[0]
        if "a_nonleaf_gleaf=" in line:
            a_nonleaf_gleaf_str = re.findall(r"a_nonleaf_gleaf=(\d+)", line)[0]
        if "a_nonleaf_gnonleaf=" in line:
            a_nonleaf_gnonleaf_str = re.findall(r"a_nonleaf_gnonleaf=(\d+)", line)[0]
        if "d_nonleaf=" in line:
            d_nonleaf_str = re.findall(r"d_nonleaf=(\d+)", line)[0]
        if "d_leaf_gleaf=" in line:
            d_leaf_gleaf_str = re.findall(r"d_leaf_gleaf=(\d+)", line)[0]
        if "d_leaf_gnonleaf=" in line:
            d_leaf_gnonleaf_str = re.findall(r"d_leaf_gnonleaf=(\d+)", line)[0]
        if "d_nonleaf_gleaf=" in line:
            d_nonleaf_gleaf_str = re.findall(r"d_nonleaf_gleaf=(\d+)", line)[0]
        if "d_nonleaf_gnonleaf=" in line:
            d_nonleaf_gnonleaf_str = re.findall(r"d_nonleaf_gnonleaf=(\d+)", line)[0]
        if "g_nonleaf=" in line:
            g_nonleaf_str = re.findall(r"g_nonleaf=(\d+)", line)[0]
        if "g_leaf_gleaf=" in line:
            g_leaf_gleaf_str = re.findall(r"g_leaf_gleaf=(\d+)", line)[0]
        if "g_leaf_gnonleaf=" in line:
            g_leaf_gnonleaf_str = re.findall(r"g_leaf_gnonleaf=(\d+)", line)[0]
        if "g_nonleaf_gleaf=" in line:
            g_nonleaf_gleaf_str = re.findall(r"g_nonleaf_gleaf=(\d+)", line)[0]
        if "g_nonleaf_gnonleaf=" in line:
            g_nonleaf_gnonleaf_str = re.findall(r"g_nonleaf_gnonleaf=(\d+)", line)[0]
        if "u_nonleaf=" in line:
            u_nonleaf_str = re.findall(r"u_nonleaf=(\d+)", line)[0]
        if "u_leaf_gleaf=" in line:
            u_leaf_gleaf_str = re.findall(r"u_leaf_gleaf=(\d+)", line)[0]
        if "u_leaf_gnonleaf=" in line:
            u_leaf_gnonleaf_str = re.findall(r"u_leaf_gnonleaf=(\d+)", line)[0]
        if "u_nonleaf_gleaf=" in line:
            u_nonleaf_gleaf_str = re.findall(r"u_nonleaf_gleaf=(\d+)", line)[0]
        if "u_nonleaf_gnonleaf=" in line:
            u_nonleaf_gnonleaf_str = re.findall(r"u_nonleaf_gnonleaf=(\d+)", line)[0]
        if "w_nonleaf=" in line:
            w_nonleaf_str = re.findall(r"w_nonleaf=(\d+)", line)[0]
        if "w_leaf_gleaf=" in line:
            w_leaf_gleaf_str = re.findall(r"w_leaf_gleaf=(\d+)", line)[0]
        if "w_leaf_gnonleaf=" in line:
            w_leaf_gnonleaf_str = re.findall(r"w_leaf_gnonleaf=(\d+)", line)[0]
        if "w_nonleaf_gleaf=" in line:
            w_nonleaf_gleaf_str = re.findall(r"w_nonleaf_gleaf=(\d+)", line)[0]
        if "w_nonleaf_gnonleaf=" in line:
            w_nonleaf_gnonleaf_str = re.findall(r"w_nonleaf_gnonleaf=(\d+)", line)[0]
        if "r_nonleaf=" in line:
            r_nonleaf_str = re.findall(r"r_nonleaf=(\d+)", line)[0]
        if "r_leaf_gleaf=" in line:
            r_leaf_gleaf_str = re.findall(r"r_leaf_gleaf=(\d+)", line)[0]
        if "r_leaf_gnonleaf=" in line:
            r_leaf_gnonleaf_str = re.findall(r"r_leaf_gnonleaf=(\d+)", line)[0]
        if "r_nonleaf_gleaf=" in line:
            r_nonleaf_gleaf_str = re.findall(r"r_nonleaf_gleaf=(\d+)", line)[0]
        if "r_nonleaf_gnonleaf=" in line:
            r_nonleaf_gnonleaf_str = re.findall(r"r_nonleaf_gnonleaf=(\d+)", line)[0]
        if "x_nonleaf=" in line:
            x_nonleaf_str = re.findall(r"x_nonleaf=(\d+)", line)[0]
        if "x_leaf_gleaf=" in line:
            x_leaf_gleaf_str = re.findall(r"x_leaf_gleaf=(\d+)", line)[0]
        if "x_leaf_gnonleaf=" in line:
            x_leaf_gnonleaf_str = re.findall(r"x_leaf_gnonleaf=(\d+)", line)[0]
        if "x_nonleaf_gleaf=" in line:
            x_nonleaf_gleaf_str = re.findall(r"x_nonleaf_gleaf=(\d+)", line)[0]
        if "x_nonleaf_gnonleaf=" in line:
            x_nonleaf_gnonleaf_str = re.findall(r"x_nonleaf_gnonleaf=(\d+)", line)[0]
        if "pbmt_nonleaf=" in line:
            pbmt_nonleaf_str = re.findall(r"pbmt_nonleaf=(\d+)", line)[0]
        if "pbmt_nonleaf_gleaf=" in line:
            pbmt_nonleaf_gleaf_str = re.findall(r"pbmt_nonleaf_gleaf=(\d+)", line)[0]
        if "pbmt_nonleaf_gnonleaf=" in line:
            pbmt_nonleaf_gnonleaf_str = re.findall(r"pbmt_nonleaf_gnonleaf=(\d+)", line)[0]
        if "pbmt_leaf_gleaf=" in line:
            pbmt_leaf_gleaf_str = re.findall(r"pbmt_leaf_gleaf=(\d+)", line)[0]
        if "pbmt_leaf_gnonleaf=" in line:
            pbmt_leaf_gnonleaf_str = re.findall(r"pbmt_leaf_gnonleaf=(\d+)", line)[0]
        if "n_nonleaf=" in line:
            n_nonleaf_str = re.findall(r"n_nonleaf=(\d+)", line)[0]
        if "n_nonleaf_gleaf=" in line:
            n_nonleaf_gleaf_str = re.findall(r"n_nonleaf_gleaf=(\d+)", line)[0]
        if "n_nonleaf_gnonleaf=" in line:
            n_nonleaf_gnonleaf_str = re.findall(r"n_nonleaf_gnonleaf=(\d+)", line)[0]
        if "n_leaf_gleaf=" in line:
            n_leaf_gleaf_str = re.findall(r"n_leaf_gleaf=(\d+)", line)[0]
        if "n_leaf_gnonleaf=" in line:
            n_leaf_gnonleaf_str = re.findall(r"n_leaf_gnonleaf=(\d+)", line)[0]
        if "secure=" in line:
            secure_str = re.findall(r"secure=(\d+)", line)[0]

        if "page_maps=" in line:
            pagemap_str = re.findall(r"page_maps=\[.*?\]", line)[0]
        line = line.replace(pagesize_str, "")
        line = line.replace(gstage_vs_leaf_pagesize_str, "")
        line = line.replace(gstage_vs_nonleaf_pagesize_str, "")
        line = line.replace(pagemap_str, "")
        match = re.match(pattern, line)
        if match:
            ppm_inst = ParsedPageMapping()
            ppm_inst.__setattr__("source_line", line)
            generate_time_process_args = []
            args = match.group(2).replace(" ", "")
            args = args.split(",")
            args = list(filter(None, args))
            for arg in args:
                var = arg.split("=")[0]
                val = arg.split("=")[1]

                if var == "lin_name" or var == "phys_name" or var == "lin_addr" or var == "phys_addr":
                    generate_time_process_args.append([var, val])
                elif var == "guest_phys_name":
                    pass
                elif var == "guest_phys_addr":
                    if not common.is_number(val):
                        raise ValueError(f"guest_phys_addr={val} must be a number: {line.strip()}")
                    val = int(val, 0)
                elif not (re.match(r"pagesize|g_(.+)|v_(.+)|a_(.+)|d_(.+)|u_(.+)|w_(.+)|r_(.+)|x_(.+)|page_maps|secure", var)):
                    val = int(val, 0)

                ppm_inst.__setattr__(var, val)

            # Refactor following code
            if v_nonleaf_str != "":
                # Remove spaces, quotes and convert to python list
                extracted = re.findall(r"(\d+)", v_nonleaf_str)[0].replace(" ", "").replace("'", "").split(",")
                ppm_inst.v_nonleaf = bool(int(extracted[0]))

            if a_nonleaf_str != "":
                # Remove spaces, quotes and convert to python list
                extracted = re.findall(r"(\d+)", a_nonleaf_str)[0].replace(" ", "").replace("'", "").split(",")
                ppm_inst.a_nonleaf = bool(int(extracted[0]))

            if d_nonleaf_str != "":
                # Remove spaces, quotes and convert to python list
                extracted = re.findall(r"(\d+)", d_nonleaf_str)[0].replace(" ", "").replace("'", "").split(",")
                ppm_inst.d_nonleaf = bool(int(extracted[0]))

            if u_nonleaf_str != "":
                # Remove spaces, quotes and convert to python list
                extracted = re.findall(r"(\d+)", u_nonleaf_str)[0].replace(" ", "").replace("'", "").split(",")
                ppm_inst.u_nonleaf = bool(int(extracted[0]))

            if w_nonleaf_str != "":
                # Remove spaces, quotes and convert to python list
                extracted = re.findall(r"(\d+)", w_nonleaf_str)[0].replace(" ", "").replace("'", "").split(",")
                ppm_inst.w_nonleaf = bool(int(extracted[0]))

            if r_nonleaf_str != "":
                # Remove spaces, quotes and convert to python list
                extracted = re.findall(r"(\d+)", r_nonleaf_str)[0].replace(" ", "").replace("'", "").split(",")
                ppm_inst.r_nonleaf = bool(int(extracted[0]))

            if x_nonleaf_str != "":
                # Remove spaces, quotes and convert to python list
                extracted = re.findall(r"(\d+)", x_nonleaf_str)[0].replace(" ", "").replace("'", "").split(",")
                ppm_inst.x_nonleaf = bool(int(extracted[0]))

            if v_leaf_gleaf_str != "":
                # Remove spaces, quotes and convert to python list
                extracted = re.findall(r"(\d+)", v_leaf_gleaf_str)[0].replace(" ", "").replace("'", "").split(",")
                ppm_inst.v_leaf_gleaf = bool(int(extracted[0]))

            if v_leaf_gnonleaf_str != "":
                # Remove spaces, quotes and convert to python list
                extracted = re.findall(r"(\d+)", v_leaf_gnonleaf_str)[0].replace(" ", "").replace("'", "").split(",")
                ppm_inst.v_leaf_gnonleaf = bool(int(extracted[0]))

            if v_nonleaf_gleaf_str != "":
                # Remove spaces, quotes and convert to python list
                extracted = re.findall(r"(\d+)", v_nonleaf_gleaf_str)[0].replace(" ", "").replace("'", "").split(",")
                ppm_inst.v_nonleaf_gleaf = bool(int(extracted[0]))

            if v_nonleaf_gnonleaf_str != "":
                # Remove spaces, quotes and convert to python list
                extracted = re.findall(r"(\d+)", v_nonleaf_gnonleaf_str)[0].replace(" ", "").replace("'", "").split(",")
                ppm_inst.v_nonleaf_gnonleaf = bool(int(extracted[0]))

            if a_leaf_gleaf_str != "":
                # Remove spaces, quotes and convert to python list
                extracted = re.findall(r"(\d+)", a_leaf_gleaf_str)[0].replace(" ", "").replace("'", "").split(",")
                ppm_inst.a_leaf_gleaf = bool(int(extracted[0]))

            if a_leaf_gnonleaf_str != "":
                # Remove spaces, quotes and convert to python list
                extracted = re.findall(r"(\d+)", a_leaf_gnonleaf_str)[0].replace(" ", "").replace("'", "").split(",")
                ppm_inst.a_leaf_gnonleaf = bool(int(extracted[0]))

            if a_nonleaf_gleaf_str != "":
                # Remove spaces, quotes and convert to python list
                extracted = re.findall(r"(\d+)", a_nonleaf_gleaf_str)[0].replace(" ", "").replace("'", "").split(",")
                ppm_inst.a_nonleaf_gleaf = bool(int(extracted[0]))

            if a_nonleaf_gnonleaf_str != "":
                # Remove spaces, quotes and convert to python list
                extracted = re.findall(r"(\d+)", a_nonleaf_gnonleaf_str)[0].replace(" ", "").replace("'", "").split(",")
                ppm_inst.a_nonleaf_gnonleaf = bool(int(extracted[0]))

            if d_leaf_gleaf_str != "":
                # Remove spaces, quotes and convert to python list
                extracted = re.findall(r"(\d+)", d_leaf_gleaf_str)[0].replace(" ", "").replace("'", "").split(",")
                ppm_inst.d_leaf_gleaf = bool(int(extracted[0]))

            if d_leaf_gnonleaf_str != "":
                # Remove spaces, quotes and convert to python list
                extracted = re.findall(r"(\d+)", d_leaf_gnonleaf_str)[0].replace(" ", "").replace("'", "").split(",")
                ppm_inst.d_leaf_gnonleaf = bool(int(extracted[0]))

            if d_nonleaf_gleaf_str != "":
                # Remove spaces, quotes and convert to python list
                extracted = re.findall(r"(\d+)", d_nonleaf_gleaf_str)[0].replace(" ", "").replace("'", "").split(",")
                ppm_inst.d_nonleaf_gleaf = bool(int(extracted[0]))

            if d_nonleaf_gnonleaf_str != "":
                # Remove spaces, quotes and convert to python list
                extracted = re.findall(r"(\d+)", d_nonleaf_gnonleaf_str)[0].replace(" ", "").replace("'", "").split(",")
                ppm_inst.d_nonleaf_gnonleaf = bool(int(extracted[0]))

            if g_nonleaf_str != "":
                # Remove spaces, quotes and convert to python list
                extracted = re.findall(r"(\d+)", g_nonleaf_str)[0].replace(" ", "").replace("'", "").split(",")
                ppm_inst.g_nonleaf = bool(int(extracted[0]))

            if g_leaf_gleaf_str != "":
                # Remove spaces, quotes and convert to python list
                extracted = re.findall(r"(\d+)", g_leaf_gleaf_str)[0].replace(" ", "").replace("'", "").split(",")
                ppm_inst.g_leaf_gleaf = bool(int(extracted[0]))

            if g_leaf_gnonleaf_str != "":
                # Remove spaces, quotes and convert to python list
                extracted = re.findall(r"(\d+)", g_leaf_gnonleaf_str)[0].replace(" ", "").replace("'", "").split(",")
                ppm_inst.g_leaf_gnonleaf = bool(int(extracted[0]))

            if g_nonleaf_gleaf_str != "":
                # Remove spaces, quotes and convert to python list
                extracted = re.findall(r"(\d+)", g_nonleaf_gleaf_str)[0].replace(" ", "").replace("'", "").split(",")
                ppm_inst.g_nonleaf_gleaf = bool(int(extracted[0]))

            if g_nonleaf_gnonleaf_str != "":
                # Remove spaces, quotes and convert to python list
                extracted = re.findall(r"(\d+)", g_nonleaf_gnonleaf_str)[0].replace(" ", "").replace("'", "").split(",")
                ppm_inst.g_nonleaf_gnonleaf = bool(int(extracted[0]))

            if u_leaf_gleaf_str != "":
                # Remove spaces, quotes and convert to python list
                extracted = re.findall(r"(\d+)", u_leaf_gleaf_str)[0].replace(" ", "").replace("'", "").split(",")
                ppm_inst.u_leaf_gleaf = bool(int(extracted[0]))

            if u_leaf_gnonleaf_str != "":
                # Remove spaces, quotes and convert to python list
                extracted = re.findall(r"(\d+)", u_leaf_gnonleaf_str)[0].replace(" ", "").replace("'", "").split(",")
                ppm_inst.u_leaf_gnonleaf = bool(int(extracted[0]))

            if u_nonleaf_gleaf_str != "":
                # Remove spaces, quotes and convert to python list
                extracted = re.findall(r"(\d+)", u_nonleaf_gleaf_str)[0].replace(" ", "").replace("'", "").split(",")
                ppm_inst.u_nonleaf_gleaf = bool(int(extracted[0]))

            if u_nonleaf_gnonleaf_str != "":
                # Remove spaces, quotes and convert to python list
                extracted = re.findall(r"(\d+)", u_nonleaf_gnonleaf_str)[0].replace(" ", "").replace("'", "").split(",")
                ppm_inst.u_nonleaf_gnonleaf = bool(int(extracted[0]))

            if w_leaf_gleaf_str != "":
                # Remove spaces, quotes and convert to python list
                extracted = re.findall(r"(\d+)", w_leaf_gleaf_str)[0].replace(" ", "").replace("'", "").split(",")
                ppm_inst.w_leaf_gleaf = bool(int(extracted[0]))

            if w_leaf_gnonleaf_str != "":
                # Remove spaces, quotes and convert to python list
                extracted = re.findall(r"(\d+)", w_leaf_gnonleaf_str)[0].replace(" ", "").replace("'", "").split(",")
                ppm_inst.w_leaf_gnonleaf = bool(int(extracted[0]))

            if w_nonleaf_gleaf_str != "":
                # Remove spaces, quotes and convert to python list
                extracted = re.findall(r"(\d+)", w_nonleaf_gleaf_str)[0].replace(" ", "").replace("'", "").split(",")
                ppm_inst.w_nonleaf_gleaf = bool(int(extracted[0]))

            if w_nonleaf_gnonleaf_str != "":
                # Remove spaces, quotes and convert to python list
                extracted = re.findall(r"(\d+)", w_nonleaf_gnonleaf_str)[0].replace(" ", "").replace("'", "").split(",")
                ppm_inst.w_nonleaf_gnonleaf = bool(int(extracted[0]))

            if r_leaf_gleaf_str != "":
                # Remove spaces, quotes and convert to python list
                extracted = re.findall(r"(\d+)", r_leaf_gleaf_str)[0].replace(" ", "").replace("'", "").split(",")
                ppm_inst.r_leaf_gleaf = bool(int(extracted[0]))

            if r_leaf_gnonleaf_str != "":
                # Remove spaces, quotes and convert to python list
                extracted = re.findall(r"(\d+)", r_leaf_gnonleaf_str)[0].replace(" ", "").replace("'", "").split(",")
                ppm_inst.r_leaf_gnonleaf = bool(int(extracted[0]))

            if r_nonleaf_gleaf_str != "":
                # Remove spaces, quotes and convert to python list
                extracted = re.findall(r"(\d+)", r_nonleaf_gleaf_str)[0].replace(" ", "").replace("'", "").split(",")
                ppm_inst.r_nonleaf_gleaf = bool(int(extracted[0]))

            if r_nonleaf_gnonleaf_str != "":
                # Remove spaces, quotes and convert to python list
                extracted = re.findall(r"(\d+)", r_nonleaf_gnonleaf_str)[0].replace(" ", "").replace("'", "").split(",")
                ppm_inst.r_nonleaf_gnonleaf = bool(int(extracted[0]))

            if x_leaf_gleaf_str != "":
                # Remove spaces, quotes and convert to python list
                extracted = re.findall(r"(\d+)", x_leaf_gleaf_str)[0].replace(" ", "").replace("'", "").split(",")
                ppm_inst.x_leaf_gleaf = bool(int(extracted[0]))

            if x_leaf_gnonleaf_str != "":
                # Remove spaces, quotes and convert to python list
                extracted = re.findall(r"(\d+)", x_leaf_gnonleaf_str)[0].replace(" ", "").replace("'", "").split(",")
                ppm_inst.x_leaf_gnonleaf = bool(int(extracted[0]))

            if x_nonleaf_gleaf_str != "":
                # Remove spaces, quotes and convert to python list
                extracted = re.findall(r"(\d+)", x_nonleaf_gleaf_str)[0].replace(" ", "").replace("'", "").split(",")
                ppm_inst.x_nonleaf_gleaf = bool(int(extracted[0]))

            if x_nonleaf_gnonleaf_str != "":
                # Remove spaces, quotes and convert to python list
                extracted = re.findall(r"(\d+)", x_nonleaf_gnonleaf_str)[0].replace(" ", "").replace("'", "").split(",")
                ppm_inst.x_nonleaf_gnonleaf = bool(int(extracted[0]))

            if pbmt_nonleaf_str != "":
                extracted = re.findall(r"(\d+)", pbmt_nonleaf_str)[0]
                ppm_inst.pbmt_nonleaf = int(extracted)

            if pbmt_nonleaf_gleaf_str != "":
                extracted = re.findall(r"(\d+)", pbmt_nonleaf_gleaf_str)[0]
                ppm_inst.pbmt_nonleaf_gleaf = int(extracted)

            if pbmt_nonleaf_gnonleaf_str != "":
                extracted = re.findall(r"(\d+)", pbmt_nonleaf_gnonleaf_str)[0]
                ppm_inst.pbmt_nonleaf_gnonleaf = int(extracted)

            if pbmt_leaf_gleaf_str != "":
                extracted = re.findall(r"(\d+)", pbmt_leaf_gleaf_str)[0]
                ppm_inst.pbmt_leaf_gleaf = int(extracted)

            if pbmt_leaf_gnonleaf_str != "":
                extracted = re.findall(r"(\d+)", pbmt_leaf_gnonleaf_str)[0]
                ppm_inst.pbmt_leaf_gnonleaf = int(extracted)

            if n_nonleaf_str != "":
                extracted = re.findall(r"(\d+)", n_nonleaf_str)[0]
                ppm_inst.n_nonleaf = int(extracted)

            if n_nonleaf_gleaf_str != "":
                extracted = re.findall(r"(\d+)", n_nonleaf_gleaf_str)[0]
                ppm_inst.n_nonleaf_gleaf = int(extracted)

            if n_nonleaf_gnonleaf_str != "":
                extracted = re.findall(r"(\d+)", n_nonleaf_gnonleaf_str)[0]
                ppm_inst.n_nonleaf_gnonleaf = int(extracted)

            if n_leaf_gleaf_str != "":
                extracted = re.findall(r"(\d+)", n_leaf_gleaf_str)[0]
                ppm_inst.n_leaf_gleaf = int(extracted)

            if n_leaf_gnonleaf_str != "":
                extracted = re.findall(r"(\d+)", n_leaf_gnonleaf_str)[0]
                ppm_inst.n_leaf_gnonleaf = int(extracted)

            if pagesize_str != "":
                # Extract actual sizes from "pagesize=['4kb', '2mb', '1gb', '512gb', '256tb', 'any'])"
                # Remove spaces, quotes and convert to python list
                extracted = re.findall(r"\[(.*?)\]", pagesize_str)[0].replace(" ", "").replace("'", "").split(",")
                ppm_inst.pagesizes = extracted

            if gstage_vs_leaf_pagesize_str != "":
                # Extract actual sizes from "pagesize=['4kb', '2mb', '1gb', '512gb', '256tb', 'any'])"
                # Remove spaces, quotes and convert to python list
                extracted = re.findall(r"\[(.*?)\]", gstage_vs_leaf_pagesize_str)[0].replace(" ", "").replace("'", "").split(",")
                ppm_inst.gstage_vs_leaf_pagesizes = extracted

            if gstage_vs_nonleaf_pagesize_str != "":
                # Extract actual sizes from "pagesize=['4kb', '2mb', '1gb', '512gb', '256tb', 'any'])"
                # Remove spaces, quotes and convert to python list
                extracted = re.findall(r"\[(.*?)\]", gstage_vs_nonleaf_pagesize_str)[0].replace(" ", "").replace("'", "").split(",")
                ppm_inst.gstage_vs_nonleaf_pagesizes = extracted

            if secure_str != "":
                # Remove spaces, quotes and convert to python list
                extracted = re.findall(r"(\d+)", secure_str)[0].replace(" ", "").replace("'", "").split(",")
                ppm_inst.secure = bool(int(extracted[0]))

                # set secure flag for parsed addresses that's included in page mapping
                if ppm_inst.secure:
                    parsed_addrs = self.pool.get_parsed_addrs()
                    for lin_addr, phys_addr in generate_time_process_args:
                        if lin_addr in parsed_addrs:
                            parsed_addr = parsed_addrs[lin_addr]
                            parsed_addr.secure = True
                            self.pool.add_parsed_addr(parsed_addr, force_overwrite=True)
                        if phys_addr in parsed_addrs:
                            parsed_addr = parsed_addrs[phys_addr]
                            parsed_addr.secure = True
                            self.pool.add_parsed_addr(parsed_addr, force_overwrite=True)

            if pagemap_str != "":
                # Extract actual sizes from "pagesize=['4kb', '2mb', '1gb', '512gb', '256tb', 'any'])"
                # Remove spaces, quotes and convert to python list
                extracted = re.findall(r"\[(.*?)\]", pagemap_str)[0].replace(" ", "").replace("'", "").split(",")
                ppm_inst.page_maps = extracted

            for var, val in pte_args:
                if var.startswith("pma_"):
                    self._parse_pte_pma_arg(ppm_inst, var, val)
                else:
                    self._parse_pte_pmp_arg(ppm_inst, var, val)
            ppm_inst.pte_pma = {key: translate_keys(keys) for key, keys in ppm_inst.pte_pma.items()}
            ppm_inst.__setattr__("pagemap_str", pagemap_str)
            ppm_inst.__setattr__("gen_time_proc", generate_time_process_args)
            self.pool.add_raw_parsed_page_mapping(ppm_inst)

    @staticmethod
    def _parse_pte_pma_arg(ppm_inst: "ParsedPageMapping", var: str, val: str) -> None:
        """Record one ``pma_<attr><sel>=val`` under its selector."""
        match = PAGE_PMA_KEY.match(var)
        if match is None:
            sels = "|".join(f"_{name}" for name in PTE_SELECTORS[1:])
            raise ValueError(f"page_mapping {ppm_inst.lin_name or '?'}: unknown option {var!r}; expected pma_<attr>[{sels}|_level<N>][_glevel<G>]")
        attr, selector, level, glevel = match.groups()
        key = _pte_key(ppm_inst.lin_name, var, selector, level, glevel)
        ppm_inst.pte_pma.setdefault(key, {})[attr] = val

    @staticmethod
    def _parse_pte_pmp_arg(ppm_inst: "ParsedPageMapping", var: str, val: str) -> None:
        """Record one ``pmp_<perm><sel>=0|1`` under its selector."""
        match = PAGE_PMP_KEY.match(var)
        if match is None:
            sels = "|".join(f"_{name}" for name in PTE_SELECTORS[1:])
            raise ValueError(f"page_mapping {ppm_inst.lin_name or '?'}: unknown option {var!r}; expected pmp_<read|write|execute>[{sels}|_level<N>][_glevel<G>]")
        perm, selector, level, glevel = match.groups()
        try:
            value = int(val, 0)
        except ValueError:
            value = -1
        if value not in (0, 1):
            raise ValueError(f"page_mapping {ppm_inst.lin_name or '?'}: {var}={val} must be 0 or 1")
        key = _pte_key(ppm_inst.lin_name, var, selector, level, glevel)
        ppm_inst.pte_pmp.setdefault(key, {})[f"pmp_{perm}"] = value

    def parse_page_maps(self, line):
        pattern = r"^;#(page_map)\((.+)\)"
        match = re.match(pattern, line)
        if match:
            pm_inst = ParsedPageMap()
            args = match.group(2).replace(" ", "")
            args = args.split(",")
            for arg in args:
                var, _, val = arg.partition("=")
                if var == "name":
                    # Reject map names containing '.' at parse time (before pool storage).
                    try:
                        self.pool._validate_map_name(val)
                    except ValueError as e:
                        raise ValueError(f"{e}: {line.strip()}") from e
                    pm_inst.name = val
                elif var == "mode":
                    pm_inst.mode = val
                elif var == "stage":
                    pm_inst.stage = val
                elif var == "gstage":
                    pm_inst.gstage = val
                else:
                    raise ValueError(f"Unknown ;#page_map key {var!r}: {line.strip()}")
            self.pool.add_parsed_page_map(pm_inst)

    def parse_test_header(self, line):
        pattern = r";#test.(\w*)(.*)"
        match = re.match(pattern, line)
        if match is None:
            raise ValueError(f"Invalid test header line: {line}")
        var = match.group(1).strip()
        val = match.group(2)
        self.test_header.__setattr__(var, val)
        self.pool.add_test_header(self.test_header)

    def parse_discrete_test(self, line):
        pattern = r"^;#(discrete_test)\((.+)\)"
        match = re.match(pattern, line)
        if match:
            arg = match.group(2).replace(" ", "")
            testname = arg.split("=")[1]
            self.discrete_tests[testname] = testname
            self.pool.add_parsed_discrete_test(testname)

    @staticmethod
    def separate_lin_name_map(line: str) -> tuple[str, list[str]]:
        lin_name_maps: str = re.findall(r"@(.+)", line)[0]
        lin_name_maps_sep = lin_name_maps.split(":")
        if len(lin_name_maps_sep) == 1:
            return (lin_name_maps.strip(), [])
        maps = lin_name_maps_sep[1].split(",")
        for i in range(0, len(maps)):
            maps[i] = maps[i].strip()
        return (lin_name_maps_sep[0].strip(), maps)

    def parse_init_mem(self, line, *, zero: bool = False):
        lin_name_maps = self.separate_lin_name_map(line)
        lin_name = lin_name_maps[0]
        maps = lin_name_maps[1]
        if len(maps) == 0:
            self.pool.add_parsed_init_mem_addr(lin_name, zero=zero)
        else:
            for m in maps:
                self.pool.add_parsed_init_mem_addr(self.pool.append_map_to_name(lin_name, m.strip()), zero=zero)

    def parse_sections(self, line):
        section_name = re.findall(r".section .(\w+)", line)[0]
        self.pool.add_parsed_sections(section_name)

    def parse_vectored_interrupt(self, line):
        "Format is #;vectored_interrupt(INDEX, LABEL) where INDEX is an integer or a named interrupt bit (e.g. SSI)"
        pattern = r"^;#vectored_interrupt\((?P<index>\w*),\s*(?P<label>\w*)\)"
        match = re.match(pattern, line)
        if match:
            index = match.group("index")
            label = match.group("label")
            try:
                index = int(index, 0)
            except ValueError:
                pass  # Cast fails on non-integer values, will stay a string

            if isinstance(index, int):
                vectored_interrupt = ParsedVectoredInterrupt.from_interrupt_index(label=label, index=index)
            else:
                vectored_interrupt = ParsedVectoredInterrupt.from_interrupt_name(label=label, name=index)
            log.info(f"parsed {vectored_interrupt}")
            self.pool.add_parsed_vectored_interrupt(vectored_interrupt)

    def parse_custom_handler(self, line):
        """Format: ;#custom_handler(NUM, LABEL) for per-discrete_test custom interrupt handler."""
        pattern = r"^;#custom_handler\((?P<num>\d+),\s*(?P<label>\w+)\)"
        match = re.match(pattern, line.strip())
        if match:
            vector_num = int(match.group("num"), 0)
            label = match.group("label")
            parsed = ParsedCustomHandler(vector_num=vector_num, label=label)
            self.pool.add_parsed_custom_handler(parsed)

    def parse_vector_delegation(self, line):
        """Format: ;#vector_delegation(NUM, MODE) where MODE is 'supervisor' or 'machine'."""
        pattern = r"^;#vector_delegation\((?P<num>\d+),\s*(?P<mode>\w+)\)"
        match = re.match(pattern, line.strip())
        if match:
            vector_num = int(match.group("num"), 0)
            mode = match.group("mode").lower()
            if mode not in ("supervisor", "machine", "super", "m"):
                # Error out instead of warning
                raise ValueError(f";#vector_delegation: unknown mode '{mode}', use supervisor or machine")
            if mode == "super":
                mode = "supervisor"
            elif mode == "m":
                mode = "machine"
            parsed = ParsedVectorDelegation(vector_num=vector_num, delegate_to_supervisor=(mode == "supervisor"))
            self.pool.add_parsed_vector_delegation(parsed)

    _EXT_INTR_SOURCE_MODES = {"inactive": 0, "detached": 1, "edge1": 4, "edge0": 5, "level1": 6, "level0": 7}
    _EXT_INTR_STATES = {"enabled": 1, "disabled": 0}

    def parse_set_aplic_attr(self, line):
        args = re.search(r"^;#set_aplic_attr\((.*?)\)", line)
        if not args:
            return
        for var, val in re.findall(r"(\w+)=([^,]+)", args.group(1)):
            if var.strip() == "max_aplic_irq":
                self.pool.aia.max_irq = int(val.strip())
            else:
                log.warning(f"illegal argument {var.strip()} in set_aplic_attr directive - ignored")

    def _parse_ext_intr_field(self, intr: "ParsedExtIntr", var: str, val: str) -> None:
        if var == "isr":
            if intr.isr is None:
                intr.isr = val
                return
        elif var == "eiid":
            if intr.eiid is None:
                intr.eiid = int(val)
                return
        elif var == "hart":
            if intr.hart is None:
                intr.hart = int(val)
                return
        elif var == "source_mode":
            if val not in self._EXT_INTR_SOURCE_MODES:
                log.warning("unrecognized source_mode in enable_ext_intr_id directive - ignored")
                return
            if intr.source_mode is None:
                intr.source_mode = self._EXT_INTR_SOURCE_MODES[val]
                return
        elif var == "state":
            if val not in self._EXT_INTR_STATES:
                log.warning("unrecognized state in enable_ext_intr_id directive - ignored")
                return
            if intr.state is None:
                intr.state = self._EXT_INTR_STATES[val]
                return
        elif var == "mode":
            if val not in ("m", "s", "v"):
                log.warning("unrecognized mode - ignored")
                return
            if intr.mode is None:
                intr.mode = val
                if val == "v":
                    self.pool.aia.guest_imsic = True
                return
        else:
            log.warning(f"illegal argument {var} in enable_ext_intr_id directive - ignored")
            return
        log.warning(f"duplicate {var} in enable_ext_intr_id directive - ignored")

    def parse_enable_ext_intr_id(self, line):
        self.pool.aia.enabled = True
        args = re.search(r"^;#enable_ext_intr_id\((.*?)\)", line)
        if not args:
            return

        var_val_pairs = [(var.strip(), val.strip()) for var, val in re.findall(r"(\w+)=([^,]+)", args.group(1))]
        intr_nums = [int(val) for var, val in var_val_pairs if var == "intr"]
        if not intr_nums:
            log.error("No interrupt number in the enable_ext_intr_id directive")
            return

        if len(var_val_pairs) == 1 and intr_nums[-1] in self.pool.aia.ext_interrupts:
            # A bare (intr=N) only turns AIA on; it never replaces another declaration of N.
            return
        intr = ParsedExtIntr()
        self.pool.aia.ext_interrupts[intr_nums[-1]] = intr
        for var, val in var_val_pairs:
            if var != "intr":
                self._parse_ext_intr_field(intr, var, val)
        if intr.mode == "s" and intr.isr is not None:
            # The ISR is S-mode code, so S-file interrupts (SEI) must trap to S, not to M
            self.pool.add_parsed_vector_delegation(ParsedVectorDelegation(vector_num=RV.RiscvInterruptCause.SEI.value, delegate_to_supervisor=True))

    def parse_csr_rw(self, line: str) -> None:
        """
        Parse ;#csr_rw directive. Supports:
        - Old: ;#csr_rw(csr_name, action, direct_rw [, force_machine_rw])
        - New: ;#csr_rw(csr, action [, field=, value=, bit=, force_machine=])
        """
        pattern = r"^;#csr_rw\((.+)\)"
        match = re.match(pattern, line.strip())
        if not match:
            return

        inner = match.group(1).strip()
        parts = [p.strip() for p in re.split(r",\s*(?![^\[]*\])", inner)]

        if len(parts) < 2:
            return

        csr_name = parts[0]
        read_write_set_clear = parts[1]
        field = None

        # Old format: 3-4 args, 3rd and 4th are direct_rw and force_machine (no =)
        if len(parts) >= 3 and "=" not in parts[2]:
            force_machine_rw_str = parts[3] if len(parts) > 3 else ""
            force_machine_rw = force_machine_rw_str.lower() == "true" if force_machine_rw_str else False
        else:
            # New format: parse key=value from remaining parts
            force_machine_rw = False
            for p in parts[2:]:
                if "=" in p:
                    k, v = p.split("=", 1)
                    k, v = k.strip(), v.strip()
                    if k == "force_machine":
                        force_machine_rw = v.lower() == "true"
                    elif k == "field":
                        field = v

        if not csr_name or not read_write_set_clear:
            return

        hypervisor = False
        priv_mode = "user"
        csr_lower = csr_name.lower() if isinstance(csr_name, str) else ""
        # A CSR given by raw address encodes its minimum privilege in address bits [9:8]
        # (0b11 = machine, 0b10 = hypervisor/VS, 0b01 = supervisor, 0b00 = user).
        csr_addr = None
        try:
            csr_addr = int(csr_lower, 0)
        except ValueError:
            pass
        if csr_addr is not None:
            priv_bits = (csr_addr >> 8) & 0x3
            if priv_bits == 0b11:
                priv_mode = "machine"
            elif priv_bits in (0b01, 0b10):
                priv_mode = "supervisor"
        elif csr_lower.startswith("m") or csr_lower.startswith("pmp"):
            # PMP CSRs (pmpcfg*/pmpaddr*) are machine-mode but don't start with "m".
            priv_mode = "machine"
        elif any(csr_lower.startswith(p) for p in ("s", "h", "v")):
            priv_mode = "supervisor"
        if csr_lower.startswith("h"):
            hypervisor = True

        label = f"csr_access_{csr_name}_{priv_mode}_key_{self.parsed_csr_id}_{read_write_set_clear}"

        csr_access = ParsedCsrAccess(
            csr_name=csr_name,
            priv_mode=priv_mode,
            read_write_set_clear=read_write_set_clear,
            label=label,
            csr_id=self.parsed_csr_id,
            force_machine_rw=force_machine_rw,
            hypervisor=hypervisor,
            field=field,
        )
        self.pool.add_parsed_csr_access(csr_access)
        self.parsed_csr_id += 1

    def parse_trigger_config(self, line: str) -> None:
        """
        Parse ;#trigger_config(index=N, type=execute|load|store|load_store|icount|itrigger|etrigger,
                               addr=SYM, action=breakpoint [, size=1|2|4|8] [, chain=0|1]
                               [, match=equal] [, priv_mode=[m,s,u]] [, count=N] [, pending=0])
        """
        pattern = r"^;#trigger_config\((.+)\)"
        match = re.match(pattern, line.strip())
        if not match:
            return
        args = self._parse_directive_args(match.group(1))
        index = int(args.get("index", 0))
        trigger_type = TriggerType.str_to_enum(args.get("type", "execute"))
        addr = args.get("addr", "")
        action = TriggerAction.str_to_enum(args.get("action", "breakpoint"))
        size = int(args.get("size", 0))
        chain = int(args.get("chain", 0))
        match_type = TriggerMatch.str_to_enum(args.get("match", "equal"))
        count = int(args.get("count", 0))
        pending = int(args.get("pending", 0))

        # Parse priv_mode=[m,s,u] — stored as a comma-separated string inside brackets
        priv_mode_raw = args.get("priv_mode", "m,s,u,vs,vu")
        priv_mode: tuple[str, ...] = tuple(tok.strip() for tok in priv_mode_raw.strip("[]").split(",") if tok.strip())

        # icount does not use tdata2; itrigger/etrigger use addr as tdata2 value
        needs_tdata2 = trigger_type != TriggerType.ICOUNT

        if trigger_type not in (TriggerType.ICOUNT, TriggerType.ITRIGGER, TriggerType.ETRIGGER) and not addr:
            log.warning(";#trigger_config requires addr= parameter for mcontrol6 triggers")
            return

        # Slots are type-specialized; a mismatch masks the access-type bits to 0 so the trigger arms
        # nothing and never fires -- which reads as a passing test. Warn loudly rather than fail, since
        # a test may target an unsupported slot on purpose to check the WARL masking.
        if not slot_supports(index, trigger_type):
            log.warning(
                f";#trigger_config(index={index}, type={trigger_type.value}) targets a slot that does not "
                f"implement that trigger type; tdata1 will mask the access-type bits and the trigger will "
                f"never fire. Legal slots for type={trigger_type.value}: {legal_slots_for(trigger_type)}."
            )

        # Add ParsedCsrAccess for tselect, tdata1, and (if needed) tdata2
        csr_names = ("tselect", "tdata1", "tdata2") if needs_tdata2 else ("tselect", "tdata1")
        csr_ids = []
        for csr_name in csr_names:
            label = f"trigger_config_{self.parsed_trigger_id}_{csr_name}_write"
            acc = ParsedCsrAccess(
                csr_name=csr_name,
                priv_mode="machine",
                read_write_set_clear="write",
                label=label,
                csr_id=self.parsed_csr_id,
                force_machine_rw=True,
                hypervisor=False,
            )
            pool_key = "write_force_machine"
            if csr_name not in self.pool.parsed_csr_accesses or pool_key not in self.pool.parsed_csr_accesses[csr_name]:
                self.pool.add_parsed_csr_access(acc)
                self.parsed_csr_id += 1
            csr_ids.append(self.pool.parsed_csr_accesses[csr_name][pool_key].csr_id)
        # Pad to 3-tuple with 0 for unused tdata2 slot (icount)
        while len(csr_ids) < 3:
            csr_ids.append(0)

        cfg = ParsedTriggerConfig(
            index=index,
            trigger_type=trigger_type,
            addr=addr,
            action=action,
            size=size,
            chain=chain,
            match=match_type,
            priv_mode=priv_mode,
            count=count,
            pending=pending,
            trigger_id=self.parsed_trigger_id,
            csr_ids=(csr_ids[0], csr_ids[1], csr_ids[2]),
        )
        self.pool.add_parsed_trigger_config(cfg)
        self.parsed_trigger_id += 1

    def parse_rand_mem_breakpoint_pool(self, line: str) -> None:
        """Parse ;#rand_mem_breakpoint_pool(addresses=[label1,label2,...]).

        May be specified multiple times in a test; addresses from every instance
        accumulate into a single pool. The pool is consumed by the rand-mem-BP
        feature when ``--rand_mem_breakpoint_pct > 0``.
        """
        pattern = r"^;#rand_mem_breakpoint_pool\((.+)\)\s*$"
        match = re.match(pattern, line.strip())
        if not match:
            return
        args = self._parse_directive_args(match.group(1))
        addrs_raw = args.get("addresses", "")
        addrs = [tok.strip() for tok in addrs_raw.strip("[]").split(",") if tok.strip()]
        if not addrs:
            log.warning(";#rand_mem_breakpoint_pool: empty addresses list, skipping")
            return
        log.debug(f"Parsed ;#rand_mem_breakpoint_pool: {len(addrs)} address(es)")
        self.pool.add_parsed_rand_mem_bp_addresses(addrs)

    def parse_rand_code_breakpoint_pool(self, line: str) -> None:
        """Parse ;#rand_code_breakpoint_pool(addresses=[label1,label2,...]).

        Code labels that ``--set_trigger`` may arm execute breakpoints on. May be specified
        multiple times; the labels accumulate into a single pool.
        """
        pattern = r"^;#rand_code_breakpoint_pool\((.+)\)\s*$"
        match = re.match(pattern, line.strip())
        if not match:
            return
        args = self._parse_directive_args(match.group(1))
        if "addresses" not in args:
            log.warning(";#rand_code_breakpoint_pool: no addresses argument, skipping")
            return
        labels = [tok.strip() for tok in args["addresses"].strip("[]").split(",") if tok.strip()]
        if not labels:
            log.warning(";#rand_code_breakpoint_pool: empty addresses list, skipping")
            return
        log.debug(f"Parsed ;#rand_code_breakpoint_pool: {len(labels)} label(s)")
        self.pool.add_parsed_rand_code_bp_addresses(labels)

    def parse_trigger_disable(self, line: str) -> None:
        """Parse ;#trigger_disable(index=N)"""
        pattern = r"^;#trigger_disable\((.+)\)"
        match = re.match(pattern, line.strip())
        if not match:
            return
        args = self._parse_directive_args(match.group(1))
        index = int(args.get("index", 0))
        cfg = ParsedTriggerDisable(index=index, trigger_id=self.parsed_trigger_id)
        self.pool.add_parsed_trigger_disable(cfg)
        self.parsed_trigger_id += 1

    def parse_trigger_enable(self, line: str) -> None:
        """Parse ;#trigger_enable(index=N)"""
        pattern = r"^;#trigger_enable\((.+)\)"
        match = re.match(pattern, line.strip())
        if not match:
            return
        args = self._parse_directive_args(match.group(1))
        index = int(args.get("index", 0))
        cfg = ParsedTriggerEnable(index=index, trigger_id=self.parsed_trigger_id)
        self.pool.add_parsed_trigger_enable(cfg)
        self.parsed_trigger_id += 1

    def _parse_directive_args(self, args_str: str) -> dict:
        """
        Parse directive arguments into dictionary.
        Handles nested brackets for lists and dictionaries.
        """
        args = {}
        args_str = args_str.strip()

        if not args_str:
            return args

        # Track bracket depth
        depth = 0
        current_key = None
        current_value = ""
        in_string = False

        i = 0
        while i < len(args_str):
            char = args_str[i]

            # Handle string literals (if we add support)
            if char == '"' or char == "'":
                in_string = not in_string
                current_value += char
                i += 1
                continue

            if in_string:
                current_value += char
                i += 1
                continue

            # Track bracket depth
            if char in "[{":
                depth += 1
                current_value += char
            elif char in "]}":
                depth -= 1
                current_value += char
            elif char == "=" and depth == 0:
                # Start of value
                current_key = current_value.strip()
                current_value = ""
            elif char == "," and depth == 0:
                # End of current argument
                if current_key:
                    args[current_key] = current_value.strip()
                current_key = None
                current_value = ""
            else:
                current_value += char

            i += 1

        # Add last argument
        if current_key:
            args[current_key] = current_value.strip()

        return args


    def process(self):
        """
        Process parsed data and into their respective class instances
        """
        pass


@dataclass
class ParsedRandomData:
    name: str = ""
    type: str = ""
    and_mask: int = 0xFFFFFFFFFFFFF000
    or_mask: int = 0x0


@dataclass
class ParsedReserveMemory:
    addr: str = ""
    addr_type: str = ""
    size: int = 0x1000
    and_mask: int = 0xFFFFFFFFFFFFF000
    name: str = ""
    start_addr: int = 0


_DERIVED = {"derived": True}


@dataclass
class ParsedRandomAddress:
    name: str = ""
    address: Optional[int] = None
    type: RV.AddressType = RV.AddressType.NONE
    io: bool = False
    addr_bits: Optional[int] = None
    size: int = 0x1000
    align: int = 0xFFFFFFFFFFFFF000
    and_mask: int = 0xFFFFFFFFFFFFFFFF  # -1
    or_mask: int = 0
    # Fields marked _DERIVED are set by the parser / generator, never by a directive option.
    in_pma: bool = field(default=False, metadata=_DERIVED)
    # ``pma_<key>=value`` attribute requests, keyed without the ``pma_`` prefix; compiled once the platform is known
    pma_keys: Dict[str, str] = field(default_factory=dict, metadata=_DERIVED)
    # The PMA region this address was placed in; set when the allocation is read back
    pma_info: Optional[PmaInfo] = field(default=None, metadata=_DERIVED)
    pma_size: int = 0  # the address lies in an entry of exactly this size
    pma_masked: int = 0  # in_pma request must land in a region with a forced random mask
    in_pmp: int = field(default=0, metadata=_DERIVED)
    pmp_info: Optional[PmpInfo] = field(default=None, metadata=_DERIVED)
    # Explicit pma_size / pmp_size: [addr, addr + size) lies in an entry of exactly this size (rounded to NAPOT).
    exact_pma_size: Optional[int] = field(default=None, metadata=_DERIVED)
    exact_pmp_size: Optional[int] = field(default=None, metadata=_DERIVED)
    # What the address needs from the PMA / PMP domains (RieMap ``Page.needs``); set by the generator.
    needs: Dict["AttrDomain", "Need"] = field(default_factory=dict, metadata=_DERIVED)
    secure: bool = False
    # non_secure=1: never promote this physical address to secure with secure_access_probability
    non_secure: int = 0
    resolve_priority: int = 10
    custom_region: Optional[str] = None
    # Relative masked-address derivation (None/defaults => no derivation, existing behavior).
    # The linear address of this entry is derived from another resolved random_addr (derive_from)
    # by applying: new = ((source & derive_and_mask) | derive_or_mask) with derive_not_mask bits
    # flipped relative to the source (XOR semantics). Resolved in generator.handle_derived_random_addr.
    derive_from: Optional[str] = None
    derive_and_mask: int = 0xFFFFFFFFFFFFFFFF
    derive_or_mask: int = 0
    derive_not_mask: int = 0
    # Pin this random_addr to an exact value (skips random generation; reserves the literal).
    fixed_addr: Optional[int] = None
    # type=guest_physical only: the G map whose GPA space it is drawn in (default: the runtime map's).
    gstage: Optional[str] = None


@functools.lru_cache(maxsize=None)
def _derived_random_addr_fields() -> frozenset:
    return frozenset(f.name for f in fields(ParsedRandomAddress) if f.metadata.get("derived"))


@dataclass
class ParsedPageMapping:
    lin_name: str = ""
    phys_name: str = ""
    # Guest-physical handles (virtualized only): a GPA name shared across mappings, and an exact GPA.
    guest_phys_name: str = ""
    guest_phys_addr: Optional[int] = None
    in_private_map: bool = False
    v: bool = True
    v_leaf: bool = True
    v_nonleaf: bool = True
    v_level0: bool = True
    v_level1: bool = True
    v_level2: bool = True
    v_level3: bool = True
    v_level4: bool = True
    v_nonleaf_gnonleaf: bool = True
    v_nonleaf_gleaf: bool = True
    v_leaf_gnonleaf: bool = True
    v_leaf_gleaf: bool = True
    a: Optional[bool] = None
    a_nonleaf: bool = True
    a_nonleaf_gnonleaf: Optional[bool] = None
    a_nonleaf_gleaf: Optional[bool] = None
    a_leaf_gnonleaf: Optional[bool] = None
    a_leaf_gleaf: Optional[bool] = None
    d: Optional[bool] = None
    d_nonleaf: bool = True
    d_nonleaf_gnonleaf: Optional[bool] = None
    d_nonleaf_gleaf: Optional[bool] = None
    d_leaf_gnonleaf: Optional[bool] = None
    d_leaf_gleaf: Optional[bool] = None
    r: bool = True
    r_nonleaf: bool = True
    r_nonleaf_gnonleaf: Optional[bool] = None
    r_nonleaf_gleaf: Optional[bool] = None
    r_leaf_gnonleaf: Optional[bool] = None
    r_leaf_gleaf: Optional[bool] = None
    w: bool = False
    w_nonleaf: Optional[bool] = None
    w_nonleaf_gnonleaf: Optional[bool] = None
    w_nonleaf_gleaf: Optional[bool] = None
    w_leaf_gnonleaf: Optional[bool] = None
    w_leaf_gleaf: Optional[bool] = None
    x: bool = True
    x_nonleaf: Optional[bool] = None
    x_level0: Optional[bool] = None
    x_level1: Optional[bool] = None
    x_level2: Optional[bool] = None
    x_level3: Optional[bool] = None
    x_level4: Optional[bool] = None
    x_nonleaf_gnonleaf: Optional[bool] = None
    x_nonleaf_gleaf: Optional[bool] = None
    x_leaf_gnonleaf: Optional[bool] = None
    x_leaf_gleaf: Optional[bool] = None
    u: Optional[bool] = None
    u_nonleaf: Optional[bool] = None
    u_nonleaf_gnonleaf: Optional[bool] = None
    u_nonleaf_gleaf: Optional[bool] = None
    u_leaf_gnonleaf: Optional[bool] = None
    u_leaf_gleaf: Optional[bool] = None
    u_level0_glevel1: bool = False
    g: bool = False
    g_nonleaf: bool = False
    g_level0: bool = False
    g_level1: bool = False
    g_level2: bool = False
    g_level3: bool = False
    g_level4: bool = False
    g_nonleaf_gnonleaf: bool = False
    g_nonleaf_gleaf: bool = False
    g_leaf_gnonleaf: bool = False
    g_leaf_gleaf: bool = False
    rsw: int = 0
    rsw_level0: int = 0
    rsw_level1: int = 0
    rsw_level2: int = 0
    rsw_level3: int = 0
    rsw_level4: int = 0
    reserved: int = 0
    reserved_level0: int = 0
    reserved_level1: int = 0
    reserved_level2: int = 0
    reserved_level3: int = 0
    reserved_level4: int = 0
    pbmt: Optional[int] = None
    pbmt_nonleaf: Optional[int] = None
    pbmt_level0: Optional[int] = None
    pbmt_level1: Optional[int] = None
    pbmt_level2: Optional[int] = None
    pbmt_level3: Optional[int] = None
    pbmt_level4: Optional[int] = None
    pbmt_nonleaf_gnonleaf: Optional[int] = None
    pbmt_nonleaf_gleaf: Optional[int] = None
    pbmt_leaf_gnonleaf: Optional[int] = None
    pbmt_leaf_gleaf: Optional[int] = None
    # The NAPOT N bit is the one PTE bit whose "unset" and "0" are NOT the same thing: on a
    # 64 KiB page an explicit n=0 means "do not use Svnapot", while unset means "let the
    # generator use Svnapot". These therefore default to None, not 0 -- a 0 default is
    # forwarded to riemap as a deliberate force (``_attrs`` only skips None), which silently
    # cleared N on every 64 KiB page. Every other per-level bit's 0 IS its insignificant
    # value, so those keep their int defaults.
    n: Optional[int] = None
    n_nonleaf: Optional[int] = None
    n_level0: Optional[int] = None
    n_level1: Optional[int] = None
    n_level2: Optional[int] = None
    n_level3: Optional[int] = None
    n_level4: Optional[int] = None
    n_nonleaf_gnonleaf: int = 0
    n_nonleaf_gleaf: int = 0
    n_leaf_gnonleaf: int = 0
    n_leaf_gleaf: int = 0
    secure: bool = False
    page_maps: list[str] = field(default_factory=list)
    pagesizes: list[str] = field(default_factory=list)
    gstage_vs_leaf_pagesizes: list[str] = field(default_factory=list)
    gstage_vs_nonleaf_pagesizes: list[str] = field(default_factory=list)

    _4kb: bool = True
    _64kb: bool = False
    _2mb: bool = False
    _1gb: bool = False
    _512gb: bool = False
    _256tb: bool = False
    _4kbpage: bool = False
    _64kbpage: bool = False
    _2mbpage: bool = False
    _1gbpage: bool = False
    _512gbpage: bool = False
    _256tbpage: bool = False
    final_pagesize: Optional[RV.RiscvPageSizes] = None
    modify_pt: bool = False
    modify_leaf_pt: bool = False
    modify_nonleaf_pt: bool = False
    # ``pma_*`` attribute requests keyed by selector. The generator resolves these and
    # ``pte_pmp`` into ``pte_needs``.
    pte_pma: Dict[PteKey, Dict[str, Any]] = field(default_factory=dict)
    # ``pmp_*`` permissions keyed like ``pte_pma``, values ``pmp_<perm>`` -> 0|1.
    pte_pmp: Dict[PteKey, Dict[str, int]] = field(default_factory=dict)
    # Concrete ``(level, glevel)`` -> what the frame holding those PTEs needs from the PMA / PMP domains.
    pte_needs: Dict[Tuple[Optional[int], Optional[int]], Dict["AttrDomain", "Need"]] = field(default_factory=dict)
    address_size: int = 0x1000
    address_mask: int = 0xFFFFFFFFFFFFF000
    phys_address_size: int = 0x1000
    phys_address_mask: int = 0xFFFFFFFFFFFFF000
    # When lin_name/phys_name is ``random_addr+offset``, OffsetFrom that bare
    # address recipe. A base page_mapping(lin_name=random_addr) SameAs the same
    # recipe; the random_addr owns the window. Tuple is (random_addr name, byte offset).
    lin_addr_link: Optional[tuple[str, int]] = None
    phys_addr_link: Optional[tuple[str, int]] = None
    guest_phys_addr_link: Optional[tuple[str, int]] = None

    # Pinned-address literals as written in the directive (valid iff *_specified below).
    lin_addr: str = ""
    phys_addr: str = ""
    # G-stage leaf/non-leaf pagesizes resolved by randomize_pagesize (two-stage only).
    gstage_vs_leaf_final_pagesize: Optional[RV.RiscvPageSizes] = None
    gstage_vs_nonleaf_final_pagesize: Optional[RV.RiscvPageSizes] = None

    # Internal use members
    resolve_priority: int = 0
    lin_addr_specified: bool = False
    phys_addr_specified: bool = False
    alias: bool = False  # Used to mark if physical address is an alias for another address

    # Set after construction by the parser and the generator. Declared so every instance holds
    # the same keys in the same order, which keeps the instance dicts key-sharing.
    source_line: str = ""
    pagemap_str: str = ""
    gen_time_proc: list = field(default_factory=list)
    gstage_vs_leaf_address_mask: int = 0
    a_level0: Optional[bool] = None
    a_level1: Optional[bool] = None
    a_level2: Optional[bool] = None
    a_level3: Optional[bool] = None
    a_level4: Optional[bool] = None
    d_level0: Optional[bool] = None
    d_level1: Optional[bool] = None
    d_level2: Optional[bool] = None
    d_level3: Optional[bool] = None
    d_level4: Optional[bool] = None
    r_level0: Optional[bool] = None
    r_level1: Optional[bool] = None
    r_level2: Optional[bool] = None
    r_level3: Optional[bool] = None
    r_level4: Optional[bool] = None
    u_level0: Optional[bool] = None
    u_level1: Optional[bool] = None
    u_level2: Optional[bool] = None
    u_level3: Optional[bool] = None
    u_level4: Optional[bool] = None
    w_level0: Optional[bool] = None
    w_level1: Optional[bool] = None
    w_level2: Optional[bool] = None
    w_level3: Optional[bool] = None
    w_level4: Optional[bool] = None


@dataclass
class ParsedPageMap:
    name: str = ""
    mode: str = "testmode"  # sv39/sv48/sv57 (G maps also sv39x4/...), disable, testmode
    stage: str = "first"  # first (vs) or g
    gstage: str = ""  # G map a first-stage map walks through; default the default G map


# dcsr.cause values accepted by ;#debug_block(expect_cause=)
DEBUG_CAUSE_NAMES = {"ebreak": 1, "trigger": 2, "haltreq": 3, "step": 4, "resethaltreq": 5}
# Mode a debug-mode entry came from, as dcsr.v (bit 5) and dcsr.prv (bits 1:0), accepted by ;#debug_block(expect_prv=)
DEBUG_PRV_NAMES = {"u": 0x0, "s": 0x1, "m": 0x3, "vu": 0x20, "vs": 0x21}


@dataclass
class ParsedDebugBlock:
    """One ``;#debug_block()`` body: code the hart runs in debug mode from the debug ROM."""

    name: str
    body_lines: list[str]
    expect_cause: Optional[int] = None  # dcsr.cause the block checks on entry (DEBUG_CAUSE_NAMES)
    expect_prv: Optional[int] = None  # dcsr.v / dcsr.prv the block checks on entry (DEBUG_PRV_NAMES)
    expect_dpc: Optional[str] = None  # label or expression dpc must equal on entry
    expect_trigger: Optional[int] = None  # trigger slot whose hit bit must be set on entry


@dataclass
class ParsedTestHeader:
    priv: str = ""
    env: str = ""
    secure_mode: str = ""
    cpus: str = ""
    hart_ids: str = ""
    paging: str = ""
    paging_g: str = ""
    arch: str = ""
    group: str = ""
    features: str = ""
    mp: str = ""
    mp_mode: str = ""
    opts: str = ""
    user_programmable_pmacfg: str = ""  # Minimum pmacfg entries [0..N) this test needs left free to program itself


@dataclass
class ParsedVectoredInterrupt:
    interrupt_index = {"SSI": 1, "MSI": 3, "STI": 5, "MTI": 7, "SEI": 9, "MEI": 11, "COI": 13}  # static interrupt vector table

    index: int
    name: str
    label: str

    @classmethod
    def from_interrupt_index(cls, label: str, index: int):
        "Returns a instance from an interrupt index"
        for k, v in cls.interrupt_index.items():
            if v == index:
                return cls(index=index, name=k, label=label)
        return cls(index=index, name=f"platform_{index}", label=label)

    @classmethod
    def from_interrupt_name(cls, label: str, name: str):
        "Returns a instance from an interrupt name"
        index = cls.interrupt_index.get(name, None)
        if index is None:
            raise ValueError(f"No interrupt bit named {name}. Supported names are [{', '.join(i for i in cls.interrupt_index)}]")
        return cls(index=index, name=name, label=label)


@dataclass
class ParsedCsrAccess:
    csr_name: str
    priv_mode: str
    csr_id: int
    read_write_set_clear: str
    label: str
    hypervisor: bool
    force_machine_rw: bool = False
    # Extended params for write_subfield, read_subfield, set_bit, clear_bit
    field: Optional[str] = None
    value: Optional[Union[int, str]] = None
    bit: Optional[int] = None


@dataclass
class ParsedTriggerConfig:
    """Parsed ;#trigger_config directive."""

    index: int
    trigger_type: TriggerType  # execute, load, store, load_store, icount, itrigger, etrigger
    addr: str  # symbol or hex literal; empty for icount; tdata2 value for itrigger/etrigger
    action: TriggerAction = TriggerAction.BREAKPOINT
    size: int = 4
    chain: int = 0
    match: TriggerMatch = TriggerMatch.EQUAL  # mcontrol6 match type
    priv_mode: Tuple[str, ...] = ("m", "s", "u", "vs", "vu")  # privilege modes in which trigger is active
    count: int = 0  # icount: instruction count
    pending: int = 0  # icount: pending bit
    trigger_id: int = 0
    csr_ids: Tuple[int, int, int] = (0, 0, 0)  # tselect, tdata1, tdata2


@dataclass
class ParsedTriggerDisable:
    """Parsed ;#trigger_disable directive."""

    index: int
    trigger_id: int = 0


@dataclass
class ParsedTriggerEnable:
    """Parsed ;#trigger_enable directive. Re-enables previously configured trigger."""

    index: int
    trigger_id: int = 0


@dataclass
class ParsedCustomHandler:
    """Parsed ;#custom_handler(NUM, LABEL) for per-discrete_test custom interrupt handler."""

    vector_num: int
    label: str


@dataclass
class ParsedVectorDelegation:
    """Parsed ;#vector_delegation(NUM, MODE). Generators use it to set where each vector is handled."""

    vector_num: int
    delegate_to_supervisor: bool


@dataclass
class ParsedExtIntr:
    """Parsed ;#enable_ext_intr_id(intr=N, ...). Unset fields leave the runtime default."""

    isr: Optional[str] = None
    eiid: Optional[int] = None
    hart: Optional[int] = None
    source_mode: Optional[int] = None
    state: Optional[int] = None
    mode: Optional[str] = None  # "m", "s", or "v" (S-APLIC domain with guest-index routing)


@dataclass
class AiaConfig:
    """APLIC/IMSIC setup requested by ;#enable_ext_intr_id / ;#set_aplic_attr."""

    enabled: bool = False
    guest_imsic: bool = False
    max_irq: int = 1023
    ext_interrupts: dict[int, ParsedExtIntr] = field(default_factory=dict)

    def isr_table_slots(self) -> int:
        "Entries in each trap handler's per-EIID ISR table: every routed source and explicit EIID gets a slot."
        eiids = [intr.eiid for intr in self.ext_interrupts.values() if intr.eiid is not None]
        return max([256, self.max_irq + 1] + [eiid + 1 for eiid in eiids])
