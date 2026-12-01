"""Real R225 CMS data -> durable booking -> native wire -> acknowledgement."""
from contextlib import closing
from datetime import datetime, timedelta, timezone
import json
from dataclasses import replace
import sqlite3
from unittest.mock import Mock
from uuid import uuid4

import pytest

from dso_server.gameplay.membership_effects import membership_status_effect
from dso_server.protocol.command_ids import is_release225
from dso_server.persistence.account_state import AccountStateStore
from dso_server.persistence.character_roster import load_character_roster
from dso_server.protocol.character_generation import (
    CharacterGeneration, decode_character_generation, encode_character_generation,
)
from dso_server.protocol.character_selection import BitWriter, decode_character_selection
from dso_server.protocol.gameplay_protocol import (
    OCP_OFFER_REQUEST_COMMAND, STATUS_EFFECT_COMMAND, decode_ocp_offer_batch,
)
from dso_server.protocol.inventory_codec import ItemInfo, INVENTORY_INFO_COMMAND
from dso_server.protocol.membership_protocol import (
    DELUXE_MEMBERSHIP, MEMBERSHIP_UPDATE_COMMAND, NO_MEMBERSHIP, PREMIUM_MEMBERSHIP,
    membership_updates,
)
from dso_server.protocol.player_init_protocol import MESSAGE_COMMAND, decode_server_command_batch
from dso_server.protocol.reward_protocol import (
    CHARACTER_ALTERATION_PRODUCT_KEY,
    NOTIFICATION_COMMAND, OCP_BOOKING_COMMAND, LOCAL_OCP_OFFERS, LOCAL_OCP_METHODS,
    ocp_booking_completed_key, ocp_booking_pending_key, resolve_ocp_booking_reward,
)
from dso_server.runtime.transport import Session
from dso_server.tests.test_admin_cms import cms, login, profile, request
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


@pytest.mark.parametrize('plan,months,days,initial_tier,expected_tier', [
    ('premiumgold', 1, 30, NO_MEMBERSHIP, PREMIUM_MEMBERSHIP),
    ('premiumgold', 3, 90, PREMIUM_MEMBERSHIP, PREMIUM_MEMBERSHIP),
    ('premiumgold', 6, 180, PREMIUM_MEMBERSHIP, PREMIUM_MEMBERSHIP),
    ('premiumgold', 12, 365, DELUXE_MEMBERSHIP, DELUXE_MEMBERSHIP),
    ('deluxe', 1, 30, NO_MEMBERSHIP, DELUXE_MEMBERSHIP),
    ('deluxe', 3, 90, PREMIUM_MEMBERSHIP, DELUXE_MEMBERSHIP),
    ('deluxe', 6, 180, DELUXE_MEMBERSHIP, DELUXE_MEMBERSHIP),
    ('deluxe', 12, 365, DELUXE_MEMBERSHIP, DELUXE_MEMBERSHIP),
])
def test_ocp_membership_updates_in_place_and_shows_a_valid_receipt(
        cms, online, plan, months, days, initial_tier, expected_tier):
    server, session = online
    actor_id = 0x203c2
    session.gameplay_remote_actor_id = actor_id
    session.gameplay_inventory.actor_id = actor_id
    initial_expiry = datetime.now(timezone.utc) + timedelta(days=10)
    session.gameplay_membership_type = initial_tier
    session.gameplay_membership_active = initial_tier != NO_MEMBERSHIP
    session.gameplay_membership_expires_at = initial_expiry.isoformat()
    cms.store.account_registry = cms.registry
    cms.store.set_account_membership(cms.player.account_id, replace(
        cms.store.get(42), membership_type=initial_tier,
        membership_expires_at=initial_expiry.isoformat(),
        membership_active=initial_tier != NO_MEMBERSHIP,
    ))
    old_effect = membership_status_effect(
        server.static_database_path, initial_tier, instance_id=30,
        actor_id=actor_id, expires_at=initial_expiry.isoformat(),
    )
    if old_effect is not None:
        session.gameplay_persistent_status_effects[30] = old_effect
        session.gameplay_next_status_effect_instance_id = 31
    session.gameplay_persist_callback = lambda s, reason, flush: (
        server._persist_gameplay_session(s, reason=reason, flush=flush)
    )
    offer = f'6_{plan}_1.0000_{months}_MONTHS'
    writer = BitWriter()
    writer.write_uint8(0x8b)
    writer.write_bytes(OCP_BOOKING_COMMAND.to_bytes(2, 'little'))
    writer.write_string(offer)
    writer.write_string('external')
    before_purchase = datetime.now(timezone.utc)
    server._handle_ocp_booking(session, writer.finish()[0])

    sent = tuple(
        command for args, kwargs in session.send_reliable_ordered_split.call_args_list
        for command in decode_server_command_batch(args[0], kwargs['total_bit_length'])
    )
    saved = cms.store.get(42)
    assert saved.membership_type == expected_tier and saved.membership_active
    expiry = datetime.fromisoformat(saved.membership_expires_at)
    extension = timedelta(days=days)
    if initial_tier == NO_MEMBERSHIP or (plan == 'deluxe' and initial_tier == PREMIUM_MEMBERSHIP):
        assert before_purchase + extension <= expiry <= datetime.now(timezone.utc) + extension
    elif plan == 'premiumgold' and initial_tier == DELUXE_MEMBERSHIP:
        assert expiry == initial_expiry
        assert datetime.fromisoformat(saved.membership_premium_expires_at) == expiry + extension
    else:
        assert expiry == initial_expiry + extension
    updates = tuple(command for command in sent if command.command_id == MEMBERSHIP_UPDATE_COMMAND)
    assert all(command.actor_id == actor_id for command in updates)
    assert tuple(command.value for command in updates) == membership_updates(
        saved.membership_type, saved.membership_expires_at,
        saved.membership_active, saved.membership_premium_expires_at,
    )
    status = next(command for command in sent if command.command_id == STATUS_EFFECT_COMMAND)
    assert status.actor_id == actor_id
    assert status.value.entries[-1].has_details
    assert status.value.entries[-1].field_20 == actor_id
    if old_effect is not None:
        removal = status.value.entries[0]
        assert removal.field_04 == old_effect.field_04 and not removal.has_details
        assert status.value.entries[-1].field_04 != removal.field_04
    assert session.gameplay_inventory.extra_storage_size and not session.gameplay_inventory.items

    notice = sent[-1].value.entries[0]
    receipt = json.loads(notice.payload)
    tier_name = 'premium' if plan == 'premiumgold' else 'deluxe'
    assert receipt['amounts'] == str(months)
    with closing(sqlite3.connect(server.static_database_path)) as db:
        (icon, title) = db.execute(
            'SELECT IconBrush, LocaleIdTitle FROM _Template_Item WHERE Id=?',
            (receipt['templates'],),
        ).fetchone()
    assert icon == f'icons/{tier_name}_teaseritem_01month'
    assert title == f'{tier_name}_teaser_one_monthTitle'
    assert saved.timed_offer_purchases == {ocp_booking_completed_key(notice.instance_guid): 1}
    with closing(AccountStateStore(cms.store.path)) as reopened:
        reopened.account_registry = cms.registry
        assert reopened.get(42).timed_offer_purchases == saved.timed_offer_purchases
        assert reopened.membership_for_character(42) == cms.store.membership_for_character(42)
    server._handle_notification_action(session, acknowledgement(notice))
    assert cms.store.get(42).membership_expires_at == saved.membership_expires_at
    assert cms.store.get(42).membership_premium_expires_at == saved.membership_premium_expires_at
    assert session.gameplay_membership_expires_at == saved.membership_expires_at
    session.gameplay_premium_bag_timer.cancel()


def test_ocp_membership_accepts_a_pending_legacy_receipt(cms, online):
    server, session = online
    guid = uuid4().bytes
    offer = '6_deluxe_1.0000_12_MONTHS'
    reward = resolve_ocp_booking_reward(offer, 'external', legacy_membership_receipt=True)
    notice = server._ocp_booking_notification(guid, reward)
    session.gameplay_timed_offer_purchases = {ocp_booking_pending_key(guid, offer): 1}
    before = datetime.fromisoformat(session.gameplay_membership_expires_at)
    server._handle_notification_action(session, acknowledgement(notice))
    assert session.gameplay_timed_offer_purchases == {ocp_booking_completed_key(guid): 1}
    assert datetime.fromisoformat(session.gameplay_membership_expires_at) == before + timedelta(days=365)
    session.gameplay_premium_bag_timer.cancel()


def test_character_change_purchase_and_editor_persist_across_characters(cms, online):
    server, game = online
    server.account_registry = cms.registry
    game.account_id = cms.player.account_id
    game.gameplay_persist_callback = lambda session, reason, flush: (
        server._persist_gameplay_session(session, reason=reason, flush=flush)
    )
    # A second character on the account can use the order bought on the first.
    second = replace(profile(44), name='SecondHero')
    cms.store.put_profile(second, flush=True)
    cms.registry.claim_character(cms.player.username, second.character_id)
    server.character_selection.characters.append(load_character_roster(cms.store).characters[-1])

    offer_request = b'\x8b' + OCP_OFFER_REQUEST_COMMAND.to_bytes(2, 'little') + b'\x00'
    server._handle_ocp_offer_request(game, offer_request)
    args, kwargs = game.send_reliable_ordered_split.call_args
    offers = decode_ocp_offer_batch(args[0], kwargs['total_bit_length']).offers
    offer = next(offer for offer in offers if offer.product_key == CHARACTER_ALTERATION_PRODUCT_KEY)
    assert (offer.offer_id, offer.price, offer.currency_symbol) == (7, pytest.approx(1.00), '€')

    writer = BitWriter()
    writer.write_uint8(0x8b)
    writer.write_bytes(OCP_BOOKING_COMMAND.to_bytes(2, 'little'))
    writer.write_string(offer.product_key)
    writer.write_string(LOCAL_OCP_METHODS[0].name)
    booking = writer.finish()[0]
    balance = game.gameplay_currency_state.andermant
    game.account_id = None
    with pytest.raises(ValueError, match='authenticated character'):
        server._handle_ocp_booking(game, booking)
    game.account_id = cms.player.account_id
    server._handle_ocp_booking(game, booking)
    notice = commands(game)[0].value.entries[0]
    assert json.loads(notice.payload)['templates'] == 'characterStyleEdit'
    assert json.loads(notice.payload)['rarities'] == 'None'
    pending = dict(game.gameplay_timed_offer_purchases)
    server._handle_notification_action(game, acknowledgement(notice))
    assert game.gameplay_currency_state.andermant == balance
    assert not game.gameplay_inventory.items

    client = Session(('127.0.0.1', 49002), Mock())
    client.account_id = cms.player.account_id
    client.send_reliable_ordered = Mock()
    client.send_multi_reliable_ordered = Mock()
    selection = decode_character_selection(*server._account_selection_payload(client))
    assert selection.character_alteration_bookings == 1
    assert {entry.character_id for entry in selection.characters} == {42, 44}
    with closing(AccountStateStore(cms.store.path)) as reopened:
        assert reopened.character_alteration_bookings(cms.player) == 1

    def edit(request):
        payload, bits = encode_character_generation(request, server_to_client=False)
        client.current_message_bit_length = bits
        server._on_char_op(client, payload)
        return decode_character_generation(*client.send_reliable_ordered.call_args.args[0])

    save = CharacterGeneration(10, class_id=second.class_id, name='RenamedHero', hair_style=2)
    assert edit(save).operation == 4
    assert edit(CharacterGeneration(8, character_id=43)).operation == 4
    opened = edit(CharacterGeneration(8, character_id=44))
    assert (opened.operation, opened.character_id, opened.name) == (9, 44, second.name)
    assert edit(replace(save, character_id=42)).operation == 4
    assert edit(replace(save, name='adminhero')).deny_reason == server.DENY_NAME_EXISTS
    assert cms.store.character_alteration_bookings(cms.player) == 1
    assert edit(save).operation == 11
    selection = decode_character_selection(*client.send_multi_reliable_ordered.call_args.args[0])
    assert selection.character_alteration_bookings == 0
    assert next(entry for entry in selection.characters if entry.character_id == 44).name == save.name
    assert edit(save).operation == 4

    # A retry after the grant committed but before its pending state was cleared
    # must not restore a right that has already been used.
    game.gameplay_timed_offer_purchases = pending
    server._handle_notification_action(game, acknowledgement(notice))
    with closing(AccountStateStore(cms.store.path)) as reopened:
        assert reopened.character_alteration_bookings(cms.player) == 0
        assert reopened.get_profile(44) == replace(second, name=save.name, hair_style=2)


def test_character_change_rolls_back_booking_when_profile_write_fails(cms):
    guid = uuid4().bytes
    cms.store.grant_character_alteration_booking(cms.player, guid)
    with pytest.raises(sqlite3.IntegrityError):
        cms.store.apply_character_alteration(cms.player, 42, 1, {'name': 'AdminHero'})
    assert cms.store.character_alteration_bookings(cms.player) == 1
    assert cms.store.get_profile(42).name == 'PlayerHero'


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
