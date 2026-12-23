# SPDX-FileCopyrightText: © 2025 Tenstorrent AI ULC
# SPDX-License-Identifier: Apache-2.0

import logging
from abc import ABC, abstractmethod
from bisect import bisect_left, bisect_right
from typing import Tuple, Iterator, List, Sequence, Any, Iterable

log = logging.getLogger(__name__)


AddressRange = Tuple[int, int]
"""
Address range type. Used for type hinting, can be swapped later for more complex types.

e.g. NamedTuple which would function as drop-in replacement for Tuple, but adds methods

class AddressRange(NamedTuple):
    start: int
    end: int
"""


class AddressRangeSet(ABC):
    """
    Set of AddressRange objects.
    """

    @abstractmethod
    def __iter__(self) -> Iterator[AddressRange]:
        pass

    @abstractmethod
    def __len__(self) -> int:
        pass

    @abstractmethod
    def __str__(self) -> str:
        """Return a string representation of the set, must be formatted as a sequence of hex addresses. E.g. "(0x1000, 0x2000), (0x3000, 0x4000)" """
        pass

    @abstractmethod
    def add(self, interval: AddressRange, *args: Any, **kwargs: Any) -> None:
        """Add an address range to the set."""
        pass

    @abstractmethod
    def release(self, interval: AddressRange) -> List[AddressRange]:
        """Uncover every address of ``interval``; return the covered ranges it removed, ascending."""
        pass

    @abstractmethod
    def overlap(self, interval: AddressRange, *args: Any, **kwargs: Any) -> Sequence[AddressRange]:
        """Return the overlap of the address range with the set."""
        pass


class _SortedAddressRangeSet(AddressRangeSet):
    """
    Represents a set of address ranges as disjoint, ascending, inclusive ranges.

    Overlapping ranges are coalesced on :meth:`add`. With ``merge_touching`` (allocation
    bookkeeping) abutting ranges coalesce too, so the set stores the covered addresses
    rather than the history of calls that covered them; without it (declared segments and
    windows derived from them) abutting ranges stay apart, so a placement contained in one
    range never straddles two separately declared segments. Queries bisect the sorted
    starts; a copy is two list copies.
    """

    def __init__(self, ranges: Iterable[AddressRange] = (), merge_touching: bool = True):
        self._starts: List[int] = []
        self._ends: List[int] = []
        if isinstance(ranges, _SortedAddressRangeSet):
            self._gap = ranges._gap
            self._starts = list(ranges._starts)
            self._ends = list(ranges._ends)
            return
        # Ranges closer than this many addresses merge: 1 joins abutting ranges, 0 only overlapping.
        self._gap = 1 if merge_touching else 0
        for start, end in sorted(ranges):
            if self._ends and start <= self._ends[-1] + self._gap:
                if end > self._ends[-1]:
                    self._ends[-1] = end
            else:
                self._starts.append(start)
                self._ends.append(end)

    def __str__(self) -> str:
        """Return a string representation of the set."""
        intervals = ", ".join(f"(0x{start:X}, 0x{end:X})" for start, end in self)
        return f"AddressRangeSet([{intervals}])"

    def __iter__(self) -> Iterator[AddressRange]:
        """Return an iterator over the ranges, ascending."""
        return zip(self._starts, self._ends)

    def __len__(self) -> int:
        """Return the number of ranges in the set."""
        return len(self._starts)

    def add(self, item: AddressRange):
        start, end = item
        starts, ends = self._starts, self._ends
        # First range that ends at or after start - gap, and the first range that starts
        # after end + gap: everything between merges with ``item``.
        gap = self._gap
        lo = bisect_left(ends, start - gap)
        hi = bisect_right(starts, end + gap, lo)
        if lo < hi:
            start = min(start, starts[lo])
            end = max(end, ends[hi - 1])
        starts[lo:hi] = [start]
        ends[lo:hi] = [end]

    def release(self, item: AddressRange) -> List[AddressRange]:
        start, end = item
        starts, ends = self._starts, self._ends
        lo = bisect_left(ends, start)
        hi = bisect_right(starts, end, lo)
        if lo == hi:
            return []
        released = [(max(start, range_start), min(end, range_end)) for range_start, range_end in zip(starts[lo:hi], ends[lo:hi])]
        # The partly released first and last ranges keep their outer pieces.
        kept_starts: List[int] = []
        kept_ends: List[int] = []
        if starts[lo] < start:
            kept_starts.append(starts[lo])
            kept_ends.append(start - 1)
        if ends[hi - 1] > end:
            kept_starts.append(end + 1)
            kept_ends.append(ends[hi - 1])
        starts[lo:hi] = kept_starts
        ends[lo:hi] = kept_ends
        return released

    def overlap(self, other: AddressRange) -> Sequence[AddressRange]:
        start, end = other
        starts, ends = self._starts, self._ends
        index = bisect_left(ends, start)
        found = []
        while index < len(starts) and starts[index] <= end:
            found.append((starts[index], ends[index]))
            index += 1
        return found


def address_range_set(ranges: Iterable[AddressRange] = ()) -> AddressRangeSet:
    """
    Factory function to create a new AddressRangeSet whose abutting ranges coalesce.

    :return: AddressRangeSet
    """
    return _SortedAddressRangeSet(ranges)


def segment_range_set(ranges: Iterable[AddressRange] = ()) -> AddressRangeSet:
    """
    Factory function to create a new AddressRangeSet that keeps abutting ranges apart.

    :return: AddressRangeSet
    """
    return _SortedAddressRangeSet(ranges, merge_touching=False)
