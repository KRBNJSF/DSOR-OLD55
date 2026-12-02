"""Kingshill sewer and silver-mine exits follow the scheduled world event.

Live report: the gates stood open while the Kingshill Sewers event was
stopped. The server's durable-exit recovery treated an all-maps admin grant
as proof that every destination had been discovered, which restored the
authored local flags. Those gates must only appear while the event runs.
"""

from unittest.mock import Mock, patch
import unittest

from dso_server.gameplay.local_map_state import (
    effective_event_set_declarations,
    event_set_required_flags,
    load_local_map_exits,
)
from dso_server.gameplay.quest_content import (
    QuestProgress, QUEST_STATE_CLOSED,
)
from dso_server.paths import DEFAULT_STATIC_DB_PATH
from dso_server.runtime.transport import Session
from dso_server.tests.fixtures.characters import character_profile, character_server

KINGSCITY = "a0200_kingscity"
EVENT_FLAG = "event_kingshill_sewers_01"
CHALLENGE_QUEST = "e-ks-01-UnlockChallengeDungeon-01-ne"
BASE_SEWER_DESTINATIONS = {
    "e_khs_01_dun_01",
    "e_ks_01_sewers_01_diff_00",
    "e_ks_01_cave_01_diff_00",
    "e_ks_01_crypt_01_diff_00",
    "e_ks_01_boss_01_diff_00",
}
CHALLENGE_DESTINATION = "e_ks_01_cave_02_diff_00"


class KingshillSewerGateTests(unittest.TestCase):
    def setUp(self):
        self.server = character_server(self, [character_profile(
            map_id=KINGSCITY, level=60)])
        self.server.sock = Mock()

    def enter(self, map_id=KINGSCITY):
        s = Session(("127.0.0.1", 51003), self.server.sock)
        s.connected = s.gameplay_mode = True
        s.gameplay_map = map_id
        s.gameplay_character = self.server.character_selection.active_character
        s.send_reliable_ordered_split = Mock()
        s.send_reliable_ordered = Mock()
        self.server._send_local_player_initialization(s)
        return s

    def _reveal(self, s, active_events=frozenset()):
        catalog = self.server._event_catalog()
        with patch.object(
            type(catalog), "active_event_flags",
            return_value=frozenset(active_events),
        ), patch.object(
            type(catalog), "active_template_ids",
            return_value=frozenset(active_events),
        ):
            return self.server._quest_reveal_flags(s, KINGSCITY)

    def _active_destinations(self, reveal, active_events=frozenset()):
        exits = load_local_map_exits(
            DEFAULT_STATIC_DB_PATH, KINGSCITY,
            active_event_flags=(
                frozenset(reveal) | frozenset(active_events)
            ),
        )
        return {
            exit_definition.destination_map_id
            for exit_definition in exits
            if exit_definition.active and exit_definition.destination_map_id
        }

    def test_admin_all_maps_does_not_reveal_sewer_gates_out_of_season(self):
        s = self.enter()
        self.server._unlock_all_maps(s)

        exit_flags = {
            flag.casefold()
            for flag in self.server._quest_exit_reveal_flags(s, KINGSCITY)
        }
        for flag in (
            "kingshill_sewers_01",
            EVENT_FLAG,
            "e_ks_challenge_dungeon_entry_unlock",
        ):
            self.assertNotIn(flag, exit_flags)

        reveal = self._reveal(s)
        reveal_flags = {flag.casefold() for flag in reveal}
        for flag in (
            "kingshill_sewers_01",
            EVENT_FLAG,
            "e_ks_challenge_dungeon_entry_unlock",
        ):
            self.assertNotIn(flag, reveal_flags)

        destinations = self._active_destinations(reveal)
        self.assertFalse(BASE_SEWER_DESTINATIONS & destinations)
        self.assertNotIn(CHALLENGE_DESTINATION, destinations)

    def test_sewer_gates_appear_when_the_event_runs(self):
        s = self.enter()
        active = frozenset({EVENT_FLAG})
        reveal = self._reveal(s, active)
        destinations = self._active_destinations(reveal, active)

        self.assertLessEqual(BASE_SEWER_DESTINATIONS, destinations)
        # The challenge cave is a separate phase and needs its quest.
        self.assertNotIn(CHALLENGE_DESTINATION, destinations)

    def test_challenge_gate_requires_the_solved_unlock_quest(self):
        s = self.enter()
        s.gameplay_quest_log[CHALLENGE_QUEST] = QuestProgress(
            CHALLENGE_QUEST,
            state=QUEST_STATE_CLOSED,
            completed_at="2026-01-01 00:00:00",
        )
        active = frozenset({EVENT_FLAG})
        reveal = self._reveal(s, active)
        destinations = self._active_destinations(reveal, active)

        self.assertIn(CHALLENGE_DESTINATION, destinations)

    def test_silver_mine_portal_requires_its_positive_event_flag(self):
        # Retail authors this row as a negative gate, which makes the Silver
        # Mine portal visible before its event has started.
        declarations = effective_event_set_declarations(
            "e_time_01_main_hub", 1310,
            "e_time_01_main_portal_silver=False;",
        )
        self.assertEqual(
            event_set_required_flags(declarations),
            frozenset({"e_time_01_main_portal_silver"}),
        )
