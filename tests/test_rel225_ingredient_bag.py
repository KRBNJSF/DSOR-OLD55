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


def test_login_emits_authoritative_ingredient_view_only_when_needed():
    """Initializing must run the client's SetupIngredientBags.

    The regular initial inventory uses field_1e0=True, which the client
    merges without building the ingredient-bag registry. When the player
    owns bag stacks, an extra authoritative view must follow so a later
    changed-item delta cannot assert in UpdateItemInIngredientBag.
    """

    from dso_server.protocol.player_init_protocol import (
        ingredient_bag_setup_commands,
    )

    empty = InventoryInfo(storage_size=28)
    assert ingredient_bag_setup_commands(empty, actor_id=7) == ()

    owned = InventoryInfo(storage_size=28)
    owned.items = [ItemInfo(item_id=51, template_id=HERB, amount=2)]
    owned.field_180 = [51]
    owned.field_1a0 = [HERB]

    commands = ingredient_bag_setup_commands(owned, actor_id=7)
    assert len(commands) == 1
    command = commands[0]
    assert command.value.field_1e0 is False
    assert command.value.field_180 == [51]
    assert command.value.field_1a0 == [HERB]
    assert command.value.changed_item_ids == []
    assert command.value.field_158 == {}


def test_map_init_keeps_topology_count_with_ingredient_view():
    """The extra authoritative view must not break the init topology check.

    ``build_local_player_init_commands`` asserts that the emitted command
    count matches its expected formula. The ingredient view has to be counted
    there too, or map entry raises ``AssertionError`` and the client never
    finishes loading.
    """

    from dso_server.protocol.new_player_codec import ActorPlacement, NewPlayerWire
    from dso_server.protocol.player_init_protocol import (
        INVENTORY_INFO_COMMAND,
        ExitInfo,
        build_local_player_init_commands,
    )

    placement = ActorPlacement(0, 1, 0, False, False)
    new_player = NewPlayerWire(
        flags_20=(False,) * 6, field_28=0, value_block_2c=(0, 0),
        value_block_4c=(0, 0), field_6c=False, field_6d=False, field_70=0,
        position=(0.0, 0.0, 0.0), field_90=0, name="Test",
        appearance=(1, 0, 0, 0, 0, 0), template_row=0, field_e8="",
        field_f0=0, field_f8=0, field_fc=0, field_100=placement,
        fields_110=(0,) * 8, field_130=(), field_150=(), fields_170=(0,) * 7,
        field_190=0, fields_198=(0, 0, 0), field_1a8=0, field_1b0=(),
        fields_1d0=(0, 0), fields_1d8=(), field_1f8=0, field_200="",
        fields_208=(0, 0), player_state_scalars=(0,) * 18,
        player_state_records=(), player_state_fixed=(),
        player_state_tables=(), player_state_inline=(), bulk_records=(),
        field_388=0xFFFFFFFF, fields_38c=(), field_3ac=0, field_3b0="",
        fields_3b8=(), actor_id=1,
    )

    inventory = InventoryInfo(storage_size=28)
    inventory.items = [ItemInfo(item_id=51, template_id=HERB, amount=2)]
    inventory.field_180 = [51]
    inventory.field_1a0 = [HERB]

    commands = build_local_player_init_commands(
        new_player, inventory, (), exit_info=ExitInfo(()), actor_id=1,
    )

    views = [
        command.value for command in commands
        if command.command_id == INVENTORY_INFO_COMMAND
    ]
    assert [view.field_1e0 for view in views] == [True, False]
