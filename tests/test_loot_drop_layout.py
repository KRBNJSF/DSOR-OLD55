"""Loot is scattered on a circular disc, not on a square grid."""

import math
import random
import unittest

from dso_server.protocol.world_loot_protocol import (
    _DROP_DISC_MAX_RADIUS,
    _drop_spacing,
    _scatter_positions,
)

ORIGIN = (12.0, 0.5, -30.0)


def _horizontal_distance(
    first: tuple[float, float, float],
    second: tuple[float, float, float],
) -> float:
    return math.hypot(first[0] - second[0], first[2] - second[2])


class DropLayoutShapeTests(unittest.TestCase):
    def test_every_awarded_drop_gets_a_position(self):
        for count in (1, 2, 3, 5, 9, 14, 27, 40):
            positions = _scatter_positions(ORIGIN, count, random.Random(7))
            self.assertEqual(len(positions), count)

    def test_no_two_drops_land_on_each_other(self):
        for count in (2, 3, 4, 6, 9, 12, 20, 30, 40):
            positions = _scatter_positions(ORIGIN, count, random.Random(7))
            closest = min(
                _horizontal_distance(first, second)
                for index, first in enumerate(positions)
                for second in positions[index + 1:]
            )
            self.assertGreater(
                closest, 0.7,
                f"{count} drops: two landed {closest:.2f} m apart",
            )

    def test_layout_is_a_disc_and_not_a_grid(self):
        count = 9
        positions = _scatter_positions(ORIGIN, count, random.Random(7))
        # A grid repeats x per row and z per column; a spiral never does.
        self.assertEqual(len({round(p[0], 4) for p in positions}), count)
        self.assertEqual(len({round(p[2], 4) for p in positions}), count)
        quadrants = {
            (p[0] >= ORIGIN[0], p[2] >= ORIGIN[2]) for p in positions
        }
        self.assertEqual(len(quadrants), 4, "drops must surround the corpse")

    def test_pile_stays_compact(self):
        for count in (1, 4, 9, 16, 30):
            spacing = _drop_spacing(count)
            limit = max(
                _DROP_DISC_MAX_RADIUS,
                spacing * math.sqrt(count - 0.5),
            ) + 0.5
            positions = _scatter_positions(ORIGIN, count, random.Random(7))
            self.assertLessEqual(
                max(_horizontal_distance(p, ORIGIN) for p in positions),
                limit,
                f"{count} drops spread wider than the loot disc",
            )

    def test_first_drop_sits_at_the_corpse(self):
        (position,) = _scatter_positions(ORIGIN, 1, random.Random(7))
        self.assertLess(_horizontal_distance(position, ORIGIN), 1.0)
        self.assertEqual(position[1], ORIGIN[1])

    def test_layout_is_stable_for_the_same_corpse(self):
        first = _scatter_positions(ORIGIN, 12, random.Random(1))
        second = _scatter_positions(ORIGIN, 12, random.Random(999))
        self.assertEqual(first, second)

    def test_neighbouring_corpses_get_different_rotations(self):
        left = _scatter_positions((0.0, 0.0, 0.0), 9, random.Random(1))
        right = _scatter_positions((1.0, 0.0, 0.0), 9, random.Random(1))
        offsets_left = {(round(p[0], 3), round(p[2], 3)) for p in left}
        offsets_right = {
            (round(p[0] - 1.0, 3), round(p[2], 3)) for p in right
        }
        self.assertNotEqual(offsets_left, offsets_right)


class DropLayoutProjectionTests(unittest.TestCase):
    def test_projection_decides_the_ground_height(self):
        positions = _scatter_positions(
            ORIGIN,
            8,
            random.Random(7),
            position_projector=lambda p: (p[0], 3.25, p[2]),
        )
        self.assertTrue(all(p[1] == 3.25 for p in positions))

    def test_collapsing_projection_does_not_stack_the_loot(self):
        # A ledge or a doorway folds every candidate onto one walkable point.
        positions = _scatter_positions(
            ORIGIN,
            10,
            random.Random(7),
            position_projector=lambda p: (ORIGIN[0], ORIGIN[1], ORIGIN[2]),
        )
        self.assertEqual(len(positions), 10)
        self.assertEqual(len(set(positions)), 10)
        self.assertGreater(
            max(_horizontal_distance(p, positions[0]) for p in positions),
            1.5,
        )

    def test_partially_blocked_projection_keeps_drops_apart(self):
        def projector(position):
            # Only the east half of the disc is walkable.
            if position[0] < ORIGIN[0]:
                return (ORIGIN[0], ORIGIN[1], ORIGIN[2])
            return position

        positions = _scatter_positions(
            ORIGIN, 12, random.Random(7), position_projector=projector
        )
        self.assertEqual(len(positions), 12)
        self.assertGreaterEqual(len(set(positions)), 12)


if __name__ == "__main__":
    unittest.main()
