# SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC
# SPDX-License-Identifier: Apache-2.0

"""Unit tests for the random-memory-breakpoint icount park mode.

``apply_icount_park`` exists so that architectural coverage of icount-gated state is produced by
ordinary random tests: every icount coverpoint is gated on ``tdata1.type == 3 && tselect == 8``, and
a directed scenario cannot establish that beyond its own body because each discrete test saves and
restores the trigger CSRs around itself. The invariants pinned here are the ones that decide whether
the park is both effective (slot 8 selected, correct fields) and safe (cannot raise an exception).
"""

import unittest
from unittest.mock import MagicMock

import riescue.lib.enums as RV
from riescue.dtest_framework.lib.sdtrig import SET_TRIGGER_DEFAULT_TYPES, SET_TRIGGER_TYPES, TriggerAction
from riescue.dtest_framework.runtime.rand_mem_breakpoint import (
    ARMED_MASK_LABEL,
    FIRED_MASK_LABEL,
    FIRED_SLOT_LABEL,
    SetTriggerError,
    _ICOUNT_PARK_ACTIONS,
    _ICOUNT_PARK_COUNT_RANGE,
    _ICOUNT_SLOT,
    apply,
    apply_icount_park,
)
from riescue.dtest_framework.parser import ParsedDebugBlock
from riescue.lib.rand import RandNum

_TRACE_ACTION_VALUES = {TriggerAction.TRACE_ON.value, TriggerAction.TRACE_OFF.value, TriggerAction.TRACE_NOTIFY.value}


def _featmgr(park_pct=100, sdtrig_enabled=True):
    """Minimal FeatMgr stand-in: only the attributes apply_icount_park touches."""
    fm = MagicMock()
    fm.rand_mem_icount_park_pct = park_pct
    fm.xlen = RV.Xlen.XLEN64
    fm.feature.is_feature_enabled.return_value = sdtrig_enabled
    fm.registered = []
    fm.register_hook.side_effect = lambda point, hook: fm.registered.append((point, hook))
    return fm


def _pool(trigger_config_indices=()):
    pool = MagicMock()
    cfgs = []
    for index in trigger_config_indices:
        cfg = MagicMock()
        cfg.index = index
        cfgs.append(cfg)
    pool.get_parsed_trigger_configs.return_value = cfgs
    return pool


def _emitted(fm):
    """Run the registered M_LOADER hook and return its assembly."""
    points = [p for p, _ in fm.registered]
    assert points == [RV.HookPoint.M_LOADER], f"expected one M_LOADER hook, got {points}"
    return fm.registered[0][1](fm)


def _park_tdata1(asm):
    """Pull the parked tdata1 immediate out of the emitted assembly."""
    for line in asm.split("\n"):
        if "li" in line and "t0," in line and "0x" in line:
            return int(line.split("0x")[1].strip(), 16)
    raise AssertionError(f"no tdata1 immediate found in:\n{asm}")


class TestIcountParkGating(unittest.TestCase):
    def test_off_by_default(self):
        fm = _featmgr(park_pct=0)
        apply_icount_park(fm, _pool(), RandNum(seed=1))
        self.assertEqual(fm.registered, [], "pct=0 must register nothing")

    def test_skipped_when_sdtrig_disabled(self):
        fm = _featmgr(park_pct=100, sdtrig_enabled=False)
        apply_icount_park(fm, _pool(), RandNum(seed=1))
        self.assertEqual(fm.registered, [], "must not arm a trigger the cpuconfig does not implement")

    def test_pct_100_always_arms(self):
        for seed in range(8):
            fm = _featmgr(park_pct=100)
            apply_icount_park(fm, _pool(), RandNum(seed=seed))
            self.assertEqual(len(fm.registered), 1, f"seed={seed} must arm at pct=100")

    def test_conflicting_slot8_config_stands_down(self):
        fm = _featmgr(park_pct=100)
        apply_icount_park(fm, _pool(trigger_config_indices=(_ICOUNT_SLOT,)), RandNum(seed=1))
        self.assertEqual(fm.registered, [], "must not fight a ;#trigger_config that already owns slot 8")

    def test_unrelated_trigger_configs_do_not_block(self):
        """Unlike the watchpoint path, the park only owns slot 8, so other slots are none of its business."""
        fm = _featmgr(park_pct=100)
        apply_icount_park(fm, _pool(trigger_config_indices=(0, 1, 4, 5)), RandNum(seed=1))
        self.assertEqual(len(fm.registered), 1, "configs on other slots must not disable the park")

    def test_independent_of_watchpoint_gate(self):
        """The park must not consult rand_mem_breakpoint_pct -- that is the point of a separate gate."""
        fm = _featmgr(park_pct=100)
        fm.rand_mem_breakpoint_pct = 0
        apply_icount_park(fm, _pool(), RandNum(seed=1))
        self.assertEqual(len(fm.registered), 1, "park must fire with the watchpoint feature fully off")

    def test_stands_down_when_inject_already_claimed_the_slot(self):
        """--rand_mem_inject_icount_pct arms slot 8 with a live re-arm handler; the park must not clobber it."""
        fm = _featmgr(park_pct=100)
        apply_icount_park(fm, _pool(), RandNum(seed=1), icount_slot_claimed=True)
        self.assertEqual(fm.registered, [], "park must yield to an injected icount trigger")

    def test_parks_when_inject_did_not_claim_the_slot(self):
        fm = _featmgr(park_pct=100)
        apply_icount_park(fm, _pool(), RandNum(seed=1), icount_slot_claimed=False)
        self.assertEqual(len(fm.registered), 1, "park must proceed when the slot is free")


class TestApplyReportsIcountSlotClaim(unittest.TestCase):
    """apply() must report whether it put an injected icount trigger on slot 8.

    The park reads that flag to decide whether to stand down, so a wrong answer here means either a
    silently clobbered injected trigger or a park that never happens.
    """

    @staticmethod
    def _watchpoint_featmgr(inject_pct):
        fm = MagicMock()
        fm.rand_mem_breakpoint_pct = 100
        fm.set_trigger = 0
        fm.num_cpus = 1
        fm.xlen = RV.Xlen.XLEN64
        fm.feature.is_feature_enabled.return_value = True
        fm.rand_mem_n_triggers = 1
        fm.rand_mem_max_fires = 2
        fm.rand_mem_inject_icount_pct = inject_pct
        fm.rand_mem_icount_density = RV.RandMemIcountDensity.MODERATE
        fm.medeleg = 0
        fm.medeleg_forced = False
        fm.registered = []
        fm.register_hook.side_effect = lambda point, hook: fm.registered.append((point, hook))
        return fm

    @staticmethod
    def _watchpoint_pool():
        pool = MagicMock()
        pool.get_parsed_trigger_configs.return_value = []
        pool.get_parsed_rand_mem_bp_pool.return_value = ["watch_a", "watch_b"]
        return pool

    def test_returns_false_when_off(self):
        fm = self._watchpoint_featmgr(inject_pct=0)
        fm.rand_mem_breakpoint_pct = 0
        self.assertIs(apply(fm, self._watchpoint_pool(), RandNum(seed=1)), False)

    def test_returns_false_without_icount_injection(self):
        fm = self._watchpoint_featmgr(inject_pct=0)
        self.assertIs(apply(fm, self._watchpoint_pool(), RandNum(seed=1)), False)

    def test_returns_true_with_icount_injection(self):
        fm = self._watchpoint_featmgr(inject_pct=100)
        self.assertIs(apply(fm, self._watchpoint_pool(), RandNum(seed=1)), True)


class TestIcountParkEmission(unittest.TestCase):
    def test_tselect_written_last_so_slot8_stays_selected(self):
        fm = _featmgr()
        apply_icount_park(fm, _pool(), RandNum(seed=3))
        asm = _emitted(fm)
        csr_writes = [ln.strip() for ln in asm.split("\n") if "csrw" in ln]
        self.assertTrue(csr_writes, "expected CSR writes")
        self.assertIn(f"tselect, {_ICOUNT_SLOT}", csr_writes[-1], f"last CSR write must select slot {_ICOUNT_SLOT}, got {csr_writes[-1]!r}")

    def test_parked_trigger_is_icount_type(self):
        for seed in range(8):
            fm = _featmgr()
            apply_icount_park(fm, _pool(), RandNum(seed=seed))
            tdata1 = _park_tdata1(_emitted(fm))
            self.assertEqual((tdata1 >> 60) & 0xF, 3, f"seed={seed}: type must be icount")

    def test_action_is_always_a_trace_action(self):
        """A breakpoint or debug-mode action would fire into a handler that does not exist."""
        for seed in range(32):
            fm = _featmgr()
            apply_icount_park(fm, _pool(), RandNum(seed=seed))
            tdata1 = _park_tdata1(_emitted(fm))
            self.assertIn(tdata1 & 0x3F, _TRACE_ACTION_VALUES, f"seed={seed}: action must be a trace action")

    def test_count_stays_in_the_high_range(self):
        lo, hi = _ICOUNT_PARK_COUNT_RANGE
        for seed in range(16):
            fm = _featmgr()
            apply_icount_park(fm, _pool(), RandNum(seed=seed))
            count = (_park_tdata1(_emitted(fm)) >> 10) & 0x3FFF
            self.assertGreaterEqual(count, lo, f"seed={seed}: count below range")
            self.assertLessEqual(count, hi, f"seed={seed}: count above range")

    def test_at_least_one_priv_mode_is_always_enabled(self):
        """A park with no mode enabled never counts, so it would sample nothing useful."""
        for seed in range(32):
            fm = _featmgr()
            apply_icount_park(fm, _pool(), RandNum(seed=seed))
            tdata1 = _park_tdata1(_emitted(fm))
            bits = [(tdata1 >> b) & 1 for b in (9, 7, 6, 26, 25)]  # m, s, u, vs, vu
            self.assertGreater(sum(bits), 0, f"seed={seed}: no privilege mode enabled")

    def test_fields_vary_across_seeds(self):
        """Randomization has to actually move, or the park contributes one bin instead of many."""
        seen = set()
        for seed in range(40):
            fm = _featmgr()
            apply_icount_park(fm, _pool(), RandNum(seed=seed))
            tdata1 = _park_tdata1(_emitted(fm))
            seen.add((tdata1 & 0x3F, (tdata1 >> 24) & 1, (tdata1 >> 8) & 1, tuple((tdata1 >> b) & 1 for b in (9, 7, 6, 26, 25))))
        self.assertGreater(len(seen), 10, f"expected varied (action, hit, pending, priv) combinations, got {len(seen)}")

    def test_both_polarities_of_hit_and_pending_appear(self):
        hits, pendings = set(), set()
        for seed in range(40):
            fm = _featmgr()
            apply_icount_park(fm, _pool(), RandNum(seed=seed))
            tdata1 = _park_tdata1(_emitted(fm))
            hits.add((tdata1 >> 24) & 1)
            pendings.add((tdata1 >> 8) & 1)
        self.assertEqual(hits, {0, 1}, "hit must be randomized over both values")
        self.assertEqual(pendings, {0, 1}, "pending must be randomized over both values")

    def test_every_priv_mode_gets_exercised_across_seeds(self):
        enabled_somewhere = set()
        for seed in range(60):
            fm = _featmgr()
            apply_icount_park(fm, _pool(), RandNum(seed=seed))
            tdata1 = _park_tdata1(_emitted(fm))
            for name, bit in [("m", 9), ("s", 7), ("u", 6), ("vs", 26), ("vu", 25)]:
                if (tdata1 >> bit) & 1:
                    enabled_somewhere.add(name)
        self.assertEqual(enabled_somewhere, {"m", "s", "u", "vs", "vu"}, "every mode should appear over a seed sweep")

    def test_tdata2_cleared(self):
        """icount does not use tdata2; clearing it also feeds the tdata2==0 coverage bin."""
        fm = _featmgr()
        apply_icount_park(fm, _pool(), RandNum(seed=5))
        self.assertIn("csrw  tdata2, x0", _emitted(fm))

    def test_park_actions_list_excludes_exception_raising_actions(self):
        self.assertNotIn(TriggerAction.BREAKPOINT, _ICOUNT_PARK_ACTIONS)
        self.assertNotIn(TriggerAction.DEBUG_MODE, _ICOUNT_PARK_ACTIONS)


def _debug_pool(pool, *arm_lines):
    """``pool`` with one debug block whose body holds ``arm_lines``."""
    pool.get_parsed_debug_blocks.return_value = [ParsedDebugBlock(name="b", body_lines=list(arm_lines) + [";#dret"])]
    return pool


class TestDebugBlockSlotConflicts(unittest.TestCase):
    """A slot a debug block arms (;#debug_arm, dmode=1) ignores M-mode writes: the runtime features stay off it."""

    def _watch(self, inject_pct=0):
        fm = TestApplyReportsIcountSlotClaim._watchpoint_featmgr(inject_pct)
        pool = TestApplyReportsIcountSlotClaim._watchpoint_pool()
        return fm, pool

    def test_watchpoints_disabled_when_a_debug_block_arms_a_watchpoint_slot(self):
        fm, pool = self._watch()
        _debug_pool(pool, ";#debug_arm(type=load, addr=x, index=7)")
        with self.assertLogs("riescue.dtest_framework.runtime.rand_mem_breakpoint", level="WARNING") as logs:
            self.assertIs(apply(fm, pool, RandNum(seed=1)), False)
        self.assertEqual(fm.registered, [])
        self.assertIn("[7]", "\n".join(logs.output))

    def test_execute_slot_does_not_conflict(self):
        fm, pool = self._watch()
        _debug_pool(pool, ";#debug_arm(type=execute, addr=x, index=3)")
        apply(fm, pool, RandNum(seed=1))
        self.assertIn(RV.HookPoint.M_LOADER, [point for point, _ in fm.registered])

    def test_no_icount_injection_on_a_debug_icount_slot(self):
        fm, pool = self._watch(inject_pct=100)
        _debug_pool(pool, f";#debug_arm(type=icount, count=5, index={_ICOUNT_SLOT})")
        self.assertIs(apply(fm, pool, RandNum(seed=1)), False, "watchpoints armed, icount not injected")
        self.assertIn(RV.HookPoint.M_LOADER, [point for point, _ in fm.registered])

    def test_park_skipped_on_a_debug_icount_slot(self):
        fm = _featmgr()
        pool = _debug_pool(_pool(), f";#debug_arm(type=icount, count=5, index={_ICOUNT_SLOT})")
        apply_icount_park(fm, pool, RandNum(seed=1))
        self.assertEqual(fm.registered, [])


class TestSetTrigger(unittest.TestCase):
    """``--set_trigger N``: N triggers armed with no probability roll, drawn over the requested types."""

    DATA = ["watch_a", "watch_b", "watch_c", "watch_d", "watch_e"]
    CODE = ["code_a", "code_b", "code_c", "code_d", "code_e", "code_f"]

    def _featmgr(self, n, types=SET_TRIGGER_DEFAULT_TYPES, priv=RV.RiscvPrivileges.SUPER, max_fires=0, pct=0):
        fm = MagicMock()
        fm.rand_mem_breakpoint_pct = pct
        fm.set_trigger = n
        fm.set_trigger_types = tuple(types)
        fm.set_trigger_expect_all_fired = False
        fm.priv_mode = priv
        fm.num_cpus = 1
        fm.wysiwyg = False
        fm.interrupts_enabled = True
        fm.xlen = RV.Xlen.XLEN64
        fm.feature.is_feature_enabled.return_value = True
        fm.rand_mem_n_triggers = 1
        fm.rand_mem_max_fires = max_fires
        fm.rand_mem_inject_icount_pct = 0
        fm.rand_mem_icount_density = RV.RandMemIcountDensity.MODERATE
        fm.medeleg = 1 << 3
        fm.medeleg_forced = False
        fm.registered = []
        fm.handlers = []
        fm.register_hook.side_effect = lambda point, hook: fm.registered.append((point, hook))
        fm.register_default_exception_handler.side_effect = lambda cause, label, assembly: fm.handlers.append((cause, label, assembly))
        return fm

    def _pool(self, data=None, code=None, trigger_configs=0, expect_all_fired=False):
        pool = MagicMock()
        pool.get_parsed_trigger_configs.return_value = [MagicMock() for _ in range(trigger_configs)]
        pool.get_parsed_rand_mem_bp_pool.return_value = list(self.DATA if data is None else data)
        pool.get_parsed_rand_code_bp_pool.return_value = list(self.CODE if code is None else code)
        pool.get_rand_breakpoint_expect_all_fired.return_value = expect_all_fired
        return pool

    @staticmethod
    def _loader(fm):
        hooks = [hook for point, hook in fm.registered if point == RV.HookPoint.M_LOADER]
        assert len(hooks) == 1, fm.registered
        return hooks[0](fm)

    def _armed_slots(self, fm):
        """Trigger indices the loader arms (a tdata1 write that is not a clear)."""
        slots, selected = [], None
        for line in self._loader(fm).split("\n"):
            words = line.replace(",", " ").split()
            if words[:2] == ["csrwi", "tselect"]:
                selected = int(words[2])
            elif words[:3] == ["csrw", "tdata1", "t0"]:
                slots.append(selected)
        return slots

    def _loader_tdata1(self, fm):
        """tdata1 values the loader writes, in order."""
        lines = self._loader(fm).split("\n")
        return [int(lines[i - 1].split("0x")[1], 16) for i, line in enumerate(lines) if line.split() == ["csrw", "tdata1,", "t0"]]

    def _handler(self, fm):
        from riescue.dtest_framework.trap_context import MACHINE_CTX

        self.assertEqual([(cause, label) for cause, label, _ in fm.handlers], [(3, "rand_mem_bp_handler")])
        return fm.handlers[0][2](MACHINE_CTX)

    @staticmethod
    def _dwords(handler, label):
        """Operands of the ``.dword`` lines that directly follow ``label:``."""
        values = []
        for line in handler.split(f"\n{label}:\n", 1)[1].split("\n"):
            words = line.split()
            if words[:1] != [".dword"]:
                break
            values.append(words[1])
        return values

    def test_off_registers_nothing(self):
        fm = self._featmgr(0)
        self.assertIs(apply(fm, self._pool(), RandNum(seed=1)), False)
        self.assertEqual((fm.registered, fm.handlers), ([], []))

    def test_types_constants(self):
        self.assertEqual(sorted(SET_TRIGGER_DEFAULT_TYPES), sorted(t for t in SET_TRIGGER_TYPES if t != "execute"))

    def test_arms_exactly_n_for_every_seed(self):
        """No probability roll: every seed arms N triggers, on slots legal for the drawn types."""
        for n in range(1, 10):
            for seed in range(6):
                fm = self._featmgr(n, types=SET_TRIGGER_TYPES)
                apply(fm, self._pool(), RandNum(seed=seed))
                slots = self._armed_slots(fm)
                self.assertEqual(len(slots), n, f"n={n} seed={seed}: {slots}")
                self.assertEqual(len(set(slots)), n, f"n={n} seed={seed}: a slot was armed twice: {slots}")
                self.assertTrue(set(slots) <= set(range(9)))

    def test_all_nine_slots(self):
        fm = self._featmgr(9, types=SET_TRIGGER_TYPES)
        self.assertIs(apply(fm, self._pool(), RandNum(seed=1)), True, "slot 8 holds an icount trigger")
        self.assertEqual(sorted(self._armed_slots(fm)), list(range(9)))

    def test_default_types_exclude_execute(self):
        fm = self._featmgr(9)
        with self.assertLogs("riescue.dtest_framework.runtime.rand_mem_breakpoint", level="WARNING") as logs:
            apply(fm, self._pool(), RandNum(seed=1))
        self.assertTrue(any("only 5 of the 9 requested" in line for line in logs.output), logs.output)
        self.assertEqual(sorted(self._armed_slots(fm)), [4, 5, 6, 7, 8], "4 watchpoints + icount")
        self.assertNotIn("_rmbp_code_pool_", self._handler(fm))

    def test_types_restrict_the_slots(self):
        for types, expected in ((("execute",), [0, 1, 2, 3]), (("load",), [4, 5, 6, 7]), (("icount",), [8]), (("execute", "icount"), [0, 1, 2, 3, 8])):
            fm = self._featmgr(9, types=types)
            apply(fm, self._pool(), RandNum(seed=2))
            self.assertEqual(sorted(self._armed_slots(fm)), expected, f"types={types}")

    def test_pools_bound_the_count(self):
        fm = self._featmgr(9, types=("execute", "store"))
        apply(fm, self._pool(data=["only_one"], code=["code_a", "code_b"]), RandNum(seed=1))
        self.assertEqual(sorted(self._armed_slots(fm)), [0, 1, 4])

    # ---- a run that cannot arm any trigger is rejected, not passed without one
    def _assert_rejected(self, fm, pool, message):
        with self.assertRaises(SetTriggerError) as raised:
            apply(fm, pool, RandNum(seed=1))
        self.assertIn(message, str(raised.exception))
        self.assertEqual((fm.registered, fm.handlers), ([], []))

    def test_rejects_empty_pools(self):
        self._assert_rejected(self._featmgr(3, types=("execute",)), self._pool(code=[]), "no trigger of types ['execute'] can be armed")
        self._assert_rejected(self._featmgr(3, types=("load", "store")), self._pool(data=[]), "0 ;#rand_mem_breakpoint_pool address(es)")

    def test_rejects_icount_only_in_machine_mode_test(self):
        self._assert_rejected(self._featmgr(1, types=("icount",), priv=RV.RiscvPrivileges.MACHINE), self._pool(), "no trigger of types ['icount'] can be armed")

    def test_rejects_trigger_config_mp_wysiwyg_and_missing_sdtrig(self):
        self._assert_rejected(self._featmgr(3), self._pool(trigger_configs=1), ";#trigger_config")
        fm = self._featmgr(3)
        fm.num_cpus = 2
        self._assert_rejected(fm, self._pool(), "single-hart only")
        fm = self._featmgr(3)
        fm.wysiwyg = True
        self._assert_rejected(fm, self._pool(), "wysiwyg")
        fm = self._featmgr(3)
        fm.feature.is_feature_enabled.return_value = False
        self._assert_rejected(fm, self._pool(), "sdtrig feature is not enabled")

    def test_rejects_user_delegated_breakpoint(self):
        fm = self._featmgr(3)
        fm.medeleg_forced = True
        self._assert_rejected(fm, self._pool(), "delegates BREAKPOINT")
        self.assertEqual(fm.medeleg & (1 << 3), 1 << 3, "the user's medeleg is left alone")

    def test_rand_mem_breakpoint_pct_still_stands_down_with_a_warning(self):
        """The probabilistic flag keeps its behaviour: it skips the run instead of raising."""
        for setup in ("trigger_config", "mp", "medeleg"):
            fm = self._featmgr(0, pct=100)
            pool = self._pool(trigger_configs=1 if setup == "trigger_config" else 0)
            if setup == "mp":
                fm.num_cpus = 2
            if setup == "medeleg":
                fm.medeleg_forced = True
            self.assertIs(apply(fm, pool, RandNum(seed=1)), False, setup)
            self.assertEqual((fm.registered, fm.handlers), ([], []), setup)

    # ---- icount
    def test_no_icount_in_machine_mode_test(self):
        """The icount trigger has no m bit and a machine-mode test runs no S/U code: not armed, with a warning."""
        fm = self._featmgr(9, types=SET_TRIGGER_TYPES, priv=RV.RiscvPrivileges.MACHINE)
        with self.assertLogs("riescue.dtest_framework.runtime.rand_mem_breakpoint", level="WARNING") as logs:
            self.assertIs(apply(fm, self._pool(), RandNum(seed=1)), False)
        self.assertTrue(any("icount trigger is not armed in a machine-mode test" in line for line in logs.output), logs.output)
        self.assertEqual(sorted(self._armed_slots(fm)), list(range(8)))

    def test_icount_counts_outside_machine_mode_only(self):
        fm = self._featmgr(1, types=("icount",))
        apply(fm, self._pool(), RandNum(seed=1))
        (tdata1,) = self._loader_tdata1(fm)
        self.assertEqual((tdata1 >> 60) & 0xF, 3, "icount type")
        self.assertEqual((tdata1 >> 9) & 1, 0, "m must be clear")
        self.assertEqual([(tdata1 >> bit) & 1 for bit in (7, 6, 26, 25)], [1, 1, 1, 1], "s/u/vs/vu must be set")

    # ---- tdata1 / loader
    def test_size_field_is_written_as_zero(self):
        """mcontrol6.size (bits 18:16) is WARL and may be read-only 0: always written 0."""
        for seed in range(8):
            fm = self._featmgr(8, types=("execute", "load", "store", "load_store"))
            apply(fm, self._pool(), RandNum(seed=seed))
            for tdata1 in self._loader_tdata1(fm):
                self.assertEqual((tdata1 >> 60) & 0xF, 6)
                self.assertEqual((tdata1 >> 16) & 0x7, 0, f"seed={seed} tdata1=0x{tdata1:x}")
                self.assertEqual((tdata1 >> 22) & 1, 0, "armed with hit0 clear")

    def test_mie_set_for_machine_mode_test_with_interrupts_disabled(self):
        """action=0 triggers do not match in M-mode while mstatus.MIE=0."""
        for priv, interrupts_enabled, expected in (
            (RV.RiscvPrivileges.MACHINE, False, True),
            (RV.RiscvPrivileges.MACHINE, True, False),
            (RV.RiscvPrivileges.SUPER, False, False),
            (RV.RiscvPrivileges.USER, False, False),
        ):
            fm = self._featmgr(2, types=("load",), priv=priv)
            fm.interrupts_enabled = interrupts_enabled
            apply(fm, self._pool(), RandNum(seed=1))
            self.assertEqual("csrsi mstatus, 0x8" in self._loader(fm), expected, f"priv={priv} interrupts_enabled={interrupts_enabled}")

    def test_execute_breakpoints_use_the_code_pool(self):
        fm = self._featmgr(4, types=("execute",))
        apply(fm, self._pool(), RandNum(seed=3))
        armed_labels = [ln.split()[1] for ln in self._loader(fm).split("\n") if ln.strip().startswith(".dword")]
        self.assertEqual(len(armed_labels), 4)
        self.assertTrue(set(armed_labels) <= set(self.CODE))
        handler = self._handler(fm)
        spares = self._dwords(handler, "_rmbp_code_pool_")
        self.assertEqual(sorted(armed_labels + spares), sorted(self.CODE), "the labels not armed at startup are the spare ring")

    # ---- handler
    def test_spare_ring_never_holds_an_armed_address(self):
        """A re-arm takes its address from the spare ring, which starts with the addresses no trigger is armed on."""
        for n in (1, 2, 3, 4):
            for seed in range(6):
                fm = self._featmgr(n, types=("load", "store"), max_fires=20)
                apply(fm, self._pool(), RandNum(seed=seed))
                armed = [ln.split()[2] for ln in self._loader(fm).split("\n") if ln.split()[:2] == ["li", "t0,"] and not ln.split()[2].startswith("0x")]
                spares = self._dwords(self._handler(fm), "_rmbp_pool_")
                self.assertEqual(len(armed), n)
                self.assertEqual(len(spares), min(2 * n, len(self.DATA)) - n)
                self.assertFalse(set(armed) & set(spares), f"n={n} seed={seed}: armed={armed} spares={spares}")

    def test_n_equal_to_pool_size_does_not_rearm(self):
        """With as many triggers as addresses there is no spare address: a fired trigger stays disabled
        instead of being written back to an address that is (or was just) watched."""
        fm = self._featmgr(4, types=("load",), max_fires=20)
        apply(fm, self._pool(data=["a", "b", "c", "d"]), RandNum(seed=1))
        handler = self._handler(fm)
        self.assertNotIn("_rmbp_pool_", handler)
        service = handler.split("_rmbp_service_data_:")[1].split("j     _rmbp_scan_")[0]
        self.assertIn("csrw  tdata1, x0", service)
        self.assertNotIn("tdata2", service)
        self.assertNotIn("csrw  tdata1, t3", service)

    def test_firing_slot_found_by_hit_bit_not_tval(self):
        fm = self._featmgr(9, types=SET_TRIGGER_TYPES)
        apply(fm, self._pool(), RandNum(seed=1))
        handler = self._handler(fm)
        self.assertNotIn("mtval", handler)
        scan = handler.split("_rmbp_scan_:")[1].split("_rmbp_exit_:")[0]
        for slot in range(8):
            self.assertIn(f"csrwi tselect, {slot}\n    csrr  t3, tdata1\n    srli  t1, t3, 22\n    andi  t1, t1, 1\n    bnez  t1, {FIRED_SLOT_LABEL}{slot}\n", scan)
        self.assertIn(f"csrwi tselect, 8\n    csrr  t3, tdata1\n    srli  t1, t3, 24\n    andi  t1, t1, 1\n    bnez  t1, {FIRED_SLOT_LABEL}8\n", scan)
        # a BREAKPOINT no armed trigger reports fails the test
        self.assertIn("beqz  t1, _rmbp_no_hit_", scan)
        self.assertIn("_rmbp_no_hit_:\n    # BREAKPOINT that none of the armed triggers reports: not ours to service, re-executing would loop.\n    j     test_failed", handler)

    def test_fired_and_armed_masks(self):
        fm = self._featmgr(3, types=("execute", "icount"))
        apply(fm, self._pool(), RandNum(seed=1))
        slots = self._armed_slots(fm)
        handler = self._handler(fm)
        self.assertEqual(int(self._dwords(handler, ARMED_MASK_LABEL)[0], 16), sum(1 << slot for slot in slots))
        self.assertEqual(self._dwords(handler, FIRED_MASK_LABEL), ["0"])
        for slot in slots:
            self.assertIn(f"{FIRED_SLOT_LABEL}{slot}:\n    li    t2, 0x{1 << slot:x}\n", handler)

    def test_handler_saves_and_restores_tselect(self):
        for fm in (self._featmgr(3, types=SET_TRIGGER_TYPES), self._featmgr(0, pct=100)):
            apply(fm, self._pool(), RandNum(seed=1))
            handler = self._handler(fm)
            entry = handler.split("_rmbp_scan_:")[0]
            self.assertIn("csrr  t1, tselect\n    sd    t1, 32(t0)", entry)
            self.assertEqual(handler.count("mret"), 1, "a single exit path")
            exit_path = handler.split("_rmbp_exit_:")[1].split("mret")[0]
            self.assertIn("ld    t1, 32(t0)\n    csrw  tselect, t1", exit_path)

    def test_fired_trigger_is_disabled_alone(self):
        """Budget used up: --set_trigger disables only the trigger that fired, --rand_mem_breakpoint_pct all of them."""
        fm = self._featmgr(4, types=("load",), max_fires=3)
        apply(fm, self._pool(), RandNum(seed=1))
        handler = self._handler(fm)
        self.assertNotIn("_rmbp_disable_all_", handler)
        self.assertIn(".dword 3    # re-arm budget", handler)
        fm = self._featmgr(0, pct=100)
        apply(fm, self._pool(), RandNum(seed=1))
        self.assertIn("beqz  t1, _rmbp_disable_all_", self._handler(fm))

    def _fired_check(self, fm):
        """The PRE_PASS fire check's required mask, or None when no check is registered."""
        checks = [hook(fm) for point, hook in fm.registered if point == RV.HookPoint.PRE_PASS]
        if not checks:
            return None
        (check,) = checks
        self.assertIn(f"la    t0, {FIRED_MASK_LABEL}", check)
        self.assertIn("bne   t0, t1, eot__failed", check)
        return int(check.split("li    t0, ")[1].split()[0], 16)

    def test_fired_check_defaults_to_execute(self):
        """Without expect_all_fired only the execute breakpoints must fire; watchpoints and icount may miss."""
        fm = self._featmgr(9, types=SET_TRIGGER_TYPES)
        apply(fm, self._pool(), RandNum(seed=1))
        armed = self._armed_slots(fm)
        self.assertIn(8, armed)
        self.assertEqual(self._fired_check(fm), sum(1 << s for s in armed if s < 4))
        fm = self._featmgr(2, types=("load", "store"))
        apply(fm, self._pool(), RandNum(seed=1))
        self.assertIsNone(self._fired_check(fm), "watchpoints only: nothing must fire")

    def test_expect_all_fired_check(self):
        """The directive or the CLI flag require every armed trigger, watchpoints included."""
        for directive, flag in ((True, False), (False, True)):
            fm = self._featmgr(2, types=("load", "store"))
            fm.set_trigger_expect_all_fired = flag
            apply(fm, self._pool(expect_all_fired=directive), RandNum(seed=1))
            self.assertEqual(self._fired_check(fm), sum(1 << s for s in self._armed_slots(fm)))
        fm = self._featmgr(0, pct=100)
        apply(fm, self._pool(expect_all_fired=True), RandNum(seed=1))
        self.assertNotIn(RV.HookPoint.PRE_PASS, [point for point, _ in fm.registered], "--set_trigger only")

    def test_debug_block_slots_are_rejected(self):
        """A slot a debug block arms has dmode=1: --set_trigger cannot share the slot space with it."""
        pool = self._pool()
        pool.get_parsed_debug_blocks.return_value = [ParsedDebugBlock(name="b", body_lines=[";#debug_arm(type=icount, count=3)", ";#dret"])]
        with self.assertRaises(SetTriggerError) as raised:
            apply(self._featmgr(2), pool, RandNum(seed=1))
        self.assertIn("[8]", str(raised.exception))

    def test_ignored_flags_warn(self):
        fm = self._featmgr(2, pct=50)
        fm.rand_mem_inject_icount_pct = 100
        fm.rand_mem_n_triggers = 3
        with self.assertLogs("riescue.dtest_framework.runtime.rand_mem_breakpoint", level="WARNING") as logs:
            apply(fm, self._pool(), RandNum(seed=1))
        for flag in ("--rand_mem_breakpoint_pct", "--rand_mem_inject_icount_pct", "--rand_mem_n_triggers"):
            self.assertTrue(any(f"{flag} is ignored with --set_trigger" in line for line in logs.output), (flag, logs.output))
        self.assertEqual(len(self._armed_slots(fm)), 2)

    def test_handler_restores_dispatch_temporaries(self):
        fm = self._featmgr(2)
        apply(fm, self._pool(), RandNum(seed=1))
        handler = self._handler(fm)
        self.assertEqual(handler.count("TRAP_RESTORE_DISPATCH_TEMPS_M"), handler.count("mret"))

    def test_breakpoints_are_handled_in_machine_mode(self):
        fm = self._featmgr(2)
        apply(fm, self._pool(), RandNum(seed=1))
        self.assertEqual(fm.medeleg & (1 << 3), 0)


if __name__ == "__main__":
    unittest.main(verbosity=2)
