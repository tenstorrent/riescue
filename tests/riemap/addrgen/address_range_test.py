# SPDX-FileCopyrightText: © 2025 Tenstorrent AI ULC
# SPDX-License-Identifier: Apache-2.0

import random
import unittest
from typing import Iterator, List, Tuple

from riescue.riemap.addrgen.address_range import address_range_set, segment_range_set, AddressRangeSet


class AddressRangeTest(unittest.TestCase):
    """
    Test the addrgen module. Target AddressRangeSet
    """

    def setUp(self):
        self.range = address_range_set()

    def test_address_range_set(self):
        """
        basic API test, making sure that add and query work as expected
        """
        # address_range_set should return an AddressRangeSet
        self.assertIsInstance(self.range, AddressRangeSet)

        # Check `add` method
        self.range.add((0x1000, 0x2000))
        self.range.add((0x3000, 0x4000))

        # Check `len` method
        self.assertEqual(len(self.range), 2)

        # Check `iter` method
        self.assertIsInstance(iter(self.range), Iterator)
        for i in self.range:
            self.assertIsInstance(i, tuple, f"iterating through range should return tuple, got {type(i)}")  # Replace this if AddressRange

        # Check `str` method has hex addresses
        self.assertIn("0x", str(self.range))
        self.assertIn("(0x1000, 0x2000), (0x3000, 0x4000)", str(self.range))

        # Check `overlap` method
        self.assertEqual(self.range.overlap((0x2000, 0x3000)), [(0x1000, 0x2000), (0x3000, 0x4000)])
        self.assertEqual(self.range.overlap((0x0000, 0x2000)), [(0x1000, 0x2000)])
        self.assertEqual(self.range.overlap((0x3000, 0x5000)), [(0x3000, 0x4000)])

    def test_address_range_set_zero_length(self):
        """
        Test that adding a zero-length range still works correctly
        """
        self.range.add((0xFFF, 0xFFF))
        self.assertEqual(len(self.range), 1)
        self.assertIn((0xFFF, 0xFFF), self.range)

        self.assertEqual(self.range.overlap((0x0, 0xFFF)), [(0xFFF, 0xFFF)])
        self.range.add((0x0, 0xF00))
        self.assertEqual(self.range.overlap((0x0, 0x1000)), [(0x0, 0xF00), (0xFFF, 0xFFF)])

        self.range.add((0x2000, 0x2FFF))
        self.assertEqual(self.range.overlap((0x0, 0x1000)), [(0x0, 0xF00), (0xFFF, 0xFFF)])

    def test_add_coalesces_overlapping_touching_and_nested_ranges(self):
        self.range.add((0x1000, 0x1FFF))
        self.range.add((0x2000, 0x2FFF))
        self.range.add((0x1800, 0x27FF))
        self.range.add((0x4000, 0x4FFF))
        self.range.add((0x4100, 0x41FF))
        self.assertEqual(list(self.range), [(0x1000, 0x2FFF), (0x4000, 0x4FFF)])
        self.range.add((0x3000, 0x3FFF))
        self.assertEqual(list(self.range), [(0x1000, 0x4FFF)])

    def test_bounds_of_the_address_domain(self):
        top = (1 << 64) - 1
        self.range.add((0, 1))
        self.range.add((top - 0xFFF, top))
        self.assertEqual(self.range.overlap((0, 0)), [(0, 1)])
        self.assertEqual(self.range.overlap((top, top)), [(top - 0xFFF, top)])
        self.assertEqual(self.range.overlap((2, top - 0x1000)), [])

    def test_segment_set_keeps_abutting_ranges_apart(self):
        segments = segment_range_set([(0x2000, 0x2FFF), (0x1000, 0x1FFF)])
        segments.add((0x3000, 0x3FFF))
        self.assertEqual(list(segments), [(0x1000, 0x1FFF), (0x2000, 0x2FFF), (0x3000, 0x3FFF)])
        self.assertEqual(segments.overlap((0x1FFF, 0x2000)), [(0x1000, 0x1FFF), (0x2000, 0x2FFF)])
        segments.add((0x2800, 0x37FF))
        self.assertEqual(list(segments), [(0x1000, 0x1FFF), (0x2000, 0x3FFF)])
        copied = address_range_set(segments)
        copied.add((0x0, 0xFFF))
        self.assertEqual(list(copied), [(0x0, 0xFFF), (0x1000, 0x1FFF), (0x2000, 0x3FFF)])

    def test_release_splits_and_drops_covered_ranges(self):
        self.range.add((0x1000, 0x1FFF))
        self.range.add((0x3000, 0x3FFF))
        self.range.add((0x5000, 0x5FFF))
        self.assertEqual(self.range.release((0x1800, 0x37FF)), [(0x1800, 0x1FFF), (0x3000, 0x37FF)])
        self.assertEqual(list(self.range), [(0x1000, 0x17FF), (0x3800, 0x3FFF), (0x5000, 0x5FFF)])
        self.assertEqual(self.range.release((0x5400, 0x57FF)), [(0x5400, 0x57FF)])
        self.assertEqual(list(self.range), [(0x1000, 0x17FF), (0x3800, 0x3FFF), (0x5000, 0x53FF), (0x5800, 0x5FFF)])
        self.assertEqual(self.range.release((0x2000, 0x2FFF)), [])
        self.assertEqual(self.range.release((0, 0xFFFF)), [(0x1000, 0x17FF), (0x3800, 0x3FFF), (0x5000, 0x53FF), (0x5800, 0x5FFF)])
        self.assertEqual(len(self.range), 0)

    def test_release_matches_a_brute_force_reference(self):
        rng = random.Random(11)
        for _ in range(50):
            ranges = address_range_set()
            covered = set()
            for _ in range(rng.randrange(1, 40)):
                start = rng.randrange(0, 200)
                end = start + rng.randrange(0, 12)
                if rng.random() < 0.5:
                    ranges.add((start, end))
                    covered.update(range(start, end + 1))
                else:
                    expected = _runs(covered & set(range(start, end + 1)))
                    self.assertEqual(ranges.release((start, end)), expected)
                    covered.difference_update(range(start, end + 1))
                self.assertEqual(list(ranges), _runs(covered))

    def test_copy_is_independent(self):
        self.range.add((0x1000, 0x1FFF))
        copied = address_range_set(self.range)
        copied.add((0x3000, 0x3FFF))
        self.assertEqual(list(self.range), [(0x1000, 0x1FFF)])
        self.assertEqual(list(copied), [(0x1000, 0x1FFF), (0x3000, 0x3FFF)])

    def test_matches_a_brute_force_reference(self):
        rng = random.Random(7)
        for _ in range(50):
            ranges = address_range_set()
            covered = set()
            for _ in range(rng.randrange(1, 40)):
                start = rng.randrange(0, 200)
                end = start + rng.randrange(0, 12)
                ranges.add((start, end))
                covered.update(range(start, end + 1))
                self.assertEqual(list(ranges), _runs(covered))
                self.assertEqual(len(ranges), len(_runs(covered)))
                lo = rng.randrange(0, 220)
                hi = lo + rng.randrange(0, 30)
                expected = [(s, e) for s, e in _runs(covered) if s <= hi and lo <= e]
                self.assertEqual(ranges.overlap((lo, hi)), expected)


def _runs(covered: set) -> List[Tuple[int, int]]:
    """Maximal runs of consecutive integers in ``covered``."""
    runs: List[Tuple[int, int]] = []
    for value in sorted(covered):
        if runs and value == runs[-1][1] + 1:
            runs[-1] = (runs[-1][0], value)
        else:
            runs.append((value, value))
    return runs


if __name__ == "__main__":
    unittest.main(verbosity=2)
