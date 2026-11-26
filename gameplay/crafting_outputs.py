"""Resolve R225 crafting outputs, including server-owned loot-table results."""

from __future__ import annotations

from dataclasses import dataclass
import random
import re
import sqlite3
from pathlib import Path
from contextlib import closing

from dso_server.runtime import resident_content
from dso_server.protocol.inventory_economy_protocol import CraftingRecipe


@dataclass(frozen=True)
class CraftingOutput:
    template_id: str
    amount: int
    item_level: int | None = None
    rarity: int | None = None


def _open_database(path):
    resolved = resident_content.resolved(path)
    if not resident_content.is_file(resolved):
        raise FileNotFoundError(f"static database not found: {resolved}")
    db = sqlite3.connect(f"file:{Path(resolved).as_posix()}?mode=ro", uri=True)
    db.row_factory = sqlite3.Row
    return db


def _backitem_creation_output(
    database_path,
    recipe: CraftingRecipe,
    *,
    item_level: int,
    selected_template_ids: tuple[str, ...],
    rng: random.Random,
) -> CraftingOutput:
    match = re.fullmatch(
        r"backitem_creation_crafting_(offensive|defensive)_([a-i])_([a-z]+)",
        recipe.resource_id.casefold(),
    )
    if match is None:
        raise ValueError(f"malformed backitem crafting recipe {recipe.resource_id!r}")
    role, rank, character_class = match.groups()
    gem_prefixes = (
        ("gem_onyx_", "gem_ruby_")
        if role == "offensive"
        else ("gem_amethyst_", "gem_cyanit_", "gem_diamond_")
    )
    selected_gems = tuple(
        template for template in selected_template_ids
        if template.startswith(gem_prefixes) and template.endswith(f"_{rank}")
    )
    if len(selected_gems) != 1:
        raise ValueError("backitem crafting requires its matching rank gem")
    if recipe.result_template_id.casefold() != f"crafting_backitem_creation_{role}_{rank.upper()}".casefold():
        raise ValueError("backitem loot-table ID does not match its recipe")

    # The R225 client descriptions state that the gem rank raises the chance
    # of a higher rarity, but the exported database omits the loot weights.
    # This monotonic fallback keeps the table craftable and is isolated here
    # so retail weights can replace it when an authored table is recovered.
    step = ord(rank) - ord("a")
    weights = (
        max(1, 18 - 2 * step),
        10 + 2 * step,
        6 + 2 * step,
        2 + 2 * step,
        1 + step,
    )
    rarity = rng.choices(range(5), weights=weights, k=1)[0]
    template_id = f"{character_class}_basic_backitem_02_{role}"
    with closing(_open_database(database_path)) as db:
        row = db.execute(
            "SELECT 1 FROM _Template_Item WHERE Id=? AND ItemCategory='Armor'",
            (template_id,),
        ).fetchone()
    if row is None:
        raise ValueError(f"backitem output template {template_id!r} is missing")
    return CraftingOutput(template_id, 1, max(1, int(item_level)), rarity)


def _random_group_skill_rune(
    database_path, class_name: str, rng: random.Random,
) -> CraftingOutput:
    aliases = {
        "mage": "mage",
        "ranger": "ranger",
        "warrior": "warrior",
        "dwarf": "dwarf",
    }
    character_class = aliases.get(str(class_name).casefold())
    if character_class is None:
        raise ValueError(f"unsupported class for group-skill rune: {class_name!r}")
    with closing(_open_database(database_path)) as db:
        candidates = tuple(
            str(row[0])
            for row in db.execute(
                "SELECT Id FROM _Template_Item "
                "WHERE ItemCategory='EquipmentGem' AND Id LIKE ? "
                "ORDER BY Id",
                (f"unique_gem_groupskill_{character_class}_%_00",),
            )
        )
    if not candidates:
        raise ValueError(f"no group-skill runes exist for {character_class!r}")
    return CraftingOutput(rng.choice(candidates), 1)


def resolve_crafting_outputs(
    database_path,
    recipe: CraftingRecipe,
    *,
    class_name: str = "",
    item_level: int = 1,
    selected_template_ids: tuple[str, ...] = (),
    rng: random.Random | None = None,
) -> tuple[CraftingOutput, ...]:
    if not recipe.result_is_loot_table:
        return (CraftingOutput(recipe.result_template_id, recipe.result_amount),)
    generator = rng if rng is not None else random.Random()
    table_id = recipe.result_template_id
    if table_id.startswith("REROLL_"):
        raise ValueError(
            "unique-item reroll is an in-place result; use the reroll mutation path"
        )
    if table_id.startswith("CRAFTING_backitem_creation_"):
        return (
            _backitem_creation_output(
                database_path,
                recipe,
                item_level=item_level,
                selected_template_ids=selected_template_ids,
                rng=generator,
            ),
        )
    if table_id == "e_ge_starter_kit_rune":
        return (_random_group_skill_rune(database_path, class_name, generator),)
    raise ValueError(f"crafting loot table {table_id!r} has no authored output resolver")
