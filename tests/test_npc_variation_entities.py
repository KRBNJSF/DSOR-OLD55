"""Variation-node NPCs need VariationInfo creation before NewNPC binds them."""

from __future__ import annotations

import os
from threading import RLock
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from dso_server.gameplay.local_map_state import (
    _active_client_map_database_path,
    load_local_map_initialization,
    load_local_npc_definitions,
    local_npc_actor_id,
    native_scene_npc_variation_entries,
)
from dso_server.gameplay.quest_content import QUEST_STATE_ACCEPTED, QuestProgress
from dso_server.paths import DEFAULT_STATIC_DB_PATH
from dso_server.protocol.gameplay_protocol import NEW_NPC_COMMAND, NPC_INFO_COMMAND
from dso_server.protocol.player_init_protocol import (
    EVENT_UPDATE_COMMAND,
    VARIATION_INFO_COMMAND,
    InventoryInfo,
    build_local_player_init_commands,
    decode_server_command_batch,
    encode_server_command_batch,
)
from dso_server.services.character_server import CharacterServer
from dso_server.services.map_events import MapEventService


def _dummy_player():
    return SimpleNamespace(
        actor_id=1,
        appearance=(1, 0, 0, 0, 0, 0, 0),
        field_fc=0,
        fields_110=(0,) * 8,
        player_state_scalars=(0,) * 18,
        fields_170=(0,) * 7,
        field_190=0,
        fields_198=(),
        field_1a8=0,
    )


class NpcVariationEntityTests(unittest.TestCase):
    def setUp(self) -> None:
        super().setUp()
        # tests/conftest.py sets DSO_COMMAND_IDS=builtin; clear it here so
        # _active_client_map_database_path resolves the R225_13 client .mvr files.
        env_patcher = patch.dict(os.environ, {"DSO_COMMAND_IDS": ""})
        env_patcher.start()
        self.addCleanup(env_patcher.stop)
        _active_client_map_database_path.cache_clear()
        self.addCleanup(_active_client_map_database_path.cache_clear)

    def test_eternal_grove_variation_npcs_emit_variation_info_before_new_npc(self):
        definitions = load_local_npc_definitions(
            DEFAULT_STATIC_DB_PATH,
            "a0406_dun",
            include_inactive_event_sets=True,
        )
        by_template = {d.template_id: d for d in definitions}
        self.assertEqual(
            set(by_template),
            {"a0406_quest_shaman", "a0406_quest_ranger_01", "a0406_quest_ranger_02"},
        )
        for definition in definitions:
            self.assertEqual(definition.parent_node_index, 205)

        map_commands, exit_info = load_local_map_initialization(
            DEFAULT_STATIC_DB_PATH,
            "a0406_dun",
            selected_map_difficulty=0,
            include_inactive_event_sets=True,
        )
        commands = build_local_player_init_commands(
            _dummy_player(),
            InventoryInfo(),
            map_commands,
            exit_info=exit_info,
            actor_id=1,
        )
        ids = [command.command_id for command in commands]
        variation_idx = ids.index(VARIATION_INFO_COMMAND)
        event_idx = ids.index(EVENT_UPDATE_COMMAND)
        first_npc_idx = ids.index(NEW_NPC_COMMAND)
        self.assertLess(variation_idx, event_idx)
        self.assertLess(variation_idx, first_npc_idx)

        variation_cmd = commands[variation_idx]
        self.assertEqual(
            {entry.instance_guid for entry in variation_cmd.value.entries},
            {d.instance_guid for d in definitions},
        )
        self.assertTrue(
            all(entry.event_set_row == -1 for entry in variation_cmd.value.entries)
        )
        packet, bits = encode_server_command_batch(
            (variation_cmd,), include_terminator=True,
        )
        self.assertEqual(decode_server_command_batch(packet, bits), (variation_cmd,))

        service = CharacterServer(SimpleNamespace())
        service.static_database_path = DEFAULT_STATIC_DB_PATH
        session = SimpleNamespace(
            gameplay_map="a0406_dun",
            gameplay_character_level=27,
            gameplay_quest_log={
                "a0406-AnotherWorldView-03-n": QuestProgress(
                    "a0406-AnotherWorldView-03-n",
                    state=QUEST_STATE_ACCEPTED,
                )
            },
        )
        decorated_map_commands = service._quest_decorate_map_commands(
            session, map_commands,
        )
        decorated_commands = build_local_player_init_commands(
            _dummy_player(),
            InventoryInfo(),
            decorated_map_commands,
            exit_info=exit_info,
            actor_id=1,
        )
        donnan = by_template["a0406_quest_ranger_01"]
        donnan_actor_id = local_npc_actor_id(donnan)
        donnan_info = next(
            cmd.value
            for cmd in decorated_commands
            if cmd.command_id == NPC_INFO_COMMAND
            and cmd.value.actor_id == donnan_actor_id
        )
        self.assertIn(
            "a0406-AnotherWorldView-03-n",
            {interaction.source for interaction in donnan_info.interactions},
        )

    def test_other_variation_node_quest_npcs_are_materialized_before_new_npc(self):
        for map_id, expected_templates in (
            ("a0403_culttower02", {"a0403_talking_bookstand"}),
            ("a0407_boss", {"a0406_quest_goddess_hunt"}),
            ("f4102_dun", {"f4102_quest_engine_driver", "f4102_quest_crystal_grower"}),
            ("c2303_dun", {"c2303_quest_youngest", "c2303_smith"}),
        ):
            with self.subTest(map_id=map_id):
                definitions = load_local_npc_definitions(
                    DEFAULT_STATIC_DB_PATH,
                    map_id,
                    include_inactive_event_sets=True,
                )
                expected_guids = {
                    d.instance_guid
                    for d in definitions
                    if d.template_id in expected_templates
                }
                self.assertEqual(len(expected_guids), len(expected_templates))
                map_commands, exit_info = load_local_map_initialization(
                    DEFAULT_STATIC_DB_PATH,
                    map_id,
                    selected_map_difficulty=0,
                    include_inactive_event_sets=True,
                )
                commands = build_local_player_init_commands(
                    _dummy_player(),
                    InventoryInfo(),
                    map_commands,
                    exit_info=exit_info,
                    actor_id=1,
                )
                created_guids = {
                    entry.instance_guid
                    for cmd in commands
                    if cmd.command_id == VARIATION_INFO_COMMAND
                    for entry in cmd.value.entries
                }
                self.assertTrue(expected_guids <= created_guids)

    def test_event_bound_difficulty_variation_npc_selects_tier_and_precedes_new_npc(self):
        definitions = load_local_npc_definitions(
            DEFAULT_STATIC_DB_PATH,
            "pw015_khalys_boss_01",
            include_inactive_event_sets=True,
        )
        tier2 = next(
            d for d in definitions if d.template_id == "pw015_materi_trader_diff_02"
        )
        entries = native_scene_npc_variation_entries(
            definitions,
            map_db_path=(
                _active_client_map_database_path("pw015_khalys_boss_01")
                or DEFAULT_STATIC_DB_PATH.parent.parent
                / "maps"
                / "pw015_khalys_boss_01.db4"
            ),
            selected_map_difficulty=2,
        )
        map_commands, exit_info = load_local_map_initialization(
            DEFAULT_STATIC_DB_PATH,
            "pw015_khalys_boss_01",
            selected_map_difficulty=2,
            include_inactive_event_sets=True,
        )
        commands = build_local_player_init_commands(
            _dummy_player(),
            InventoryInfo(),
            map_commands,
            exit_info=exit_info,
            actor_id=1,
        )
        ids = [c.command_id for c in commands]
        event_idx = ids.index(EVENT_UPDATE_COMMAND)
        var_idx = max(
            i for i, cid in enumerate(ids) if cid == VARIATION_INFO_COMMAND
        )
        first_npc_idx = ids.index(NEW_NPC_COMMAND)
        self.assertLess(event_idx, var_idx)
        self.assertLess(var_idx, first_npc_idx)
        trader_entries = [
            entry
            for entry in commands[var_idx].value.entries
            if entry.event_set_row == 2961
        ]
        self.assertEqual(len(trader_entries), 1)
        self.assertEqual(trader_entries[0].instance_guid, tier2.instance_guid)
        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0].instance_guid, tier2.instance_guid)

    def test_spawn_event_npcs_sends_variation_info_before_new_npc(self):
        definitions = load_local_npc_definitions(
            DEFAULT_STATIC_DB_PATH,
            "pw015_khalys_boss_01",
            include_inactive_event_sets=True,
        )
        tier3 = next(
            d for d in definitions if d.template_id == "pw015_materi_trader_diff_03"
        )
        sent: list[tuple[str, bytes, int]] = []
        viewer = SimpleNamespace(
            flow_lock=RLock(),
            gameplay_map="pw015_khalys_boss_01",
            gameplay_map_difficulty=3,
            gameplay_announced_npc_actor_ids=set(),
            send_reliable_ordered=lambda data, **kw: sent.append(
                (kw.get("label", ""), data, len(data) * 8)
            ),
        )
        runtime = SimpleNamespace(
            map_id="pw015_khalys_boss_01",
            scaling_difficulty=3,
        )
        service = MapEventService()
        service.static_database_path = DEFAULT_STATIC_DB_PATH
        with patch.object(
            CharacterServer,
            "_send_world_loot_state_batch",
            side_effect=lambda sess, pkt, bits, label="": sent.append((label, pkt, bits)),
        ), patch.object(
            CharacterServer,
            "_quest_decorate_npc_info",
            side_effect=lambda srv, sess, info, tpl: info,
        ):
            service._spawn_event_npcs(runtime, (viewer,), (2961,))

        labels = [label for label, _, _ in sent]
        self.assertEqual(
            labels,
            ["map-event-npc-variation-info", "map-event-npc-actor-vicinity", "map-event-new-npc"],
        )
        var_cmds = decode_server_command_batch(sent[0][1], sent[0][2])
        self.assertEqual(len(var_cmds), 1)
        self.assertEqual(var_cmds[0].command_id, VARIATION_INFO_COMMAND)
        self.assertEqual(len(var_cmds[0].value.entries), 1)
        self.assertEqual(var_cmds[0].value.entries[0].instance_guid, tier3.instance_guid)

    def test_quest_spawn_revealed_npcs_sends_variation_info_before_new_npc(self):
        definitions = load_local_npc_definitions(
            DEFAULT_STATIC_DB_PATH,
            "pw015_khalys_boss_01",
            include_inactive_event_sets=True,
        )
        tier2 = next(
            d for d in definitions if d.template_id == "pw015_materi_trader_diff_02"
        )
        sent: list[tuple[str, bytes, int]] = []
        session = SimpleNamespace(
            flow_lock=RLock(),
            gameplay_map="pw015_khalys_boss_01",
            gameplay_map_difficulty=2,
            gameplay_announced_npc_actor_ids=set(),
            send_reliable_ordered=lambda data, **kw: sent.append(
                (kw.get("label", ""), data, len(data) * 8)
            ),
        )
        service = CharacterServer(SimpleNamespace())
        service.static_database_path = DEFAULT_STATIC_DB_PATH
        with patch.object(
            CharacterServer,
            "_active_npc_definitions",
            return_value=(tier2,),
        ), patch.object(
            CharacterServer,
            "_quest_decorate_npc_info",
            side_effect=lambda srv, sess, info, tpl: info,
        ), patch.object(
            CharacterServer,
            "_send_world_loot_state_batch",
            side_effect=lambda sess, pkt, bits, label="": sent.append((label, pkt, bits)),
        ):
            service._quest_spawn_revealed_npcs(session)

        labels = [label for label, _, _ in sent]
        self.assertEqual(
            labels,
            ["quest-revealed-npc-variation-info", "quest-revealed-npc-actor-vicinity", "quest-revealed-npc"],
        )
        var_cmds = decode_server_command_batch(sent[0][1], sent[0][2])
        self.assertEqual(len(var_cmds), 1)
        self.assertEqual(var_cmds[0].command_id, VARIATION_INFO_COMMAND)
        self.assertEqual(len(var_cmds[0].value.entries), 1)
        self.assertEqual(
            var_cmds[0].value.entries[0].instance_guid, tier2.instance_guid,
        )


if __name__ == "__main__":
    unittest.main()
