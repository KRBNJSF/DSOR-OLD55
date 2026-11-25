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
    import struct
    from dataclasses import replace
    from protocol.shop_protocol import (
        OFFER_CATEGORY_IDS, OfferCommand, OfferStringFloat, ShopOffer,
        decode_offer_command, encode_offer_command, load_shop_offers,
    )
    from protocol.character_selection import BitReader
    db_path = Path(__file__).resolve().parents[1] / 'data' / 'db' / 'static.db4'
    if not db_path.exists():
        return
    f32 = lambda x: struct.unpack('<f', struct.pack('<f', x))[0]
    for shop_id in ('alchemist_hub_duria', 'smith_hub_all', 'jewelry_hub_all', 'global_rc_trader'):
        cmd = load_shop_offers(db_path, shop_id, player_level=2, class_id=0)
        assert cmd.shop_id == shop_id
        assert isinstance(cmd.offers, tuple)
        packet, bits = encode_offer_command(cmd, actor_id=0)
        decoded, actor_id = decode_offer_command(packet, bits)
        assert actor_id == 0
        expected_offers = tuple(
            replace(
                o,
                discount_events=tuple(OfferStringFloat(e.resource_id, f32(e.value)) for e in o.discount_events),
                privilege_discounts=tuple(OfferStringFloat(e.resource_id, f32(e.value)) for e in o.privilege_discounts),
                conversion_stories=tuple(OfferStringFloat(e.resource_id, f32(e.value)) for e in o.conversion_stories),
                veteran_discounts=(),
                timed_offer=False,
                unlocked_socket_count=0,
                item_level_override=0,
                enchantment_roll_quality_override=-1,
                base_enchantment_tier_override=-1,
            )
            for o in cmd.offers
        )
        assert decoded == replace(cmd, offers=expected_offers)
        # Verify exact R225 wire bounds against dro_client64.exe decoders:
        # rarity <= 5 (0x1408a6de4), category <= 48 (0x1409069f4),
        # conversion_stories as (str, float) before string arrays,
        # privilege_discounts last as (uint32 <= 2, float).
        for offer in cmd.offers:
            assert offer.rarity <= 5
            assert offer.category <= 48
            for priv in offer.privilege_discounts:
                assert priv.resource_id in ('NoPrivilege', 'Premium', 'Deluxe')

    assert OFFER_CATEGORY_IDS['Misc'] == 45
    assert OFFER_CATEGORY_IDS['Key'] == 45
    assert OFFER_CATEGORY_IDS['QA'] == 46

    sample = ShopOffer(
        resource_id='misc_bag_extension_01',
        price_rc=2400, price_vc=0, price_gc=0, price_ec=0, price_uc=0, price_arena=0, price_ic=0,
        amount=1, difficulty=0, timed_offer_amount=0, min_player_level=1, max_player_level=100,
        is_recommended=False, dynamic_price=False, is_new=False, auto_identify=False,
        once_per_character=False, scale_to_player_level=False, hide_not_suitable=False,
        event_timed=False, directly_buy_offer=False,
        rarity=0, category=45, icon_brush='', icon_configuration='',
        item_id='misc_bag_extension_01',
        discount_events=(OfferStringFloat('sale_day_24', 0.2),),
        privilege_discounts=(OfferStringFloat('Premium', 0.15), OfferStringFloat('Deluxe', 0.5)),
        disabled_events=('ev_disabled',),
        completed_quest_requirements=('q_done',),
        conversion_stories=(OfferStringFloat('BagExtensionOff25', 0.25),),
    )
    pkt, bits = encode_offer_command(OfferCommand('global_rc_trader', False, False, (sample,), (), (45,)))
    reader = BitReader(pkt, bits)
    assert reader.read_uint8() == 0x84
    assert int.from_bytes(reader.read_bytes(2), 'little') == 0x0059
    assert reader.read_string() == 'global_rc_trader'
    assert (reader.read_bool(), reader.read_bool()) == (False, False)
    assert reader.read_uint32_le() == 1 and reader.read_bool() is True
    assert reader.read_string() == 'misc_bag_extension_01'
    for _ in range(12):
        reader.read_uint32_le()
    for _ in range(7):
        reader.read_bool()
    assert reader.read_uint8() == 0
    assert int.from_bytes(reader.read_bytes(2), 'little') == 45
    assert reader.read_string() == '' and reader.read_string() == 'misc_bag_extension_01'
    # discount_events (+0x158)
    assert reader.read_uint32_le() == 1 and reader.read_string() == 'sale_day_24'
    assert abs(reader.read_float() - 0.2) < 1e-6
    # conversion_stories (+0x180)
    assert reader.read_uint32_le() == 1 and reader.read_string() == 'BagExtensionOff25'
    assert abs(reader.read_float() - 0.25) < 1e-6
    # disabled_events (+0xf8) & completed_quest_requirements (+0x118)
    assert reader.read_uint32_le() == 1 and reader.read_string() == 'ev_disabled'
    assert reader.read_uint32_le() == 1 and reader.read_string() == 'q_done'
    # privilege_discounts (+0x1a8): uint32 MembershipType (0..2) + float
    assert reader.read_uint32_le() == 2
    assert reader.read_uint32_le() == 1 and abs(reader.read_float() - 0.15) < 1e-6
    assert reader.read_uint32_le() == 2 and abs(reader.read_float() - 0.5) < 1e-6


def test_rel225_booking_packet(monkeypatch):
    monkeypatch.setenv('DSO_COMMAND_IDS', str(TABLE))
    from protocol.reward_protocol import OCP_BOOKING_NOTIFICATION_KIND
    assert OCP_BOOKING_NOTIFICATION_KIND == 16


def test_rel225_remote_player_wire_layout(monkeypatch):
    monkeypatch.setenv('DSO_COMMAND_IDS', str(TABLE))
    from protocol.character_selection import BitReader
    from protocol.social_protocol import (
        NEW_REMOTE_PLAYER_COMMAND,
        REMOTE_PLAYER_INFO_COMMAND,
        RemoteEquipmentVisual,
        RemotePlayer,
        encode_new_remote_player,
        encode_remote_player_info,
    )

    remote = RemotePlayer(
        actor_id=132035,
        name='test',
        guild_name='GuildName',
        class_id=1,
        gender=0,
        hair_style=2,
        beard_style=0,
        body_style=1,
        body_stature=0,
        template_row=1,
        position=(127.0, 9.0, 101.0),
        heading=0.5,
        character_id=200000003,
        account_id=777778,
        level=55,
        admin_privileges=False,
        admin_name_color=False,
        equipment=(RemoteEquipmentVisual(slot=0, skins=('skin_a',), color=(1.0, 0.5, 0.25, 1.0)),),
        emblem_id='emblem_unused_r225',
        permanent_statuses=('status_1',),
        animation_set='male',
        additional_sequences=('seq_a',),
        title_type=1,
        achievement_title='ach_hero',
        pvp_rank_title='pvptitle00',
        honor_points=120,
    )

    pkt, bits = encode_new_remote_player(remote)
    reader = BitReader(pkt, bits)
    assert reader.read_uint8() == 0x85
    assert int.from_bytes(reader.read_bytes(2), 'little') == NEW_REMOTE_PLAYER_COMMAND == 33
    assert tuple(reader.read_bool() for _ in range(5)) == (True, False, False, False, True)
    assert reader.read_uint32_le() == 0  # +0x28 MembershipType <= 2
    assert reader.read_bool() is True    # +0x2c SetVisible
    pos = tuple(reader.read_float() for _ in range(3))
    assert all(abs(a - b) < 1e-5 for a, b in zip(pos, (127.0, 9.0, 101.0)))
    assert abs(reader.read_float() - 0.5) < 1e-5
    assert reader.read_string() == 'test'
    assert reader.read_string() == 'GuildName'
    assert tuple(reader.read_uint8() for _ in range(6)) == (1, 0, 2, 0, 1, 0)
    assert reader.read_uint32_le() == 1
    assert reader.read_uint32_le() == 1
    assert reader.read_uint8() == 0
    assert reader.read_uint32_le() == 1 and reader.read_string() == 'skin_a'
    assert reader.read_bool() is True
    for _ in range(4):
        reader.read_float()
    assert reader.read_uint32_le() == 1 and reader.read_string() == 'status_1'
    # R225 +0x120..+0x12c: four uint32 scalars (no uint64 char/acc ids)
    assert (
        reader.read_uint32_le(),
        reader.read_uint32_le(),
        reader.read_uint32_le(),
        reader.read_uint32_le(),
    ) == (55, 0, 55, 55)
    assert reader.read_uint8() == 4
    assert reader.read_uint32_le() == remote.faction_id
    assert reader.read_uint32_le() == remote.actor_id
    assert reader.read_uint8() == 0
    assert (reader.read_bool(), reader.read_bool()) == (False, False)
    assert reader.read_uint32_le() == 0
    assert reader.read_uint32_le() == 55
    assert reader.read_uint32_le() == 0xFFFFFFFF
    assert reader.read_uint32_le() == 120
    # R225 +0x154..+0x158: title_type + single StringAtom achievement_title
    assert reader.read_uint8() == 1
    assert reader.read_string() == 'ach_hero'
    assert reader.read_uint32_le() == remote.actor_id
    assert reader.read_uint8() == 0xFF
    assert reader.remaining == 0

    info_pkt, info_bits = encode_remote_player_info(remote)
    ireader = BitReader(info_pkt, info_bits)
    assert ireader.read_uint8() == 0x85
    assert int.from_bytes(ireader.read_bytes(2), 'little') == REMOTE_PLAYER_INFO_COMMAND == 34
    assert ireader.read_string() == 'GuildName'
    assert ireader.read_uint32_le() == 1 and ireader.read_uint8() == 0
    assert ireader.read_uint32_le() == 1 and ireader.read_string() == 'skin_a'
    assert ireader.read_bool() is True
    for _ in range(4):
        ireader.read_float()
    assert ireader.read_string() == 'male'
    assert ireader.read_uint32_le() == 1 and ireader.read_string() == 'seq_a'
    assert ireader.read_uint32_le() == 0
    assert ireader.read_uint32_le() == 55
    assert ireader.read_uint8() == 4
    assert ireader.read_uint32_le() == remote.faction_id
    assert ireader.read_uint32_le() == remote.actor_id
    assert ireader.read_uint8() == 0
    assert (ireader.read_bool(), ireader.read_bool()) == (False, False)
    assert ireader.read_uint32_le() == 55
    assert ireader.read_uint32_le() == 0xFFFFFFFF
    # R225 +0x10c..+0x110: title_type + single StringAtom achievement_title
    assert ireader.read_uint8() == 1
    assert ireader.read_string() == 'ach_hero'
    assert ireader.read_uint32_le() == remote.actor_id
    assert ireader.read_uint8() == 0xFF
    assert ireader.remaining == 0
