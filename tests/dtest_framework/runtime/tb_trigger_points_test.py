# SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC
# SPDX-License-Identifier: Apache-2.0

"""Unit tests for testbench-provided trigger points (runtime/tb_trigger_points.py)."""

import unittest
from unittest.mock import MagicMock

import riescue.lib.enums as RV
from riescue.dtest_framework.parser import ParsedDebugBlock
from riescue.dtest_framework.lib.sdtrig import TriggerType
from riescue.dtest_framework.runtime.tb_trigger_points import (
    ARMED_MASK_LABEL,
    BLOCK_BYTES,
    BLOCK_MAGIC,
    FIRED_MASK_LABEL,
    FIRED_SLOT_LABEL,
    HANDLER_LABEL,
    HEADER_LABEL,
    MODE_TABLE_LABEL,
    SKIPPED_MASK_LABEL,
    STATE_LABEL,
    TAG_MODE_BITS,
    TbTriggerPointsError,
    apply,
    planned_triggers,
    position_address,
)
from riescue.dtest_framework.trap_context import MACHINE_CTX
from riescue.riemap.memory import DramRange, Memory


def _featmgr(pcs=0, loads=0, stores=0, address=0x9070000, priv=RV.RiscvPrivileges.MACHINE):
    fm = MagicMock()
    fm.tb_trigger_pcs, fm.tb_trigger_loads, fm.tb_trigger_stores = pcs, loads, stores
    fm.tb_trigger_points_address = address
    fm.tb_trigger_points_addr_override = None
    fm.tb_trigger_points_stride = 0x200
    fm.set_trigger = 0
    fm.rand_mem_breakpoint_pct = 0
    fm.num_cpus = 1
    fm.wysiwyg = False
    fm.priv_mode = priv
    fm.interrupts_enabled = True
    fm.env = RV.RiscvTestEnv.TEST_ENV_BARE_METAL
    fm.paging_mode = RV.RiscvPagingModes.DISABLE
    fm.paging_g_mode = RV.RiscvPagingModes.DISABLE
    fm.xlen = RV.Xlen.XLEN64
    fm.feature.is_feature_enabled.return_value = True
    fm.medeleg = 1 << 3
    fm.medeleg_forced = False
    fm.runtime_address_ranges = []
    fm.memory = Memory()
    fm.hooks = []
    fm.handlers = []
    fm.register_hook.side_effect = lambda point, hook: fm.hooks.append((point, hook))
    fm.register_default_exception_handler.side_effect = lambda cause, label, assembly: fm.handlers.append((cause, label, assembly))
    return fm


def _pool(trigger_configs=0):
    pool = MagicMock()
    pool.get_parsed_trigger_configs.return_value = [MagicMock() for _ in range(trigger_configs)]
    return pool


def _hook(fm, point):
    (hook,) = [hook for hook_point, hook in fm.hooks if hook_point == point]
    return hook(fm)


class TbTriggerPointsTest(unittest.TestCase):
    def test_off_registers_nothing(self):
        fm = _featmgr()
        self.assertIs(apply(fm, _pool()), False)
        self.assertEqual((fm.hooks, fm.handlers), ([], []))

    def test_block_positions_and_slots(self):
        """Fixed positions: PCs 0-3, loads 4-7, stores 8-11; PCs take the execute slots, loads then stores the load/store slots."""
        plan = planned_triggers(_featmgr(pcs=2, loads=1, stores=3))
        self.assertEqual(
            plan,
            [(0, 0, TriggerType.EXECUTE), (1, 1, TriggerType.EXECUTE), (4, 4, TriggerType.LOAD), (8, 5, TriggerType.STORE), (9, 6, TriggerType.STORE), (10, 7, TriggerType.STORE)],
        )
        self.assertEqual(BLOCK_BYTES, 0x128)
        self.assertEqual(position_address(0x9070000, 0), 0x9070008)
        self.assertEqual(position_address(0x9070000, 11), 0x9070008 + 11 * 24)

    def test_slot_limits(self):
        with self.assertRaises(ValueError):
            planned_triggers(_featmgr(pcs=5))
        with self.assertRaises(ValueError):
            planned_triggers(_featmgr(loads=3, stores=2))
        self.assertEqual(len(planned_triggers(_featmgr(pcs=4, loads=2, stores=2))), 8)

    def _loader(self, fm):
        lines = [line.split("#")[0].strip() for line in _hook(fm, RV.HookPoint.M_LOADER).split("\n")]
        return [line for line in lines if line]

    def test_loader_finds_this_harts_block_and_checks_the_header(self):
        fm = _featmgr(pcs=1)
        self.assertIs(apply(fm, _pool()), True)
        self.assertEqual([point for point, _ in fm.hooks], [RV.HookPoint.M_LOADER, RV.HookPoint.PRE_PASS])
        lines = self._loader(fm)
        self.assertEqual(
            lines[0:12],
            [
                "csrr  t1, mhartid",
                "slli  t1, t1, 9",  # stride 0x200
                "li    t2, 0x9070000",
                "add   t2, t2, t1",
                "ld    t3, 0(t2)",
                "srli  t1, t3, 32",
                f"li    t0, 0x{BLOCK_MAGIC:x}",
                "bne   t1, t0, tb_trigger_points_done",
                "srli  t1, t3, 24",
                "andi  t1, t1, 0xff",
                "li    t0, 1",
                "bne   t1, t0, tb_trigger_points_bad_block",
            ],
        )
        self.assertEqual(lines.count("bgeu  t1, t0, tb_trigger_points_bad_block"), 3, "a count above 4 rejects the block")
        self.assertEqual(lines[-3:], ["tb_trigger_points_bad_block:", "j     eot__failed", "tb_trigger_points_done:"])

    def test_override_and_stride(self):
        fm = _featmgr(pcs=1)
        fm.tb_trigger_points_addr_override, fm.tb_trigger_points_stride = 0x8000_0000, 0x1000
        apply(fm, _pool())
        lines = self._loader(fm)
        self.assertEqual(lines[1:3], ["slli  t1, t1, 12", "li    t2, 0x80000000"])
        for stride in (0x100, 0x300):
            fm = _featmgr(pcs=1)
            fm.tb_trigger_points_stride = stride
            with self.assertRaises(TbTriggerPointsError):
                apply(fm, _pool())

    def test_every_position_is_gated_by_the_header_count(self):
        fm = _featmgr(pcs=1, loads=1, stores=1)
        apply(fm, _pool())
        lines = self._loader(fm)
        for position in range(12):
            gate = lines.index(f"bltu  t1, t0, tb_trigger_points_next_{position}")
            self.assertEqual(lines[gate - 3 : gate], [f"srli  t1, t3, {(16, 8, 0)[position // 4]}", "andi  t1, t1, 0xff", f"li    t0, {position % 4 + 1}"])
            self.assertIn(f"tb_trigger_points_next_{position}:", lines[gate:])

    def test_points_beyond_the_requested_counts_are_skipped_not_failed(self):
        """The header may carry more points than the test has triggers for: they go to the skipped mask."""
        fm = _featmgr(pcs=1, loads=1, stores=1)
        apply(fm, _pool())
        lines = self._loader(fm)
        for position in (1, 2, 3, 5, 6, 7, 9, 10, 11):
            gate = lines.index(f"bltu  t1, t0, tb_trigger_points_next_{position}")
            self.assertEqual(lines[gate + 1 : gate + 3], [f"j     tb_trigger_points_skip_{position}", f"tb_trigger_points_skip_{position}:"])
            self.assertIn(f"li    t0, 0x{1 << position:x}", lines[gate + 3 : gate + 9], "skipped mask bit = position")
        for position in (0, 4, 8):
            gate = lines.index(f"bltu  t1, t0, tb_trigger_points_next_{position}")
            self.assertEqual(lines[gate + 1 : gate + 3], [f"ld    t0, {8 + 24 * position}(t2)", "beqz  t0, tb_trigger_points_bad_block"], "a counted point must not be empty")

    def test_arming_uses_the_va_and_the_mode_of_the_tag(self):
        fm = _featmgr(pcs=1, stores=1)
        apply(fm, _pool())
        lines = self._loader(fm)
        for position, slot, access_bit in ((0, 0, 2), (8, 4, 1)):
            arm = lines.index(f"csrwi tselect, {slot}")
            tag = lines.index(f"ld    t1, {8 + 24 * position + 8}(t2)")
            self.assertLess(tag, arm)
            self.assertEqual(lines[tag + 1 : tag + 3], ["andi  t0, t1, 0x8", f"bnez  t0, tb_trigger_points_skip_{position}"], "page-table points are skipped")
            self.assertEqual(lines[arm - 4 : arm - 2], ["ld    t1, 0(t0)", "beqz  t1, tb_trigger_points_bad_block"], "mode bit from the table; reserved = bad block")
            tdata1 = int(lines[arm - 2].split("0x")[1], 16)
            self.assertEqual(tdata1 >> 60, 6, "mcontrol6")
            self.assertEqual((tdata1 >> 12) & 0xF, 0, "action = breakpoint")
            self.assertEqual(tdata1 & 7, 1 << access_bit)
            self.assertEqual(tdata1 & ((1 << 3) | (1 << 4) | (1 << 6) | (1 << 23) | (1 << 24)), 0, "mode bits come from the tag")
            self.assertEqual(lines[arm + 1 : arm + 5], ["csrw  tdata1, x0", f"ld    t0, {8 + 24 * position}(t2)", "csrw  tdata2, t0", "csrw  tdata1, t1"])
            self.assertIn(f"li    t0, 0x{1 << slot:x}", lines[arm + 5 : arm + 9], "armed mask bit = trigger index")
        self.assertEqual(TAG_MODE_BITS, (1 << 3, 1 << 4, 0, 1 << 6, 1 << 23, 1 << 24, 0, 0))
        handler = fm.handlers[0][2](MACHINE_CTX)
        table = handler.split(f"{MODE_TABLE_LABEL}:")[1].split("\n")[1:9]
        self.assertEqual([int(line.split()[1], 16) for line in table], list(TAG_MODE_BITS))

    def test_m_mode_points_are_skipped_outside_machine_mode_tests(self):
        for priv, expected in ((RV.RiscvPrivileges.MACHINE, False), (RV.RiscvPrivileges.SUPER, True), (RV.RiscvPrivileges.USER, True)):
            fm = _featmgr(pcs=1, priv=priv)
            apply(fm, _pool())
            self.assertEqual("beqz  t0, tb_trigger_points_skip_0" in self._loader(fm)[: self._loader(fm).index("csrwi tselect, 0")] and "addi  t0, t0, -3" in self._loader(fm), expected)

    def test_loader_keeps_the_header_of_a_usable_block(self):
        fm = _featmgr(pcs=1)
        apply(fm, _pool())
        lines = self._loader(fm)
        store = lines.index("sd    t3, 40(t0)")
        self.assertEqual(lines[store - 1], f"la    t0, {STATE_LABEL}")
        self.assertLess(lines.index("bgeu  t1, t0, tb_trigger_points_bad_block"), store, "kept only after the header checks")
        self.assertLess(store, lines.index("csrwi tselect, 0"))

    def test_m_mode_points_outside_dram_are_skipped_in_machine_mode_tests(self):
        """Boot ROM code / data, MMRs and the trickbox are outside DRAM: an M-mode point there is skipped, not armed."""
        fm = _featmgr(pcs=1)
        fm.memory = Memory(dram_ranges=(DramRange(0x8000_0000, 0x1000_0000),), secure_ranges=(DramRange(0x9000_0000, 0x1000),))
        apply(fm, _pool())
        lines = self._loader(fm)
        start = lines.index("bnez  t0, tb_trigger_points_not_m_0")
        self.assertEqual(lines[start - 2 : start], ["andi  t0, t1, 0x7", "addi  t0, t0, -3"])
        self.assertEqual(
            lines[start + 1 : start + 16],
            [
                "ld    t0, 8(t2)",
                "li    t1, 0x80000000",
                "bltu  t0, t1, tb_trigger_points_dram_out_0_0",
                "li    t1, 0x90000000",
                "bltu  t0, t1, tb_trigger_points_in_dram_0",
                "tb_trigger_points_dram_out_0_0:",
                "li    t1, 0x90000000",
                "bltu  t0, t1, tb_trigger_points_dram_out_0_1",
                "li    t1, 0x90001000",
                "bltu  t0, t1, tb_trigger_points_in_dram_0",
                "tb_trigger_points_dram_out_0_1:",
                "j     tb_trigger_points_skip_0",
                "tb_trigger_points_in_dram_0:",
                "ld    t1, 16(t2)",
                "tb_trigger_points_not_m_0:",
            ],
        )
        for priv in (RV.RiscvPrivileges.SUPER, RV.RiscvPrivileges.USER):
            fm = _featmgr(pcs=1, priv=priv)
            apply(fm, _pool())
            self.assertNotIn("tb_trigger_points_in_dram_0:", self._loader(fm), "M-mode points are skipped outright in S/U tests")

    def test_debug_block_slots_are_rejected(self):
        fm = _featmgr(pcs=4)
        pool = _pool()
        pool.get_parsed_debug_blocks.return_value = [ParsedDebugBlock(name="b", body_lines=[";#debug_arm(type=execute, addr=x, index=3)", ";#dret"])]
        with self.assertRaises(TbTriggerPointsError):
            apply(fm, pool)
        self.assertIs(apply(_featmgr(pcs=3), pool), True, "slot 3 is free with 3 PCs")

    def test_points_in_the_runtime_or_the_block_are_not_armed(self):
        """A point inside this hart's block or a runtime range goes to the skipped mask instead of a trigger."""
        fm = _featmgr(pcs=1)
        fm.runtime_address_ranges = [("_section_runtime", 0x3000), ("__section_os_data", 0x2000)]
        apply(fm, _pool())
        lines = self._loader(fm)
        start = lines.index("beqz  t0, tb_trigger_points_bad_block", lines.index("bltu  t1, t0, tb_trigger_points_next_0")) + 1
        self.assertEqual(
            lines[start : start + 15],
            [
                "mv    t1, t2",
                f"addi  t1, t1, {BLOCK_BYTES}",
                "bltu  t0, t2, tb_trigger_points_out_0_block",
                "bltu  t0, t1, tb_trigger_points_skip_0",
                "tb_trigger_points_out_0_block:",
                "li    t1, _section_runtime",
                "bltu  t0, t1, tb_trigger_points_out_0_0",
                "li    t1, _section_runtime + 0x3000",
                "bltu  t0, t1, tb_trigger_points_skip_0",
                "tb_trigger_points_out_0_0:",
                "li    t1, __section_os_data",
                "bltu  t0, t1, tb_trigger_points_out_0_1",
                "li    t1, __section_os_data + 0x2000",
                "bltu  t0, t1, tb_trigger_points_skip_0",
                "tb_trigger_points_out_0_1:",
            ],
        )

    def _handler_lines(self, fm):
        ((cause, label, assembly),) = fm.handlers
        self.assertEqual((cause, label), (3, HANDLER_LABEL))
        return [line.split("#")[0].strip() for line in assembly(MACHINE_CTX).split("\n") if line.strip()]

    def test_handler_finds_the_trigger_by_hit_bit_and_disables_it(self):
        fm = _featmgr(pcs=2, stores=1)
        apply(fm, _pool())
        lines = self._handler_lines(fm)
        scan = lines[lines.index("tb_trigger_points_scan:") : lines.index("tb_trigger_points_exit:")]
        self.assertEqual([line for line in scan if line.startswith("csrwi tselect")], ["csrwi tselect, 0", "csrwi tselect, 1", "csrwi tselect, 4"])
        self.assertEqual(sum(line == "srli  t1, t1, 22" for line in scan), 3, "hit0 of every planned slot is examined")
        self.assertEqual(scan[-2:], ["bnez  t1, tb_trigger_points_exit", "j     test_failed"], "a breakpoint no planned trigger reports fails the test")
        for slot in (0, 1, 4):
            arm = lines[lines.index(f"{FIRED_SLOT_LABEL}{slot}:") + 1 :][:8]
            self.assertEqual(arm[0], "csrw  tdata1, x0", "single-shot")
            self.assertEqual(arm[1:4], ["ld    t1, 16(t0)", f"ori   t1, t1, 0x{1 << slot:x}", "sd    t1, 16(t0)"], "recorded in the fired mask")
            self.assertEqual(arm[7], "j     tb_trigger_points_scan", "every trigger that hit is serviced")
        self.assertNotIn("mtval", " ".join(lines))

    def test_handler_saves_and_restores_tselect(self):
        fm = _featmgr(pcs=1, loads=1)
        apply(fm, _pool())
        lines = self._handler_lines(fm)
        self.assertEqual(lines[1:4], [f"la    t0, {STATE_LABEL}", "csrr  t1, tselect", "sd    t1, 0(t0)"])
        exit_path = lines[lines.index("tb_trigger_points_exit:") + 1 :][:4]
        self.assertEqual(exit_path, ["ld    t1, 0(t0)", "csrw  tselect, t1", "TRAP_RESTORE_DISPATCH_TEMPS_M", "mret"])
        self.assertEqual(lines.count("mret"), 1)
        # only t0/t1 are used: the dispatch macro restores exactly those
        self.assertFalse(any(reg in line for line in lines for reg in (" t2", " t3", " a0")))

    def test_end_of_test_requires_every_armed_trigger_to_have_fired(self):
        fm = _featmgr(pcs=1)
        apply(fm, _pool())
        check = [line.split("#")[0].strip() for line in _hook(fm, RV.HookPoint.PRE_PASS).split("\n") if line.split("#")[0].strip()]
        self.assertEqual(
            check,
            [
                f"la    t0, {STATE_LABEL}",
                "ld    t1, 40(t0)",
                "beqz  t1, tb_trigger_points_no_block",
                "ld    t1, 24(t0)",
                "beqz  t1, eot__failed",
                "tb_trigger_points_no_block:",
                "ld    t1, 16(t0)",
                "ld    t0, 24(t0)",
                "bne   t0, t1, eot__failed",
            ],
            "a block that was read (header kept at +40) must have armed a trigger, and every armed trigger must have fired",
        )
        handler = fm.handlers[0][2](MACHINE_CTX)
        state = handler.split(f"{STATE_LABEL}:")[1]
        self.assertLess(state.index(f"{FIRED_MASK_LABEL}:"), state.index(f"{ARMED_MASK_LABEL}:"))
        self.assertEqual(state.split(f"{MODE_TABLE_LABEL}:")[0].count(".dword 0"), 6, "tselect, serviced, fired mask, armed mask, skipped mask, header: all start at 0")
        self.assertLess(state.index(f"{SKIPPED_MASK_LABEL}:"), state.index(f"{HEADER_LABEL}:"))

    def test_mie_set_for_machine_mode_test_with_interrupts_disabled(self):
        for priv, interrupts_enabled, expected in ((RV.RiscvPrivileges.MACHINE, False, True), (RV.RiscvPrivileges.MACHINE, True, False), (RV.RiscvPrivileges.SUPER, False, False)):
            fm = _featmgr(pcs=1, priv=priv)
            fm.interrupts_enabled = interrupts_enabled
            apply(fm, _pool())
            self.assertEqual("csrsi mstatus, 0x8" in _hook(fm, RV.HookPoint.M_LOADER), expected, f"priv={priv} interrupts_enabled={interrupts_enabled}")

    def test_breakpoint_is_routed_to_machine_mode(self):
        fm = _featmgr(pcs=1)
        apply(fm, _pool())
        self.assertEqual(fm.medeleg & (1 << 3), 0)

    def test_paged_and_virtualized_tests_are_accepted(self):
        """The testbench provides virtual addresses tagged with their mode, so paging no longer matters."""
        for mode in (RV.RiscvPagingModes.SV39, RV.RiscvPagingModes.SV48, RV.RiscvPagingModes.SV57):
            fm = _featmgr(pcs=1, priv=RV.RiscvPrivileges.SUPER)
            fm.paging_mode = mode
            self.assertIs(apply(fm, _pool()), True)
        fm = _featmgr(pcs=1, priv=RV.RiscvPrivileges.SUPER)
        fm.env = RV.RiscvTestEnv.TEST_ENV_VIRTUALIZED
        fm.paging_g_mode = RV.RiscvPagingModes.SV39
        self.assertIs(apply(fm, _pool()), True)

    def test_rejected_instead_of_standing_down(self):
        cases = {
            "delegates BREAKPOINT": lambda fm: setattr(fm, "medeleg_forced", True),
            "no mmap.io.trickbox": lambda fm: setattr(fm, "tb_trigger_points_address", None),
            "--set_trigger": lambda fm: setattr(fm, "set_trigger", 2),
            "--rand_mem_breakpoint_pct": lambda fm: setattr(fm, "rand_mem_breakpoint_pct", 50),
            "sdtrig feature is not enabled": lambda fm: setattr(fm.feature.is_feature_enabled, "return_value", False),
            "single-hart only": lambda fm: setattr(fm, "num_cpus", 2),
            "wysiwyg": lambda fm: setattr(fm, "wysiwyg", True),
        }
        for message, change in cases.items():
            with self.subTest(message):
                fm = _featmgr(pcs=1)
                change(fm)
                with self.assertRaises(TbTriggerPointsError) as raised:
                    apply(fm, _pool())
                self.assertIn(message, str(raised.exception))
                self.assertEqual((fm.hooks, fm.handlers), ([], []))
        fm = _featmgr(pcs=1)
        with self.assertRaises(TbTriggerPointsError):
            apply(fm, _pool(trigger_configs=1))


if __name__ == "__main__":
    unittest.main()
