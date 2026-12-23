# SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC
# SPDX-License-Identifier: Apache-2.0
"""
CLI tests for several ``;#debug_block()`` per test on Whisper: the ROM dispatcher cycles through the block
table, blocks re-arm the next debug-mode entry with ``;#debug_arm`` (icount, execute trigger, ebreak, single
step) and check ``dcsr.cause`` on entry. Whisper is driven interactively as in :mod:`debug_block_test`; its
free-running ``until`` returns at every further debug-mode entry, so one step window is granted per entry.
"""
import unittest

from tests.cli_tests.riescued.base_riescued import BaseRiescuedTest
from tests.cli_tests.riescued.debug_rom_driver import WhisperDebugDriver


class DebugBlocksTests(WhisperDebugDriver, BaseRiescuedTest):
    CPUCONFIG = "dtest_framework/tests/cpu_config.json"
    CHAIN = "dtest_framework/tests/debug/debug_blocks_chain.s"
    POLICY = "dtest_framework/tests/debug/debug_blocks_policy.s"

    def _run(self, test: str, entries: int, *cli_args: str) -> None:
        for rd in self.run_riescued_generator(test, ["--cpuconfig", self.CPUCONFIG, *cli_args], iterations=self.iterations):
            self._halt_into_debug_block(rd, entries=entries)

    def test_debug_blocks_chain(self):
        """Five blocks in file order: haltreq -> icount -> execute trigger -> ebreak -> step, every counter hit once."""
        self._run(self.CHAIN, 5)

    def test_debug_blocks_policy_in_order(self):
        self._run(self.POLICY, 4, "--debug_blocks_policy", "in_order")

    def test_debug_blocks_policy_random_order(self):
        """Seed-drawn order of the three blocks; every block still runs at least once over four entries."""
        self._run(self.POLICY, 4, "--debug_blocks_policy", "random_order")

    def test_debug_blocks_policy_pick_one(self):
        """One seed-drawn block takes all four entries (DEBUG_ROM_BLOCKS == 1)."""
        self._run(self.POLICY, 4, "--debug_blocks_policy", "pick_one")


if __name__ == "__main__":
    unittest.main()
