"""Tests verifying that terrain height and elevation differences do not prevent valid skill hits."""

from dataclasses import replace
import unittest

from dso_server.gameplay.combat_entities import (
    CombatEntity,
    CLIENT_AREA_HEIGHT_TOLERANCE,
    plan_entity_skill,
)
from dso_server.tests import test_local_combat_state as monster_fixtures


class ElevationCombatTests(unittest.TestCase):
    def setUp(self):
        self.fixture = monster_fixtures.LocalCombatStateTests()
        self.fixture.setUp()
        self.state = self.fixture.state

    def test_area_skill_hits_monster_on_slope_or_height_difference(self):
        """A monster standing on an elevated ramp or stairs (e.g. 2m higher on Y)
        must receive damage if it is within horizontal skill radius."""
        geometry = self.state._load_player_skill_geometry(0)
        self.assertIsNotNone(geometry)
        # Configure an area skill with radius 3.5m
        area_geometry = replace(
            geometry,
            targeting_type="Radius",
            skill_type="Area",
            hit_range=3.5,
            impact_radius=3.5,
            attack_range=3.5,
        )

        actor_id = list(self.state.monsters.keys())[0]
        # Player is at (0, 0, 0)
        # Monster is at (3.0, 2.0, 0.0) -> horizontal distance is 3.0m (<= 3.5m),
        # but 3D distance is sqrt(3^2 + 2^2) = 3.605m (> 3.5m)
        elevated_position = (3.0, 2.0, 0.0)
        entities = (
            CombatEntity(
                actor_id=actor_id,
                position=elevated_position,
                collision_radius=0.3,
                target_radius=0.5,
            ),
        )

        plan = plan_entity_skill(
            area_geometry,
            entities,
            origin=(0.0, 0.0, 0.0),
            direction=(1.0, 0.0, 0.0, 0.0),
            projectile=False,
        )
        self.assertEqual(len(plan.impacts), 1)
        self.assertEqual(plan.impacts[0].target.actor_id, actor_id)

        # Update monster position in combat state to the elevated position
        self.state.monster_positions[actor_id] = elevated_position
        self.state.monsters[actor_id] = replace(
            self.state.monsters[actor_id],
            position=elevated_position,
        )
        self.state.monster_health[actor_id] = 1000

        pending = self.state.start_spatial_skill_hits(
            skill_index=0,
            cast_id=12345,
            server_tick=100,
            player_position=(0.0, 0.0, 0.0),
            source_actor_id=1,
            player_damage_range=(100.0, 100.0),
            hit_plan=plan,
            area_radius_override=3.5,
        )
        self.assertEqual(len(pending), 1)

        # Resolve the impact
        resolution = self.state.resolve_runtime_player_hit(
            source_actor_id=1,
            cast_id=12345,
            impact_index=pending[0].impact_index,
            now=pending[0].due_at + 0.1,
        )
        self.assertIsNotNone(
            resolution,
            "Impact on elevated monster was rejected by server-side distance check!"
        )
        self.assertGreater(resolution.damage, 0)
        self.assertEqual(resolution.target_actor_id, actor_id)

    def test_melee_target_hits_monster_on_stairs(self):
        """A melee target skill must connect when the monster is 1.5m higher
        on stairs but within horizontal attack range."""
        geometry = self.state._load_player_skill_geometry(0)
        melee_geometry = replace(
            geometry,
            targeting_type="Actor",
            skill_type="MeleeTarget",
            attack_range=2.0,
            hit_range=2.0,
        )

        actor_id = list(self.state.monsters.keys())[0]
        # Horizontal dist 1.8m (within 2.0m + shape), Y diff 1.5m
        # 3D distance would be sqrt(1.8^2 + 1.5^2) = 2.34m
        elevated_pos = (1.8, 1.5, 0.0)
        entities = (
            CombatEntity(
                actor_id=actor_id,
                position=elevated_pos,
                collision_radius=0.3,
                target_radius=0.5,
            ),
        )

        plan = plan_entity_skill(
            melee_geometry,
            entities,
            origin=(0.0, 0.0, 0.0),
            direction=(1.0, 0.0, 0.0, 0.0),
            projectile=False,
            explicit_targets=(actor_id,),
            caster_radius=0.5,
        )
        self.assertEqual(
            len(plan.impacts), 1,
            "Melee target skill failed to plan hit against elevated monster!"
        )

    def test_excessive_height_difference_is_rejected(self):
        """Monsters genuinely on another vertical tier (e.g. 15m above)
        must still be rejected."""
        geometry = self.state._load_player_skill_geometry(0)
        area_geometry = replace(
            geometry,
            targeting_type="Radius",
            skill_type="Area",
            hit_range=3.5,
            impact_radius=3.5,
            attack_range=3.5,
        )
        actor_id = list(self.state.monsters.keys())[0]
        # 15m higher (exceeds CLIENT_AREA_HEIGHT_TOLERANCE = 10.0m)
        too_high_pos = (1.0, 15.0, 0.0)
        entities = (
            CombatEntity(
                actor_id=actor_id,
                position=too_high_pos,
                collision_radius=0.5,
                target_radius=0.5,
            ),
        )
        plan = plan_entity_skill(
            area_geometry,
            entities,
            origin=(0.0, 0.0, 0.0),
            direction=(1.0, 0.0, 0.0, 0.0),
            projectile=False,
        )
        self.assertEqual(len(plan.impacts), 0)
