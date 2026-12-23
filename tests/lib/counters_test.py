# SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC
# SPDX-License-Identifier: Apache-2.0
#
import json
import re
import tempfile
import unittest
from pathlib import Path

from riescue.lib.counters import Counters
from riescue.lib.rand import RandNum

EVENTS = {
    "cpu_cycles": {"event_id": "0x30000000", "description": "Event for each CPU cycle"},
    "instructions": {"event_id": "0x34000001", "description": "Event for each retired instruction"},
    "stalls_bst_full": {"event_id": "0x80000000", "description": "Event for each cycle stalled on a full Branch Status Table"},
}
HPM = range(3, 32)


class CountersTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.event_path = Path(tmp.name) / "events.json"
        self.event_path.write_text(json.dumps(EVENTS))

    def init_regs(self, seed: int = 0) -> str:
        return Counters(rng=RandNum(seed=seed)).init_regs(event_path=self.event_path)

    def csr_writes(self, code: str, xlen: int = 64) -> list[tuple[str, int]]:
        "Run the li / csrw / .if XLEN subset that init_regs emits, return the CSR writes in order"
        regs = {"zero": 0}
        active: list[bool] = []
        writes: list[tuple[str, int]] = []
        for line in code.splitlines():
            line = line.split("#", 1)[0].strip()
            if not line:
                continue
            op, *args = re.split(r"[\s,]+", line)
            if op == ".if":
                self.assertEqual(args[:2], ["XLEN", "=="], line)
                active.append(xlen == int(args[2]))
            elif op == ".endif":
                active.pop()
            elif not all(active):
                continue
            elif op == "li":
                regs[args[0]] = int(args[1], 0)
            elif op == "csrw":
                writes.append((args[0], regs[args[1]]))
            else:
                self.fail(f"unexpected instruction {line!r}")
        self.assertEqual(active, [], "unbalanced .if/.endif")
        return writes

    def test_event_ids_go_to_mhpmevent(self):
        "Each mhpmevent3-31 gets the event ID of the event its comment names"
        code = self.init_regs()
        csrs = dict(self.csr_writes(code))
        comments = re.findall(r"# For (\w+), event (\w+) chosen with eventID (\S+)", code)
        self.assertEqual([csr for csr, _, _ in comments], [f"mhpmevent{i}" for i in HPM])
        for csr, event, event_id in comments:
            self.assertEqual(event_id, EVENTS[event]["event_id"])
            self.assertEqual(csrs[csr], int(event_id, 0), csr)

    def test_counters_zeroed(self):
        "Counters start at 0, not at an event ID"
        csrs = dict(self.csr_writes(self.init_regs()))
        for i in HPM:
            self.assertEqual(csrs[f"mhpmcounter{i}"], 0)
        self.assertFalse([csr for csr in csrs if csr.endswith("h")], "RV64 has no mhpmcounterNh")

    def test_rv32_zeroes_high_halves(self):
        csrs = dict(self.csr_writes(self.init_regs(), xlen=32))
        for i in HPM:
            self.assertEqual(csrs[f"mhpmcounter{i}"], 0)
            self.assertEqual(csrs[f"mhpmcounter{i}h"], 0)

    def test_writes_only_counter_csrs_and_mcountinhibit_last(self):
        writes = self.csr_writes(self.init_regs(), xlen=32)
        expected = {"mcountinhibit"}
        for i in HPM:
            expected |= {f"mhpmevent{i}", f"mhpmcounter{i}", f"mhpmcounter{i}h"}
        self.assertEqual(sorted(csr for csr, _ in writes), sorted(expected), "each CSR written once")
        self.assertEqual(writes[-1][0], "mcountinhibit")

    def test_mcountinhibit_bit1_clear(self):
        for seed in range(20):
            mcountinhibit = dict(self.csr_writes(self.init_regs(seed)))["mcountinhibit"]
            self.assertEqual(mcountinhibit & 0b10, 0, f"seed {seed}")
            self.assertLess(mcountinhibit, 1 << 32, f"seed {seed}")

    def test_same_seed_same_code(self):
        self.assertEqual(self.init_regs(seed=5), self.init_regs(seed=5))

    def test_missing_event_file(self):
        with self.assertRaises(FileNotFoundError):
            Counters(rng=RandNum(seed=0)).init_regs(event_path=self.event_path.with_name("missing.json"))


if __name__ == "__main__":
    unittest.main(verbosity=2)
