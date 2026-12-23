# SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC
# SPDX-License-Identifier: Apache-2.0
"""
CLI tests for ``;#debug_block()`` on Whisper.

M-mode code cannot enter debug mode by itself and standalone Whisper has no halt-request option, so these tests
generate and compile the test with RiescueD and then drive Whisper interactively themselves: run ``until`` the
halt label, ``enter_debug`` (dcsr.cause = 3), single-step the debug ROM (``run``/``until`` would leave debug mode
first), then run to the end-of-test spin loop. The ROM runs the block, ``;#dret`` resumes at the halt point and the
test code checks the block's store, the restored registers and the ``debug_*`` status words.
"""
import json
import unittest
from pathlib import Path

import riescue
from riescue.lib.toolchain import elf_symbols
from riescue.lib.toolchain.exceptions import ToolchainError, ToolFailureType
from tests.cli_tests.riescued.base_riescued import BaseRiescuedTest
from tests.cli_tests.riescued.debug_rom_driver import WhisperDebugDriver


class DebugBlockTests(WhisperDebugDriver, BaseRiescuedTest):
    TEST = "dtest_framework/tests/debug/debug_block.s"
    CPUCONFIG = "dtest_framework/tests/cpu_config.json"

    def test_debug_block_tb_layout(self):
        """ROM at cpuconfig mmap.io.debug_rom with the default vector layout."""
        self._run_with_cpuconfig(self.CPUCONFIG)

    def test_debug_block_custom_vectors(self):
        """Vector offsets from mmap.io.debug_rom.vectors: everything at the base of a small window."""
        with open(Path(riescue.__file__).parent / self.CPUCONFIG) as f:
            config = json.load(f)
        config["mmap"]["io"]["debug_rom"] = {
            "address": "0x8000001000",
            "size": "0x400",
            "vectors": {"whereto": "0x18", "entry": "0x0", "resume": "0x8", "exception": "0x10", "exit": "0x20", "code": "0x28"},
        }
        cpuconfig = self.test_dir / "cpu_config_compact_rom.json"
        with open(cpuconfig, "w") as f:
            json.dump(config, f, indent=2)
        self._run_with_cpuconfig(str(cpuconfig))

    def test_debug_block_data_window(self):
        """mmap.io.debug_rom.data: the GPR save area and the status words sit in their own window, not in .os_data."""
        with open(Path(riescue.__file__).parent / self.CPUCONFIG) as f:
            config = json.load(f)
        config["mmap"]["io"]["debug_rom"]["data"] = {"address": "0x8000002000", "size": "0x1000"}
        cpuconfig = self.test_dir / "cpu_config_rom_data.json"
        with open(cpuconfig, "w") as f:
            json.dump(config, f, indent=2)
        for rd in self.run_riescued_generator(self.TEST, ["--cpuconfig", str(cpuconfig)], iterations=self.iterations):
            self._halt_into_debug_block(rd)
            # Every store of the fixed ROM part (prologue: GPR save area and status words) lands in the data window
            block = elf_symbols(rd.generated_files.elf)["debug_block_store_marker"]
            stores = []
            with open(rd.run_dir / f"{rd.testname}_whisper.log") as f:
                for line in f:
                    fields = line.split()
                    if len(fields) > 8 and fields[2] == "D" and fields[5] == "m" and int(fields[3], 16) < block:
                        stores.append(int(fields[6], 16))
            self.assertGreaterEqual(len(stores), 31, "the prologue saves 31 GPRs")
            self.assertEqual([hex(addr) for addr in stores if not 0x8000002000 <= addr < 0x8000003000], [], "ROM stores outside mmap.io.debug_rom.data")

    def test_debug_block_fail_path(self):
        """;#test_failed() and an exception in debug mode end in test_failed although step, ebreak and icount are armed."""
        for test in ("dtest_framework/tests/debug/debug_block_fail.s", "dtest_framework/tests/debug/debug_block_excp.s"):
            for rd in self.run_riescued_generator(test, ["--cpuconfig", self.CPUCONFIG], iterations=self.iterations):
                with self.assertRaises(ToolchainError) as raised:
                    self._halt_into_debug_block(rd)
                self.assertEqual(raised.exception.kind, ToolFailureType.TOHOST_FAIL, f"{test}: {raised.exception}")
                equates = self._equates((rd.generated_files.assembly, rd.run_dir / f"{rd.testname}_equates.inc"))
                log = (rd.run_dir / f"{rd.testname}_whisper.log").read_text()
                self.assertEqual(log.count(f" D {equates['DEBUG_ROM_ENTRY']:016x} "), 1, "the failed test came back into debug mode")
                self.assertEqual(log.count(f" D {equates['DEBUG_ROM_EXIT']:016x} "), 1, "the fail path must leave through the ROM exit vector")

    def _run_with_cpuconfig(self, cpuconfig: str) -> None:
        for rd in self.run_riescued_generator(self.TEST, ["--cpuconfig", cpuconfig], iterations=self.iterations):
            self._halt_into_debug_block(rd)


if __name__ == "__main__":
    unittest.main()
