# SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC
# SPDX-License-Identifier: Apache-2.0

"""
Testbench-provided trigger points.

A testbench that runs the ISS standalone before the real simulation can pick interesting addresses
from that run (PCs, load addresses, store addresses) and hand them to the test. rv_tester does this
with ``+iss_select_num_randpc`` / ``+iss_select_num_randload`` / ``+iss_select_num_randstore``: before the
DUT run it writes one block per hart into its trickbox (contract agreed with the rv_tester owner, version 1):

  * block address: ``base + mhartid * stride``. ``base`` is ``--tb_trigger_points_addr``, default the
    cpuconfig's ``mmap.io.trickbox.address + trigger_points_offset`` (offset default 0x70000, i.e.
    0x9070000, rv_tester ``+trigger_points_addr``); ``stride`` is ``--tb_trigger_points_stride`` (power of
    two, default 0x200, rv_tester ``+trigger_points_stride``).
  * doubleword 0, the header: bits 63:32 magic 0x54524750 ("TRGP"), 31:24 version (1), 23:16 number of
    PCs written, 15:8 loads, 7:0 stores.
  * then 12 fixed positions of three doublewords each (VA, tag, PA), at ``+0x8 + 24 * position``:
    positions 0-3 PCs, 4-7 loads, 8-11 stores. A position past the header's count for its type is unused.
  * VA: the PC of an execute point, the effective address of a load or store.
    tag: bits 1:0 the privilege the hart executed in (0 U, 1 S, 3 M), bit 2 V, bit 3 PTE (the address is
    a page-table access of that instruction, not its own access). PA is for logs only.

``--tb_trigger_pcs N`` / ``--tb_trigger_loads N`` / ``--tb_trigger_stores N`` make the test consume that
block. The M-mode loader reads this hart's block (``mhartid``) and, when the header carries the magic:

  * arms an mcontrol6 trigger with action=breakpoint on the VA of each of the first N PCs (execute slots
    0-3), then of the first N loads and N stores (load/store slots 4-7), enabled only in the privilege mode
    (m / s / u / vs / vu) of the point's tag, so the VA is compared in the mode it was picked in;
  * skips, without arming, a point that is a page-table access (tag PTE), an M-mode point in a test that
    is not machine mode (only the runtime runs there), an M-mode point outside the cpuconfig's DRAM (boot
    ROM code and data, MMRs, the trickbox: code that runs before the loader, or not test stimulus), a point
    inside the runtime's own code or data or inside this block, and any point the header has beyond the N
    requested for its type (more points than trigger slots). Each skipped position p sets bit p of
    ``tb_trigger_points_skipped_mask``;
  * fails the test for a header it cannot use: unknown version, a count above 4, a position the header
    counts that is zero, or a reserved privilege in a tag.

No magic means no block: nothing is armed and the ELF runs unchanged (the standalone ISS pass itself, or
a run without the testbench feature).

The tag is the hart's execution privilege. That is what mcontrol6's m/s/u/vs/vu bits compare, but an
access made with ``mstatus.MPRV`` or a hypervisor load/store (HLV/HSV) translates with another mode, so a
point picked from one is armed with the execution mode and the VA it used.

Every armed trigger is single-shot. The default BREAKPOINT (cause 3) handler finds the trigger(s)
whose ``hit`` bit is set (``tdata1.hit0``, bit 22), records them in ``tb_trigger_points_fired_mask``,
disables them and returns to the same instruction, which re-executes; ``tselect`` and the
interrupted code's ``t0``/``t1`` are restored (``save_restore_gprs`` is turned on by the flags). A
breakpoint that none of these triggers raised fails the test.

Every armed point must fire. The loader records the triggers it armed in
``tb_trigger_points_armed_mask`` (bit i = trigger index i) and the end of test fails unless
``tb_trigger_points_fired_mask`` equals it, so a point the run never reaches does not pass. Each fire
also enters the handler label ``tb_trigger_points_fired_slot_<i>``.

A block that arms nothing fails too: the loader keeps the header it read in ``tb_trigger_points_header``,
and the end of test fails when a header was read but ``tb_trigger_points_armed_mask`` is 0 (every point
skipped, or the header counts none). Otherwise a run whose points all land in the runtime or the boot
ROM would pass without testing anything. Only a run with no block (no magic) passes with nothing armed.

rv_tester picks points from the second half of its standalone ISS run. For riescue runs pass
``+iss_select_ignore=trap,pte`` (and ``+iss_select_priv_mode`` for an S/U test) so it does not pick trap
handler or page-table points; the loader's skips above are the fallback. In a machine-mode test the
runtime (scheduler, end of test) also runs in M-mode, so the default window can land entirely in it; move
the window onto the test body with ``+iss_select_test_stage_pct``.

The ELF carries the base address as the absolute symbol ``tb_trigger_points_block``.

Restrictions, each rejected with a :class:`TbTriggerPointsError` at generation instead of producing
a test that passes without triggers:

  * More than one hart. The blocks are per hart, but the handler state here is not.
  * No ``sdtrig`` feature or no ``mmap.io.trickbox`` in the cpuconfig (and no ``--tb_trigger_points_addr``),
    a wysiwyg test, a test that programs triggers itself (``;#trigger_config``) or has debug blocks arming
    one of the slots (``;#debug_arm``, dmode=1), ``--set_trigger`` / ``--rand_mem_breakpoint_pct`` (same
    trigger slots and handler), or BREAKPOINT delegated to S-mode by the user (the handler writes M-mode
    trigger CSRs; otherwise medeleg bit 3 is cleared here).

In a machine-mode test generated with ``--interrupts_disabled`` the loader sets ``mstatus.MIE``: an
action=0 trigger does not match in M-mode while ``MIE`` is 0. For the same reason a point inside the
runtime's own M-mode trap handling (which runs with ``MIE=0``) cannot fire.
"""

import logging

import riescue.lib.enums as RV
from riescue.dtest_framework.config.featmanager import FeatMgr
from riescue.dtest_framework.lib.sdtrig import (
    EXEC_TRIGGER_SLOTS,
    LOAD_STORE_TRIGGER_SLOTS,
    TRIGGER_POINTS_BLOCK_BYTES,
    TriggerAction,
    TriggerMatch,
    TriggerType,
    build_tdata1_mcontrol6,
)
from riescue.dtest_framework.pool import Pool
from riescue.dtest_framework.runtime.debug_rom import debug_armed_trigger_slots
from riescue.dtest_framework.trap_context import TrapContext

log = logging.getLogger(__name__)

#: Block header: magic in bits 63:32, version in 31:24, then the PC / load / store counts
BLOCK_MAGIC = 0x54524750  # "TRGP"
BLOCK_VERSION = 1
#: Fixed positions per type; positions 0-3 PCs, 4-7 loads, 8-11 stores
POSITIONS_PER_TYPE = 4
POINT_BYTES = 24
BLOCK_BYTES = TRIGGER_POINTS_BLOCK_BYTES
#: Block order of the types and the header bit offset of each count
POSITION_TYPES = (TriggerType.EXECUTE, TriggerType.LOAD, TriggerType.STORE)
_COUNT_SHIFT = {TriggerType.EXECUTE: 16, TriggerType.LOAD: 8, TriggerType.STORE: 0}
#: Point tag: bits 1:0 privilege, bit 2 V, bit 3 page-table access
TAG_PTE = 1 << 3
#: mcontrol6 mode-enable bit for each tag value (priv | V << 2); 0 = reserved (the block is rejected)
TAG_MODE_BITS = (1 << 3, 1 << 4, 0, 1 << 6, 1 << 23, 1 << 24, 0, 0)  # U, S, -, M, VU, VS, -, -
_ALL_MODE_BITS = (1 << 3) | (1 << 4) | (1 << 6) | (1 << 23) | (1 << 24)

HANDLER_LABEL = "tb_trigger_points_handler"
#: Handler state: tselect save, serviced count, fired mask, armed mask (masks: bit i = trigger index i), skipped mask (bit p = position p),
#: the header the loader read (0 = no block)
STATE_LABEL = "tb_trigger_points_state"
FIRED_MASK_LABEL = "tb_trigger_points_fired_mask"
ARMED_MASK_LABEL = "tb_trigger_points_armed_mask"
SKIPPED_MASK_LABEL = "tb_trigger_points_skipped_mask"
HEADER_LABEL = "tb_trigger_points_header"
MODE_TABLE_LABEL = "tb_trigger_points_mode_bits"
#: Absolute ELF symbol holding the base address of the per-hart blocks (hart block = base + mhartid * stride)
BLOCK_SYMBOL = "tb_trigger_points_block"
#: Handler arm entered when trigger i fired, one label per planned slot
FIRED_SLOT_LABEL = "tb_trigger_points_fired_slot_"
_TSELECT_OFFSET, _SERVICED_OFFSET, _FIRED_OFFSET, _ARMED_OFFSET, _SKIPPED_OFFSET, _HEADER_OFFSET = 0, 8, 16, 24, 32, 40
_MCONTROL6_HIT0_BIT = 22


def position_address(block: int, position: int) -> int:
    """Address of the VA doubleword of ``position`` in the block at ``block`` (tag at +8, PA at +16)."""
    return block + 8 + POINT_BYTES * position


def planned_triggers(featmgr: FeatMgr) -> list[tuple[int, int, TriggerType]]:
    """(position, slot, type) for each point the loader may arm: the first N PCs, loads and stores of the block."""
    pcs, loads, stores = featmgr.tb_trigger_pcs, featmgr.tb_trigger_loads, featmgr.tb_trigger_stores
    if pcs > len(EXEC_TRIGGER_SLOTS):
        raise ValueError(f"--tb_trigger_pcs {pcs}: at most {len(EXEC_TRIGGER_SLOTS)} execute trigger slots")
    if loads + stores > len(LOAD_STORE_TRIGGER_SLOTS):
        raise ValueError(f"--tb_trigger_loads {loads} + --tb_trigger_stores {stores}: at most {len(LOAD_STORE_TRIGGER_SLOTS)} load/store trigger slots")
    plan = [(i, EXEC_TRIGGER_SLOTS[i], TriggerType.EXECUTE) for i in range(pcs)]
    plan += [(POSITIONS_PER_TYPE + i, LOAD_STORE_TRIGGER_SLOTS[i], TriggerType.LOAD) for i in range(loads)]
    plan += [(2 * POSITIONS_PER_TYPE + i, LOAD_STORE_TRIGGER_SLOTS[loads + i], TriggerType.STORE) for i in range(stores)]
    return plan


class TbTriggerPointsError(ValueError):
    """``--tb_trigger_*`` was given for a test that cannot arm or match the provided trigger points."""


def apply(featmgr: FeatMgr, pool: Pool) -> bool:
    """Register the loader hook, the BREAKPOINT handler and the end-of-test check when trigger points are requested. Returns True when armed."""
    if featmgr.tb_trigger_pcs + featmgr.tb_trigger_loads + featmgr.tb_trigger_stores <= 0:
        return False
    plan = planned_triggers(featmgr)

    def reject(reason: str) -> TbTriggerPointsError:
        return TbTriggerPointsError(f"--tb_trigger_pcs/_loads/_stores: {reason}. The run is rejected instead of passing without the trigger points.")

    if featmgr.num_cpus > 1:
        raise reject(f"single-hart only, the test has {featmgr.num_cpus} harts (the testbench's blocks are per hart, but the handler state is not)")
    if featmgr.wysiwyg:
        raise reject("wysiwyg tests have no loader or trap handler to arm and service triggers")
    if not featmgr.feature.is_feature_enabled("sdtrig"):
        raise reject("the sdtrig feature is not enabled in the cpuconfig")
    base = featmgr.tb_trigger_points_addr_override if featmgr.tb_trigger_points_addr_override is not None else featmgr.tb_trigger_points_address
    if base is None:
        raise reject("the cpuconfig has no mmap.io.trickbox to read the trigger points from (or give --tb_trigger_points_addr)")
    stride = featmgr.tb_trigger_points_stride
    if stride < BLOCK_BYTES or stride & (stride - 1):
        raise reject(f"--tb_trigger_points_stride 0x{stride:x} must be a power of two of at least 0x{BLOCK_BYTES:x}")
    if pool.get_parsed_trigger_configs():
        raise reject("the test programs triggers itself (;#trigger_config), which uses the same trigger slots")
    debug_slots = debug_armed_trigger_slots(pool)
    if any(slot in debug_slots for _, slot, _ in plan):
        raise reject(f"debug blocks arm trigger slot(s) {debug_slots} with ;#debug_arm (dmode=1, M-mode writes ignored), which the trigger points also use")
    if featmgr.set_trigger > 0 or featmgr.rand_mem_breakpoint_pct > 0:
        raise reject("--set_trigger / --rand_mem_breakpoint_pct use the same trigger slots and BREAKPOINT handler")
    if featmgr.medeleg & (1 << 3):
        if featmgr.medeleg_forced:
            raise reject(f"the user-supplied medeleg (0x{featmgr.medeleg:x}) delegates BREAKPOINT (bit 3) to S-mode, but the handler needs the M-mode trigger CSRs; clear bit 3")
        log.info(f"tb_trigger_points: clearing medeleg bit 3 so BREAKPOINT is handled in M-mode (was 0x{featmgr.medeleg:x})")
        featmgr.medeleg &= ~(1 << 3)

    machine_test = featmgr.priv_mode == RV.RiscvPrivileges.MACHINE
    # Sdtrig re-entrancy rule: with medeleg[3]=0 an action=0 trigger does not match in M-mode while mstatus.MIE=0.
    set_mie = machine_test and not featmgr.interrupts_enabled
    featmgr.register_hook(RV.HookPoint.M_LOADER, _build_m_loader_hook(plan, base, stride, featmgr.xlen, machine_test=machine_test, set_mie=set_mie))
    featmgr.register_default_exception_handler(cause=3, label=HANDLER_LABEL, assembly=_build_handler(plan, base))
    featmgr.register_hook(RV.HookPoint.PRE_PASS, _build_all_fired_check)
    log.info(f"tb_trigger_points: {len(plan)} trigger point(s) read from 0x{base:x} + mhartid * 0x{stride:x}")
    return True


def _build_all_fired_check(featmgr: FeatMgr) -> str:
    """PRE_PASS hook: a block that was read armed at least one trigger, and every trigger the loader armed fired."""
    return f"""
    # tb_trigger_points: a block that was read must have armed something, and every armed point must have fired
    la    t0, {STATE_LABEL}
    ld    t1, {_HEADER_OFFSET}(t0)
    beqz  t1, tb_trigger_points_no_block      # no block (standalone pass): nothing to check
    ld    t1, {_ARMED_OFFSET}(t0)
    beqz  t1, eot__failed                     # a block, but every point was skipped (or it counts none)
tb_trigger_points_no_block:
    ld    t1, {_FIRED_OFFSET}(t0)
    ld    t0, {_ARMED_OFFSET}(t0)
    bne   t0, t1, eot__failed
"""


def _set_bit(offset: int, bit: int, comment: str) -> list[str]:
    """state[offset] |= 1 << bit (t0, t1)."""
    return [
        f"    la    t0, {STATE_LABEL}",
        f"    ld    t1, {offset}(t0)",
        f"    li    t0, 0x{1 << bit:x}",
        "    or    t1, t1, t0",
        f"    la    t0, {STATE_LABEL}",
        f"    sd    t1, {offset}(t0)            # {comment}",
    ]


def _build_m_loader_hook(plan: list[tuple[int, int, TriggerType]], base: int, stride: int, xlen: RV.Xlen, machine_test: bool, set_mie: bool = False):
    planned = {position: (slot, trigger_type) for position, slot, trigger_type in plan}

    def hook(featmgr: FeatMgr) -> str:
        bad = "tb_trigger_points_bad_block"
        done = "tb_trigger_points_done"
        lines = [
            f"    # tb_trigger_points: this hart's block at 0x{base:x} + mhartid * 0x{stride:x} (t2 = block, t3 = header throughout)",
            "    csrr  t1, mhartid",
            f"    slli  t1, t1, {stride.bit_length() - 1}",
            f"    li    t2, 0x{base:x}",
            "    add   t2, t2, t1",
            "    ld    t3, 0(t2)",
            "    srli  t1, t3, 32",
            f"    li    t0, 0x{BLOCK_MAGIC:x}",
            f"    bne   t1, t0, {done}        # no block (standalone pass): arm nothing",
            "    srli  t1, t3, 24",
            "    andi  t1, t1, 0xff",
            f"    li    t0, {BLOCK_VERSION}",
            f"    bne   t1, t0, {bad}         # unknown layout version",
        ]
        for trigger_type in POSITION_TYPES:
            lines += [
                f"    srli  t1, t3, {_COUNT_SHIFT[trigger_type]}",
                "    andi  t1, t1, 0xff",
                f"    li    t0, {POSITIONS_PER_TYPE + 1}",
                f"    bgeu  t1, t0, {bad}         # {trigger_type.value} count above {POSITIONS_PER_TYPE}",
            ]
        lines += [
            f"    la    t0, {STATE_LABEL}",
            f"    sd    t3, {_HEADER_OFFSET}(t0)            # a usable block was read: the end of test requires an armed point",
        ]
        # An M-mode point outside DRAM is boot ROM code or data, an MMR or the trickbox: it runs before the loader arms
        # anything, or is not the test's own access. M-mode does not translate, so its VA is the physical address.
        mem = featmgr.memory
        dram_ranges = sorted((r.start, r.size) for r in (*mem.dram_ranges, *mem.secure_ranges, *mem.pma_fixed_ranges))
        # A point in the runtime's own code or data (loader, trap handler, scheduler, end of test) is not armed: the trap handler
        # runs in M-mode with MIE=0 and never matches, and the other parts are not test stimulus
        skip_ranges = list(featmgr.runtime_address_ranges)
        base_tdata1 = {
            t: build_tdata1_mcontrol6(trigger_type=t, action=TriggerAction.BREAKPOINT, size=0, chain=0, match=TriggerMatch.EQUAL, priv_mode=("any",), xlen=xlen) & ~_ALL_MODE_BITS
            for t in POSITION_TYPES
        }
        for type_index, trigger_type in enumerate(POSITION_TYPES):
            for index in range(POSITIONS_PER_TYPE):
                position = type_index * POSITIONS_PER_TYPE + index
                va, tag = 8 + POINT_BYTES * position, 8 + POINT_BYTES * position + 8
                skip, nxt = f"tb_trigger_points_skip_{position}", f"tb_trigger_points_next_{position}"
                lines += [
                    f"    # position {position}: {trigger_type.value} {index}",
                    f"    srli  t1, t3, {_COUNT_SHIFT[trigger_type]}",
                    "    andi  t1, t1, 0xff",
                    f"    li    t0, {index + 1}",
                    f"    bltu  t1, t0, {nxt}         # the header has no point here",
                ]
                if position not in planned:
                    lines += [f"    j     {skip}                # more points than requested / trigger slots"]
                else:
                    slot, _ = planned[position]
                    lines += [
                        f"    ld    t0, {va}(t2)              # VA",
                        f"    beqz  t0, {bad}         # counted by the header but empty",
                        "    mv    t1, t2",
                        f"    addi  t1, t1, {BLOCK_BYTES}",
                        f"    bltu  t0, t2, tb_trigger_points_out_{position}_block",
                        f"    bltu  t0, t1, {skip}        # inside this block",
                        f"tb_trigger_points_out_{position}_block:",
                    ]
                    for range_index, (start, size) in enumerate(skip_ranges):
                        lines += [
                            f"    li    t1, {start}",
                            f"    bltu  t0, t1, tb_trigger_points_out_{position}_{range_index}",
                            f"    li    t1, {start} + 0x{size:x}",
                            f"    bltu  t0, t1, {skip}        # inside the runtime",
                            f"tb_trigger_points_out_{position}_{range_index}:",
                        ]
                    lines += [
                        f"    ld    t1, {tag}(t2)             # tag",
                        f"    andi  t0, t1, 0x{TAG_PTE:x}",
                        f"    bnez  t0, {skip}        # page-table access",
                    ]
                    if not machine_test:
                        lines += [
                            "    andi  t0, t1, 0x7",
                            "    addi  t0, t0, -3",
                            f"    beqz  t0, {skip}        # M-mode point: only the runtime runs in M-mode here",
                        ]
                    else:
                        in_dram, not_m = f"tb_trigger_points_in_dram_{position}", f"tb_trigger_points_not_m_{position}"
                        lines += [
                            "    andi  t0, t1, 0x7",
                            "    addi  t0, t0, -3",
                            f"    bnez  t0, {not_m}",
                            f"    ld    t0, {va}(t2)              # M-mode point: VA == PA",
                        ]
                        for range_index, (start, size) in enumerate(dram_ranges):
                            out = f"tb_trigger_points_dram_out_{position}_{range_index}"
                            lines += [
                                f"    li    t1, 0x{start:x}",
                                f"    bltu  t0, t1, {out}",
                                f"    li    t1, 0x{start + size:x}",
                                f"    bltu  t0, t1, {in_dram}",
                                f"{out}:",
                            ]
                        lines += [
                            f"    j     {skip}                # outside DRAM: boot ROM, MMR or trickbox",
                            f"{in_dram}:",
                            f"    ld    t1, {tag}(t2)             # tag",
                            f"{not_m}:",
                        ]
                    lines += [
                        "    andi  t1, t1, 0x7",
                        "    slli  t1, t1, 3",
                        f"    la    t0, {MODE_TABLE_LABEL}",
                        "    add   t0, t0, t1",
                        "    ld    t1, 0(t0)                  # mcontrol6 mode bit of the tag",
                        f"    beqz  t1, {bad}         # reserved privilege in the tag",
                        f"    li    t0, 0x{base_tdata1[trigger_type]:x}",
                        "    or    t1, t1, t0                 # tdata1",
                        f"    csrwi tselect, {slot}",
                        "    csrw  tdata1, x0",
                        f"    ld    t0, {va}(t2)",
                        "    csrw  tdata2, t0",
                        "    csrw  tdata1, t1",
                    ]
                    lines += _set_bit(_ARMED_OFFSET, slot, f"armed mask |= trigger {slot}")
                    lines += [f"    j     {nxt}"]
                lines += [f"{skip}:"]
                lines += _set_bit(_SKIPPED_OFFSET, position, f"skipped mask |= position {position}")
                lines += [f"{nxt}:"]
        lines += [
            f"    j     {done}",
            f"{bad}:",
            "    j     eot__failed                # the testbench's block cannot be used",
            f"{done}:",
        ]
        if set_mie:
            lines += ["    # action=0 triggers do not match in M-mode while mstatus.MIE=0 (Sdtrig re-entrancy rule)", "    csrsi mstatus, 0x8"]
        return "\n".join(lines) + "\n"

    return hook


def _build_handler(plan: list[tuple[int, int, TriggerType]], base: int):
    def assembly_fn(ctx: TrapContext) -> str:
        restore = "TRAP_RESTORE_DISPATCH_TEMPS_M" if ctx.priv == "machine" else "TRAP_RESTORE_DISPATCH_TEMPS_S"
        fail_label = "test_failed" if ctx.priv == "machine" else "eot__failed"
        lines = [
            f"    # ---- {HANDLER_LABEL}: disable every trigger that hit and re-execute (t0 = state throughout) ----",
            f"    la    t0, {STATE_LABEL}",
            "    csrr  t1, tselect",
            f"    sd    t1, {_TSELECT_OFFSET}(t0)             # the interrupted code's tselect",
            f"    sd    x0, {_SERVICED_OFFSET}(t0)             # triggers serviced in this trap",
            "tb_trigger_points_scan:",
        ]
        for _, slot, _ in plan:
            lines += [
                f"    csrwi tselect, {slot}",
                "    csrr  t1, tdata1",
                f"    srli  t1, t1, {_MCONTROL6_HIT0_BIT}",
                "    andi  t1, t1, 1",
                f"    bnez  t1, {FIRED_SLOT_LABEL}{slot}",
            ]
        lines += [
            f"    ld    t1, {_SERVICED_OFFSET}(t0)",
            "    bnez  t1, tb_trigger_points_exit",
            f"    j     {fail_label}                # a breakpoint none of the provided trigger points raised",
            "tb_trigger_points_exit:",
            f"    ld    t1, {_TSELECT_OFFSET}(t0)",
            "    csrw  tselect, t1",
            f"    {restore}",
            f"    {ctx.xret}",
        ]
        for _, slot, _ in plan:
            lines += [
                f"{FIRED_SLOT_LABEL}{slot}:",
                "    csrw  tdata1, x0                 # single-shot: this trigger is done (also clears its hit bit)",
                f"    ld    t1, {_FIRED_OFFSET}(t0)",
                f"    ori   t1, t1, 0x{1 << slot:x}",
                f"    sd    t1, {_FIRED_OFFSET}(t0)            # fired mask |= trigger {slot}",
                f"    ld    t1, {_SERVICED_OFFSET}(t0)",
                "    addi  t1, t1, 1",
                f"    sd    t1, {_SERVICED_OFFSET}(t0)",
                "    j     tb_trigger_points_scan",
            ]
        lines += [
            "    # base of the per-hart trigger point blocks, as an ELF symbol for whoever fills them",
            f".globl {BLOCK_SYMBOL}",
            f".set {BLOCK_SYMBOL}, 0x{base:x}",
            "    .balign 8",
            f".globl {STATE_LABEL}",
            f"{STATE_LABEL}:",
            "    .dword 0              # scratch save: tselect",
            "    .dword 0              # triggers serviced in the current trap",
            f".globl {FIRED_MASK_LABEL}",
            f"{FIRED_MASK_LABEL}:",
            "    .dword 0              # bit i set once trigger i fired",
            f".globl {ARMED_MASK_LABEL}",
            f"{ARMED_MASK_LABEL}:",
            "    .dword 0              # bit i set by the loader for every trigger it armed",
            f".globl {SKIPPED_MASK_LABEL}",
            f"{SKIPPED_MASK_LABEL}:",
            "    .dword 0              # bit p set by the loader for a block position p it did not arm",
            f".globl {HEADER_LABEL}",
            f"{HEADER_LABEL}:",
            "    .dword 0              # the header the loader read; 0 = no block",
            f"{MODE_TABLE_LABEL}:      # mcontrol6 mode bit per tag (priv | V << 2), 0 = reserved",
            *[f"    .dword 0x{bits:x}" for bits in TAG_MODE_BITS],
        ]
        return "\n".join(lines) + "\n"

    return assembly_fn
