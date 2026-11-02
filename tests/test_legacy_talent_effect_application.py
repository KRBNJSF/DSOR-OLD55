"""Talent requests must change live authority and target the actual actor."""
import sqlite3
import unittest
from unittest.mock import Mock, patch

from dso_server.gameplay.local_combat_state import LocalCombatState
from dso_server.gameplay.local_monster_state import load_local_monster_encounter
from dso_server.gameplay.player_combat_stats import calculate_player_combat_stats
from dso_server.protocol.command_ids import is_release225
from dso_server.protocol.gameplay_protocol import STATUS_EFFECT_COMMAND
from dso_server.protocol.player_init_protocol import decode_server_command_batch
from dso_server.protocol.talent_protocol import (
    SelectTalent, ResetTalentPreselection, encode_select_talent,
    encode_reset_talent_preselection, SelectTalentPreselection,
    encode_select_talent_preselection,
)
from dso_server.runtime.transport import Session
from dso_server.services.character_server import CharacterServer
from dso_server.tests.fixtures.characters import character_profile, character_server


@unittest.skipUnless(is_release225(), 'requires R225 profile and content')
class LegacyTalentEffectApplicationTests(unittest.TestCase):
    def test_second_character_new_generation_receives_skill_and_wisdom_effects(self):
        server = character_server(self, (character_profile(character_id=200_000_002, level=55),))
        if server.talent_database is None:
            self.skipTest('static database not installed')
        s = Session(('127.0.0.1', 51014), Mock())
        s.connected = s.gameplay_mode = True
        s.gameplay_map = 'a0200_kingscity'
        s.gameplay_character = server.character_selection.active_character
        # Same actor index as character two, a fresh generation after a map
        # transfer/relog. The captured default 0x103c1 must never be used.
        actor_id = 0x203c2
        s.gameplay_remote_actor_id = actor_id
        s.send_reliable_ordered = Mock()
        s.send_reliable_ordered_split = Mock()
        self.addCleanup(lambda: [timer.cancel() for timer in tuple(s.gameplay_projectile_timers.values())])
        server._send_local_player_initialization(s)
        encounter = load_local_monster_encounter(server.static_database_path, 'a0001_start_tutorial_dun', include_spawn_areas=False)
        combat = LocalCombatState(encounter, player_actor_id=actor_id, player_health=1000)
        s.gameplay_combat_state = combat

        def stats():
            return calculate_player_combat_stats(
                server.static_database_path, class_name='mage', level=55,
                inventory=s.gameplay_inventory, cache_owner=s,
                modifier_sources=server._active_skill_modifier_sources(s),
            )

        def select(resource):
            with patch.object(CharacterServer, '_send_world_loot_state_batch') as publish:
                server._handle_select_talent(s, encode_select_talent(SelectTalent(resource, 1))[0])
            args = publish.call_args.args
            commands = decode_server_command_batch(args[1], args[2])
            statuses = [c for c in commands if c.command_id == STATUS_EFFECT_COMMAND]
            self.assertTrue(statuses)
            for command in statuses:
                self.assertEqual(command.actor_id, actor_id)
                for effect in command.value.entries:
                    if effect.has_details:
                        self.assertEqual(effect.field_20, actor_id)
                        self.assertEqual(effect.field_1c, 55)

        with sqlite3.connect(server.static_database_path) as db:
            skill_id = db.execute("SELECT rowid-1 FROM _Template_Skill WHERE Id='mage_magicmissile_default'").fetchone()[0]
        base = combat._load_player_skill_geometry(skill_id)
        select('mage_magicmissile_talent1')
        select('mage_magicmissile_talent2')
        # Rebuilding an active preset must preserve the same actor and level.
        with patch.object(CharacterServer, '_send_world_loot_state_batch') as publish:
            server._handle_select_talent_preselection(s, encode_select_talent_preselection(SelectTalentPreselection(0, 0))[0])
        args = publish.call_args.args
        statuses = [c for c in decode_server_command_batch(args[1], args[2]) if c.command_id == STATUS_EFFECT_COMMAND]
        self.assertTrue(statuses)
        self.assertTrue(all(c.actor_id == actor_id for c in statuses))
        self.assertTrue(all(e.field_1c == 55 for c in statuses for e in c.value.entries if e.has_details))
        modified = combat._modified_player_skill_geometry(base, server._active_skill_modifier_sources(s))
        self.assertAlmostEqual(modified.resource_gain_fraction, base.resource_gain_fraction + 0.05)
        self.assertGreater(len(modified.user_status_effects), len(base.user_status_effects))
        self.assertAlmostEqual(modified.damage_modifier, base.damage_modifier * 1.45)

        original = stats()  # populates the owner cache before wisdom changes
        select('trait_wisdom_all_damage')
        self.assertGreater(stats().minimum_damage, original.minimum_damage)
        select('trait_wisdom_all_hp')
        health_stats = stats()
        self.assertGreater(health_stats.maximum_health, original.maximum_health)
        self.assertEqual(combat.player_health[actor_id][1], health_stats.maximum_health)
        select('trait_wisdom_mage_resource')
        self.assertGreater(stats().maximum_resource, original.maximum_resource)
        self.assertEqual(combat.player_resource[actor_id][1], stats().maximum_resource)

        # Reset must remove bonuses from both calculations and live pools.
        server._handle_reset_talent_preselection(s, encode_reset_talent_preselection(ResetTalentPreselection(1, 0))[0])
        restored = stats()
        self.assertAlmostEqual(restored.minimum_damage, original.minimum_damage)
        self.assertEqual(restored.maximum_health, original.maximum_health)
        self.assertEqual(restored.maximum_resource, original.maximum_resource)
        self.assertEqual(combat.player_health[actor_id][1], original.maximum_health)
        self.assertEqual(combat.player_resource[actor_id][1], original.maximum_resource)
