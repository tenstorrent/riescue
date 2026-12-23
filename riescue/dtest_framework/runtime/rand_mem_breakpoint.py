# SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC
# SPDX-License-Identifier: Apache-2.0

"""
Random memory breakpoint feature.

Driven by ``--rand_mem_breakpoint_pct`` / ``--rand_mem_n_triggers`` /
``--rand_mem_max_fires`` against an address pool supplied via one or more
``;#rand_mem_breakpoint_pool(addresses=[label1,label2,...])`` directives in
the test source. Multiple directives accumulate into one pool.

When ``apply()`` rolls true and the pool is non-empty:

  * Samples ``K = min(2*N_eff, len(pool))`` distinct addresses.
  * Registers an ``M_LOADER`` hook that arms N watchpoints (``tselect``/``tdata1``/``tdata2``) at
    indices ``BASE..BASE+N-1`` on ``pool[0..N-1]``; ``pool[N..K-1]`` are spare addresses.
  * Registers a default BREAKPOINT (cause=3) handler that:
      - Finds the firing trigger by its hit bit (``tdata1.hit0``, bit 22; bit 24 for icount) by
        scanning the armed slots. ``xtval`` is not used: it holds the address of the access, which is
        not ``tdata2`` when the access starts below the watched address and crosses it. A BREAKPOINT
        with no hit bit set (an ``ebreak``) fails the test.
      - Records the slot in ``rand_mem_bp_fired_mask`` and disables it, which clears the hit bit.
      - While the re-arm budget (``--rand_mem_max_fires``) lasts and there is a spare address:
        swaps the slot's address with the next spare one and re-enables the slot. The swap keeps
        every address on at most one trigger, and a trigger never gets back the address it fired on.
      - With the budget used up the next fire disables every armed trigger
        (``--rand_mem_breakpoint_pct``) or only the one that fired (``--set_trigger``).
      - Restores ``tselect`` and ``xret``s. ``xepc`` is left untouched, so the faulting load/store
        re-executes; the trigger that fired is disabled or watching another address by then.

Only ``t0``/``t1`` are clobberable per the framework's trap preamble; ``t2``, ``t3`` and ``tselect``
are saved to scratch slots inside ``_rmbp_state_``. With
``save_restore_gprs`` (always on under ``--set_trigger``) the trap entry stashes
the interrupted code's ``t0``/``t1`` and the handler reloads them before ``xret``,
so a fire is invisible to the code it interrupts; without it ``t0``/``t1`` are lost.

Machine-mode tests and ``mstatus.MIE``
--------------------------------------
With BREAKPOINT handled in M-mode, an action=0 trigger does not match in M-mode while
``mstatus.MIE=0`` (Sdtrig re-entrancy rule). A machine-mode test generated with
``--interrupts_disabled`` runs with ``MIE=0``, so the loader hook sets ``MIE`` for it; no interrupt
enable in ``mie`` is touched.

medeleg requirement
-------------------
The handler writes ``tselect``/``tdata1``/``tdata2``, which are M-mode-only
CSRs.  Therefore BREAKPOINT (cause=3) MUST be handled in M-mode — i.e.
``medeleg`` bit 3 must be **clear**.  ``apply()`` enforces this as follows:

  * If the user did NOT supply ``--medeleg`` or ``--deleg_excp_to``
    (``featmgr.medeleg_forced == False``), and the default delegation has
    bit 3 set, ``apply()`` clears it for them and logs an INFO line.
  * If the user explicitly supplied either flag (``medeleg_forced == True``):
    - Bit 3 already clear → proceed.
    - Bit 3 still set → respect the user's choice: ``--rand_mem_breakpoint_pct``
      is disabled for this run with a WARNING, ``--set_trigger`` raises
      :class:`SetTriggerError`.  We refuse to silently override an
      explicit delegation override.

Single-hart only; caller is responsible for skipping in MP (``apply()``
already does so via ``featmgr.num_cpus``).

Conflict avoidance
------------------
If the test already contains any ``;#trigger_config(...)`` directive — from
coretp's ``--test_plan sdtrig`` stimulus, another trigger generator,
or a hand-written ``.s`` test — both sources would program the same trigger
CSR space (indices 4–7 are the only load/store-capable slots in the standard
whisper config). ``--rand_mem_breakpoint_pct`` is then disabled for the run with
a WARNING; ``--set_trigger`` raises :class:`SetTriggerError`, since the run asked
for a fixed number of triggers. Voyager2 does not pick generators that require
``sdtrig`` when ``--set_trigger`` is given, so random runs do not hit the error.

Icount injection (optional)
---------------------------
When ``--rand_mem_inject_icount_pct`` is set, an inner gate is rolled
*after* the master ``--rand_mem_breakpoint_pct`` rolls true. If it also
rolls true, an additional icount trigger is armed on slot 8 (the only
icount-capable slot in the standard whisper config) with a count drawn
randomly from the ``(min, max)`` tuple carried by
``featmgr.rand_mem_icount_density.value`` — see
``RandMemIcountDensity`` in ``riescue.lib.enums``.
The injected icount trigger shares the ``--rand_mem_max_fires`` re-arm
budget with the mcontrol6 watchpoints; on each re-arm the handler picks
the next pre-randomized count from a small inline table. Both fire types
are dispatched by the same cause=3 BREAKPOINT handler, which checks the hit
bit of slot 8 after those of the mcontrol6 slots.

Deterministic trigger count (``--set_trigger``)
-----------------------------------------------
``--set_trigger N`` arms N triggers instead of rolling ``--rand_mem_breakpoint_pct``. N is an upper
bound: fewer are armed (with a warning) when the slots or pools do not allow N. A run in which no
trigger at all can be armed (MP, wysiwyg, sdtrig disabled, a test with its own ``;#trigger_config``,
BREAKPOINT delegated by the user, empty pools) raises :class:`SetTriggerError`. The N triggers are
drawn over the types listed in ``--set_trigger_types``:

  * ``load`` / ``store`` / ``load_store``: watchpoints on slots 4-7 against the
    ``;#rand_mem_breakpoint_pool`` addresses, as above.
  * ``icount``: slot 8, as in the icount injection above, but without the m bit: it counts in
    S/U/VS/VU only (the runtime's own M-mode code would otherwise consume the count). A
    machine-mode test runs no code in those modes, so the trigger is not armed there.
  * ``execute``: breakpoints on slots 0-3 against code labels supplied by
    ``;#rand_code_breakpoint_pool(addresses=[label1,label2,...])`` directives. The handler finds the
    firing slot the same way (hit bit), swaps its ``tdata2`` with a spare label of the code pool and
    re-executes the instruction.

Every armed trigger fires at most once and is then disabled, unless ``--rand_mem_max_fires M`` is
given: the first M fires move the trigger to a spare pool address instead.

At the end of the test, every armed execute breakpoint must have fired (``rand_mem_bp_fired_mask``),
or the test fails: they sit on code the test runs. The load/store watchpoints match the first byte of a
pool address, which random code may never access, and a short S/U test may run fewer instructions than
the icount count, so those are only required to fire with ``;#set_trigger_expect_all_fired`` in the test or
``--set_trigger_expect_all_fired`` on the command line (then
``rand_mem_bp_fired_mask == rand_mem_bp_armed_mask``).
"""

from typing import List, Optional

import riescue.lib.enums as RV
from riescue.dtest_framework.config.featmanager import FeatMgr
from riescue.dtest_framework.lib.sdtrig import (
    TriggerAction,
    TriggerMatch,
    TriggerType,
    build_tdata1_icount,
    build_tdata1_mcontrol6,
)
from riescue.dtest_framework.pool import Pool
from riescue.dtest_framework.runtime.debug_rom import debug_armed_trigger_slots
from riescue.dtest_framework.trap_context import TrapContext
from riescue.lib.rand import RandNum

import logging

log = logging.getLogger(__name__)


# Triggers 4-7 are the load/store-capable slots in the standard whisper config
# (per riescue/dtest_framework/lib/whisper_config_privatecsr.json:316-356 — slots 0-3
# mask out the load/store bits and only support execute, slots 4-7 are the inverse).
# Constrains us to N <= 4 for load/store watchpoints.
_BASE_INDEX = 4
_N_CAP = 4
# Execute-capable slots of the same config (slots 0-3), used by --set_trigger for code breakpoints.
_EXEC_BASE_INDEX = 0
_EXEC_N_CAP = 4
_TRIGGER_TYPES = [TriggerType.LOAD, TriggerType.STORE, TriggerType.LOAD_STORE]
# Under --set_trigger the icount trigger has no m bit: it counts, and so fires, in S/U/VS/VU only,
# where a fire always traps to the M-mode handler (medeleg bit 3 is cleared). M is left out because
# the runtime's own M-mode code (loader, scheduler, trap handlers) would consume the count. A
# machine-mode test runs no S/U/VS/VU code, so the trigger would never fire there and is not armed.
_SET_TRIGGER_ICOUNT_MODES = ("s", "u", "vs", "vu")
_SET_TRIGGER_DATA_TYPES = {"load": TriggerType.LOAD, "store": TriggerType.STORE, "load_store": TriggerType.LOAD_STORE}

# Slot 8 is the only icount-capable slot in the standard whisper config (its
# tdata1 mask 0xf800000007ffffc7 differs from slots 0-7's 0xf800000001c077d{b,c}
# — the wider field accommodates icount's 14-bit count at bits [23:10]).
_ICOUNT_SLOT = 8

# Hit bits the handler scans to find the firing trigger: mcontrol6 hit0 is tdata1 bit 22, the icount
# hit bit is bit 24 (Sdtrig spec).
_MCONTROL6_HIT0_BIT = 22
_ICOUNT_HIT_BIT = 24
_MSTATUS_MIE = 1 << 3

# Handler symbols. ``rand_mem_bp_fired_mask`` / ``rand_mem_bp_armed_mask`` are dwords with bit i set
# for trigger index i; ``rand_mem_bp_fired_slot_<i>`` is the handler arm entered when trigger i fired
# (one label per armed slot, so a simulator log shows which slot each fire belongs to).
FIRED_MASK_LABEL = "rand_mem_bp_fired_mask"
ARMED_MASK_LABEL = "rand_mem_bp_armed_mask"
FIRED_SLOT_LABEL = "rand_mem_bp_fired_slot_"

# How many pre-randomized icount tdata1 values to bake into the handler's data
# block. One is consumed at startup (slot 8 init) and one per re-arm; we provide
# max_fires + 1 with a floor of 2 and a cap of 64 to keep the handler's inline
# data small while still covering reasonable max_fires settings.
_ICOUNT_TABLE_FLOOR = 2
_ICOUNT_TABLE_CAP = 64


# --- icount park mode ---------------------------------------------------------------------------
#
# Every icount coverpoint in the architectural coverage model is gated on
# ``tdata1.type == 3 && tselect == 8``, so none of them sample unless an icount trigger is the
# selected trigger while instructions retire. Directed sdtrig tests establish that state only inside
# a scenario body (each discrete test saves/restores the trigger CSRs around itself), so parking has
# to happen in the M-mode loader to survive for the whole test.
#
# Actions are drawn from the trace actions only. A trace action fire starts/stops/emits trace and
# raises no exception, so the parked trigger is safe with no handler registered -- whereas
# action=breakpoint would raise a BREAKPOINT with nothing to service it, and action=debug_mode needs
# debug-module entry that the framework cannot drive.
_ICOUNT_PARK_ACTIONS = [TriggerAction.TRACE_ON, TriggerAction.TRACE_OFF, TriggerAction.TRACE_NOTIFY]

# Counts near the top of the 14-bit field. The countdown only advances in the enabled privilege
# modes, so a large count keeps fires rare while still exercising the count field's high bins.
_ICOUNT_PARK_COUNT_RANGE = (0x3000, 0x3FFF)

_ICOUNT_PARK_MODES = ("m", "s", "u", "vs", "vu")


def apply_icount_park(featmgr: FeatMgr, pool: Pool, rng: RandNum, icount_slot_claimed: bool = False) -> None:
    """Roll the park gate; if it fires, arm a non-firing icount trigger on slot 8 and leave it selected.

    Independent of ``--rand_mem_breakpoint_pct``: needs no address pool, registers no handler, and
    touches only the icount slot, so it composes with the mcontrol6 watchpoints rather than
    replacing them.

    :param icount_slot_claimed: True when ``apply()`` already armed an injected icount trigger on
        slot 8. That trigger has a live re-arm handler behind it, so it wins and the park stands
        down -- otherwise the park's later loader write would silently overwrite it.
    """
    pct = featmgr.rand_mem_icount_park_pct
    if pct <= 0:
        return
    if not featmgr.feature.is_feature_enabled("sdtrig"):
        log.warning("rand_mem_icount_park_pct is set but sdtrig feature is not enabled in cpuconfig; skipping")
        return
    if icount_slot_claimed:
        log.warning(
            f"rand_mem_icount_park_pct is set but --rand_mem_inject_icount_pct already armed slot {_ICOUNT_SLOT} "
            "with a firing icount trigger and its re-arm handler; skipping the park so the injected "
            "trigger is not overwritten."
        )
        return

    # Only slot 8 matters here, so unlike the watchpoint path this does not have to stand down for
    # every ;#trigger_config -- just for one that already owns slot 8.
    conflicting = [cfg for cfg in pool.get_parsed_trigger_configs() if cfg.index == _ICOUNT_SLOT]
    if conflicting:
        log.warning(f"rand_mem_icount_park_pct is set but the test already programs trigger slot {_ICOUNT_SLOT} " "via ;#trigger_config; skipping the park to avoid a conflict.")
        return
    if _ICOUNT_SLOT in debug_armed_trigger_slots(pool):
        log.warning(f"rand_mem_icount_park_pct is set but a debug block arms trigger slot {_ICOUNT_SLOT} (;#debug_arm, dmode=1); skipping the park to avoid a conflict.")
        return

    if not rng.with_probability_of(pct):
        log.info(f"rand_mem_icount_park: pct roll missed ({pct}%); park disabled this run")
        return

    action = rng.choice(_ICOUNT_PARK_ACTIONS)
    count = rng.randint(*_ICOUNT_PARK_COUNT_RANGE)
    hit = rng.randint(0, 1)
    pending = rng.randint(0, 1)
    # Random non-empty subset of the five modes, so the per-mode enable bits and the multi-mode
    # crosses see more than the all-modes case that ("any",) would always produce.
    n_modes = rng.randint(1, len(_ICOUNT_PARK_MODES))
    priv_mode = tuple(rng.sample(list(_ICOUNT_PARK_MODES), n_modes))

    tdata1 = build_tdata1_icount(count=count, action=action, priv_mode=priv_mode, pending=pending, hit=hit, xlen=featmgr.xlen)
    log.info(f"rand_mem_icount_park: parking slot {_ICOUNT_SLOT} tdata1=0x{tdata1:x} " f"(count={count}, action={action.name}, hit={hit}, pending={pending}, priv={priv_mode})")
    featmgr.register_hook(RV.HookPoint.M_LOADER, _build_icount_park_hook(tdata1))


def _build_icount_park_hook(tdata1: int):
    """Return a Hookable that arms slot 8 and leaves tselect pointing at it."""

    def hook(featmgr: FeatMgr) -> str:
        # tselect is written last so the icount trigger stays the selected trigger for the whole
        # test -- that selection is what the icount coverpoints are gated on.
        return (
            "    # rand_mem_icount_park: park a non-firing icount trigger and leave it selected\n"
            f"    csrwi tselect, {_ICOUNT_SLOT}\n"
            "    csrw  tdata2, x0\n"
            f"    li    t0, 0x{tdata1:x}\n"
            "    csrw  tdata1, t0\n"
            f"    csrwi tselect, {_ICOUNT_SLOT}\n"
        )

    return hook


class SetTriggerError(ValueError):
    """``--set_trigger N`` was given but the test cannot arm any trigger."""


def _set_trigger_unarmable(reason: str) -> SetTriggerError:
    return SetTriggerError(f"--set_trigger: {reason}. No trigger would be armed, so the run is rejected instead of passing without one.")


def apply(featmgr: FeatMgr, pool: Pool, rng: RandNum) -> bool:
    """Roll the pct gate; if it fires, arm N triggers + register the BP handler.

    Under ``--set_trigger N`` there is no roll, and every condition that would leave the test with
    no trigger armed raises :class:`SetTriggerError` instead of standing down with a warning.

    :returns: True if an injected icount trigger was armed on slot 8. The caller passes this to
        ``apply_icount_park`` so the park does not overwrite it -- both write slot 8 in the same
        M_LOADER hook chain, and the later write would win silently.
    """
    pct = featmgr.rand_mem_breakpoint_pct
    set_n = featmgr.set_trigger
    if pct <= 0 and set_n <= 0:
        return False
    flag = "set_trigger" if set_n > 0 else "rand_mem_breakpoint_pct"
    if featmgr.num_cpus > 1:
        if set_n > 0:
            raise _set_trigger_unarmable(f"single-hart only, the test has {featmgr.num_cpus} harts")
        log.warning(f"{flag} is single-hart only; skipping for MP run")
        return False
    if not featmgr.feature.is_feature_enabled("sdtrig"):
        if set_n > 0:
            raise _set_trigger_unarmable("the sdtrig feature is not enabled in the cpuconfig")
        log.warning(f"{flag} is set but sdtrig feature is not enabled in cpuconfig; skipping")
        return False
    if set_n > 0 and featmgr.wysiwyg:
        raise _set_trigger_unarmable("wysiwyg tests have no loader or trap handler to arm and service triggers")

    # Auto-disable if any other source already programs sdtrig triggers via
    # ``;#trigger_config(...)``. This catches coretp's --test_plan sdtrig
    # stimulus, other trigger generators, and any hand-written test
    # that configures triggers directly. They all share the same trigger CSR
    # space (indices 4-7 are the load/store-capable slots), so arming our
    # watchpoints alongside them produces undefined / last-writer-wins
    # behavior. Refuse to silently conflict.
    existing_trigger_configs = pool.get_parsed_trigger_configs()
    if existing_trigger_configs:
        if set_n > 0:
            raise _set_trigger_unarmable(f"the test already programs triggers itself with {len(existing_trigger_configs)} ;#trigger_config directive(s), which use the same trigger slots")
        log.warning(
            f"{flag} is set but the test already has "
            f"{len(existing_trigger_configs)} ;#trigger_config directive(s) "
            "(e.g. from --test_plan sdtrig, the sdtrig_stress plugin, or a "
            "hand-written test). Disabling rand_mem_breakpoint to avoid "
            "trigger CSR conflicts."
        )
        return False

    # A slot a debug block arms (;#debug_arm) has dmode=1 and ignores M-mode writes.
    # --set_trigger arms from slots 0-3 (execute), 4-7 (load/store) and 8 (icount), so the two cannot share the
    # slot space; the probabilistic watchpoints stand down when a debug block holds one of their slots.
    debug_slots = debug_armed_trigger_slots(pool)
    if set_n > 0 and debug_slots:
        raise SetTriggerError(
            f"--set_trigger: debug blocks arm trigger slot(s) {debug_slots} with ;#debug_arm (dmode=1, M-mode writes ignored), " "and --set_trigger uses slots 0-8; do not combine them in one test"
        )
    watch_conflict = [slot for slot in debug_slots if _BASE_INDEX <= slot < _BASE_INDEX + _N_CAP]
    if watch_conflict:
        log.warning(f"rand_mem_breakpoint_pct is set but debug blocks arm trigger slot(s) {watch_conflict} (;#debug_arm), which the watchpoints use. Disabling rand_mem_breakpoint.")
        return False

    # The handler writes tselect/tdata1/tdata2 which are M-mode-only CSRs, so
    # BREAKPOINT (cause=3) must be handled in M-mode (medeleg bit 3 clear).
    #   * If the user did not force medeleg, bit 3 is cleared below (once it is known triggers are armed).
    #   * If the user did force medeleg/deleg_excp_to and bit 3 is still set,
    #     respect their choice: disable the feature for this run, or reject the run under --set_trigger.
    if featmgr.medeleg & (1 << 3) and featmgr.medeleg_forced:
        if set_n > 0:
            raise _set_trigger_unarmable(f"the user-supplied medeleg (0x{featmgr.medeleg:x}) delegates BREAKPOINT (bit 3) to S-mode, but the handler needs the M-mode trigger CSRs; clear bit 3")
        log.warning(
            "rand_mem_breakpoint_pct is set but the user-supplied medeleg "
            f"(0x{featmgr.medeleg:x}) delegates BREAKPOINT (bit 3) to S-mode. "
            "The handler requires M-mode-only CSRs; respecting your medeleg "
            "and disabling the feature for this run. Clear bit 3 to enable."
        )
        return False

    addresses = list(dict.fromkeys(pool.get_parsed_rand_mem_bp_pool()))  # dedupe, preserve order
    code_labels: List[str] = []
    n_exec = 0
    set_icount = False
    if set_n > 0:
        # --set_trigger: no pct roll; draw set_n triggers over the slots the requested types can use.
        for ignored, value in (("rand_mem_breakpoint_pct", pct), ("rand_mem_inject_icount_pct", featmgr.rand_mem_inject_icount_pct), ("rand_mem_n_triggers", featmgr.rand_mem_n_triggers - 1)):
            if value > 0:
                log.warning(f"--{ignored} is ignored with --set_trigger: the trigger count and types come from --set_trigger / --set_trigger_types")
        code_labels = list(dict.fromkeys(pool.get_parsed_rand_code_bp_pool()))
        types = featmgr.set_trigger_types
        data_types = [_SET_TRIGGER_DATA_TYPES[t] for t in types if t in _SET_TRIGGER_DATA_TYPES]
        candidates = ["data"] * (min(_N_CAP, len(addresses)) if data_types else 0)
        candidates += ["execute"] * (min(_EXEC_N_CAP, len(code_labels)) if "execute" in types else 0)
        # The icount trigger counts in S/U/VS/VU only (see _SET_TRIGGER_ICOUNT_MODES); a machine-mode test runs no such code.
        icount_usable = featmgr.priv_mode != RV.RiscvPrivileges.MACHINE
        if "icount" in types and not icount_usable:
            log.warning("set_trigger: the icount trigger is not armed in a machine-mode test: it counts in S/U/VS/VU only and the test runs no code in those modes")
        candidates += ["icount"] * (1 if "icount" in types and icount_usable else 0)
        if not candidates:
            raise _set_trigger_unarmable(
                f"no trigger of types {list(types)} can be armed: {len(addresses)} ;#rand_mem_breakpoint_pool address(es), {len(code_labels)} ;#rand_code_breakpoint_pool label(s), "
                f"test privilege mode {featmgr.priv_mode}"
            )
        if set_n > len(candidates):
            available = f"types={list(types)}, {len(addresses)} data address(es), {len(code_labels)} code label(s)"
            log.warning(f"set_trigger: only {len(candidates)} of the {set_n} requested trigger(s) can be armed ({available})")
        drawn = rng.sample(candidates, min(set_n, len(candidates)))
        n_eff = drawn.count("data")
        n_exec = drawn.count("execute")
        set_icount = "icount" in drawn
    else:
        data_types = _TRIGGER_TYPES
        if not addresses:
            log.warning("rand_mem_breakpoint_pct is set but no ;#rand_mem_breakpoint_pool directive supplied addresses; skipping")
            return False

        if not rng.with_probability_of(pct):
            log.info(f"rand_mem_breakpoint: pct roll missed ({pct}%); feature disabled this run")
            return False

        n_req = max(1, featmgr.rand_mem_n_triggers)
        n_eff = min(n_req, _N_CAP, len(addresses))
        if n_eff < n_req:
            log.warning(f"rand_mem_breakpoint: clamping n_triggers from {n_req} to {n_eff} (cap={_N_CAP}, available={len(addresses)})")
    max_fires = max(0, featmgr.rand_mem_max_fires)
    k = min(2 * n_eff, len(addresses))

    pool_addrs = rng.sample(addresses, k) if k else []
    # Per-trigger random type, baked into tdata1 at apply time. size is written as 0 (any): the field
    # is WARL and may be read-only 0, so a random size could select nothing.
    trigger_types = [rng.choice(data_types) for _ in range(n_eff)]
    tdata1_vals = [
        build_tdata1_mcontrol6(
            trigger_type=trigger_types[i],
            action=TriggerAction.BREAKPOINT,
            size=0,
            chain=0,
            match=TriggerMatch.EQUAL,
            priv_mode=("any",),
            xlen=featmgr.xlen,
        )
        for i in range(n_eff)
    ]

    # Execute breakpoints (--set_trigger only), also size 0 = any: the label may sit on a compressed instruction.
    k_code = min(2 * n_exec, len(code_labels))
    code_pool = rng.sample(code_labels, k_code) if k_code else []
    exec_tdata1 = build_tdata1_mcontrol6(trigger_type=TriggerType.EXECUTE, action=TriggerAction.BREAKPOINT, size=0, chain=0, match=TriggerMatch.EQUAL, priv_mode=("any",), xlen=featmgr.xlen)
    for i in range(n_exec):
        log.info(f"set_trigger: armed index={_EXEC_BASE_INDEX + i} type=execute addr={code_pool[i]}")

    for i in range(n_eff):
        log.info(f"rand_mem_breakpoint: armed index={_BASE_INDEX + i} type={trigger_types[i].value} addr={pool_addrs[i]}")

    if featmgr.medeleg & (1 << 3):
        log.info("rand_mem_breakpoint: clearing medeleg bit 3 so BREAKPOINT (cause=3) " f"is handled in M-mode (was 0x{featmgr.medeleg:x}).")
        featmgr.medeleg &= ~(1 << 3)

    # Optional icount injection — inner gate rolled only because the master
    # gate already rolled true above. Slot 8 is the only icount-capable slot
    # in the standard whisper config, so at most one icount trigger.
    icount_tdata1_vals: List[int] = []
    icount_pct = max(0, featmgr.rand_mem_inject_icount_pct)
    if set_n <= 0 and icount_pct > 0 and _ICOUNT_SLOT in debug_slots:
        log.warning(f"rand_mem_inject_icount_pct is set but a debug block arms trigger slot {_ICOUNT_SLOT} (;#debug_arm); no icount injection this run")
        icount_pct = 0
    if set_icount or (set_n <= 0 and icount_pct > 0 and rng.with_probability_of(icount_pct)):
        density = featmgr.rand_mem_icount_density
        cmin, cmax = density.value
        # Pre-bake (max_fires + 1) random tdata1 values: one for the initial
        # arming + one per allowed re-arm. Floor/cap keeps the inline data
        # block bounded.
        n_icount_vals = max(_ICOUNT_TABLE_FLOOR, min(max_fires + 1, _ICOUNT_TABLE_CAP))
        icount_counts = [rng.randint(cmin, cmax) for _ in range(n_icount_vals)]
        icount_tdata1_vals = [
            build_tdata1_icount(
                count=c,
                action=TriggerAction.BREAKPOINT,
                priv_mode=_SET_TRIGGER_ICOUNT_MODES if set_n > 0 else ("any",),
                xlen=featmgr.xlen,
            )
            for c in icount_counts
        ]
        log.info(
            f"rand_mem_breakpoint: icount injection ENABLED on slot {_ICOUNT_SLOT} " f"(density={density}, range=[{cmin},{cmax}], " f"initial_count={icount_counts[0]}, table_size={n_icount_vals})"
        )
    elif set_n <= 0 and icount_pct > 0:
        log.info(f"rand_mem_breakpoint: icount inner gate missed ({icount_pct}%); icount injection disabled this run")

    # Sdtrig re-entrancy rule: with medeleg[3]=0 an action=0 trigger does not match in M-mode while
    # mstatus.MIE=0. A machine-mode test generated with --interrupts_disabled runs with MIE=0, so the
    # loader sets MIE for it (no interrupt source is enabled in mie by that flag, so none is taken).
    set_mie = featmgr.priv_mode == RV.RiscvPrivileges.MACHINE and not featmgr.interrupts_enabled
    if set_mie:
        log.info(f"{flag}: setting mstatus.MIE in the loader; with MIE=0 the armed triggers would never fire in the machine-mode test")

    armed_slots = [_BASE_INDEX + i for i in range(n_eff)] + [_EXEC_BASE_INDEX + i for i in range(n_exec)] + ([_ICOUNT_SLOT] if icount_tdata1_vals else [])
    featmgr.register_hook(RV.HookPoint.M_LOADER, _build_m_loader_hook(pool_addrs[:n_eff], tdata1_vals, icount_tdata1_vals, code_pool[:n_exec], exec_tdata1, set_mie=set_mie))
    featmgr.register_default_exception_handler(
        cause=3,
        label="rand_mem_bp_handler",
        assembly=_build_handler(n_eff, max_fires, pool_addrs, k, tdata1_vals, icount_tdata1_vals, n_exec, code_pool, exec_tdata1, per_slot_disable=set_n > 0),
    )
    # Only under --set_trigger: with --rand_mem_breakpoint_pct the first fire past the budget disables every trigger.
    # The execute breakpoints sit on code the test runs, so they must always fire. The watchpoints match the first byte
    # of a pool address and the icount count may exceed the S/U instructions a short test runs, so only a test that is
    # known to reach them can require them (;#set_trigger_expect_all_fired / --set_trigger_expect_all_fired).
    if set_n > 0:
        if pool.get_rand_breakpoint_expect_all_fired() or featmgr.set_trigger_expect_all_fired:
            must_fire = armed_slots
        else:
            must_fire = [_EXEC_BASE_INDEX + i for i in range(n_exec)]
        if must_fire:
            log.info(f"{flag}: the test fails at the end unless triggers {must_fire} fired (armed: {armed_slots})")
            featmgr.register_hook(RV.HookPoint.PRE_PASS, _build_expect_fired_hook(sum(1 << slot for slot in must_fire)))

    # Report whether slot 8 now holds an injected icount trigger so the park does not clobber it.
    return bool(icount_tdata1_vals)


def _build_expect_fired_hook(must_fire_mask: int):
    """PRE_PASS hook for ``--set_trigger``: fail the test unless every trigger in *must_fire_mask* fired at least once."""

    def hook(featmgr: FeatMgr) -> str:
        return f"""
    # --set_trigger: triggers 0x{must_fire_mask:x} must have fired
    la    t0, {FIRED_MASK_LABEL}
    ld    t1, 0(t0)
    li    t0, 0x{must_fire_mask:x}
    and   t1, t1, t0
    bne   t0, t1, eot__failed
"""

    return hook


def _build_m_loader_hook(pool_addrs: list, tdata1_vals: list, icount_tdata1_vals: list, exec_labels: Optional[list] = None, exec_tdata1: int = 0, set_mie: bool = False):
    """Return a Hookable that emits initial trigger arming.

    Pool data and counter state live alongside the handler asm (see
    ``_build_handler``) so PC-relative reach from the handler is short.

    When ``icount_tdata1_vals`` is non-empty, the loader additionally arms slot
    ``_ICOUNT_SLOT`` with ``icount_tdata1_vals[0]`` (the rest of the list is
    consumed by the handler on re-arm via the inline ``_rmbp_icount_tdata1_``
    table).

    ``exec_labels`` are code labels armed as execute breakpoints on slots
    ``_EXEC_BASE_INDEX..`` with ``exec_tdata1``. A label is not an assemble-time
    constant, so its address is loaded from a literal emitted next to the arming code.

    ``set_mie`` sets ``mstatus.MIE`` (machine-mode test with interrupts disabled), without which
    the triggers would not match in M-mode.
    """
    exec_labels = exec_labels or []

    def hook(featmgr: FeatMgr) -> str:
        # Use `li` for the address — these come from ;#random_addr / ;#page_mapping
        # which become equates (numeric values), so `la`'s PC-relative offset would
        # overflow once .runtime and .data are far apart in the linker layout.
        arm_block = ["    # rand_mem_breakpoint: arm initial N triggers"]
        for i, (addr, tdata1) in enumerate(zip(pool_addrs, tdata1_vals)):
            arm_block.append(f"    csrwi tselect, {_BASE_INDEX + i}")
            arm_block.append(f"    li    t0, {addr}")
            arm_block.append("    csrw  tdata2, t0")
            arm_block.append(f"    li    t0, 0x{tdata1:x}")
            arm_block.append("    csrw  tdata1, t0")
        if exec_labels:
            arm_block.append("    # set_trigger: arm execute breakpoints on code labels")
            arm_block.append("    j     _rmbp_exec_arm_")
            arm_block.append("    .balign 8")
            arm_block.append("_rmbp_exec_literals_:")
            arm_block.extend(f"    .dword {label}" for label in exec_labels)
            arm_block.append("_rmbp_exec_arm_:")
            arm_block.append("    la    t1, _rmbp_exec_literals_")
            for i in range(len(exec_labels)):
                arm_block.append(f"    csrwi tselect, {_EXEC_BASE_INDEX + i}")
                arm_block.append(f"    ld    t0, {8 * i}(t1)")
                arm_block.append("    csrw  tdata2, t0")
                arm_block.append(f"    li    t0, 0x{exec_tdata1:x}")
                arm_block.append("    csrw  tdata1, t0")
        if icount_tdata1_vals:
            arm_block.append("    # rand_mem_breakpoint: arm icount trigger on slot 8")
            arm_block.append(f"    csrwi tselect, {_ICOUNT_SLOT}")
            # tdata2 is unused for icount; clear it for cleanliness.
            arm_block.append("    csrw  tdata2, x0")
            arm_block.append(f"    li    t0, 0x{icount_tdata1_vals[0]:x}")
            arm_block.append("    csrw  tdata1, t0")
        if set_mie:
            arm_block.append("    # action=0 triggers do not match in M-mode while mstatus.MIE=0 (Sdtrig re-entrancy rule)")
            arm_block.append(f"    csrsi mstatus, 0x{_MSTATUS_MIE:x}")
        return "\n".join(arm_block) + "\n"

    return hook


def _rearm_from_ring(tag: str, state_label: str, ring_label: str, n_spare: int) -> str:
    """Move the selected trigger (disabled, original tdata1 in t3) to the next address of a spare ring.

    The trigger's current address goes into the ring slot it took the new one from, so no two
    triggers ever watch the same address and a trigger never gets its own address back. Clobbers
    t0/t1/t2.
    """
    return f"""\
    la    t0, {state_label}
    ld    t1, 0(t0)               # t1 = ring index (in [0, {n_spare}))
    la    t2, {ring_label}
    slli  t1, t1, 3
    add   t2, t2, t1
    ld    t1, 0(t2)               # t1 = next address
    csrr  t0, tdata2              # the address this trigger fired on
    sd    t0, 0(t2)               # ... goes back into the ring
    # Per Debug Spec: tdata2 is only modified while the trigger is disabled.
    csrw  tdata2, t1
    csrw  tdata1, t3              # re-enable with the original tdata1 (hit=0)
    la    t0, {state_label}
    ld    t1, 0(t0)
    addi  t1, t1, 1
    li    t2, {n_spare}
    blt   t1, t2, _rmbp_{tag}_ring_ok_
    li    t1, 0
_rmbp_{tag}_ring_ok_:
    sd    t1, 0(t0)               # store the advanced ring index
"""


def _build_handler(
    n_eff: int,
    max_fires: int,
    pool_addrs: list,
    k: int,
    tdata1_vals: list,
    icount_tdata1_vals: list,
    n_exec: int = 0,
    code_pool: Optional[list] = None,
    exec_tdata1: int = 0,
    per_slot_disable: bool = False,
):
    """Return a TrapHookable that codegens the re-arm BP handler.

    The state and the address rings are emitted *inline* after the handler's
    ``xret`` (still in the trap handler's ``.runtime`` section) so PC-relative
    ``la`` from the handler reaches them in one ``auipc``+``addi``.

    The firing trigger is identified by its ``hit`` bit: the handler scans ``tdata1`` of every armed
    slot (``hit0``, bit 22, for the mcontrol6 slots; bit 24 for the icount slot), not ``xtval``:
    ``xtval`` is the address of the access, which differs from ``tdata2`` when an access starts below
    the watched address and crosses it. Hardware and Whisper set the hit bit of every trigger that
    matched, so the scan repeats until no armed slot has its hit bit set and each one found is
    serviced. A BREAKPOINT with no hit bit set does not come from these triggers (an ``ebreak``, or a
    trigger armed by someone else) and fails the test instead of re-executing forever.

    Servicing a slot: record it in the fired mask, disable it (which also clears the hit bit), then

      * if the re-arm budget (``max_fires``) is not exhausted and the pool has a spare address, move
        the trigger to the next spare address (see :func:`_rearm_from_ring`) and re-enable it;
      * otherwise leave this slot disabled (``per_slot_disable``, used by ``--set_trigger``) or
        disable every armed slot (``--rand_mem_breakpoint_pct``).

    ``pool_addrs[:n_eff]`` are armed by the loader, ``pool_addrs[n_eff:k]`` are the spare ring. The
    ``n_exec`` execute breakpoints (slots ``_EXEC_BASE_INDEX..``) use ``code_pool`` the same way.
    ``tselect``, ``t2`` and ``t3`` are saved on entry and restored before ``xret``.
    """
    code_pool = code_pool or []
    k_code = len(code_pool)
    assert n_exec == 0 or k_code >= n_exec
    assert k == len(pool_addrs)
    assert len(tdata1_vals) == n_eff
    # apply() guarantees len(icount_tdata1_vals) >= _ICOUNT_TABLE_FLOOR when enabled.
    assert not icount_tdata1_vals or len(icount_tdata1_vals) >= _ICOUNT_TABLE_FLOOR
    icount_enabled = bool(icount_tdata1_vals)
    k_icount = len(icount_tdata1_vals)
    data_spares = pool_addrs[n_eff:]
    code_spares = code_pool[n_exec:]

    data_slots = [_BASE_INDEX + i for i in range(n_eff)]
    exec_slots = [_EXEC_BASE_INDEX + i for i in range(n_exec)]
    armed_mask = sum(1 << slot for slot in data_slots + exec_slots) | ((1 << _ICOUNT_SLOT) if icount_enabled else 0)

    # Unrolled scan: select each armed slot and test its hit bit.
    def scan(slot: int, hit_bit: int) -> list:
        return [f"    csrwi tselect, {slot}", "    csrr  t3, tdata1", f"    srli  t1, t3, {hit_bit}", "    andi  t1, t1, 1", f"    bnez  t1, {FIRED_SLOT_LABEL}{slot}"]

    scan_lines = [line for slot in data_slots + exec_slots for line in scan(slot, _MCONTROL6_HIT0_BIT)]
    if icount_enabled:
        scan_lines += scan(_ICOUNT_SLOT, _ICOUNT_HIT_BIT)
    scan_block = "\n".join(scan_lines)

    # One arm per slot (tselect already points at it): t2 = its bit of the fired mask, t3 = its original tdata1.
    hit_arms = []
    for slot, tdata1 in list(zip(data_slots, tdata1_vals)) + [(slot, exec_tdata1) for slot in exec_slots]:
        hit_arms += [f"{FIRED_SLOT_LABEL}{slot}:", f"    li    t2, 0x{1 << slot:x}", f"    li    t3, 0x{tdata1:x}", f"    j     _rmbp_service_{'data' if slot >= _BASE_INDEX else 'code'}_"]
    if icount_enabled:
        hit_arms += [f"{FIRED_SLOT_LABEL}{_ICOUNT_SLOT}:", f"    li    t2, 0x{1 << _ICOUNT_SLOT:x}", "    j     _rmbp_service_icount_"]
    hit_block = "\n".join(hit_arms)

    exhausted_label = "_rmbp_scan_" if per_slot_disable else "_rmbp_disable_all_"

    def service(tag: str, rearm: str) -> str:
        """Common servicing of the selected slot; ``rearm`` re-enables it (empty: it stays disabled)."""
        budget = (
            f"""\
    ld    t1, 0(t0)               # re-arm budget
    beqz  t1, {exhausted_label}
    addi  t1, t1, -1
    sd    t1, 0(t0)
{rearm}"""
            if rearm
            else ("" if per_slot_disable else f"    ld    t1, 0(t0)               # re-arm budget\n    beqz  t1, {exhausted_label}\n")
        )
        return f"""\
_rmbp_service_{tag}_:
    la    t0, _rmbp_state_
    ld    t1, 48(t0)
    or    t1, t1, t2
    sd    t1, 48(t0)              # fired mask |= this slot
    ld    t1, 40(t0)
    addi  t1, t1, 1
    sd    t1, 40(t0)              # slots serviced in this trap
    csrw  tdata1, x0              # disable the slot; this also clears its hit bit
{budget}    j     _rmbp_scan_
"""

    service_blocks = ""
    if n_eff:
        service_blocks += service("data", _rearm_from_ring("data", "_rmbp_pool_state_", "_rmbp_pool_", len(data_spares)) if data_spares else "")
    if n_exec:
        service_blocks += service("code", _rearm_from_ring("code", "_rmbp_code_state_", "_rmbp_code_pool_", len(code_spares)) if code_spares else "")
    if icount_enabled:
        # Next pre-baked tdata1 (fresh count) from _rmbp_icount_tdata1_; tdata2 is unused for icount.
        service_blocks += service(
            "icount",
            f"""\
    la    t0, _rmbp_icount_state_
    ld    t1, 0(t0)               # t1 = icount_idx (in [0, {k_icount}))
    addi  t3, t1, 1
    li    t2, {k_icount}
    blt   t3, t2, _rmbp_icount_idx_ok_
    li    t3, 0
_rmbp_icount_idx_ok_:
    sd    t3, 0(t0)               # store new icount_idx
    la    t0, _rmbp_icount_tdata1_
    slli  t1, t1, 3
    add   t0, t0, t1
    ld    t3, 0(t0)               # t3 = next pre-baked icount tdata1
    csrw  tdata1, t3              # re-enable with a fresh count
""",
        )

    disable_lines = []
    for slot in data_slots + exec_slots + ([_ICOUNT_SLOT] if icount_enabled else []):
        disable_lines += [f"    csrwi tselect, {slot}", "    csrw  tdata1, x0"]
    disable_all_block = "" if per_slot_disable else "_rmbp_disable_all_:\n" + "\n".join(disable_lines) + "\n    j     _rmbp_exit_\n"

    data_blocks = []
    if data_spares:
        data_blocks += ["_rmbp_pool_state_:", "    .dword 0              # index of the next spare address", "_rmbp_pool_:"]
        data_blocks += [f"    .dword {addr}    # spare[{i}]" for i, addr in enumerate(data_spares)]
    if code_spares:
        data_blocks += ["_rmbp_code_state_:", "    .dword 0              # index of the next spare code label", "_rmbp_code_pool_:"]
        data_blocks += [f"    .dword {label}    # code spare[{i}]" for i, label in enumerate(code_spares)]
    if icount_enabled:
        data_blocks += ["_rmbp_icount_state_:", "    .dword 1              # icount_idx (next re-arm picks tdata1[1]; tdata1[0] armed at startup)", "_rmbp_icount_tdata1_:"]
        data_blocks += [f"    .dword 0x{v:x}    # icount_tdata1[{i}]" for i, v in enumerate(icount_tdata1_vals)]
    data_block = "\n".join(data_blocks)

    def restore_temps(ctx: TrapContext) -> str:
        # The trap entry classified the cause in t0/t1 and this handler used them: give the interrupted
        # code its own values back (the macro is empty unless save_restore_gprs stashed them).
        return "TRAP_RESTORE_DISPATCH_TEMPS_M" if ctx.priv == "machine" else "TRAP_RESTORE_DISPATCH_TEMPS_S"

    def assembly_fn(ctx: TrapContext) -> str:
        fail_label = "test_failed" if ctx.priv == "machine" else "eot__failed"
        return f"""
    # ---- rand_mem_bp_handler ----
    la    t0, _rmbp_state_
    sd    t2, 16(t0)
    sd    t3, 24(t0)
    csrr  t1, tselect
    sd    t1, 32(t0)              # the interrupted code's tselect
    sd    x0, 40(t0)              # slots serviced in this trap

    # Find the firing trigger(s) by hit bit; every serviced slot comes back here.
_rmbp_scan_:
{scan_block}

    # No armed slot has its hit bit set (any more).
    la    t0, _rmbp_state_
    ld    t1, 40(t0)
    beqz  t1, _rmbp_no_hit_
_rmbp_exit_:
    la    t0, _rmbp_state_
    ld    t1, 32(t0)
    csrw  tselect, t1
    ld    t2, 16(t0)
    ld    t3, 24(t0)
    {restore_temps(ctx)}
    {ctx.xret}

_rmbp_no_hit_:
    # BREAKPOINT that none of the armed triggers reports: not ours to service, re-executing would loop.
    j     {fail_label}

{hit_block}

{service_blocks}
{disable_all_block}
    # State and address rings are inlined after xret (still in this section) so the handler's
    # `la` reaches them via short PC-relative offsets.
    .balign 8
_rmbp_state_:
    .dword {max_fires}    # re-arm budget (fires that move the trigger to another address)
    .dword 0              # reserved
    .dword 0              # scratch save: t2
    .dword 0              # scratch save: t3
    .dword 0              # scratch save: tselect
    .dword 0              # slots serviced in the current trap
.globl {FIRED_MASK_LABEL}
{FIRED_MASK_LABEL}:
    .dword 0              # bit i set once trigger i fired
.globl {ARMED_MASK_LABEL}
{ARMED_MASK_LABEL}:
    .dword 0x{armed_mask:x}    # bit i set for every trigger armed by the loader
{data_block}
"""

    return assembly_fn
