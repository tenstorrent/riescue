# SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC
# SPDX-License-Identifier: Apache-2.0

import unittest

from riescue.riemap.addrgen.types import ExcludedRegion


class TestExcludedRegionCovers(unittest.TestCase):
    _BASE = 0x8000_0000

    def test_interval(self):
        excluded = ExcludedRegion.from_interval(self._BASE, self._BASE + 0x2000)
        self.assertTrue(excluded.covers(self._BASE, 0x2000))
        self.assertTrue(excluded.covers(self._BASE + 0x1000, 0x1000))
        self.assertFalse(excluded.covers(self._BASE, 0x3000))
        self.assertFalse(excluded.covers(self._BASE - 0x1000, 0x2000))

    def test_masked_napot_window(self):
        excluded = ExcludedRegion.from_mask(0xFFFF_FFFF_FFFF_C000, self._BASE)
        self.assertTrue(excluded.covers(self._BASE, 0x4000))
        self.assertTrue(excluded.covers(self._BASE + 0x1000, 0x2000))
        self.assertFalse(excluded.covers(self._BASE, 0x8000))
        self.assertFalse(excluded.covers(self._BASE + 0x4000, 0x1000))

    def test_masked_scattered_bit(self):
        excluded = ExcludedRegion.from_mask(0x1000, 0)
        self.assertTrue(excluded.covers(self._BASE, 0x1000))
        self.assertFalse(excluded.covers(self._BASE + 0x1000, 0x1000))
        self.assertFalse(excluded.covers(self._BASE, 0x2000))
        self.assertFalse(excluded.covers(self._BASE + 0x1000, 0x2000))

    def test_mask_zero_covers_everything(self):
        self.assertTrue(ExcludedRegion.from_mask(0, 0).covers(self._BASE + 0x1000, 0x10_0000))


if __name__ == "__main__":
    unittest.main()
