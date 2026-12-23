# SPDX-FileCopyrightText: © 2025 Tenstorrent AI ULC
# SPDX-License-Identifier: Apache-2.0

# pyright: strict
"""
Counter logic support for Riescue. Used in multiple places
"""


import json
from pathlib import Path

from riescue.lib.rand import RandNum


class Counters:
    def __init__(self, rng: RandNum):
        self.rng = rng

    def init_regs(self, event_path: Path) -> str:
        """
        Generate M-mode code that programs the hardware performance counters.

        For each of ``mhpmevent3`` to ``mhpmevent31``, write the ``event_id`` of a random event from ``event_path``,
        then zero ``mhpmcounter3`` to ``mhpmcounter31`` (and the ``h`` halves on RV32), since counters hold
        an arbitrary value after reset. Last, write a random ``mcountinhibit``. Clobbers ``t0``.

        :param event_path: JSON file of ``{event_name: {"event_id": ...}}``
        """
        init_code = ""

        json_data = {}
        if not event_path.exists():
            raise FileNotFoundError(f"Event path {event_path} does not exist")
        with open(event_path, "r") as f:
            json_data = json.load(f)

        for i in range(3, 32):
            # pick a random event
            event = self.rng.choice(list(json_data.keys()))
            eventID = json_data[event]["event_id"]
            csr = f"mhpmevent{i}"
            init_code += f"            # For {csr}, event {event} chosen with eventID {eventID}\n"
            init_code += f"            li t0, {eventID}\n"
            init_code += f"            csrw {csr}, t0\n"
            init_code += f"            csrw mhpmcounter{i}, zero\n"

        init_code += "            .if XLEN == 32\n"
        for i in range(3, 32):
            init_code += f"            csrw mhpmcounter{i}h, zero\n"
        init_code += "            .endif\n"

        # inhibit values
        mcountinhibit = 0
        for i in range(32):
            # 10% chance of being inhibitied
            if self.rng.with_probability_of(10):
                mcountinhibit |= 1 << i

        mcountinhibit &= 0xFFFFFFFD  # bit 1 must be 0
        init_code += f"            li t0, {mcountinhibit}\n"
        init_code += "            csrw mcountinhibit, t0\n"

        return init_code
