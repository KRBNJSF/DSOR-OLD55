"""Ranger casts use live skill identities and exercise damage and target state."""
import pytest

from dso_server.protocol.combat_protocol import BulletSkill
from dso_server.gameplay.combat_entities import CombatEntity, plan_entity_skill
from dso_server.tests.test_ranger_projectile_hits import combat, skill_id


@pytest.mark.parametrize("resource", [
    "stab", "markshot", "whirlwind", "mightyshot", "explosiveshot",
    "birdofprey", "multishot", "mightystab", "thorntrail",
])
def test_damaging_ranger_skills_commit_health_damage(combat, resource):
    actor = combat.encounter.actor_ids[0]
    combat.monster_positions[actor] = (0.0, 2.0, -1.0)
    combat.monster_last_published_positions[actor] = (0.0, 2.0, -1.0)
    combat.monster_health[actor] = 10000
    index = skill_id(resource)
    frame = combat.encounter.coordinate_frame
    common = dict(source_actor_id=1, now=100.0,
                  eligible_actor_ids=(actor,), player_damage_range=(100.0, 100.0))
    geometry = combat._load_player_skill_geometry(index)
    if geometry.skill_type in {"Ranged", "RangedTarget"}:
        pending = combat.start_bullet_skill_hits(
            BulletSkill(0, index, 0.0, 2000, 321, (0.0, 0.0, -1.0, 0.0), 0),
            frame.world_to_wire((0.0, 2.0, 0.0)), **common)
    else:
        pending = combat.start_spatial_skill_hits(
            skill_index=index, cast_id=321, server_tick=2000,
            player_position=frame.world_to_wire((0.0, 2.0, 0.0)),
            explicit_target_actor_ids=(actor,) if geometry.targeting_type == "Actor" else (),
            **common)
    assert pending
    assert pending[0].damage_modifier == pytest.approx(geometry.damage_modifier)
    hit = combat.resolve_runtime_player_hit(1, 321, 0, now=pending[0].due_at)
    assert hit is not None and hit.damage > 0
    assert combat.monster_health[actor] == 10000 - hit.damage


@pytest.mark.parametrize("resource", ("jump", "adrenalin", "trap", "packofwolves", "stunshot"))
def test_utility_skills_keep_their_authored_non_damage_role(combat, resource):
    geometry = combat._load_player_skill_geometry(skill_id(resource))
    if resource == "trap":
        assert combat.player_trap_definition(skill_id(resource)) is not None
    elif resource == "packofwolves":
        assert combat.player_summon_definition(skill_id(resource)) is not None
    elif resource == "jump":
        assert geometry.skill_type == "Jump"
        assert geometry.damage_modifier == 0

    elif resource == "stunshot":
        effects = {e.resource_id for e in geometry.victim_status_effects if e.chance > 0}
        assert "Stun" in effects
        assert geometry.hit_range == pytest.approx(2.75)
    else:
        effects = combat.player_skill_user_effects(skill_id(resource), cast_id=321, trigger="skillstart")
        assert effects
        assert geometry.damage_modifier == 0

def test_stunshot_hits_ground_target_and_applies_stun(combat):
    actor, outside = combat.encounter.actor_ids[:2]
    combat.monster_positions[actor] = (2.0, 2.0, -6.0)
    combat.monster_positions[outside] = (4.0, 2.0, -6.0)
    frame = combat.encounter.coordinate_frame
    pending = combat.start_spatial_skill_hits(
        skill_index=skill_id("stunshot"), cast_id=123, server_tick=200,
        player_position=frame.world_to_wire((0.0, 2.0, 0.0)),
        target_position=frame.world_to_wire((0.0, 2.0, -6.0)),
        source_actor_id=1, now=100.0, eligible_actor_ids=(actor, outside),
        player_damage_range=(100.0, 100.0))
    assert [p.target_actor_id for p in pending] == [actor]
    hit = combat.resolve_runtime_player_hit(1, 123, 0, now=pending[0].due_at)
    assert hit is not None and hit.damage == 0
    assert "Stun" in {e.resource_id for e in hit.victim_status_effects}


def test_hunting_trap_detonation_deals_damage_and_applies_its_effects(combat):
    index = skill_id("trap")
    trap = combat.player_trap_definition(index)
    actor = combat.encounter.actor_ids[0]
    combat.monster_positions[actor] = (0.0, 2.0, 0.0)
    combat.monster_health[actor] = 10000
    pending = combat.start_spatial_skill_hits(
        skill_index=index, cast_id=123, server_tick=200,
        player_position=combat.encounter.coordinate_frame.world_to_wire((0.0, 2.0, 0.0)),
        source_actor_id=1, now=100.0, eligible_actor_ids=(actor,),
        player_damage_range=(100.0, 100.0), area_radius_override=trap.trip_radius,
        impact_delay_override=0.0, additional_victim_effects=trap.victim_status_effects)
    assert pending
    hit = combat.resolve_runtime_player_hit(1, 123, 0, now=100.0)
    assert hit is not None and hit.damage > 0 and hit.victim_status_effects


def test_deadly_blow_cooldown_reset_requires_a_kill(combat):
    index = skill_id("mightystab")
    assert not combat.player_skill_user_effects(index, cast_id=123, trigger="kill", killed=False)
    effects = combat.player_skill_user_effects(index, cast_id=123, trigger="kill", killed=True)
    assert "groupskill_ranger_mightystab_victim_kill_aura" in {e.resource_id for e in effects}


@pytest.mark.parametrize("resource", ("mightystab",))
@pytest.mark.parametrize("explicit", (False, True))
def test_deadly_blow_hits_at_normal_ranger_melee_reach(combat, resource, explicit):
    actor = combat.encounter.actor_ids[0]
    index = skill_id(resource)
    geometry = combat._load_player_skill_geometry(index)
    assert geometry.attack_range == pytest.approx(3.2)
    assert geometry.hit_range == pytest.approx(3.2)

    # The live skill's server reach override extends the authored 1.75 m reach.
    position = (0.0, 2.0, -3.5)
    combat.monster_positions[actor] = position
    combat.monster_last_published_positions[actor] = position
    combat.monster_health[actor] = 10000
    pending = combat.start_spatial_skill_hits(
        skill_index=index, cast_id=124, server_tick=200,
        player_position=combat.encounter.coordinate_frame.world_to_wire(
            (0.0, 2.0, 0.0)),
        source_actor_id=1, explicit_target_actor_ids=(actor,) if explicit else (), now=100.0,
        eligible_actor_ids=(actor,), player_damage_range=(100.0, 100.0),
    )
    assert pending
    hit = combat.resolve_runtime_player_hit(1, 124, 0, now=pending[0].due_at)
    assert hit is not None and hit.damage > 0
    assert combat.monster_health[actor] == 10000 - hit.damage


def test_deadly_blow_does_not_hit_across_a_separate_floor(combat):
    geometry = combat._load_player_skill_geometry(skill_id("mightystab"))
    plan = plan_entity_skill(
        geometry,
        (CombatEntity(100, (0.0, 11.0, 1.0), 0.3, target_radius=0.525),),
        origin=(0.0, 0.0, 0.0), direction=(0.0, 0.0, 1.0, 0.0),
        projectile=False, explicit_targets=(100,), caster_radius=0.525,
    )
    assert not plan.impacts


def test_deadly_blow_does_not_hit_distant_or_behind_targets(combat):
    geometry = combat._load_player_skill_geometry(skill_id("mightystab"))
    # Far target (5.5m away), target behind (-1.0 in Z when facing +Z), target at wide angle (60 deg)
    distant = CombatEntity(101, (0.0, 0.0, 5.5), 0.3, target_radius=0.525)
    behind = CombatEntity(102, (0.0, 0.0, -1.5), 0.3, target_radius=0.525)
    wide_angle = CombatEntity(103, (3.0, 0.0, 1.0), 0.3, target_radius=0.525)
    in_front = CombatEntity(104, (0.0, 0.0, 2.5), 0.3, target_radius=0.525)
    plan = plan_entity_skill(
        geometry,
        (distant, behind, wide_angle, in_front),
        origin=(0.0, 0.0, 0.0), direction=(0.0, 0.0, 1.0, 0.0),
        projectile=False, explicit_targets=(), caster_radius=0.525,
    )
    hit_ids = {impact.target.actor_id for impact in plan.impacts}
    assert hit_ids == {104}


def test_whirlwind_hits_close_monsters_and_rejects_distant_monsters(combat):
    geometry = combat._load_player_skill_geometry(skill_id("whirlwind"))
    assert geometry.hit_range == pytest.approx(2.5)
    close_monster = CombatEntity(201, (1.5, 0.0, 0.0), 0.3, target_radius=0.525)
    distant_monster = CombatEntity(202, (6.0, 0.0, 0.0), 0.3, target_radius=0.525)
    plan = plan_entity_skill(
        geometry,
        (close_monster, distant_monster),
        origin=(0.0, 0.0, 0.0), direction=(0.0, 0.0, 1.0, 0.0),
        projectile=False, explicit_targets=(), caster_radius=0.525,
    )
    hit_ids = {impact.target.actor_id for impact in plan.impacts}
    assert hit_ids == {201}


def test_explosiveshot_point_explosion_does_not_hit_distant_monsters(combat):
    geometry = combat._load_player_skill_geometry(skill_id("explosiveshot"))
    assert geometry.hit_range == pytest.approx(3.5)
    point = (0.0, 0.0, 10.0)
    in_explosion = CombatEntity(301, (0.0, 0.0, 12.0), 0.3, target_radius=0.525)  # 2m from point
    distant_monster = CombatEntity(302, (0.0, 0.0, 18.0), 0.3, target_radius=0.525)  # 8m from point
    plan = plan_entity_skill(
        geometry,
        (in_explosion, distant_monster),
        origin=(0.0, 0.0, 0.0), direction=(0.0, 0.0, 1.0, 0.0),
        projectile=True, point=point, explicit_targets=(), caster_radius=0.525,
    )
    hit_ids = {impact.target.actor_id for impact in plan.impacts}
    assert hit_ids == {301}
