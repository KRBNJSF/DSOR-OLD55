import random

import pytest

from dso_server.gameplay.dynamic_crafting import (
    apply_dynamic_equipment_craft,
    apply_equipment_recipe_mutation,
    apply_unique_item_reroll,
)
from dso_server.paths import DEFAULT_STATIC_DB_PATH
from dso_server.protocol.inventory_codec import (
    InventoryInfo,
    ItemEnchantmentInfo,
    ItemInfo,
)
from dso_server.protocol.inventory_economy_protocol import (
    InventoryMutationBuilder,
    load_crafting_recipe,
    resolve_crafting_ingredients,
)


def _builder(*templates):
    inventory = InventoryInfo(storage_size=8)
    for item_id, template_id in enumerate(templates, 1):
        inventory.items.append(ItemInfo(
            item_id=item_id,
            template_id=template_id,
            item_level=30,
            field_08=1,
            field_38=item_id,
            enchantments=[ItemEnchantmentInfo(
                value=float(item_id), template_id=f"source_{item_id}"
            )],
        ))
        inventory.storage_58[item_id] = item_id - 1
    return InventoryMutationBuilder(inventory, 100)


def test_inherit_crafting_uses_selected_equipment_and_preserves_inherited_line():
    recipe = load_crafting_recipe(
        DEFAULT_STATIC_DB_PATH, "inherit_uncommon_amulets_recipe"
    )
    builder = _builder(*("all_basic_amulet_02",) * 4)

    output_ids = apply_dynamic_equipment_craft(
        DEFAULT_STATIC_DB_PATH,
        recipe,
        builder,
        (1, 2, 3, 4),
        class_name="Mage",
        rng=random.Random(7),
    )

    assert len(output_ids) == 1
    output = builder.item(output_ids[0])
    assert output.field_08 == 2
    assert output.item_level == 30
    assert len(output.enchantments) == 2
    assert any(
        enchantment.template_id.startswith("source_")
        for enchantment in output.enchantments
    )
    assert sum(item.item_id == output.item_id for item in builder.changed_items) == 1


def test_rarity_crafting_requires_three_matching_slots_and_one_other():
    recipe = load_crafting_recipe(
        DEFAULT_STATIC_DB_PATH, "rarity_uncommon_to_magic_rule"
    )
    builder = _builder(
        "all_basic_amulet_02",
        "all_basic_amulet_02",
        "all_basic_amulet_02",
        "mage_basic_helmet_02",
    )

    output_ids = apply_dynamic_equipment_craft(
        DEFAULT_STATIC_DB_PATH,
        recipe,
        builder,
        (1, 2, 3, 4),
        class_name="Mage",
        rng=random.Random(8),
    )

    assert len(output_ids) == 1
    assert builder.item(output_ids[0]).field_08 == 2
    assert len(builder.item(output_ids[0]).enchantments) == 2


def test_rarity_crafting_rejects_four_different_slots_without_mutating_builder():
    recipe = load_crafting_recipe(
        DEFAULT_STATIC_DB_PATH, "rarity_uncommon_to_magic_rule"
    )
    builder = _builder(
        "all_basic_amulet_02",
        "mage_basic_helmet_02",
        "mage_basic_torso_02",
        "mage_basic_boots_02",
    )
    before = (list(builder.inventory.items), dict(builder.inventory.storage_58))

    with pytest.raises(ValueError, match="three items of one slot"):
        apply_dynamic_equipment_craft(
            DEFAULT_STATIC_DB_PATH,
            recipe,
            builder,
            (1, 2, 3, 4),
            class_name="Mage",
            rng=random.Random(8),
        )

    assert builder.inventory.items == before[0]
    assert builder.inventory.storage_58 == before[1]


def _reroll_builder():
    builder = _builder(
        "dwarf_unique_backitem_sargon",
        "unique_item_upgrade_dwarf",
    )
    builder.item(1).field_08 = 5
    builder.item(2).amount = 10
    return builder


def test_unique_reroll_failure_destroys_item_and_returns_75_percent_glyph_value():
    recipe = load_crafting_recipe(
        DEFAULT_STATIC_DB_PATH, "dwarf_unique_backitem_sargon_reroll"
    )
    builder = _reroll_builder()

    result_ids, glyph_compensation = apply_unique_item_reroll(
        DEFAULT_STATIC_DB_PATH,
        recipe,
        builder,
        (1, 2),
        class_name="Dwarf",
        rng=random.Random(0),
    )

    assert result_ids == ()
    assert glyph_compensation > 0
    assert all(item.item_id != 1 for item in builder.inventory.items)
    assert builder.item(2).amount == 5


def test_unique_reroll_success_rekeys_item_and_consumes_one_refiner():
    recipe = load_crafting_recipe(
        DEFAULT_STATIC_DB_PATH, "dwarf_unique_backitem_sargon_reroll"
    )
    builder = _reroll_builder()

    result_ids, glyph_compensation = apply_unique_item_reroll(
        DEFAULT_STATIC_DB_PATH,
        recipe,
        builder,
        (1, 2),
        class_name="Dwarf",
        rng=random.Random(1),
    )

    assert len(result_ids) == 1
    assert glyph_compensation == 0
    assert result_ids[0] != 1
    assert builder.item(result_ids[0]).template_id == "dwarf_unique_backitem_sargon"
    assert builder.item(2).amount == 5


def test_unique_refiner_transforms_equipment_in_place_and_preserves_level():
    recipe = load_crafting_recipe(
        DEFAULT_STATIC_DB_PATH, "dwarf_unique_2h_rifle_gorga_upgrade"
    )
    builder = _builder(
        "unique_dwarf_2h_rifle_atlantis_worlddrop",
        "unique_item_upgrade_dwarf",
    )
    target = builder.item(1)
    target.field_08 = 5
    target.item_level = 48
    target.field_38 = 3
    selected = (target.template_id, builder.item(2).template_id)
    ingredients = resolve_crafting_ingredients(recipe, selected)

    output_ids = apply_equipment_recipe_mutation(
        DEFAULT_STATIC_DB_PATH,
        recipe,
        builder,
        (1, 2),
        ingredients,
        class_name="Dwarf",
        map_difficulty=3,
    )

    assert output_ids is not None and len(output_ids) == 1
    output = builder.item(output_ids[0])
    assert output.item_id != 1
    assert output.template_id == "dwarf_unique_2h_rifle_gorga"
    assert output.item_level == 48
    assert output.field_38 == 3
    assert all(item.item_id != 1 for item in builder.inventory.items)


def test_tier_augment_updates_original_unique_and_consumes_donor_and_cores():
    recipe = load_crafting_recipe(
        DEFAULT_STATIC_DB_PATH, "dwarf_unique_helmet_pw_ammon_set_tier"
    )
    builder = _builder(
        "dwarf_unique_helmet_pw_ammon_set",
        "dwarf_basic_helmet_02",
        "crafting_core_pw",
        "pw_crafting_core_augment",
    )
    builder.item(1).field_08 = 5
    builder.item(1).field_38 = 2
    builder.item(2).field_08 = 4
    builder.item(2).field_38 = 3
    builder.item(3).amount = 200
    builder.item(4).amount = 200
    selected = tuple(builder.item(item_id).template_id for item_id in (1, 2, 3, 4))
    ingredients = resolve_crafting_ingredients(recipe, selected)

    output_ids = apply_equipment_recipe_mutation(
        DEFAULT_STATIC_DB_PATH,
        recipe,
        builder,
        (1, 2, 3, 4),
        ingredients,
        class_name="Dwarf",
    )

    assert output_ids is not None and len(output_ids) == 1
    output = builder.item(output_ids[0])
    assert output.template_id == "dwarf_unique_helmet_pw_ammon_set"
    assert output.field_38 == 3
    assert output.item_level == 30
    assert all(item.item_id != 1 for item in builder.inventory.items)
    assert builder.item(3).amount == 100
    assert builder.item(4).amount == 100


def test_pristine_core_transfers_donor_rolls_without_changing_base_stats():
    herald = "warrior_unique_2h_mace_pw_herald_set"
    recipe = load_crafting_recipe(DEFAULT_STATIC_DB_PATH, f"{herald}_base")
    builder = _builder(
        herald, "warrior_basic_2h_mace_02", "crafting_core_pw", "pw_crafting_core_pristine",
    )
    target = builder.item(1)
    target.field_08, target.field_38 = 5, 10
    target.item_level, target.upgrade_base_level = 60, 55
    target.field_18 = 14469
    donor = builder.item(2)
    donor.field_08, donor.field_38 = 4, 8
    donor.enchantments = [ItemEnchantmentInfo(
        value=1.0, kind=3, field_08=3, field_0c=55,
        template_id="2h_weapon_damage_improved_golden_rare",
    )]
    builder.item(3).amount = 100
    builder.item(4).amount = 100
    selected_ids = (1, 2, 3, 4)
    ingredients = resolve_crafting_ingredients(
        recipe, tuple(builder.item(item_id).template_id for item_id in selected_ids),
    )

    (result_id,) = apply_equipment_recipe_mutation(
        DEFAULT_STATIC_DB_PATH, recipe, builder, selected_ids, ingredients,
        class_name="warrior",
    )

    result = builder.item(result_id)
    assert result.enchantments == donor.enchantments
    assert (result.field_08, result.field_38, result.field_18) == (5, 10, 14469)
    assert (result.item_level, result.upgrade_base_level) == (60, 55)
    assert {item.item_id for item in builder.inventory.items} == {result_id}
