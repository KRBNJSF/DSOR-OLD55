"""Exercise real R225 content through allocation, effects and point checks."""
import sqlite3
import unittest
from unittest.mock import Mock

from dso_server.protocol.command_ids import is_release225
from dso_server.protocol.talent_protocol import SelectTalent, encode_select_talent
from dso_server.runtime.transport import Session
from dso_server.tests.fixtures.characters import character_profile, character_server


@unittest.skipUnless(is_release225(), 'requires R225 wire profile')
class LegacyTalentServiceTests(unittest.TestCase):
    def test_native_single_rank_request_installs_effect_and_rejects_duplicate(self):
        server = character_server(self, (character_profile(level=10),))
        if server.talent_database is None:
            self.skipTest('static database not installed')
        with sqlite3.connect(server.static_database_path) as db:
            fields = {r[1] for r in db.execute('PRAGMA table_info(_Template_SkillTalent)')}
        if 'MaxLevel' in fields:
            self.skipTest('requires actual legacy static content')
        s = Session(('127.0.0.1', 51013), Mock())
        s.connected = s.gameplay_mode = True
        s.gameplay_map = 'a0200_kingscity'
        s.gameplay_character = server.character_selection.active_character
        s.send_reliable_ordered_split = Mock()
        s.send_reliable_ordered = Mock()
        self.addCleanup(lambda: [timer.cancel() for timer in tuple(s.gameplay_projectile_timers.values())])
        server._send_local_player_initialization(s)
        talent_id = 'mage_magicmissile_talent1'
        request, _ = encode_select_talent(SelectTalent(talent_id, 1))
        server._handle_select_talent(s, request)
        selected = s.gameplay_talent_categories[0].selected_skills
        self.assertEqual(next(e.field_00 for e in selected if e.resource_id == talent_id), 1)
        effects = s.gameplay_talent_effect_instance_ids[talent_id]
        self.assertTrue(effects)
        self.assertTrue(all(i in s.gameplay_persistent_status_effects for i in effects))
        server._handle_select_talent(s, request)
        self.assertEqual(s.gameplay_talent_categories[0].selected_skills, selected)
        self.assertEqual(s.gameplay_talent_effect_instance_ids[talent_id], effects)
        # The legacy DB grants nine starting wisdom points at level zero.
        # Three ranks cost nine; the fourth needs earned wisdom.
        wisdom_id = 'trait_wisdom_all_damage'
        wisdom_request, _ = encode_select_talent(SelectTalent(wisdom_id, 1))
        for _ in range(3):
            server._handle_select_talent(s, wisdom_request)
        before = s.gameplay_talent_categories[1].selected_skills
        server._handle_select_talent(s, wisdom_request)
        self.assertEqual(s.gameplay_talent_categories[1].selected_skills, before)
        wisdom_xp = server.talent_database.maximum_progress_xp(1)
        points = list(s.gameplay_talent_category_points)
        points[1] = wisdom_xp
        s.gameplay_talent_category_points = tuple(points)
        server._handle_select_talent(s, wisdom_request)
        self.assertEqual(next(e.field_00 for e in s.gameplay_talent_categories[1].selected_skills if e.resource_id == wisdom_id), 4)
        self.assertTrue(s.gameplay_talent_effect_instance_ids['1:' + wisdom_id])
