"""A new drop never lands on loot that is already lying on the ground."""

from __future__ import annotations

import math
import random
from types import SimpleNamespace

import pytest

from dso_server.paths import DEFAULT_STATIC_DB_PATH
from dso_server.protocol.world_loot_protocol import (
    GROUND_LOOT_CLEARANCE,
    generate_monster_loot,
    nearby_ground_loot_positions,
    separate_from_ground_loot,
)

KILL_POSITION = (10.0, 0.5, 10.0)
TEMPLATE = "a0301_normal_g_gen_skeleton_warrior"


def _distance(first, second) -> float:
    return math.hypot(first[0] - second[0], first[2] - second[2])


def _minimum_distance(left, right) -> float:
    return min(
        _distance(first, second) for first in left for second in right
    )


def _loot(*positions):
    return tuple(
        SimpleNamespace(item=SimpleNamespace(field_100=position))
        for position in positions
    )


def _kill(*, seed: int = 11, occupied=()):
    return generate_monster_loot(
        DEFAULT_STATIC_DB_PATH,
        TEMPLATE,
        class_name="Dragonknight",
        player_level=55,
        monster_level=55,
        position=KILL_POSITION,
        next_item_id=1000,
        force_drops=True,
        map_difficulty=3,
        rng=random.Random(seed),
        occupied_positions=occupied,
    )


class TestNearbyLoot:
    def test_only_loot_near_the_kill_is_considered(self):
        loot = _loot(
            (10.0, 0.0, 10.0),
            (17.0, 0.0, 10.0),
            (400.0, 0.0, 400.0),
        )
        assert nearby_ground_loot_positions(loot, KILL_POSITION) == (
            (10.0, 0.0, 10.0),
        )

    def test_the_loot_mapping_is_read_as_its_values(self):
        drop = SimpleNamespace(item=SimpleNamespace(field_100=(10.0, 0.0, 10.0)))
        assert nearby_ground_loot_positions({1: drop}, KILL_POSITION) == (
            (10.0, 0.0, 10.0),
        )
        assert nearby_ground_loot_positions([drop], KILL_POSITION) == (
            (10.0, 0.0, 10.0),
        )

    def test_a_drop_without_a_position_is_ignored(self):
        broken = SimpleNamespace(item=SimpleNamespace(field_100=None))
        assert nearby_ground_loot_positions([broken], KILL_POSITION) == ()


class TestKillLayoutAvoidsGroundLoot:
    def test_loot_far_away_does_not_change_the_layout(self):
        plain = [drop.item.field_100 for drop in _kill().drops]
        far = ((90.0, 0.5, 90.0), (91.0, 0.5, 90.0))
        nearby = [drop.item.field_100 for drop in _kill(occupied=far).drops]
        assert nearby == plain

    def test_a_kill_on_an_old_pile_does_not_reuse_its_coordinates(self):
        first = _kill(seed=11)
        old_positions = [drop.item.field_100 for drop in first.drops]
        second = _kill(seed=11, occupied=tuple(old_positions))
        new_positions = [drop.item.field_100 for drop in second.drops]
        assert len(new_positions) == len(first.drops)
        assert _minimum_distance(old_positions, new_positions) >= 0.85

    def test_every_awarded_drop_still_exists(self):
        old = tuple(
            (10.0 + dx * 0.8, 0.5, 10.0 + dz * 0.8)
            for dx in range(-2, 3)
            for dz in range(-2, 3)
        )
        generation = _kill(occupied=old)
        assert len(generation.drops) == len(_kill().drops)
        positions = [drop.item.field_100 for drop in generation.drops]
        assert len(set(positions)) == len(positions)

    def test_the_clearance_is_measured_from_the_older_items(self):
        old = ((KILL_POSITION[0], 0.5, KILL_POSITION[2]),)
        generation = _kill(occupied=old)
        closest = min(
            _distance(drop.item.field_100, old[0])
            for drop in generation.drops
        )
        assert closest >= GROUND_LOOT_CLEARANCE * 0.9


class TestSeparationForAuthoredLayouts:
    def test_a_chest_cell_on_an_old_item_is_pushed_clear(self):
        (moved,) = separate_from_ground_loot(
            [(10.0, 0.5, 10.0)], [(10.0, 0.5, 10.0)], clearance=0.55,
        )
        assert _distance(moved, (10.0, 0.5, 10.0)) >= 0.55
        assert moved[1] == pytest.approx(0.5)

    def test_an_empty_floor_leaves_every_position_alone(self):
        positions = [(10.0, 0.5, 10.0), (10.66, 0.5, 10.0)]
        assert separate_from_ground_loot(positions, ()) == tuple(positions)

    def test_a_clear_position_is_not_moved(self):
        candidate = (13.0, 0.5, 10.0)
        assert separate_from_ground_loot(
            [candidate], [(10.0, 0.5, 10.0)], clearance=0.55,
        ) == (candidate,)

    def test_the_authored_cell_spacing_survives(self):
        cells = [(10.0 + index * 0.66, 0.5, 10.0) for index in range(7)]
        placed = separate_from_ground_loot(cells, (), clearance=0.55)
        assert placed == tuple(cells)

    def test_pushed_cells_do_not_land_on_each_other(self):
        old = [(10.0, 0.5, 10.0)]
        batch = [(10.0, 0.5, 10.0), (10.0, 0.5, 10.0)]
        placed = separate_from_ground_loot(batch, old, clearance=0.55)
        assert len(set(placed)) == 2
        assert _distance(placed[0], placed[1]) >= 0.55
