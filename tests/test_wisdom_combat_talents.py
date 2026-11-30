"""The selected Wisdom Combat traits must reach their combat event paths."""

import sqlite3
from threading import RLock
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest

from dso_server.gameplay.local_combat_state import LocalCombatState
from dso_server.gameplay.local_monster_state import (
    load_local_monster_encounter, load_local_player_only_encounter,
)
from dso_server.paths import DEFAULT_STATIC_DB_PATH
from dso_server.protocol.gameplay_commands import LOCAL_PLAYER_ACTOR_ID
from dso_server.protocol.inventory_codec import InventoryInfo
from dso_server.protocol.talent_protocol import TalentDatabase
from dso_server.services.character_server import CharacterServer
from dso_server.services.item_set_events import dispatch_item_set_event
from dso_server.tests.test_pvp_matchmaking import _session


pytestmark = pytest.mark.skipif(
    not DEFAULT_STATIC_DB_PATH.is_file(),
    reason="static game database is not installed",
)


def _selected_session(talent_id):
    database = TalentDatabase(DEFAULT_STATIC_DB_PATH)
    definition = database.definition(talent_id)
    entries = database.status_effect_entries(
        definition,
        target_rank=1,
        actor_id=1,
        first_instance_id=100,
        server_tick=500,
    )
    return SimpleNamespace(
        flow_lock=RLock(),
        gameplay_talent_effect_instance_ids={
            f"1:{talent_id}": tuple(entry.field_04 for entry in entries),
        },
        gameplay_persistent_status_effects={
            entry.field_04: entry for entry in entries
        },
        gameplay_combat_state=SimpleNamespace(
            encounter=SimpleNamespace(
                static_database_path=DEFAULT_STATIC_DB_PATH,
            ),
        ),
        gameplay_item_set_evaluation=None,
    )


@pytest.mark.parametrize(
    ("talent_id", "event", "effect_id"),
    (
        (
            "trait_wisdom_all_death_Trigger",
            "nohealth",
            "trait_wisdom_all_death_trigger_effect",
        ),
        (
            "trait_wisdom_mage_hitLowHealth_Trigger",
            "hitlowhealth",
            "trait_wisdom_mage_hitLowHealth_trigger_effect",
        ),
        (
            "trait_wisdom_ranger_killMarked_Trigger",
            "killmarked",
            "trait_wisdom_ranger_killMarked_trigger_effect",
        ),
        (
            "trait_wisdom_warrior_block_trigger",
            "hitblocked",
            "trait_wisdom_warrior_block_trigger_effect",
        ),
        (
            "trait_wisdom_warrior_stun_trigger",
            "disabled",
            "trait_wisdom_warrior_stun_buff_trigger",
        ),
    ),
)
def test_actor_event_combat_traits_dispatch_their_authored_effects(
    talent_id, event, effect_id,
):
    session = _selected_session(talent_id)
    with patch.object(
        CharacterServer, "_send_player_skill_status_effects",
    ) as send:
        dispatch_item_set_event(session, event, server_tick=500)

    assert send.call_count == 1
    definitions = send.call_args.args[1]
    assert [definition.resource_id for definition in definitions] == [effect_id]
    assert definitions[0].item_set_program


def test_second_chance_rescues_the_lethal_hit_before_death_is_published():
    session = _selected_session("trait_wisdom_all_death_Trigger")
    session.gameplay_remote_actor_id = LOCAL_PLAYER_ACTOR_ID
    session.gameplay_death_pending = False
    session.gameplay_inventory = InventoryInfo(health_points=0)
    combat = LocalCombatState(
        load_local_monster_encounter(
            DEFAULT_STATIC_DB_PATH,
            "a0001_start_tutorial_dun",
            include_spawn_areas=False,
        ),
        player_actor_id=LOCAL_PLAYER_ACTOR_ID,
        player_health=1000,
    )
    combat.player_health[LOCAL_PLAYER_ACTOR_ID] = [0, 1000]
    session.gameplay_combat_state = combat
    from dso_server.gameplay.local_combat_state import DamageResolution
    lethal = DamageResolution(
        target_actor_id=LOCAL_PLAYER_ACTOR_ID,
        attacker_actor_id=200,
        current_health=0,
        maximum_health=1000,
        damage=1000,
        killed=True,
        position=(0.0, 0.0, 0.0),
        server_tick=500,
        hit_tags=(),
        skill_index=1,
    )

    sources = tuple(session.gameplay_persistent_status_effects.values())
    with patch.object(
        CharacterServer, "_active_skill_modifier_sources",
        return_value=sources,
    ):
        resolutions, events = CharacterServer._rescue_wisdom_death_trigger(
            session, (lethal,),
        )

    assert len(resolutions) == 1
    assert resolutions[0].killed is False
    assert resolutions[0].current_health == 750
    assert combat.player_health[LOCAL_PLAYER_ACTOR_ID] == [750, 1000]
    assert session.gameplay_inventory.health_points == 750
    assert events == ((500, 200 ^ 1),)


def test_second_chance_cooldown_child_is_applied_and_blocks_rescue_for_300s():
    from dso_server.gameplay.local_combat_state import DamageResolution

    session = _session(51234, 1234, "Wisdom cooldown")
    actor_id = session.gameplay_remote_actor_id
    session.gameplay_chase_server_tick = 500
    session.gameplay_inventory = InventoryInfo(
        health_points=0, secondary_resource=100,
    )
    session.gameplay_combat_state = LocalCombatState(
        load_local_player_only_encounter(
            DEFAULT_STATIC_DB_PATH, "a0200_kingscity",
        ),
        player_actor_id=actor_id,
        player_health=1000,
    )
    combat = session.gameplay_combat_state
    combat.player_health[actor_id] = [0, 1000]
    talent = TalentDatabase(DEFAULT_STATIC_DB_PATH).definition(
        "trait_wisdom_all_death_Trigger",
    )
    selected = TalentDatabase(DEFAULT_STATIC_DB_PATH).status_effect_entries(
        talent, target_rank=1, actor_id=LOCAL_PLAYER_ACTOR_ID,
        first_instance_id=100, server_tick=500,
    )
    session.gameplay_talent_effect_instance_ids = {
        f"1:{talent.talent_id}": tuple(entry.field_04 for entry in selected),
    }
    session.gameplay_persistent_status_effects.update(
        {entry.field_04: entry for entry in selected}
    )
    session.gameplay_deadline_timer = lambda delay, callback, args=(), kwargs=None: SimpleNamespace(
        start=Mock(), cancel=Mock(), daemon=False, delay=delay,
        callback=callback, args=args, kwargs=kwargs or {},
    )

    def lethal_hit():
        return DamageResolution(
            target_actor_id=actor_id,
            attacker_actor_id=200,
            current_health=0,
            maximum_health=1000,
            damage=1000,
            killed=True,
            position=(0.0, 0.0, 0.0),
            server_tick=session.gameplay_chase_server_tick,
            hit_tags=(),
            skill_index=1,
        )

    now = [1000.0]
    with patch("time.perf_counter", side_effect=lambda: now[0]), \
         patch.object(CharacterServer, "_refresh_player_combat_vitals"), \
         patch("dso_server.services.item_set_programs._sync_minion_auras"):
        rescued, save_events = CharacterServer._rescue_wisdom_death_trigger(
            session, (lethal_hit(),),
        )
        assert rescued[0].killed is False
        assert save_events

        # This is the same event bridge used immediately after a successful
        # rescue in _send_combat_resolutions/PvP resolution.
        dispatch_item_set_event(session, "nohealth", server_tick=500)

        cooldown_id = TalentDatabase(DEFAULT_STATIC_DB_PATH).status_effect_wire_id(
            "trait_wisdom_all_death_trigger_effect_cooldown",
        )
        (cooldown_entry, cooldown_expires) = next(
            (entry, expires)
            for entry, expires in session.gameplay_runtime_status_effects.values()
            if int(entry.effect_id) == cooldown_id
        )
        assert cooldown_entry.field_10 == 300 * 25
        assert cooldown_expires == pytest.approx(1300.0)

        from dso_server.services.item_set_programs import (
            reconcile_item_set_programs,
        )
        reconcile_item_set_programs(session)
        assert any(
            int(entry.effect_id) == cooldown_id
            for entry, _expires in session.gameplay_runtime_status_effects.values()
        )

        combat.player_health[actor_id][0] = 0
        blocked, no_save_events = CharacterServer._rescue_wisdom_death_trigger(
            session, (lethal_hit(),),
        )
        assert blocked[0].killed is True
        assert no_save_events == ()

        # The authored cooldown expires at 300 s, after which another save is
        # eligible and creates a fresh 300 s effect through the same event.
        now[0] += 300.1
        ready, ready_events = CharacterServer._rescue_wisdom_death_trigger(
            session, (lethal_hit(),),
        )
        assert ready[0].killed is False
        assert ready_events


def test_mage_critical_and_ranger_stun_traits_modify_their_skill_hits():
    combat = LocalCombatState(
        load_local_monster_encounter(
            DEFAULT_STATIC_DB_PATH,
            "a0001_start_tutorial_dun",
            include_spawn_areas=False,
        ),
        player_actor_id=1,
        player_health=1000,
    )
    talents = TalentDatabase(DEFAULT_STATIC_DB_PATH)

    with sqlite3.connect(DEFAULT_STATIC_DB_PATH) as database:
        mage_index = database.execute(
            "SELECT rowid - 1 FROM _Template_Skill "
            "WHERE Id='mage_magicmissile_default'"
        ).fetchone()[0]
        ranger_index = database.execute(
            "SELECT rowid - 1 FROM _Template_Skill "
            "WHERE Id='ranger_mightystab_default'"
        ).fetchone()[0]

    mage_talent = talents.definition(
        "trait_wisdom_mage_hitCritical_Trigger"
    )
    mage_sources = talents.status_effect_entries(
        mage_talent, target_rank=1, actor_id=1,
        first_instance_id=200, server_tick=500,
    )
    mage_geometry = combat._modified_player_skill_geometry(
        combat._load_player_skill_geometry(mage_index), mage_sources,
    )
    critical = next(
        effect for effect in mage_geometry.user_status_effects
        if effect.resource_id
        == "trait_wisdom_mage_hitCritical_trigger_effect"
    )
    assert critical.trigger == "hitcritical"
    assert combat._effect_applies(
        critical, cast_id=1, killed=False, critical_hit=True,
    )
    assert not combat._effect_applies(
        critical, cast_id=1, killed=False, critical_hit=False,
    )

    ranger_talent = talents.definition(
        "trait_wisdom_ranger_hitStunned_Trigger"
    )
    ranger_sources = talents.status_effect_entries(
        ranger_talent, target_rank=1, actor_id=1,
        first_instance_id=210, server_tick=500,
    )
    ranger_geometry = combat._modified_player_skill_geometry(
        combat._load_player_skill_geometry(ranger_index), ranger_sources,
    )
    stunned = next(
        effect for effect in ranger_geometry.victim_status_effects
        if effect.resource_id
        == "trait_wisdom_ranger_hitStunned_trigger_effect"
    )
    assert stunned.trigger == "hitstunned"
    assert stunned.values[0] == pytest.approx(-0.5)
    assert combat._effect_applies(
        stunned, cast_id=2, killed=False, stunned_hit=True,
    )
    assert not combat._effect_applies(
        stunned, cast_id=2, killed=False, stunned_hit=False,
    )
    monster_id = combat.living_actor_ids[0]
    extra_damage, _damage_types = combat.status_effect_immediate_damage(
        monster_id, (stunned,), (100.0, 100.0), now=500.0,
    )
    assert extra_damage == 50


@pytest.mark.parametrize(
    ("talent_id", "visual_id"),
    (
        (
            "trait_wisdom_dwarf_towerInRange_Trigger",
            "trait_wisdom_dwarf_towerInRange_trigger_aura_onTurret",
        ),
        (
            "trait_wisdom_dwarf_towerDestroyed_trigger",
            "trait_wisdom_dwarf_towerDestroyed_trigger_aura",
        ),
    ),
)
def test_dwarf_tower_traits_attach_their_aura_to_turret_casts(
    talent_id, visual_id,
):
    combat = LocalCombatState(
        load_local_monster_encounter(
            DEFAULT_STATIC_DB_PATH,
            "a0001_start_tutorial_dun",
            include_spawn_areas=False,
        ),
        player_actor_id=1,
        player_health=1000,
    )
    talent = TalentDatabase(DEFAULT_STATIC_DB_PATH).definition(talent_id)
    sources = TalentDatabase(DEFAULT_STATIC_DB_PATH).status_effect_entries(
        talent, target_rank=1, actor_id=1,
        first_instance_id=300, server_tick=500,
    )
    with sqlite3.connect(DEFAULT_STATIC_DB_PATH) as database:
        skill_index = database.execute(
            "SELECT rowid - 1 FROM _Template_Skill "
            "WHERE Id='dwarf_CombatTurret_default'"
        ).fetchone()[0]

    geometry = combat._modified_player_skill_geometry(
        combat._load_player_skill_geometry(skill_index), sources,
    )
    assert any(
        effect.resource_id == visual_id and effect.trigger == "skillstart"
        for effect in geometry.location_visual_effects
    )

