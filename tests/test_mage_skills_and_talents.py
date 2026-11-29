"""Verification suite for all Mage skills, talents, Mind Control, Guardian, explosions, and PvE/PvP parity."""

from dataclasses import replace
import math
from pathlib import Path
import sqlite3
from types import SimpleNamespace
from unittest.mock import Mock
import time

import pytest

from dso_server.gameplay.combat_entities import shifted_skill_phases
from dso_server.gameplay import local_combat_state
from dso_server.gameplay.local_combat_state import (
    LocalCombatState,
    PlayerLocationVisual,
    VictimStatusEffectDefinition,
    effective_attack_speed,
)
from dso_server.gameplay.player_combat_stats import (
    CombatModifier,
    calculate_player_combat_stats,
)
from dso_server.gameplay.player_skill_timing import (
    PlayerSkillTimingState,
    reserve_player_skill_timing,
)
from dso_server.paths import DEFAULT_STATIC_DB_PATH
from dso_server.protocol.combat_protocol import BULLET_SKILL_COMMAND, SHIFTED_SKILL_COMMAND, BulletSkill, ShiftedSkill, TargetPointBulletSkill
from dso_server.protocol.gameplay_commands import LOCAL_PLAYER_ACTOR_ID
from dso_server.protocol.inventory_codec import InventoryInfo
from dso_server.runtime.transport import Session
from dso_server.services import combat_resolution, player_combat, player_owned_resolution_dispatch, player_summons
from dso_server.services.base import CharacterService
from tests import test_local_combat_state as lcs_tests

skill_database_index = lcs_tests.skill_database_index
status_effect_index = lcs_tests.status_effect_index


def _load_effect(encoded: str) -> VictimStatusEffectDefinition:
    with sqlite3.connect(
        f"file:{DEFAULT_STATIC_DB_PATH.as_posix()}?mode=ro", uri=True
    ) as db:
        effects = LocalCombatState._load_victim_status_effects(db, encoded)
    assert effects, f"failed to load status effect {encoded!r}"
    return effects[0]


def _talent_modifier(talent_id: str, rank: int = 1) -> SimpleNamespace:
    with sqlite3.connect(
        f"file:{DEFAULT_STATIC_DB_PATH.as_posix()}?mode=ro", uri=True
    ) as db:
        row = db.execute(
            "SELECT s.rowid - 1 FROM _Template_SkillTalent t "
            "JOIN _Template_StatusEffect s ON s.Id = t.StatusEffectId "
            "WHERE t.Id = ? LIMIT 1",
            (talent_id,),
        ).fetchone()
    if row is None:
        with sqlite3.connect(
            f"file:{DEFAULT_STATIC_DB_PATH.as_posix()}?mode=ro", uri=True
        ) as db:
            row = db.execute(
                "SELECT rowid - 1 FROM _Template_StatusEffect WHERE Id = ? LIMIT 1",
                (talent_id,),
            ).fetchone()
    assert row is not None, f"missing status effect for {talent_id!r}"
    return SimpleNamespace(effect_id=int(row[0]), field_18=max(0, rank - 1), values=())


def _new_combat_state() -> LocalCombatState:
    harness = lcs_tests.LocalCombatStateTests(
        "test_a_mind_controlled_monster_walks_to_another_monster"
    )
    harness.setUp()
    return harness.state


def test_all_42_mage_talents_and_14_skills_exist_and_modify_cleanly():
    state = _new_combat_state()
    with sqlite3.connect(
        f"file:{DEFAULT_STATIC_DB_PATH.as_posix()}?mode=ro", uri=True
    ) as db:
        talents = db.execute(
            "SELECT Id, SkillTemplateId FROM _Template_SkillTalent WHERE Id LIKE 'mage_%'"
        ).fetchall()
    assert len(talents) == 42
    for talent_id, skill_template_id in talents:
        geometry = state._load_player_skill_geometry(
            skill_database_index(f"mage_{skill_template_id}_default")
        )
        assert geometry is not None
        modified = state._modified_player_skill_geometry(
            geometry, (_talent_modifier(talent_id),)
        )
        assert modified is not None


def test_frozen_orb_talents_duration_snowstorm_and_icy_charge():
    state = _new_combat_state()
    orb_idx = skill_database_index("mage_frozenorb_default")
    base = state._load_player_skill_geometry(orb_idx)

    # Painful Frostbite (T1): +1.0s PvE and +1.0s PvP Frost duration
    t1_geo = state._modified_player_skill_geometry(base, (_talent_modifier("mage_frozenorb_talent1"),))
    frost = next(e for e in t1_geo.victim_status_effects if e.resource_id == "mage_frost")
    assert frost.duration_ticks == 50  # 1.0 base + 1.0 talent = 2.0s
    assert frost.pvp_duration_ticks == 50

    # Snow Storm (T3): base -2.0 + -1.5 = -3.5 (350% final explosion damage)
    t3_geo = state._modified_player_skill_geometry(base, (_talent_modifier("mage_frozenorb_talent3"),))
    final_dmg = next(
        e for e in t3_geo.bullet_death_effects
        if e.resource_id == "mage_frozen_orb_final_explosion_aura_effect"
    )
    assert final_dmg.values[0] == pytest.approx(-3.5)
    actor_id = state.living_actor_ids[0]
    dmg, _tags = state.status_effect_immediate_damage(
        actor_id, (final_dmg,), (100.0, 100.0), now=100.0
    )
    assert dmg == 350

    # Icy Charge (T2): Causer effect is loaded in bullet_death_effects with chance=1.0, never placed on monster
    t2_geo = state._modified_player_skill_geometry(base, (_talent_modifier("mage_frozenorb_talent2"),))
    mana_eff = next(
        e for e in t2_geo.bullet_death_effects
        if e.resource_id == "mage_frozen_orb_final_explosion_mana_talent_aura_effect"
    )
    assert mana_eff.chance == pytest.approx(1.0)
    assert mana_eff.effect_hosts.casefold() == "causer"
    assert mana_eff.values[0] == pytest.approx(10.0)
    state._record_monster_status_effects(actor_id, (mana_eff,), now=100.0)
    assert "mage_frozen_orb_final_explosion_mana_talent_aura_effect" not in state.monster_status_effects.get(actor_id, {})


def test_frost_nova_talents_and_hitfrost_checks_victim_status_not_damage_type():
    state = _new_combat_state()
    nova_idx = skill_database_index("mage_frostnova_default")
    base = state._load_player_skill_geometry(nova_idx)

    # Bitter Cold (T1): D 2.0->3.0 (75t), DP 1.0->1.3 (33t)
    t1_geo = state._modified_player_skill_geometry(base, (_talent_modifier("mage_frostnova_talent1"),))
    freeze = next(e for e in t1_geo.victim_status_effects if e.resource_id == "mage_freeze")
    assert freeze.duration_ticks == 75
    assert freeze.pvp_duration_ticks == 33

    # Ice Age (T3): ON:HitFrost only fires if target ALREADY has a Frost/Freeze status
    actor_a, actor_b = state.living_actor_ids[:2]
    state.monster_positions[actor_a] = (0.0, 2.0, -3.0)
    state.monster_positions[actor_b] = (1.0, 2.0, -3.0)
    frost_def = _load_effect("mage_frost,C:1.0,D:5.0")
    state._record_monster_status_effects(actor_a, (frost_def,), now=100.0)

    pending = state.start_spatial_skill_hits(
        skill_index=nova_idx,
        cast_id=7001,
        server_tick=100,
        player_position=state.encounter.coordinate_frame.world_to_wire((0.0, 2.0, 0.0)),
        source_actor_id=LOCAL_PLAYER_ACTOR_ID,
        eligible_actor_ids=(actor_a, actor_b),
        modifier_effect_ids=(_talent_modifier("mage_frostnova_talent3"),),
        player_damage_range=(100.0, 100.0),
        now=100.0,
    )
    by_target = {hit.target_actor_id: hit for hit in pending}
    res_a = state.resolve_runtime_player_hit(
        by_target[actor_a].source_actor_id,
        by_target[actor_a].cast_id,
        by_target[actor_a].impact_index,
        now=by_target[actor_a].due_at,
    )
    res_b = state.resolve_runtime_player_hit(
        by_target[actor_b].source_actor_id,
        by_target[actor_b].cast_id,
        by_target[actor_b].impact_index,
        now=by_target[actor_b].due_at,
    )
    assert any(e.resource_id == "mage_frostnova_explosion_aura" for e in res_a.victim_status_effects)
    assert not any(e.resource_id == "mage_frostnova_explosion_aura" for e in res_b.victim_status_effects)


def test_hitmagecharged_trigger_and_victim_skill_hit_damage():
    state = _new_combat_state()
    cl_idx = skill_database_index("mage_chainlightning_default")
    ice_idx = skill_database_index("mage_iceball_default")
    target_a, target_b = state.living_actor_ids[:2]
    pos_a = state.monster_positions[target_a]
    state.monster_positions[target_b] = (pos_a[0] + 2.0, pos_a[1], pos_a[2])
    player_pos = (pos_a[0] - 4.0, pos_a[1], pos_a[2])

    charged_def = _load_effect("mage_charged,C:1.0,D:5.0,$0:0.33")
    state._record_monster_status_effects(target_a, (charged_def,), now=100.0)

    # Chain Lightning Feedback: only target_a (pre-charged) receives stun (with 15% proc cast_id=8006)
    pending = state.start_bullet_skill_hits(
        BulletSkill(0, cl_idx, 0.0, 200, 8006, (1.0, 0.0, 0.0, 0.0), 0),
        state.encounter.coordinate_frame.world_to_wire(player_pos),
        source_actor_id=LOCAL_PLAYER_ACTOR_ID,
        eligible_actor_ids=(target_a, target_b),
        explicit_target_actor_ids=(target_a,),
        visible_actor_positions={
            target_a: state.monster_positions[target_a],
            target_b: state.monster_positions[target_b],
        },
        modifier_effect_ids=(_talent_modifier("mage_chainlightning_talent3"),),
        player_damage_range=(100.0, 100.0),
        now=100.0,
    )
    hit_a = next(h for h in pending if h.target_actor_id == target_a)
    hit_b = next(h for h in pending if h.target_actor_id == target_b)
    res_a = state.resolve_runtime_player_hit(
        hit_a.source_actor_id, hit_a.cast_id, hit_a.impact_index, now=hit_a.due_at
    )
    res_b = state.resolve_runtime_player_hit(
        hit_b.source_actor_id, hit_b.cast_id, hit_b.impact_index, now=hit_b.due_at
    )
    assert any(e.resource_id == "mage_chainlightning_stun" for e in res_a.victim_status_effects)
    assert not any(e.resource_id == "mage_chainlightning_stun" for e in res_b.victim_status_effects)
    # Victim-side SkillHitDamage: pre-charged target_a took +33% Chain Lightning damage vs uncharged target_b
    assert hit_a.damage_modifier == pytest.approx(hit_b.damage_modifier * 1.33, rel=1e-4)

    # Ice Missile Biting Frost ($2:0.25): frosted target takes +25% Ice Missile damage
    base_ice = state._load_player_skill_geometry(ice_idx)
    t1_ice = state._modified_player_skill_geometry(base_ice, (_talent_modifier("mage_iceball_talent1"),))
    frost_with_biting = next(e for e in t1_ice.victim_status_effects if e.resource_id == "mage_frost")
    assert frost_with_biting.values[2] == pytest.approx(0.25)
    buffed_ice_geo = state._modified_player_skill_geometry(base_ice, (frost_with_biting,))
    assert buffed_ice_geo.damage_modifier == pytest.approx(base_ice.damage_modifier * 1.25)


def test_frostwind_case_mismatch_and_zero_damage_causer_effects():
    state = _new_combat_state()
    fw_idx = skill_database_index("mage_frostwind_default")
    base = state._load_player_skill_geometry(fw_idx)
    t1 = state._modified_player_skill_geometry(
        base,
        (_talent_modifier("mage_frostwind_talent1"), _talent_modifier("mage_frostwind_talent3")),
    )
    restore = next(
        e for e in t1.victim_status_effects
        if e.resource_id.casefold() == "mage_frostwind_restore_resource"
    )
    cd = next(
        e for e in t1.victim_status_effects
        if e.resource_id.casefold() == "mage_frostwind_talent3_cooldown_reduction"
    )
    assert restore.chance == pytest.approx(1.0)
    assert restore.effect_hosts.casefold() == "causer"
    assert restore.max_stack_size == 20
    assert cd.chance == pytest.approx(1.0)
    assert cd.effect_hosts.casefold() == "causer"
    assert state.player_status_resource_delta((restore, restore), maximum_resource=100.0) == pytest.approx(20.0)


def test_lightning_explosion_respects_delay_rolls_crits_and_applies_charged():
    state = _new_combat_state()
    ls_idx = skill_database_index("mage_lightningstrike_default")
    base = state._load_player_skill_geometry(ls_idx)
    t3_geo = state._modified_player_skill_geometry(base, (_talent_modifier("mage_lightningstrike_talent3"),))
    actor_id = state.living_actor_ids[0]
    state.monster_positions[actor_id] = (0.0, 2.0, -5.0)
    before_hp = state.monster_health[actor_id]

    visual = next(
        v for v in t3_geo.location_visual_effects
        if v.resource_id == "mage_lightningstrike_talent3_lightningnova_explosion_aura"
    )
    assert visual.delay_ticks == 75  # DE:3.0s
    state.start_player_location_visuals(
        (visual,),
        position=(0.0, 2.0, -5.0),
        yaw=0.0,
        server_tick=100,
        owner_actor_id=LOCAL_PLAYER_ACTOR_ID,
        cast_id=5001,
        receiver_status_effects=t3_geo.location_status_effects,
        source_skill_index=ls_idx,
        player_damage_range=(100.0, 100.0),
        critical_hit_chance=1.0,
        critical_damage_multiplier=2.5,
        now=10.0,
    )
    # Before 3.0s delay expires: must NOT detonate
    res_early, _ = state.apply_player_location_auras(now=12.0, server_tick=150)
    assert res_early == ()
    assert state.monster_health[actor_id] == before_hp

    # At 3.0s: detonates, crits for 100 * 2.5 = 250, and installs mage_charged
    res_due, _ = state.apply_player_location_auras(now=13.0, server_tick=175)
    assert len(res_due) == 1
    assert res_due[0].critical_hit is True
    assert res_due[0].damage == 250
    assert state.monster_has_status_group(actor_id, ("magecharged",), now=13.0)


def test_singularity_gradient_scales_damage_from_center_to_edge():
    state = _new_combat_state()
    vortex_idx = skill_database_index("mage_arcanevortex_default")
    base = state._load_player_skill_geometry(vortex_idx)
    t2_geo = state._modified_player_skill_geometry(base, (_talent_modifier("mage_arcanevortex_talent2"),))
    dmg_visual = next(
        v for v in t2_geo.location_visual_effects
        if v.resource_id == "mage_singularity_damage_aura"
    )
    center_mob, edge_mob = state.living_actor_ids[:2]
    state.monster_positions[center_mob] = (0.0, 2.0, 0.0)
    state.monster_positions[edge_mob] = (4.0, 2.0, 0.0)
    state.start_player_location_visuals(
        (dmg_visual,),
        position=(0.0, 2.0, 0.0),
        yaw=0.0,
        server_tick=100,
        owner_actor_id=LOCAL_PLAYER_ACTOR_ID,
        cast_id=6001,
        receiver_status_effects=t2_geo.location_status_effects,
        source_skill_index=vortex_idx,
        player_damage_range=(100.0, 100.0),
        now=10.0,
    )
    state.apply_player_location_auras(now=10.0, server_tick=100)
    center_dot = state.monster_status_damage[(center_mob, "mage_singularity_damage_aura_effect")]
    edge_dot = state.monster_status_damage[(edge_mob, "mage_singularity_damage_aura_effect")]
    assert center_dot.coefficient > edge_dot.coefficient
    assert center_dot.coefficient == pytest.approx(0.5)
    assert edge_dot.coefficient < 0.35


def test_mind_control_damage_scapegoat_taunt_pull_and_astral_phenomenon():
    state = _new_combat_state()
    mc_idx = skill_database_index("mage_mindcontrol_default")
    base_mc = state._load_player_skill_geometry(mc_idx)
    controlled, bystander = state.living_actor_ids[:2]
    origin = state.monster_positions[controlled]
    navigation = state.encounter.navigation
    spot = None
    for angle in range(0, 360, 15):
        candidate = (
            origin[0] + 5.0 * math.cos(math.radians(angle)),
            origin[1],
            origin[2] + 5.0 * math.sin(math.radians(angle)),
        )
        try:
            candidate = navigation.project_position(candidate, max_horizontal_distance=0.5)
        except Exception:
            continue
        if not navigation.is_reachable(origin, candidate):
            continue
        first_step = navigation.advance_toward(candidate, origin, 1.0)
        if state._distance(first_step, origin) < state._distance(candidate, origin) - 0.5:
            spot = candidate
            break
    assert spot is not None
    state.monster_positions[bystander] = spot

    # Champion monsters with Mindcontrol immunity properly reject mage_mindcontrol
    mc_effect = next(e for e in base_mc.victim_status_effects if e.resource_id == "mage_mindcontrol")
    assert state.accepted_monster_status_effects(controlled, (mc_effect,), now=100.0) == ()

    # Strip champion passive immunity to simulate a normal monster target
    state.monster_status_effects.pop(controlled, None)

    # Case 1: Mind Control WITHOUT talents -> controlled turns, deals 3x
    # (+200%), and pulls the pack onto itself.
    state._record_monster_status_effects(controlled, (mc_effect,), now=100.0, source_actor_id=LOCAL_PLAYER_ACTOR_ID)
    assert state._monster_is_mind_controlled(controlled, now=100.0)
    assert state._monster_mind_control_taunt_radius(controlled, now=100.0) > 0.0
    assert state._monster_outgoing_damage_multiplier(controlled, now=100.0) == pytest.approx(3.0)

    # Bystander walks toward controlled mob instead of opposite-side player
    far_player = (
        origin[0] + (origin[0] - spot[0]) * 3.0,
        origin[1],
        origin[2] + (origin[2] - spot[2]) * 3.0,
    )
    player_wire = state.encounter.coordinate_frame.world_to_wire(far_player)
    dist_before = state._distance(state.monster_positions[bystander], state.monster_positions[controlled])
    for step in range(30):
        state.advance_monsters(
            player_wire, elapsed_seconds=0.1, server_tick=200 + step,
            eligible_actor_ids={bystander}, now=100.0 + step * 0.1,
        )
    dist_after = state._distance(state.monster_positions[bystander], state.monster_positions[controlled])
    assert dist_after < dist_before - 1.0

    # Case 2: Mind Control WITH Scapegoat (T2) -> records the authored
    # 10m mage_mindcontrol_taunt_aura as the pull radius.
    t2_mc = state._modified_player_skill_geometry(base_mc, (_talent_modifier("mage_mindcontrol_talent2"),))
    taunt_talent = next(e for e in t2_mc.victim_status_effects if e.resource_id == "mage_mindcontrol_taunt_talent")
    state._record_monster_status_effects(controlled, (taunt_talent,), now=100.0, source_actor_id=LOCAL_PLAYER_ACTOR_ID)
    assert state._monster_mind_control_taunt_radius(controlled, now=100.0) == pytest.approx(10.0)

    # Frozen Heart (T1): dying under mind control emits mage_mindcontrol_aura (DE:2.5s, 6m freeze)
    t1_mc = state._modified_player_skill_geometry(base_mc, (_talent_modifier("mage_mindcontrol_talent1"),))
    frozen_heart = next(e for e in t1_mc.victim_status_effects if e.resource_id == "mage_add_deathfrostnova")
    state._record_monster_status_effects(controlled, (frozen_heart,), now=100.0, source_actor_id=LOCAL_PLAYER_ACTOR_ID)
    death_auras = []
    state._apply_monster_incident_events(
        controlled, ("die",),
        previous_health=10, current_health=0, damage=10,
        now=101.0, cast_id=999, source_actor_id=bystander,
        location_effects_out=death_auras,
    )
    assert any(a.resource_id == "mage_mindcontrol_aura" and a.delay_ticks == 62 for a in death_auras)

    # Case 3: Astral Phenomenon (T3, EffectHosts=CauserCheckImmunity) allows previously-on-CD skill
    t3_mc = state._modified_player_skill_geometry(base_mc, (_talent_modifier("mage_mindcontrol_talent3"),))
    mindbuff = next(e for e in t3_mc.victim_status_effects if e.resource_id == "mage_mindbuff_caster")
    assert mindbuff.effect_hosts.casefold() == "causercheckimmunity"
    assert mindbuff.chance == pytest.approx(1.0)

    session = Session(("127.0.0.1", 47802), Mock())
    session.send_reliable_ordered = Mock()
    now = time.perf_counter()
    nova_idx = skill_database_index("mage_frostnova_default")
    nova_geo = state._load_player_skill_geometry(nova_idx)
    session.gameplay_player_skill_timing = PlayerSkillTimingState({"skill05": now + 15.0}, 0.0)
    # Without mindbuff -> blocked by active cooldown
    assert reserve_player_skill_timing(session, nova_geo, now=now) is None
    # With mindbuff -> CoolDown:-1.0,relative clears cooldown check
    buffed_nova = state._modified_player_skill_geometry(nova_geo, (mindbuff,))
    assert buffed_nova.ignore_active_cooldown is True
    assert reserve_player_skill_timing(session, buffed_nova, now=now) is not None


def test_guardian_mighty_guardian_and_guardian_of_flames():
    state = _new_combat_state()
    arc_idx = skill_database_index("mage_arcanemanifestation_default")

    # T1 waives cost; base costs 0.5
    assert state.player_skill_resource_fractions(arc_idx)[0] == pytest.approx(0.5)
    assert state.player_skill_resource_fractions(
        arc_idx, modifier_sources=(_talent_modifier("mage_arcanemanifestation_talent1"),)
    )[0] == pytest.approx(0.0)

    # T3 spawns mage_guardian_elemental
    t3_def = state.player_summon_definition(
        arc_idx, modifier_sources=(_talent_modifier("mage_arcanemanifestation_talent3"),)
    )
    assert t3_def.monster_template_id == "mage_guardian_elemental"

    # T2 Mighty Guardian: 2x HP, CC immunity, +50% resistance, and 15m taunt aura
    t2_src = (_talent_modifier("mage_arcanemanifestation_talent2"),)
    t2_def = state.player_summon_definition(arc_idx, modifier_sources=t2_src)
    spawn = state.spawn_player_summon(
        t2_def,
        owner_actor_id=LOCAL_PLAYER_ACTOR_ID,
        position=(0.0, 2.0, 0.0),
        yaw=0.0,
        level=55,
        server_tick=100,
        player_damage_range=(100.0, 100.0),
        modifier_sources=t2_src,
        now=100.0,
    )
    guardian = spawn.actors[0]
    hp_before = tuple(state.player_summon_health[guardian.actor_id])
    state.start_player_location_visuals(
        t2_def.location_visual_effects,
        position=(0.0, 2.0, 0.0),
        yaw=0.0,
        server_tick=100,
        owner_actor_id=LOCAL_PLAYER_ACTOR_ID,
        cast_id=9001,
        player_damage_range=(100.0, 100.0),
        now=100.0,
    )
    state.apply_player_location_auras(now=100.1, server_tick=103)
    hp_after = tuple(state.player_summon_health[guardian.actor_id])
    assert hp_after[1] == hp_before[1] * 2
    assert hp_after[0] == hp_before[0] * 2
    # Taunt radius is now 15.0m & CC is blocked
    assert state._player_summon_taunt_radius(guardian, now=100.1) == pytest.approx(15.0)
    assert state.monster_status_effect_blocked(guardian.actor_id, "Stun", now=100.1) is True


def test_pve_vs_pvp_separation_for_damage_and_aura_duration():
    stats = calculate_player_combat_stats(
        DEFAULT_STATIC_DB_PATH,
        class_name="mage",
        level=55,
        inventory=InventoryInfo(),
        modifier_sources=(
            CombatModifier("DamageFactorPvE", ("0.5", "relative")),
        ),
    )
    # PvE includes DamageFactorPvE whereas PvP omits it
    assert stats.minimum_damage > stats.pvp_minimum_damage
    assert stats.maximum_damage > stats.pvp_maximum_damage

    # PvP location aura uses player_pvp_damage_range, pvp_duration_ticks (DP), and rolls PvP crits
    state = _new_combat_state()
    nova_idx = skill_database_index("mage_frostnova_default")
    freeze = _load_effect("mage_freeze,C:1.0,D:2.0,DP:1.0")
    aura_def = VictimStatusEffectDefinition(
        resource_id="test_pvp_aura",
        effect_id=freeze.effect_id,
        chance=1.0,
        duration_ticks=50,
        pvp_duration_ticks=25,
        values=(-1.0,),
        trigger="",
        aura_radius=5.0,
        aura_targets="Enemies",
    )
    dmg_effect = _load_effect("mage_lightningstrike_talent3_lightningnova_explosion_aura_effect,C:1.0,$0:-1.0")
    dmg_effect_with_dp = replace(dmg_effect, pvp_duration_ticks=15, duration_ticks=50)
    visual = PlayerLocationVisual(
        instance_id=999,
        definition=aura_def,
        position=(0.0, 2.0, 0.0),
        yaw=0.0,
        starts_tick=100,
        expires_tick=200,
        owner_actor_id=1001,
        expires_at=200.0,
        cast_id=42,
        receiver_status_effects=(dmg_effect_with_dp,),
        source_skill_index=nova_idx,
        player_damage_range=(500.0, 500.0),
        player_pvp_damage_range=(100.0, 100.0),
        critical_hit_chance=1.0,
        critical_damage_multiplier=2.0,
        starts_at=10.0,
    )
    enemy_player = 2002
    state.player_health[enemy_player] = [1000, 1000]
    pvp_res, pvp_apps = state.apply_player_location_auras(
        now=10.0,
        server_tick=100,
        player_positions={1001: (0.0, 2.0, 0.0), enemy_player: (1.0, 2.0, 0.0)},
        hostile_player_actor_ids_by_owner={1001: {enemy_player}},
        lethal_player_actor_ids_by_owner={1001: {enemy_player}},
        player_status_aura_visuals=(visual,),
    )
    assert len(pvp_res) == 1
    assert pvp_res[0].critical_hit is True
    assert pvp_res[0].damage == 200  # uses PvP range 100 * 2.0 crit, NOT PvE 500!
    assert pvp_apps[0].status_effects[0].duration_ticks == 15  # uses DP (15), NOT D (50)!


def test_singularity_synchronicity_applies_and_ticks_cooldown_only_inside_aura(monkeypatch):
    from dso_server.gameplay import local_combat_state, player_skill_timing
    from dso_server.services import combat_resolution, player_owned_resolution_dispatch

    clock = SimpleNamespace(now=100.0)
    clock.perf_counter = lambda: clock.now
    monkeypatch.setattr(local_combat_state, "time", clock)
    monkeypatch.setattr(combat_resolution, "time", clock)
    monkeypatch.setattr(player_owned_resolution_dispatch, "time", clock)
    monkeypatch.setattr(player_skill_timing, "time", clock)
    monkeypatch.setattr(CharacterService, "_refresh_player_combat_vitals", Mock())

    state = _new_combat_state()
    vortex_idx = skill_database_index("mage_arcanevortex_default")
    base = state._load_player_skill_geometry(vortex_idx)
    assert all(
        e.chance == 0.0
        for e in base.location_owner_status_effects
        if e.resource_id == "mage_singularity_buff_cdreduction_aura_effect"
    )
    assert all(
        v.resource_id != "mage_singularity_buff_cdreduction_aura"
        for v in state.player_skill_location_visuals(vortex_idx)
    )

    talent3 = _talent_modifier("mage_arcanevortex_talent3")
    t3_geo = state._modified_player_skill_geometry(base, (talent3,))
    cd_owner = next(
        e for e in t3_geo.location_owner_status_effects
        if e.resource_id == "mage_singularity_buff_cdreduction_aura_effect"
    )
    assert cd_owner.chance == pytest.approx(1.0)
    assert cd_owner.values[0] == pytest.approx(-0.05)

    # Creator-aura children are never applied unconditionally at cast time.
    assert state.player_skill_location_owner_effects(
        vortex_idx, cast_id=7001, target_count=0, modifier_effect_ids=(talent3,),
    ) == ()

    visuals = state.player_skill_location_visuals(vortex_idx, modifier_sources=(talent3,))
    cd_visual = next(
        v for v in visuals if v.resource_id == "mage_singularity_buff_cdreduction_aura"
    )
    assert cd_visual.chance == pytest.approx(1.0)

    class RecordedTimer:
        def __init__(self, interval, callback, args=()):
            self.interval = interval
            self.callback = callback
            self.args = args
            self.started = False
            self.cancelled = False

        def start(self):
            self.started = True

        def cancel(self):
            self.cancelled = True

        def fire(self):
            self.callback(*self.args)

    session = Session(("127.0.0.1", 47991), Mock())
    session.connected = True
    session.gameplay_character = SimpleNamespace(character_id=17, class_id=1, level=55)
    session.gameplay_remote_actor_id = 0x10011
    session.gameplay_chase_generation = 1
    session.gameplay_combat_state = state
    session.send_reliable_ordered = Mock()
    session.gameplay_player_skill_timing = PlayerSkillTimingState(
        {"skill09": 121.0, "skill02": 110.0},
    )
    session.gameplay_deadline_timer = lambda interval, cb, args=(): RecordedTimer(interval, cb, args)

    singularity_pos = (0.0, 2.0, 0.0)
    state.start_player_location_visuals(
        (cd_visual,),
        position=singularity_pos,
        yaw=0.0,
        server_tick=100,
        owner_actor_id=session.gameplay_remote_actor_id,
        cast_id=7001,
        source_skill_index=vortex_idx,
        now=100.0,
    )
    assert CharacterService._monster_world_has_background_work(state) is True

    # Standing outside (6m > 4.25m): no buff applied.
    _, apps_out = state.apply_player_location_auras(
        now=100.0, server_tick=100,
        player_positions={session.gameplay_remote_actor_id: (6.0, 2.0, 0.0)},
    )
    assert apps_out == ()
    assert session.gameplay_runtime_status_effects == {}

    # Entering inside (1m <= 4.25m): Synchronicity buff applied and dispatched.
    _, apps_in = state.apply_player_location_auras(
        now=100.0, server_tick=100,
        player_positions={session.gameplay_remote_actor_id: (1.0, 2.0, 0.0)},
    )
    assert len(apps_in) == 1
    assert not apps_in[0].remove
    assert apps_in[0].status_effects[0].resource_id == "mage_singularity_buff_cdreduction_aura_effect"

    CharacterService._dispatch_location_aura_applications(
        {session.gameplay_remote_actor_id: session}, apps_in,
    )
    instance_id, = session.gameplay_runtime_status_effects
    timer = session.gameplay_projectile_timers[("player-status-tick", instance_id)]
    assert timer.started
    assert timer.interval == pytest.approx(0.5)

    clock.now = 100.5
    timer.fire()
    assert session.gameplay_player_skill_timing.cooldowns["skill09"] == pytest.approx(
        100.5 + (121.0 - 100.5) * 0.95,
    )
    assert session.gameplay_player_skill_timing.cooldowns["skill02"] == pytest.approx(
        100.5 + (110.0 - 100.5) * 0.95,
    )

    # Stepping out removes the buff and cancels ticks.
    clock.now = 101.0
    _, apps_leave = state.apply_player_location_auras(
        now=101.0, server_tick=125,
        player_positions={session.gameplay_remote_actor_id: (6.0, 2.0, 0.0)},
    )
    assert len(apps_leave) == 1
    assert apps_leave[0].remove is True
    CharacterService._dispatch_location_aura_applications(
        {session.gameplay_remote_actor_id: session}, apps_leave,
    )
    assert session.gameplay_runtime_status_effects == {}
    assert ("player-status-tick", instance_id) not in session.gameplay_projectile_timers


def test_lightning_strike_accelerated_discharge_keeps_falling_impact_unscaled_by_attack_speed():
    state = _new_combat_state()
    ls_idx = skill_database_index("mage_lightningstrike_default")
    base = state._load_player_skill_geometry(ls_idx)
    t2 = _talent_modifier("mage_lightningstrike_talent2")
    t2_geo = state._modified_player_skill_geometry(base, (t2,))

    assert base.hit_frame == 35
    assert t2_geo.base_hit_frame == 35
    assert t2_geo.hit_frame == 23

    # Accelerated Discharge (-33% hit frame: 35 -> 23) shortens the bolt fall
    # to 23 frames, while attack speed scales only the 9-frame release phase.
    release, impact = shifted_skill_phases(t2_geo, attack_speed=2.0)
    assert release == 4
    assert impact == 23
    assert state.player_skill_impact_delay_seconds(
        ls_idx, attack_speed_multiplier=2.0, modifier_sources=(t2,),
    ) == pytest.approx((4 + 23) / 25.0)

    session = Session(("127.0.0.1", 41989), object())
    skill = ShiftedSkill(0, ls_idx, 0.0, 2000, 321, 0, (0.0, 0.0, -2.0))
    visual_tick, impact_phase = CharacterService._remote_skill_impact_tick(
        session, skill, t2_geo, (0.0, 0.0, 0.0), release, 2.0, None,
    )
    assert impact_phase == 23
    assert visual_tick == 2027

    actor = state.living_actor_ids[0]
    target_world = (0.0, 2.0, -4.0)
    state.monster_positions[actor] = target_world
    frame = state.encounter.coordinate_frame
    (pending,) = state.start_spatial_skill_hits(
        skill_index=ls_idx,
        cast_id=7001,
        server_tick=2000,
        player_position=frame.world_to_wire((0.0, 2.0, 0.0)),
        source_actor_id=LOCAL_PLAYER_ACTOR_ID,
        target_position=frame.world_to_wire(target_world),
        eligible_actor_ids=(actor,),
        modifier_effect_ids=(t2,),
        attack_speed_multiplier=2.0,
        player_damage_range=(100.0, 100.0),
        now=100.0,
    )
    assert pending.due_at == pytest.approx(100.0 + 27 / 25.0)


def test_lightning_strike_explosion_server_pipeline_scales_with_crit(monkeypatch):
    clock = SimpleNamespace(now=100.0)
    clock.perf_counter = lambda: clock.now
    monkeypatch.setattr(local_combat_state, "time", clock)
    monkeypatch.setattr(player_combat, "time", clock)
    monkeypatch.setattr(player_summons, "time", clock)
    monkeypatch.setattr(combat_resolution, "time", clock)
    monkeypatch.setattr(player_owned_resolution_dispatch, "time", clock)

    state = _new_combat_state()
    state._bullet_static_reach = lambda _offset: None
    ls_idx = skill_database_index("mage_lightningstrike_default")
    t2 = _talent_modifier("mage_lightningstrike_talent2")
    t3 = _talent_modifier("mage_lightningstrike_talent3")
    stats = SimpleNamespace(
        minimum_damage=100.0,
        maximum_damage=100.0,
        pvp_damage_range=(0.0, 0.0),
        critical_hit_chance=1.0,
        critical_damage_multiplier=3.25,
        attack_speed=2.0,
        skill_modifier_sources=(),
    )

    session = Session(("127.0.0.1", 41990), Mock())
    session.connected = True
    session.gameplay_mode = True
    session.gameplay_character = SimpleNamespace(character_id=21, class_id=1, level=55)
    session.gameplay_remote_actor_id = LOCAL_PLAYER_ACTOR_ID
    session.gameplay_combat_state = state
    session.gameplay_monster_encounter = state.encounter
    session.gameplay_skill_book_ids = {ls_idx}
    session.gameplay_combat_stats = stats
    session.gameplay_position = (0.0, 2.0, 0.0)
    session.gameplay_spawn_position = (0.0, 2.0, 0.0)
    session.gameplay_chase_generation = 0
    session.gameplay_player_skill_timing = PlayerSkillTimingState()

    class _FakeTimer:
        def __init__(self, interval, callback, args=(), kwargs=None):
            self.interval = interval
            self.callback = callback
            self.args = args
            self.kwargs = kwargs or {}
            self.started = False
            self.cancelled = False

        def start(self):
            self.started = True

        def cancel(self):
            self.cancelled = True

        def fire(self):
            self.callback(*self.args, **self.kwargs)

    session.gameplay_deadline_timer = (
        lambda interval, cb, args=(), kwargs=None: _FakeTimer(interval, cb, args, kwargs)
    )

    monkeypatch.setattr(
        player_combat, "calculate_player_combat_stats",
        lambda *_args, **_kwargs: stats,
    )
    monkeypatch.setattr(
        CharacterService, "_active_skill_modifier_sources",
        staticmethod(lambda _s: (t2, t3)),
    )
    monkeypatch.setattr(
        CharacterService, "_accept_player_skill_timing",
        staticmethod(lambda *_args, **_kwargs: True),
    )
    monkeypatch.setattr(
        CharacterService, "_consume_active_essence",
        staticmethod(lambda *_args, **_kwargs: None),
    )
    monkeypatch.setattr(
        CharacterService, "_start_monster_chase",
        staticmethod(lambda _s: None),
    )

    sent_resolutions = []
    sent_commands = []
    monkeypatch.setattr(
        CharacterService, "_send_combat_resolutions",
        staticmethod(lambda target_session, resolutions, **_kwargs: (
            sent_resolutions.extend(resolutions),
            sent_commands.extend(
                cmd
                for res in resolutions
                for cmd in CharacterService._combat_commands_for_resolution(res)
            ),
        )),
    )

    target_actor = state.living_actor_ids[0]
    target_world = (0.0, 2.0, -6.0)
    for other_actor in tuple(state.monster_positions):
        if other_actor != target_actor:
            state.monster_positions[other_actor] = (500.0, 2.0, 500.0)
    state.monster_positions[target_actor] = target_world
    session.gameplay_spawned_monster_actor_ids = {target_actor}
    session.gameplay_delivered_monster_positions = {target_actor: target_world}
    before_hp = state.monster_health[target_actor] = 5_000
    wire_skill = ShiftedSkill(SHIFTED_SKILL_COMMAND, ls_idx, 0.0, 2000, 8801, 1, target_world)
    monkeypatch.setattr(
        player_combat, "decode_shifted_skill",
        lambda _payload, _bit_length=None: wire_skill,
    )

    CharacterService._handle_spatial_skill(
        session, b"\x00" + SHIFTED_SKILL_COMMAND.to_bytes(2, "little"),
    )

    visual_timer = next(
        timer
        for key, timer in session.gameplay_projectile_timers.items()
        if key[:3] == ("player-location-start", LOCAL_PLAYER_ACTOR_ID, 8801)
    )
    assert visual_timer.started is True
    expected_release = round(9 / effective_attack_speed(2.0))
    assert visual_timer.interval == pytest.approx((expected_release + 23) / 25.0)

    clock.now = 100.0 + visual_timer.interval
    visual_timer.fire()

    # Explosion (delay_ticks=75 => 3.0s) must wait until cast_now + 1.08 + 3.0s.
    early, _ = state.apply_player_location_auras(now=clock.now + 2.9, server_tick=2100)
    assert early == ()
    assert state.monster_health[target_actor] == before_hp

    clock.now += 3.0
    due_res, _ = state.apply_player_location_auras(now=clock.now, server_tick=2102)
    assert len(due_res) == 1
    assert due_res[0].critical_hit is True
    assert due_res[0].damage == 325
    assert state.monster_health[target_actor] == before_hp - 325
    assert state.monster_has_status_group(target_actor, ("magecharged",), now=clock.now)

    CharacterService._dispatch_player_owned_resolutions(
        state, {LOCAL_PLAYER_ACTOR_ID: session}, due_res,
    )
    assert len(sent_resolutions) == 1
    hit_cmds = [cmd.value for cmd in sent_commands if type(cmd).__name__ == "HitServerCommand"]
    assert len(hit_cmds) == 1
    assert hit_cmds[0].damage == 325
    assert hit_cmds[0].damage_type == 3
    assert hit_cmds[0].field_49 is True


def test_lightning_dot_and_ammunition_damage_lightning_behavior():
    state = _new_combat_state()
    ls_idx = skill_database_index("mage_lightningstrike_default")
    base = state._load_player_skill_geometry(ls_idx)
    ammo_effect = next(
        e for e in base.victim_status_effects
        if e.resource_id == "ammunition_damage_lightning"
    )
    # In static.db4, Lightning Essence grants immediate Lightning bonus via $0,
    # while $1 (TickModifiers coefficient) is 0.0 on player skills (DirectDamage).
    assert ammo_effect.values[0] == pytest.approx(-0.625)
    assert ammo_effect.values[1] == pytest.approx(0.0)
    assert state.monster_status_damage_program(ammo_effect) is None

    # Any genuine Lightning DoT (TickModifiers CurrHealthPointsDmg:...,Lightning)
    # ticks periodically and emits DamageDoneLightning Hit packets.
    lightning_dot = _load_effect("e_ide_01_lightning_damage,C:1.0,D:5.0,TR:1.0")
    actor = state.living_actor_ids[0]
    state.monster_health[actor] = 2000
    state._record_monster_status_effects(
        actor, (lightning_dot,), now=10.0,
        source_actor_id=LOCAL_PLAYER_ACTOR_ID,
        player_damage_range=(100.0, 100.0),
        skill_index=ls_idx,
    )
    ticks = state.resolve_due_monster_status_damage(now=11.0, server_tick=500)
    assert len(ticks) == 1
    assert ticks[0].damage == 20
    assert ticks[0].hit_tags == (3,)
    assert combat_resolution._combat_text_type(
        ticks[0].hit_tags, periodic_damage=ticks[0].periodic_damage,
    ) == "DamageDoneLightning"
