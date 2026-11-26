"""R225 workbench recipe loading and random-result table coverage."""

import random
import sqlite3
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from dso_server.gameplay.crafting_outputs import resolve_crafting_outputs
from dso_server.paths import DEFAULT_STATIC_DB_PATH
from dso_server.protocol.inventory_economy_protocol import (
    CRAFTING_COMMAND,
    load_crafting_recipe,
    resolve_crafting_ingredients,
)
from dso_server.protocol.character_selection import BitWriter
from dso_server.protocol.inventory_codec import InventoryInfo, ItemInfo
from dso_server.protocol.player_init_protocol import CurrencyChanged
from dso_server.runtime.transport import Session
from dso_server.services.base import CharacterService
from dso_server.services.character_server import CharacterServer  # binds service composition
from dso_server.services.inventory_interactions import InventoryInteractionService


def test_every_live_r225_recipe_loads_and_resolves_its_default_ingredients():
    with sqlite3.connect(DEFAULT_STATIC_DB_PATH) as db:
        recipe_ids = tuple(
            row[0] for row in db.execute(
                "SELECT Id FROM _Template_CraftingRecipes WHERE IsLive=1 ORDER BY Id"
            )
        )
    assert len(recipe_ids) == 6_585
    for recipe_id in recipe_ids:
        recipe = load_crafting_recipe(DEFAULT_STATIC_DB_PATH, recipe_id)
        selected = tuple(slot[0][0] for slot in recipe.ingredient_options)
        assert resolve_crafting_ingredients(recipe, selected) == recipe.ingredients


def test_r225_random_result_tables_resolve_for_all_backitem_recipes():
    with sqlite3.connect(DEFAULT_STATIC_DB_PATH) as db:
        recipe_ids = tuple(
            row[0] for row in db.execute(
                "SELECT Id FROM _Template_CraftingRecipes "
                "WHERE IsLive=1 AND ResultIsLootTable=1 "
                "AND CraftedItemId LIKE 'CRAFTING_backitem_creation_%' ORDER BY Id"
            )
        )
    assert len(recipe_ids) == 72
    for recipe_id in recipe_ids:
        recipe = load_crafting_recipe(DEFAULT_STATIC_DB_PATH, recipe_id)
        selected = tuple(slot[0][0] for slot in recipe.ingredient_options)
        output, = resolve_crafting_outputs(
            DEFAULT_STATIC_DB_PATH,
            recipe,
            class_name=recipe_id.split("_", 1)[0].capitalize(),
            item_level=60,
            selected_template_ids=selected,
            rng=random.Random(42),
        )
        parts = recipe_id.split("_")
        role, rank, class_name = parts[3], parts[4], parts[5]
        assert output.template_id == f"{class_name}_basic_backitem_02_{role}"
        assert output.item_level == 60
        assert output.rarity in range(5)
        assert recipe.result_template_id.endswith(rank.upper())


def test_group_skill_starter_table_returns_one_class_specific_rune():
    recipe = load_crafting_recipe(
        DEFAULT_STATIC_DB_PATH, "unique_gem_groupskill_random_rune"
    )

    output, = resolve_crafting_outputs(
        DEFAULT_STATIC_DB_PATH,
        recipe,
        class_name="Mage",
        rng=random.Random(3),
    )

    assert output.template_id.startswith("unique_gem_groupskill_mage_")
    assert output.template_id.endswith("_00")
    assert output.amount == 1


def test_unknown_and_in_place_loot_tables_fail_with_actionable_errors():
    backitem = load_crafting_recipe(
        DEFAULT_STATIC_DB_PATH,
        "backitem_creation_crafting_offensive_a_warrior",
        selected_template_ids=("ingredient_backitem_common", "gem_onyx_a"),
    )
    with pytest.raises(ValueError, match="matching rank gem"):
        resolve_crafting_outputs(
            DEFAULT_STATIC_DB_PATH,
            backitem,
            class_name="Warrior",
            selected_template_ids=("ingredient_backitem_common", "gem_onyx_b"),
        )

    reroll = load_crafting_recipe(
        DEFAULT_STATIC_DB_PATH, "dwarf_unique_backitem_sargon_reroll"
    )
    with pytest.raises(ValueError, match="in-place result"):
        resolve_crafting_outputs(DEFAULT_STATIC_DB_PATH, reroll)

    with sqlite3.connect(DEFAULT_STATIC_DB_PATH) as db:
        row = db.execute(
            "SELECT Id FROM _Template_CraftingRecipes "
            "WHERE IsLive=1 AND ResultIsLootTable=1 "
            "AND CraftedItemId='e_ge_starter_kit_rune'"
        ).fetchone()
    assert row is not None
    rune = load_crafting_recipe(DEFAULT_STATIC_DB_PATH, row[0])
    with pytest.raises(ValueError, match="unsupported class"):
        resolve_crafting_outputs(DEFAULT_STATIC_DB_PATH, rune, class_name="unknown")


def test_backitem_loot_recipe_executes_through_the_server_workbench(monkeypatch):
    recipe = load_crafting_recipe(
        DEFAULT_STATIC_DB_PATH,
        "backitem_creation_crafting_offensive_a_warrior",
    )
    server = InventoryInteractionService()
    server.static_database_path = DEFAULT_STATIC_DB_PATH
    server._daily_challenge_feed = Mock()
    session = Session(("127.0.0.1", 47619), Mock())
    session.gameplay_inventory = InventoryInfo(storage_size=8)
    session.gameplay_inventory.items.extend((
        ItemInfo(item_id=11, template_id="ingredient_backitem_common", amount=200),
        ItemInfo(item_id=12, template_id="gem_onyx_a", amount=1),
    ))
    session.gameplay_inventory.storage_58 = {11: 0, 12: 1}
    session.gameplay_character = SimpleNamespace(
        character_id=123, level=60, class_id=0,
    )
    session.gameplay_currency_state = CurrencyChanged(
        1_000_000_000, 1_000_000_000, (0, 0, 0), 0, False,
    )
    session.gameplay_currency_ic = 0
    session.gameplay_next_item_id = 100
    session.gameplay_map_difficulty = 1
    session.gameplay_recipe_book_resources = (recipe.unlock_resource_id,)
    session.gameplay_achievements = {}
    monkeypatch.setattr(CharacterService, "_send_world_loot_state_batch", Mock())
    monkeypatch.setattr(CharacterService, "_request_account_save", Mock())
    monkeypatch.setattr(CharacterService, "_achievement_feed", Mock())
    monkeypatch.setattr(CharacterService, "_quest_feed", Mock())
    monkeypatch.setattr(CharacterService, "_seasonal_record_crafting", Mock())

    writer = BitWriter()
    writer.write_bytes(b"\x8b" + CRAFTING_COMMAND.to_bytes(2, "little"))
    writer.write_uint8(0)
    writer.write_uint32_le(2)
    writer.write_uint32_le(11)
    writer.write_uint32_le(12)
    writer.write_uint8(0)
    writer.write_uint8(0xFF)
    writer.write_uint32_le(1)
    writer.write_string(recipe.resource_id)
    for value in (2, 0, 0):
        writer.write_uint32_le(value)
    payload, _bits = writer.finish()

    server._handle_crafting(session, payload)

    output = next(
        item for item in session.gameplay_inventory.items
        if item.template_id == "warrior_basic_backitem_02_offensive"
    )
    assert output.item_level == 60
    assert output.field_08 in range(5)
    assert all(item.item_id not in {11, 12} for item in session.gameplay_inventory.items)
