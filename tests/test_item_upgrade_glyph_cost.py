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
from dso_server.protocol.item_upgrade_protocol import (
    _item_upgrade_glyph_cost,
    upgrade_item_level,
)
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
AMULET_TEMPLATE = "dwarf_unique_amulet_christmas_set"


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
    # Level-58 Enchanter PriceFactor is 10, and the client truncates the
    # fractional Andermant: 101 / 10 -> 10, not 11.
    assert mutation.andermant_cost == 10
    assert mutation.currency.andermant == 3_175_937


@pytest.mark.skipif(not STATIC_DB_PATH.is_file(), reason="R225 static database required")
def test_item_upgrade_shortfall_rejection_leaves_inventory_and_currency_unchanged():
    cost = glyph_cost_for_one_level()
    inventory, currency = setup_upgrade(cost - 101, 9)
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
    assert currency.andermant == 9
    assert currency.glyph_of_power == cost - 101


@pytest.mark.skipif(not STATIC_DB_PATH.is_file(), reason="R225 static database required")
def test_jewelry_upgrade_bills_the_enchanter_price_the_panel_quoted():
    # Live (Blood Rune Amulet 55 -> 56 at a Smith): the panel quoted 2,726,351
    # Glyphs, i.e. EpicPrice 3,635,135 x the Enchanter amulet factor 0.75. The
    # Smith table's 0.25 factor charged only 908,784 and left the player with
    # two thirds of the quoted Glyphs.
    inventory = InventoryInfo(storage_size=4)
    inventory.items.append(ItemInfo(
        item_id=41,
        amount=1,
        field_08=4,
        template_id=AMULET_TEMPLATE,
        item_level=55,
    ))
    inventory.storage_58[41] = 0
    currency = CurrencyChanged(0, 1000, (0, 0, 0), 2_726_351, False)

    mutation = upgrade_item_level(
        inventory,
        currency,
        item_id=41,
        upgrade_count=1,
        static_database_path=STATIC_DB_PATH,
        next_item_id=42,
        price_kind="Smith",
    )

    assert mutation.glyph_cost == 2_726_351
    assert mutation.glyphs_purchased == 0
    assert mutation.andermant_cost == 0
    assert mutation.currency.glyph_of_power == 0
    assert mutation.new_level == 56


@pytest.mark.skipif(not STATIC_DB_PATH.is_file(), reason="R225 static database required")
@pytest.mark.parametrize(
    ("upgrade_count", "panel_quote"),
    (
        (1, 2_726_351),
        (2, 5_616_284),
        (3, 8_679_612),
        (4, 11_926_740),
        (5, 18_810_652),
    ),
)
def test_bulk_upgrade_quotes_match_the_client_panels(upgrade_count, panel_quote):
    # Five live panels for the same Blood Rune Amulet at base level 55. The
    # exact Enchanter row costs are 2,726,351.25 / 2,889,932.25 / 3,063,328.5 /
    # 3,247,128 / 3,441,955.5. The panel stores the total in a single-precision
    # float, so 55 -> 57 (5,616,283.5) shows as 5,616,284 and 55 -> 60
    # (18,810,651, exactly between two float32 values) as 18,810,652.
    item = ItemInfo(
        item_id=41,
        amount=1,
        field_08=4,
        template_id=AMULET_TEMPLATE,
        item_level=55,
    )
    with sqlite3.connect(STATIC_DB_PATH) as database:
        database.row_factory = sqlite3.Row
        assert _item_upgrade_glyph_cost(
            database,
            item,
            upgrade_count=upgrade_count,
            price_kind="Smith",
        ) == panel_quote


@pytest.mark.skipif(not STATIC_DB_PATH.is_file(), reason="R225 static database required")
@pytest.mark.parametrize(
    ("upgrade_count", "panel_quote"),
    (
        (1, 10_905_406),
        (2, 22_465_134),
        (3, 34_718_448),
        (4, 47_706_960),
        (5, 75_242_608),
    ),
)
def test_two_handed_bulk_quotes_match_the_client_panels(
    upgrade_count, panel_quote,
):
    # The five Blood Rune Staff panels, all taken at base level 55, read
    # "75242608 | <list> <price>" with a -25% badge. The exact Enchanter totals
    # are integers, yet the panel shows 10,905,406 for 10,905,405 and
    # 75,242,608 for 75,242,604: the client adds 0.5 and truncates, but the
    # sum lives in a float32, so the addition is rounded at that precision
    # first.
    item = ItemInfo(
        item_id=41,
        amount=1,
        field_08=4,
        template_id=ITEM_TEMPLATE,
        item_level=55,
    )
    with sqlite3.connect(STATIC_DB_PATH) as database:
        database.row_factory = sqlite3.Row
        assert _item_upgrade_glyph_cost(
            database, item, upgrade_count=upgrade_count, price_kind="Smith",
        ) == panel_quote


@pytest.mark.skipif(not STATIC_DB_PATH.is_file(), reason="R225 static database required")
def test_upgrading_one_level_at_a_time_costs_the_same_as_one_bulk_upgrade():
    # Live complaint: stepping 55 -> 60 one level at a time ended at 61,474,782
    # Glyphs for a staff the panel priced at 75,242,608, because only the bulk
    # path billed the level-cap step twice. Every step that lands on the cap
    # must bill it, so the two paths agree.
    step_total = 0
    with sqlite3.connect(STATIC_DB_PATH) as database:
        database.row_factory = sqlite3.Row
        for level in (55, 56, 57, 58, 59):
            step_total += _item_upgrade_glyph_cost(
                database,
                ItemInfo(
                    item_id=41,
                    amount=1,
                    field_08=4,
                    template_id=ITEM_TEMPLATE,
                    item_level=level,
                ),
                upgrade_count=1,
                price_kind="Smith",
            )
        bulk = _item_upgrade_glyph_cost(
            database,
            ItemInfo(
                item_id=41,
                amount=1,
                field_08=4,
                template_id=ITEM_TEMPLATE,
                item_level=55,
            ),
            upgrade_count=5,
            price_kind="Smith",
        )

    assert bulk == 75_242_608
    # The client rounds each step and the bulk total independently, so the two
    # paths can differ by the float32 unit; they must never differ by a step.
    assert abs(step_total - bulk) <= 2


@pytest.mark.skipif(not STATIC_DB_PATH.is_file(), reason="R225 static database required")
def test_single_level_upgrade_onto_the_cap_bills_the_cap_step():
    # 59 -> 60 is one level, and the panel still bills the level-60 row twice:
    # 13,767,822 x 2 = 27,535,644.
    item = ItemInfo(
        item_id=41,
        amount=1,
        field_08=4,
        template_id=ITEM_TEMPLATE,
        item_level=59,
    )
    with sqlite3.connect(STATIC_DB_PATH) as database:
        database.row_factory = sqlite3.Row
        assert _item_upgrade_glyph_cost(
            database, item, upgrade_count=1, price_kind="Smith",
        ) == 27_535_644


@pytest.mark.skipif(not STATIC_DB_PATH.is_file(), reason="R225 static database required")
def test_two_handed_upgrade_uses_the_enchanter_factor_the_panel_quoted():
    # Live (Blood Rune Staff 55 -> 60): the panel read
    # "75242608 | 100323472 - 75242608" with a -25% badge, so a member pays
    # 75,242,608 and the struck list price is 100,323,472. The Enchanter
    # two-handed factor 3.0 gives 75,242,604 exact Glyphs, which the client's
    # float32 storage displays as 75,242,608. The Smith factor 1.0 charged only
    # 25,080,868 and left two thirds of the price in the wallet.
    item = ItemInfo(
        item_id=41,
        amount=1,
        field_08=4,
        template_id=ITEM_TEMPLATE,
        item_level=55,
    )
    with sqlite3.connect(STATIC_DB_PATH) as database:
        database.row_factory = sqlite3.Row
        assert _item_upgrade_glyph_cost(
            database, item, upgrade_count=5, price_kind="Smith",
        ) == 75_242_608
        assert _item_upgrade_glyph_cost(
            database, item, upgrade_count=5, price_kind="Smith",
            premium_member=False,
        ) == 100_323_472


@pytest.mark.skipif(not STATIC_DB_PATH.is_file(), reason="R225 static database required")
@pytest.mark.parametrize(
    ("template_id", "panel_quote"),
    (
        # 26 templates carry Epic in the Smith price column and Rare in the
        # Enchanter one. The panel prices from the Enchanter table, so these
        # cost the Rare row (729,753 x 0.75) and not the Epic one (2,726,351).
        ("dwarf_unique_helmet_temple_set", 547_315),
        ("unique_dwarf_ring_mysticcubes_set", 547_315),
        ("unique_warrior_rh_mace_mysticcubes_set", 1_094_630),
    ),
)
def test_price_rarity_follows_the_enchanter_table(template_id, panel_quote):
    with sqlite3.connect(STATIC_DB_PATH) as database:
        database.row_factory = sqlite3.Row
        assert _item_upgrade_glyph_cost(
            database,
            ItemInfo(
                item_id=41,
                amount=1,
                field_08=7,
                template_id=template_id,
                item_level=55,
            ),
            upgrade_count=1,
            price_kind="Smith",
        ) == panel_quote


@pytest.mark.skipif(not STATIC_DB_PATH.is_file(), reason="R225 static database required")
def test_lapsed_membership_pays_the_struck_list_price():
    # Without Premium/Deluxe the panel has no -25% badge and the struck figure
    # is the price actually charged: 25,080,868 for the amulet's 55 -> 60.
    inventory = InventoryInfo(storage_size=4)
    inventory.items.append(ItemInfo(
        item_id=41,
        amount=1,
        field_08=4,
        template_id=AMULET_TEMPLATE,
        item_level=55,
    ))
    inventory.storage_58[41] = 0
    currency = CurrencyChanged(0, 1000, (0, 0, 0), 25_080_868, False)

    mutation = upgrade_item_level(
        inventory,
        currency,
        item_id=41,
        upgrade_count=5,
        static_database_path=STATIC_DB_PATH,
        next_item_id=42,
        price_kind="Smith",
        premium_member=False,
    )

    assert mutation.glyph_cost == 25_080_868
    assert mutation.currency.glyph_of_power == 0


@pytest.mark.skipif(not STATIC_DB_PATH.is_file(), reason="R225 static database required")
def test_bulk_upgrade_to_the_level_cap_bills_the_cap_step_twice():
    # Live (Blood Rune Amulet 55 -> 60): the panel quoted 18,810,652 Glyphs =
    # 15,368,696 (exact row sum 15,368,695.5) + 3,441,956, the level-60 row
    # billed a second time.
    inventory = InventoryInfo(storage_size=4)
    inventory.items.append(ItemInfo(
        item_id=41,
        amount=1,
        field_08=4,
        template_id=AMULET_TEMPLATE,
        item_level=55,
    ))
    inventory.storage_58[41] = 0
    currency = CurrencyChanged(0, 1000, (0, 0, 0), 18_810_652, False)

    mutation = upgrade_item_level(
        inventory,
        currency,
        item_id=41,
        upgrade_count=5,
        static_database_path=STATIC_DB_PATH,
        next_item_id=42,
        price_kind="Smith",
    )

    assert mutation.glyph_cost == 18_810_652
    assert mutation.currency.glyph_of_power == 0
    assert mutation.new_level == 60


@pytest.mark.skipif(not STATIC_DB_PATH.is_file(), reason="R225 static database required")
def test_bulk_upgrade_falls_back_to_the_row_sum_when_the_wallet_is_short():
    # The cap-step charge is only measurable on captured ranges. A wallet that
    # covers the plain rows must still upgrade instead of being refused.
    inventory = InventoryInfo(storage_size=4)
    inventory.items.append(ItemInfo(
        item_id=41,
        amount=1,
        field_08=4,
        template_id=AMULET_TEMPLATE,
        item_level=55,
    ))
    inventory.storage_58[41] = 0
    currency = CurrencyChanged(0, 1000, (0, 0, 0), 15_368_696, False)

    mutation = upgrade_item_level(
        inventory,
        currency,
        item_id=41,
        upgrade_count=5,
        static_database_path=STATIC_DB_PATH,
        next_item_id=42,
        price_kind="Smith",
    )

    assert mutation.glyph_cost == 15_368_696
    assert mutation.currency.glyph_of_power == 0
    assert mutation.new_level == 60


@pytest.mark.skipif(not STATIC_DB_PATH.is_file(), reason="R225 static database required")
def test_inventory_command_keeps_andermant_when_glyph_balance_covers_the_price(monkeypatch):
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
