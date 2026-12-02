"""Kingshill's Time Travel entrance follows the scheduled event."""

from unittest.mock import Mock, patch
import unittest

from dso_server.gameplay.local_map_state import load_local_map_exits
from dso_server.paths import DEFAULT_STATIC_DB_PATH
from dso_server.runtime.transport import Session
from dso_server.tests.fixtures.characters import character_profile, character_server


MAP_ID = "a0200_kingscity"
DESTINATION = "e_time_01_main_present_dun"
EXIT_FLAG = "e_time_01_main_start_exit_present"


class TimeTravelPortalGateTests(unittest.TestCase):
    def test_kingshill_present_dungeon_gate_tracks_event_schedule(self):
        server = character_server(self, [character_profile(map_id=MAP_ID, level=55)])
        server.sock = Mock()
        session = Session(("127.0.0.1", 51004), server.sock)
        session.gameplay_map = MAP_ID
        catalog = server._event_catalog()

        for active_ids, should_open in (
            (frozenset(), False),
            (frozenset({"timetravel_01"}), True),
        ):
            with patch.object(type(catalog), "active_template_ids", return_value=active_ids):
                flags = server._quest_filter_character_portal_flags(
                    session, {EXIT_FLAG}, map_id=MAP_ID,
                )
                exits = load_local_map_exits(
                    DEFAULT_STATIC_DB_PATH, MAP_ID, active_event_flags=flags,
                )
                destinations = {
                    exit_definition.destination_map_id
                    for exit_definition in exits
                    if exit_definition.active
                }
                self.assertIs(EXIT_FLAG in flags, should_open)
                self.assertIs(DESTINATION in destinations, should_open)
                self.assertIs(catalog.map_available(DESTINATION), should_open)
