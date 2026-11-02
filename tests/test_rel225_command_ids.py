import json
from pathlib import Path
from dso_server.protocol import command_ids

TABLE = Path(__file__).resolve().parents[1] / 'docs' / 'command_ids_rel225_13.json'

def test_legacy_table_ids_are_distinct():
    table = json.loads(TABLE.read_text())
    ids = [record['id'] for record in table.values()]
    assert len(ids) == 317
    assert len(ids) == len(set(ids))
    assert all(0 < value < 65535 for value in ids)


def test_legacy_select_talent_has_no_modern_rank_word(monkeypatch):
    import pytest
    from dso_server.protocol.character_selection import BitWriter
    from dso_server.protocol.talent_protocol import (
        SELECT_TALENT_COMMAND, SelectTalent, decode_select_talent, encode_select_talent,
    )
    monkeypatch.setenv('DSO_COMMAND_IDS', str(TABLE))
    writer = BitWriter()
    writer.write_uint8(0x8b)
    writer.write_bytes(SELECT_TALENT_COMMAND.to_bytes(2, 'little'))
    writer.write_string('mage_fireball_talent1')
    packet, bits = writer.finish()
    assert decode_select_talent(packet, bits) == SelectTalent('mage_fireball_talent1', 1)
    assert encode_select_talent(SelectTalent('mage_fireball_talent1', 1)) == (packet, bits)
    with pytest.raises(ValueError, match='exactly one rank'):
        encode_select_talent(SelectTalent('mage_fireball_talent1', 2))
    with pytest.raises(ValueError, match='trailing'):
        decode_select_talent(packet + b'\x01\x00\x00\x00', bits + 32)

def test_legacy_table_resolves_changed_commands(monkeypatch):
    monkeypatch.setenv('DSO_COMMAND_IDS', str(TABLE))
    assert command_ids.command_id('MoveCommand', 95) == 94
    assert command_ids.command_id('TargetSkillCommand', 71) == 70
    assert command_ids.command_id('Commands::HitCommand', 107) == 106
    assert command_ids.command_id('Commands::MasterServerInfoCommand', 1) == 1

def test_legacy_missing_feature_cannot_reuse_modern_opcode(monkeypatch):
    monkeypatch.setenv('DSO_COMMAND_IDS', str(TABLE))
    previous = dict(command_ids._unresolved)
    try:
        assert command_ids.command_id('Commands::GetSeasonPassAwardCommand', 350) == 65535
    finally:
        command_ids._unresolved.clear()
        command_ids._unresolved.update(previous)


def test_legacy_timed_challenges_leave_actor_context_unconsumed(monkeypatch):
    from dso_server.protocol.character_selection import BitWriter, BitReader
    from dso_server.protocol.player_init_protocol import (
        TimedChallengesInfo, _write_timed_challenges_info_body,
        _read_timed_challenges_info_body,
    )
    monkeypatch.setenv('DSO_COMMAND_IDS', str(TABLE))
    writer = BitWriter()
    _write_timed_challenges_info_body(writer, TimedChallengesInfo(0, (), (), (), ()))
    writer.write_uint32_le(12345)
    payload, bits = writer.finish()
    assert bits == 64 + 3 * 32 + 32
    reader = BitReader(payload, bits)
    result = _read_timed_challenges_info_body(reader)
    assert result.comeback_daily is None
    assert reader.read_uint32_le() == 12345


def test_quickbar_accepts_18_slots():
    from dso_server.protocol.player_init_protocol import (
        QuickSlotInfo, QuickSlotsInfo, _write_quick_slots_info_body, _read_quick_slots_info_body
    )
    from dso_server.protocol.character_selection import BitWriter, BitReader
    from dso_server.services.player_persistence import PlayerPersistenceService

    bar_18 = tuple(QuickSlotInfo(0xFFFFFFFF, None) for _ in range(18))
    info_18 = QuickSlotsInfo((bar_18,))

    writer = BitWriter()
    _write_quick_slots_info_body(writer, info_18)
    payload, bits = writer.finish()
    reader = BitReader(payload, bits)
    decoded = _read_quick_slots_info_body(reader)
    assert len(decoded.quickbars[0]) == 18

    merged = PlayerPersistenceService._merge_quick_slots(info_18, None)
    assert len(merged.quickbars[0]) == 18


def test_rel225_shop_loading():
    from protocol.shop_protocol import load_shop_offers
    db_path = Path(__file__).resolve().parents[1] / 'data' / 'db' / 'static.db4'
    if not db_path.exists():
        return
    for shop_id in ('alchemist_hub_duria', 'smith_hub_all', 'jewelry_hub_all'):
        cmd = load_shop_offers(db_path, shop_id, player_level=55, class_id=1)
        assert cmd.shop_id == shop_id
        assert isinstance(cmd.offers, tuple)


def test_rel225_booking_packet(monkeypatch):
    monkeypatch.setenv('DSO_COMMAND_IDS', str(TABLE))
    from protocol.reward_protocol import OCP_BOOKING_NOTIFICATION_KIND
    assert OCP_BOOKING_NOTIFICATION_KIND == 13
