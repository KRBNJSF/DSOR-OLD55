"""Real R225 CMS data -> durable booking -> native wire -> acknowledgement."""
import json
from dataclasses import replace

import pytest

from dso_server.protocol.command_ids import is_release225
from dso_server.protocol.character_selection import BitWriter
from dso_server.protocol.inventory_codec import ItemInfo, INVENTORY_INFO_COMMAND
from dso_server.protocol.player_init_protocol import MESSAGE_COMMAND
from dso_server.protocol.reward_protocol import (
    NOTIFICATION_COMMAND, OCP_BOOKING_COMMAND, LOCAL_OCP_OFFERS, LOCAL_OCP_METHODS,
)
from dso_server.tests.test_admin_cms import cms, login, request
from dso_server.tests.test_admin_live import online, commands

pytestmark = pytest.mark.skipif(not is_release225(), reason='requires R225 profile and installed data')


def post_booking(cms, resource, amount=1, *, kind='item', request_id='legacy-booking-request01', options=None):
    return cms.service.post('/api/bookings', dict(character_id=42, kind=kind,
        resource=resource, amount=amount, request_id=request_id, reason='R225 support grant', options=options), cms.admin, '')


def acknowledgement(entry):
    writer = BitWriter()
    writer.write_uint8(0x8b)
    writer.write_bytes(NOTIFICATION_COMMAND.to_bytes(2, 'little'))
    for value in (2, 1, entry.kind):
        writer.write_uint8(value)
    writer.write_bytes(len(entry.instance_guid).to_bytes(2, 'little'))
    writer.write_bytes(entry.instance_guid)
    for value in entry.values:
        writer.write_uint32_le(value)
    writer.write_string(entry.payload)
    writer.write_string(entry.timestamp)
    return writer.finish()[0]


def test_cms_http_catalog_and_currency_validation_use_legacy_content(cms):
    cookie, csrf = login(cms)
    code, document, _ = request(cms, 'GET', '/api/currencies', cookie=cookie)
    assert code == 200
    assert {'andermant', 'gold', 'glyph_of_power', 'materi_fragment'} <= set(document['currencies'])
    assert 'season_coin' not in document['currencies']
    assert 'victory_medals' not in document['currencies']
    code, document, _ = request(cms, 'GET', '/api/status', cookie=cookie)
    assert code == 200 and document['client_build'] == 'rel225_13'
    code, document, _ = request(cms, 'GET', '/api/items/mage_basic_helmet_02', cookie=cookie)
    assert code == 200 and document['equipment']
    assert document['socket_limits'][55] == 4
    code, document, _ = request(cms, 'POST', '/api/bookings', dict(
        character_id=42, kind='currency', resource='season_coin', amount=1,
        reason='R225 validation', request_id='unavailable-currency01'), cookie, csrf)
    assert code == 400 and 'unavailable' in document['error']
    assert not cms.service.repository.pending(42)
    previous = cms.store.get(42).currency.gold
    code, document, _ = request(cms, 'POST', '/api/bookings', dict(
        character_id=42, kind='currency', resource='gold', amount=17,
        reason='R225 HTTP grant', request_id='legacy-http-booking01'), cookie, csrf)
    assert code == 200 and document['status'] == 'pending'
    cms.service.delivery.deliver(42)
    assert cms.store.get(42).currency.gold == previous + 17


def test_account_currency_editor_limits_wallets_to_release225_content(cms):
    cookie, csrf = login(cms)
    status, document, _ = request(
        cms, 'GET', f'/api/accounts/{cms.player.account_id}', cookie=cookie)
    assert status == 200
    character = next(c for c in document['characters']
                     if c['character_id'] == 42)
    assert character['currencies']['andermant'] == 100
    assert character['additional_currencies']['materi_fragment'] == 15931
    assert 'season_coin' not in character['additional_currencies']

    path = f'/api/accounts/{cms.player.account_id}/currencies'
    status, document, _ = request(cms, 'POST', path, dict(
        character_id=42,
        changes={'andermant': 125, 'gold': '18446744073709551615',
                 'additional_currencies': {'season_coin': '1'}},
        reason='R225 wallet edit'), cookie, csrf)
    assert status == 400 and 'unavailable' in document['error']
    assert cms.store.get(42).currency.andermant == 100

    status, document, _ = request(cms, 'POST', path, dict(
        character_id=42,
        changes={'andermant': 125, 'gold': '18446744073709551615',
                 'additional_currencies': {'materi_fragment': '42'}},
        reason='R225 wallet edit'), cookie, csrf)
    assert status == 200
    saved = cms.store.get(42)
    assert saved.currency.andermant == 125
    assert saved.currency.gold == 2**64 - 1
    assert saved.game_currencies['materi_fragment_01'] == 42
    assert 'season_coin' not in saved.game_currencies


def test_r225_rejects_later_unregistered_request_opcodes():
    from dso_server.protocol.reward_protocol import (
        SHUFFLE_TIER_SPENDER_DEALS_COMMAND, ACTIVITY_SIGNIN_PROTOCOL_COMMAND,
    )
    assert SHUFFLE_TIER_SPENDER_DEALS_COMMAND == ACTIVITY_SIGNIN_PROTOCOL_COMMAND == 0xffff
    from dso_server.protocol.reward_protocol import decode_tier_spender_shuffle, decode_activity_signin_request
    for decoder in (decode_tier_spender_shuffle, decode_activity_signin_request):
        with pytest.raises(ValueError, match='unavailable'):
            decoder(b'\x8b\xff\xff' + bytes(4))


def test_batch_notice_ids_cannot_collide_with_another_bookings_first_notice():
    from dso_server.services.admin_live import booking_notification_guid
    assert booking_notification_guid(1, 1) != booking_notification_guid(65)
    assert len(booking_notification_guid(2**63 - 1, 49)) == 16


def test_live_item_and_same_stack_batch_target_actual_actor_and_ack_once(cms, online):
    server, s = online
    s.gameplay_remote_actor_id = 0x203c2
    s.gameplay_inventory.items.append(ItemInfo(item_id=123, template_id='mage_basic_helmet_02', item_level=1))
    s.gameplay_inventory.equipment_slots = {123: (0,)}
    first = post_booking(cms, 'potion_health_restore_rarity_01', 2)
    assert first['status'] == 'delivered', first
    inventory_updates = [c for c in commands(s) if c.command_id == INVENTORY_INFO_COMMAND]
    assert all(c.actor_id == 0x203c2 for c in inventory_updates)
    assert all(not c.value.equipment_slots for c in inventory_updates)
    assert s.gameplay_inventory.equipment_slots == {123: (0,)}
    entries = [dict(kind='item', resource='potion_health_restore_rarity_01', amount=n) for n in (3, 4)]
    entries.append(dict(kind='currency', resource='andermant', amount=25))
    row = cms.service.post('/api/bookings/batch', dict(character_id=42, items=entries,
        request_id='legacy-batch-request01', reason='R225 batch grant'), cms.admin, '')
    assert row['status'] == 'delivered', row
    batch = commands(s)
    potion = next(i for i in s.gameplay_inventory.items if i.template_id == entries[0]['resource'])
    assert potion.amount == 9
    messages = [c for c in batch if c.command_id == MESSAGE_COMMAND]
    assert [c.value.arguments[1].uint32_value for c in messages] == [3, 4]
    assert all(c.value.arguments[2].uint32_value == potion.item_id for c in messages)
    assert all(c.actor_id == 0x203c2 for c in batch if c.command_id != NOTIFICATION_COMMAND)
    notices = batch[-1].value.entries
    assert len(notices) == 3 and all(n.kind == 16 for n in notices)
    balance = s.gameplay_currency_state.andermant
    for notice in notices:
        server._handle_notification_action(s, acknowledgement(notice))
        server._handle_notification_action(s, acknowledgement(notice))
    assert s.gameplay_currency_state.andermant == balance
    assert cms.store.get(42).admin_booking_ids == (first['id'], row['id'])
    forged = replace(notices[1], instance_guid=bytes(16))
    with pytest.raises(ValueError):
        server._handle_notification_action(s, acknowledgement(forged))


def test_offline_equipment_booking_uses_r225_template_options_and_receipt(cms):
    row = post_booking(cms, 'mage_basic_helmet_02', options=dict(item_level=55,
        rarity=1, socket_count=2, enchantment_tier=0, roll_quality=100))
    assert row['status'] == 'pending'
    cms.service.delivery.deliver(42)
    result = cms.store.get(42)
    item = result.inventory.items[-1]
    assert (item.template_id, item.item_level, item.socket_count) == ('mage_basic_helmet_02', 55, 2)
    assert item.enchantments
    cms.service.delivery.deliver(42)
    assert len(cms.store.get(42).inventory.items) == 1
    assert cms.store.get(42).admin_booking_ids == (row['id'],)


def test_ocp_booking_and_native_confirmation_do_not_crash_or_credit_twice(cms, online):
    server, s = online
    s.gameplay_remote_actor_id = 0x203c2
    s.gameplay_persist_callback = lambda session, reason, flush: server._persist_gameplay_session(session, reason=reason, flush=flush)
    writer = BitWriter()
    writer.write_uint8(0x8b)
    writer.write_bytes(OCP_BOOKING_COMMAND.to_bytes(2, 'little'))
    writer.write_string(LOCAL_OCP_OFFERS[0].product_key)
    writer.write_string(LOCAL_OCP_METHODS[0].name)
    before = s.gameplay_currency_state.andermant
    server._handle_ocp_booking(s, writer.finish()[0])
    notice = commands(s)[0].value.entries[0]
    assert notice.kind == 16
    assert cms.store.get(42).timed_offer_purchases
    server._handle_notification_action(s, acknowledgement(notice))
    after = s.gameplay_currency_state.andermant
    assert after > before
    assert commands(s)[0].actor_id == 0x203c2
    server._handle_notification_action(s, acknowledgement(notice))
    assert s.gameplay_currency_state.andermant == after
    assert cms.store.get(42).currency.andermant == after


def test_reward_payload_publishes_only_final_stack_and_uint64_gold(online):
    from dso_server.protocol.reward_protocol import RewardDefinition
    server, s = online
    s.gameplay_remote_actor_id = 0x203c2
    s.gameplay_currency_state = replace(s.gameplay_currency_state, amount=2**32 + 100)
    server._deliver_rewards(s, (
        RewardDefinition('one', 'potion_health_restore_rarity_01', 2),
        RewardDefinition('two', 'potion_health_restore_rarity_01', 3),
        RewardDefinition('gold', 'money_vc', 17),
    ), claim_keys=('r225-payload-grant',), label='r225-payload')
    batch = commands(s)
    potion = next(i for i in s.gameplay_inventory.items if i.template_id == 'potion_health_restore_rarity_01')
    assert potion.amount == 5
    updates = [c for c in batch if c.command_id == INVENTORY_INFO_COMMAND]
    assert len(updates[0].value.items) == 1
    messages = [c.value for c in batch if c.command_id == MESSAGE_COMMAND]
    assert [m.arguments[1].uint32_value for m in messages] == [2, 3]
    assert all(m.arguments[2].uint32_value == potion.item_id for m in messages)
    assert all(c.actor_id == 0x203c2 for c in batch)
    assert s.gameplay_currency_state.gold == 2**32 + 117
