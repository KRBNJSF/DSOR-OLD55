"""Current authored set events fire only after authoritative transitions."""

from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest

from dso_server.gameplay.item_set_procs import collect_trigger_rules, resolve_for_trigger
from dso_server.gameplay.local_combat_state import LocalCombatState
from dso_server.gameplay.local_monster_state import load_local_player_only_encounter
from dso_server.gameplay.player_combat_stats import (
    CombatModifier, calculate_player_combat_stats,
)
from dso_server.paths import DEFAULT_STATIC_DB_PATH
from dso_server.persistence import readonly_db
from dso_server.protocol.gameplay_protocol import decode_status_effect_command_batch
from dso_server.protocol.inventory_codec import InventoryInfo, ItemInfo
from dso_server.protocol.item_set_protocol import ItemSetDatabase
from dso_server.services.base import CharacterService
from dso_server.services import item_set_events
from dso_server.tests.test_health_globe_pickup import world, place_globe, set_health
from dso_server.tests.test_pvp_matchmaking import _session


@pytest.fixture(scope="module")
def sets():
    return ItemSetDatabase(DEFAULT_STATIC_DB_PATH)


def evaluate(sets, resource, count=None):
    definition = next(x for x in sets.definitions if x.set_id == resource)
    parts = tuple(part.split("|")[0] for part in definition.parts)
    return sets.evaluate(parts[:count], class_name="warrior")


def load_effect(resource):
    return LocalCombatState._load_victim_status_effects(
        readonly_db.connect(DEFAULT_STATIC_DB_PATH), resource,
    )[0]


def resolved(evaluation, event):
    return resolve_for_trigger(
        evaluation, DEFAULT_STATIC_DB_PATH, trigger=event,
        loader=LocalCombatState._load_victim_status_effects,
        rng=SimpleNamespace(random=lambda: 0.0),
    )


@pytest.fixture
def wearer():
    s = _session(52261, 261, "Set wearer")
    s.gameplay_combat_state = LocalCombatState(
        load_local_player_only_encounter(DEFAULT_STATIC_DB_PATH, "a0200_kingscity"),
        player_actor_id=s.gameplay_remote_actor_id, player_health=1000,
    )
    s.gameplay_inventory = InventoryInfo(health_points=1000, secondary_resource=100)
    s.gameplay_chase_server_tick = 200
    s.gameplay_presence_callback = None
    s.gameplay_last_move = None
    s.gameplay_spawn_position = (0.0, 0.0, 0.0)
    s.send_reliable_ordered = Mock()
    s.gameplay_deadline_timer = lambda delay, callback, args=(), kwargs=None: SimpleNamespace(
        start=Mock(), cancel=Mock(), daemon=False, delay=delay,
        callback=callback, args=args, kwargs=kwargs or {},
    )
    yield s
    for timer in s.gameplay_projectile_timers.values():
        timer.cancel()


@pytest.mark.parametrize("set_id,event,effect,duration", [
    ("set_warrior_dragan_01_T3", "hitblocked", "item_e_dragan_block_proc", 125),
    ("set_warrior_ingredient_cave", "pickupingredientitem", "itemset_ingredient_cave_buff", 3000),
    ("set_ce_2025_warrior", "costskillresource", "ce2025_instinct_awakening", 125),
])
def test_current_authored_event_rules_preserve_duration_and_program_marker(
        sets, set_id, event, effect, duration):
    values = resolved(evaluate(sets, set_id), event)
    definition = next(x for x in values if x.resource_id == effect)
    assert definition.duration_ticks == duration
    assert definition.item_set_program


@pytest.mark.parametrize(("template_id", "resource_id", "stat_fields", "equipment_slot"), [
    (
        "all_unique_belt_premium_01",
        "item_unique_all_belt_premium",
        ("minimum_damage", "maximum_damage", "attack_speed"),
        11,
    ),
    (
        "all_unique_ring_premium_01",
        "item_unique_all_ring_premium_01",
        ("critical_rating",),
        13,
    ),
])
def test_zeal_kill_proc_accumulates_stats_and_keeps_latest_icon_count(
        sets, wearer, template_id, resource_id, stat_fields, equipment_slot):
    wearer.gameplay_inventory = InventoryInfo(
        items=[ItemInfo(item_id=1, template_id=template_id)],
        equipment_slots={1: (equipment_slot,)},
        health_points=1000,
        secondary_resource=100,
    )
    wearer.gameplay_item_set_evaluation = sets.evaluate_inventory(
        wearer.gameplay_inventory, class_name="warrior",
    )
    assert template_id in wearer.gameplay_item_set_evaluation.equipped_template_ids
    base_sources = (
        (CombatModifier("Critical", ("1000", "absolute", "Rating")),)
        if resource_id == "item_unique_all_ring_premium_01" else ()
    )

    def stats(sources):
        return calculate_player_combat_stats(
            DEFAULT_STATIC_DB_PATH,
            class_name="warrior",
            level=max(1, int(wearer.gameplay_character.level)),
            inventory=wearer.gameplay_inventory,
            modifier_sources=(*base_sources, *sources),
        )

    baseline = stats(())
    one_stack_stats = None
    two_stack_stats = None
    for kill_index, tick in enumerate((200, 205), start=1):
        definitions = item_set_events.dispatch_item_set_event(
            wearer, "kill", server_tick=tick, event_seed=kill_index,
        )
        assert [definition.resource_id for definition in definitions] == [resource_id]
        active = [
            entry for entry in wearer.gameplay_persistent_status_effects.values()
            if int(entry.effect_id) == int(definitions[0].effect_id)
        ]
        # R225 BuffBar increments stack count (+1 per ADD) only when previous
        # stack instances remain alive; removing old instances erases the icon.
        assert len(active) == kill_index
        assert all(entry.field_18 == 0 and not entry.field_26 for entry in active)
        assert all(
            int(entry.field_04) in wearer.gameplay_timed_status_effect_expiries
            for entry in active
        )
        if kill_index == 1:
            one_stack_stats = stats(tuple(active))
        else:
            two_stack_stats = stats(tuple(active))

    for field in stat_fields:
        one_stack_bonus = getattr(one_stack_stats, field) - getattr(baseline, field)
        two_stack_bonus = getattr(two_stack_stats, field) - getattr(baseline, field)
        assert one_stack_bonus > 0
        assert two_stack_bonus == pytest.approx(one_stack_bonus * 2)

    payload, bit_length = wearer.send_reliable_ordered.call_args.args[0]
    commands = decode_status_effect_command_batch(payload, bit_length).commands
    assert len(commands) == 1
    entries = [entry for command in commands for entry in command.value.entries]
    assert len(entries) == 1
    assert entries[0].has_details and entries[0].field_18 == 0 and not entries[0].field_26


def test_zeal_kill_proc_caps_at_100_stacks_and_refreshes_without_removal(sets, wearer):
    wearer.gameplay_inventory = InventoryInfo(
        items=[ItemInfo(item_id=1, template_id="all_unique_ring_premium_01")],
        equipment_slots={1: (13,)},
        health_points=1000,
        secondary_resource=100,
    )
    wearer.gameplay_item_set_evaluation = sets.evaluate_inventory(
        wearer.gameplay_inventory, class_name="warrior",
    )
    effect_id = None
    for kill_index in range(1, 101):
        definitions = item_set_events.dispatch_item_set_event(
            wearer, "kill", server_tick=200 + kill_index, event_seed=kill_index,
        )
        effect_id = definitions[0].effect_id
    active_ids = [
        instance_id for instance_id, entry in wearer.gameplay_persistent_status_effects.items()
        if int(entry.effect_id) == int(effect_id)
    ]
    assert len(active_ids) == 100

    wearer.send_reliable_ordered.reset_mock()
    item_set_events.dispatch_item_set_event(wearer, "kill", server_tick=350, event_seed=101)
    assert [
        instance_id for instance_id, entry in wearer.gameplay_persistent_status_effects.items()
        if int(entry.effect_id) == int(effect_id)
    ] == active_ids
    payload, bit_length = wearer.send_reliable_ordered.call_args.args[0]
    commands = decode_status_effect_command_batch(payload, bit_length).commands
    assert len(commands) == 1
    entries = list(commands[0].value.entries)
    assert [entry.field_04 for entry in entries] == active_ids
    assert all(entry.field_25 and not entry.has_details and not entry.field_26 for entry in entries)


def test_zeal_stacks_persist_across_map_transition_and_expire_if_idle(sets, monkeypatch):
    from dso_server.persistence.account_state import _state_from_document, _state_to_document
    from dso_server.services import combat_resolution, consumables, player_persistence
    from dso_server.tests.fixtures.characters import character_server
    from dso_server.tests.test_recipe_progression import initialize

    cleanups = []
    server = character_server(SimpleNamespace(addCleanup=cleanups.append))
    try:
        clock = {"epoch": 1900000000.0}
        monkeypatch.setattr(combat_resolution.time, "time", lambda: clock["epoch"])
        monkeypatch.setattr(consumables.time, "time", lambda: clock["epoch"])
        monkeypatch.setattr(player_persistence.time, "time", lambda: clock["epoch"])

        session = initialize(server, 47910)
        session.connected = True
        session.gameplay_combat_state = LocalCombatState(
            load_local_player_only_encounter(DEFAULT_STATIC_DB_PATH, "a0200_kingscity"),
            player_actor_id=session.gameplay_remote_actor_id, player_health=1000,
        )
        session.gameplay_deadline_timer = lambda delay, callback, args=(), kwargs=None: SimpleNamespace(
            delay=delay, callback=callback, args=args, start=Mock(), cancel=Mock(), daemon=False,
        )
        session.send_reliable_ordered = Mock()
        session.gameplay_inventory = InventoryInfo(
            items=[
                ItemInfo(item_id=1, template_id="all_unique_belt_premium_01"),
                ItemInfo(item_id=2, template_id="all_unique_ring_premium_01"),
            ],
            equipment_slots={1: (11,), 2: (13,)},
            health_points=1000,
            secondary_resource=100,
        )
        session.gameplay_item_set_evaluation = sets.evaluate_inventory(
            session.gameplay_inventory, class_name="warrior",
        )
        for kill_index in (1, 2, 3):
            item_set_events.dispatch_item_set_event(
                session, "kill", server_tick=200 + kill_index, event_seed=kill_index,
            )
        assert len(session.gameplay_persistent_status_effects) == 6  # 3 belt + 3 ring

        # Advance 30s before finishing the map: 30s remains out of 60s.
        clock["epoch"] += 30.0
        captured = _state_from_document(_state_to_document(server._capture_account_state(session)))
        assert len(captured.timed_status_effect_expiries) == 6
        assert all(value == pytest.approx(-30.0) for value in captured.timed_status_effect_expiries.values())
        server.account_store.put(captured, flush=True)

        # Enter next map; the new map's restored effects resume from 30s remaining.
        from dso_server.services import player_init_state
        monkeypatch.setattr(player_init_state.time, "time", lambda: clock["epoch"])
        restored = initialize(server, 47911)
        restored.connected = True
        restored.gameplay_combat_state = LocalCombatState(
            load_local_player_only_encounter(DEFAULT_STATIC_DB_PATH, "a0200_kingscity"),
            player_actor_id=restored.gameplay_remote_actor_id, player_health=1000,
        )
        restored.gameplay_deadline_timer = lambda delay, callback, args=(), kwargs=None: SimpleNamespace(
            delay=delay, callback=callback, args=args, start=Mock(), cancel=Mock(), daemon=False,
        )
        restored.send_reliable_ordered = Mock()
        server._restore_consumable_timers(restored)

        assert len(restored.gameplay_persistent_status_effects) == 6
        assert all(
            entry.field_08 == 0 and entry.field_0c == 750 and entry.field_10 == 750 and not entry.field_26
            for entry in restored.gameplay_persistent_status_effects.values()
        )
        assert all(
            restored.gameplay_timed_status_effect_expiries[entry.field_04] == pytest.approx(clock["epoch"] + 30.0)
            for entry in restored.gameplay_persistent_status_effects.values()
        )
        restored_timers = [
            timer for key, timer in restored.gameplay_projectile_timers.items()
            if isinstance(key, tuple) and key[0] == "persistent-effect-expire"
        ]
        assert len(restored_timers) == 6
        assert all(timer.delay == pytest.approx(30.0) for timer in restored_timers)

        # Killing a mob on the new map refreshes all existing stacks back to 60s
        # and adds the next stack (+1 belt, +1 ring = 8).
        clock["epoch"] += 10.0
        item_set_events.dispatch_item_set_event(
            restored, "kill", server_tick=500, event_seed=4,
        )
        assert len(restored.gameplay_persistent_status_effects) == 8
        assert all(
            restored.gameplay_timed_status_effect_expiries[instance_id] == pytest.approx(clock["epoch"] + 60.0)
            for instance_id in restored.gameplay_persistent_status_effects
        )

        # Without killing for the full 60s, the restored expiry timer cleans up
        # all stacks cleanly from both server state and client.
        clock["epoch"] += 60.01
        restored.send_reliable_ordered.reset_mock()
        for key, timer in list(restored.gameplay_projectile_timers.items()):
            if isinstance(key, tuple) and key[0] == "persistent-effect-expire":
                timer.callback(*timer.args)
        assert not restored.gameplay_persistent_status_effects
        assert not restored.gameplay_timed_status_effect_expiries
        expired_labels = [
            call.kwargs.get("label") for call in restored.send_reliable_ordered.call_args_list
        ]
        assert expired_labels.count("persistent-status-expired") == 2

        # Death (KeepOnDeath=0) clears persisted Zeal buffs as well.
        item_set_events.dispatch_item_set_event(
            restored, "kill", server_tick=600, event_seed=5,
        )
        assert len(restored.gameplay_persistent_status_effects) == 2
        server._clear_player_death_effects(restored)
        assert not restored.gameplay_persistent_status_effects
        assert not restored.gameplay_timed_status_effect_expiries
    finally:
        for fn in reversed(cleanups):
            fn()


def test_ammon_and_alliance_tiers_upgrade_original_globe_parameters(sets):
    for set_id, resource in (("set_warrior_ammon_T1", "item_ammon_set_invigorate"),
                             ("set_warrior_alliance_set", "item_alliance_set_refresh")):
        first = resolved(evaluate(sets, set_id, 1), "pickuphealthglobe")
        third = resolved(evaluate(sets, set_id, 3), "pickuphealthglobe")
        assert len(first) == len(third) == 1
        assert first[0].resource_id == third[0].resource_id == resource
        assert first[0].values[:3] == (0.15, 0.0, 0.0)
        assert third[0].values[:3] == (0.15, 0.15, 0.3)


def test_location_globe_proc_has_actual_receiver_damage_and_is_not_a_wearer_effect(sets, wearer):
    wearer.gameplay_item_set_evaluation = evaluate(sets, "set_warrior_alliance_set")
    with patch.object(CharacterService, "_send_player_skill_status_effects") as users, \
         patch.object(CharacterService, "_schedule_player_location_visuals") as locations, \
         patch("dso_server.services.player_damage.player_damage_range", return_value=(100, 120)):
        item_set_events.dispatch_item_set_event(wearer, "pickuphealthglobe", server_tick=200)
    assert len(users.call_args.args[1]) == 2
    assert all(x.item_set_target == "user" for x in users.call_args.args[1])
    shell = locations.call_args.args[2][0]
    assert shell.resource_id == "item_alliance_set_explosion_aura"
    assert shell.item_set_target == "location"
    assert locations.call_args.kwargs["receiver_status_effects"]
    assert locations.call_args.kwargs["player_damage_range"] == (100, 120)




def test_block_bridge_works_without_any_socket_rules_and_does_not_duplicate_hit(sets, wearer):
    wearer.gameplay_item_set_evaluation = evaluate(sets, "set_warrior_dragan_01_T3")
    assert wearer.gameplay_socket_effect_evaluation is None
    with patch.object(CharacterService, "_send_player_skill_status_effects") as apply:
        CharacterService._dispatch_socket_event(wearer, "hitblocked", server_tick=200)
        CharacterService._dispatch_socket_event(wearer, "hit", server_tick=200)
    assert apply.call_count == 1
    definition = apply.call_args.args[1][0]
    assert definition.resource_id == "item_e_dragan_block_proc"
    assert definition.values[:2] == (0.01, 0.01)


def test_low_health_enters_once_and_ends_authored_parent_on_recovery(sets, wearer):
    wearer.gameplay_item_set_evaluation = evaluate(sets, "set_warrior_temple_01")
    parent = load_effect("item_temple_set_bonus")
    rule = next(x for x in collect_trigger_rules(wearer.gameplay_item_set_evaluation)
                if x.resource_id == parent.resource_id)
    assert rule.off_trigger == "notlowhealth"
    with patch.object(CharacterService, "_send_player_skill_status_effects") as apply, \
         patch.object(CharacterService, "_end_player_runtime_effects") as end:
        for health in (1000, 300, 200, 500):
            CharacterService._update_low_health_socket_state(
                wearer, current_health=health, maximum_health=1000, server_tick=200,
            )
    assert apply.call_count == 1
    assert apply.call_args.args[1][0].effect_id == parent.effect_id
    assert end.call_count == 1
    assert end.call_args.args[1](parent)
    assert not end.call_args.args[1](load_effect("ce2025_instinct_awakening"))


@pytest.mark.parametrize("class_name,set_id", [
    ("warrior", "set_warrior_01_worlddrop"),
    ("mage", "set_mage_01_worlddrop"),
    ("ranger", "set_ranger_01_worlddrop"),
    ("dwarf", "set_dwarf_01_worlddrop"),
])
def test_skill_hit_blocked_worlddrop_set_procs_on_the_authoritative_block(
        sets, wearer, class_name, set_id):
    definition = next(item for item in sets.definitions if item.set_id == set_id)
    wearer.gameplay_character.class_id = {
        "warrior": 0, "mage": 1, "ranger": 2, "dwarf": 3,
    }[class_name]
    wearer.gameplay_item_set_evaluation = sets.evaluate(
        tuple(part.split("|")[0] for part in definition.parts),
        class_name=class_name,
    )

    with patch.object(CharacterService, "_send_player_skill_status_effects") as apply:
        CharacterService._dispatch_socket_event(
            wearer, "hitblocked", server_tick=200,
        )

    (effect,) = apply.call_args.args[1]
    assert effect.resource_id == "item_speedboost"
    assert effect.duration_ticks == 50


@pytest.mark.parametrize("set_id,resource", [
    ("set_ranger_dragonweapons_01", "item_unique_ranger_dragon_set_01_bonus"),
    ("set_warrior_dragonweapons_01", "item_unique_warrior_dragon_set_01_bonus"),
    ("set_mage_dragonweapons_01", "item_unique_mage_dragon_set_01_bonus"),
    ("set_dwarf_dragonweapons_01", "item_unique_dwarf_dragon_set_01_bonus"),
])
def test_dragon_weapon_offense_bonus_starts_and_stops_at_low_health(
        sets, wearer, set_id, resource):
    definition = next(item for item in sets.definitions if item.set_id == set_id)
    wearer.gameplay_item_set_evaluation = sets.evaluate(
        tuple(part.split("|")[0] for part in definition.parts),
    )

    with patch.object(CharacterService, "_send_player_skill_status_effects") as apply, \
         patch.object(CharacterService, "_end_player_runtime_effects") as end:
        for health in (1000, 300, 200, 500):
            CharacterService._update_low_health_socket_state(
                wearer, current_health=health, maximum_health=1000,
                server_tick=200,
            )

    assert apply.call_count == 1
    assert apply.call_args.args[1][0].resource_id == resource
    assert end.call_count == 1
    assert end.call_args.args[1](load_effect(resource))


@pytest.mark.parametrize("class_name,set_id,resource,skill", [
    ("ranger", "set_ranger_dragonweapons_01", "item_unique_ranger_dragon_set_01_bonus", "mightystab"),
    ("warrior", "set_warrior_dragonweapons_01", "item_unique_warrior_dragon_set_01_bonus", "angrystrike"),
    ("mage", "set_mage_dragonweapons_01", "item_unique_mage_dragon_set_01_bonus", "magicmissile"),
    ("dwarf", "set_dwarf_dragonweapons_01", "item_unique_dwarf_dragon_set_01_bonus", "HeavyShot"),
])
def test_dragon_weapon_low_health_conversion_is_a_live_until_off_status(
        sets, wearer, class_name, set_id, resource, skill):
    definition = next(item for item in sets.definitions if item.set_id == set_id)
    wearer.gameplay_character.class_id = {
        "warrior": 0, "mage": 1, "ranger": 2, "dwarf": 3,
    }[class_name]
    wearer.gameplay_item_set_evaluation = sets.evaluate(
        tuple(part.split("|")[0] for part in definition.parts),
        class_name=class_name,
    )

    CharacterService._update_low_health_socket_state(
        wearer, current_health=300, maximum_health=1000, server_tick=200,
    )
    effect = load_effect(resource)
    active = [
        entry for entry, _expiry in wearer.gameplay_runtime_status_effects.values()
        if entry.effect_id == effect.effect_id
    ]
    assert len(active) == 1
    assert any(
        current.resource_id == resource and current.persistent
        for current in wearer.gameplay_item_set_programs.values()
    )

    row = readonly_db.connect(DEFAULT_STATIC_DB_PATH).execute(
        "SELECT rowid-1 FROM _Template_Skill WHERE Id=? OR Id=?",
        (skill, f"{class_name}_{skill}_default"),
    ).fetchone()
    assert row is not None
    index = int(row[0])
    combat = wearer.gameplay_combat_state
    base = combat._load_player_skill_geometry(index)
    modified = combat._modified_player_skill_geometry(
        base, tuple(CharacterService._active_skill_modifier_sources(wearer)),
    )
    assert "fire" in str(modified.damage_type).casefold()

    CharacterService._update_low_health_socket_state(
        wearer, current_health=500, maximum_health=1000, server_tick=210,
    )
    assert not any(
        entry.effect_id == effect.effect_id
        for entry, _expiry in wearer.gameplay_runtime_status_effects.values()
    )


def test_low_health_parent_enables_only_the_equipped_temple_torso_guardian(sets, wearer):
    evaluation = evaluate(sets, "set_warrior_temple_01")
    assert resolved(evaluation, "hit") == ()
    parent = load_effect("item_temple_set_bonus")
    with patch.object(CharacterService, "_active_skill_modifier_sources", return_value=(parent,)):
        active = item_set_events.active_item_set_evaluation(wearer, evaluation, DEFAULT_STATIC_DB_PATH)
    effects = resolved(active, "hit")
    assert [x.resource_id for x in effects] == ["item_temple_set_fire_guardian"]
    with patch.object(CharacterService, "_active_skill_modifier_sources", return_value=()):
        inactive = item_set_events.active_item_set_evaluation(wearer, evaluation, DEFAULT_STATIC_DB_PATH)
    assert resolved(inactive, "hit") == ()




def test_temple_alternative_torsos_count_as_one_part(sets):
    definition = next(x for x in sets.definitions if x.set_id == "set_warrior_temple_01")
    first_four = definition.parts[:4]
    alternatives = definition.parts[4].split("|")
    for torso in alternatives:
        active = sets.evaluate((*first_four, torso), class_name="warrior")
        assert max(x.equipped_parts for x in active.active_tiers
                   if x.set_id == definition.set_id) == 5
        assert any(x.trigger == "lowhealth" for x in collect_trigger_rules(active))
    # Even an invalid synthetic loadout with all variants contributes one part.
    active = sets.evaluate((*first_four, *alternatives), class_name="warrior")
    assert max(x.equipped_parts for x in active.active_tiers
               if x.set_id == definition.set_id) == 5






@pytest.mark.parametrize("resource,available,expected", [
    ("mage_frozenorb_default", 100, 1),
    ("mage_frozenorb_default", 0, 0),
    ("mage_magicmissile_default", 100, 0),
])
def test_resource_event_requires_real_accepted_cost(wearer, resource, available, expected):
    combat = wearer.gameplay_combat_state
    combat.register_player(wearer.gameplay_remote_actor_id, 1000,
                           maximum_resource=100, current_resource=available)
    index = readonly_db.connect(DEFAULT_STATIC_DB_PATH).execute(
        "SELECT rowid-1 FROM _Template_Skill WHERE Id=?", (resource,),
    ).fetchone()[0]
    with patch.object(item_set_events, "dispatch_item_set_event") as dispatch, \
         patch.object(CharacterService, "_request_account_save"):
        CharacterService._apply_player_skill_resource(
            wearer, combat, skill_index=index, modifier_sources=(), now=100,
        )
    assert dispatch.call_count == expected
    if expected:
        assert combat.player_resource[wearer.gameplay_remote_actor_id][0] < available


def test_paid_resource_event_survives_outbound_failure(wearer):
    combat = wearer.gameplay_combat_state
    combat.register_player(wearer.gameplay_remote_actor_id, 1000,
                           maximum_resource=100, current_resource=100)
    index = readonly_db.connect(DEFAULT_STATIC_DB_PATH).execute(
        "SELECT rowid-1 FROM _Template_Skill WHERE Id='mage_frozenorb_default'",
    ).fetchone()[0]
    wearer.send_reliable_ordered.side_effect = OSError("send failed")
    with patch.object(item_set_events, "dispatch_item_set_event") as dispatch:
        with pytest.raises(OSError, match="send failed"):
            CharacterService._apply_player_skill_resource(
                wearer, combat, skill_index=index, modifier_sources=(), now=100,
            )
    assert dispatch.call_count == 1


def test_globe_pickup_only_fires_after_consumption_and_cannot_replay(world, sets):
    s = world.session
    s.gameplay_item_set_evaluation = evaluate(sets, "set_warrior_ammon_T1", 3)
    maximum = s.gameplay_combat_state.player_maximum_health
    item_id = place_globe(s)
    with patch.object(CharacterService, "_send_player_skill_status_effects") as apply:
        set_health(s, maximum)
        assert not world.server._pickup_world_item(s, item_id, automatic=True)
        assert apply.call_count == 0
        set_health(s, maximum // 2)
        assert world.server._pickup_world_item(s, item_id, automatic=True)
        assert not world.server._pickup_world_item(s, item_id, automatic=True)
    assert apply.call_count == 1
    assert apply.call_args.args[1][0].values[:3] == (0.15, 0.15, 0.3)


def test_ingredient_pickup_only_fires_after_capacity_check_and_cannot_replay(world, sets):
    from dso_server.services import world as world_service
    s = world.session
    s.gameplay_item_set_evaluation = evaluate(sets, "set_warrior_ingredient_cave")
    item_id = place_globe(s, "activated_stone_essence")
    s.gameplay_inventory = InventoryInfo()
    with patch.object(CharacterService, "_send_player_skill_status_effects") as apply:
        with patch.object(world_service, "add_world_drop_to_inventory", side_effect=ValueError("full")):
            assert not world.server._pickup_world_item(s, item_id, automatic=False)
        assert item_id in s.gameplay_world_loot
        assert apply.call_count == 0
        assert world.server._pickup_world_item(s, item_id, automatic=False)
        assert not world.server._pickup_world_item(s, item_id, automatic=False)
    assert apply.call_count == 1
    assert apply.call_args.args[1][0].resource_id == "itemset_ingredient_cave_buff"
    assert apply.call_args.args[1][0].duration_ticks == 3000
