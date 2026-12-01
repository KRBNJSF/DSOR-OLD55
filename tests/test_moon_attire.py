"""R225 OCP purchases and authored Full Moon / New Moon costume effects."""

from dataclasses import replace
from datetime import datetime, timedelta, timezone
import json
from unittest.mock import Mock

import pytest

from dso_server.gameplay.event_system import load_event_catalog
from dso_server.gameplay.local_combat_state import LocalCombatState
from dso_server.gameplay.local_monster_state import (
    _load_monster, _spawn_group,
)
from dso_server.gameplay.moon_attire import (
    FULL_MOON_ATTIRE, NEW_MOON_ATTIRE, moon_attire_deadline,
)
from dso_server.gameplay.status_modifier_runtime import (
    evaluate_active_status_modifiers, load_status_modifier_catalog,
)
from dso_server.gameplay.status_runtime_catalog import load_status_runtime_catalog
from dso_server.gameplay.stickerbook_state import load_cosmetic_definition
from dso_server.protocol.character_selection import BitWriter, CLASS_NAMES
from dso_server.protocol.command_ids import is_release225
from dso_server.protocol.gameplay_protocol import (
    OCP_OFFER_REQUEST_COMMAND, decode_ocp_offer_batch,
)
from dso_server.protocol.reward_protocol import (
    OCP_BOOKING_COMMAND, resolve_ocp_booking_reward,
)
from dso_server.runtime.transport import Session
from dso_server.tests.test_admin_live import cms, online, commands
from dso_server.tests.test_rel225_cms_booking import acknowledgement


pytestmark = pytest.mark.skipif(not is_release225(), reason="requires R225 data")


def _request(command, *fields):
    writer = BitWriter()
    writer.write_uint8(0x8B)
    writer.write_bytes(command.to_bytes(2, "little"))
    if command == OCP_OFFER_REQUEST_COMMAND:
        writer.write_bool(True)
    for field in fields:
        writer.write_string(field)
    return writer.finish()[0]


@pytest.mark.parametrize(("attire", "progress_item", "enemy_templates"), (
    (FULL_MOON_ATTIRE, "e_ful_01_progress_item_01", (
        "e_ful_02_varholm_bloodmoon_leader_werewolf_melee_01",
    )),
    (NEW_MOON_ATTIRE, "e_new_02_progress_item", (
        "e_new_02_miniboss_witch_white_01",
        "e_new_02_miniboss_witch_black_01",
    )),
))
def test_moon_attire_offer_receipt_and_active_bonuses(
    online, tmp_path, monkeypatch, attire, progress_item, enemy_templates,
):
    server, session = online
    schedule = tmp_path / "moon-events.json"
    schedule.write_text(json.dumps({"events": [{
        "event_id": 65536, "template_id": attire.event_id, "state": "active",
    }]}), encoding="utf-8")
    catalog = load_event_catalog(server.static_database_path, schedule)
    inactive = replace(catalog, events=())
    monkeypatch.setattr(type(server), "_event_catalog", lambda self: catalog)
    offer_request = _request(OCP_OFFER_REQUEST_COMMAND)
    server._handle_ocp_offer_request(session, offer_request)
    args, kwargs = session.send_reliable_ordered_split.call_args
    offers = decode_ocp_offer_batch(args[0], kwargs["total_bit_length"]).offers
    assert {(offer.product_key, offer.price, offer.currency_symbol)
            for offer in offers if "event_pass" in offer.product_key} == {
        (attire.product_key, 1.0, "€"),
    }

    class_name = CLASS_NAMES[session.gameplay_character.class_id]
    item_id = attire.item_for_class(class_name)
    booking = _request(OCP_BOOKING_COMMAND, attire.product_key, "external")
    server._handle_ocp_booking(session, booking)
    notice = commands(session)[0].value.entries[0]
    assert json.loads(notice.payload)["templates"] == item_id
    for supported_id, supported_name in CLASS_NAMES.items():
        assert resolve_ocp_booking_reward(
            attire.product_key, "external", class_id=supported_id,
        ).item_id == attire.item_for_class(supported_name)
    with pytest.raises(ValueError, match="supported active character"):
        resolve_ocp_booking_reward(attire.product_key, "external")
    confirmation = acknowledgement(notice)
    server._handle_notification_action(session, confirmation)
    server._handle_notification_action(session, confirmation)
    item, = (item for item in session.gameplay_inventory.items
             if item.template_id == item_id)
    assert item.amount == 1
    created = datetime(*item.created_at, tzinfo=timezone.utc)
    deadline = moon_attire_deadline(session.gameplay_inventory, item_id, class_name, catalog)
    assert deadline == (created + timedelta(days=4)).timestamp()
    assert moon_attire_deadline(
        session.gameplay_inventory, item_id, class_name, catalog,
        now=created + timedelta(days=4),
    ) is None
    assert moon_attire_deadline(
        session.gameplay_inventory, item_id, "dwarf" if class_name != "dwarf" else "mage",
        catalog,
    ) is None

    definition = load_cosmetic_definition(server.static_database_path, item_id)
    server._toggle_switchable_sticker(session, definition)
    entry = session.gameplay_persistent_status_effects[
        session.gameplay_active_costume_effect_instance_id
    ]
    assert session.gameplay_timed_status_effect_expiries[entry.field_04] == deadline
    assert catalog.modified_drop_amount(progress_item, 100, (entry,)) == 150
    amounts = evaluate_active_status_modifiers(
        load_status_modifier_catalog(server.static_database_path), (entry,),
    )
    assert amounts.drop_amount_bonus(progress_item).apply(100) == 150
    assert amounts.drop_amount_bonus("money_rc").apply(100) == 100

    restored = Session(("127.0.0.1", 49002), Mock())
    restored.gameplay_character = session.gameplay_character
    restored.gameplay_map = session.gameplay_map
    state = server._resolve_initialization_character(restored)
    server._resolve_initialization_inventory(state)
    server._encode_initialization_new_player(state)
    server._resolve_initialization_talents(state)
    server._resolve_initialization_persistent_effects(restored, state)
    assert state.active_costume == item_id
    restored_entry, = (effect for effect in state.persistent_status_effects.values()
                       if effect.effect_id == entry.effect_id)
    assert state.timed_status_effect_expiries[restored_entry.field_04] == deadline

    combat = object.__new__(LocalCombatState)
    combat._status_effect_modifier_programs = {}
    combat._status_effect_runtime_programs = load_status_runtime_catalog(
        server.static_database_path,
    ).programs
    monsters = tuple(
        _load_monster(server.static_database_path, template, actor_id, (0.0, 0.0, 0.0))
        for actor_id, template in enumerate(enemy_templates, start=100)
    )
    group = _spawn_group(server.static_database_path, monsters)
    combat.monster_ammo_vulnerabilities = combat.load_ammo_vulnerabilities(
        server.static_database_path, group.spawn_batch.commands,
    )
    ammunition = combat._active_ammunition_types((entry,))
    for monster in monsters:
        assert not combat._ammunition_can_hit(monster.actor_id, frozenset())
        assert combat._ammunition_can_hit(monster.actor_id, ammunition)

    shortened_end = datetime.now(timezone.utc) + timedelta(minutes=5)
    shortened = replace(catalog, events=(
        replace(catalog.events[0], forced_state="", ends_at=shortened_end),
    ))
    server._refresh_moon_attire_deadline(session, shortened)
    assert session.gameplay_timed_status_effect_expiries[entry.field_04] == shortened_end.timestamp()

    monkeypatch.setattr(type(server), "_event_catalog", lambda self: inactive)
    server._refresh_moon_attire_deadline(session, inactive)
    assert not session.gameplay_active_costume
    assert entry.field_04 not in session.gameplay_persistent_status_effects
    server._handle_ocp_offer_request(session, offer_request)
    args, kwargs = session.send_reliable_ordered_split.call_args
    assert all(offer.product_key != attire.product_key for offer in
               decode_ocp_offer_batch(args[0], kwargs["total_bit_length"]).offers)
    with pytest.raises(ValueError, match="no longer active"):
        server._handle_ocp_booking(session, booking)
    with pytest.raises(ValueError, match="expired, unavailable"):
        server._toggle_switchable_sticker(session, definition)
