# SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC
# SPDX-License-Identifier: Apache-2.0

import random
import unittest
from unittest.mock import patch

import riescue.lib.enums as RV
from riescue.lib.rand import RandNum
from riescue.riemap.addrgen.address_space import AddressSpace, _mask_bits
from riescue.riemap.addrgen.exceptions import AddrGenError
from riescue.riemap.addrgen.types import AddressConstraint


class AddressSpaceTest(unittest.TestCase):
    """
    Test the addrgen module. Target AddressSpace
    """

    def setUp(self):
        self.rng = RandNum(0)

    @patch("riescue.riemap.addrgen.address_space.log")
    def test_address_space(self, mock_log):
        address_space = AddressSpace(self.rng, RV.AddressType.PHYSICAL)
        self.assertEqual(len(address_space.clusters), 64)

        address_space.define_segment(
            RV.AddressQualifiers.ADDRESS_DRAM,
            start=0x8000_0000,
            end=0x8000_0FFF,
        )
        constraint = AddressConstraint(
            type=RV.AddressType.PHYSICAL,
            bits=32,
            size=0x1000,
            mask=0xFFFF_FFFF,
            start=0x8000_0000,
            end=0x8000_0FFF,
            qualifiers={RV.AddressQualifiers.ADDRESS_DRAM},
        )
        self.assertEqual(address_space.generate_address(constraint), 0x8000_0000)

    def test_window_at_address_zero_is_reachable(self):
        """Address 0 belongs to a cluster, so a window anchored there can still be drawn."""
        address_space = AddressSpace(self.rng, RV.AddressType.LINEAR)
        address_space.define_segment(
            RV.AddressQualifiers.ADDRESS_LINEAR,
            start=0,
            end=0x1FFF,
        )
        constraint = AddressConstraint(
            type=RV.AddressType.LINEAR,
            bits=64,
            size=0x20,
            mask=0xFFFF_FFFF_FFFF_FFFF,
            start=0,
            end=0x1F,
            qualifiers={RV.AddressQualifiers.ADDRESS_LINEAR},
        )

        self.assertEqual(address_space.generate_address(constraint), 0)

    def test_generation_may_span_adjacent_clusters(self):
        address_space = AddressSpace(self.rng, RV.AddressType.PHYSICAL)
        address_space.define_segment(
            RV.AddressQualifiers.ADDRESS_DRAM,
            start=0xF00,
            end=0x10FF,
        )
        constraint = AddressConstraint(
            type=RV.AddressType.PHYSICAL,
            bits=16,
            size=0x200,
            mask=0xFFFF,
            start=0xF00,
            end=0x10FF,
            qualifiers={RV.AddressQualifiers.ADDRESS_DRAM},
        )

        self.assertEqual(address_space.generate_address(constraint), 0xF00)

    def test_allocation_never_straddles_abutting_segments(self):
        """Two abutting segments in one cluster stay separate: a request only their union fits fails."""
        dram = RV.AddressQualifiers.ADDRESS_DRAM
        constraint = AddressConstraint(type=RV.AddressType.PHYSICAL, bits=40, size=0x2000, mask=0xFF_FFFF_F000, qualifiers={dram})
        for seed in range(20):
            address_space = AddressSpace(RandNum(seed), RV.AddressType.PHYSICAL)
            address_space.define_segment(dram, start=0x8000_0000, end=0x8000_0FFF)
            address_space.define_segment(dram, start=0x8000_1000, end=0x8000_1FFF)
            with self.assertRaises(AddrGenError):
                address_space.generate_address(constraint)

        address_space = AddressSpace(self.rng, RV.AddressType.PHYSICAL)
        address_space.define_segment(dram, start=0x8000_0000, end=0x8000_1FFF)
        self.assertEqual(address_space.generate_address(constraint), 0x8000_0000)


class ClusterMaskTest(unittest.TestCase):
    """find_clusters' bit-mask cluster sets against the SortedSet logic they replaced."""

    @staticmethod
    def _reference_possible(address_mask, address_bits, or_mask):
        if or_mask >> address_bits:
            return []
        forced_high_bit = min(or_mask.bit_length(), address_bits) - 1
        clusters = [forced_high_bit] if forced_high_bit >= 0 else []
        for i in range(forced_high_bit + 1, min(address_mask.bit_length(), address_bits)):
            if (address_mask >> i) & 1:
                clusters.append(i)
        return clusters

    def test_possible_clusters_match_reference(self):
        rnd = random.Random(11)
        space = AddressSpace(RandNum(0), RV.AddressType.PHYSICAL)
        for _ in range(2000):
            bits = rnd.randint(1, 64)
            mask = rnd.getrandbits(64) & ~rnd.getrandbits(64)
            or_mask = rnd.getrandbits(rnd.randint(0, 66)) if rnd.random() < 0.5 else 0
            self.assertEqual(_mask_bits(space._possible_cluster_mask(mask, bits, or_mask)), self._reference_possible(mask, bits, or_mask))

    def test_find_clusters_is_ascending_and_filtered(self):
        space = AddressSpace(RandNum(0), RV.AddressType.PHYSICAL)
        space.define_segment(RV.AddressQualifiers.ADDRESS_DRAM, 0x8000_0000, (1 << 58) - 1)
        space.define_segment(RV.AddressQualifiers.ADDRESS_MMIO, 0x1000_0000, 0x1FFF_FFFF)
        dram = AddressConstraint(type=RV.AddressType.PHYSICAL, bits=64, size=0x1000, mask=0xFFFF_FFFF_FFFF_F000, qualifiers={RV.AddressQualifiers.ADDRESS_DRAM})
        found = space.find_clusters(dram)
        self.assertEqual(found, sorted(found))
        # DRAM clusters only, and never the non-secure-forbidden bit-55 cluster.
        self.assertEqual(found, [i for i in range(31, 58) if i != 55])
        bounded = AddressConstraint(type=RV.AddressType.PHYSICAL, bits=64, size=0x1000, mask=0xFFFF_FFFF_FFFF_F000, start=1 << 40, end=(1 << 42) - 1, qualifiers={RV.AddressQualifiers.ADDRESS_DRAM})
        self.assertEqual(space.find_clusters(bounded), [40, 41])
        mmio = AddressConstraint(type=RV.AddressType.PHYSICAL, bits=32, size=0x1000, mask=0xFFFF_F000, qualifiers={RV.AddressQualifiers.ADDRESS_MMIO})
        self.assertEqual(space.find_clusters(mmio), [28])

    def test_generate_address_leaves_the_callers_constraint_alone(self):
        space = AddressSpace(RandNum(0), RV.AddressType.LINEAR)
        space.define_segment(RV.AddressQualifiers.ADDRESS_LINEAR, 0x1000, 0xFFFF_FFFF)
        constraint = AddressConstraint(type=RV.AddressType.LINEAR, bits=32, size=0x1000, mask=0xFFFF_F000)
        space.generate_address(constraint)
        self.assertEqual(constraint.qualifiers, set())


if __name__ == "__main__":
    unittest.main(verbosity=2)
