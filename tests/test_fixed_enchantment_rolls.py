import random

from dso_server.paths import DEFAULT_STATIC_DB_PATH
from dso_server.protocol.world_loot_protocol import (
    LootItemDefinition,
    _resource_ids,
    _roll_item_enchantments,
    _tokens,
    prime_world_loot_cache,
)


def _fixed_item(database, template_id):
    row = database.items_by_id[template_id]
    return LootItemDefinition(
        template_id=template_id,
        item_category=str(row.get("ItemCategory") or ""),
        auto_pick_up=str(row.get("AutoPickUp") or "None"),
        min_socket_count=str(row.get("MinSocketCount") or "0"),
        max_socket_count=str(row.get("MaxSocketCount") or "0"),
        appearance_collection=str(row.get("AppearanceCollection") or ""),
        slot_types=_tokens(row.get("SlotType")),
        char_classes=_tokens(row.get("CharClass")),
        base_enchantments=_resource_ids(row.get("BaseEnchantments")),
        enchantment_specification=str(row.get("Enchantments") or ""),
    )


def _roll(database, definition):
    return _roll_item_enchantments(
        database,
        definition,
        class_name="warrior",
        item_level=55,
        rarity=5,
        enchantment_tier=0,
        rng=random.Random(42),
    )


def test_unique_with_random_only_composition_gets_its_declared_lines():
    database = prime_world_loot_cache(DEFAULT_STATIC_DB_PATH)
    definition = _fixed_item(
        database, "all_unique_belt_01_qaizah_asar"
    )

    enchantments = _roll(database, definition)

    assert len(enchantments) == 3
    assert all(
        enchantment.template_id in database.enchantments_by_id
        for enchantment in enchantments
    )
    assert all(enchantment.kind == 5 for enchantment in enchantments)


def test_unique_keeps_fixed_lines_and_adds_random_composition_lines():
    database = prime_world_loot_cache(DEFAULT_STATIC_DB_PATH)
    definition = _fixed_item(database, "all_unique_ring_pw_chaos")

    enchantments = _roll(database, definition)

    assert len(enchantments) == 5
    assert [enchantment.template_id for enchantment in enchantments[:3]] == [
        "unique_hitpoints_improved",
        "unique_andermightresist_relative",
        "unique_damage_improved",
    ]
    assert all(
        enchantment.template_id in database.enchantments_by_id
        for enchantment in enchantments
    )
