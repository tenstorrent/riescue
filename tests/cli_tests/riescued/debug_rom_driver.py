# SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC
# SPDX-License-Identifier: Apache-2.0
"""
Whisper driver shared by the ``;#debug_block()`` CLI tests.

M-mode code cannot enter debug mode by itself and standalone Whisper has no halt-request option, so the tests
generate and compile the test with RiescueD and then drive Whisper interactively: run ``until`` the halt label,
``enter_debug`` (dcsr.cause = 3), single-step the debug ROM (``run``/``until`` would leave debug mode first), then
run to the end-of-test spin loop.
"""
import json
import re
from pathlib import Path
from typing import Iterable, Optional

import riescue
from riescue.riescued import RiescueD
from riescue.lib.toolchain import Whisper, elf_symbols

# Functional debug CSRs for Whisper configs that hardwire them to 0
WHISPER_DEBUG_CSRS = {
    "dcsr": {"reset": "0x40000003", "mask": "0x4003be37", "poke_mask": "0x3bfff"},
    "dpc": {"reset": "0x0", "mask": "0xfffffffffffffffe"},
    "dscratch": {"reset": "0x0", "mask": "0xffffffffffffffff"},
    "dscratch1": {"number": "0x7b3", "reset": "0x0", "mask": "0xffffffffffffffff"},
}
# Spin loop every hart ends in after tohost is written (riescue.dtest_framework.runtime.eot), most specific first
EOT_HALT_LOOP_LABELS = ("eot__halt_loop", "eot__halt")
EQUATE_RE = re.compile(r"^\.equ\s+(\w+)\s*,\s*(0x[0-9a-fA-F]+)", re.M)


class WhisperDebugDriver:
    """
    Drives Whisper interactively into the debug ROM of a generated test: ``until`` the halt label,
    ``enter_debug`` (dcsr.cause = 3), ``step`` the ROM, ``until`` the end-of-test loop. Whisper's free-running
    ``until`` returns to the prompt at every later debug-mode entry (armed trigger, ebreak, step), so the
    step/until pair is repeated once per expected entry; spare rounds return at once.
    """

    HALT_LABEL = "debug_halt_point"
    MAX_STEPS = 4096

    def _halt_into_debug_block(self, rd: RiescueD, entries: int = 1) -> None:
        self.assertIsNotNone(rd.toolchain.whisper, "Whisper is needed to run the debug block")
        equate_files = (rd.generated_files.assembly, rd.run_dir / f"{rd.testname}_equates.inc")
        self._drive_debug_entries(rd.toolchain.whisper, rd.generated_files.elf, equate_files, rd.run_dir, rd.testname, entries)

    def _drive_debug_entries(self, whisper: Whisper, elf: Path, equate_files: Iterable[Path], run_dir: Path, testname: str, entries: int = 1, base_config: Optional[Path] = None) -> Path:
        """
        Halt ``elf`` at :attr:`HALT_LABEL`, run ``entries`` debug-mode entries of its ROM and return the Whisper log.

        ``base_config`` is the Whisper config the test was built for (default ``whisper_config.json``); pass the one
        the generator used, so the re-run implements the same CSRs as the original run.
        """
        equates = self._equates(equate_files)
        entry, exception = equates["DEBUG_ROM_ENTRY"], equates["DEBUG_ROM_EXCEPTION"]
        whisper.whisper_config_json = self._debug_whisper_config(run_dir, testname, entry, exception, base_config)

        symbols = elf_symbols(elf)
        halt_loop = next((symbols[name] for name in EOT_HALT_LOOP_LABELS if name in symbols), None)
        self.assertIsNotNone(halt_loop, f"none of {EOT_HALT_LOOP_LABELS} in {elf}")
        self.assertIn(self.HALT_LABEL, symbols, f"{self.HALT_LABEL} not in {elf}")
        # `until` the end-of-test loop (not `run`): the test may already have finished during the single-steps
        commands = [f"until 0x{symbols[self.HALT_LABEL]:x}", "enter_debug"]
        for _ in range(max(1, entries)):
            commands += [f"step {self.MAX_STEPS}", f"until 0x{halt_loop:x}"]
        commands.append("quit")
        iss_log = run_dir / f"{testname}_whisper.log"
        whisper.run_iss(elf_file=elf, output_file=iss_log, cwd=run_dir, timeout=120, interactive_commands=commands)

        marker = f" D {entry:016x} "
        with open(iss_log) as f:
            rom_entries = sum(marker in line for line in f)
        self.assertEqual(rom_entries, entries, f"expected {entries} debug-mode executions of the ROM entry 0x{entry:x}, saw {rom_entries}; see {iss_log}")
        return iss_log

    @staticmethod
    def _equates(equate_files: Iterable[Path]) -> dict[str, int]:
        """DEBUG_ROM_* equates of the generated test (inline in the .S or in <test>_equates.inc)."""
        equates: dict[str, int] = {}
        for path in equate_files:
            if path.exists():
                equates.update({name: int(value, 16) for name, value in EQUATE_RE.findall(path.read_text())})
        return equates

    @staticmethod
    def _debug_whisper_config(run_dir: Path, testname: str, entry: int, exception: int, base_config: Optional[Path] = None) -> Path:
        """``base_config`` (default Whisper config) plus the park loop / trap address on the ROM vectors and functional debug CSRs."""
        with open(base_config or Path(riescue.__file__).parent / "dtest_framework/lib/whisper_config.json") as f:
            config = json.load(f)
        config["debug_park_loop"] = f"0x{entry:x}"
        config["debug_trap_address"] = f"0x{exception:x}"
        csrs = config.setdefault("csr", {})
        for name, functional in WHISPER_DEBUG_CSRS.items():
            csr = csrs.setdefault(name, {})
            if int(str(csr.get("mask", "0")), 0) == 0:
                csr.update(functional)
        out = run_dir / f"{testname}_whisper_config.json"
        with open(out, "w") as f:
            json.dump(config, f, indent=2)
        return out
