"""R225 item upgrades spend Glyphs before buying any Andermant shortfall."""

from copy import deepcopy
from pathlib import Path
import sqlite3
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from dso_server.protocol.inventory_codec import InventoryInfo, ItemInfo
from dso_server.protocol.gameplay_protocol import (
    InventoryItemAction,
    encode_inventory_item_action,
)
from dso_server.protocol import gameplay_protocol
from dso_server.protocol.item_upgrade_protocol import upgrade_item_level
from dso_server.protocol.player_init_protocol import (
    CurrencyChanged,
)
from dso_server.runtime.transport import Session
from dso_server.services.base import CharacterService
from dso_server.services.character_server import CharacterServer  # binds service composition
from dso_server.services import inventory_map
from dso_server.services.inventory_map import InventoryMapService


STATIC_DB_PATH = Path("data/db/static.db4")
ITEM_TEMPLATE = "dwarf_unique_2h_rifle_gorga"


def setup_upgrade(glyphs: int, andermant: int):
    inventory = InventoryInfo(storage_size=4)
    inventory.items.append(ItemInfo(
        item_id=41,
        amount=1,
        field_08=7,
        template_id=ITEM_TEMPLATE,
        item_level=57,
    ))
    inventory.storage_58[41] = 0
    currency = CurrencyChanged(andermant, 1000, (0, 0, 0), glyphs, False)
    return inventory, currency


def glyph_cost_for_one_level() -> int:
    with sqlite3.connect(STATIC_DB_PATH) as database:
        return int(database.execute(
            "SELECT EpicPrice * TwoHandedFactor "
            "FROM _Template_ItemUpgradePriceEnchanter WHERE Level=58"
        ).fetchone()[0])


@pytest.mark.skipif(not STATIC_DB_PATH.is_file(), reason="R225 static database required")
def test_item_upgrade_uses_existing_glyphs_without_charging_andermant():
    cost = glyph_cost_for_one_level()
    inventory, currency = setup_upgrade(cost + 19, 3_175_947)

    mutation = upgrade_item_level(
        inventory,
        currency,
        item_id=41,
        upgrade_count=1,
        static_database_path=STATIC_DB_PATH,
        next_item_id=42,
        price_kind="Enchanter",
    )

    assert mutation.glyph_cost == cost
    assert mutation.glyphs_purchased == 0
    assert mutation.andermant_cost == 0
    assert mutation.currency.andermant == 3_175_947
    assert mutation.currency.glyph_of_power == 19
    assert mutation.new_level == 58
    assert inventory.items[0].item_level == 57


@pytest.mark.skipif(not STATIC_DB_PATH.is_file(), reason="R225 static database required")
def test_item_upgrade_buys_only_the_glyph_shortfall():
    cost = glyph_cost_for_one_level()
    existing_glyphs = cost - 101
    inventory, currency = setup_upgrade(existing_glyphs, 3_175_947)

    mutation = upgrade_item_level(
        inventory,
        currency,
        item_id=41,
        upgrade_count=1,
        static_database_path=STATIC_DB_PATH,
        next_item_id=42,
        price_kind="Enchanter",
    )

    assert mutation.glyphs_purchased == 101
    assert mutation.currency.glyph_of_power == 0
    assert mutation.andermant_cost == 54  # ceil(101 / 1.9)
    assert mutation.currency.andermant == 3_175_893


@pytest.mark.skipif(not STATIC_DB_PATH.is_file(), reason="R225 static database required")
def test_item_upgrade_shortfall_rejection_leaves_inventory_and_currency_unchanged():
    cost = glyph_cost_for_one_level()
    inventory, currency = setup_upgrade(cost - 101, 53)
    before_inventory = deepcopy(inventory)

    with pytest.raises(ValueError, match="buying the missing 101 Glyphs"):
        upgrade_item_level(
            inventory,
            currency,
            item_id=41,
            upgrade_count=1,
            static_database_path=STATIC_DB_PATH,
            next_item_id=42,
            price_kind="Enchanter",
        )

    assert inventory == before_inventory
    assert currency.andermant == 53
    assert currency.glyph_of_power == cost - 101


@pytest.mark.skipif(not STATIC_DB_PATH.is_file(), reason="R225 static database required")
def test_inventory_command_keeps_andermant_when_glyph_balance_covers_the_price(monkeypatch):
    monkeypatch.setattr(inventory_map, "is_release225", lambda: True)
    monkeypatch.setattr(gameplay_protocol, "is_release225", lambda: True)
    cost = glyph_cost_for_one_level()
    inventory, currency = setup_upgrade(cost + 19, 3_175_947)
    session = Session(("127.0.0.1", 47619), Mock())
    session.gameplay_inventory = inventory
    session.gameplay_currency_state = currency
    session.gameplay_character = SimpleNamespace(
        character_id=123, level=57, class_id=1,
    )
    session.gameplay_next_item_id = 42
    session.gameplay_interaction_npc_shop_id = "Enchanter"
    sent = Mock()
    saved = Mock()
    monkeypatch.setattr(CharacterService, "_send_world_loot_state_batch", sent)
    monkeypatch.setattr(CharacterService, "_request_account_save", saved)
    monkeypatch.setattr(CharacterService, "_refresh_player_combat_vitals", Mock())

    payload, bits = encode_inventory_item_action(InventoryItemAction(
        item_id=41,
        action=0x14,
        field_08=0,
        field_0c=1,
        field_10=0,
        wire_arguments=(1,),
    ))
    session.current_message_bit_length = bits
    assert inventory_map.decode_inventory_item_action(payload).argument_count == 1
    service = InventoryMapService()
    service.static_database_path = STATIC_DB_PATH
    service._handle_inventory_item_action_locked(session, payload)

    assert session.gameplay_currency_state.andermant == 3_175_947
    assert session.gameplay_currency_state.glyph_of_power == 19
    assert session.gameplay_inventory.items[0].item_level == 58
    sent.assert_called_once()
    saved.assert_called_once_with(session, "item level upgraded", flush=True)
