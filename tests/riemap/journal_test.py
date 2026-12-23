# SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC
# SPDX-License-Identifier: Apache-2.0

import unittest

from riescue.riemap.journal import RESTORE, Journal


class _Box:
    def __init__(self, value):
        self.value = value

    def restore(self, value, _unused):
        self.value = value


class TestJournal(unittest.TestCase):
    def test_undo_reverts_every_primitive_to_the_mark(self):
        journal = Journal()
        table, items, members, box = {"kept": 1}, [1], {1}, _Box(1)
        journal.set(table, "before", 0)
        mark = journal.mark()
        journal.set(table, "kept", 2)
        journal.set(table, "new", 3)
        journal.delete(table, "before")
        journal.append(items, 2)
        journal.add(members, 2)
        journal.add(members, 1)
        journal.discard(members, 1)
        journal.discard(members, 3)
        journal.log.extend((RESTORE, box, box.value, None))
        box.value = 2
        journal.undo(mark)
        self.assertEqual((table, items, members, box.value), ({"kept": 1, "before": 0}, [1], {1}, 1))
        self.assertIsNone(journal.log)

    def test_nested_marks_undo_in_order(self):
        journal = Journal()
        table = {}
        outer = journal.mark()
        journal.set(table, "a", 1)
        inner = journal.mark()
        journal.set(table, "b", 2)
        journal.undo(inner)
        self.assertEqual(table, {"a": 1})
        self.assertIsNotNone(journal.log)  # the outer mark is still open
        journal.set(table, "c", 3)
        journal.undo(outer)
        self.assertEqual(table, {})

    def test_release_keeps_changes_and_records_nothing_once_closed(self):
        journal = Journal()
        table = {}
        outer = journal.mark()
        inner = journal.mark()
        journal.set(table, "a", 1)
        journal.release(inner)
        self.assertIsNotNone(journal.log)  # the outer mark is still open
        journal.undo(outer)
        self.assertEqual(table, {})
        mark = journal.mark()
        journal.set(table, "b", 2)
        journal.release(mark)
        self.assertIsNone(journal.log)
        journal.set(table, "c", 3)
        self.assertEqual(table, {"b": 2, "c": 3})


if __name__ == "__main__":
    unittest.main()
