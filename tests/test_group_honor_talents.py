"""Focused runtime coverage for Group and Fame (Honor) talents."""

from pathlib import Path
import sqlite3
from threading import RLock
import time
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from dso_server.gameplay.group_talents import group_talent_effect_ids
from dso_server.gameplay.local_combat_state import LocalCombatState
from dso_server.gameplay.local_monster_state import load_local_monster_encounter
from dso_server.gameplay.player_combat_stats import (
    _calculate_player_combat_stats,
    prime_player_combat_database,
)
from dso_server.gameplay.player_skill_timing import PlayerSkillTimingState
from dso_server.gameplay.status_modifier_runtime import (
    evaluate_active_status_modifiers,
    load_status_modifier_catalog,
    snapshot_player_modifier_sources,
)
from dso_server.paths import DEFAULT_STATIC_DB_PATH
from dso_server.protocol.inventory_codec import InventoryInfo
from dso_server.protocol.player_init_protocol import TalentSelectionEntry
from dso_server.protocol.talent_protocol import TalentDatabase
from dso_server.services.battleground import BattlegroundService
from dso_server.services.base import CharacterService
from dso_server.services.character_server import CharacterServer
from dso_server.services.pvp_combat import PVPCombatService


def _status_id(resource_id: str) -> int:
    with sqlite3.connect(DEFAULT_STATIC_DB_PATH) as database:
        row = database.execute(
            "SELECT rowid - 1 FROM _Template_StatusEffect WHERE Id=?",
            (resource_id,),
        ).fetchone()
    assert row is not None
    return int(row[0])


def _fake_session(character_id: int, selection=None):
    character = SimpleNamespace(
        character_id=character_id, level=100, class_id=3,
    )
    categories = [SimpleNamespace(selected_skills=()) for _ in range(4)]
    if selection is not None:
        categories[2] = SimpleNamespace(selected_skills=(selection,))
    return SimpleNamespace(
        flow_lock=RLock(),
        gameplay_character=character,
        gameplay_remote_actor_id=character_id + 1000,
        gameplay_talent_categories=categories,
        gameplay_persistent_status_effects={},
        gameplay_timed_status_effect_expiries={},
        gameplay_runtime_status_effects={},
        gameplay_item_set_effects={},
        gameplay_socket_effects={},
        gameplay_item_set_evaluation=None,
        gameplay_socket_effect_evaluation=None,
        gameplay_last_move=None,
        gameplay_combat_state=None,
        gameplay_presence_callback=None,
    )


def _talent_statuses(talent_id: str, rank: int, *, actor_id=1):
    database = TalentDatabase(DEFAULT_STATIC_DB_PATH)
    definition = database.definition(talent_id)
    return database.status_effect_entries(
        definition,
        target_rank=rank,
        actor_id=actor_id,
        first_instance_id=100,
        server_tick=0,
        causer_level=100,
    )


def test_group_aura_effect_and_group_effect_obey_the_20m_party_gate():
    talent_database = TalentDatabase(DEFAULT_STATIC_DB_PATH)
    group_skill = TalentSelectionEntry(
        3, 0, "trait_groupskill_warrior_smash",
    )
    group_momentum = TalentSelectionEntry(
        1, 0, "trait_groupskill_warrior_battlecry",
    )
    group_aura = TalentSelectionEntry(
        1, 0, "trait_groupaura_warrior_hp_max",
    )
    source = _fake_session(1, group_skill)
    peer = _fake_session(2, group_aura)
    source.gameplay_talent_categories[2] = SimpleNamespace(
        selected_skills=(group_skill, group_momentum),
    )
    combat = SimpleNamespace(
        encounter=SimpleNamespace(static_database_path=DEFAULT_STATIC_DB_PATH),
    )
    source.gameplay_combat_state = peer.gameplay_combat_state = combat
    source.gameplay_last_move = SimpleNamespace(
        relative_position=(0.0, 0.0, 0.0),
    )
    peer.gameplay_last_move = SimpleNamespace(
        relative_position=(19.0, 0.0, 0.0),
    )
    source_statuses = []
    for selection in (group_skill, group_momentum):
        source_statuses.extend(talent_database.status_effect_entries(
            talent_database.definition(selection.resource_id),
            target_rank=int(selection.field_00),
            actor_id=source.gameplay_remote_actor_id,
            first_instance_id=100 + len(source_statuses),
            server_tick=0,
            causer_level=100,
        ))
    source.gameplay_persistent_status_effects = {
        entry.field_04: entry for entry in source_statuses
    }

    def presence(_session, event):
        if event[0] == "combat_targets":
            return (
                (source.gameplay_remote_actor_id, (0.0, 0.0, 0.0), source),
                (peer.gameplay_remote_actor_id,
                 peer.gameplay_last_move.relative_position, peer),
            )
        if event[0] == "group_peers_in_instance":
            return (peer,)
        return ()

    source.gameplay_presence_callback = presence
    with (
        patch.object(CharacterService, "_expire_runtime_status_effects", lambda _s: None),
        patch.object(CharacterService, "_active_pvp_victim_modifier_sources", lambda _s: ()),
    ):
        nearby_sources = CharacterServer._active_skill_modifier_sources(source)
        group_skill_ids = group_talent_effect_ids(DEFAULT_STATIC_DB_PATH)
        assert any(
            int(getattr(entry, "effect_id", -1)) in group_skill_ids
            for entry in nearby_sources
        )
        assert any(
            int(getattr(entry, "effect_id", -1))
            == _status_id("trait_groupaura_warrior_hpmax_effect")
            for entry in nearby_sources
        )

        database = prime_player_combat_database(DEFAULT_STATIC_DB_PATH)
        plain = _calculate_player_combat_stats(
            database, class_name="warrior", level=100,
            inventory=InventoryInfo(), modifier_sources=(),
        )
        boosted = _calculate_player_combat_stats(
            database, class_name="warrior", level=100,
            inventory=InventoryInfo(), modifier_sources=nearby_sources,
        )
        assert boosted.maximum_health == round(plain.maximum_health * 1.01)

        encounter = load_local_monster_encounter(
            DEFAULT_STATIC_DB_PATH, "b1201_pve", include_spawn_areas=False,
        )
        local_combat = LocalCombatState(
            encounter, player_actor_id=1, player_health=1000,
        )
        with sqlite3.connect(DEFAULT_STATIC_DB_PATH) as database_file:
            skill_index = database_file.execute(
                "SELECT rowid - 1 FROM _Template_Skill "
                "WHERE Id='warrior_mightybash_default'"
            ).fetchone()[0]
        base_geometry = local_combat._load_player_skill_geometry(skill_index)
        modified_geometry = local_combat._modified_player_skill_geometry(
            base_geometry, nearby_sources,
        )
        smash_effect = next(
            effect for effect in modified_geometry.user_status_effects
            if effect.resource_id
            == "groupskill_warrior_smash_critical_damage_buff_aura"
        )
        assert smash_effect.values[0] == pytest.approx(0.065)
        with sqlite3.connect(DEFAULT_STATIC_DB_PATH) as database_file:
            battlecry_index = database_file.execute(
                "SELECT rowid - 1 FROM _Template_Skill "
                "WHERE Id='warrior_battlecry_default'"
            ).fetchone()[0]
        battlecry_geometry = local_combat._load_player_skill_geometry(
            battlecry_index,
        )
        modified_battlecry = local_combat._modified_player_skill_geometry(
            battlecry_geometry, nearby_sources,
        )
        assert any(
            effect.resource_id == "groupskill_warrior_battlecry_buff_aura"
            for effect in modified_battlecry.user_status_effects
        )

        peer.gameplay_last_move.relative_position = (21.0, 0.0, 0.0)
        distant_sources = CharacterServer._active_skill_modifier_sources(source)
        assert not any(
            int(getattr(entry, "effect_id", -1)) in group_skill_ids
            for entry in distant_sources
        )
        assert not any(
            int(getattr(entry, "effect_id", -1))
            == _status_id("trait_groupaura_warrior_hpmax_effect")
            for entry in distant_sources
        )
        assert not any(
            int(getattr(entry, "effect_id", -1)) in group_skill_ids
            for entry in distant_sources
        )


def test_group_momentum_battlecry_builds_its_party_aura():
    encounter = load_local_monster_encounter(
        DEFAULT_STATIC_DB_PATH, "b1201_pve", include_spawn_areas=False,
    )
    combat = LocalCombatState(encounter, player_actor_id=1, player_health=1000)
    with sqlite3.connect(DEFAULT_STATIC_DB_PATH) as database:
        skill_index = database.execute(
            "SELECT rowid - 1 FROM _Template_Skill "
            "WHERE Id='warrior_battlecry_default'"
        ).fetchone()[0]
    base_geometry = combat._load_player_skill_geometry(skill_index)
    talent_effects = _talent_statuses(
        "trait_groupskill_warrior_battlecry", 1,
    )
    modified = combat._modified_player_skill_geometry(
        base_geometry, talent_effects,
    )
    assert any(
        effect.resource_id == "groupskill_warrior_battlecry_buff_aura"
        for effect in modified.user_status_effects
    )


def test_group_aura_resource_and_cooldown_effects_are_authoritative():
    resource_source = _fake_session(11)
    resource_peer = _fake_session(
        12, TalentSelectionEntry(
            2, 0, "trait_groupaura_dwarf_resource_restore",
        ),
    )
    resource_source.gameplay_combat_state = resource_peer.gameplay_combat_state = object()
    resource_source.gameplay_last_move = SimpleNamespace(
        relative_position=(0.0, 0.0, 0.0),
    )
    resource_peer.gameplay_last_move = SimpleNamespace(
        relative_position=(10.0, 0.0, 0.0),
    )

    def resource_presence(_session, event):
        if event[0] == "combat_targets":
            return (
                (11, (0.0, 0.0, 0.0), resource_source),
                (12, (10.0, 0.0, 0.0), resource_peer),
            )
        if event[0] == "group_peers_in_instance":
            return (resource_peer,)
        return ()

    resource_source.gameplay_presence_callback = resource_presence
    with (
        patch.object(CharacterService, "_expire_runtime_status_effects", lambda _s: None),
        patch.object(CharacterService, "_active_pvp_victim_modifier_sources", lambda _s: ()),
    ):
        CharacterServer._active_skill_modifier_sources(resource_source)
        with resource_source.flow_lock:
            active_sources = snapshot_player_modifier_sources(resource_source)
        resource_bonus = evaluate_active_status_modifiers(
            load_status_modifier_catalog(DEFAULT_STATIC_DB_PATH), active_sources,
        ).health_globe_resource
        assert resource_bonus.absolute == pytest.approx(0.015)

    cooldown_source = _fake_session(21)
    cooldown_peer = _fake_session(
        22, TalentSelectionEntry(
            1, 0, "trait_groupaura_dwarf_cooldown_reduction",
        ),
    )
    cooldown_source.gameplay_combat_state = cooldown_peer.gameplay_combat_state = object()
    cooldown_source.gameplay_last_move = SimpleNamespace(
        relative_position=(0.0, 0.0, 0.0),
    )
    cooldown_peer.gameplay_last_move = SimpleNamespace(
        relative_position=(10.0, 0.0, 0.0),
    )

    def cooldown_presence(_session, event):
        if event[0] == "combat_targets":
            return (
                (21, (0.0, 0.0, 0.0), cooldown_source),
                (22, (10.0, 0.0, 0.0), cooldown_peer),
            )
        if event[0] == "group_peers_in_instance":
            return (cooldown_peer,)
        return ()

    cooldown_source.gameplay_presence_callback = cooldown_presence
    now = time.perf_counter()
    cooldown_source.gameplay_player_skill_timing = PlayerSkillTimingState(
        cooldowns={"skill01": now + 100.0},
    )
    cooldown_effect_id = _status_id(
        "trait_groupaura_dwarf_cooldown_reduction_aura_effect",
    )
    cooldown_source._gameplay_group_aura_cooldown_ticks = {
        cooldown_effect_id: now - 10.0,
    }
    with (
        patch.object(CharacterService, "_expire_runtime_status_effects", lambda _s: None),
        patch.object(CharacterService, "_active_pvp_victim_modifier_sources", lambda _s: ()),
    ):
        CharacterServer._active_skill_modifier_sources(cooldown_source)
    remaining = (
        cooldown_source.gameplay_player_skill_timing.cooldowns["skill01"]
        - time.perf_counter()
    )
    assert remaining == pytest.approx(100.0 * 0.99**2, rel=1e-4)


def test_all_four_fame_focus_effects_reach_runtime_stats_and_honor():
    database = prime_player_combat_database(DEFAULT_STATIC_DB_PATH)
    inventory = InventoryInfo()
    plain = _calculate_player_combat_stats(
        database, class_name="warrior", level=100,
        inventory=inventory, modifier_sources=(),
    )
    damage = _talent_statuses("fame_focus_talent_02_playerdmgbonus", 3)[0]
    defense = _talent_statuses(
        "fame_focus_talent_03_playerdmgresistence", 3,
    )[0]
    assert _calculate_player_combat_stats(
        database, class_name="warrior", level=100,
        inventory=inventory, modifier_sources=(damage,),
    ).minimum_damage > plain.minimum_damage
    assert _calculate_player_combat_stats(
        database, class_name="warrior", level=100,
        inventory=inventory, modifier_sources=(defense,),
    ).pvp_damage_taken_multiplier == pytest.approx(0.97)

    stun_effect = _talent_statuses(
        "fame_focus_talent_04_playerstundefense", 3,
    )[0]
    active = evaluate_active_status_modifiers(
        load_status_modifier_catalog(DEFAULT_STATIC_DB_PATH), (stun_effect,),
    )
    duration = active.status_group_duration(("disabled",))
    assert duration.apply(200, minimum=0) == 191

    encounter = load_local_monster_encounter(
        DEFAULT_STATIC_DB_PATH, "b1201_pve", include_spawn_areas=False,
    )
    combat = LocalCombatState(encounter, player_actor_id=1, player_health=1000)
    with sqlite3.connect(DEFAULT_STATIC_DB_PATH) as database_file:
        stun_definition = LocalCombatState._load_victim_status_effects(
            database_file, "Stun", default_trigger="hit",
        )[0]
    session = _fake_session(1)
    session.gameplay_combat_state = combat
    with (
        patch.object(CharacterService, "_player_status_immunity_groups",
                     return_value=frozenset()),
        patch.object(CharacterService, "_player_crowd_control_returns",
                     side_effect=lambda _s, _combat, effects, **_kwargs: effects),
        patch.object(CharacterService, "_active_skill_modifier_sources",
                     return_value=(stun_effect,)),
    ):
        shortened = PVPCombatService._filter_player_status_effects(
            session, (stun_definition,), pvp=True,
        )
    assert shortened[0].duration_ticks == 24

    honor = _talent_statuses("fame_focus_talent_01_honorbonus", 3)[0]
    session = _fake_session(1)
    session.gameplay_persistent_status_effects = {honor.field_04: honor}
    entry = SimpleNamespace(
        session=session,
        honor_earned=lambda _rounds, *, match_won: 1000,
    )
    server = SimpleNamespace(static_database_path=DEFAULT_STATIC_DB_PATH)
    assert BattlegroundService._match_honor_earned(
        server, entry, 4, match_won=False,
    ) == 1030


def test_fame_kill_player_traits_trigger_their_heal_and_damage_buff():
    source_effects = tuple(
        SimpleNamespace(effect_id=_status_id(effect_id))
        for effect_id in (
            "allclass_passive_onkill_refill_pvp_restriction",
            "allclass_passive_onkill_boost_pvp_restriction",
        )
    )
    combat = SimpleNamespace(
        encounter=SimpleNamespace(static_database_path=Path(DEFAULT_STATIC_DB_PATH)),
        _effect_applies=LocalCombatState._effect_applies,
    )
    healed = []
    buffs = []
    with (
        patch.object(CharacterService, "_active_skill_modifier_sources",
                     return_value=source_effects),
        patch.object(CharacterService, "_apply_player_instant_status_healing",
                     side_effect=lambda _s, values: healed.extend(values)),
        patch.object(CharacterService, "_send_player_skill_status_effects",
                     side_effect=lambda _s, values, **_kwargs: buffs.extend(values)),
    ):
        PVPCombatService._pvp_kill_player_talent_effects(
            SimpleNamespace(), combat, cast_id=99, server_tick=500,
        )
    assert [effect.resource_id for effect in healed] == [
        "pvp_talent_reinvigorate",
    ]
    assert [effect.resource_id for effect in buffs] == [
        "pvp_talent_killingstreak",
    ]


def test_fame_death_nova_and_support_aura_resolve_from_die_events():
    encounter = load_local_monster_encounter(
        DEFAULT_STATIC_DB_PATH, "b1201_pve", include_spawn_areas=False,
    )
    combat = LocalCombatState(encounter, player_actor_id=1, player_health=1000)
    for source_id, expected in (
        ("mage_passive_ondeath_nova_activation", "mage_supernova_aura"),
        ("allclass_supportaura_talent_activation", "allclass_supportaura"),
    ):
        effects = combat.status_event_location_effects(
            (_status_id(source_id),), "die", cast_id=123,
            event_host_actor_id=1, event_host_is_player=True,
        )
        assert expected in {effect.resource_id for effect in effects}
