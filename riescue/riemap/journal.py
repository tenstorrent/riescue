# SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC
# SPDX-License-Identifier: Apache-2.0

"""An undo log for state shared by every branch of a depth-first search.

The search explores one branch at a time, so the state of every live branch is a prefix
of one log: a branch takes a :meth:`Journal.mark` before it changes anything, and
:meth:`Journal.undo` reverts the log to that mark when the branch fails. Nothing is
recorded while no mark is open, so state built before the search, or after its last
branch point has been released, costs nothing to keep.

Each entry is four consecutive slots of one flat list, ``kind, target, a, b``, so a long
log adds no objects for the garbage collector to track. Hot paths read
:attr:`Journal.log` once and extend it themselves; everything else uses the recording
primitives.
"""

from typing import Any, Dict, List, Optional, Set

#: Entry kinds, with their ``target, a, b`` slots.
SET = 0  # dict, key, previous value or MISSING
APPEND = 1  # list, count appended, None
ADD = 2  # set, item, None
RESTORE = 3  # object, a, b: undone by ``target.restore(a, b)``
DISCARD = 4  # set, item, None
MISSING = object()


class Journal:
    """Marks into one undo log; see the module docstring."""

    def __init__(self) -> None:
        #: The open log, or None while no mark is open.
        self.log: Optional[List[Any]] = None
        self._entries: List[Any] = []
        self._marks: List[int] = []

    def mark(self) -> int:
        """Open a mark; changes from here on can be undone to it."""
        self.log = self._entries
        self._marks.append(len(self._entries))
        return len(self._marks) - 1

    def undo(self, mark: int) -> None:
        """Revert every change since ``mark`` and close it and every later mark."""
        position = self._marks[mark]
        entries = self._entries
        pop = entries.pop
        while len(entries) > position:
            b = pop()
            a = pop()
            target = pop()
            kind = pop()
            if kind == SET:
                if b is MISSING:
                    del target[a]
                else:
                    target[a] = b
            elif kind == APPEND:
                del target[len(target) - a :]
            elif kind == ADD:
                target.discard(a)
            elif kind == DISCARD:
                target.add(a)
            else:
                target.restore(a, b)
        self._close(mark)

    def release(self, mark: int) -> None:
        """Keep every change since ``mark`` and close it and every later mark."""
        self._close(mark)

    def _close(self, mark: int) -> None:
        del self._marks[mark:]
        if not self._marks:
            self._entries.clear()
            self.log = None

    # -- recording primitives ------------------------------------------------

    def set(self, target: Dict[Any, Any], key: Any, value: Any) -> None:
        if self.log is not None:
            self.log.extend((SET, target, key, target.get(key, MISSING)))
        target[key] = value

    def delete(self, target: Dict[Any, Any], key: Any) -> None:
        if self.log is not None:
            self.log.extend((SET, target, key, target[key]))
        del target[key]

    def append(self, target: List[Any], item: Any) -> None:
        if self.log is not None:
            self.log.extend((APPEND, target, 1, None))
        target.append(item)

    def add(self, target: Set[Any], item: Any) -> None:
        if item in target:
            return
        if self.log is not None:
            self.log.extend((ADD, target, item, None))
        target.add(item)

    def discard(self, target: Set[Any], item: Any) -> None:
        if item not in target:
            return
        if self.log is not None:
            self.log.extend((DISCARD, target, item, None))
        target.discard(item)
