# SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC
# SPDX-License-Identifier: Apache-2.0

"""
Test fixture Conf whose ``setup(rng)`` takes the test ``RandNum`` and draws in ``__init__``.
"""

from riescue.dtest_framework.config import Conf
from riescue.lib.rand import RandNum


class RngConf(Conf):
    def __init__(self, rng: RandNum):
        super().__init__(rng)
        self.init_rng = rng
        self.draw = rng.random_nbit(32)


def setup(rng: RandNum) -> Conf:
    return RngConf(rng)
