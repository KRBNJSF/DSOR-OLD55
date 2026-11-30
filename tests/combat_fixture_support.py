"""Shared combat fixtures for database-backed tests."""

from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest

from dso_server.gameplay.local_combat_state import LocalCombatState
from dso_server.gameplay.local_monster_state import load_local_monster_encounter
from dso_server.paths import DEFAULT_STATIC_DB_PATH
from dso_server.protocol.gameplay_protocol import StatusEffectEntry
from dso_server.protocol.inventory_codec import InventoryInfo
from dso_server.protocol.item_set_protocol import ItemSetDatabase
from dso_server.services.base import CharacterService
from dso_server.services.item_set_programs import reconcile_item_set_programs
from dso_server.tests.test_pvp_matchmaking import _session


class Clock:
    def __init__(self, value=1000.0):
        self.value = float(value)

    def __call__(self):
        return self.value


def db():
    import sqlite3

    return sqlite3.connect(f"file:{DEFAULT_STATIC_DB_PATH}?mode=ro", uri=True)


def skill_index(resource_id):
    database = db()
    row = database.execute(
        "SELECT rowid-1 FROM _Template_Skill WHERE Id=?", (resource_id,),
    ).fetchone()
    if row is None:
        for class_name in ("mage", "warrior", "ranger", "dwarf"):
            row = database.execute(
                "SELECT rowid-1 FROM _Template_Skill WHERE Id=?",
                (f"{class_name}_{resource_id}_default",),
            ).fetchone()
            if row is not None:
                break
    if row is None:
        raise AssertionError(f"skill {resource_id!r} is missing from static.db4")
    return int(row[0])


@pytest.fixture(scope="module")
def sets():
    return ItemSetDatabase(DEFAULT_STATIC_DB_PATH)


@pytest.fixture
def clock():
    value = Clock()
    with patch("time.perf_counter", value):
        yield value


@pytest.fixture
def populated():
    return False


@pytest.fixture
def owner(clock, populated):
    session = _session(52361, 361, "Test Player")
    session.gameplay_character.class_id = 3
    session.gameplay_combat_state = LocalCombatState(
        load_local_monster_encounter(
            DEFAULT_STATIC_DB_PATH, "b1201_pve", include_spawn_areas=populated,
        ),
        player_actor_id=session.gameplay_remote_actor_id,
        player_health=1000,
    )
    session.gameplay_inventory = InventoryInfo(
        health_points=1000, secondary_resource=100,
    )
    session.gameplay_chase_server_tick = 500
    session.gameplay_presence_callback = None
    session.gameplay_last_move = None
    session.gameplay_spawn_position = (0.0, 0.0, 0.0)
    session.send_reliable_ordered = Mock()
    session.gameplay_deadline_timer = lambda delay, callback, args=(), kwargs=None: SimpleNamespace(
        start=Mock(), cancel=Mock(), daemon=False, delay=delay,
        callback=callback, args=args, kwargs=kwargs or {},
    )
    with patch.object(CharacterService, "_start_monster_chase"):
        yield session


def equip(session, item_sets, parts, set_id, class_name="dwarf"):
    definition = next(x for x in item_sets.definitions if x.set_id == set_id)
    templates = tuple(part.split("|")[0] for part in definition.parts)[:parts]
    evaluation = item_sets.evaluate(templates, class_name=class_name)
    transition = ItemSetDatabase.reconcile_effects(
        evaluation, dict(session.gameplay_item_set_effects),
        actor_id=1,
        next_instance_id=session.gameplay_next_status_effect_instance_id,
        server_tick=session.gameplay_chase_server_tick,
    )
    session.gameplay_item_set_effects = transition.effects
    session.gameplay_item_set_evaluation = evaluation
    session.gameplay_next_status_effect_instance_id = transition.next_instance_id
    reconcile_item_set_programs(session)
    return evaluation


def anchor(session, ordinal=0):
    combat = session.gameplay_combat_state
    position = combat.monster_positions[combat.encounter.actor_ids[0]]
    return (position[0] - 6.0 - 3.0 * ordinal, position[1], position[2])


def cast(session, skill, position, cast_id, *, spawn=True):
    """Run a skill's user effects and resolve its authored summon."""

    combat = session.gameplay_combat_state
    index = skill_index(skill)
    sources = tuple(CharacterService._active_skill_modifier_sources(session))
    definition = combat.player_summon_definition(index, modifier_sources=sources)
    owner_id = session.gameplay_remote_actor_id
    CharacterService._send_player_skill_status_effects(
        session,
        combat.player_skill_user_effects(
            index, cast_id=cast_id, trigger="skillstart", modifier_effect_ids=sources,
        ) + CharacterService._item_set_user_proc_effects(
            session, index, triggers=("skillstart",),
        ),
        server_tick=session.gameplay_chase_server_tick,
        label="test-cast",
    )
    CharacterService._publish_player_location_visuals(
        session, combat, definition.location_visual_effects,
        position=position, yaw=0.0,
        server_tick=session.gameplay_chase_server_tick,
        owner_actor_id=owner_id, cast_id=cast_id,
    )
    if not spawn:
        return None
    CharacterService._resolve_player_summon(
        session, session.gameplay_chase_generation,
        ("player-summon", owner_id, cast_id), definition, owner_id,
        position, 0.0, 100, session.gameplay_chase_server_tick,
        (30.0, 30.0), sources,
    )
    return next(
        summon for summon in combat.player_summons.values()
        if summon.cast_id == cast_id
    )
