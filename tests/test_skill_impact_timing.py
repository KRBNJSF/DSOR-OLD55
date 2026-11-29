"""Regression checks for instant skill impact and Explosive Arrow detonation."""

from types import SimpleNamespace
from unittest.mock import patch
import pytest

from dso_server.gameplay.combat_entities import CombatEntity, plan_entity_skill
from dso_server.gameplay.local_combat_state import DamageResolution, LocalCombatState
from dso_server.gameplay.local_monster_state import load_local_monster_encounter
from dso_server.paths import DEFAULT_STATIC_DB_PATH
from dso_server.protocol.combat_protocol import BulletSkill
from dso_server.runtime.transport import Session
from dso_server.services.character_server import CharacterServer
from dso_server.tests.skill_index_helpers import skill_index as db_skill_index


@pytest.fixture
def combat():
    encounter = load_local_monster_encounter(
        DEFAULT_STATIC_DB_PATH, "b1201_pve", include_spawn_areas=False,
    )
    state = LocalCombatState(encounter, player_actor_id=1, player_health=1000)
    state._bullet_static_reach = lambda _offset: None
    return state


@pytest.mark.parametrize("resource", ("ranger_explosiveshot_default", "mage_fireball_default"))
def test_projectile_travel_stops_at_actor_shape_surface(combat, resource):
    geometry = combat._load_player_skill_geometry(db_skill_index(resource))
    assert geometry is not None
    small = CombatEntity(101, (0.0, 0.0, 10.0), 0.3, target_radius=0.3)
    large = CombatEntity(102, (0.0, 0.0, 10.0), 0.3, target_radius=1.581)
    small_plan = plan_entity_skill(
        geometry, (small,), origin=(0.0, 0.0, 0.0),
        direction=(0.0, 0.0, 1.0, 0.0), projectile=True,
    )
    large_plan = plan_entity_skill(
        geometry, (large,), origin=(0.0, 0.0, 0.0),
        direction=(0.0, 0.0, 1.0, 0.0), projectile=True,
    )
    assert len(small_plan.impacts) == 1
    assert len(large_plan.impacts) == 1
    expected_delta = (1.581 - 0.3) / geometry.projectile_velocity
    assert small_plan.impacts[0].delay - large_plan.impacts[0].delay == pytest.approx(expected_delta)


def test_explosive_arrow_blast_aura_detonates_immediately_at_impact(combat):
    actor, beside = combat.living_actor_ids[:2]
    combat.monster_positions[actor] = (0.0, 2.0, -8.0)
    combat.monster_positions[beside] = (2.5, 2.0, -8.0)

    session = Session(("127.0.0.1", 41991), object())
    session.connected = True
    session.gameplay_combat_state = combat
    session.gameplay_character = SimpleNamespace(character_id=101, class_id=2, level=55)
    session.gameplay_remote_actor_id = 98305
    session.gameplay_inventory = None

    explosive_index = db_skill_index("ranger_explosiveshot_default")
    hit = DamageResolution(
        target_actor_id=actor,
        attacker_actor_id=98305,
        current_health=100,
        maximum_health=200,
        damage=50,
        killed=False,
        position=combat.monster_positions[actor],
        server_tick=600,
        hit_tags=(5,),
        skill_index=explosive_index,
        victim_status_effects=(),
        source_actor_id=98305,
    )

    struck = []
    with patch(
        "dso_server.services.endless_tower_buffs.tower_damage_range",
        return_value=(100.0, 100.0),
    ), patch.object(
        CharacterServer,
        "_dispatch_player_owned_resolutions",
        staticmethod(lambda _combat, _owners, values: struck.extend(values)),
    ):
        CharacterServer._apply_receiver_hosted_hit_auras(session, (hit,))

    assert not any(key[0] == "receiver-hosted-aura" for key in session.gameplay_projectile_timers)
    assert {r.target_actor_id for r in struck} == {actor, beside}
    assert all(r.damage > 0 and r.server_tick == 600 for r in struck)


def test_cast_clock_anchor_compensates_queue_wait_and_rtt():
    session = Session(("127.0.0.1", 41992), object())
    assert CharacterServer._cast_clock_anchor(session, 100.0) == pytest.approx(100.0)

    session.current_message_received_at = 99.980
    session.client_clock_lead_ms = -30
    assert CharacterServer._cast_clock_anchor(session, 100.0) == pytest.approx(99.920)
