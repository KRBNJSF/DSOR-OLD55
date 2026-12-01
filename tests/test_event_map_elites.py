"""Authored elite population on event maps, and elite ranks at normal difficulty."""
from collections import Counter

import pytest

from dso_server.gameplay.local_monster_state import (
    _authored_event_elite,
    load_local_monster_encounter,
)
from dso_server.paths import DEFAULT_STATIC_DB_PATH
from dso_server.protocol.gameplay_protocol import NewMonster

CITY = "e_newmoon_blakborg_city_dun"
CITY_CHAMPION = "e_new_02_hg_champion_stonegolem_01"


def ranks_of(encounter):
    return Counter(
        command.value.rank_id or command.value.rank
        for command in encounter.spawn_batch.commands
        if isinstance(command.value, NewMonster)
    )


def templates_of(encounter):
    return Counter(
        command.value.template_id
        for command in encounter.spawn_batch.commands
        if isinstance(command.value, NewMonster)
    )


@pytest.mark.parametrize("flags,event_running", [
    (frozenset({"newmoon_event_02"}), True),
    (frozenset(), False),
])
def test_city_champion_volumes_spawn_champions(flags, event_running):
    # Both the night (event on) and day (event off) populations author champion
    # volumes; each must place its authored champion instead of only ordinary
    # mobs from the same list.
    encounter = load_local_monster_encounter(
        DEFAULT_STATIC_DB_PATH, CITY,
        active_event_flags=flags, monster_level=60,
    )
    assert encounter is not None
    templates = templates_of(encounter)
    assert templates[CITY_CHAMPION] >= 8
    assert ranks_of(encounter)[
        "champion_event"
    ] == templates[CITY_CHAMPION]


def test_city_volumes_keep_their_ordinary_population():
    # Promotion replaces a volume's champion slots; it must not consume the
    # whole volume or empty the ordinary pool.
    encounter = load_local_monster_encounter(
        DEFAULT_STATIC_DB_PATH, CITY,
        active_event_flags=frozenset({"newmoon_event_02"}), monster_level=60,
    )
    ordinary = {
        template
        for template in templates_of(encounter)
        if template != CITY_CHAMPION
    }
    assert len(ordinary) >= 4


@pytest.mark.parametrize("rank_id,expected", [
    ("champion_event", True),
    ("guardian_event", True),
    ("leader_event", True),
    ("champion_event_specialLoot", True),
    ("champion", False),
    ("guardian", False),
    ("leader_scalingDungeon", False),
    ("monster_event", False),
    ("", False),
])
def test_only_event_ranks_survive_normal_difficulty(rank_id, expected):
    assert _authored_event_elite(rank_id) is expected


@pytest.mark.parametrize("map_id", ["b1202_dun", "a0402_culttower01"])
def test_unbound_dungeons_keep_the_normal_difficulty_demotion(map_id):
    # These maps author champion volumes too. Without an explicit champion
    # binding they must keep spawning ordinary monsters at normal difficulty.
    encounter = load_local_monster_encounter(
        DEFAULT_STATIC_DB_PATH, map_id, scaling_difficulty=0,
    )
    assert encounter is not None
    assert set(ranks_of(encounter)) == {"monster"}
