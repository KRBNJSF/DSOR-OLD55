"""Execution helpers for R225 recipes whose ingredients are chosen by rules."""

from __future__ import annotations

import copy
from contextlib import closing
from datetime import datetime, timezone
import random
import sqlite3
from pathlib import Path

from dso_server.protocol.commerce_protocol import load_purchase_item_definition
from dso_server.protocol.inventory_economy_protocol import (
    CraftingRecipe,
    InventoryMutationBuilder,
    refresh_inventory_economy_values,
)
from dso_server.protocol.world_loot_protocol import (
    EQUIPMENT_RARITIES,
    roll_equipment_reward,
    roll_new_equipment_enchantments,
)


_DYNAMIC_TYPES = frozenset({
    "InheritEnchantmentsIncreaseRarity",
    "InheritEnchantmentsKeepRarity",
    "UpdateRarity",
})
_TARGET_RARITY = {
    ("InheritEnchantmentsIncreaseRarity", "Uncommon"): "Magic",
    ("InheritEnchantmentsIncreaseRarity", "Magic"): "Rare",
    ("InheritEnchantmentsIncreaseRarity", "Rare"): "Epic",
    ("InheritEnchantmentsKeepRarity", "Epic"): "Epic",
    ("UpdateRarity", "Uncommon"): "Magic",
    ("UpdateRarity", "Magic"): "Rare",
    ("UpdateRarity", "Rare"): "Epic",
}
_INHERITED_ENCHANTMENT_COUNT = {
    ("InheritEnchantmentsIncreaseRarity", "Uncommon"): 1,
    ("InheritEnchantmentsIncreaseRarity", "Magic"): 2,
    ("InheritEnchantmentsIncreaseRarity", "Rare"): 3,
    ("InheritEnchantmentsKeepRarity", "Epic"): 4,
}


def is_dynamic_crafting_recipe(recipe: CraftingRecipe) -> bool:
    return recipe.crafting_recipe_type in _DYNAMIC_TYPES


def _item_rows(database_path: str | Path, template_ids: tuple[str, ...]):
    if not template_ids:
        return {}
    placeholders = ",".join("?" for _ in template_ids)
    with closing(sqlite3.connect(
        f"file:{Path(database_path).as_posix()}?mode=ro", uri=True
    )) as db:
        db.row_factory = sqlite3.Row
        return {
            str(row["Id"]): dict(row)
            for row in db.execute(
                "SELECT Id, ItemCategory, CraftingCategory, SlotType, DefaultRarity "
                f"FROM _Template_Item WHERE Id IN ({placeholders})",
                template_ids,
            )
        }


def _tokens(value: object) -> tuple[str, ...]:
    return tuple(
        token.strip()
        for token in str(value or "").replace(",", ";").split(";")
        if token.strip()
    )


def _validated_inputs(recipe, builder, selected_item_ids, database_path):
    if len(selected_item_ids) != 4:
        raise ValueError(
            f"recipe {recipe.resource_id!r} requires exactly four equipment items"
        )
    items = tuple(builder.item(item_id) for item_id in selected_item_ids)
    if any(int(item.amount) < 1 for item in items):
        raise ValueError("dynamic equipment crafting needs non-empty items")
    rows = _item_rows(database_path, tuple(item.template_id for item in items))
    try:
        templates = tuple(rows[item.template_id] for item in items)
    except KeyError as exc:
        raise ValueError(f"unknown equipment template {exc.args[0]!r}") from exc
    if any(not str(row.get("SlotType") or "") for row in templates):
        raise ValueError("dynamic crafting only accepts equipment items")
    return items, templates


def _validate_inherit(recipe, items, templates):
    source_rarity = str(recipe.ingredient_rarity or "")
    if (recipe.crafting_recipe_type, source_rarity) not in _TARGET_RARITY:
        raise ValueError(
            f"unsupported inheritance source rarity {source_rarity!r}"
        )
    expected_rarity = EQUIPMENT_RARITIES.index(source_rarity)
    if any(int(item.field_08) != expected_rarity for item in items):
        raise ValueError(
            f"inheritance requires four {source_rarity} items"
        )
    category = str(recipe.crafting_category or "")
    if any(str(row.get("CraftingCategory") or "") != category for row in templates):
        raise ValueError(
            f"inheritance requires four items in crafting category {category!r}"
        )
    slots = tuple(set(_tokens(row.get("SlotType"))) for row in templates)
    common_slots = set.intersection(*slots)
    if not common_slots:
        raise ValueError("inheritance requires four items of the same equipment slot")
    return tuple(sorted(common_slots))


def _validate_rarity_update(recipe, items, templates, *, rng):
    source_rarity = str(recipe.ingredient_rarity or "")
    if (recipe.crafting_recipe_type, source_rarity) not in _TARGET_RARITY:
        raise ValueError(f"unsupported rarity update from {source_rarity!r}")
    expected_rarity = EQUIPMENT_RARITIES.index(source_rarity)
    if any(int(item.field_08) != expected_rarity for item in items):
        raise ValueError(f"rarity crafting requires four {source_rarity} items")
    allowed_categories = set(recipe.ingredient_item_category)
    if any(str(row.get("ItemCategory") or "") not in allowed_categories for row in templates):
        raise ValueError("rarity crafting received an unsupported equipment category")
    slots = tuple(frozenset(token.casefold() for token in _tokens(row.get("SlotType"))) for row in templates)
    counts = {slot: slots.count(slot) for slot in set(slots)}
    if sorted(counts.values()) != [1, 3]:
        raise ValueError(
            "rarity crafting requires three items of one slot and one different slot"
        )
    # The authored rule says the output slot is chosen from the consumed
    # items. Sample an item, rather than a distinct slot, so three matching
    # inputs carry 75% of the chance and the lone input carries 25%.
    output_slot = rng.choice(slots)
    return tuple(sorted(output_slot))


def apply_dynamic_equipment_craft(
    database_path: str | Path,
    recipe: CraftingRecipe,
    builder: InventoryMutationBuilder,
    selected_item_ids: tuple[int, ...],
    *,
    class_name: str,
    rng: random.Random | None = None,
) -> tuple[int, ...]:
    """Consume four validated equipment inputs and create the authored result."""

    if rng is None:
        rng = random.Random()
    items, templates = _validated_inputs(
        recipe, builder, selected_item_ids, database_path
    )
    key = (recipe.crafting_recipe_type, str(recipe.ingredient_rarity or ""))
    result_rarity = _TARGET_RARITY.get(key)
    if result_rarity is None:
        raise ValueError(f"unsupported dynamic recipe {recipe.resource_id!r}")
    if recipe.crafting_recipe_type == "UpdateRarity":
        output_slots = _validate_rarity_update(
            recipe, items, templates, rng=rng,
        )
        inherited_count = 0
    else:
        output_slots = _validate_inherit(recipe, items, templates)
        inherited_count = _INHERITED_ENCHANTMENT_COUNT[key]
        inheritance_sources = [item for item in items if item.enchantments]
        if len(inheritance_sources) < inherited_count:
            raise ValueError(
                f"inheritance needs enchantments on {inherited_count} "
                "different source items"
            )

    # The item level and tier are sampled independently, matching the
    # localized R225 recipe description.
    item_level = int(rng.choice(items).item_level)
    item_tier = int(rng.choice(items).field_38)
    rolled = roll_equipment_reward(
        database_path,
        class_name=class_name,
        item_level=max(1, item_level),
        rarity=result_rarity,
        slot_types=output_slots,
        rng=rng,
    )
    definition = load_purchase_item_definition(database_path, rolled.template_id)
    old_ids = {int(item.item_id) for item in builder.inventory.items}
    for item_id in selected_item_ids:
        builder.consume(int(item_id), 1, preserve_item_id=True)
    builder.add_item(definition, 1, item_level=rolled.item_level)
    new_items = [
        item for item in builder.inventory.items
        if int(item.item_id) not in old_ids
    ]
    output = next(
        (item for item in new_items if item.template_id == rolled.template_id),
        None,
    )
    if output is None:
        raise ValueError("dynamic crafting did not allocate a new equipment item")
    output_id = int(output.item_id)
    output.field_08 = EQUIPMENT_RARITIES.index(result_rarity)
    output.item_level = int(rolled.item_level)
    output.field_38 = item_tier
    output.field_80 = str(rolled.appearance or "")
    roll_new_equipment_enchantments(
        database_path,
        builder.inventory,
        (output_id,),
        class_name=class_name,
        map_difficulty=max(0, item_tier),
        rng=rng,
    )
    output = builder.item(output_id)
    if inherited_count:
        # Pick distinct donor items so no one input contributes more than one
        # inherited line; choose the concrete line randomly within each donor.
        selected_sources = rng.sample(inheritance_sources, inherited_count)
        inherited = [
            copy.deepcopy(rng.choice(item.enchantments))
            for item in selected_sources
        ]
        if len(output.enchantments) < inherited_count:
            raise ValueError(
                "crafted equipment has fewer enchantment slots than the "
                "inheritance recipe requires"
            )
        random_count = max(0, len(output.enchantments) - inherited_count)
        generated = copy.deepcopy(output.enchantments[:random_count])
        output.enchantments = inherited + generated
    refresh_inventory_economy_values(
        database_path, builder.inventory, item_ids=(output_id,), force_melt_value=True,
    )
    updated_output = copy.deepcopy(builder.item(output_id))
    found_output_change = False
    updated_changes = []
    for changed in builder.changed_items:
        if int(changed.item_id) == output_id:
            if not found_output_change:
                updated_changes.append(copy.deepcopy(updated_output))
                found_output_change = True
            continue
        updated_changes.append(changed)
    if not found_output_change:
        updated_changes.append(updated_output)
    builder.changed_items = updated_changes
    return (output_id,)


def apply_unique_item_reroll(
    database_path: str | Path,
    recipe: CraftingRecipe,
    builder: InventoryMutationBuilder,
    selected_item_ids: tuple[int, ...],
    *,
    class_name: str,
    rng: random.Random | None = None,
) -> tuple[tuple[int, ...], int]:
    """Apply an R225 unique-item refiner, including its authored 50/50 loss."""

    if rng is None:
        rng = random.Random()
    if recipe.crafting_recipe_type != "ItemUpgrade" or not recipe.result_template_id.startswith("REROLL_"):
        raise ValueError(f"recipe {recipe.resource_id!r} is not a unique-item reroll")
    if len(selected_item_ids) != 2:
        raise ValueError("unique-item reroll requires an item and its class refiner")
    target_template = recipe.result_template_id.removeprefix("REROLL_")
    selected = tuple(builder.item(item_id) for item_id in selected_item_ids)
    targets = [item for item in selected if item.template_id == target_template]
    refiners = [item for item in selected if item.template_id.startswith("unique_item_upgrade_")]
    if len(targets) != 1 or len(refiners) != 1:
        raise ValueError("selected ingredients do not match the authored reroll target and refiner")
    target = targets[0]
    if int(target.amount) != 1:
        raise ValueError("stacked unique items cannot be rerolled")
    refiner_amount = next(
        (
            int(amount)
            for template_id, amount in recipe.ingredients
            if template_id == refiners[0].template_id
        ),
        0,
    )
    if refiner_amount <= 0:
        raise ValueError("reroll recipe has no authored refiner quantity")
    refresh_inventory_economy_values(
        database_path,
        builder.inventory,
        item_ids=(int(target.item_id),),
        force_melt_value=True,
    )
    target = builder.item(int(target.item_id))
    glyph_compensation = max(0, int(target.field_34) * 3 // 4)
    refiner_id = int(refiners[0].item_id)
    target_id = int(target.item_id)
    builder.consume(refiner_id, refiner_amount, preserve_item_id=True)
    if rng.random() >= 0.5:
        builder.consume(target_id, 1, preserve_item_id=True)
        return (), glyph_compensation

    target.enchantments = []
    roll_new_equipment_enchantments(
        database_path,
        builder.inventory,
        (target_id,),
        class_name=class_name,
        map_difficulty=max(0, int(target.field_38)),
        rng=rng,
    )
    refresh_inventory_economy_values(
        database_path,
        builder.inventory,
        item_ids=(target_id,),
        force_melt_value=True,
    )
    replacement = builder.rekey_item(target_id)
    return (int(replacement.item_id),), 0


def apply_equipment_recipe_mutation(
    database_path: str | Path,
    recipe: CraftingRecipe,
    builder: InventoryMutationBuilder,
    selected_item_ids: tuple[int, ...],
    ingredients: tuple[tuple[str, int], ...],
    *,
    class_name: str,
    map_difficulty: int = 0,
) -> tuple[int, ...] | None:
    """Preserve target equipment for upgrade, augment and refresh recipes."""

    recipe_type = recipe.crafting_recipe_type
    if recipe_type not in {
        "ItemUpgrade", "ItemTierUpgrade", "EnchantmentTransfer", "TempItemRefresh",
    } or (recipe_type == "ItemUpgrade" and recipe.result_is_loot_table):
        return None

    selected = tuple(builder.item(item_id) for item_id in selected_item_ids)
    target_template = recipe.result_template_id
    rows = _item_rows(
        database_path,
        tuple(dict.fromkeys(
            (target_template,) + tuple(item.template_id for item in selected)
        )),
    )
    result_row = rows.get(target_template)
    if result_row is None or not str(result_row.get("SlotType") or ""):
        return None

    if recipe_type == "ItemUpgrade":
        if not recipe.ingredient_options:
            return None
        target_options = {template for template, _amount in recipe.ingredient_options[0]}
        target = next(
            (item for item in selected if item.template_id in target_options),
            None,
        )
        if target is None:
            return None
        if target.template_id == target_template:
            return None
    else:
        # These recipes return the unique equipment placed in their first slot.
        target = next(
            (item for item in selected if item.template_id == target_template),
            None,
        )
        if target is None:
            raise ValueError(
                f"{recipe_type} recipe requires its result item as an ingredient"
            )

    if int(target.amount) != 1:
        raise ValueError("equipped equipment crafting targets cannot be stacked")
    target_id = int(target.item_id)
    source_target_template = str(target.template_id)
    target_slots = set(_tokens(result_row.get("SlotType")))
    is_backitem_augment = (
        recipe_type == "ItemTierUpgrade" and "CloakSlot" in target_slots
    )
    donor = next((
        item for item in selected
        if int(item.item_id) != target_id
        and (
            is_backitem_augment
            or target_slots.intersection(
                _tokens(rows.get(item.template_id, {}).get("SlotType"))
            )
        )
    ), None)
    if recipe_type == "ItemTierUpgrade":
        if donor is None:
            raise ValueError("equipment augmentation requires a same-slot donor item")
        if int(target.field_38) > 0 and int(donor.field_38) > 0:
            if int(donor.field_38) <= int(target.field_38):
                raise ValueError("augmentation donor must have a higher equipment tier")
            target.field_38 = int(donor.field_38)
    elif recipe_type == "EnchantmentTransfer":
        # Pristine/Soul Core recipes name the donor in their second input.
        # Copy its concrete lines, including provenance when rarity differs.
        if len(recipe.ingredient_options) < 2:
            raise ValueError("enchantment transfer recipe has no donor slot")
        donor_templates = {template for template, _ in recipe.ingredient_options[1]}
        donor = next(
            (item for item in selected
             if item.item_id != target_id and item.template_id in donor_templates),
            None,
        )
        if donor is None or not donor.enchantments:
            raise ValueError("enchantment transfer requires the recipe's enchanted donor")
        target.enchantments = list(donor.enchantments)
    elif recipe_type == "TempItemRefresh":
        now = datetime.now(timezone.utc)
        target.created_at = (now.year, now.month, now.day, now.hour, now.minute, now.second)

    if recipe_type == "ItemUpgrade":
        result_definition = load_purchase_item_definition(
            database_path, target_template
        )
        target.template_id = target_template
        target.field_08 = int(result_definition.rarity)
        target.enchantments = []

    # The result item is carried forward with its ID, sockets, upgrades and
    # other persistent fields; consume every required ingredient except that
    # one target unit.
    target_unit_skipped = False
    for template_id, amount in ingredients:
        consume_amount = int(amount)
        if template_id == source_target_template:
            if not target_unit_skipped:
                consume_amount -= 1
                target_unit_skipped = True
        if consume_amount > 0:
            builder.consume_template(
                template_id,
                consume_amount,
                preferred_item_ids=selected_item_ids,
                preserve_item_ids=True,
                exclude_item_ids=(target_id,),
            )

    if recipe_type == "ItemUpgrade":
        roll_new_equipment_enchantments(
            database_path,
            builder.inventory,
            (target_id,),
            class_name=class_name,
            map_difficulty=max(0, int(map_difficulty)),
        )
    refresh_inventory_economy_values(
        database_path,
        builder.inventory,
        item_ids=(target_id,),
        force_melt_value=True,
    )
    replacement = builder.rekey_item(target_id, preserve_seed=True)
    return (int(replacement.item_id),)
