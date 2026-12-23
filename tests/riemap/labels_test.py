# SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC
# SPDX-License-Identifier: Apache-2.0

"""Tests for structured labels and cubes (riescue.riemap.labels)."""

import unittest
from itertools import product

from riescue.riemap.labels import AttrField, LabelSpace

SPACE = LabelSpace(
    (
        AttrField("kind", ("main", "io")),
        AttrField("level", ("none", "swap", "full"), ordered=True),
        AttrField("write", (False, True), ordered=True),
    )
)


class TestAttrField(unittest.TestCase):
    def test_rejects_empty_and_repeated_values(self):
        with self.assertRaises(ValueError):
            AttrField("a", ())
        with self.assertRaises(ValueError):
            AttrField("a", ("x", "x"))

    def test_unknown_value_names_the_field_and_choices(self):
        with self.assertRaisesRegex(ValueError, "'bogus' is not a value of attribute 'kind'"):
            SPACE.attr("kind").index("bogus")


class TestLabelSpace(unittest.TestCase):
    def all_labels(self):
        return [SPACE.label({"kind": k, "level": lv, "write": w}) for k, lv, w in product(("main", "io"), ("none", "swap", "full"), (False, True))]

    def test_rejects_repeated_field_names(self):
        with self.assertRaises(ValueError):
            LabelSpace((AttrField("a", (0, 1)), AttrField("a", (0, 1))))

    def test_label_round_trips_values(self):
        values = {"kind": "io", "level": "swap", "write": True}
        self.assertEqual(SPACE.values(SPACE.label(values)), values)

    def test_label_needs_every_field_and_only_known_fields(self):
        with self.assertRaisesRegex(ValueError, "missing attributes \\['write'\\]"):
            SPACE.label({"kind": "io", "level": "swap"})
        with self.assertRaisesRegex(ValueError, "unknown attribute 'nope'"):
            SPACE.label({"kind": "io", "level": "swap", "write": True, "nope": 1})

    def test_replace_changes_only_the_named_fields(self):
        label = SPACE.label({"kind": "io", "level": "swap", "write": True})
        self.assertEqual(SPACE.values(SPACE.replace(label, {"level": "full"})), {"kind": "io", "level": "full", "write": True})

    def test_universe_is_satisfied_by_every_label(self):
        universe = SPACE.universe()
        self.assertEqual(SPACE.constrained(universe), ())
        self.assertTrue(all(SPACE.satisfies(label, universe) for label in self.all_labels()))

    def test_satisfies_matches_the_definition_for_every_label_and_cube(self):
        allowed_sets = [{"kind": kinds, "level": levels} for kinds in (("main",), ("io",), ("main", "io")) for levels in (("none",), ("swap", "full"), ("none", "swap", "full"))]
        for allowed in allowed_sets:
            cube = SPACE.cube(allowed)
            for label in self.all_labels():
                values = SPACE.values(label)
                expected = all(values[name] in choices for name, choices in allowed.items())
                self.assertEqual(SPACE.satisfies(label, cube), expected, (allowed, values))

    def test_at_least_and_at_most_follow_the_declared_order(self):
        self.assertEqual(SPACE.at_least("level", "swap"), ("swap", "full"))
        self.assertEqual(SPACE.at_most("level", "swap"), ("none", "swap"))
        self.assertEqual(SPACE.at_least("write", False), (False, True))

    def test_bounds_on_an_unordered_field_are_an_error(self):
        with self.assertRaisesRegex(ValueError, "'kind' is not ordered"):
            SPACE.at_least("kind", "io")

    def test_describe_names_the_constrained_fields(self):
        self.assertEqual(SPACE.describe(SPACE.cube({"kind": ["io"], "level": ["swap"]})), "kind=io, level=swap")
        self.assertEqual(SPACE.describe(SPACE.universe()), "any")

    def test_a_field_with_nothing_allowed_is_reported(self):
        cube = SPACE.cube({"kind": []})
        self.assertEqual(SPACE.empty_fields(cube), ("kind",))
        self.assertIn("kind=<nothing>", SPACE.describe(cube))
        self.assertFalse(any(SPACE.satisfies(label, cube) for label in self.all_labels()))

    def test_extended_appends_fields(self):
        wider = SPACE.extended([AttrField("bufferable", ("none", "full"), ordered=True)])
        self.assertEqual([f.name for f in wider.fields], ["kind", "level", "write", "bufferable"])
        self.assertEqual(wider.at_least("bufferable", "full"), ("full",))


if __name__ == "__main__":
    unittest.main()
