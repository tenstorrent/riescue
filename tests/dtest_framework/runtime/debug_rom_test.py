# SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC
# SPDX-License-Identifier: Apache-2.0
"""The DebugRom runtime module (riescue/dtest_framework/runtime/debug_rom.py): layout, variables, equates and the ROM text."""
import re
import unittest

from riescue.dtest_framework.config import FeatMgr
from riescue.dtest_framework.parser import ParsedDebugBlock
from riescue.dtest_framework.pool import Pool
from riescue.dtest_framework.runtime import Runtime
from riescue.dtest_framework.runtime.debug_rom import (
    BLOCK_POLICIES,
    DCSR_FAIL_CLEAR,
    DCSR_V_BIT,
    DEFAULT_LAYOUT,
    DebugRom,
    DebugRomLayout,
    GPR_SAVE_VARIABLE,
    STATUS_WORDS,
    block_count_word,
    block_label,
    gpr_save_element_count,
    parse_directive_args,
)
from riescue.lib.rand import RandNum

BASE = 0x8000001000
SAVE_TSELECT = ["    csrr t0, tselect", "    csrw dscratch0, t0"]
RESTORE_TSELECT = ["    csrr t0, dscratch0", "    csrw tselect, t0"]


def _pool(*names: str, body=("    nop", ";#dret"), **expect) -> Pool:
    pool = Pool()
    for name in names or ("blk",):
        pool.add_parsed_debug_block(ParsedDebugBlock(name=name, body_lines=list(body), **expect))
    return pool


def _runtime(pool=None, seed: int = 1, **featmgr_kwargs) -> Runtime:
    featmgr_kwargs.setdefault("debug_mode", True)
    featmgr_kwargs.setdefault("debug_rom_address", BASE)
    return Runtime(rng=RandNum(seed=seed), pool=pool or _pool(), featmgr=FeatMgr(**featmgr_kwargs))


def _rom(pool=None, **featmgr_kwargs) -> DebugRom:
    rom = _runtime(pool, **featmgr_kwargs).modules["debug_rom"]
    assert isinstance(rom, DebugRom)
    return rom


def _org_offsets(section: str) -> dict[str, int]:
    """{label: .org offset} for every vector label that follows a .org."""
    return {m.group(2): int(m.group(1), 16) for m in re.finditer(r"\.org 0x([0-9a-f]+)\n\.globl (\w+)\n", section)}


def _between(text: str, start: str, end: str) -> str:
    return text[text.index(start) : text.index(end)]


class DebugRomLayoutTest(unittest.TestCase):
    def test_default_layout(self):
        self.assertEqual(DEFAULT_LAYOUT.vectors(), {"whereto": 0x2F8, "entry": 0x800, "resume": 0x808, "exception": 0x810, "exit": 0x8CC})
        self.assertEqual(DEFAULT_LAYOUT.code, 0x8D0)
        self.assertEqual(DebugRomLayout.from_config(None), DEFAULT_LAYOUT)

    def test_config_overrides_offsets(self):
        layout = DebugRomLayout.from_config({"whereto": 0x18, "entry": 0x0, "resume": 0x8, "exception": 0x10, "exit": 0x20, "code": 0x28})
        self.assertEqual(layout.vectors(), {"whereto": 0x18, "entry": 0x0, "resume": 0x8, "exception": 0x10, "exit": 0x20})
        partial = DebugRomLayout.from_config({"code": 0x900})
        self.assertEqual(partial.entry, 0x800)
        self.assertEqual(partial.code, 0x900)

    def test_invalid_layouts(self):
        with self.assertRaises(ValueError):
            DebugRomLayout.from_config({"park": 0x0})
        with self.assertRaises(ValueError):
            DebugRomLayout.from_config({"entry": 0x802})
        with self.assertRaises(ValueError):
            DebugRomLayout.from_config({"entry": 0x808})  # same as resume
        with self.assertRaises(ValueError):
            DebugRomLayout.from_config({"code": 0x810})  # overlaps the exception vector
        with self.assertRaises(ValueError):
            DebugRomLayout.from_config({"code": 0x8CC})  # overlaps the exit vector
        DebugRomLayout.from_config({"exit": 0x8CC, "code": 0x8D0})  # the lone dret is 4 bytes

    def test_gpr_save_element_count(self):
        self.assertEqual(gpr_save_element_count([0]), 32)
        self.assertEqual(gpr_save_element_count([0, 1, 2, 3]), 128)
        self.assertEqual(gpr_save_element_count([5]), 192)
        with self.assertRaises(ValueError):
            gpr_save_element_count([64])


class DebugRomModuleTest(unittest.TestCase):
    def test_module_only_with_debug_blocks(self):
        self.assertNotIn("debug_rom", Runtime(rng=RandNum(seed=1), pool=Pool(), featmgr=FeatMgr(debug_mode=True, debug_rom_address=BASE)).modules)
        self.assertNotIn("debug_rom", Runtime(rng=RandNum(seed=1), pool=_pool(), featmgr=FeatMgr()).modules)
        self.assertIn("debug_rom", _runtime().modules)

    def test_configuration_errors(self):
        with self.assertRaises(ValueError):
            _runtime(debug_rom_address=None)
        with self.assertRaises(ValueError):
            _runtime(debug_rom_size=0x8C0)  # code starts at 0x8d0
        with self.assertRaises(ValueError):
            _runtime(debug_blocks_policy="bogus")
        with self.assertRaises(ValueError):
            _runtime(debug_rom_vectors={"entry": 0x802})

    def test_registers_variables_and_equates(self):
        runtime = _runtime(num_cpus=1, hart_ids=[3])
        for name in (*STATUS_WORDS, GPR_SAVE_VARIABLE):
            variable = runtime.variable_manager.get_variable(name)
            self.assertFalse(variable.hart_variable, f"{name} must be a shared variable")
        self.assertEqual(runtime.variable_manager.get_variable(GPR_SAVE_VARIABLE).element_count, 4 * 32)
        equates = runtime.modules["debug_rom"].generate_equates()
        self.assertIn(f".equ DEBUG_ROM_BASE, 0x{BASE:016x}", equates)
        self.assertIn(".equ DEBUG_ROM_SIZE, 0x0000000000001000", equates)
        self.assertIn(f".equ DEBUG_ROM_ENTRY, 0x{BASE + 0x800:016x}", equates)
        self.assertIn(f".equ DEBUG_ROM_EXCEPTION, 0x{BASE + 0x810:016x}", equates)
        self.assertIn(".equ DEBUG_ROM_BLOCKS, 1", equates)
        self.assertIn(f".equ DEBUG_ROM_EXIT, 0x{BASE + 0x8CC:016x}", equates)
        self.assertIn("DEBUG_ROM_ENTRY", runtime.generate_equates())
        self.assertFalse(runtime.variable_manager.get_variable(block_count_word("blk")).hart_variable)

    def test_more_than_one_hart_is_rejected(self):
        with self.assertRaisesRegex(ValueError, "supports one hart"):
            _runtime(num_cpus=2)

    def test_data_window_replaces_the_os_data_words(self):
        """mmap.io.debug_rom.data: the words get fixed addresses in their own section and nothing is registered in .os_data."""
        data = 0x8000002000
        runtime = _runtime(debug_rom_data_address=data, debug_rom_data_size=0x1000)
        rom = runtime.modules["debug_rom"]
        for name in (*STATUS_WORDS, GPR_SAVE_VARIABLE):
            with self.assertRaises(ValueError):
                runtime.variable_manager.get_variable(name)
        equates = rom.generate_equates()
        self.assertIn(f".equ DEBUG_ROM_DATA, 0x{data:016x}", equates)
        offset = 0
        for name in (*STATUS_WORDS, block_count_word("blk"), GPR_SAVE_VARIABLE):
            self.assertIn(f".equ {name}, debug_rom_data + {offset}", equates)
            self.assertIn(f".equ {name}_pa, 0x{data + offset:016x}", equates)
            offset += 8
        code = rom.generate()
        section = code[code.index('.section .debug_rom_data, "aw"') :]
        self.assertIn("debug_entry_count_mem:\n    .fill 1, 8, 0", section)
        self.assertIn("debug_gpr_save_mem:\n    .fill 32, 8, 0", section)
        self.assertLess(code.index(".option pop"), code.index(".section .debug_rom_data"), "the data follows the ROM text")
        self.assertIn("li t1, debug_gpr_save_pa", code)
        self.assertNotIn(".debug_rom_data", _rom().generate(), "no data section without mmap.io.debug_rom.data")

    def test_data_window_too_small(self):
        with self.assertRaisesRegex(ValueError, "debug ROM data needs"):
            _runtime(debug_rom_data_address=0x8000002000, debug_rom_data_size=0x100)

    def test_vectors_match_the_layout(self):
        code = _rom().generate()
        self.assertEqual(_org_offsets(code), {"debug_rom_whereto": 0x2F8, "debug_rom_entry": 0x800, "debug_rom_resume": 0x808, "debug_rom_exception": 0x810, "debug_rom_exit": 0x8CC})
        self.assertIn(".org 0x8d0\n", code)
        self.assertTrue(code.lstrip().startswith(DebugRom.SECTION_START))
        self.assertTrue(code.rstrip().endswith(".option pop"))
        self.assertIn("debug_rom_whereto:\n    jal zero, debug_rom_dispatch", code)
        self.assertIn("debug_rom_entry:\n    jal zero, debug_rom_prologue", code)
        self.assertIn("debug_rom_resume:\n    jal zero, debug_rom_epilogue", code)
        self.assertIn("debug_rom_exception:\n    jal zero, debug_rom_exception_handler", code)
        self.assertIn("debug_rom_exit:\n    dret\n", code)
        self.assertEqual(len(re.findall(r"^\s*dret\b", code, re.M)), 1, "the ROM has one dret, at the exit vector")

    def test_custom_vectors_at_base(self):
        code = _rom(debug_rom_size=0x100, debug_rom_vectors={"whereto": 0x18, "entry": 0x0, "resume": 0x8, "exception": 0x10, "exit": 0x20, "code": 0x28}).generate()
        self.assertEqual(_org_offsets(code), {"debug_rom_whereto": 0x18, "debug_rom_entry": 0x0, "debug_rom_resume": 0x8, "debug_rom_exception": 0x10, "debug_rom_exit": 0x20})
        self.assertIn(".org 0x28\n", code)

    def test_prologue_saves_every_gpr_and_records_the_entry(self):
        code = _rom().generate()
        prologue = _between(code, "debug_rom_prologue:", "debug_rom_dispatch:")
        self.assertIn("csrw dscratch0, t0", prologue)
        self.assertIn("csrw dscratch1, t1", prologue)
        self.assertIn("csrr t0, mhartid\n    slli t0, t0, 8\n    li t1, debug_gpr_save_pa\n    add t1, t1, t0", prologue)
        for reg in range(1, 32):
            if reg in (5, 6):
                continue
            self.assertIn(f"sd x{reg}, {reg * 8}(t1)", prologue)
        self.assertIn("csrr t0, dscratch0\n    sd t0, 40(t1)", prologue)
        self.assertIn("csrr t0, dscratch1\n    sd t0, 48(t1)", prologue)
        for word in ("debug_last_cause", "debug_last_dpc", "debug_entry_count"):
            self.assertIn(f"li t1, {word}_pa", prologue)
        self.assertIn("jal zero, debug_rom_whereto", prologue)
        self.assertNotIn(block_label("blk"), prologue, "the prologue reaches the block through the dispatcher")

    def test_single_block_dispatcher(self):
        code = _rom().generate()
        dispatch = _between(code, "debug_rom_dispatch:", "debug_rom_epilogue:")
        self.assertIn("li t1, debug_dispatch_index_pa\n    ld t0, 0(t1)\n    addi t0, t0, 1\n    sd t0, 0(t1)\n    addi t0, t0, -1", dispatch)
        self.assertNotIn("debug_rom_dispatch_modulo", dispatch, "one block needs no modulo")
        self.assertIn("li t0, 0\n    slli t0, t0, 3\n    la t1, debug_rom_block_table\n    add t1, t1, t0\n    ld t1, 0(t1)\n    jalr zero, t1, 0", dispatch)
        self.assertIn(f".balign 8\ndebug_rom_block_table:\n    .dword {block_label('blk')}\n", code)
        self.assertLess(code.index("debug_rom_block_table:"), code.index(".option pop"), "the table is part of the fixed ROM, ahead of the bodies")

    def test_epilogue_restores_every_gpr_then_drets(self):
        epilogue = _between(_rom().generate(), "debug_rom_epilogue:", "debug_rom_fail:")
        for reg in range(1, 32):
            self.assertIn(f"ld x{reg}, {reg * 8}(t1)", epilogue)
        lines = [line.strip() for line in epilogue.strip().splitlines()]
        self.assertEqual(lines[-2:], ["ld x6, 48(t1)", "jal zero, debug_rom_exit"], "the save-slot base register is restored last, then the fixed-offset dret")

    def test_fail_path_leaves_debug_mode_into_test_failed(self):
        code = _rom().generate()
        fail = _between(code, "debug_rom_fail:", "debug_rom_exception_handler:")
        self.assertNotIn("tohost", code, "the ROM must not end the test itself")
        # dcsr.v (bit 5), dcsr.step (bit 2) and dcsr.ebreak{vs,vu,m,s,u} (17, 16, 15, 13, 12) cleared, dcsr.prv = M
        self.assertEqual(DCSR_FAIL_CLEAR, (1 << 5) | (1 << 2) | (1 << 17) | (1 << 16) | (1 << 15) | (1 << 13) | (1 << 12))
        self.assertIn(f"li t0, 0x{DCSR_FAIL_CLEAR:x}\n    csrrc zero, dcsr, t0\n    li t0, 3\n    csrrs zero, dcsr, t0", fail)
        self.assertTrue(fail.rstrip().endswith("ld t0, debug_rom_test_failed_ptr\n    csrw dpc, t0\n    jal zero, debug_rom_exit"), "the fail path leaves through the exit vector")
        self.assertNotIn("dret", fail)
        self.assertNotIn("tselect", fail, "no trigger armed by this test")
        self.assertIn("debug_rom_test_failed_ptr:\n    .dword test_failed", code)

    def test_dcsr_v_is_bit_5(self):
        self.assertEqual(DCSR_V_BIT, 1 << 5)
        self.assertEqual(DCSR_FAIL_CLEAR & (1 << 5), 1 << 5)

    def test_exception_handler_fails_without_touching_memory(self):
        handler = _between(_rom().generate(), "debug_rom_exception_handler:", "debug_rom_test_failed_ptr:")
        self.assertEqual([line.strip() for line in handler.strip().splitlines()][:2], ["debug_rom_exception_handler:", "jal zero, debug_rom_fail"])
        for access in ("sd ", "ld ", "sw ", "lw "):
            self.assertNotIn(access, handler)
        fail = _between(_rom().generate(), "debug_rom_fail:", "debug_rom_exception_handler:")
        self.assertNotIn("sd ", fail, "the fail path stores nothing")

    def test_fail_path_disarms_the_triggers_the_blocks_arm(self):
        body = ("    ;#debug_arm(type=icount, count=4)", "    ;#debug_arm(type=execute, addr=somewhere, index=2)", "    ;#debug_arm(type=store, addr=0x1000)", "    ;#debug_arm(type=step)", ";#dret")
        rom = _rom(pool=_pool("blk", body=body))
        self.assertEqual(rom.armed_slots, [2, 4, 8])
        fail = _between(rom.generate(), "debug_rom_fail:", "debug_rom_exception_handler:")
        for slot in (2, 4, 8):
            self.assertIn(f"li t0, {slot}\n    csrw tselect, t0\n    csrw tdata1, zero", fail)

    def test_rv32_uses_word_accesses(self):
        rom = _rom()
        rom.xlen64 = False  # xlen comes from the arch feature of the cpu config; flip the derived flag directly
        code = rom.generate()
        self.assertIn("sw x1, 4(t1)", code)
        self.assertIn("slli t0, t0, 7", code)
        self.assertNotIn("sd x", code)
        self.assertIn(".word test_failed", code)

    def test_variable_names(self):
        self.assertEqual(
            STATUS_WORDS,
            ("debug_entry_count", "debug_last_cause", "debug_last_dpc", "debug_dispatch_index", "debug_cause_mismatch", "debug_dpc_mismatch", "debug_prv_mismatch", "debug_hit_mismatch"),
        )
        self.assertEqual(GPR_SAVE_VARIABLE, "debug_gpr_save")
        self.assertEqual(block_count_word("x"), "debug_block_x_count")
        self.assertEqual(BLOCK_POLICIES, ("in_order", "random_order", "pick_one"))


class DebugRomDispatcherTest(unittest.TestCase):
    """Several blocks: block table order per policy, modulo dispatcher, per-block counters."""

    NAMES = ("a", "b", "c")

    def _rom(self, policy: str, seed: int = 1) -> DebugRom:
        return _rom(pool=_pool(*self.NAMES), seed=seed, debug_blocks_policy=policy)

    def _table(self, rom: DebugRom) -> list[str]:
        table = _between(rom.generate(), "debug_rom_block_table:", ".option pop")
        return re.findall(r"\.dword debug_block_(\w+)", table)

    def test_in_order_keeps_file_order(self):
        rom = self._rom("in_order")
        self.assertEqual(rom.order, list(self.NAMES))
        self.assertEqual(self._table(rom), list(self.NAMES))
        self.assertIn(".equ DEBUG_ROM_BLOCKS, 3", rom.generate_equates())

    def test_random_order_is_a_seeded_permutation(self):
        orders = {tuple(self._rom("random_order", seed=seed).order) for seed in range(20)}
        for order in orders:
            self.assertEqual(sorted(order), sorted(self.NAMES))
        self.assertGreater(len(orders), 1, "different seeds draw different orders")
        self.assertEqual(self._rom("random_order", seed=7).order, self._rom("random_order", seed=7).order, "reproducible per seed")

    def test_pick_one_keeps_a_single_block(self):
        picks = {self._rom("pick_one", seed=seed).order[0] for seed in range(20)}
        self.assertTrue(picks <= set(self.NAMES))
        self.assertGreater(len(picks), 1)
        rom = self._rom("pick_one")
        self.assertEqual(len(self._table(rom)), 1)
        self.assertIn(".equ DEBUG_ROM_BLOCKS, 1", rom.generate_equates())
        self.assertNotIn("debug_rom_dispatch_modulo", rom.generate())

    def test_modulo_dispatcher_for_several_blocks(self):
        dispatch = _between(self._rom("in_order").generate(), "debug_rom_dispatch:", "debug_rom_epilogue:")
        modulo = "li t1, 3\ndebug_rom_dispatch_modulo:\n    blt t0, t1, debug_rom_dispatch_select\n    sub t0, t0, t1\n    jal zero, debug_rom_dispatch_modulo\ndebug_rom_dispatch_select:"
        self.assertIn(modulo, dispatch)
        self.assertIn("jalr zero, t1, 0", dispatch)

    def test_every_block_gets_a_counter(self):
        runtime = _runtime(pool=_pool(*self.NAMES))
        for name in self.NAMES:
            runtime.variable_manager.get_variable(block_count_word(name))


class DebugBlockWeavingTest(unittest.TestCase):
    """The per-block text the AssemblyWriter appends to the .debug_rom section for a ;#debug_block() body."""

    def test_open_continues_the_rom_section_with_the_block_label_and_counter(self):
        text = _rom().block_open("blk")
        self.assertIn('.section .debug_rom, "ax"', text)
        self.assertIn(".option norvc", text)
        self.assertIn(".globl debug_block_blk\ndebug_block_blk:\n", text)
        self.assertIn("li t1, debug_block_blk_count_pa\n    ld t0, 0(t1)\n    addi t0, t0, 1\n    sd t0, 0(t1)", text)
        self.assertNotIn("debug_cause_mismatch", text)

    def test_open_checks_the_expected_cause(self):
        text = _rom(pool=_pool("blk", expect_cause=2)).block_open("blk")
        self.assertIn("li t1, debug_last_cause_pa\n    ld t0, 0(t1)\n    li t1, 2\n    beq t0, t1, debug_block_blk_cause_ok", text)
        self.assertIn("li t1, debug_cause_mismatch_pa", text)
        self.assertIn("jal zero, debug_rom_fail\ndebug_block_blk_cause_ok:", text)

    def test_open_checks_the_expected_privilege(self):
        text = _rom(pool=_pool("blk", expect_prv=0x21)).block_open("blk")
        self.assertIn("csrr t0, dcsr\n    andi t0, t0, 0x23\n    li t1, 0x21\n    beq t0, t1, debug_block_blk_prv_ok", text)
        self.assertIn("li t1, debug_prv_mismatch_pa", text)

    def test_open_checks_the_expected_dpc_through_a_literal(self):
        rom = _rom(pool=_pool("blk", expect_dpc="halt_point+4"))
        text = rom.block_open("blk")
        self.assertIn("csrr t0, dpc\n    ld t1, debug_block_blk_literal_0\n    beq t0, t1, debug_block_blk_dpc_ok", text)
        self.assertIn("li t1, debug_dpc_mismatch_pa", text)
        self.assertIn("debug_block_blk_literal_0:\n    .dword halt_point+4\n", rom.block_close("blk"))

    def test_open_checks_and_clears_the_hit_bit_of_the_expected_trigger(self):
        mcontrol6 = _rom(pool=_pool("blk", expect_trigger=5)).block_open("blk")
        self.assertIn(
            "csrr t0, tselect\n    csrw dscratch0, t0\n    li t0, 5\n    csrw tselect, t0\n    csrr t0, tdata1\n    li t1, 0x400000\n    and t0, t0, t1\n    csrrc zero, tdata1, t1", mcontrol6
        )
        self.assertIn("csrr t1, dscratch0\n    csrw tselect, t1\n    bnez t0, debug_block_blk_hit_ok", mcontrol6)
        self.assertIn("li t1, debug_hit_mismatch_pa", mcontrol6)
        icount = _rom(pool=_pool("blk", expect_trigger=8)).block_open("blk")
        self.assertIn("li t1, 0x1000000\n", icount, "icount.hit is bit 24")

    def test_close_guards_the_fallthrough(self):
        self.assertEqual(_rom().block_close("blk"), "    jal zero, debug_rom_epilogue\n.option pop\n")

    def test_body_directives(self):
        rom = _rom()
        self.assertEqual(rom.block_body_line("    li t0, 1", "blk"), ["    li t0, 1"])
        self.assertEqual(rom.block_body_line(";#dret", "blk"), [";#dret", "    jal zero, debug_rom_epilogue"])
        self.assertEqual(rom.block_body_line("    ;#test_failed()", "blk"), ["    ;#test_failed()", "    jal zero, debug_rom_fail"])
        with self.assertRaises(ValueError):
            rom.block_body_line("    ;#test_passed()", "blk")
        with self.assertRaises(ValueError):
            rom.block_body_line("    nop", "nope")

    def test_arm_ebreak_step_and_disarm(self):
        rom = _rom()
        self.assertEqual(rom.block_body_line("    ;#debug_arm(type=ebreak)", "blk")[1:], ["    li t0, 0x3b000", "    csrs dcsr, t0"])
        self.assertEqual(rom.block_body_line("    ;#debug_disarm(type=ebreak)", "blk")[1:], ["    li t0, 0x3b000", "    csrc dcsr, t0"])
        self.assertEqual(rom.block_body_line("    ;#debug_arm(type=step)", "blk")[1:], ["    li t0, 0x4", "    csrs dcsr, t0"])
        self.assertEqual(rom.block_body_line("    ;#debug_disarm(type=step)", "blk")[1:], ["    li t0, 0x4", "    csrc dcsr, t0"])
        self.assertEqual(rom.block_body_line("    ;#debug_skip_dpc(size=2)", "blk")[1:], ["    csrr t0, dpc", "    addi t0, t0, 2", "    csrw dpc, t0"])
        self.assertEqual(rom.block_body_line("    ;#debug_skip_dpc", "blk")[1:], ["    csrr t0, dpc", "    addi t0, t0, 4", "    csrw dpc, t0"])

    def test_arm_icount(self):
        lines = _rom().block_body_line("    ;#debug_arm(type=icount, count=6)", "blk")[1:]
        self.assertEqual(lines[:5], [*SAVE_TSELECT, "    li t0, 8", "    csrw tselect, t0", "    csrw tdata1, zero"])
        self.assertEqual(lines[-2:], RESTORE_TSELECT)
        lines = lines[2:-2]
        tdata1 = int(lines[3].split(",")[1], 16)
        self.assertEqual(tdata1 >> 60, 3, "icount type")
        self.assertEqual((tdata1 >> 59) & 1, 1, "dmode")
        self.assertEqual((tdata1 >> 10) & 0x3FFF, 6, "count")
        self.assertEqual(tdata1 & 0x3F, 1, "action = enter debug mode")
        self.assertEqual(lines[4], "    csrw tdata1, t0")
        lines = _rom().block_body_line("    ;#debug_disarm(type=icount)", "blk")[1:]
        self.assertEqual(lines, [*SAVE_TSELECT, "    li t0, 8", "    csrw tselect, t0", "    csrw tdata1, zero", *RESTORE_TSELECT])

    def test_arm_address_trigger_uses_a_rom_literal(self):
        rom = _rom()
        lines = rom.block_body_line("    ;#debug_arm(type=execute, addr=exec_point, index=2)", "blk")[1:]
        self.assertEqual(lines[:5], [*SAVE_TSELECT, "    li t0, 2", "    csrw tselect, t0", "    csrw tdata1, zero"])
        self.assertEqual(lines[-2:], RESTORE_TSELECT)
        lines = lines[2:-2]
        self.assertEqual(lines[3], "    ld t0, debug_block_blk_literal_0")
        self.assertEqual(lines[4], "    csrw tdata2, t0")
        tdata1 = int(lines[5].split(",")[1], 16)
        self.assertEqual(tdata1 >> 60, 6, "mcontrol6 type")
        self.assertEqual((tdata1 >> 59) & 1, 1, "dmode")
        self.assertEqual((tdata1 >> 12) & 0xF, 1, "action = enter debug mode")
        self.assertEqual(tdata1 & 0x7, 0x4, "execute")
        self.assertEqual((tdata1 >> 16) & 0x7, 0, "size 0 (any) unless the directive gives one")
        rom.block_body_line("    ;#debug_arm(type=store, addr=0x80001000)", "blk")
        close = rom.block_close("blk")
        self.assertIn("jal zero, debug_rom_epilogue\n.balign 8\ndebug_block_blk_literal_0:\n    .dword exec_point\ndebug_block_blk_literal_1:\n    .dword 0x80001000\n.option pop", close)

    def test_arm_errors(self):
        rom = _rom()
        for directive in (";#debug_arm(type=icount)", ";#debug_arm(type=load)", ";#debug_arm(type=bogus)", ";#debug_disarm(type=bogus)"):
            with self.assertRaises(ValueError, msg=directive):
                rom.block_body_line(directive, "blk")

    def test_parse_directive_args(self):
        self.assertEqual(parse_directive_args("type=icount, count=6, priv=[m, s]"), {"type": "icount", "count": "6", "priv": "[m, s]"})
        self.assertEqual(parse_directive_args(""), {})


if __name__ == "__main__":
    unittest.main()
