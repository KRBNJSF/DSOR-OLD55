"""Spawns stand on the walkable layer, not on collision geometry beneath it."""

from types import SimpleNamespace

import pytest

from dso_server.gameplay.local_combat_state import ground_world_loot_position
from dso_server.gameplay.local_monster_state import (
    SUNKEN_SPAWN_TOLERANCE, load_local_monster_encounter,
)
from dso_server.gameplay.map_collision_terrain import (
    MapCollisionTerrain, _SurfaceTriangle,
)
from dso_server.gameplay.pathengine_navigation import (
    NavigationTriangle, PathEngineNavigationMesh,
)
from dso_server.paths import DEFAULT_STATIC_DB_PATH
from dso_server.protocol.gameplay_protocol import NewMonsterServerCommand


def test_grimmagstone_difficulty_population_spawns_on_the_floor():
    # Its tall spawn volumes centre near sub-floor geometry, and using the
    # volume centre as the height reference previously buried most mobs.
    encounter = load_local_monster_encounter(
        DEFAULT_STATIC_DB_PATH, "pw001_grimmagstone_01_dun", scaling_difficulty=10,
    )
    positions = [
        tuple(command.value.position)
        for group in encounter.groups
        for command in group.spawn_batch.commands
        if isinstance(command, NewMonsterServerCommand)
    ]
    assert len(positions) == 110
    sunken = [
        position for position in positions
        if position[1] < encounter.navigation.project_position(position)[1]
        - SUNKEN_SPAWN_TOLERANCE
    ]
    assert sunken == []
    assert all(encounter.terrain.heights_at(position) for position in positions)


@pytest.mark.parametrize("map_id", ["f4101_pve", "f4201_pve", "c2202_pve"])
def test_populations_recover_where_the_collision_floor_ends_early(map_id):
    encounter = load_local_monster_encounter(DEFAULT_STATIC_DB_PATH, map_id)
    positions = [
        tuple(command.value.position)
        for command in encounter.spawn_batch.commands
        if isinstance(command, NewMonsterServerCommand)
    ]
    assert positions
    for position in positions:
        walkable = encounter.navigation.project_position(position)
        assert position[1] >= walkable[1] - SUNKEN_SPAWN_TOLERANCE
        assert position[1] in encounter.terrain.heights_at(position)


def test_loot_follows_the_slope_and_falls_back_when_terrain_has_a_gap():
    slope = ((0.0, 0.0, 0.0), (4.0, 4.0, 0.0), (0.0, 0.0, 4.0))
    encounter = SimpleNamespace(
        navigation=PathEngineNavigationMesh(
            slope, (NavigationTriangle((0, 1, 2), (None, None, None)),),
        ),
        terrain=MapCollisionTerrain((
            _SurfaceTriangle.create(slope[0], (2.0, 2.0, 0.0), slope[2]),
            _SurfaceTriangle.create(
                (0.0, 0.0, 0.0), (4.0, 0.0, 0.0), (0.0, 0.0, 4.0),
            ),
        )),
    )
    origin = (0.2, 0.2, 0.5)
    assert ground_world_loot_position(
        encounter, origin, (1.4, 0.2, 0.5),
    ) == pytest.approx((1.4, 1.4, 0.5))
    assert ground_world_loot_position(
        encounter, origin, (2.7, 0.2, 0.5),
    ) == pytest.approx(origin)
