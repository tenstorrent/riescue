# SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC
# SPDX-License-Identifier: Apache-2.0

"""CLI tests for ``--set_trigger N`` / ``--set_trigger_types``.

Targets ``riescue/dtest_framework/tests/sdtrig/set_trigger.s``, which supplies a
``;#rand_mem_breakpoint_pool`` (data) and a ``;#rand_code_breakpoint_pool`` (code labels), checks its
registers and memory after running through both and, with ``;#set_trigger_expect_all_fired``, fails
at the end unless every armed trigger fired. On top of the test's own check, each test here reads the
Whisper log for the handler's per-slot labels (``rand_mem_bp_fired_slot_<index>``), so the expected
fires are checked per trigger index and "the test passed" cannot mean "nothing fired".
"""

from collections import Counter

from riescue.dtest_framework.runtime.rand_mem_breakpoint import SetTriggerError
from riescue.lib.toolchain.exceptions import ToolFailureType
from tests.cli_tests.riescued.base_riescued import BaseRiescuedTest

ALL_TYPES = "execute,load,store,load_store,icount"
EXECUTE_SLOTS = [0, 1, 2, 3]
DATA_SLOTS = [4, 5, 6, 7]
ICOUNT_SLOT = 8


class SetTriggerTest(BaseRiescuedTest):
    TEST = "dtest_framework/tests/sdtrig/set_trigger.s"
    UNREACHED_TEST = "dtest_framework/tests/sdtrig/set_trigger_unreached.s"
    HANDLER = "rand_mem_bp_handler:"
    FIRED_SLOT = "rand_mem_bp_fired_slot_"

    def _fires(self, *cli_args: str) -> list[tuple[int, Counter]]:
        """Run the test for every iteration seed; per run, the handler entries and the fires of each trigger index."""
        runs = []
        for rd in self.run_riescued(testname=self.TEST, cli_args=["--run_iss", *cli_args], iterations=self.iterations):
            entries = 0
            slots: Counter = Counter()
            with open(rd.run_dir / f"{rd.testname}_whisper.log") as f:
                for line in f:
                    if line.startswith(self.HANDLER):
                        entries += 1
                    elif line.startswith(self.FIRED_SLOT):
                        slots[int(line[len(self.FIRED_SLOT) :].rstrip(":\n"))] += 1
            runs.append((entries, slots))
        return runs

    def _assert_each_fired_once(self, runs: list[tuple[int, Counter]], slots: list[int]):
        for entries, fired in runs:
            self.assertEqual(dict(fired), {slot: 1 for slot in slots})
            self.assertEqual(entries, len(slots), "one trap per fire")

    def test_off_by_default(self):
        self.assertEqual([(entries, dict(fired)) for entries, fired in self._fires()], [(0, {})] * self.iterations)

    def test_all_types_machine(self):
        """Machine-mode test: 4 execute breakpoints + 4 watchpoints (no icount: no S/U code runs), each fires once."""
        self._assert_each_fired_once(self._fires("--set_trigger", "9", "--set_trigger_types", ALL_TYPES), EXECUTE_SLOTS + DATA_SLOTS)

    def test_machine_interrupts_disabled(self):
        """With mstatus.MIE=0 the triggers would not match in M-mode; the loader sets MIE so they still fire."""
        self._assert_each_fired_once(self._fires("--set_trigger", "8", "--set_trigger_types", ALL_TYPES, "--interrupts_disabled"), EXECUTE_SLOTS + DATA_SLOTS)

    def test_all_types_super_paging(self):
        """S-mode under sv39: all nine slots, the code labels are virtual addresses."""
        runs = self._fires("--set_trigger", "9", "--set_trigger_types", ALL_TYPES, "--test_priv_mode", "super", "--test_paging_mode", "sv39", "--rand_mem_icount_density", "often")
        self._assert_each_fired_once(runs, EXECUTE_SLOTS + DATA_SLOTS + [ICOUNT_SLOT])

    def test_all_types_user_paging(self):
        runs = self._fires("--set_trigger", "9", "--set_trigger_types", ALL_TYPES, "--test_priv_mode", "user", "--test_paging_mode", "sv48", "--rand_mem_icount_density", "often")
        self._assert_each_fired_once(runs, EXECUTE_SLOTS + DATA_SLOTS + [ICOUNT_SLOT])

    def test_super_interrupts_disabled(self):
        runs = self._fires("--set_trigger", "8", "--set_trigger_types", "execute,load,store,load_store", "--test_priv_mode", "super", "--test_paging_mode", "sv39", "--interrupts_disabled")
        self._assert_each_fired_once(runs, EXECUTE_SLOTS + DATA_SLOTS)

    def test_execute_only(self):
        self._assert_each_fired_once(self._fires("--set_trigger", "4", "--set_trigger_types", "execute"), EXECUTE_SLOTS)

    def test_default_types(self):
        """Default types are the watchpoints and icount; three watchpoints in a machine-mode test."""
        self._assert_each_fired_once(self._fires("--set_trigger", "3"), DATA_SLOTS[:3])

    def test_n_equal_to_pool_size(self):
        """Four watchpoints on a pool of four addresses: no spare address to move to, so a re-arm budget must not
        put a trigger back on a watched address; each fires once and is disabled."""
        runs = self._fires("--set_trigger", "4", "--set_trigger_types", "load,store,load_store", "--rand_mem_max_fires", "40", "--repeat_times", "2")
        self._assert_each_fired_once(runs, DATA_SLOTS)

    def test_rearm_budget_and_repeats(self):
        """A re-arm budget moves fired triggers through the spare addresses across test repeats."""
        for entries, fired in self._fires("--set_trigger", "6", "--set_trigger_types", "execute,load", "--rand_mem_max_fires", "40", "--repeat_times", "3"):
            self.assertEqual(len(fired), 6, fired)
            self.assertTrue(set(fired) <= set(EXECUTE_SLOTS + DATA_SLOTS), fired)
            self.assertGreater(sum(fired.values()), 6, "triggers were re-armed on spare addresses and fired again")
            self.assertEqual(entries, sum(fired.values()), "one trap per fire")

    def test_icount_only_user(self):
        runs = self._fires("--set_trigger", "1", "--set_trigger_types", "icount", "--test_priv_mode", "user", "--rand_mem_icount_density", "often", "--rand_mem_max_fires", "30", "--repeat_times", "3")
        for entries, fired in runs:
            self.assertEqual(list(fired), [ICOUNT_SLOT])
            self.assertGreaterEqual(fired[ICOUNT_SLOT], 2, "re-armed with a fresh count")

    def test_cannot_arm_is_an_error(self):
        """Nothing to arm (icount only in a machine-mode test, BREAKPOINT delegated by the user): generation fails."""
        for cli_args in (["--set_trigger", "2", "--set_trigger_types", "icount"], ["--set_trigger", "2", "--deleg_excp_to", "super"]):
            with self.subTest(cli_args=cli_args), self.assertRaises(SetTriggerError):
                self.run_riescued_cli(["--testname", self.TEST, "--run_iss", *cli_args, "--seed", "1", "--run_dir", str(self.test_dir / "cannot_arm")])

    def test_unreached_trigger_fails_the_test(self):
        """;#set_trigger_expect_all_fired: a watchpoint on an address the test never accesses fails the run."""
        self.expect_toolchain_failure(
            testname=self.UNREACHED_TEST, cli_args=["--run_iss", "--set_trigger", "2", "--set_trigger_types", "load_store"], failure_kind=ToolFailureType.TOHOST_FAIL, iterations=2
        )
        # the same test passes when no trigger is armed
        self.run_riescued(testname=self.UNREACHED_TEST, cli_args=["--run_iss"], iterations=1)


if __name__ == "__main__":
    import unittest

    unittest.main()
