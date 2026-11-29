"""Authoritative cast deadlines, authored modifiers and ingress rejection."""

from contextlib import ExitStack
from dataclasses import replace
import sqlite3
import time
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from dso_server.gameplay.player_skill_timing import (
    PlayerSkillTimingState, apply_skill_cooldown_effect,
    reserve_player_skill_timing, rollback_player_skill_timing,
    restore_player_skill_timing, snapshot_player_skill_timing,
)
from dso_server.gameplay.status_modifier_runtime import parse_modifier
from dso_server.paths import DEFAULT_STATIC_DB_PATH
from dso_server.protocol import combat_protocol as protocol
from dso_server.runtime.transport import Session
from dso_server.services.base import CharacterService
from dso_server.services import player_combat
from dso_server.tests import test_combat_entities as combat_fixtures
from dso_server.tests import test_local_combat_state as local_fixtures


@pytest.fixture
def combat():
    fixture = local_fixtures.LocalCombatStateTests()
    fixture.setUp()
    return fixture.state


def skill(combat, resource):
    with sqlite3.connect(DEFAULT_STATIC_DB_PATH) as database:
        row = database.execute(
            "SELECT rowid-1 FROM _Template_Skill WHERE Id=?", (resource,),
        ).fetchone()
        if row is None:
            for class_name in ("mage", "warrior", "ranger", "dwarf"):
                row = database.execute(
                    "SELECT rowid-1 FROM _Template_Skill WHERE Id=?",
                    (f"{class_name}_{resource}_default",),
                ).fetchone()
                if row is not None:
                    break
        if row is None:
            raise AssertionError(f"skill {resource!r} is missing from this static DB")
        index = int(row[0])
    return index, combat._load_player_skill_geometry(index)


def effect(resource, *, stacks=1, values=()):
    with sqlite3.connect(DEFAULT_STATIC_DB_PATH) as database:
        index = database.execute(
            "SELECT rowid-1 FROM _Template_StatusEffect WHERE Id=?", (resource,),
        ).fetchone()[0]
    return SimpleNamespace(effect_id=index, field_18=stacks - 1, values=values)


def session():
    return Session(("127.0.0.1", 40997), object())


def test_cadence_scales_uses_shared_recovery_and_does_not_accumulate_grace(combat):
    s = session()
    _, basic = skill(combat, "magicmissile")
    _, other = skill(combat, "fireball")
    reservation = reserve_player_skill_timing(s, basic, speed=2, now=100)
    assert reservation.cast_ready_at == pytest.approx(100 + round(15 / 2) / 25)
    assert reserve_player_skill_timing(s, other, speed=2, now=100.1) is None
    assert reserve_player_skill_timing(s, basic, speed=2, now=100.28) is not None
    assert s.gameplay_player_skill_timing.cast_ready_at == pytest.approx(100.64)
    assert reserve_player_skill_timing(s, basic, speed=2, now=100.48) is None
    assert reserve_player_skill_timing(s, basic, speed=2, now=100.50) is not None
    assert s.gameplay_player_skill_timing.cast_ready_at == pytest.approx(100.96)
    _, unscaled = skill(combat, "frostnova")
    r = reserve_player_skill_timing(session(), unscaled, speed=10, now=100)
    assert r.cast_ready_at == pytest.approx(100 + unscaled.skill_unblock_frame / 25)


def test_escape_can_interrupt_other_cast_but_cannot_bypass_its_own_cooldown(combat):
    s = session()
    _, channel = skill(combat, "arcanetorrent")
    _, teleport = skill(combat, "teleport")
    assert reserve_player_skill_timing(s, channel, now=100) is not None
    assert reserve_player_skill_timing(s, teleport, now=100.1) is not None
    assert s.gameplay_player_skill_timing.cast_ready_at == pytest.approx(100.26)
    assert reserve_player_skill_timing(s, teleport, now=101) is None
def test_stacked_cost_modifiers_add_into_one_relative_bucket(combat):
    _, explosive = skill(combat, "explosiveshot")
    modified = combat._modified_player_skill_geometry(explosive, (
        parse_modifier("ResourceCost:-0.3,relative,RangerSkills"),
        parse_modifier("ResourceCost:-0.3,relative,explosiveshot"),
        parse_modifier("ResourceCost:-0.05,absolute,explosiveshot"),
    ))
    # 0.8 * (1 - 0.6) - 0.05, not 0.8 * 0.7 * 0.7 - 0.05.
    assert modified.resource_cost_fraction == pytest.approx(
        explosive.resource_cost_fraction * 0.4 - 0.05
    )


@pytest.mark.parametrize("available,accepted", [(33, True), (32.5, True), (32.4, False)])
def test_skill_cost_uses_class_base_pool_not_raised_maximum(combat, available, accepted):
    """A level-100 ranger with pet/wisdom bonuses has 194 concentration.

    Trap (ResourceCost 0.33) still costs 33, the client's base-pool price, and
    the client's half-up rounded comparison decides whether it may be cast.
    """
    s = funded_session(combat, available)
    s.gameplay_character = SimpleNamespace(character_id=23, class_id=2, level=100)
    combat.register_player(123, 1000, maximum_resource=194, current_resource=available)
    index, geometry = skill(combat, "trap")
    with patch.object(s, "send_reliable_ordered"), \
         patch.object(CharacterService, "_request_account_save"):
        assert CharacterService._apply_player_skill_resource(
            s, combat, skill_index=index, modifier_sources=(), now=100,
        ) is accepted
    expected = max(0.0, available - 100 * geometry.resource_cost_fraction) if accepted else available
    assert combat.player_resource[123][0] == pytest.approx(expected)


def test_snapshot_restore_keeps_elapsed_time_and_recovery_category():
    original = PlayerSkillTimingState({"skill01": 110, "skill02": 99}, 100.5, "skill01")
    document = snapshot_player_skill_timing(original, now=100, now_epoch=1000)
    restored = restore_player_skill_timing(document, now=500, now_epoch=1000.2)
    assert restored.cooldowns == pytest.approx({"skill01": 509.8})
    assert restored.cast_ready_at == pytest.approx(500.3)
    assert restored.cast_category == "skill01"
    expired = restore_player_skill_timing(document, now=500, now_epoch=1011)
    assert expired.cooldowns == {}
    assert expired.cast_ready_at == 0
    assert restore_player_skill_timing({"cooldowns": {"bad": float("nan")}}).cooldowns == {}


def test_remaining_cooldown_start_tick_and_reset_preserve_cast_recovery():
    s = session()
    s.gameplay_player_skill_timing = PlayerSkillTimingState(
        {"skill10": 130, "skill01": 120, "skill11": 140}, 101,
    )
    assert apply_skill_cooldown_effect(s, effect(
        "mage_arcanetorrent_cd_reduction", values=(-5,),
    ), DEFAULT_STATIC_DB_PATH, now=100)
    assert s.gameplay_player_skill_timing.cooldowns["skill10"] == 125
    aura = effect("mage_singularity_buff_cdreduction_aura_effect", values=(-0.25,))
    assert not apply_skill_cooldown_effect(s, aura, DEFAULT_STATIC_DB_PATH, now=100)
    assert apply_skill_cooldown_effect(s, aura, DEFAULT_STATIC_DB_PATH, now=100, tick=True)
    assert s.gameplay_player_skill_timing.cooldowns["skill01"] == 115
    assert apply_skill_cooldown_effect(s, effect("pvp_cooldown_reset"), DEFAULT_STATIC_DB_PATH, now=100)
    assert s.gameplay_player_skill_timing.cooldowns == {}
    assert s.gameplay_player_skill_timing.cast_ready_at == 101


def test_incite_critical_causer_effect_reduces_every_active_skill_cooldown(combat):
    s = session()
    s.gameplay_character = SimpleNamespace(character_id=23, class_id=0, level=55)
    s.gameplay_remote_actor_id = 123
    s.gameplay_combat_state = combat

    _, angrystrike = skill(combat, "angrystrike")
    incite_talent_id = effect("warrior_angrystrike_talent3").effect_id
    geometry = combat._modified_player_skill_geometry(
        angrystrike, (incite_talent_id,),
    )
    incite = next(
        definition for definition in geometry.victim_status_effects
        if definition.resource_id == "warrior_all_cdreset"
    )
    assert incite.trigger == "hitcritical"
    assert incite.effect_hosts.casefold() == "causer"
    assert incite.duration_ticks == 0
    assert "activecooldown" in incite.modifier_kinds
    assert not combat._effect_applies(
        incite, cast_id=77, killed=False, critical_hit=False,
    )
    assert combat._effect_applies(
        incite, cast_id=77, killed=False, critical_hit=True,
    )

    now = time.perf_counter()
    cooldowns = {
        f"skill{index:02d}".casefold(): now + 5.0
        for index in range(1, 12)
    }
    s.gameplay_player_skill_timing = PlayerSkillTimingState(
        cooldowns, cast_ready_at=now + 0.25, cast_category="skill01",
    )
    cast_recovery = s.gameplay_player_skill_timing.cast_ready_at
    resolution = SimpleNamespace(
        source_actor_id=123,
        attacker_actor_id=123,
        target_actor_id=456,
        damage_immune=False,
        victim_status_effects=(incite,),
        server_tick=200,
    )

    with patch.object(s, "send_reliable_ordered"):
        CharacterService._apply_caster_hosted_hit_effects(s, (resolution,))

    after = time.perf_counter()
    assert set(s.gameplay_player_skill_timing.cooldowns) == set(cooldowns)
    for category in cooldowns:
        assert s.gameplay_player_skill_timing.cooldowns[category] - after == pytest.approx(
            4.0, abs=0.05,
        )
    assert s.gameplay_player_skill_timing.cast_ready_at == cast_recovery


def test_failed_resource_payment_rolls_back_and_premature_cast_never_pays(combat):
    s = session()
    index, geometry = skill(combat, "arcanemanifestation")
    with patch.object(CharacterService, "_apply_player_skill_resource", side_effect=[False, True]) as pay:
        args = dict(skill_index=index, modifier_sources=(), speed=1, now=100)
        assert not CharacterService._accept_player_skill_timing(s, combat, **args)
        assert s.gameplay_player_skill_timing.cooldowns == {}
        assert s.gameplay_player_skill_timing.cast_ready_at == 0
        assert CharacterService._accept_player_skill_timing(s, combat, **args)
        assert not CharacterService._accept_player_skill_timing(s, combat, **args)
        assert pay.call_count == 2


def test_cadence_is_judged_by_arrival_not_by_when_a_worker_reaches_the_cast(combat):
    s = session()
    index, geometry = skill(combat, "markshot")
    recovery = geometry.skill_unblock_frame / 25
    with patch.object(CharacterService, "_apply_player_skill_resource", return_value=True):
        args = dict(skill_index=index, modifier_sources=(), speed=1)
        s.current_message_received_at = 100.0
        assert CharacterService._accept_player_skill_timing(s, combat, now=100.0, **args)
        # The previous arrow sat in the ingress queue; this one arrived on
        # schedule and is processed at once.
        s.current_message_received_at = 100.0 + recovery
        assert CharacterService._accept_player_skill_timing(s, combat, now=100.4 + recovery, **args)
        s.current_message_received_at = None
        assert s.gameplay_player_skill_timing.cast_ready_at == pytest.approx(100.0 + 2 * recovery)


def funded_session(combat, current_resource):
    s = session()
    s.gameplay_character = SimpleNamespace(character_id=23, class_id=1, level=100)
    s.gameplay_remote_actor_id = 123
    s.gameplay_combat_state = combat
    s.gameplay_inventory = SimpleNamespace(
        health_points=1000, secondary_resource=float(current_resource),
    )
    combat.register_player(
        123, 1000, maximum_resource=100, current_resource=current_resource,
    )
    return s


def test_resource_pricing_exception_releases_unpaid_timing_reservation(combat):
    s = funded_session(combat, 100)
    index, _geometry = skill(combat, "frozenorb")
    with patch.object(combat, "player_skill_resource_fractions", side_effect=RuntimeError("pricing failed")), \
         patch.object(s, "send_reliable_ordered") as send:
        with pytest.raises(RuntimeError, match="pricing failed"):
            CharacterService._accept_player_skill_timing(
                s, combat, skill_index=index, modifier_sources=(), speed=1, now=100,
            )
    send.assert_not_called()
    assert combat.player_resource[123][0] == 100
    assert s.gameplay_player_skill_timing.cooldowns == {}
    assert s.gameplay_player_skill_timing.cast_ready_at == 0


@pytest.mark.parametrize("current_resource", [0, 100])
def test_resource_packet_failure_retains_timing_only_after_actual_debit(combat, current_resource):
    s = funded_session(combat, current_resource)
    index, geometry = skill(combat, "arcanemanifestation")
    with patch.object(s, "send_reliable_ordered", side_effect=OSError("send failed")):
        with pytest.raises(OSError, match="send failed"):
            CharacterService._accept_player_skill_timing(
                s, combat, skill_index=index, modifier_sources=(), speed=1, now=100,
            )
    state = s.gameplay_player_skill_timing
    if current_resource:
        expected = current_resource - 100 * geometry.resource_cost_fraction
        assert combat.player_resource[123][0] == pytest.approx(expected)
        assert s.gameplay_inventory.secondary_resource == pytest.approx(expected)
        assert state.cooldowns[geometry.cooldown_category.casefold()] == pytest.approx(100 + geometry.cooldown_seconds)
        assert state.cast_ready_at > 100
    else:
        # The rejection packet can fail too; that is still an unpaid cast.
        assert combat.player_resource[123][0] == 0
        assert state.cooldowns == {}
        assert state.cast_ready_at == 0


def test_resource_helper_false_after_debit_does_not_release_timing(combat):
    s = funded_session(combat, 100)
    index, geometry = skill(combat, "arcanemanifestation")
    debit = combat.apply_player_skill_resource

    def debit_and_replace_inventory(*args, **kwargs):
        result = debit(*args, **kwargs)
        s.gameplay_inventory = SimpleNamespace(health_points=1000, secondary_resource=100)
        return result

    with patch.object(combat, "apply_player_skill_resource", side_effect=debit_and_replace_inventory), \
         patch.object(s, "send_reliable_ordered") as send:
        assert not CharacterService._accept_player_skill_timing(
            s, combat, skill_index=index, modifier_sources=(), speed=1, now=100,
        )
    send.assert_not_called()
    assert combat.player_resource[123][0] == pytest.approx(100 - 100 * geometry.resource_cost_fraction)
    assert s.gameplay_player_skill_timing.cooldowns[geometry.cooldown_category.casefold()] > 100
    assert s.gameplay_player_skill_timing.cast_ready_at > 100


def test_rollback_does_not_undo_concurrent_status_reset(combat):
    s = session()
    _, geometry = skill(combat, "frozenorb")
    reservation = reserve_player_skill_timing(s, geometry, now=100)
    apply_skill_cooldown_effect(s, effect("pvp_cooldown_reset"), DEFAULT_STATIC_DB_PATH, now=100)
    rollback_player_skill_timing(s, reservation)
    assert s.gameplay_player_skill_timing.cooldowns == {}


@pytest.mark.parametrize("kind", ["bullet", "target_bullet", "target_point_bullet", "skill", "target_skill", "shifted_skill"])
def test_all_client_skill_commands_reject_without_payment_or_damage(kind):
    fixture = combat_fixtures.MixedEntityCastTests()
    fixture.setUp()
    try:
        s, combat = fixture.source, fixture.combat
        index, geometry = skill(combat, "frozenorb" if "bullet" in kind else "frostnova")
        s.gameplay_skill_book_ids = {index}
        s.gameplay_player_skill_timing = PlayerSkillTimingState({geometry.cooldown_category.casefold(): 1000})
        base = (0, index, 0.0, 0xFFFFFF00, 0xFFFFFF00)
        direction = (0.0, 0.0, 1.0, 0.0)
        target = (25.0, 0.0, 53.0)
        commands = {
            "bullet": (protocol.BULLET_SKILL_COMMAND, protocol.BulletSkill(*base, direction, 0)),
            "target_bullet": (protocol.TARGET_BULLET_SKILL_COMMAND, protocol.TargetBulletSkill(*base, direction, 0, fixture.monster)),
            "target_point_bullet": (protocol.TARGET_POINT_BULLET_SKILL_COMMAND, protocol.TargetPointBulletSkill(*base, direction, 0, target)),
            "skill": (protocol.SKILL_COMMAND, protocol.SkillCast(*base)),
            "target_skill": (protocol.TARGET_SKILL_COMMAND, protocol.TargetSkillCast(*base, fixture.monster)),
            "shifted_skill": (protocol.SHIFTED_SKILL_COMMAND, protocol.ShiftedSkill(*base, 0, target)),
        }
        command, request = commands[kind]
        stats = SimpleNamespace(minimum_damage=10, maximum_damage=10, pvp_damage_range=(10, 10), critical_hit_chance=0,
                                critical_damage_multiplier=2, attack_speed=1, skill_modifier_sources=())
        with ExitStack() as stack:
            decoder = "decode_" + kind + ("_skill" if "bullet" in kind else "")
            stack.enter_context(patch.object(player_combat, decoder, return_value=request))
            stack.enter_context(patch.object(player_combat, "calculate_player_combat_stats", return_value=stats))
            stack.enter_context(patch.object(player_combat.time, "perf_counter", return_value=100))
            operations = [stack.enter_context(patch.object(CharacterService, name)) for name in (
                "_apply_player_skill_resource", "_consume_active_essence", "_cancel_mount_cast",
                "_remove_mount_ride", "_cleanse_player_skill_debuffs", "_snapshot_pvp_skill_targets",
            )]
            handler = CharacterService._handle_bullet_skill if "bullet" in kind else CharacterService._handle_spatial_skill
            handler(s, b"\x8b" + command.to_bytes(2, "little"))
            for operation in operations:
                operation.assert_not_called()
        assert not combat.pending_runtime_player_hits
        assert not s.gameplay_pending_pvp_hits
        assert not s.gameplay_projectile_timers
    finally:
        fixture.doCleanups()


def test_rejected_recast_preserves_all_first_cast_projectile_and_pvp_impacts():
    fixture = combat_fixtures.MixedEntityCastTests()
    fixture.setUp()
    try:
        index, geometry = skill(fixture.combat, "magicmissile")
        fixture.source.gameplay_skill_book_ids = {index}
        fixture.skill = replace(fixture.skill, skill_index=index)
        fixture.combat._player_skill_geometry[index] = replace(
            geometry, bullet_count=3, impact_count=2, reproduction_count=0,
            impact_radius=0, location_status_effects=(), location_visual_effects=(),
            bullet_death_effects=(),
        )
        monsters, players = fixture.cast()
        assert len(monsters) == len(players) == 3
        before_monsters = dict(fixture.combat.pending_runtime_player_hits)
        before_players = dict(fixture.source.gameplay_pending_pvp_hits)
        stats = SimpleNamespace(minimum_damage=10, maximum_damage=10, pvp_damage_range=(10, 10), critical_hit_chance=0,
                                critical_damage_multiplier=2, attack_speed=1, skill_modifier_sources=())
        with patch.object(player_combat, "decode_bullet_skill", return_value=replace(fixture.skill, cast_id=999)), \
             patch.object(player_combat, "calculate_player_combat_stats", return_value=stats), \
             patch.object(CharacterService, "_apply_player_skill_resource") as pay:
            CharacterService._handle_bullet_skill(fixture.source, b"\x8b" + protocol.BULLET_SKILL_COMMAND.to_bytes(2, "little"))
        pay.assert_not_called()
        assert fixture.combat.pending_runtime_player_hits == before_monsters
        assert fixture.source.gameplay_pending_pvp_hits == before_players
        for pending in monsters:
            result = fixture.combat.resolve_runtime_player_hit(
                pending.source_actor_id, pending.cast_id, pending.impact_index, now=pending.due_at,
            )
            assert result is not None and result.damage > 0
    finally:
        fixture.doCleanups()
