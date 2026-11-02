"""Independent wire boundaries for the native 139/44/122 client warnings."""
from dataclasses import replace
from pathlib import Path
import struct

import pytest

from dso_server.protocol import gameplay_protocol as wire
from dso_server.protocol.player_init_protocol import (
    QuestLogEntry, QuestLogInfo, ServerCommand, QUEST_LOG_INFO_COMMAND,
    encode_server_command_batch, decode_server_command_batch,
)


@pytest.fixture(autouse=True)
def legacy_profile(monkeypatch):
    monkeypatch.setenv('DSO_COMMAND_IDS', str(Path(__file__).resolve().parents[1] / 'docs/command_ids_rel225_13.json'))


def text(value):
    data = value.encode()
    return struct.pack('<H', len(data)) + data


def test_quest_log_ends_at_last_u32_before_actor_and_following_npc():
    quest = QuestLogEntry('q1', 7, 2, 3, (4, 5), 6, '2026-10-30 13:52:57')
    npc = wire.NPCInfo('merchant', (), (), (), (), True, 0, 196627)
    packet, bits = encode_server_command_batch((
        ServerCommand(QUEST_LOG_INFO_COMMAND, QuestLogInfo((quest, quest)), 0x203c2),
        ServerCommand(wire.NPC_INFO_COMMAND, npc, npc.actor_id),
    ), include_terminator=True)
    # R225 nested reader 0x14095d640 has no tracking-id string after field_28.
    record = text('q1') + struct.pack('<IBHIIII', 7, 2, 3, 2, 4, 5, 6)
    expected = b'\x85' + QUEST_LOG_INFO_COMMAND.to_bytes(2, 'little') + struct.pack('<I', 2) + record * 2 + struct.pack('<I', 0x203c2) + b'\xff'
    assert packet.startswith(expected)
    decoded = decode_server_command_batch(packet, bits)
    assert decoded[0].actor_id == 0x203c2
    assert decoded[0].value == QuestLogInfo((replace(quest, tracking_id=''),) * 2)
    assert decoded[1].value == npc


@pytest.mark.parametrize('batch', [False, True])
def test_actor_stats_always_carries_actor_after_two_legacy_floats(batch):
    value = wire.ActorStatsUpdate(12345, 72.5)
    packet, bits = (wire.encode_actor_stats_update_batch if batch else wire.encode_actor_stats_update)(value, actor_id=0x203c2)
    expected = bytes([0x85 if batch else 0x84]) + wire.ACTOR_STATS_UPDATE_COMMAND.to_bytes(2, 'little') + struct.pack('<ffI', 12345.0, 72.5, 0x203c2)
    if batch:
        expected += b'\xff'
        assert wire.decode_actor_stats_update_batch(packet, bits) == (value, 0x203c2)
    assert packet == expected
    assert bits == len(expected) * 8


def test_monster_update_is_three_u32_then_actor():
    value = wire.MonsterUpdate(200, 300, 4, 0, 0)
    packet, bits = wire.encode_monster_update(value, actor_id=196627)
    expected = b'\x84' + wire.MONSTER_UPDATE_COMMAND.to_bytes(2, 'little') + struct.pack('<IIII', 200, 300, 4, 196627)
    assert packet == expected and bits == len(expected) * 8
    assert wire.decode_monster_update(packet) == (value, 196627)
    vicinity = wire.MonsterVicinityBatch((wire.MonsterUpdateServerCommand(value, 196627),), wire.ActorsEnterVicinity((196627,)))
    assert wire.decode_monster_vicinity_batch(*wire.encode_monster_vicinity_batch(vicinity)) == vicinity


@pytest.mark.parametrize('profile,body_format', [('command_ids_rel225_13.json', '<ffI'), ('command_ids_rel261_1024.json', '<QfI')])
def test_vicinity_stats_has_exactly_one_actor_context(monkeypatch, profile, body_format):
    monkeypatch.setenv('DSO_COMMAND_IDS', str(Path(__file__).resolve().parents[1] / 'docs' / profile))
    value = wire.ActorsEnterVicinityBatch(wire.ActorsEnterVicinity((0x203c2,)), 0, (
        wire.ActorStatsServerCommand(wire.ActorStatsUpdate(12345, 72.5), 0x203c2),
        wire.ActorStatsServerCommand(wire.ActorStatsUpdate(54321, 37.5), 0x203c2),
    ))
    packet, bits = wire.encode_actors_enter_vicinity_batch(value)
    expected_tail = wire.ACTOR_STATS_UPDATE_COMMAND.to_bytes(2, 'little') + struct.pack(body_format, 54321, 37.5, 0x203c2) + b'\xff'
    assert packet.endswith(expected_tail)
    assert wire.decode_actors_enter_vicinity_batch(packet, bits) == value
