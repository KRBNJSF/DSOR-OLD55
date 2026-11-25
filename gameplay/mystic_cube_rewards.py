"""Materialize the single reward one opened Mystic Cube grants.

``gameplay/mystic_cube_config.py`` decides *which* category a cube yields
(Premium Trader collection, Legendary/Extraordinary item, gem, 1000 Andermant
or a Lost Legacy set piece). This module turns that category into a concrete
reward from the R225 static database, reusing the same equipment, gem and set
lookups the chest and world-loot code already pages in.

Nothing here is tunable from the CMS: the category weights live in the config,
while the candidate templates are the client's own content.
"""

from __future__ import annotations

from dataclasses import dataclass
import random
import re
import sqlite3
from pathlib import Path
from typing import Any

from dso_server.paths import DEFAULT_STATIC_DB_PATH
from dso_server.protocol.chest_loot_protocol import ChestReward
from dso_server.protocol.commerce_protocol import load_purchase_item_definition
from dso_server.protocol.world_loot_protocol import roll_equipment_reward

# The Premium Trader hub shop; its offers are exactly the pets, mounts,
# costumes, Secret Lairs' Offering keys and character uniques the collection
# pool should draw from.
PREMIUM_TRADER_SHOP_ID = "privileged_trader_hub_all"
# Categories the collection pool may hand out. Others (buff scrolls, currency,
# salvage kits) are shop stock, not Mystic Cube prizes.
_PREMIUM_TRADER_CATEGORIES = frozenset({"Pet", "Mount", "Switchable", "Key"})
# The "Secret Lairs' Offering" key is the only Key the cubes should surface.
_SECRET_LAIR_KEY = "elemental_dungeon_key"
# Andermant is the money_rc currency.
ANDERMANT_TEMPLATE_ID = "money_rc"
ANDERMANT_AMOUNT = 1000
# Gems from Simple (c) to Polished (e) inclusive, in the client's own ranks.
_GEM_IDS = (
    "gem_amethyst", "gem_cyanit", "gem_diamond", "gem_onyx", "gem_ruby",
)
_GEM_RANKS = ("c", "d", "e")
# Class -> Lost Legacy set. The set's per-slot parts carry three alternative
# templates; only the ``_02`` variant is still in the R225 client.
LOST_LEGACY_SETS = {
    "warrior": "set_warrior_mysticcube",
    "mage": "set_mage_mysticcube",
    "ranger": "set_ranger_mysticcube",
    "dwarf": "set_dwarf_mysticcube",
}
_CLASS_NAMES = ("Warrior", "Mage", "Ranger", "Dwarf")


@dataclass(frozen=True)
class CubeReward:
    """One concrete Mystic Cube prize."""

    category: str
    reward: ChestReward


def roll_cube_reward(
    template_id: str,
    category: str,
    *,
    static_database_path: str | Path = DEFAULT_STATIC_DB_PATH,
    class_name: str,
    player_level: int,
    map_difficulty: int = 0,
    rng: random.Random | None = None,
) -> CubeReward:
    """Resolve one already-chosen category into a concrete reward.

    ``category`` must be one of the config's ``CONTENT_KEYS``; the caller
    picked it with the tier weights so the CMS stays authoritative.
    """

    generator = rng if rng is not None else random.Random()
    level = max(1, int(player_level))
    if category == "premium_trader":
        reward = _premium_trader_reward(
            static_database_path, level, generator
        )
    elif category == "rarity":
        reward = _rarity_reward(
            static_database_path, class_name, level,
            _cube_rarity(template_id, map_difficulty), generator,
        )
    elif category == "gem":
        reward = _gem_reward(static_database_path, generator)
    elif category == "andermant":
        reward = ChestReward(
            load_purchase_item_definition(
                static_database_path, ANDERMANT_TEMPLATE_ID
            ),
            ANDERMANT_AMOUNT,
        )
    elif category == "lost_legacy":
        reward = _lost_legacy_reward(
            static_database_path, class_name, level, generator
        )
    else:
        raise ValueError(f"unknown Mystic Cube content {category!r}")
    return CubeReward(category=category, reward=reward)


def _cube_rarity(template_id: str, map_difficulty: int) -> str:
    """Even tiers roll Extraordinary (Rare), odd tiers Legendary (Epic).

    The tier is already the map difficulty: mystic_cube_diff_00 is the easiest
    cube and _10 the hardest, so the two rarities alternate up the ladder.
    """

    match = re.search(r"(\d+)$", str(template_id))
    tier = int(match.group(1)) if match else max(0, int(map_difficulty))
    return "Rare" if tier % 2 == 0 else "Epic"


def _premium_trader_reward(
    static_database_path: str | Path,
    player_level: int,
    rng: random.Random,
) -> ChestReward:
    database = sqlite3.connect(
        f"file:{Path(static_database_path).as_posix()}?mode=ro", uri=True
    )
    try:
        row = database.execute(
            "SELECT Offers FROM _Template_Shop WHERE Id=?",
            (PREMIUM_TRADER_SHOP_ID,),
        ).fetchone()
        offer_ids = [
            entry.strip()
            for entry in str(row[0] if row else "").replace(",", ";").split(";")
            if entry.strip()
        ]
        candidates: list[tuple[str, str]] = []
        for offer_id in offer_ids:
            offer = database.execute(
                "SELECT Item, Rarity FROM _Template_Offer WHERE Id=?",
                (offer_id,),
            ).fetchone()
            if offer is None:
                continue
            template_id = str(offer[0] or "").split(",", 1)[0].strip()
            if not template_id:
                continue
            item = database.execute(
                "SELECT ItemCategory FROM _Template_Item WHERE Id=?",
                (template_id,),
            ).fetchone()
            if item is None:
                continue
            category = str(item[0] or "")
            unique = str(offer[1] or "") == "Unique"
            if category in _PREMIUM_TRADER_CATEGORIES or unique:
                candidates.append((template_id, category))
        if not candidates:
            raise ValueError("the Premium Trader offers no cube-eligible stock")
        template_id, _category = rng.choice(candidates)
    finally:
        database.close()
    return ChestReward(
        load_purchase_item_definition(static_database_path, template_id), 1,
    )


def _rarity_reward(
    static_database_path: str | Path,
    class_name: str,
    player_level: int,
    rarity: str,
    rng: random.Random,
) -> ChestReward:
    roll = roll_equipment_reward(
        static_database_path,
        class_name=str(class_name),
        item_level=player_level,
        rarity=rarity,
        rng=rng,
    )
    return ChestReward(
        load_purchase_item_definition(static_database_path, roll.template_id),
        1,
        item_level=roll.item_level,
        rarity=roll.rarity,
        appearance=roll.appearance,
    )


def _gem_reward(
    static_database_path: str | Path, rng: random.Random,
) -> ChestReward:
    database = sqlite3.connect(
        f"file:{Path(static_database_path).as_posix()}?mode=ro", uri=True
    )
    try:
        present = []
        for family in _GEM_IDS:
            for rank in _GEM_RANKS:
                template_id = f"{family}_{rank}"
                row = database.execute(
                    "SELECT Obsolete FROM _Template_Item WHERE Id=?",
                    (template_id,),
                ).fetchone()
                if row is not None and not bool(row[0]):
                    present.append(template_id)
    finally:
        database.close()
    if not present:
        raise ValueError("the static database has no Simple..Polished gem")
    template_id = rng.choice(present)
    return ChestReward(
        load_purchase_item_definition(static_database_path, template_id), 1,
    )


def _lost_legacy_reward(
    static_database_path: str | Path,
    class_name: str,
    player_level: int,
    rng: random.Random,
) -> ChestReward:
    set_id = LOST_LEGACY_SETS.get(str(class_name).casefold())
    if set_id is None:
        # An unknown class still gets a valid set piece from the Warrior set
        # rather than an empty cube.
        set_id = LOST_LEGACY_SETS["warrior"]
    database = sqlite3.connect(
        f"file:{Path(static_database_path).as_posix()}?mode=ro", uri=True
    )
    try:
        row = database.execute(
            "SELECT SetParts FROM _Template_ItemSet WHERE Id=?", (set_id,)
        ).fetchone()
        parts: list[str] = []
        for group in str(row[0] if row else "").split(";"):
            alternatives = [
                entry.strip() for entry in group.split("|") if entry.strip()
            ]
            # Prefer the variant this client still ships (_02); fall back to
            # whatever alternative resolves.
            chosen = next(
                (alt for alt in reversed(alternatives)
                 if _template_exists(database, alt)),
                None,
            )
            if chosen is not None:
                parts.append(chosen)
        if not parts:
            raise ValueError(f"Lost Legacy set {set_id!r} has no usable parts")
        template_id = rng.choice(parts)
    finally:
        database.close()
    return ChestReward(
        load_purchase_item_definition(static_database_path, template_id),
        1,
        item_level=max(1, int(player_level)),
    )


def _template_exists(database: sqlite3.Connection, template_id: str) -> bool:
    return database.execute(
        "SELECT 1 FROM _Template_Item WHERE Id=?", (template_id,)
    ).fetchone() is not None


__all__ = [
    "ANDERMANT_AMOUNT",
    "ANDERMANT_TEMPLATE_ID",
    "CubeReward",
    "LOST_LEGACY_SETS",
    "PREMIUM_TRADER_SHOP_ID",
    "roll_cube_reward",
]
