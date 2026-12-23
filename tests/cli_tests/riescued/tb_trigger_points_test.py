# SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC
# SPDX-License-Identifier: Apache-2.0

"""CLI tests for testbench-provided trigger points (``--tb_trigger_pcs`` / ``--tb_trigger_loads`` / ``--tb_trigger_stores``).

The flow under test is the two-pass one a testbench runs: the ISS executes the ELF standalone with no
points provided, addresses are picked from that run, written to the trickbox block, and the same ELF
runs again. Here Whisper plays both passes; the second one has the hart's block (``TRGP`` header,
then VA / tag / PA per position) poked through the interactive prompt before the test starts.

Both passes must end with the test's pass status. In the second pass the fires are checked per
trigger index, from the handler's ``tb_trigger_points_fired_slot_<i>`` labels in the Whisper log, on
top of the test's own end-of-test check that every armed trigger fired.
"""

import re
from collections import Counter
from pathlib import Path
from typing import Optional, Sequence

from riescue.dtest_framework.runtime.tb_trigger_points import BLOCK_MAGIC, BLOCK_SYMBOL, BLOCK_VERSION, FIRED_SLOT_LABEL, HANDLER_LABEL, SKIPPED_MASK_LABEL, TAG_PTE, position_address
from riescue.lib.toolchain import elf_symbols
from riescue.lib.toolchain.exceptions import ToolchainError, ToolFailureType
from riescue.riescued import RiescueD
from tests.cli_tests.riescued.base_riescued import BaseRiescuedTest

EOT_HALT_LOOP_LABELS = ("eot__halt_loop", "eot__halt")
#: Point tag privilege per --test_priv_mode
TAG_PRIV = {"machine": 3, "super": 1, "user": 0}
#: A point: (VA, tag), or None for an empty position the header still counts
Point = Optional[tuple[int, int]]


class TbTriggerPointsTest(BaseRiescuedTest):
    TEST = "dtest_framework/tests/sdtrig/set_trigger.s"
    FLAGS = ["--tb_trigger_pcs", "3", "--tb_trigger_loads", "2", "--tb_trigger_stores", "2"]
    # --tb_trigger_pcs 3 -> triggers 0-2; 2 loads -> 4, 5; 2 stores -> 6, 7
    SLOTS = [0, 1, 2, 4, 5, 6, 7]

    @staticmethod
    def _fires(log: Path) -> tuple[int, Counter]:
        """Handler entries and fires per trigger index in a Whisper log."""
        entries = 0
        fired: Counter = Counter()
        with open(log) as f:
            for line in f:
                if line.startswith(f"{HANDLER_LABEL}:"):
                    entries += 1
                elif line.startswith(FIRED_SLOT_LABEL):
                    fired[int(line[len(FIRED_SLOT_LABEL) :].rstrip(":\n"))] += 1
        return entries, fired

    def _assert_first_pass_untouched(self, rd: RiescueD):
        """Pass 1: nothing provided, nothing armed; riescued itself checked that the test passed."""
        self.assertEqual(self._fires(rd.run_dir / f"{rd.testname}_whisper.log"), (0, Counter()))

    def _second_pass(
        self, rd: RiescueD, pcs: Sequence[Point], loads: Optional[Sequence[Point]] = None, stores: Optional[Sequence[Point]] = None, name: str = "pass2", peek: str = "", header: Optional[int] = None
    ) -> tuple[int, Counter]:
        """Run the ELF again with this hart's trigger point block filled: the header counts ``len(pcs)`` / ``len(loads)`` /
        ``len(stores)`` and each point goes to its fixed position. The run must end with the test's pass status
        (``run_iss`` raises a ToolchainError otherwise); returns the handler entries and the fires per trigger index."""
        loads, stores = loads or (), stores or ()
        whisper = rd.toolchain.whisper
        assert whisper is not None
        elf = rd.generated_files.elf
        symbols = elf_symbols(elf)
        block = symbols[BLOCK_SYMBOL]  # hart 0 (mhartid 0): base + 0 * stride
        halt_loop = next(symbols[name] for name in EOT_HALT_LOOP_LABELS if name in symbols)
        if header is None:
            header = (BLOCK_MAGIC << 32) | (BLOCK_VERSION << 24) | (len(pcs) << 16) | (len(loads) << 8) | len(stores)
        commands = []

        def poke(address: int, value: int):
            # Whisper pokes memory a word at a time
            commands.extend([f"poke m 0x{address:x} 0x{value & 0xFFFFFFFF:x}", f"poke m 0x{address + 4:x} 0x{value >> 32:x}"])

        poke(block, header)
        for type_index, points in enumerate((pcs, loads, stores)):
            for index, point in enumerate(points):
                if point is not None:
                    va, tag = point
                    position = position_address(block, 4 * type_index + index)
                    poke(position, va)
                    poke(position + 8, tag)
        commands += [f"until 0x{halt_loop:x}"]
        if peek:
            # the doubleword at symbol ``peek`` once the test ended, as two words (low, high)
            commands += [f"peek m 0x{symbols[peek]:x}", f"peek m 0x{symbols[peek] + 4:x}"]
        commands += ["quit"]
        log = rd.run_dir / f"{rd.testname}_{name}_whisper.log"
        whisper.run_iss(elf_file=elf, output_file=log, cwd=rd.run_dir, timeout=120, interactive_commands=commands)
        console = whisper.console_file.read_text()
        self.assertIn("Successful stop", console, "the second pass must end with the test's pass status")
        self.assertNotIn("Failed stop", console)
        self.peeked = [int(word, 16) for word in re.findall(r"^0x[0-9a-fA-F]+: (0x[0-9a-fA-F]+)$", console, re.M)]  # "peek m" prints "<address>: <word>"
        return self._fires(log)

    def _points(self, rd: RiescueD, tag: int) -> tuple[Sequence[Point], Sequence[Point], Sequence[Point]]:
        """Test code / data addresses the run reaches. ELF symbols are the virtual addresses the test uses."""
        symbols = elf_symbols(rd.generated_files.elf)
        pcs = [(symbols[f"st_code_{i}"], tag) for i in (2, 5, 7)]
        loads = [(symbols["rmbp_a_lin"], tag), (symbols["rmbp_c_lin"] + 24, tag)]
        stores = [(symbols["rmbp_b_lin"], tag), (symbols["rmbp_d_lin"] + 32, tag)]
        return pcs, loads, stores

    def _two_pass(self, priv: str = "machine", *cli_args: str):
        args = ["--run_iss", *self.FLAGS, "--test_priv_mode", priv, *cli_args]
        for rd in self.run_riescued(testname=self.TEST, cli_args=args, iterations=self.iterations):
            self._assert_first_pass_untouched(rd)
            # Pass 2: every provided point fires exactly once and the test's own checks still pass
            entries, fired = self._second_pass(rd, *self._points(rd, TAG_PRIV[priv]))
            self.assertEqual(dict(fired), {slot: 1 for slot in self.SLOTS})
            self.assertEqual(entries, len(self.SLOTS), "one trap per fire")

    def test_two_pass_flow(self):
        self._two_pass()

    def test_two_pass_flow_interrupts_disabled(self):
        """mstatus.MIE=0 would keep the triggers from matching in M-mode; the loader sets MIE."""
        self._two_pass("machine", "--interrupts_disabled")

    def test_two_pass_flow_bare_supervisor_and_user(self):
        self._two_pass("super", "--test_paging_mode", "disable")
        self._two_pass("user", "--test_paging_mode", "disable")

    def test_two_pass_flow_paged(self):
        """The block carries virtual addresses, so paged tests work: each point is armed for the mode in its tag."""
        self._two_pass("super", "--test_paging_mode", "sv39")
        self._two_pass("user", "--test_paging_mode", "sv48")

    def test_partial_points(self):
        """The header counts fewer points than requested: only those are armed and expected to fire."""
        for rd in self.run_riescued(testname=self.TEST, cli_args=["--run_iss", *self.FLAGS], iterations=1):
            symbols = elf_symbols(rd.generated_files.elf)
            entries, fired = self._second_pass(rd, [(symbols["st_code_4"], 3)], [], [(symbols["rmbp_d_lin"] + 32, 3)])
            self.assertEqual((entries, dict(fired)), (2, {0: 1, 6: 1}))

    def test_more_points_than_requested_are_skipped(self):
        """rv_tester may write 4 PCs, 4 loads and 4 stores; the ones past --tb_trigger_* are skipped, not a failure."""
        for rd in self.run_riescued(testname=self.TEST, cli_args=["--run_iss", *self.FLAGS], iterations=1):
            pcs, loads, stores = self._points(rd, 3)
            symbols = elf_symbols(rd.generated_files.elf)
            extra = (symbols["st_code_1"], 3)
            entries, fired = self._second_pass(rd, [*pcs, extra], [*loads, extra, extra], [*stores, extra, extra], peek=SKIPPED_MASK_LABEL)
            self.assertEqual(dict(fired), {slot: 1 for slot in self.SLOTS})
            self.assertEqual(self.peeked[-2] | self.peeked[-1] << 32, (1 << 3) | (1 << 6) | (1 << 7) | (1 << 10) | (1 << 11))

    def test_point_never_reached_fails_the_second_pass(self):
        """A provided point the run never reaches (here the test's failure path, a load point on an address that is
        only stored to, and a point tagged with a mode the code does not run in) must fail the test, not pass with fewer fires."""
        for rd in self.run_riescued(testname=self.TEST, cli_args=["--run_iss", *self.FLAGS, "--test_priv_mode", "super", "--test_paging_mode", "sv39"], iterations=2):
            symbols = elf_symbols(rd.generated_files.elf)
            cases = (
                ("unreached_pc", [(symbols["set_trigger_fail"], 1)], []),
                ("unreached_load", [(symbols["st_code_2"], 1)], [(symbols["rmbp_a_lin"] + 0x800, 1)]),
                ("wrong_mode", [(symbols["st_code_2"], 0)], []),  # S-mode code, tagged U
            )
            for name, pcs, loads in cases:
                with self.subTest(name):
                    with self.assertRaises(ToolchainError) as raised:
                        self._second_pass(rd, pcs, loads, name=name)
                    self.assertEqual(raised.exception.kind, ToolFailureType.TOHOST_FAIL)

    def test_unusable_block_fails(self):
        """A header the loader cannot use fails the test: unknown version, a count above 4, a counted but empty position, a reserved privilege."""
        for rd in self.run_riescued(testname=self.TEST, cli_args=["--run_iss", *self.FLAGS], iterations=1):
            symbols = elf_symbols(rd.generated_files.elf)
            point = (symbols["st_code_2"], 3)
            cases = (
                ("version_2", [point], (BLOCK_MAGIC << 32) | (2 << 24) | (1 << 16)),
                ("count_5", [point], (BLOCK_MAGIC << 32) | (BLOCK_VERSION << 24) | (5 << 16)),
                ("empty_position", [None], None),
                ("reserved_priv", [(symbols["st_code_2"], 2)], None),
            )
            for name, pcs, header in cases:
                with self.subTest(name):
                    with self.assertRaises(ToolchainError) as raised:
                        self._second_pass(rd, pcs, name=name, header=header)
                    self.assertEqual(raised.exception.kind, ToolFailureType.TOHOST_FAIL)

    def test_points_that_are_not_stimulus_are_skipped(self):
        """rv_tester may pick points in the runtime (trap handler, scheduler, end of test, its data), page-table accesses,
        or M-mode points in an S/U test. The loader does not arm them, records their positions in the skipped mask, and
        the test still passes on the points it did arm."""
        for rd in self.run_riescued(testname=self.TEST, cli_args=["--run_iss", *self.FLAGS, "--test_priv_mode", "super", "--test_paging_mode", "disable"], iterations=1):
            symbols = elf_symbols(rd.generated_files.elf)
            pcs = [(symbols["scheduler__dispatch"], 1), (symbols["st_code_4"], 1), (symbols["st_code_5"], 3)]
            loads = [(symbols["__section_hart_context"] + 8, 1), (symbols["rmbp_a_lin"], 1 | TAG_PTE)]
            stores = [(symbols["__section_os_data"] + 0x10, 1)]
            entries, fired = self._second_pass(rd, pcs, loads, stores, peek=SKIPPED_MASK_LABEL)
            # PC 0 (scheduler), PC 2 (M-mode tag), load 4 (hart context), load 5 (PTE) and store 8 (os data) are skipped; PC 1 fires
            self.assertEqual((entries, dict(fired)), (1, {1: 1}))
            self.assertEqual(self.peeked[-2] | self.peeked[-1] << 32, (1 << 0) | (1 << 2) | (1 << 4) | (1 << 5) | (1 << 8))

    def test_m_mode_points_outside_dram_are_skipped(self):
        """In a machine-mode test rv_tester may pick boot ROM code and data or an MMR access, which run before the
        loader arms anything. Those M-mode points are outside the cpuconfig's DRAM: skipped, not armed and left unreached."""
        for rd in self.run_riescued(testname=self.TEST, cli_args=["--run_iss", *self.FLAGS], iterations=1):
            symbols = elf_symbols(rd.generated_files.elf)
            pcs = [(0x1039E, 3), (symbols["st_code_4"], 3)]
            loads = [(0x19008, 3)]
            stores = [(0x42000020, 3)]
            entries, fired = self._second_pass(rd, pcs, loads, stores, peek=SKIPPED_MASK_LABEL)
            # PC 0 (boot ROM), load 4 (boot ROM data) and store 8 (MMR) are skipped; PC 1 fires
            self.assertEqual((entries, dict(fired)), (1, {1: 1}))
            self.assertEqual(self.peeked[-2] | self.peeked[-1] << 32, (1 << 0) | (1 << 4) | (1 << 8))

    def test_block_that_arms_nothing_fails(self):
        """A block whose points are all skipped (here the M-mode runtime and the boot ROM), or whose header counts no
        points, arms nothing. That fails the test instead of passing without testing anything."""
        for rd in self.run_riescued(testname=self.TEST, cli_args=["--run_iss", *self.FLAGS], iterations=1):
            symbols = elf_symbols(rd.generated_files.elf)
            cases = (
                ("all_skipped", [(symbols["scheduler__dispatch"], 3), (0x1039E, 3)], [(symbols["__section_os_data"] + 0x10, 3)]),
                ("no_points", [], []),
            )
            for name, pcs, loads in cases:
                with self.subTest(name):
                    with self.assertRaises(ToolchainError) as raised:
                        self._second_pass(rd, pcs, loads, name=name)
                    self.assertEqual(raised.exception.kind, ToolFailureType.TOHOST_FAIL)


if __name__ == "__main__":
    import unittest

    unittest.main()
