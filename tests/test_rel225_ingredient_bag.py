"""R225 client: herbs and ores belong to the ingredient bag, not storage."""

import pytest

from dso_server.paths import DEFAULT_STATIC_DB_PATH
from dso_server.protocol.command_ids import is_release225
from dso_server.protocol.inventory_codec import InventoryInfo, ItemInfo
from dso_server.protocol.world_loot_protocol import (
    WorldLootDrop,
    add_world_drop_to_inventory,
)
from dso_server.services.player_init_state import reconcile_r225_ingredient_bag

pytestmark = pytest.mark.skipif(
    not is_release225(), reason="requires the R225 profile"
)

HERB = "herb_health_restore_rarity_01"
ORE = "ore_duria_rarity_01"
POTION = "potion_health_restore_rarity_01"


def test_saved_ingredients_return_to_the_bag_on_login():
    inventory = InventoryInfo(storage_size=28)
    inventory.items = [
        ItemInfo(item_id=10, template_id=HERB, amount=4),
        ItemInfo(item_id=11, template_id=ORE, amount=2),
        ItemInfo(item_id=12, template_id=POTION, amount=1),
    ]
    inventory.storage_58 = {10: 0, 11: 1, 12: 2}

    moved, unslotted = reconcile_r225_ingredient_bag(
        inventory, DEFAULT_STATIC_DB_PATH
    )

    assert moved == [10, 11]
    assert inventory.storage_58 == {12: 2}
    assert inventory.field_180 == [10, 11]
    assert set(inventory.field_1a0) == {HERB, ORE}
    assert unslotted == []


def test_unslotted_ordinary_item_gets_a_slot_and_stale_bag_ids_are_dropped():
    inventory = InventoryInfo(storage_size=28)
    inventory.items = [
        ItemInfo(item_id=20, template_id=HERB, amount=1),
        ItemInfo(item_id=21, template_id=POTION, amount=1),
    ]
    inventory.field_180 = [20, 999]
    inventory.field_1a0 = [HERB]

    moved, unslotted = reconcile_r225_ingredient_bag(
        inventory, DEFAULT_STATIC_DB_PATH
    )

    assert moved == []
    assert inventory.field_180 == [20]
    assert 21 in inventory.storage_58
    assert unslotted == []
    assert 999 not in inventory.field_180


def test_world_pickup_lands_in_the_ingredient_bag():
    inventory = InventoryInfo(storage_size=28)
    drop = WorldLootDrop(
        item=ItemInfo(item_id=31, template_id=ORE, amount=1),
        item_category="IngredientItem",
        auto_pick_up="All",
    )

    mutation = add_world_drop_to_inventory(
        inventory, drop, ingredient_bag=True, max_stack_size=99
    )

    assert mutation.inventory.field_180 == [31]
    assert mutation.inventory.storage_58 == {}
    assert ORE in mutation.inventory.field_1a0
    assert mutation.delta.field_180 == [31]
