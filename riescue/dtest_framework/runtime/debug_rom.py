# SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC
# SPDX-License-Identifier: Apache-2.0

"""
Debug ROM for RiescueD: the code a hart runs in debug mode (RISC-V Debug Spec ch.4).

Every debug-mode entry (halt request, trigger with action=1, ebreak with dcsr.ebreak*, single step)
starts at the ROM entry vector. The entry can happen anywhere in the test, so the ROM is register
transparent: the prologue saves every GPR into the hart's slot of ``debug_gpr_save``, records the
entry in the ``debug_*`` status words and jumps through the ``whereto`` word to the dispatcher, which
picks the next ``;#debug_block()`` body from the block table; ``;#dret`` returns through the
epilogue, which restores the GPRs and executes ``dret`` so the hart resumes at ``dpc``.

:class:`DebugRom` generates the fixed part of the ``.debug_rom`` section (vectors, prologue,
dispatcher, epilogue, fail path, block table) as a runtime module; the :class:`AssemblyWriter`
appends every ``;#debug_block()`` body to the same section inline where it appears in the test file
(GAS concatenates contributions to one section in the order it meets them), using
:meth:`DebugRom.block_open`, :meth:`DebugRom.block_body_line` and :meth:`DebugRom.block_close`.

Debug-mode fetches and accesses are untranslated (M-mode, ``satp`` ignored), so the ROM is linked at
the physical address ``mmap.io.debug_rom.address`` of the cpu config and reaches the status words
through their physical-address equates. The vector offsets come from ``mmap.io.debug_rom.vectors``;
the default layout is::

    base + 0x2F8  whereto     jal to the block dispatcher; a DM-style redirect may patch it
    base + 0x800  entry       every debug-mode entry starts here
    base + 0x808  resume      epilogue: restore the GPRs, then exit
    base + 0x810  exception   exception taken while in debug mode
    base + 0x8CC  exit        the one ``dret`` of the ROM (rv_tester's default ``debug_exit_pc_offset``)
    base + 0x8D0  code        prologue, dispatcher, epilogue, fail path, block table, block bodies

The ``dret`` sits at a fixed offset because a cosim testbench recognises the end of debug mode by
the PC of that instruction (rv_tester ``+debug_exit_pc_offset``, default 0x8CC) rather than by
decoding it. It is the only ``dret`` of the ROM: the fail path also leaves through it.

The ROM's data (GPR save area, status words, block counters) lives in ``.os_data`` by default. With
``mmap.io.debug_rom.data`` (``address``, ``size``) in the cpu config it is placed in its own
``.debug_rom_data`` section at that physical address instead, so that every debug-mode store of the
ROM stays inside the debug module window (a core may give debug-mode accesses outside it different
memory attributes than the same access from M-mode).

One hart only: the status words are shared and updated without atomics, so tests with more than one
cpu are rejected.

Block bodies may use these directives, expanded here (t0/t1 are free inside the ROM, every GPR is
restored by the epilogue):

    ;#debug_arm(type=icount, count=N [, index=N] [, priv=[m,s,u]])     icount trigger, dmode=1, action=debug_mode
    ;#debug_arm(type=execute|load|store|load_store, addr=X [, index=N] [, size=N] [, match=M] [, priv=[...]])   size defaults to 0 (any)
    ;#debug_arm(type=ebreak)                                            dcsr.ebreak{m,s,u,vs,vu}
    ;#debug_arm(type=step)                                              dcsr.step
    ;#debug_disarm(type=<same types> [, index=N])
    ;#debug_skip_dpc([size=4])                                          dpc += size (step over an ebreak)
    (the trigger forms select the slot through ``tselect`` and restore it; they use ``dscratch0`` as a temporary)
    ;#dret                                                              return through the epilogue
    ;#test_failed()                                                     fail the test from debug mode
"""

import re
from dataclasses import dataclass
from typing import Any, Mapping, Optional, Sequence

import riescue.lib.enums as RV
from riescue.dtest_framework.lib.sdtrig import (
    TriggerAction,
    TriggerMatch,
    TriggerType,
    build_tdata1_icount,
    build_tdata1_mcontrol6,
    legal_slots_for,
)
from riescue.dtest_framework.parser import ParsedDebugBlock
from riescue.dtest_framework.runtime.assembly_generator import AssemblyGenerator

DEFAULT_DEBUG_ROM_SIZE = 0x1000

# Shared .os_data words the ROM maintains, in registration order
STATUS_WORDS = (
    "debug_entry_count",
    "debug_last_cause",
    "debug_last_dpc",
    "debug_dispatch_index",
    "debug_cause_mismatch",
    "debug_dpc_mismatch",
    "debug_prv_mismatch",
    "debug_hit_mismatch",
)
# Shared .os_data array holding one 32-register slot per hart, indexed by mhartid
GPR_SAVE_VARIABLE = "debug_gpr_save"
GPR_SAVE_SLOTS = 32
MAX_SAVE_HARTS = 64

# Order in which the dispatcher runs the blocks (--debug_blocks_policy)
BLOCK_POLICIES = ("in_order", "random_order", "pick_one")

DCSR_CAUSE_SHIFT = 6
DCSR_CAUSE_MASK = 0x7
DCSR_PRV_MACHINE = 0x3
DCSR_PRV_MASK = 0x3
DCSR_V_BIT = 1 << 5
DCSR_STEP = 1 << 2
DCSR_EBREAK_BITS = (1 << 15) | (1 << 13) | (1 << 12) | (1 << 17) | (1 << 16)  # ebreakm, ebreaks, ebreaku, ebreakvs, ebreakvu

# Bits the fail path clears so that the dret into test_failed cannot come straight back into debug mode
DCSR_FAIL_CLEAR = DCSR_V_BIT | DCSR_STEP | DCSR_EBREAK_BITS
# Hit bit of a fired trigger in tdata1: mcontrol6.hit0, icount.hit
MCONTROL6_HIT0 = 1 << 22
ICOUNT_HIT = 1 << 24
DATA_SECTION = "debug_rom_data"

VECTOR_NAMES = ("whereto", "entry", "resume", "exception", "exit", "code")

# Directives expanded inside a block body
ARM_DIRECTIVE_RE = re.compile(r"^;#(?P<kind>debug_arm|debug_disarm|debug_skip_dpc)\s*(?:\((?P<args>.*)\))?\s*$")
ARM_TRIGGER_TYPES = {
    "execute": TriggerType.EXECUTE,
    "load": TriggerType.LOAD,
    "store": TriggerType.STORE,
    "load_store": TriggerType.LOAD_STORE,
}
DEFAULT_PRIV = ("m", "s", "u")


@dataclass(frozen=True)
class DebugRomLayout:
    """Byte offsets of the ROM vectors from the ROM base; ``code`` is where the ROM code starts."""

    whereto: int = 0x2F8
    entry: int = 0x800
    resume: int = 0x808
    exception: int = 0x810
    exit: int = 0x8CC
    code: int = 0x8D0

    @classmethod
    def from_config(cls, vectors: Optional[Mapping[str, int]]) -> "DebugRomLayout":
        """Layout from ``mmap.io.debug_rom.vectors``; missing offsets keep the defaults."""
        values = {name: getattr(cls, name) for name in VECTOR_NAMES}
        for name, offset in (vectors or {}).items():
            if name not in values:
                raise ValueError(f"unknown debug ROM vector {name!r}; expected {VECTOR_NAMES}")
            values[name] = int(offset)
        layout = cls(**values)
        layout.validate()
        return layout

    def validate(self) -> None:
        jump_vectors = self.vectors()
        for name, offset in jump_vectors.items():
            if offset % 4:
                raise ValueError(f"debug ROM vector {name} offset 0x{offset:x} is not 4-byte aligned")
        if len(set(jump_vectors.values())) != len(jump_vectors):
            raise ValueError(f"debug ROM vectors overlap: {jump_vectors}")
        # Every jump vector is a jal plus a nop (8 bytes), the exit vector a lone dret (4 bytes); the code area
        # must start past all of them
        if any(offset + self.vector_size(name) > self.code for name, offset in jump_vectors.items()):
            raise ValueError(f"debug ROM code offset 0x{self.code:x} overlaps a vector: {jump_vectors}")

    @staticmethod
    def vector_size(name: str) -> int:
        return 4 if name == "exit" else 8

    def vectors(self) -> dict[str, int]:
        return {"whereto": self.whereto, "entry": self.entry, "resume": self.resume, "exception": self.exception, "exit": self.exit}


DEFAULT_LAYOUT = DebugRomLayout()


def block_label(name: str) -> str:
    return f"debug_block_{name}"


def block_count_word(name: str) -> str:
    """Name of the shared word counting the entries of one block."""
    return f"debug_block_{name}_count"


def gpr_save_element_count(hart_ids: Sequence[int]) -> int:
    """Words of ``debug_gpr_save``: one 32-register slot per mhartid value up to the largest hart id."""
    slots = max(hart_ids) + 1
    if slots > MAX_SAVE_HARTS:
        raise ValueError(f"debug ROM GPR save area supports mhartid values below {MAX_SAVE_HARTS}, got {max(hart_ids)}")
    return slots * GPR_SAVE_SLOTS


def parse_directive_args(args: str) -> dict[str, str]:
    """``key=value, key=[a, b]`` -> {key: value}; bracketed lists keep their text."""
    result: dict[str, str] = {}
    depth = 0
    key = ""
    value = ""
    reading_value = False
    for char in args + ",":
        if char == "[":
            depth += 1
        elif char == "]":
            depth -= 1
        if char == "," and depth == 0:
            if key.strip():
                result[key.strip()] = value.strip()
            key, value, reading_value = "", "", False
        elif char == "=" and not reading_value and depth == 0:
            reading_value = True
        elif reading_value:
            value += char
        else:
            key += char
    return result


def int_arg(args: Mapping[str, str], key: str, default: int) -> int:
    """Integer directive argument (decimal or 0x), ``default`` when absent."""
    return int(args[key], 0) if key in args else default


def parse_priv(text: Optional[str]) -> list[str]:
    if not text:
        return list(DEFAULT_PRIV)
    return [tok.strip() for tok in text.strip("[]").split(",") if tok.strip()]


class DebugRom(AssemblyGenerator):
    """
    Fixed part of the ``.debug_rom`` section: vectors, prologue, block dispatcher, epilogue, fail
    path and block table. Registers the ``debug_*`` status words, one ``debug_block_<name>_count``
    word per block, the GPR save area and the ``DEBUG_ROM_*`` equates.

    Built by :class:`Runtime` when the test has a ``;#debug_block()``. The block bodies themselves are
    written by the :class:`AssemblyWriter` into the same section through :meth:`block_open`,
    :meth:`block_body_line` and :meth:`block_close`; ``;#dret`` jumps to :attr:`EPILOGUE_LABEL` and
    ``;#test_failed()`` to :attr:`FAIL_LABEL`.

    The dispatcher jumps to ``debug_rom_block_table[debug_dispatch_index % N]`` and advances the
    index; ``featmgr.debug_blocks_policy`` fills the table: ``in_order`` (file order), ``random_order``
    (a seed-drawn permutation of all blocks) or ``pick_one`` (one seed-drawn block).
    """

    SECTION_START = '.section .debug_rom, "ax"\n.option push\n.option norvc\n'
    SECTION_END = ".option pop\n"
    EPILOGUE_LABEL = "debug_rom_epilogue"
    FAIL_LABEL = "debug_rom_fail"
    BLOCK_TABLE_LABEL = "debug_rom_block_table"
    TEST_FAILED_LABEL = "test_failed"  # OpSys routine the ;#test_failed() syscall jumps to

    def __init__(self, **kwargs: Any):
        super().__init__(**kwargs)
        if self.featmgr.wysiwyg:
            raise ValueError(";#debug_block() is not supported in wysiwyg mode (no runtime to fail the test through)")
        blocks = self.pool.get_parsed_debug_blocks()
        if not blocks:
            raise ValueError("debug ROM needs at least one ;#debug_block()")
        if self.featmgr.debug_rom_address is None:
            raise ValueError(";#debug_block() needs a debug ROM address: set mmap.io.debug_rom.address in the cpu config")
        if self.featmgr.num_cpus > 1:
            raise ValueError(f";#debug_block() supports one hart, the test has {self.featmgr.num_cpus}: the debug_* status words are shared and updated without atomics")
        policy = self.featmgr.debug_blocks_policy
        if policy not in BLOCK_POLICIES:
            raise ValueError(f"unknown debug block policy {policy!r}; choose from {BLOCK_POLICIES}")
        self.base: int = self.featmgr.debug_rom_address
        self.size: int = self.featmgr.debug_rom_size or DEFAULT_DEBUG_ROM_SIZE
        self.layout = DebugRomLayout.from_config(self.featmgr.debug_rom_vectors)
        if self.size < self.layout.code:
            raise ValueError(f"debug ROM size 0x{self.size:x} is too small: the code starts at offset 0x{self.layout.code:x} (mmap.io.debug_rom.size / vectors)")
        self.blocks: dict[str, ParsedDebugBlock] = {block.name: block for block in blocks}
        self.policy = policy
        self.order: list[str] = self._block_order(blocks, policy)
        self.xlen64 = self.xlen == RV.Xlen.XLEN64
        # ROM-resident words holding ;#debug_arm(addr=) targets, per block (test labels are out of auipc range)
        self._literals: dict[str, list[str]] = {name: [] for name in self.blocks}

        # Trigger slots the blocks arm; the fail path disarms them
        self.armed_slots: list[int] = self._armed_trigger_slots(blocks)

        # ROM data: name -> number of words. The GPR save area has one 32-register slot per mhartid value.
        words: dict[str, int] = {word: 1 for word in STATUS_WORDS}
        words.update({block_count_word(name): 1 for name in self.blocks})
        words[GPR_SAVE_VARIABLE] = gpr_save_element_count(self.variable_manager.hart_ids)
        self.data_words = words
        self.data_base: Optional[int] = self.featmgr.debug_rom_data_address
        if self.data_base is None:
            # Shared .os_data words, reached by their physical-address equates
            for word, count in words.items():
                self.variable_manager.register_shared_variable(word, 0x0, element_count=count)
        else:
            # Own section at mmap.io.debug_rom.data: <word>_pa is the fixed physical address the ROM uses, <word> the
            # address test code uses (the section's linear address; the same value without paging)
            data_size = self.featmgr.debug_rom_data_size or DEFAULT_DEBUG_ROM_SIZE
            needed = sum(words.values()) * self.word_size
            if needed > data_size:
                raise ValueError(f"debug ROM data needs 0x{needed:x} bytes, mmap.io.debug_rom.data.size is 0x{data_size:x}")
            offset = 0
            for word, count in words.items():
                self.register_equate(word, f"{DATA_SECTION} + {offset}")
                self.register_equate(f"{word}_pa", f"0x{self.data_base + offset:016x}")
                offset += count * self.word_size
            self.register_equate("DEBUG_ROM_DATA", f"0x{self.data_base:016x}")

        self.register_equate("DEBUG_ROM_BASE", f"0x{self.base:016x}")
        self.register_equate("DEBUG_ROM_SIZE", f"0x{self.size:016x}")
        for name, addr in self.vector_addresses().items():
            self.register_equate(f"DEBUG_ROM_{name.upper()}", f"0x{addr:016x}")
        self.register_equate("DEBUG_ROM_BLOCKS", str(len(self.order)))

    def _block_order(self, blocks: Sequence[ParsedDebugBlock], policy: str) -> list[str]:
        """Block names in dispatch order; the dispatcher cycles through this table."""
        names = [block.name for block in blocks]
        if policy == "in_order" or len(names) == 1:
            return names
        if policy == "pick_one":
            return [self.rng.choice(names)]
        self.rng.shuffle(names)
        return names

    @property
    def load(self) -> str:
        return "ld" if self.xlen64 else "lw"

    @property
    def store(self) -> str:
        return "sd" if self.xlen64 else "sw"

    @property
    def word_directive(self) -> str:
        return ".dword" if self.xlen64 else ".word"

    @property
    def word_size(self) -> int:
        return 8 if self.xlen64 else 4

    @property
    def word_shift(self) -> int:
        return 3 if self.xlen64 else 2

    @property
    def slot_shift(self) -> int:
        """log2 of the per-hart save slot size (32 words)."""
        return 8 if self.xlen64 else 7

    @property
    def trigger_xlen(self) -> RV.Xlen:
        return RV.Xlen.XLEN64 if self.xlen64 else RV.Xlen.XLEN32

    def vector_addresses(self) -> dict[str, int]:
        """Absolute address of each ROM vector, keyed whereto/entry/resume/exception/exit."""
        return {name: self.base + offset for name, offset in self.layout.vectors().items()}

    def _address(self, reg: str, name: str) -> str:
        """Physical address of one ROM data word (debug-mode accesses are untranslated)."""
        if name not in self.data_words:
            raise ValueError(f"unknown debug ROM data word {name!r}")
        return f"li {reg}, {name}_pa"

    @staticmethod
    def _armed_trigger_slots(blocks: Sequence[ParsedDebugBlock]) -> list[int]:
        """Trigger slots some ``;#debug_arm`` of the test programs, in ascending order."""
        slots: set[int] = set()
        for block in blocks:
            for line in block.body_lines:
                arm = ARM_DIRECTIVE_RE.match(line.strip())
                if arm is None or arm.group("kind") != "debug_arm":
                    continue
                args = parse_directive_args(arm.group("args") or "")
                kind = args.get("type", "")
                if kind == "icount":
                    slots.add(int_arg(args, "index", legal_slots_for(TriggerType.ICOUNT)[0]))
                elif kind in ARM_TRIGGER_TYPES:
                    slots.add(int_arg(args, "index", legal_slots_for(ARM_TRIGGER_TYPES[kind])[0]))
        return sorted(slots)

    def _data_section(self) -> str:
        """The ``.debug_rom_data`` section (only with ``mmap.io.debug_rom.data``), words in equate order."""
        if self.data_base is None:
            return ""
        lines = [f'\n.section .{DATA_SECTION}, "aw"', ".balign 8"]
        for word, count in self.data_words.items():
            lines.append(f"{word}_mem:")
            lines.append(f"    .fill {count}, {self.word_size}, 0")
        return "\n".join(lines) + "\n"

    @staticmethod
    def _vector(offset: int, label: str, instruction: str, pad: bool = True) -> str:
        return f"""
.org 0x{offset:x}
.globl {label}
{label}:
    {instruction}
""" + (
            "    nop\n" if pad else ""
        )

    def _save_slot(self, base_reg: str, scratch_reg: str) -> str:
        """``base_reg`` = this hart's slot of debug_gpr_save; clobbers ``scratch_reg``."""
        return f"""    csrr {scratch_reg}, mhartid
    slli {scratch_reg}, {scratch_reg}, {self.slot_shift}
    {self._address(base_reg, GPR_SAVE_VARIABLE)}
    add {base_reg}, {base_reg}, {scratch_reg}"""

    def _bump_word(self, word: str) -> str:
        """Increment one status word (clobbers t0/t1)."""
        return f"""    {self._address("t1", word)}
    {self.load} t0, 0(t1)
    addi t0, t0, 1
    {self.store} t0, 0(t1)
"""

    def _prologue(self) -> str:
        saves = "\n".join(f"    {self.store} x{reg}, {reg * self.word_size}(t1)" for reg in range(1, 32) if reg not in (5, 6))
        return f"""
debug_rom_prologue:
    csrw dscratch0, t0
    csrw dscratch1, t1
{self._save_slot("t1", "t0")}
{saves}
    csrr t0, dscratch0
    {self.store} t0, {5 * self.word_size}(t1)
    csrr t0, dscratch1
    {self.store} t0, {6 * self.word_size}(t1)
    csrr t0, dcsr
    srli t0, t0, {DCSR_CAUSE_SHIFT}
    andi t0, t0, {DCSR_CAUSE_MASK}
    {self._address("t1", "debug_last_cause")}
    {self.store} t0, 0(t1)
    csrr t0, dpc
    {self._address("t1", "debug_last_dpc")}
    {self.store} t0, 0(t1)
{self._bump_word("debug_entry_count")}    jal zero, debug_rom_whereto
"""

    def _dispatcher(self) -> str:
        """Jump to block_table[debug_dispatch_index % N] and advance the index (t0/t1 only)."""
        n = len(self.order)
        if n > 1:
            select = f"""    li t1, {n}
debug_rom_dispatch_modulo:
    blt t0, t1, debug_rom_dispatch_select
    sub t0, t0, t1
    jal zero, debug_rom_dispatch_modulo
debug_rom_dispatch_select:
"""
        else:
            select = "    li t0, 0\n"
        return f"""
debug_rom_dispatch:
    {self._address("t1", "debug_dispatch_index")}
    {self.load} t0, 0(t1)
    addi t0, t0, 1
    {self.store} t0, 0(t1)
    addi t0, t0, -1
{select}    slli t0, t0, {self.word_shift}
    la t1, {self.BLOCK_TABLE_LABEL}
    add t1, t1, t0
    {self.load} t1, 0(t1)
    jalr zero, t1, 0
"""

    def _epilogue(self) -> str:
        restores = "\n".join(f"    {self.load} x{reg}, {reg * self.word_size}(t1)" for reg in range(1, 32) if reg != 6)
        return f"""
{self.EPILOGUE_LABEL}:
{self._save_slot("t1", "t0")}
{restores}
    {self.load} x6, {6 * self.word_size}(t1)
    jal zero, debug_rom_exit
"""

    def _fail_path(self) -> str:
        """
        Fail the test the way ``;#test_failed()`` does: leave debug mode into M-mode at the OS
        ``test_failed`` routine, so the end-of-test mechanism (and any hook on it) runs as usual
        instead of the ROM writing tohost itself. ``.runtime`` is linked at its physical address, so
        the pointer is usable untranslated.

        ``dcsr.prv`` = M and ``dcsr.v`` = 0 select the mode; ``dcsr.step`` and ``dcsr.ebreak*`` are
        cleared and every trigger slot a block arms is disarmed, otherwise ``test_failed`` would come
        straight back into debug mode. The path leaves through the ROM's one ``dret`` (the exit
        vector), where a cosim testbench detects the end of debug mode.

        An exception in debug mode fails the same way and touches no memory first: the faulting
        access may have been to the ROM's own data.
        """
        disarm = "".join(f"    li t0, {slot}\n    csrw tselect, t0\n    csrw tdata1, zero\n" for slot in self.armed_slots)
        return f"""
{self.FAIL_LABEL}:
    li t0, 0x{DCSR_FAIL_CLEAR:x}
    csrrc zero, dcsr, t0
    li t0, {DCSR_PRV_MACHINE}
    csrrs zero, dcsr, t0
{disarm}    {self.load} t0, debug_rom_test_failed_ptr
    csrw dpc, t0
    jal zero, debug_rom_exit

debug_rom_exception_handler:
    jal zero, {self.FAIL_LABEL}

.balign 8
debug_rom_test_failed_ptr:
    {self.word_directive} {self.TEST_FAILED_LABEL}
"""

    def _block_table(self) -> str:
        entries = "\n".join(f"    {self.word_directive} {block_label(name)}" for name in self.order)
        return f"""
.balign 8
{self.BLOCK_TABLE_LABEL}:
{entries}
"""

    def generate(self) -> str:
        """Vectors and ROM code; the block bodies follow in the test's own section contributions."""
        vectors = [
            (self.layout.whereto, "debug_rom_whereto", "jal zero, debug_rom_dispatch"),
            (self.layout.entry, "debug_rom_entry", "jal zero, debug_rom_prologue"),
            (self.layout.resume, "debug_rom_resume", f"jal zero, {self.EPILOGUE_LABEL}"),
            (self.layout.exception, "debug_rom_exception", "jal zero, debug_rom_exception_handler"),
            (self.layout.exit, "debug_rom_exit", "dret"),
        ]
        parts = ["\n" + self.SECTION_START + ".globl debug_rom_base\ndebug_rom_base:\n"]
        # .org only moves forward, so the vectors go out in address order whatever the layout; the exit vector is the lone dret
        parts.extend(self._vector(offset, label, instruction, pad=label != "debug_rom_exit") for offset, label, instruction in sorted(vectors))
        parts.append(f"\n.org 0x{self.layout.code:x}")
        parts.append(self._prologue())
        parts.append(self._dispatcher())
        parts.append(self._epilogue())
        parts.append(self._fail_path())
        parts.append(self._block_table())
        parts.append(self.SECTION_END)
        parts.append(self._data_section())
        return "".join(parts)

    # ------------------------------------------------------------------ ;#debug_block() bodies (woven by the AssemblyWriter)
    def _block(self, name: str) -> ParsedDebugBlock:
        if name not in self.blocks:
            raise ValueError(f"unknown ;#debug_block(name={name})")
        return self.blocks[name]

    def _fail_unless(self, branch: str, block: ParsedDebugBlock, what: str) -> str:
        """``branch`` (a taken branch = check passed), else bump ``debug_<what>_mismatch`` and fail the test."""
        ok = f"{block_label(block.name)}_{what}_ok"
        return f"""    {branch}, {ok}
{self._bump_word(f"debug_{what}_mismatch")}    jal zero, {self.FAIL_LABEL}
{ok}:
"""

    def _block_entry(self, block: ParsedDebugBlock) -> str:
        """Per-block entry: expected cause / privilege / dpc / trigger hit checks, entry counter (t0/t1 only)."""
        check = ""
        if block.expect_cause is not None:
            check += f"""    {self._address("t1", "debug_last_cause")}
    {self.load} t0, 0(t1)
    li t1, {block.expect_cause}
{self._fail_unless("beq t0, t1", block, "cause")}"""
        if block.expect_prv is not None:
            # dcsr.prv and dcsr.v: the mode the hart was in when it entered debug mode
            check += f"""    csrr t0, dcsr
    andi t0, t0, 0x{DCSR_PRV_MASK | DCSR_V_BIT:x}
    li t1, 0x{block.expect_prv:x}
{self._fail_unless("beq t0, t1", block, "prv")}"""
        if block.expect_dpc is not None:
            literal = self._literal(block.name, block.expect_dpc)
            check += f"""    csrr t0, dpc
    {self.load} t1, {literal}
{self._fail_unless("beq t0, t1", block, "dpc")}"""
        if block.expect_trigger is not None:
            # The trigger that caused the entry reports it in its hit bit; clear it so a later fire shows again
            hit = ICOUNT_HIT if block.expect_trigger in legal_slots_for(TriggerType.ICOUNT) else MCONTROL6_HIT0
            check += f"""    csrr t0, tselect
    csrw dscratch0, t0
    li t0, {block.expect_trigger}
    csrw tselect, t0
    csrr t0, tdata1
    li t1, 0x{hit:x}
    and t0, t0, t1
    csrrc zero, tdata1, t1
    csrr t1, dscratch0
    csrw tselect, t1
{self._fail_unless("bnez t0", block, "hit")}"""
        return check + self._bump_word(block_count_word(block.name))

    def block_open(self, name: str) -> str:
        """Start of a ``;#debug_block()`` body: continue the ``.debug_rom`` section with the block's label and entry code."""
        block = self._block(name)
        label = block_label(name)
        return f"\n{self.SECTION_START}.globl {label}\n{label}:\n{self._block_entry(block)}"

    def block_close(self, name: str) -> str:
        """End of a body: guard the fall-through into the epilogue, then the block's literal pool (never executed)."""
        self._block(name)
        literals = "".join(f"{self._literal_label(name, i)}:\n    {self.word_directive} {expression}\n" for i, expression in enumerate(self._literals[name]))
        if literals:
            literals = ".balign 8\n" + literals
        return f"    jal zero, {self.EPILOGUE_LABEL}\n{literals}{self.SECTION_END}"

    def block_body_line(self, line: str, name: str) -> list[str]:
        """
        Assembly for one body line: ``;#dret`` / ``;#test_failed()`` expand to ROM jumps, ``;#debug_arm`` /
        ``;#debug_disarm`` / ``;#debug_skip_dpc`` to CSR code; everything else passes through.
        """
        block = self._block(name)
        directive = line.strip()
        if directive.startswith(";#dret"):
            return [line, f"    jal zero, {self.EPILOGUE_LABEL}"]
        if directive.startswith(";#test_failed"):
            return [line, f"    jal zero, {self.FAIL_LABEL}"]
        if directive.startswith(";#test_passed"):
            raise ValueError(f";#test_passed() is not allowed inside ;#debug_block(name={name}); end the block with ;#dret and check the debug_* status words from test code")
        arm = ARM_DIRECTIVE_RE.match(directive)
        if arm:
            args = parse_directive_args(arm.group("args") or "")
            kind = arm.group("kind")
            if kind == "debug_arm":
                return [line] + self._arm(args, block)
            if kind == "debug_disarm":
                return [line] + self._disarm(args, block)
            return [line] + self._skip_dpc(args)
        return [line]

    # ------------------------------------------------------------------ body directives
    @staticmethod
    def _csr_set_clear(op: str, csr: str, mask: int) -> list[str]:
        return [f"    li t0, 0x{mask:x}", f"    {op} {csr}, t0"]

    @staticmethod
    def _select_trigger(index: int) -> list[str]:
        """Select slot ``index`` and disarm it; the previous ``tselect`` is kept in ``dscratch0`` for :meth:`_restore_tselect`."""
        return ["    csrr t0, tselect", "    csrw dscratch0, t0", f"    li t0, {index}", "    csrw tselect, t0", "    csrw tdata1, zero"]

    @staticmethod
    def _restore_tselect() -> list[str]:
        return ["    csrr t0, dscratch0", "    csrw tselect, t0"]

    def _literal_label(self, name: str, index: int) -> str:
        return f"{block_label(name)}_literal_{index}"

    def _literal(self, name: str, expression: str) -> str:
        """Label of a ROM word holding ``expression`` (a test label or equate), loaded pc-relative."""
        self._literals[name].append(expression)
        return self._literal_label(name, len(self._literals[name]) - 1)

    def _arm(self, args: Mapping[str, str], block: ParsedDebugBlock) -> list[str]:
        kind = args.get("type", "")
        where = f";#debug_arm in ;#debug_block(name={block.name})"
        if kind == "ebreak":
            return self._csr_set_clear("csrs", "dcsr", DCSR_EBREAK_BITS)
        if kind == "step":
            return self._csr_set_clear("csrs", "dcsr", DCSR_STEP)
        if kind == "icount":
            if "count" not in args:
                raise ValueError(f"{where}: type=icount needs count=")
            index = int_arg(args, "index", legal_slots_for(TriggerType.ICOUNT)[0])
            tdata1 = build_tdata1_icount(int(args["count"], 0), TriggerAction.DEBUG_MODE, parse_priv(args.get("priv")), dmode=1, xlen=self.trigger_xlen)
            return self._select_trigger(index) + [f"    li t0, 0x{tdata1:x}", "    csrw tdata1, t0"] + self._restore_tselect()
        if kind in ARM_TRIGGER_TYPES:
            if "addr" not in args:
                raise ValueError(f"{where}: type={kind} needs addr=")
            trigger_type = ARM_TRIGGER_TYPES[kind]
            index = int_arg(args, "index", legal_slots_for(trigger_type)[0])
            match = TriggerMatch.str_to_enum(args.get("match", "equal"))
            tdata1 = build_tdata1_mcontrol6(trigger_type, TriggerAction.DEBUG_MODE, size=int_arg(args, "size", 0), match=match, priv_mode=parse_priv(args.get("priv")), dmode=1, xlen=self.trigger_xlen)
            literal = self._literal(block.name, args["addr"])
            return self._select_trigger(index) + [f"    {self.load} t0, {literal}", "    csrw tdata2, t0", f"    li t0, 0x{tdata1:x}", "    csrw tdata1, t0"] + self._restore_tselect()
        raise ValueError(f"{where}: unknown type {kind!r}; use ebreak, step, icount, {', '.join(ARM_TRIGGER_TYPES)}")

    def _disarm(self, args: Mapping[str, str], block: ParsedDebugBlock) -> list[str]:
        kind = args.get("type", "")
        if kind == "ebreak":
            return self._csr_set_clear("csrc", "dcsr", DCSR_EBREAK_BITS)
        if kind == "step":
            return self._csr_set_clear("csrc", "dcsr", DCSR_STEP)
        if kind == "icount":
            return self._select_trigger(int_arg(args, "index", legal_slots_for(TriggerType.ICOUNT)[0])) + self._restore_tselect()
        if kind in ARM_TRIGGER_TYPES:
            return self._select_trigger(int_arg(args, "index", legal_slots_for(ARM_TRIGGER_TYPES[kind])[0])) + self._restore_tselect()
        raise ValueError(f";#debug_disarm in ;#debug_block(name={block.name}): unknown type {kind!r}; use ebreak, step, icount, {', '.join(ARM_TRIGGER_TYPES)}")

    @staticmethod
    def _skip_dpc(args: Mapping[str, str]) -> list[str]:
        size = int_arg(args, "size", 4)
        return ["    csrr t0, dpc", f"    addi t0, t0, {size}", "    csrw dpc, t0"]


def debug_armed_trigger_slots(pool) -> list[int]:
    """Trigger slots the test's debug blocks arm with ``;#debug_arm`` (dmode=1), in ascending order.

    A slot armed from debug mode ignores M-mode writes once its ``dmode`` is set, so the runtime trigger features
    (``--rand_mem_breakpoint_pct``, the icount injection and park, ``--set_trigger``, testbench trigger points)
    must not program it.
    """
    return DebugRom._armed_trigger_slots(pool.get_parsed_debug_blocks())
