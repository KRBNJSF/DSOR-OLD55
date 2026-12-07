"""Typed world-loot generation, spawning, and pickup support.

Retail creates a dropped object with ``NewItemCommand`` (0x002d).  The
command body is the same generated ``Game::ItemInfo`` structure used by the
inventory protocol, followed by the normal server actor context.  Loot is not
an inventory item until it is picked up.

The client database contains monster/rank loot-list identifiers and every
eligible item template, but not the contents of server-owned ``MAIN_*`` loot
lists.  The fallback resolver therefore preserves the database gates (level,
class, event/obsolete state, item category, sockets, appearance, monster drop
chance) and uses a small rank policy only for the missing list cardinality.
"""

from __future__ import annotations

from dso_server.runtime import resident_content
from dso_server.protocol.command_ids import command_id
from collections.abc import Callable, Mapping
import copy
import json
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from functools import lru_cache
import math
import os
from pathlib import Path
import random
import re
import sqlite3

from dso_server.persistence import static_schema_compat as compat
from dso_server.protocol.character_selection import BitReader, BitWriter
from dso_server.protocol.currency_protocol import (
    GAME_CURRENCY_CHANGED_COMMAND,
    GameCurrencyChanged,
    read_game_currency_changed_body,
    write_game_currency_changed_body,
)
from dso_server.protocol.inventory_codec import (
    INVENTORY_INFO_COMMAND,
    InventoryInfo,
    ItemEnchantmentInfo,
    ItemInfo,
    decode_item_info,
    encode_item_info,
    read_inventory_info_body,
    write_inventory_info_body,
    free_inventory_location,
)
from dso_server.protocol.item_categories import (
    EQUIPMENT_ITEM_CATEGORIES,
    is_equipment_item_category,
)
from dso_server.protocol.player_init_protocol import CurrencyChanged
from dso_server.gameplay.item_economy_values import (
    equipment_melt_value,
    is_ammunition_item,
    item_stack_vc_value,
)


NEW_ITEM_COMMAND = command_id("Commands::NewItemCommand", 0x002D)
DISCARD_ITEM_COMMAND = command_id("Commands::DiscardItemCommand", 0x002E)
PICKUP_ITEM_COMMAND = command_id("Commands::PickupItemCommand", 0x0064)
PICKUP_INFO_COMMAND = command_id("Commands::PickupInfoCommand", 0x0065)
CURRENCY_CHANGED_COMMAND = command_id("Commands::CurrencyChangedCommand", 0x0080)
MESSAGE_COMMAND = command_id("Commands::MessageCommand", 0x0089)
LOOT_RECEIVED_MESSAGE = 0x19

VIRTUAL_COIN_ITEM_VALUES = {
    # PriceVC for these item templates: one coin is the wallet's base unit.
    "money_vc": 1,
    "money_vc_copper": 1,
    "money_vc_silver": 100,
    "money_vc_gold": 10_000,
}
GOLD_ITEM_TEMPLATES = frozenset(VIRTUAL_COIN_ITEM_VALUES)
ANDERMANT_ITEM_TEMPLATE = "money_rc"
WISDOM_ITEM_TEMPLATE = "money_gc"
REALM_FRAGMENT_ITEM_TEMPLATE = "e_item_teleport_change_01"
MATERI_FRAGMENT_ITEM_TEMPLATE = "materi_fragment_01"
ANDERMANT_BASE_DROP_MULTIPLIER = 50
CUSTOM_ELITE_REWARD_RANKS = frozenset(("guardian", "champion", "leader"))
GENERIC_BONUS_DROP_CHANCE = 0.01
INFERNAL_III_BOSS_WISDOM_AMOUNT = 200
TUTORIAL_LOOT_MAP_IDS = frozenset((
    "a0001_start_tutorial_dun",
    "a0002_start_hub",
    "a0003_start_garden_dun",
    "a0004_start_tomb_dun",
    "a0005_start_fortress_dun",
))
TUTORIAL_APPEARANCE_REGION = "Duria_01"
TUTORIAL_WEAPON_TEMPLATE_BY_CLASS = {
    "warrior": "warrior_rh_sword_00_tutorial",
    "mage": "mage_rh_staff_00_tutorial",
    "ranger": "ranger_rh_shortbow_00_tutorial",
    "dwarf": "dwarf_rh_pistol_00_tutorial",
}
TUTORIAL_GRIMMAG_MAP_ID = "a0005_start_fortress_dun"
TUTORIAL_GRIMMAG_TEMPLATE_ID = (
    "a0005_champion_grimmag_01_q_waytogrimmagstone_03"
)
SECRET_LAIR_FIRST_INFERNAL_DIFFICULTY = 4
SECRET_LAIR_UNIQUE_DROP_CHANCE = 0.05
SECRET_LAIR_LESSER_RUNES = (
    "unique_gem_materi_find_00",    # Lesser Rune of Materi Blessing
    "unique_gem_attackspeed_00",    # Lesser Rune of Celerity
    "unique_gem_faster_run_00",     # Lesser Rune of Acceleration
    "unique_gem_cooldown_00",       # Lesser Rune of Focus
    "unique_gem_armor_00",          # Lesser Rune of Fortitude
)
# Main actors allowed to use the configured Parallel World boss loot pool.
# Adds, illusions, phase props, and spawners can have "boss" in their template
# name (and some are even authored as worldboss rank), so the map's encounter
# actor must be identified explicitly.
PW_BOSS_MAIN_TEMPLATES = {
    "pw003": frozenset({
        "boss_grimmag",
        "pw003_01_boss_grimmag_heroic",
        "pw003_02_boss_grimmag_heroic",
        "pw003_03_boss_grimmag_heroic",
    }),
    "pw006": frozenset({
        "boss_arachna",
        "pw006_01_boss_arachnae_heroic",
        "pw006_02_boss_arachnae_heroic",
        "pw006_03_boss_arachnae_heroic",
    }),
    "pw009": frozenset({
        "boss_heredur",
        "pw009_01_boss_heredur_heroic",
        "pw009_02_boss_heredur_heroic",
        "pw009_03_boss_heredur_heroic",
    }),
    "pw012": frozenset({
        "boss_bearach",
        "pw012_01_boss_bearach_heroic",
        "pw012_02_boss_bearach_heroic",
        "pw012_03_boss_bearach_heroic",
    }),
    "pw015": frozenset({
        "boss_khalys",
        "pw015_01_boss_khalys_heroic",
        "pw015_02_boss_khalys_heroic",
        "pw015_03_boss_khalys_heroic",
    }),
    "pw018": frozenset({
        "boss_herald",
        "a0604_normal_g_herold",
        "a0604_normal_g_herold_scale",
        "pw018_01_boss_herald",
        "pw018_02_boss_herald",
        "pw018_03_boss_herald",
    }),
    "pw021": frozenset({
        "boss_sigrismarr",
        "pw021_01_boss_sigrismarr",
        "pw021_02_boss_sigrismarr",
        "pw021_03_boss_sigrismarr",
    }),
    "pw024": frozenset({"boss_medusa"}),
    "pw102": frozenset({
        "boss_mortis_phase2",
        "pw102_01_boss_mortis_phase2",
        "pw102_02_boss_mortis_phase2",
        "pw102_03_boss_mortis_phase2",
    }),
}

MORTIS_PHASE_MAPS = frozenset((
    "e_bos_mortis_pw_boss",
    "pw102_mortis_01_boss",
))
MORTIS_INTERMEDIATE_PHASE_TEMPLATE = "boss_mortis_phase1"


def _is_pw_boss_add_template(
    map_access_id: str, map_id: str, template_id: str,
) -> bool:
    """Return whether a kill is a non-main actor in a PW boss arena."""

    map_keys = tuple(
        str(candidate).strip().casefold()
        for candidate in (map_access_id, map_id)
        if candidate
    )
    template_key = str(template_id).strip().casefold()
    for family, main_templates in PW_BOSS_MAIN_TEMPLATES.items():
        if any(
            candidate.startswith(family + "_") and "boss" in candidate
            for candidate in map_keys
        ):
            return template_key not in main_templates
    return False


def _is_mortis_intermediate_phase(
    map_access_id: str, map_id: str, template_id: str,
) -> bool:
    """Identify phase one of the two-phase Mortis encounter maps."""

    if str(template_id).strip().casefold() != MORTIS_INTERMEDIATE_PHASE_TEMPLATE:
        return False
    for candidate in (map_access_id, map_id):
        map_key = re.sub(
            r"_diff_\d+$", "", str(candidate or "").strip(),
            flags=re.IGNORECASE,
        ).casefold()
        if map_key in MORTIS_PHASE_MAPS:
            return True
    return False


# Minor healing spheres use a flat mob drop rate; full-heal spheres keep the
# authored/rank-based floor below. Ranks without a health list (minions,
# companions, group chests) still drop none.
MINOR_HEALING_SPHERE_DROP_CHANCE = max(0.0, min(1.0, float(
    os.getenv("DSO_MINOR_HEALING_SPHERE_DROP_CHANCE", "0.15")
)))
HEALTH_GLOBE_MINIMUM_DROP_CHANCE = max(0.0, min(1.0, float(
    os.getenv("DSO_HEALTH_GLOBE_DROP_CHANCE", "0.6")
)))
HEALTH_GLOBE_ELITE_DROP_CHANCE = max(0.0, min(1.0, float(
    os.getenv("DSO_HEALTH_GLOBE_ELITE_DROP_CHANCE", "1.0")
)))
HEALTH_GLOBE_ELITE_RANKS = frozenset(
    ("guardian", "champion", "leader", "boss", "worldboss")
)
ENCHANTMENT_FREE_TRINKET_CATEGORIES = frozenset((
    'JewelTrinket',
    'RuneTrinket',
))
MERCENARY_EQUIPMENT_CATEGORIES = frozenset((
    'MercenaryDefenseBackitem',
    'MercenaryJewelry',
))
BASE_WISDOM_DROP_CHANCE = 0.12
# The R225 client describes common Yarn as a possible reward from worthy
# opponents starting at level 30. Keep its server base chance separate from
# the CMS multiplier so administrators can tune it per map/difficulty.
BASE_COMMON_YARN_DROP_CHANCE = 0.05
COMMON_YARN_ITEM_TEMPLATE = "ingredient_backitem_common"
# CMS-editable Possible Rewards drop rates. ``possible_reward_rates`` returns
# probabilities (0..1) and is consumed by the loot generator; until a config is
# saved the defaults below are used. 100 == "use the authored chance as-is".
POSSIBLE_REWARD_RATE_KEYS = (
    "map_reward",
    "unique_set",
    "gem",
    "ingredient",
)
DEFAULT_POSSIBLE_REWARD_RATES = {
    key: 100.0 for key in POSSIBLE_REWARD_RATE_KEYS
}


@lru_cache(maxsize=8)
def _read_possible_reward_config(
    config_path: str, modified_ns: int, file_size: int
) -> dict[str, object]:
    try:
        document = json.loads(Path(config_path).read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return {}
    return document if isinstance(document, dict) else {}


def possible_reward_rates(
    map_access_id: str = "", map_difficulty: int = 0,
) -> dict[str, float]:
    """Return CMS rates as probabilities with difficulty and map overrides."""

    from dso_server.paths import DEFAULT_LOOT_RATES_CONFIG_PATH

    rates = dict(DEFAULT_POSSIBLE_REWARD_RATES)
    path = Path(DEFAULT_LOOT_RATES_CONFIG_PATH)
    try:
        stat = path.stat()
        document = _read_possible_reward_config(
            str(path.resolve()), int(stat.st_mtime_ns), int(stat.st_size)
        )
    except OSError:
        document = {}
    defaults = document.get("defaults", {})
    difficulty_overrides = document.get("difficulty_overrides", {})
    overrides = document.get("overrides", {})
    selected_difficulty = (
        difficulty_overrides.get(str(int(map_difficulty)), {})
        if isinstance(difficulty_overrides, dict) else {}
    )
    selected = (
        overrides.get(str(map_access_id), {})
        if isinstance(overrides, dict) else {}
    )
    # Apply the global difficulty adjustment first; a specific map-access
    # override remains the most specific setting and can replace it.
    for source in (defaults, selected_difficulty, selected):
        if not isinstance(source, dict):
            continue
        for key in POSSIBLE_REWARD_RATE_KEYS:
            value = source.get(key)
            if isinstance(value, (int, float)) and math.isfinite(value):
                rates[key] = max(0.0, min(100.0, float(value)))
    return {key: value / 100.0 for key, value in rates.items()}


def _is_secret_lair_map(static_database_path, *map_ids: str) -> bool:
    """Whether one of the selected map IDs belongs to an elemental lair."""

    from dso_server.gameplay.monster_loot_settings import map_region

    for map_id in map_ids:
        if map_id and map_region(static_database_path, map_id).casefold().startswith(
            "secretlair"
        ):
            return True
    return False


# Event progress dropped by an event map's final boss is sized by the event
# catalog (gameplay/event_system.py), not here.
EQUIPMENT_RARITIES = (
    "Common",
    "Uncommon",
    "Magic",
    "Rare",
    "Epic",
    "Unique",
    "Set",
    "Mythic",
)
ROLLED_EQUIPMENT_RARITIES = EQUIPMENT_RARITIES[:5]
FIXED_EQUIPMENT_RARITIES = EQUIPMENT_RARITIES[5:]


@dataclass(frozen=True)
class MonsterLootProfile:
    template_id: str
    monster_level: int
    rank_id: str
    rank_kind: str
    drop_chance: float
    loot_stack_size: float
    loot_list_id: str
    health_event_loot_lists: str
    andermant_drop_chance: float


@dataclass(frozen=True)
class LootItemDefinition:
    template_id: str
    item_category: str
    auto_pick_up: str
    min_socket_count: str
    max_socket_count: str
    appearance_collection: str
    slot_types: tuple[str, ...] = ()
    char_classes: tuple[str, ...] = ()
    base_enchantments: tuple[str, ...] = ()
    enchantment_specification: str = ""


@dataclass(frozen=True)
class LootEnchantmentDefinition:
    """Database-owned constraints for one concrete item enchantment."""

    template_id: str
    slot_types: frozenset[str]
    item_categories: frozenset[str]
    char_classes: frozenset[str]
    min_rarity: int
    max_rarity: int
    min_item_level: int
    max_item_level: int
    max_origin_item_level: int
    required_affinities: frozenset[str]
    provided_affinities: frozenset[str]
    probability_weight: float
    base_enchantment: bool
    min_vc_value: int
    max_vc_value: int


@dataclass(frozen=True)
class WorldLootDrop:
    item: ItemInfo
    item_category: str
    auto_pick_up: str
    # Server-only provenance: shared item templates must credit their own quest.
    quest_id: str = ""
    quest_collect_id: str = ""
    # Some event containers auto-award every rolled result, regardless of the
    # item's ordinary AutoPickUp metadata or category.
    force_auto_pickup: bool = False
    # Egg rewards should still announce themselves if the player clicks a
    # reward that could not be auto-collected (for example, a full bag).
    notify_pickup: bool = False


def quest_item_template_id(item_id: str) -> str:
    """Resolve authored quest resources to the shipped inventory template."""
    return {"k0002_cremationashes": "quest_k0002_cremationashes"}.get(item_id, item_id)


@lru_cache(maxsize=1024)
def _quest_drop_definition(static_database_path: str | Path, template_id: str):
    from dso_server.protocol.commerce_protocol import load_purchase_item_definition

    # This quest omits the prefix used by its actual item resource. Keep the
    # authored collect ID separate from the item sent to the client.
    item_id = quest_item_template_id(template_id)
    definition = load_purchase_item_definition(static_database_path, item_id)
    with sqlite3.connect(f"file:{Path(static_database_path).as_posix()}?mode=ro", uri=True) as db:
        row = db.execute("SELECT AutoPickUp FROM _Template_Item WHERE Id=?",
                         (item_id,)).fetchone()
    return definition, str(row[0] or "")


def build_quest_world_drops(
    static_database_path: str | Path,
    quest_id: str,
    template_id: str,
    amount: int,
    position: tuple[float, float, float],
) -> tuple[WorldLootDrop, ...]:
    """Build authored quest loot with provisional IDs for shared allocation."""
    from dso_server.protocol.commerce_protocol import _new_item

    definition, auto_pick_up = _quest_drop_definition(static_database_path, template_id)
    result = []
    remaining = max(0, int(amount))
    while remaining:
        stack = min(remaining, definition.max_stack_size)
        item = _new_item(definition, len(result), stack)
        item.field_100 = tuple(float(v) for v in position)
        result.append(WorldLootDrop(
            item, definition.item_category, auto_pick_up, quest_id, template_id,
        ))
        remaining -= stack
    return tuple(result)


@lru_cache(maxsize=1024)
def _map_item_spawnpoint_definition(
    static_database_path: str | Path,
    template_id: str,
):
    from dso_server.protocol.commerce_protocol import load_purchase_item_definition

    definition = load_purchase_item_definition(static_database_path, template_id)
    database_path = Path(static_database_path)
    with sqlite3.connect(
        f"file:{database_path.as_posix()}?mode=ro", uri=True,
    ) as database:
        row = database.execute(
            "SELECT AutoPickUp FROM _Template_Item WHERE Id=?",
            (template_id,),
        ).fetchone()
    return definition, str(row[0] or "") if row else ""


def build_map_item_spawnpoint_drops(
    static_database_path: str | Path,
    spawn_points,
) -> tuple[WorldLootDrop, ...]:
    """Build map-authored health-globe items for the world-loot pipeline."""
    from dso_server.protocol.commerce_protocol import _new_item

    result = []
    for point in spawn_points:
        definition, auto_pick_up = _map_item_spawnpoint_definition(
            str(static_database_path), str(point.item_template_id),
        )
        for _ in range(max(1, int(point.spawn_count))):
            item = _new_item(definition, len(result), 1)
            item.field_100 = tuple(float(value) for value in point.position)
            result.append(WorldLootDrop(
                item, definition.item_category, auto_pick_up,
            ))
    return tuple(result)


@dataclass(frozen=True)
class WorldLootGeneration:
    profile: MonsterLootProfile
    drops: tuple[WorldLootDrop, ...]
    next_item_id: int


@dataclass(frozen=True)
class EquipmentRewardRoll:
    """One concrete equipment result for a server-owned reward list."""

    template_id: str
    item_level: int
    rarity: int
    appearance: str


@dataclass(frozen=True)
class InventoryLootMutation:
    inventory: InventoryInfo
    delta: InventoryInfo
    final: InventoryInfo


@dataclass(frozen=True)
class LootReceivedMessage:
    currency_type: int
    amount: int
    item_id: int
    template_id: str
    actor_id: int


@dataclass(frozen=True)
class WorldPickupResponse:
    loot_received: LootReceivedMessage | None
    item_id: int
    notify: bool
    discard_actor_id: int
    template_id: str
    pickup_actor_id: int
    currency: CurrencyChanged | None
    inventory_states: tuple[InventoryInfo, ...]
    state_actor_ids: tuple[int, ...]
    game_currency: GameCurrencyChanged | None = None


@dataclass(frozen=True)
class StaticLootCache:
    """Immutable kill-path view of the database-owned loot tables."""

    database_path: Path
    database_revision: tuple[int, int]
    item_rows: tuple[dict[str, object], ...]
    items_by_id: dict[str, dict[str, object]]
    monster_profiles: dict[str, MonsterLootProfile]
    appearance_rows: tuple[dict[str, object], ...]
    currency_factors: dict[int, float]
    difficulty_stack_factors: dict[int, tuple[float, float]]
    difficulty_drop_factors: dict[int, tuple[float, float]]
    enchantments_by_id: dict[str, LootEnchantmentDefinition]
    random_enchantments: tuple[LootEnchantmentDefinition, ...]
    rarity_weights_by_difficulty: dict[
        int, tuple[float, float, float, float, float]
    ]
    enchantment_tiers: frozenset[int]
    standard_gems_by_rank: dict[
        str, tuple[LootItemDefinition, ...]
    ]
    tier_weights_by_difficulty: dict[
        int, tuple[tuple[int, ...], tuple[float, ...]]
    ] = field(default_factory=dict)
    base_enchantment_tier_factors: dict[int, dict[str, object]] = field(
        default_factory=dict
    )

    def gems_for_rank(self, rank: str) -> tuple[LootItemDefinition, ...]:
        """Return the gem pool for ``rank``, falling back to the best one.

        The client content authors the gem ladder past its released end: the
        top ranks exist as items with prices and icons but their base
        enchantment carries a zero modifier, so awarding them hands the player
        a gem worth ``+0``.  Those ranks are excluded when the cache is built,
        so a request above the released end returns the best real pool rather
        than nothing.
        """

        available = sorted(self.standard_gems_by_rank)
        if not available:
            return ()
        return self.standard_gems_by_rank[min(str(rank), available[-1])]

    def close(self) -> None:
        """Compatibility no-op for the former scoped database helper."""


def _open_read_only(path: Path) -> sqlite3.Connection:
    if not resident_content.is_file(path):
        raise FileNotFoundError(path)
    database = sqlite3.connect(f"file:{path.as_posix()}?mode=ro", uri=True)
    database.row_factory = sqlite3.Row
    return database


def _probability(value: object) -> float:
    return max(0.0, min(1.0, float(value or 0.0)))


def _tokens(value: object) -> tuple[str, ...]:
    """Split the generated comma/semicolon resource-list columns."""

    return tuple(
        token.strip()
        for token in re.split(r"[,;]", str(value or ""))
        if token.strip()
    )


_CLASS_ALIASES = {
    "dragonknight": frozenset({"dragonknight", "warrior"}),
    "warrior": frozenset({"dragonknight", "warrior"}),
    "spellweaver": frozenset({"spellweaver", "mage"}),
    "mage": frozenset({"spellweaver", "mage"}),
    "ranger": frozenset({"ranger"}),
    "steammechanic": frozenset({"steammechanic", "dwarf"}),
    "dwarf": frozenset({"steammechanic", "dwarf"}),
}
_CLASS_ID_MARKERS = frozenset(
    alias
    for aliases in _CLASS_ALIASES.values()
    for alias in aliases
)


def _class_aliases(class_name: str) -> frozenset[str]:
    canonical = str(class_name).casefold()
    return _CLASS_ALIASES.get(canonical, frozenset({canonical}))


def item_matches_character_class(row: dict, class_name: str) -> bool:
    """Reject equipment tagged for another class, including ID-only tags."""

    aliases = _class_aliases(class_name)
    declared_classes = {
        value.casefold() for value in _tokens(row.get("CharClass"))
    }
    if declared_classes and not declared_classes.intersection(aliases):
        return False
    if str(row.get("SlotType") or "").strip():
        template_class_markers = set(
            re.split(r"[^a-z0-9]+", str(row.get("Id") or "").casefold())
        ).intersection(_CLASS_ID_MARKERS)
        if (
            template_class_markers
            and not template_class_markers.intersection(aliases)
        ):
            return False
    return True


def _resource_ids(value: object) -> tuple[str, ...]:
    return tuple(
        token.strip()
        for token in str(value or "").split(";")
        if token.strip()
    )


def _modifier_amounts(value: object) -> tuple[float, ...]:
    """Read the amounts out of a ``Kind:amount,mode[,tags]`` modifier list."""

    amounts = []
    for entry in str(value or "").split(";"):
        _kind, separator, arguments = entry.strip().partition(":")
        if not separator:
            continue
        try:
            amounts.append(float(arguments.split(",")[0]))
        except ValueError:
            continue
    return tuple(amounts)


def _zero_value_enchantment_ids(
    database: sqlite3.Connection,
) -> frozenset[str]:
    """Enchantments whose every modifier grants exactly nothing."""

    return frozenset(
        str(row["Id"])
        for row in database.execute(
            "SELECT Id, Modifiers FROM _Template_Enchantment"
        )
        if not any(_modifier_amounts(row["Modifiers"]))
    )


def _rarity_index(value: object, default: int) -> int:
    try:
        return EQUIPMENT_RARITIES.index(str(value))
    except ValueError:
        return default


def _positive_level(value: object, default: int) -> int:
    if value is None:
        return default
    try:
        return max(0, int(value))
    except (TypeError, ValueError):
        return default


def _load_monster_ranks(
    database: sqlite3.Connection,
) -> dict[str, dict[str, object]]:
    """Rank rows keyed by whatever ``_Template_Monster.Rank`` refers to.

    The two content generations disagree about what a rank *is*. The current one
    normalises it: ``_Template_Monster.Rank`` is a foreign key such as
    ``'Rank_champion'`` into ``_Template_MonsterRanks.Id``, and the kind itself
    lives in a ``Rank`` column on that row. The legacy build keeps the kind on
    the monster -- ``Rank`` is plainly ``'champion'`` -- and uses
    ``_Template_MonsterRanks`` only to override loot for the few kinds that need
    it, so it holds a single row where the current one holds twenty.

    Reading the legacy table as-is would therefore resolve one rank and drop
    every monster of the other six kinds from the loot tables. So when the
    ``Rank`` column is absent, the lookup is rebuilt from the kinds the monsters
    actually use, with the sparse override row merged in where one exists.
    """

    if compat.has_columns(database, "_Template_MonsterRanks", "Rank"):
        return {
            str(row["Id"]): dict(row)
            for row in database.execute(
                """
                SELECT Id, Rank, Loot, HealthEventLootLists
                FROM _Template_MonsterRanks
                """
            ).fetchall()
        }

    overrides = {
        str(row["Id"]): dict(row)
        for row in database.execute(
            """
            SELECT Id, Loot, HealthEventLootLists
            FROM _Template_MonsterRanks
            """
        ).fetchall()
    }
    ranks: dict[str, dict[str, object]] = {}
    for row in database.execute(
        "SELECT DISTINCT Rank FROM _Template_Monster"
    ).fetchall():
        kind = str(row["Rank"] or "").strip()
        if not kind:
            continue
        override = overrides.get(kind, {})
        ranks[kind] = {
            "Id": kind,
            "Rank": kind,
            "Loot": override.get("Loot") or "",
            "HealthEventLootLists": (
                override.get("HealthEventLootLists") or ""
            ),
        }
    return ranks


@lru_cache(maxsize=4)
def _load_static_loot_cache(
    database_path: str, modified_ns: int, file_size: int
) -> StaticLootCache:
    """Load every kill-path table exactly once per database revision."""

    path = Path(database_path)
    database = _open_read_only(path)
    try:
        item_rows = tuple(
            dict(row)
            for row in database.execute(
                "SELECT * FROM _Template_Item"
            ).fetchall()
        )
        ranks = _load_monster_ranks(database)
        monster_profiles: dict[str, MonsterLootProfile] = {}
        monsters = database.execute(
            """
            SELECT Id, CharLevel, Rank, DropChance, LootStackSize, Loot,
                   HealthEventLootLists, PrivilegedLootDropChance
            FROM _Template_Monster
            """
        ).fetchall()
        for raw_monster in monsters:
            monster = dict(raw_monster)
            rank = ranks.get(str(monster["Rank"]))
            if rank is None:
                continue
            template_id = str(monster["Id"])
            monster_profiles[template_id] = MonsterLootProfile(
                template_id=template_id,
                monster_level=max(1, int(monster["CharLevel"] or 1)),
                rank_id=str(rank["Id"]),
                rank_kind=str(rank["Rank"] or "monster").lower(),
                drop_chance=_probability(monster["DropChance"]),
                loot_stack_size=max(
                    0.0, float(monster["LootStackSize"] or 0.0)
                ),
                loot_list_id=str(monster["Loot"] or rank["Loot"] or ""),
                health_event_loot_lists=str(
                    monster["HealthEventLootLists"]
                    or rank["HealthEventLootLists"]
                    or ""
                ),
                andermant_drop_chance=_probability(
                    monster["PrivilegedLootDropChance"]
                ),
            )
        # Region marks event skins (christmas weapons: e_chr); the legacy
        # build has no such column.
        appearance_region = (
            "Region"
            if "Region" in {
                str(row[1]) for row in database.execute(
                    "PRAGMA table_info(_Template_ItemAppearance)"
                )
            }
            else "'' AS Region"
        )
        appearance_rows = tuple(
            dict(row)
            for row in database.execute(
                f"""
                SELECT Id, AppearanceCollection, MinLevel, MaxLevel, Rarity,
                       {appearance_region}
                FROM _Template_ItemAppearance
                """
            ).fetchall()
        )
        # The legacy build pivots this table: instead of one LevelFactor per
        # LevelDifference row, it carries LevelFactor1..LevelFactor60, one per
        # character level. Collapsing that to the current shape would mean
        # picking a level arbitrarily, so the factors are left empty and the
        # real-currency scaling falls back to its neutral default.
        currency_factors = {}
        if compat.has_columns(
            database, "_Template_RealCurrencyGain", "LevelFactor"
        ):
            currency_factors = {
                int(row["LevelDifference"]): float(row["LevelFactor"])
                for row in database.execute(
                    """
                    SELECT LevelDifference, LevelFactor
                    FROM _Template_RealCurrencyGain
                    """
                ).fetchall()
                if row["LevelFactor"] is not None
            }
        difficulty_stack_factors = {
            int(row["Id"]): (
                max(0.0, float(row["VCStackSize"] or 1.0)),
                max(0.0, float(row["RCStackSize"] or 1.0)),
            )
            for row in database.execute(
                """
                SELECT Id, VCStackSize, RCStackSize
                FROM _Template_DifficultyFactors
                """
            ).fetchall()
        }
        difficulty_drop_factors = {}
        if compat.has_columns(
            database,
            "_Template_DifficultyFactors",
            "ChanceMultiplier",
            "PrivilegedLootDrop",
        ):
            difficulty_drop_factors = {
                int(row["Id"]): (
                    max(
                        0.0,
                        float(
                            row["ChanceMultiplier"]
                            if row["ChanceMultiplier"] is not None else 1.0
                        ),
                    ),
                    max(
                        0.0,
                        float(
                            row["PrivilegedLootDrop"]
                            if row["PrivilegedLootDrop"] is not None else 1.0
                        ),
                    ),
                )
                for row in database.execute(
                    "SELECT Id, ChanceMultiplier, PrivilegedLootDrop "
                    "FROM _Template_DifficultyFactors"
                ).fetchall()
            }
        enchantments = {}
        # The legacy build has no enchantment-affinity columns; the helpers
        # below already read an absent value as "no affinity".
        enchantment_columns = compat.projection(
            database,
            "_Template_Enchantment",
            (
                "Id", "SlotType", "ItemCategory", "CharClass",
                "MinItemRarity", "MaxItemRarity", "MinItemLevel",
                "MaxItemLevel", "MaxOriginItemLevel",
                "RequiresEnchantmentAffinity",
                "ProvidesEnchantmentAffinity",
                "ProbabilityWeighting", "BaseEnchantment",
                "MinVCValue", "MaxVCValue",
            ),
        )
        for row in database.execute(
            f"SELECT {enchantment_columns} FROM _Template_Enchantment"
        ):
            definition = LootEnchantmentDefinition(
                template_id=str(row["Id"]),
                slot_types=frozenset(
                    token.casefold() for token in _tokens(row["SlotType"])
                ),
                item_categories=frozenset(
                    token.casefold()
                    for token in _tokens(row["ItemCategory"])
                ),
                char_classes=frozenset(
                    token.casefold() for token in _tokens(row["CharClass"])
                ),
                min_rarity=_rarity_index(row["MinItemRarity"], 0),
                max_rarity=_rarity_index(
                    row["MaxItemRarity"],
                    len(EQUIPMENT_RARITIES) - 1,
                ),
                min_item_level=_positive_level(row["MinItemLevel"], 0),
                max_item_level=_positive_level(row["MaxItemLevel"], 10_000),
                max_origin_item_level=_positive_level(
                    row["MaxOriginItemLevel"], 10_000
                ),
                required_affinities=frozenset(
                    token.casefold()
                    for token in _tokens(
                        row["RequiresEnchantmentAffinity"]
                    )
                ),
                provided_affinities=frozenset(
                    token.casefold()
                    for token in _tokens(
                        row["ProvidesEnchantmentAffinity"]
                    )
                ),
                probability_weight=max(
                    0.0, float(row["ProbabilityWeighting"] or 0.0)
                ),
                base_enchantment=bool(row["BaseEnchantment"]),
                min_vc_value=max(0, int(row["MinVCValue"] or 0)),
                max_vc_value=max(0, int(row["MaxVCValue"] or 0)),
            )
            enchantments[definition.template_id] = definition
        random_enchantments = tuple(
            definition
            for definition in enchantments.values()
            if (
                not definition.base_enchantment
                and definition.probability_weight > 0.0
            )
        )
        # Newer clients store rarity percentages directly in MapDifficulty.
        DEFAULT_MAP_DIFFICULTY_RARITY_WEIGHTS = {
            0: (39.0, 38.0, 19.0, 4.0, 0.0),   # Normal
            1: (6.0, 58.0, 29.0, 6.0, 1.0),    # Painful
            2: (2.0, 55.0, 34.0, 8.0, 1.0),    # Excruciating
            3: (1.0, 44.0, 44.0, 10.0, 1.0),   # Fatal
            4: (0.0, 32.0, 53.0, 13.0, 2.0),   # Infernal I
            5: (0.0, 20.0, 55.0, 20.0, 5.0),   # Infernal II
            6: (0.0, 15.0, 50.0, 25.0, 10.0),  # Infernal III
        }
        rarity_weights_by_difficulty = {}
        difficulty_rows = ()
        if compat.table_exists(database, "_Template_MapDifficulty"):
            difficulty_rows = database.execute(
                """
                SELECT Id, Uncommon, Magic, Rare, Epic
                FROM _Template_MapDifficulty
                """
            ).fetchall()
        for row in difficulty_rows:
            uncommon = max(0.0, float(row["Uncommon"] or 0.0))
            magic = max(0.0, float(row["Magic"] or 0.0))
            rare = max(0.0, float(row["Rare"] or 0.0))
            epic = max(0.0, float(row["Epic"] or 0.0))
            common = max(0.0, 100.0 - uncommon - magic - rare - epic)
            rarity_weights_by_difficulty[int(row["Id"])] = (
                common,
                uncommon,
                magic,
                rare,
                epic,
            )
        for diff_id, def_weights in DEFAULT_MAP_DIFFICULTY_RARITY_WEIGHTS.items():
            if diff_id not in rarity_weights_by_difficulty:
                rarity_weights_by_difficulty[diff_id] = def_weights
        tier_weights_by_difficulty: dict[
            int, tuple[tuple[int, ...], tuple[float, ...]]
        ] = {}
        if compat.table_exists(database, "_Template_DifficultyFactors"):
            factor_columns = compat.columns(database, "_Template_DifficultyFactors")
            tier_column_pairs = tuple(
                (tier, f"DropChanceTier{tier}")
                for tier in range(1, 11)
                if f"DropChanceTier{tier}" in factor_columns
            )
            if tier_column_pairs and "Id" in factor_columns:
                selected_tier_cols = ", ".join(
                    f'COALESCE("{col_name}", 0)' for _, col_name in tier_column_pairs
                )
                for row in database.execute(
                    f'SELECT Id, {selected_tier_cols} FROM _Template_DifficultyFactors'
                ).fetchall():
                    diff_id = int(row[0])
                    row_tiers = []
                    row_weights = []
                    for (tier, _), raw_w in zip(tier_column_pairs, row[1:]):
                        w = max(0.0, float(raw_w or 0.0))
                        if w > 0.0:
                            row_tiers.append(tier)
                            row_weights.append(w)
                    if row_tiers and sum(row_weights) > 0.0:
                        tier_weights_by_difficulty[diff_id] = (
                            tuple(row_tiers),
                            tuple(row_weights),
                        )
        enchantment_tiers = frozenset(
            int(row["Tier"])
            for row in database.execute(
                "SELECT Tier FROM _Template_EnchantmentTiers"
            )
        )
        base_tier_table = (
            "_Template_EnchantmentBaseTiers"
            if compat.table_exists(database, "_Template_EnchantmentBaseTiers")
            else "_Template_EnchantmentTiers"
        )
        base_enchantment_tier_factors = {
            int(row["Tier"]): dict(row)
            for row in database.execute(f'SELECT * FROM "{base_tier_table}"')
        }
        standard_gems_by_rank: dict[str, list[LootItemDefinition]] = {}
        standard_gem_pattern = re.compile(
            r"^gem_(?:amethyst|cyanit|diamond|onyx|ruby)_([a-s])$",
            re.IGNORECASE,
        )
        zero_value_enchantments = _zero_value_enchantment_ids(database)
        for row in item_rows:
            match = standard_gem_pattern.fullmatch(str(row.get("Id") or ""))
            if (
                match is None
                or str(row.get("ItemCategory") or "").casefold()
                != "equipmentgem"
                or int(row.get("Obsolete") or 0) != 0
                or int(row.get("OnlyActiveDuringEvent") or 0) != 0
                or bool(str(row.get("ActiveEvents") or ""))
            ):
                continue
            # The ladder's unreleased top ranks are authored as ordinary items
            # whose base enchantment grants nothing.  Dropping one shows the
            # player a gem reading ``+0``, so those ranks never enter the pool.
            base_enchantments = _resource_ids(row.get("BaseEnchantments"))
            if base_enchantments and all(
                enchantment_id in zero_value_enchantments
                for enchantment_id in base_enchantments
            ):
                continue
            standard_gems_by_rank.setdefault(
                match.group(1).casefold(), []
            ).append(
                LootItemDefinition(
                    template_id=str(row["Id"]),
                    item_category="EquipmentGem",
                    auto_pick_up=str(row.get("AutoPickUp") or "None"),
                    min_socket_count="0",
                    max_socket_count="0",
                    appearance_collection="",
                )
            )
    finally:
        database.close()
    return StaticLootCache(
        database_path=path,
        database_revision=(int(modified_ns), int(file_size)),
        item_rows=item_rows,
        items_by_id={str(row["Id"]): row for row in item_rows},
        monster_profiles=monster_profiles,
        appearance_rows=appearance_rows,
        currency_factors=currency_factors,
        difficulty_stack_factors=difficulty_stack_factors,
        difficulty_drop_factors=difficulty_drop_factors,
        enchantments_by_id=enchantments,
        random_enchantments=random_enchantments,
        rarity_weights_by_difficulty=rarity_weights_by_difficulty,
        enchantment_tiers=enchantment_tiers,
        standard_gems_by_rank={
            rank: tuple(sorted(values, key=lambda value: value.template_id))
            for rank, values in standard_gems_by_rank.items()
        },
        tier_weights_by_difficulty=tier_weights_by_difficulty,
        base_enchantment_tier_factors=base_enchantment_tier_factors,
    )


def prime_world_loot_cache(
    static_database_path: str | Path,
) -> StaticLootCache:
    """Return the process cache, invalidated when the DB file changes."""

    path = _resolved_loot_database_path(str(static_database_path))
    stat = resident_content.stat(path)
    return _load_static_loot_cache(
        str(path), int(stat.st_mtime_ns), int(stat.st_size)
    )


@lru_cache(maxsize=8)
def _resolved_loot_database_path(database_path: str) -> Path:
    """Canonicalize the immutable game DB path once per process.

    Revision checks remain in ``prime_world_loot_cache``. Only the expensive
    Windows path resolution is cached, which keeps monster-death loot work
    from contending with projectile and monster simulation callbacks.
    """

    return resident_content.resolved(database_path)


def load_monster_loot_profile(
    static_database_path: str | Path, template_id: str
) -> MonsterLootProfile:
    """Resolve monster overrides and inherited rank loot identifiers."""

    try:
        return prime_world_loot_cache(
            static_database_path
        ).monster_profiles[str(template_id)]
    except KeyError as exc:
        raise ValueError(
            f"unknown monster template {template_id!r}"
        ) from exc


def _threshold_value(specification: str, level: int) -> int:
    result = 0
    for raw_entry in str(specification or "0").split(","):
        entry = raw_entry.strip()
        if not entry:
            continue
        threshold, separator, raw_value = entry.partition(":")
        try:
            if separator:
                if level >= int(threshold):
                    result = int(raw_value)
            else:
                result = int(entry)
        except ValueError as exc:
            raise ValueError(f"invalid level threshold {entry!r}") from exc
    return max(0, result)


def _context_item_level(
    database: StaticLootCache,
    definition: LootItemDefinition,
    context_level: int,
) -> int:
    '''Resolve database-owned level scaling for generated equipment.'''

    desired = max(1, int(context_level))
    if not definition.slot_types:
        return desired
    row = database.items_by_id.get(definition.template_id, {})
    minimum = max(1, int(row.get('MinDropLevel') or 1))
    maximum = max(minimum, int(row.get('MaxDropLevel') or desired))
    if str(row.get('ItemLevelScalingType') or '').casefold() == 'noscaling':
        desired = max(1, int(row.get('RequiredLevel') or desired))
    return min(maximum, max(minimum, desired))


def _loot_cache_key(
    database: StaticLootCache,
) -> tuple[str, int, int]:
    """Return the immutable database identity used by query caches."""

    modified_ns, file_size = database.database_revision
    return str(database.database_path), int(modified_ns), int(file_size)


def _eligible_equipment_uncached(
    database: StaticLootCache, class_name: str, item_level: int
) -> tuple[LootItemDefinition, ...]:
    class_aliases = _class_aliases(class_name)
    prefixes = tuple(
        [f"{a}_base_" for a in class_aliases]
        + [f"{a}_basic_" for a in class_aliases]
        + ["all_base_", "all_basic_"]
    )
    rows = sorted(
        (
            row for row in database.item_rows
            if (
                not str(row.get("IconConfiguration") or "")
                or str(row.get("IconConfiguration") or "") == "item_equipment_base"
            )
            and bool(str(row.get("SlotType") or ""))
            and str(row.get("DefaultRarity") or "") == "Common"
            and str(row.get("Rank") or "") in {"None", ""}
            and int(row.get("Obsolete") or 0) == 0
            and int(row.get("OnlyActiveDuringEvent") or 0) == 0
            and not str(row.get("ActiveEvents") or "")
            and row.get("MinDropLevel") is not None
            and int(row["MinDropLevel"]) <= item_level
            and row.get("MaxDropLevel") is not None
            and int(row["MaxDropLevel"]) >= item_level
            and item_matches_character_class(row, class_name)
            and any(str(row.get("Id") or "").casefold().startswith(p) for p in prefixes)
            and not str(row.get("Id") or "").endswith("_crafted")
        ),
        key=lambda row: str(row["Id"]),
    )
    return tuple(
        LootItemDefinition(
            template_id=str(row["Id"]),
            item_category=str(row["ItemCategory"] or ""),
            auto_pick_up=str(row["AutoPickUp"] or "None"),
            min_socket_count=str(row["MinSocketCount"] or "0"),
            max_socket_count=str(row["MaxSocketCount"] or "0"),
            appearance_collection=str(row["AppearanceCollection"] or ""),
            slot_types=_tokens(row["SlotType"]),
            char_classes=_tokens(row["CharClass"]),
            base_enchantments=_resource_ids(row["BaseEnchantments"]),
            enchantment_specification=str(row["Enchantments"] or ""),
        )
        for row in rows
    )


@lru_cache(maxsize=1024)
def _eligible_equipment_cached(
    database_path: str,
    modified_ns: int,
    file_size: int,
    class_name: str,
    item_level: int,
) -> tuple[LootItemDefinition, ...]:
    database = _load_static_loot_cache(
        database_path, int(modified_ns), int(file_size)
    )
    return _eligible_equipment_uncached(
        database, str(class_name), int(item_level)
    )


def _eligible_equipment(
    database: StaticLootCache, class_name: str, item_level: int
) -> tuple[LootItemDefinition, ...]:
    return _eligible_equipment_cached(
        *_loot_cache_key(database), str(class_name), int(item_level)
    )


def _eligible_fixed_rarity_equipment_uncached(
    database: StaticLootCache,
    class_name: str,
    item_level: int,
    rarity: str,
) -> tuple[LootItemDefinition, ...]:
    """Return client-defined Unique/Set/Mythic templates for test drops."""

    if rarity not in FIXED_EQUIPMENT_RARITIES:
        raise ValueError(f"{rarity!r} is not a fixed equipment rarity")
    class_aliases = _class_aliases(class_name)
    rows = sorted(
        (
            row for row in database.item_rows
            if bool(str(row.get("SlotType") or ""))
            and str(row.get("DefaultRarity") or "") == rarity
            and (
                not str(row.get("IconConfiguration") or "")
                or str(row.get("IconConfiguration") or "") in {
                    "item_equipment_unique",
                    "item_equipment_set",
                    "item_equipment_mythic",
                }
            )
            and str(row.get("Rank") or "") in {"None", ""}
            and int(row.get("Obsolete") or 0) == 0
            and int(row.get("OnlyActiveDuringEvent") or 0) == 0
            and not str(row.get("ActiveEvents") or "")
            and row.get("MinDropLevel") is not None
            and int(row["MinDropLevel"]) <= item_level
            and row.get("MaxDropLevel") is not None
            and int(row["MaxDropLevel"]) >= item_level
            and item_matches_character_class(row, class_name)
        ),
        key=lambda row: str(row["Id"]),
    )
    return tuple(
        LootItemDefinition(
            template_id=str(row["Id"]),
            item_category=str(row["ItemCategory"] or ""),
            auto_pick_up=str(row["AutoPickUp"] or "None"),
            min_socket_count=str(row["MinSocketCount"] or "0"),
            max_socket_count=str(row["MaxSocketCount"] or "0"),
            appearance_collection=str(row["AppearanceCollection"] or ""),
            slot_types=_tokens(row["SlotType"]),
            char_classes=_tokens(row["CharClass"]),
            base_enchantments=_resource_ids(row["BaseEnchantments"]),
            enchantment_specification=str(row["Enchantments"] or ""),
        )
        for row in rows
    )


@lru_cache(maxsize=2048)
def _eligible_fixed_rarity_equipment_cached(
    database_path: str,
    modified_ns: int,
    file_size: int,
    class_name: str,
    item_level: int,
    rarity: str,
) -> tuple[LootItemDefinition, ...]:
    database = _load_static_loot_cache(
        database_path, int(modified_ns), int(file_size)
    )
    return _eligible_fixed_rarity_equipment_uncached(
        database, str(class_name), int(item_level), str(rarity)
    )


def _eligible_fixed_rarity_equipment(
    database: StaticLootCache,
    class_name: str,
    item_level: int,
    rarity: str,
) -> tuple[LootItemDefinition, ...]:
    return _eligible_fixed_rarity_equipment_cached(
        *_loot_cache_key(database),
        str(class_name),
        int(item_level),
        str(rarity),
    )


def _appearance_candidates_uncached(
    database: StaticLootCache,
    collection: str,
    item_level: int,
    *,
    rarity: str = "Common",
) -> tuple[str, ...]:
    if not collection:
        return ()
    rows = sorted(
        (
            row for row in database.appearance_rows
            if str(row.get("AppearanceCollection") or "") == collection
            and int(row.get("MinLevel") or 0) <= item_level
            and int(row.get("MaxLevel") or 0) >= item_level
            and (
                not str(row.get("Rarity") or "")
                or rarity in str(row.get("Rarity") or "")
            )
        ),
        key=lambda row: str(row["Id"]),
    )
    # Numeric appearances are the ordinary base set.  The same collection
    # also contains event/PW/ghost skins, which a generic MAIN loot roll must
    # not silently grant.
    return tuple(
        str(row["Id"]) for row in rows
        if re.fullmatch(r".*_\d{2}", str(row["Id"]))
    )


@lru_cache(maxsize=4096)
def _appearance_candidates_cached(
    database_path: str,
    modified_ns: int,
    file_size: int,
    collection: str,
    item_level: int,
    rarity: str,
) -> tuple[str, ...]:
    database = _load_static_loot_cache(
        database_path, int(modified_ns), int(file_size)
    )
    return _appearance_candidates_uncached(
        database,
        str(collection),
        int(item_level),
        rarity=str(rarity),
    )


def _appearance(
    database: StaticLootCache,
    collection: str,
    item_level: int,
    rng: random.Random,
    *,
    rarity: str = "Common",
    drop_region: str = "",
) -> str:
    if not collection:
        return ""
    region = str(drop_region).strip().casefold()
    if region:
        candidates = _regional_appearance_candidates(
            database, collection, item_level, rarity, region,
        )
        return str(rng.choice(candidates)) if candidates else ""
    candidates = _appearance_candidates_cached(
        *_loot_cache_key(database),
        str(collection),
        int(item_level),
        str(rarity),
    )
    return str(rng.choice(candidates)) if candidates else ""


def _roll_item_tier(
    database: StaticLootCache,
    map_difficulty: int,
    rng: random.Random,
) -> int:
    """Roll an equipment crafting tier from _Template_DifficultyFactors."""
    diff_key = int(map_difficulty)
    if diff_key <= 0:
        return 0
    if not database.tier_weights_by_difficulty:
        return diff_key if diff_key in database.enchantment_tiers else 0

    tier_info = database.tier_weights_by_difficulty.get(diff_key)
    if tier_info is None and database.tier_weights_by_difficulty:
        max_diff = max(database.tier_weights_by_difficulty.keys(), default=0)
        if diff_key >= max_diff and max_diff > 0:
            tier_info = database.tier_weights_by_difficulty.get(max_diff)

    if not tier_info:
        return diff_key if diff_key in database.enchantment_tiers else 0

    tiers, weights = tier_info
    if sum(weights) <= 0.0:
        return 0
    return int(rng.choices(tiers, weights=weights, k=1)[0])


def _roll_equipment_rarity(
    database: StaticLootCache,
    map_difficulty: int,
    rng: random.Random,
    rarity_weights: tuple[float, float, float, float, float] | None = None,
) -> int:
    """Roll the five ordinary rarities from MapDifficulty percentages."""

    if rarity_weights is not None and len(rarity_weights) == 5 and sum(rarity_weights) > 0.0:
        weights = rarity_weights
    else:
        weights = database.rarity_weights_by_difficulty.get(
            int(map_difficulty),
            database.rarity_weights_by_difficulty.get(
                0, (100.0, 0.0, 0.0, 0.0, 0.0)
            ),
        )
    if sum(weights) <= 0.0:
        return 0
    return int(rng.choices(range(len(weights)), weights=weights, k=1)[0])


def roll_equipment_reward(
    static_database_path: str | Path,
    *,
    class_name: str,
    item_level: int,
    rarity: str,
    slot_types: tuple[str, ...] = (),
    rng: random.Random | None = None,
    appearance_region: str = "",
    drop_region: tuple[str, ...] = (),
) -> EquipmentRewardRoll:
    """Roll one authored equipment template for a chest or similar reward.

    Ordinary rarity boxes use the same common base templates as monster loot
    and override the concrete item's rarity. Unique/set/mythic rewards keep
    their authored templates. Optional slot filters are matched against the
    database ``SlotType`` column rather than inferred from item names.

    ``appearance_region`` asks for an event skin instead of a base one: only
    templates whose appearance collection has a skin of that Region (the
    christmas ``*_christmas`` weapon skins are region ``e_chr``) are rolled,
    and the item wears that skin.

    ``drop_region`` keeps ordinary equipment in its authored region pool and
    selects one of that region's level- and rarity-eligible appearances.
    """

    if rarity not in EQUIPMENT_RARITIES:
        raise ValueError(f"unknown equipment rarity {rarity!r}")
    generator = rng if rng is not None else random.Random()
    database = prime_world_loot_cache(static_database_path)
    if rarity in ROLLED_EQUIPMENT_RARITIES:
        candidates = _eligible_equipment(
            database, str(class_name), max(1, int(item_level))
        )
    else:
        candidates = _eligible_fixed_rarity_equipment(
            database,
            str(class_name),
            max(1, int(item_level)),
            rarity,
        )
    drop_regions = frozenset(
        str(value).strip().casefold()
        for value in drop_region if str(value).strip()
    )
    regional_appearances = {}
    if drop_regions:
        regional_appearances = {
            candidate.template_id: _drop_region_appearances(
                database,
                candidate.appearance_collection,
                max(1, int(item_level)),
                rarity,
                drop_regions,
            )
            for candidate in candidates
        }
        regional_candidates = tuple(
            candidate for candidate in candidates
            if regional_appearances[candidate.template_id]
        )
        # Some old event item classes have no regional appearance rows. Keep
        # their standard equipment roll alive, while using regional templates
        # whenever the static database provides them.
        if regional_candidates:
            candidates = regional_candidates
    wanted_slots = {
        str(value).casefold() for value in slot_types if str(value)
    }
    if wanted_slots:
        candidates = tuple(
            candidate
            for candidate in candidates
            if wanted_slots.intersection(
                slot.casefold() for slot in candidate.slot_types
            )
        )
    region = str(appearance_region).strip().casefold()
    if region:
        candidates = tuple(
            candidate for candidate in candidates
            if _region_appearances(
                database, candidate.appearance_collection,
                max(1, int(item_level)), rarity, region,
            )
        )
    if not candidates:
        suffix = (
            f" in slots {tuple(slot_types)!r}" if wanted_slots else ""
        ) + (f" with a {region!r} skin" if region else "")
        raise ValueError(
            f"no eligible {rarity} equipment for {class_name!r} at "
            f"level {item_level}{suffix}"
        )
    definition = generator.choice(candidates)
    resolved_level = _context_item_level(
        database, definition, max(1, int(item_level))
    )
    if region:
        skins = _region_appearances(
            database, definition.appearance_collection, resolved_level,
            rarity, region,
        ) or _region_appearances(
            database, definition.appearance_collection,
            max(1, int(item_level)), rarity, region,
        )
        appearance = generator.choice(skins)
    elif drop_regions and regional_appearances.get(definition.template_id):
        appearance = generator.choice(
            regional_appearances[definition.template_id],
        )
    else:
        appearance = _appearance(
            database,
            definition.appearance_collection,
            resolved_level,
            generator,
            rarity=rarity,
        )
    return EquipmentRewardRoll(
        definition.template_id,
        resolved_level,
        EQUIPMENT_RARITIES.index(rarity),
        appearance,
    )


def _region_appearances(
    database: StaticLootCache,
    collection: str,
    item_level: int,
    rarity: str,
    region: str,
) -> tuple[str, ...]:
    """Event skins of ``collection`` belonging to ``region``.

    Base skins (``*_NN``) list the regions they drop in too, so an event skin
    is a non-numbered one tagged with the region (``*_christmas``: e_chr).
    """

    if not collection:
        return ()
    return tuple(sorted(
        str(row["Id"]) for row in database.appearance_rows
        if str(row.get("AppearanceCollection") or "") == collection
        and not re.fullmatch(r".*_\d{2}", str(row["Id"]))
        and int(row.get("MinLevel") or 0) <= item_level
        and int(row.get("MaxLevel") or 0) >= item_level
        and (
            not str(row.get("Rarity") or "")
            or rarity in str(row.get("Rarity") or "")
        )
        and region in {
            token.strip().casefold()
            for token in str(row.get("Region") or "").split(";")
        }
    ))


def _drop_region_appearances(
    database: StaticLootCache,
    collection: str,
    item_level: int,
    rarity: str,
    regions: frozenset[str],
) -> tuple[str, ...]:
    """Return level- and rarity-eligible visuals authored for these regions."""

    if not collection or not regions:
        return ()
    return tuple(sorted(
        str(row["Id"]) for row in database.appearance_rows
        if str(row.get("AppearanceCollection") or "") == collection
        and int(row.get("MinLevel") or 0) <= item_level
        and int(row.get("MaxLevel") or 0) >= item_level
        and (
            not str(row.get("Rarity") or "")
            or rarity in str(row.get("Rarity") or "")
        )
        and regions.intersection(
            token.strip().casefold()
            for token in str(row.get("Region") or "").split(";")
        )
    ))


@lru_cache(maxsize=4096)
def _drop_region_appearances_cached(
    database_path: str,
    modified_ns: int,
    file_size: int,
    collection: str,
    item_level: int,
    rarity: str,
    region: str,
) -> tuple[str, ...]:
    database = _load_static_loot_cache(
        database_path, int(modified_ns), int(file_size)
    )
    return _drop_region_appearances(
        database,
        str(collection),
        int(item_level),
        str(rarity),
        frozenset((str(region).casefold(),)),
    )


def _regional_appearance_candidates(
    database: StaticLootCache,
    collection: str,
    item_level: int,
    rarity: str,
    region: str,
) -> tuple[str, ...]:
    # Generic monster loot may use the location's numbered base style, but
    # must keep event, Parallel World, ghost and other special skins gated.
    return tuple(
        appearance_id
        for appearance_id in _drop_region_appearances_cached(
            *_loot_cache_key(database),
            str(collection),
            int(item_level),
            str(rarity),
            str(region).casefold(),
        )
        if re.fullmatch(r".*_\d{2}", appearance_id)
    )


def _equipment_with_regional_appearance(
    database: StaticLootCache,
    candidates,
    *,
    item_level: int,
    region: str,
) -> tuple[LootItemDefinition, ...]:
    candidates = tuple(candidates)
    if not region or not candidates:
        return candidates
    regional = tuple(
        candidate for candidate in candidates
        if _regional_appearance_candidates(
            database,
            candidate.appearance_collection,
            item_level,
            "Common",
            region,
        )
    )
    # Keep the existing pool on maps/slots with no authored regional skins.
    return regional or candidates


@lru_cache(maxsize=512)
def _map_appearance_region_cached(
    database_path: str,
    modified_ns: int,
    file_size: int,
    map_id: str,
    map_access_id: str,
) -> str:
    del modified_ns, file_size
    candidates = {
        str(candidate).strip().casefold()
        for candidate in (map_id, map_access_id)
        if candidate
    }
    if candidates.intersection(TUTORIAL_LOOT_MAP_IDS):
        return TUTORIAL_APPEARANCE_REGION.casefold()
    from dso_server.gameplay.monster_loot_settings import map_region

    for candidate in (map_access_id, map_id):
        if candidate:
            region = map_region(database_path, candidate)
            if region:
                return str(region).strip().casefold()
    return ""


def _map_appearance_region(
    database: StaticLootCache,
    map_id: str,
    map_access_id: str,
) -> str:
    modified_ns, file_size = database.database_revision
    return _map_appearance_region_cached(
        str(database.database_path),
        int(modified_ns),
        int(file_size),
        str(map_id),
        str(map_access_id),
    )


def _provided_affinities(
    database: StaticLootCache,
    definition: LootItemDefinition,
) -> frozenset[str]:
    result = set()
    for enchantment_id in definition.base_enchantments:
        enchantment = database.enchantments_by_id.get(enchantment_id)
        if enchantment is not None:
            result.update(enchantment.provided_affinities)
    # The old generic weapon rows intentionally have no slot/category
    # columns and use the universal weapon affinity instead.
    if definition.item_category.casefold() == "weapon":
        result.add("general")
    return frozenset(result)


def _generic_weapon_candidate_matches(
    enchantment: LootEnchantmentDefinition,
    definition: LootItemDefinition,
) -> bool:
    identifier = enchantment.template_id.casefold()
    slots = {slot.casefold() for slot in definition.slot_types}
    two_handed = {"righthandslot", "lefthandslot"}.issubset(slots)
    if identifier.startswith("1h_weapon_") or "_1h_weapon_" in identifier:
        return definition.item_category.casefold() == "weapon" and not two_handed
    if identifier.startswith("2h_weapon_") or "_2h_weapon_" in identifier:
        return definition.item_category.casefold() == "weapon" and two_handed
    if (
        not enchantment.slot_types
        and not enchantment.item_categories
        and enchantment.required_affinities == frozenset(("general",))
    ):
        return definition.item_category.casefold() == "weapon"
    return True


def _random_enchantments_for_equipment(
    database: StaticLootCache,
    definition: LootItemDefinition,
    *,
    class_name: str,
) -> tuple[LootEnchantmentDefinition, ...]:
    slots = {slot.casefold() for slot in definition.slot_types}
    item_category = definition.item_category.casefold()
    character_class = str(class_name).casefold()
    affinities = _provided_affinities(database, definition)
    result = []
    for enchantment in database.random_enchantments:
        if enchantment.slot_types and slots.isdisjoint(
            enchantment.slot_types
        ):
            continue
        if (
            enchantment.item_categories
            and item_category not in enchantment.item_categories
        ):
            continue
        if (
            enchantment.char_classes
            and character_class not in enchantment.char_classes
        ):
            continue
        if (
            enchantment.required_affinities
            and affinities.isdisjoint(enchantment.required_affinities)
        ):
            continue
        if not _generic_weapon_candidate_matches(
            enchantment, definition
        ):
            continue
        result.append(enchantment)
    return tuple(result)


def _compatible_random_enchantments_uncached(
    database: StaticLootCache,
    definition: LootItemDefinition,
    *,
    class_name: str,
    item_level: int,
    rarity: int,
) -> tuple[LootEnchantmentDefinition, ...]:
    return tuple(
        enchantment for enchantment in _random_enchantments_for_equipment(
            database, definition, class_name=class_name
        )
        if enchantment.min_rarity <= rarity <= enchantment.max_rarity
        and enchantment.min_item_level <= item_level <= enchantment.max_item_level
        and (enchantment.max_origin_item_level <= 0
             or item_level <= enchantment.max_origin_item_level)
    )


@lru_cache(maxsize=8192)
def _compatible_random_enchantments_cached(
    database_path: str,
    modified_ns: int,
    file_size: int,
    definition: LootItemDefinition,
    class_name: str,
    item_level: int,
    rarity: int,
) -> tuple[LootEnchantmentDefinition, ...]:
    database = _load_static_loot_cache(
        database_path, int(modified_ns), int(file_size)
    )
    return _compatible_random_enchantments_uncached(
        database,
        definition,
        class_name=str(class_name),
        item_level=int(item_level),
        rarity=int(rarity),
    )


def _compatible_random_enchantments(
    database: StaticLootCache,
    definition: LootItemDefinition,
    *,
    class_name: str,
    item_level: int,
    rarity: int,
) -> tuple[LootEnchantmentDefinition, ...]:
    return _compatible_random_enchantments_cached(
        *_loot_cache_key(database),
        definition,
        str(class_name),
        int(item_level),
        int(rarity),
    )


def _fixed_enchantment_ids(
    database: StaticLootCache,
    definition: LootItemDefinition,
    rng: random.Random,
    *,
    class_name: str,
    item_level: int,
    rarity: int,
) -> tuple[tuple[str, ...], tuple[bool, ...]]:
    """Resolve a fixed-rarity item's Item.Enchantments expression.

    Plain entries are the modern fixed composition and may intentionally
    repeat. Pipe-delimited entries are the legacy weighted pool used by
    templates that do not carry a plain composition. ``random`` entries in
    either format each request one compatible random enchantment.
    """

    guaranteed = []
    weighted = []
    weights = []
    random_count = 0
    for entry in _resource_ids(definition.enchantment_specification):
        parts = tuple(part.strip() for part in entry.split("|"))
        template_id = parts[0]
        if template_id.casefold() == "random":
            random_count += 1
            continue
        if template_id not in database.enchantments_by_id:
            continue
        if len(parts) == 1:
            guaranteed.append(template_id)
            continue
        try:
            weight = max(0.0, float(parts[1]))
        except (TypeError, ValueError):
            weight = 0.0
        if weight > 0.0:
            weighted.append(template_id)
            weights.append(weight)

    if guaranteed:
        resolved = list(guaranteed)
        quality_rolls = [False] * len(resolved)
    elif weighted:
        resolved = list(rng.choices(weighted, weights=weights, k=4))
        quality_rolls = [True] * len(resolved)
    else:
        resolved = []
        quality_rolls = []

    if random_count:
        candidates = _compatible_random_enchantments(
            database,
            definition,
            class_name=class_name,
            item_level=item_level,
            rarity=rarity,
        )
        if not candidates:
            if definition.item_category not in ENCHANTMENT_FREE_TRINKET_CATEGORIES:
                raise ValueError(
                    f"no random enchantments are compatible with "
                    f"{definition.template_id!r} at level {item_level}, "
                    f"rarity {EQUIPMENT_RARITIES[rarity]}"
                )
        else:
            selected = rng.choices(
                candidates,
                weights=tuple(
                    candidate.probability_weight
                    for candidate in candidates
                ),
                k=random_count,
            )
            resolved.extend(candidate.template_id for candidate in selected)
            quality_rolls.extend([True] * len(selected))
    return tuple(resolved), tuple(quality_rolls)


def _natural_game_quality_rolls(
    database: StaticLootCache,
    definition: LootItemDefinition,
    enchantments: list[ItemEnchantmentInfo],
    *,
    quality_rolls: tuple[bool, ...],
    class_name: str,
    item_level: int,
    rarity: int,
    enchantment_tier: int,
) -> list[ItemEnchantmentInfo]:
    """Use the CMS/native tooltip mapping for naturally rolled equipment.

    The incoming normalized values are uniform game-quality targets. Map
    each target to a compatible authored template and raw roll so randomized
    loot enchantments can reach the same quality bands as CMS edits. The
    selected item's difficulty tier remains unchanged.
    """
    if not enchantments or not any(quality_rolls):
        return enchantments

    # The editor owns the verified native-quality mapper; import it lazily
    # because it uses this module's loot-template helpers for its choices.
    try:
        from dso_server.services.admin_item_editor import ItemEditor

        item = ItemInfo(
            item_id=0,
            field_08=int(rarity),
            field_38=int(enchantment_tier),
            item_level=max(1, int(item_level)),
            template_id=definition.template_id,
            enchantments=list(enchantments),
        )
        editor = ItemEditor(database.database_path, item, class_name)
    except (OSError, ValueError, sqlite3.Error):
        return enchantments
    if not editor.editable:
        return enchantments

    result = []
    for enchantment, should_roll in zip(enchantments, quality_rolls):
        if not should_roll:
            result.append(enchantment)
            continue
        try:
            result.append(editor._roll_for_game_quality(
                enchantment,
                float(enchantment.value),
                preserve_enchantment_tier=True,
            ))
        except (KeyError, ValueError):
            result.append(enchantment)
    return result


def _is_equipment_row(row: Mapping[str, object] | None) -> bool:
    """Report whether an item template is enchantable equipment.

    Accepts the icon the loot generator selects on, plus any slotted template
    whose ItemCategory is an equipment category, so equipment that never
    dropped is recognized too.
    """

    if row is None:
        return False
    if str(row.get("IconConfiguration") or "").startswith("item_equipment_"):
        return True
    return (
        bool(str(row.get("SlotType") or ""))
        and str(row.get("ItemCategory") or "") in EQUIPMENT_ITEM_CATEGORIES
    )


def _roll_item_enchantments(
    database: StaticLootCache,
    definition: LootItemDefinition,
    *,
    class_name: str,
    item_level: int,
    rarity: int,
    enchantment_tier: int,
    rng: random.Random,
) -> list[ItemEnchantmentInfo]:
    if rarity < len(ROLLED_EQUIPMENT_RARITIES):
        count = max(0, int(rarity))
        candidates = _compatible_random_enchantments(
            database,
            definition,
            class_name=class_name,
            item_level=item_level,
            rarity=rarity,
        )
        if count and not candidates:
            if (
                definition.item_category
                in ENCHANTMENT_FREE_TRINKET_CATEGORIES
            ):
                return []
            raise ValueError(
                f"no random enchantments are compatible with "
                f"{definition.template_id!r} at level {item_level}, "
                f"rarity {EQUIPMENT_RARITIES[rarity]}"
            )
        template_ids = (
            tuple(
                rng.choices(
                    candidates,
                    weights=tuple(
                        candidate.probability_weight
                        for candidate in candidates
                    ),
                    k=count,
                )
            )
            if count
            else ()
        )
        resolved_ids = tuple(
            definition.template_id for definition in template_ids
        )
        quality_rolls = tuple(True for _ in resolved_ids)
    else:
        resolved_ids, quality_rolls = _fixed_enchantment_ids(
            database,
            definition,
            rng,
            class_name=class_name,
            item_level=item_level,
            rarity=rarity,
        )

    tier = (
        int(enchantment_tier)
        if int(enchantment_tier) in database.enchantment_tiers
        else 0
    )
    max_roll = definition.item_category in MERCENARY_EQUIPMENT_CATEGORIES
    enchantments = []
    for template_id in resolved_ids:
        random_roll = max(0.0, min(1.0, float(rng.random())))
        enchantments.append(ItemEnchantmentInfo(
            value=1.0 if max_roll else random_roll,
            kind=int(rarity),
            field_08=tier,
            field_0c=max(1, int(item_level)),
            template_id=template_id,
        ))
    if not max_roll and any(quality_rolls):
        enchantments = _natural_game_quality_rolls(
            database,
            definition,
            enchantments,
            class_name=class_name,
            item_level=item_level,
            rarity=rarity,
            enchantment_tier=tier,
            quality_rolls=quality_rolls,
        )
    return enchantments


def backfill_missing_equipment_enchantments(
    static_database_path: str | Path,
    info: InventoryInfo,
    *,
    class_name: str,
    map_difficulty: int = 0,
    rng: random.Random | None = None,
) -> tuple[InventoryInfo, tuple[int, ...]]:
    """Add concrete rolls to legacy equipped items that have none.

    Existing enchantments, item ids, socket contents and every allocation are
    preserved. The default seed is stable for the same inventory snapshot, so
    a migration interrupted before persistence produces the same rolls.
    """

    database = prime_world_loot_cache(static_database_path)
    inventory = copy.deepcopy(info)
    equipped_ids = {
        int(item_id) for item_id in inventory.equipment_slots
    }
    if rng is None:
        seed_parts = [
            "dso-item-enchantment-backfill-v1",
            str(class_name).casefold(),
        ]
        seed_parts.extend(
            (
                f"{item.template_id}:{int(item.field_18)}:"
                f"{int(item.item_level)}:{int(item.field_08)}"
            )
            for item in sorted(
                inventory.items, key=lambda value: int(value.item_id)
            )
            if int(item.item_id) in equipped_ids
        )
        rng = random.Random("|".join(seed_parts))

    changed = []
    for item in sorted(
        inventory.items, key=lambda value: int(value.item_id)
    ):
        if (
            int(item.item_id) not in equipped_ids
            or item.enchantments
        ):
            continue
        row = database.items_by_id.get(str(item.template_id))
        if not _is_equipment_row(row):
            continue
        definition = LootItemDefinition(
            template_id=str(row["Id"]),
            item_category=str(row.get("ItemCategory") or ""),
            auto_pick_up=str(row.get("AutoPickUp") or "None"),
            min_socket_count=str(row.get("MinSocketCount") or "0"),
            max_socket_count=str(row.get("MaxSocketCount") or "0"),
            appearance_collection=str(
                row.get("AppearanceCollection") or ""
            ),
            slot_types=_tokens(row.get("SlotType")),
            char_classes=_tokens(row.get("CharClass")),
            base_enchantments=_resource_ids(
                row.get("BaseEnchantments")
            ),
            enchantment_specification=str(
                row.get("Enchantments") or ""
            ),
        )
        item.enchantments = _roll_item_enchantments(
            database,
            definition,
            class_name=class_name,
            item_level=max(1, int(item.item_level)),
            rarity=max(0, min(7, int(item.field_08))),
            enchantment_tier=map_difficulty,
            rng=rng,
        )
        if item.enchantments:
            changed.append(int(item.item_id))
    return inventory, tuple(changed)


def roll_new_equipment_enchantments(
    static_database_path: str | Path,
    info: InventoryInfo,
    item_ids: tuple[int, ...] | list[int] | set[int],
    *,
    class_name: str,
    map_difficulty: int = 0,
    rng: random.Random | None = None,
) -> tuple[int, ...]:
    """Roll the same compatible stats for newly purchased equipment as loot.

    Unique/set/mythic templates keep their database-authored fixed
    enchantment composition. Ordinary rarities use the cached slot/category,
    class, level, rarity and affinity filters. Existing concrete rolls are
    always preserved.
    """

    database = prime_world_loot_cache(static_database_path)
    wanted_ids = {int(value) for value in item_ids}
    if rng is None:
        rng = random.Random()
    changed = []
    for item in info.items:
        if int(item.item_id) not in wanted_ids:
            continue
        row = database.items_by_id.get(str(item.template_id))
        if not _is_equipment_row(row):
            continue
        is_mercenary_equipment = str(
            row.get("ItemCategory") or ""
        ) in MERCENARY_EQUIPMENT_CATEGORIES
        base_values_changed = False
        if is_mercenary_equipment:
            maximum_tier = max(database.enchantment_tiers, default=0)
            if int(item.field_38) != maximum_tier:
                item.field_38 = maximum_tier
                base_values_changed = True
            if item.enchantments:
                maxed_enchantments = [
                    replace(enchantment, value=1.0)
                    for enchantment in item.enchantments
                ]
                if maxed_enchantments != item.enchantments:
                    item.enchantments = maxed_enchantments
                    base_values_changed = True
                if base_values_changed:
                    changed.append(int(item.item_id))
                continue
        elif item.enchantments:
            continue
        if int(item.field_38) == 0 and map_difficulty > 0:
            item.field_38 = _roll_item_tier(database, map_difficulty, rng)
            base_values_changed = True

        enchantment_tier = (
            int(item.field_38)
            if int(item.field_38) > 0
            else int(map_difficulty)
        )
        definition = LootItemDefinition(
            template_id=str(row["Id"]),
            item_category=str(row.get("ItemCategory") or ""),
            auto_pick_up=str(row.get("AutoPickUp") or "None"),
            min_socket_count=str(row.get("MinSocketCount") or "0"),
            max_socket_count=str(row.get("MaxSocketCount") or "0"),
            appearance_collection=str(
                row.get("AppearanceCollection") or ""
            ),
            slot_types=_tokens(row.get("SlotType")),
            char_classes=_tokens(row.get("CharClass")),
            base_enchantments=_resource_ids(row.get("BaseEnchantments")),
            enchantment_specification=str(row.get("Enchantments") or ""),
        )
        item.enchantments = _roll_item_enchantments(
            database,
            definition,
            class_name=str(class_name),
            item_level=max(1, int(item.item_level)),
            rarity=max(0, min(7, int(item.field_08))),
            enchantment_tier=enchantment_tier,
            rng=rng,
        )
        if item.enchantments or base_values_changed:
            changed.append(int(item.item_id))
    return tuple(changed)


def _currency_factor(
    database: StaticLootCache, monster_level: int, player_level: int
) -> float:
    difference = int(monster_level) - int(player_level)
    if not database.currency_factors:
        return 1.0
    difference = max(
        min(database.currency_factors),
        min(max(database.currency_factors), difference),
    )
    return max(
        0.0, float(database.currency_factors.get(difference, 1.0))
    )


def _difficulty_stack_multiplier(
    database: StaticLootCache,
    template_id: str,
    map_difficulty: int,
    *,
    event_progress: bool = False,
) -> float:
    """Resolve the DB-authored VC/RC stack curve for one dropped item.

    GroupTags selects which curve an item uses. Event progress predates those
    tags in a few client rows (notably Desert of Essences), so the event
    catalog's explicit collectible path uses the VC curve as its fallback.
    Items without either tag intentionally remain unscaled; this preserves
    authored variants such as money_rc_no_scaling.
    """

    factors = database.difficulty_stack_factors
    if not factors:
        return 1.0
    difficulty = max(min(factors), min(max(factors), int(map_difficulty)))
    vc_factor, rc_factor = factors.get(difficulty, (1.0, 1.0))
    row = database.items_by_id.get(str(template_id), {})
    tags = {
        token.casefold() for token in _tokens(row.get("GroupTags"))
    }
    if "applystacksizedifficultyfactorvc" in tags or event_progress:
        return max(0.0, float(vc_factor))
    if "applystacksizedifficultyfactorrc" in tags:
        return max(0.0, float(rc_factor))
    return 1.0


def _difficulty_scaled_stack_amount(
    database: StaticLootCache,
    template_id: str,
    amount: int,
    map_difficulty: int,
    *,
    event_progress: bool = False,
    override_multiplier: float | None = None,
) -> int:
    multiplier = (
        max(0.0, float(override_multiplier))
        if override_multiplier is not None
        else _difficulty_stack_multiplier(
            database,
            template_id,
            map_difficulty,
            event_progress=event_progress,
        )
    )
    return max(
        1,
        int(math.floor(max(1, int(amount)) * multiplier + 0.5)),
    )


def _health_template_chance(loot_list_id: str) -> tuple[str, float]:
    lowered = loot_list_id.lower()
    template_id = (
        "healthglobe_singleTarget_full"
        if "full" in lowered
        else "healthglobe_singleTarget"
    )
    if "always" in lowered:
        return template_id, 1.0
    suffix = lowered.rsplit("_", 1)[-1]
    try:
        probability = int(suffix) / 100.0
    except ValueError:
        probability = 0.25
    return template_id, max(0.0, min(1.0, probability))


def _health_drops(
    profile: MonsterLootProfile,
    rng: random.Random,
    *,
    force_drops: bool = False,
) -> list[str]:
    result = []
    for raw_entry in profile.health_event_loot_lists.split(";"):
        entry = raw_entry.strip()
        if not entry:
            continue
        _threshold, separator, loot_list_id = entry.partition(",")
        if not separator or not loot_list_id:
            continue
        template_id, chance = _health_template_chance(loot_list_id.strip())
        if template_id == "healthglobe_singleTarget":
            chance = MINOR_HEALING_SPHERE_DROP_CHANCE
        else:
            chance = max(chance, (
                HEALTH_GLOBE_ELITE_DROP_CHANCE
                if profile.rank_kind in HEALTH_GLOBE_ELITE_RANKS
                else HEALTH_GLOBE_MINIMUM_DROP_CHANCE
            ))
        if force_drops or rng.random() <= chance:
            result.append(template_id)
    return result


def _rank_equipment_count(profile: MonsterLootProfile) -> int:
    if profile.loot_stack_size <= 0.0:
        return 0
    if profile.rank_kind in {"worldboss", "boss"}:
        base = 3
    elif profile.rank_kind in {"guardian", "champion"}:
        base = 2
    else:
        base = 1
    return max(1, round(base * profile.loot_stack_size))


def _boss_currency_instance_count(profile: MonsterLootProfile) -> int:
    """Return one chance roll's visual stack count.

    Boss loot uses several ground objects for presentation. This must not be
    implemented as several probability rolls: difficulty and boss rank change
    the awarded quantity, never the chance that the andermant roll succeeds.
    """

    return 3 if profile.rank_kind in {"worldboss", "boss"} else 1


# Loot is laid out on a golden-angle (sunflower) spiral: every drop steps
# ~137.5 degrees around the corpse, so no two share a row or a column and the
# pile reads as a circle instead of a checkerboard.
_GOLDEN_ANGLE = math.pi * (3.0 - math.sqrt(5.0))
# Ground distance between two neighbouring drops. Wide enough that two weapon
# models lying side by side do not intersect, tight enough that the pile still
# reads as loot at the corpse's feet.
_DROP_GAP = 1.15
_DROP_MIN_GAP = 0.85
# A big boss pile may grow, but it must stay a pile rather than cover the room.
_DROP_DISC_MAX_RADIUS = 3.0
# A sunflower spiral's nearest-neighbour distance is ~1.55x its radial step
# (measured on 3..60 point spirals), so the step is derived from the gap we
# actually want on the ground.
_SPIRAL_STEP_PER_GAP = 1.546
# Outward nudges a point gets when the ground projection folds it onto an
# already occupied spot (a ledge, a doorway, the far side of a hole).
_DROP_PLACEMENT_ATTEMPTS = 4
_DROP_OUTWARD_STEP = 0.24
# A fresh drop never lands on loot that is already lying there. This is the
# clearance it keeps from every older item; the same figure the kill layout
# uses between two drops, so the pile simply grows outward.
GROUND_LOOT_CLEARANCE = 0.95
# How far a point may be pushed, in steps, before the last position is kept.
_GROUND_LOOT_PUSH_ATTEMPTS = 6
# Two points placed by the same call only have to stay off each other; the
# older-loot clearance is not applied between them, or an authored 0.66 m
# chest cell layout would be spread out.
_AUTHORED_BATCH_CLEARANCE = 0.5
# Spiral cells a drop may skip over when the near ones are taken by older
# loot: each extra step continues the same arm one turn further out.
_DROP_SPIRAL_STEPS = 6


def _drop_spacing(count: int) -> float:
    """Radial step that keeps a pile inside the disc as the count grows."""

    widest = _DROP_GAP / _SPIRAL_STEP_PER_GAP
    narrowest = _DROP_MIN_GAP / _SPIRAL_STEP_PER_GAP
    if count <= 1:
        return widest
    ideal = _DROP_DISC_MAX_RADIUS / math.sqrt(count - 0.5)
    return min(widest, max(narrowest, ideal))


def _spiral_offset(
    index: int, spacing: float, phase: float = 0.0
) -> tuple[float, float]:
    """Point ``index`` of a sunflower spiral, in metres from the centre."""

    radius = spacing * math.sqrt(index + 0.5)
    angle = phase + index * _GOLDEN_ANGLE
    return radius * math.cos(angle), radius * math.sin(angle)


def _far_enough(
    candidate: tuple[float, float, float],
    positions: list[tuple[float, float, float]],
    minimum_separation: float,
) -> bool:
    return all(
        math.hypot(candidate[0] - existing[0], candidate[2] - existing[2])
        >= minimum_separation
        for existing in positions
    )


def _far_enough_2d(
    candidate: tuple[float, float, float],
    blockers: list[tuple[float, float]],
    clearance: float,
) -> bool:
    """Cheap horizontal test against plain ``(x, z)`` points."""

    return all(
        math.hypot(candidate[0] - blocker[0], candidate[2] - blocker[1])
        >= clearance
        for blocker in blockers
    )


def _scatter_positions(
    origin: tuple[float, float, float],
    count: int,
    rng: random.Random,
    position_projector: (
        Callable[
            [tuple[float, float, float]],
            tuple[float, float, float],
        ]
        | None
    ) = None,
    occupied: tuple[tuple[float, float, float], ...] = (),
) -> tuple[tuple[float, float, float], ...]:
    """Arrange one mob's drops in a compact circle around its corpse.

    A square grid lined the drops up in rows; once the ground projection
    tilted the cells the pile read as a checkerboard and neighbouring cells
    could end up on top of each other. A sunflower spiral keeps the spacing
    even in every direction, so the layout is circular and no drop sits on
    the one next to it.

    ``occupied`` is the loot already lying on the ground. A spiral cell that
    would land on an older item is skipped and the same arm is tried further
    out, so a kill on top of an old pile grows the pile instead of dropping a
    second sword on the first one.

    Positions stay deterministic: the RNG argument belongs to the shared
    loot-generation signature and is not used here.
    """

    if count <= 0:
        return ()
    del rng
    spacing = _drop_spacing(count)
    minimum_separation = max(
        0.55, spacing * _SPIRAL_STEP_PER_GAP * 0.8
    )
    # Stable per-corps rotation so two mobs dying on top of each other do not
    # stamp the identical pinwheel twice.
    phase = (
        float(origin[0]) * _GOLDEN_ANGLE
        + float(origin[2]) * (1.0 + math.sqrt(5.0)) / 2.0
    ) % math.tau
    blockers = [
        (float(point[0]), float(point[2])) for point in occupied or ()
    ]
    clearance = GROUND_LOOT_CLEARANCE

    positions: list[tuple[float, float, float]] = []
    for index in range(count):
        placed = False
        for step in range(_DROP_SPIRAL_STEPS):
            offset_x, offset_z = _spiral_offset(
                index + step * count, spacing, phase
            )
            for attempt in range(_DROP_PLACEMENT_ATTEMPTS):
                # Push outward along the same arm before giving up on a point
                # the navigation projection folded onto an occupied one.
                scale = 1.0 + _DROP_OUTWARD_STEP * attempt
                raw = (
                    float(origin[0]) + offset_x * scale,
                    float(origin[1]),
                    float(origin[2]) + offset_z * scale,
                )
                # Reject a cell that sits on older loot before paying for the
                # ground projection; the projection only ever moves a point a
                # little, so this is the cheap half of the test.
                if blockers and not _far_enough_2d(raw, blockers, clearance):
                    continue
                candidate = raw
                if position_projector is not None:
                    candidate = tuple(
                        float(value) for value in position_projector(candidate)
                    )
                if not _far_enough(candidate, positions, minimum_separation):
                    continue
                if blockers and not _far_enough_2d(
                    candidate, blockers, clearance * 0.9
                ):
                    continue
                positions.append(candidate)
                placed = True
                break
            if placed:
                break

    if len(positions) < count:
        # The projection collapsed the disc onto a single walkable point.
        # Every awarded drop still has to exist, so continue the spiral
        # around the point that did land instead of stacking the rest there.
        anchor = positions[0] if positions else (
            float(origin[0]), float(origin[1]), float(origin[2])
        )
        for index in range(len(positions), count):
            offset_x, offset_z = _spiral_offset(index, spacing, phase)
            candidate = anchor
            for attempt in range(_DROP_PLACEMENT_ATTEMPTS):
                scale = 1.0 + _DROP_OUTWARD_STEP * attempt
                candidate = (
                    anchor[0] + offset_x * scale,
                    anchor[1],
                    anchor[2] + offset_z * scale,
                )
                if _far_enough(
                    candidate, positions, minimum_separation * 0.8
                ):
                    break
            positions.append(candidate)
    return tuple(positions[:count])


def nearby_ground_loot_positions(
    loot, origin: tuple[float, float, float], *, radius: float = 6.0,
) -> tuple[tuple[float, float, float], ...]:
    """Positions of ground loot close enough to matter for one drop layout.

    ``loot`` is the session's world-loot mapping or any iterable of drops.
    """

    if isinstance(loot, Mapping):
        loot = tuple(loot.values())
    limit = float(radius) ** 2
    origin_x = float(origin[0])
    origin_z = float(origin[2])
    positions = []
    for drop in loot or ():
        position = getattr(getattr(drop, "item", drop), "field_100", None)
        if position is None or len(position) < 3:
            continue
        offset_x = float(position[0]) - origin_x
        offset_z = float(position[2]) - origin_z
        if offset_x * offset_x + offset_z * offset_z > limit:
            continue
        positions.append((
            float(position[0]), float(position[1]), float(position[2]),
        ))
    return tuple(positions)


def separate_from_ground_loot(
    positions,
    occupied,
    *,
    clearance: float = GROUND_LOOT_CLEARANCE,
    position_projector: (
        Callable[[tuple[float, float, float]], tuple[float, float, float]]
        | None
    ) = None,
) -> tuple[tuple[float, float, float], ...]:
    """Push new drop points off the loot that is already lying there.

    Each point is moved directly away from the nearest older item until it
    clears it, so a chest opened on a full floor spreads its rewards around
    the pile instead of putting a sword on top of a sword. Points already
    placed by this call only have to stay off each other, not to honour the
    older-loot clearance, so an authored cell layout keeps its own spacing.
    """

    batch_clearance = min(clearance, _AUTHORED_BATCH_CLEARANCE)
    blockers = [
        (float(point[0]), float(point[2]), clearance)
        for point in occupied or ()
    ]
    placed = []
    for index, position in enumerate(positions):
        candidate = (
            float(position[0]), float(position[1]), float(position[2]),
        )
        for _attempt in range(_GROUND_LOOT_PUSH_ATTEMPTS):
            nearest = None
            nearest_distance = 0.0
            nearest_limit = clearance
            for blocker_x, blocker_z, blocker_clearance in blockers:
                distance = math.hypot(
                    candidate[0] - blocker_x, candidate[2] - blocker_z,
                )
                if distance >= blocker_clearance:
                    continue
                if nearest is None or distance < nearest_distance:
                    nearest = (blocker_x, blocker_z)
                    nearest_distance = distance
                    nearest_limit = blocker_clearance
            if nearest is None:
                break
            if nearest_distance <= 1e-4:
                # Dead centre on an older drop: pick a stable direction rather
                # than dividing by zero.
                angle = (index + len(placed)) * _GOLDEN_ANGLE
                direction_x = math.cos(angle)
                direction_z = math.sin(angle)
            else:
                direction_x = (candidate[0] - nearest[0]) / nearest_distance
                direction_z = (candidate[2] - nearest[1]) / nearest_distance
            push = nearest_limit - nearest_distance + 0.05
            candidate = (
                candidate[0] + direction_x * push,
                candidate[1],
                candidate[2] + direction_z * push,
            )
            if position_projector is not None:
                candidate = tuple(
                    float(value) for value in position_projector(candidate)
                )
        blockers.append((candidate[0], candidate[2], batch_clearance))
        placed.append(candidate)
    return tuple(placed)


def _gem_rank_for_map_difficulty(map_difficulty: int) -> str:
    """Map Normal..Infernal III (0..6) to Flawed..Radiant (a..f)."""

    return "abcdef"[min(5, max(0, int(map_difficulty)))]


def _append_difficulty_gems(
    specifications,
    database: StaticLootCache,
    map_difficulty: int,
    count: int,
    generator: random.Random,
) -> None:
    pool = database.gems_for_rank(
        _gem_rank_for_map_difficulty(map_difficulty)
    )
    for _ in range(max(0, int(count))):
        if not pool:
            return
        specifications.append((generator.choice(pool), 1, 1, "", 0))


def _append_difficulty_equipment(
    specifications,
    database: StaticLootCache,
    *,
    class_name: str,
    item_level: int,
    map_difficulty: int,
    count: int,
    generator: random.Random,
    rarity_weights: tuple[float, float, float, float, float] | None,
    appearance_region: str = "",
) -> None:
    """Add separate class/level-eligible equipment rolls for a map tier."""

    candidates = list(_equipment_with_regional_appearance(
        database,
        _eligible_equipment(database, class_name, item_level),
        item_level=item_level,
        region=appearance_region,
    ))
    if not candidates or count <= 0:
        return
    generator.shuffle(candidates)
    chosen = []
    categories = set()
    for candidate in candidates:
        if candidate.item_category in categories:
            continue
        chosen.append(candidate)
        categories.add(candidate.item_category)
        if len(chosen) >= count:
            break
    while len(chosen) < count:
        chosen.append(generator.choice(candidates))
    for definition in chosen:
        rarity = _roll_equipment_rarity(
            database, map_difficulty, generator, rarity_weights
        )
        rarity_name = EQUIPMENT_RARITIES[rarity]
        specifications.append((
            definition,
            1,
            item_level,
            _appearance(
                database,
                definition.appearance_collection,
                item_level,
                generator,
                rarity=rarity_name,
                drop_region=appearance_region,
            ),
            rarity,
        ))


def _append_mystic_cubes(
    specifications,
    database: StaticLootCache,
    map_difficulty: int,
    count: int,
) -> None:
    """Add one world item per cube, using the map's authored cube tier."""

    cube_tier = min(10, max(0, int(map_difficulty)))
    template_id = f"mystic_cube_diff_{cube_tier:02d}"
    row = database.items_by_id.get(template_id)
    if row is None:
        return
    definition = LootItemDefinition(
        template_id,
        str(row.get("ItemCategory") or "LootGenItem"),
        str(row.get("AutoPickUp") or "None"),
        "0",
        "0",
        "",
    )
    rarity_name = str(row.get("DefaultRarity") or "Common")
    rarity = (
        EQUIPMENT_RARITIES.index(rarity_name)
        if rarity_name in EQUIPMENT_RARITIES else 0
    )
    for _ in range(max(0, int(count))):
        specifications.append((definition, 1, 1, "", rarity))


def generate_monster_loot(
    static_database_path: str | Path,
    template_id: str,
    *,
    class_name: str,
    player_level: int,
    position: tuple[float, float, float],
    next_item_id: int,
    monster_actor_id: int | None = None,
    monster_level: int | None = None,
    rng: random.Random | None = None,
    force_drops: bool = False,
    wisdom_eligible: bool = False,
    map_difficulty: int = 0,
    extra_boss_gems: int = 0,
    guaranteed_gem_templates: tuple[str, ...] = (),
    additional_instant_consumables: tuple[tuple[str, int], ...] = (),
    position_projector: (
        Callable[
            [tuple[float, float, float]],
            tuple[float, float, float],
        ]
        | None
    ) = None,
    additional_event_loot: tuple[tuple[str, int], ...] = (),
    additional_boss_loot: tuple[tuple[str, float], ...] = (),
    additional_boss_bonus_loot: tuple[str, ...] = (),
    item_find_bonus_percent: float = 0.0,
    currency_stack_multiplier: float | None = None,
    rarity_weights: tuple[float, float, float, float, float] | None = None,
    monster_rank: str | None = None,
    map_access_id: str = "",
    map_id: str = "",
    rank_guaranteed_drops: dict[str, list[dict[str, object]]] | None = None,
    template_guaranteed_drops: dict[str, list[dict[str, object]]] | None = None,
    template_chance_drops: dict[str, list[dict[str, object]]] | None = None,
    mystic_cube_eligible: bool = False,
    gem_drop_chance: float | None = None,
    max_gem_rank: str = "e",
    elite_min_gems: int = 1,
    elite_max_gems: int = 4,
    boss_drop_settings: dict | None = None,
    occupied_positions: tuple[tuple[float, float, float], ...] = (),
) -> WorldLootGeneration:
    """Generate editable NewItem state for one lethal monster transition.

    ``monster_level`` is the authoritative runtime level serialized on the
    killed monster. It intentionally overrides the template's authored
    ``CharLevel`` on scaling maps. The resulting item level drives template
    eligibility, database level caps, sockets, base-stat scaling in the
    client, and every concrete enchantment's origin level.

    ``force_drops`` bypasses probability rolls and replaces normal equipment
    cardinality with one item of every client rarity. It never changes the
    runtime monster level used by those items.

    ``extra_boss_gems`` implements Jewel of Gem Fortune. Its five database
    status resources are localized as exactly one through five additional
    gems. The ordinary gem pool is pre-indexed in ``StaticLootCache`` and is
    consulted only for boss/world-boss profiles, so this adds no kill-path DB
    transaction or full item-table scan.
    """

    generator = rng if rng is not None else random.Random()
    # CMS "Possible Rewards" global multipliers (1.0 each by default).
    reward_rates = possible_reward_rates(map_access_id, map_difficulty)
    tutorial_map = any(
        str(candidate).strip().casefold() in TUTORIAL_LOOT_MAP_IDS
        for candidate in (map_id, map_access_id)
        if candidate
    )
    database = prime_world_loot_cache(static_database_path)
    appearance_region = _map_appearance_region(
        database, map_id, map_access_id,
    )
    try:
        profile = database.monster_profiles[str(template_id)]
    except KeyError:
        profile = MonsterLootProfile(
            template_id=str(template_id),
            monster_level=max(1, int(monster_level or 1)),
            rank_id="monster",
            rank_kind="normal",
            drop_chance=0.0,
            loot_stack_size=0.0,
            loot_list_id="",
            health_event_loot_lists="",
            andermant_drop_chance=0.0,
        )
    if monster_level is not None:
        profile = replace(
            profile,
            monster_level=max(1, int(monster_level)),
        )
    if _is_mortis_intermediate_phase(
        map_access_id, map_id, template_id,
    ):
        # Phase one is only a transition into the actual Mortis fight. The
        # encounter's loot and guaranteed rewards belong to its final phase.
        return WorldLootGeneration(profile, (), int(next_item_id))
    pw_boss_add_only = _is_pw_boss_add_template(
        map_access_id, map_id, template_id,
    )
    if monster_rank is not None:
        norm = str(monster_rank).removeprefix("Rank_").casefold()
        if norm.startswith("leader"):
            profile = replace(profile, rank_kind="leader")
        elif norm.startswith("champion"):
            profile = replace(profile, rank_kind="champion")
        elif norm.startswith("boss") or norm.startswith("worldboss"):
            profile = replace(profile, rank_kind="boss" if norm.startswith("boss") else "worldboss")
        elif norm.startswith("guardian"):
            profile = replace(profile, rank_kind="guardian")
        elif norm.startswith("sentinel"):
            profile = replace(profile, rank_kind="sentinel")
    elif "boss" in str(template_id).casefold() and not pw_boss_add_only:
        profile = replace(profile, rank_kind="boss")
    from dso_server.gameplay.boss_bonus_event import m2_boss_rewards

    m2_bonus_loot = m2_boss_rewards(
        (map_id, map_access_id),
        profile.rank_kind,
        map_difficulty,
        generator,
    )
    if m2_bonus_loot:
        # These event M2 maps have a boss-specific core pool; the generic
        # event/PW core below would otherwise add a second, incorrect core.
        additional_event_loot = (*additional_event_loot, *m2_bonus_loot)
    if pw_boss_add_only:
        # The configured unique pool belongs only to the arena's main actor.
        additional_boss_loot = ()
        additional_boss_bonus_loot = ()
    equipment_item_level = profile.monster_level
    try:
        specifications: list[
            tuple[LootItemDefinition, int, int, str, int]
        ] = []

        # These boss arenas include helper actors that either have ordinary
        # ranks or are authored as worldbosses (such as the Destructor
        # turrets). Only the encounter's actual boss template may produce loot.
        arena_boss_prefixes = None
        map_ids = tuple(
            str(candidate).strip().casefold()
            for candidate in (map_access_id, map_id)
            if candidate
        )
        if any(candidate.startswith("pw018_") for candidate in map_ids):
            # The live Parallel World Herald actor is the shared
            # ``boss_herald`` template. Keep this guard aligned with the
            # main-actor catalog so the canonical actor is not mistaken for
            # an add and stripped of all loot.
            arena_boss_prefixes = tuple(PW_BOSS_MAIN_TEMPLATES["pw018"])
        elif any(candidate.startswith("f4203_boss") for candidate in map_ids):
            arena_boss_prefixes = ("f4203_boss_destruktor_",)
        if arena_boss_prefixes is not None and (
            profile.rank_kind not in {"boss", "worldboss"}
            or not str(template_id).strip().casefold().startswith(
                arena_boss_prefixes
            )
        ):
            return WorldLootGeneration(profile, (), int(next_item_id))

        for health_template in _health_drops(
            profile, generator, force_drops=force_drops
        ):
            specifications.append(
                (
                    LootItemDefinition(
                        health_template,
                        "InstantConsumable",
                        "All",
                        "0",
                        "0",
                        "",
                    ),
                    1,
                    1,
                    "",
                    0,
                )
            )

        # Explicit empty-list overrides suppress the inherited generic list.
        main_enabled = bool(profile.loot_list_id) and not profile.loot_list_id.endswith(
            "_empty"
        )
        item_find_multiplier = 1.0 + max(0.0, float(item_find_bonus_percent)) / 100.0
        if profile.rank_kind not in CUSTOM_ELITE_REWARD_RANKS and (
            force_drops or (
                main_enabled
                and generator.random() <= min(
                    1.0,
                    profile.drop_chance * item_find_multiplier
                    * reward_rates["map_reward"],
                )
            )
        ):
            gold_amount = max(
                1,
                round(profile.monster_level * generator.uniform(2.5, 3.5)),
            )
            specifications.append(
                (
                    LootItemDefinition(
                        "money_vc", "Currency", "All", "0", "0", ""
                    ),
                    gold_amount,
                    1,
                    "",
                    0,
                )
            )
            candidates = list(_equipment_with_regional_appearance(
                database,
                _eligible_equipment(
                    database, class_name, equipment_item_level
                ),
                item_level=equipment_item_level,
                region=appearance_region,
            ))
            generator.shuffle(candidates)
            if force_drops:
                if len(candidates) < len(ROLLED_EQUIPMENT_RARITIES):
                    raise ValueError(
                        f"only {len(candidates)} base equipment templates are "
                        f"eligible for {class_name!r} at level "
                        f"{equipment_item_level}"
                    )
                forced_equipment: list[
                    tuple[LootItemDefinition, str]
                ] = list(
                    zip(
                        candidates[: len(ROLLED_EQUIPMENT_RARITIES)],
                        ROLLED_EQUIPMENT_RARITIES,
                        strict=True,
                    )
                )
                for rarity in FIXED_EQUIPMENT_RARITIES:
                    fixed_candidates = list(
                        _eligible_fixed_rarity_equipment(
                            database,
                            class_name,
                            equipment_item_level,
                            rarity,
                        )
                    )
                    if not fixed_candidates:
                        # In legacy R225, Set/Mythic are not distinct DefaultRarity columns
                        continue
                    forced_equipment.append(
                        (generator.choice(fixed_candidates), rarity)
                    )
                for definition, rarity in forced_equipment:
                    specifications.append(
                        (
                            definition,
                            1,
                            equipment_item_level,
                            _appearance(
                                database,
                                definition.appearance_collection,
                                equipment_item_level,
                                generator,
                                rarity=rarity,
                                drop_region=appearance_region,
                            ),
                            EQUIPMENT_RARITIES.index(rarity),
                        )
                    )
            else:
                chosen: list[LootItemDefinition] = []
                categories: set[str] = set()
                for candidate in candidates:
                    if candidate.item_category in categories:
                        continue
                    chosen.append(candidate)
                    categories.add(candidate.item_category)
                    if len(chosen) >= _rank_equipment_count(profile):
                        break
                for definition in chosen:
                    rarity = _roll_equipment_rarity(
                        database, map_difficulty, generator, rarity_weights=rarity_weights
                    )
                    specifications.append(
                        (
                            definition,
                            1,
                            equipment_item_level,
                            _appearance(
                                database,
                                definition.appearance_collection,
                                equipment_item_level,
                                generator,
                                rarity=EQUIPMENT_RARITIES[rarity],
                                drop_region=appearance_region,
                            ),
                            rarity,
                        )
                    )

        if force_drops or generator.random() <= profile.andermant_drop_chance:
            factor = _currency_factor(
                database, profile.monster_level, int(player_level)
            )
            amount = (
                max(
                    1,
                    round(
                        factor
                        * max(1.0, profile.monster_level / 30.0)
                    ),
                )
                * ANDERMANT_BASE_DROP_MULTIPLIER
            )
            for _ in range(_boss_currency_instance_count(profile)):
                specifications.append(
                    (
                        LootItemDefinition(
                            ANDERMANT_ITEM_TEMPLATE,
                            "Currency",
                            "All",
                            "0",
                            "0",
                            "",
                        ),
                        amount,
                        1,
                        "",
                        0,
                    )
                )

        if profile.rank_kind not in CUSTOM_ELITE_REWARD_RANKS and wisdom_eligible and (
            force_drops or generator.random() <= BASE_WISDOM_DROP_CHANCE
        ):
            specifications.append(
                (
                    LootItemDefinition(
                        WISDOM_ITEM_TEMPLATE,
                        "Currency",
                        "All",
                        "0",
                        "0",
                        "",
                    ),
                    max(1, profile.monster_level // 25),
                    1,
                    "",
                    0,
                )
            )

        # Keep the existing generic gem policy for normal mobs, Sentinels and
        # bosses. Guardian/Champion/Leader use the rank reward table below.
        # Explicit encounter rewards bypass standard random gem drops.
        is_elite_or_boss = profile.rank_kind in {
            "champion", "leader", "boss", "worldboss", "guardian", "sentinel"
        }
        gem_count = 0
        if (
            not guaranteed_gem_templates
            and profile.rank_kind not in CUSTOM_ELITE_REWARD_RANKS
        ):
            if is_elite_or_boss:
                if force_drops or generator.random() < reward_rates["gem"]:
                    gem_count = generator.randint(max(1, int(elite_min_gems)), max(1, int(elite_max_gems)))
            else:
                normal_chance = float(0.01 if gem_drop_chance is None else gem_drop_chance) * reward_rates["gem"]
                if generator.random() < normal_chance:
                    gem_count = 1

        if gem_count > 0:
            max_char = str(max_gem_rank or "e").casefold()[:1]
            max_idx = max(0, min(ord("e") - ord("a"), ord(max_char) - ord("a")))
            # Scale rank by monster level (1..55+) and difficulty (0..6)
            level_step = max(0, (profile.monster_level - 1) // 12)
            diff_step = max(0, int(map_difficulty) // 2)
            base_idx = max(0, min(max_idx, level_step + diff_step))
            for _ in range(gem_count):
                roll_idx = base_idx
                if roll_idx > 0 and generator.random() < 0.35:
                    roll_idx -= 1
                roll_idx = max(0, min(max_idx, roll_idx))
                g_rank = chr(ord("a") + roll_idx)
                g_pool = database.gems_for_rank(g_rank)
                if g_pool:
                    specifications.append(
                        (generator.choice(g_pool), 1, 1, "", 0)
                    )

        # Guardians, Champions and Leaders use one rank-specific primary
        # reward roll instead of the old generic equipment/wisdom/gem rolls.
        # Other existing drops (health, Andermant, configured extra loot,
        # rank guarantees and the global Mystic Cube roll) remain independent.
        if profile.rank_kind in CUSTOM_ELITE_REWARD_RANKS:
            reward_roll = generator.random()
            if reward_roll < 0.25:
                specifications.append((
                    LootItemDefinition(
                        WISDOM_ITEM_TEMPLATE, "Currency", "All", "0", "0", ""
                    ),
                    15,
                    1,
                    "",
                    0,
                ))
            elif reward_roll < 0.40:
                gem_ranges = {
                    "guardian": (1, 1),
                    "champion": (1, 2),
                    "leader": (1, 3),
                }
                minimum, maximum = gem_ranges[profile.rank_kind]
                if force_drops or generator.random() < reward_rates["gem"]:
                    _append_difficulty_gems(
                        specifications,
                        database,
                        map_difficulty,
                        generator.randint(minimum, maximum),
                        generator,
                    )
            else:
                item_counts = {"guardian": 2, "champion": 2, "leader": 3}
                if force_drops or generator.random() < reward_rates["map_reward"]:
                    _append_difficulty_equipment(
                        specifications,
                        database,
                        class_name=class_name,
                        item_level=equipment_item_level,
                        map_difficulty=map_difficulty,
                        count=item_counts[profile.rank_kind],
                        generator=generator,
                        rarity_weights=rarity_weights,
                        appearance_region=appearance_region,
                    )
        # Boss and Worldboss kills receive their guaranteed high-rank bundle
        # in addition to the existing boss loot rules. Wisdom scales linearly
        # across the seven Normal..Infernal III map difficulties (29..200).
        elif profile.rank_kind in {"boss", "worldboss"}:
            difficulty_tier = min(6, max(0, int(map_difficulty)))
            wisdom_amount = max(
                1,
                round(
                    INFERNAL_III_BOSS_WISDOM_AMOUNT
                    * (difficulty_tier + 1) / 7
                ),
            )
            specifications.append((
                LootItemDefinition(
                    WISDOM_ITEM_TEMPLATE, "Currency", "All", "0", "0", ""
                ),
                wisdom_amount,
                1,
                "",
                0,
            ))
            _append_difficulty_gems(
                specifications,
                database,
                map_difficulty,
                generator.randint(3, 4),
                generator,
            )
            _append_difficulty_equipment(
                specifications,
                database,
                class_name=class_name,
                item_level=equipment_item_level,
                map_difficulty=map_difficulty,
                count=generator.randint(3, 5),
                generator=generator,
                rarity_weights=rarity_weights,
                appearance_region=appearance_region,
            )
            if mystic_cube_eligible:
                _append_mystic_cubes(
                    specifications,
                    database,
                    map_difficulty,
                    generator.randint(3, 4),
                )

        # Small independent bonus rolls are available from every monster rank.
        if force_drops or generator.random() < GENERIC_BONUS_DROP_CHANCE:
            specifications.append((
                LootItemDefinition(
                    WISDOM_ITEM_TEMPLATE, "Currency", "All", "0", "0", ""
                ),
                generator.randint(1, 3),
                1,
                "",
                0,
            ))
        if force_drops or generator.random() < GENERIC_BONUS_DROP_CHANCE:
            fragment_row = database.items_by_id.get(
                REALM_FRAGMENT_ITEM_TEMPLATE
            )
            if fragment_row is not None:
                specifications.append((
                    LootItemDefinition(
                        REALM_FRAGMENT_ITEM_TEMPLATE,
                        str(fragment_row.get("ItemCategory") or "ItemCurrency"),
                        str(fragment_row.get("AutoPickUp") or "None"),
                        "0",
                        "0",
                        "",
                    ),
                    generator.randint(1, 3),
                    1,
                    "",
                    0,
                ))

        # Jewel of Gem Fortune (extra_boss_gems)
        if (
            profile.rank_kind in {"worldboss", "boss"}
            and int(extra_boss_gems) > 0
        ):
            gem_rank = chr(
                ord("a") + min(4, max(0, (profile.monster_level - 1) // 10))
            )
            gem_pool = database.gems_for_rank(gem_rank)
            if gem_pool:
                for _ in range(max(0, int(extra_boss_gems))):
                    specifications.append(
                        (generator.choice(gem_pool), 1, 1, "", 0)
                    )

        # Encounter rewards bypass normal loot probability and random gem
        # selection. Resolve exact templates so a requested tier never falls
        # back to a different rank, and add one of each outside event scaling.
        for gem_template in dict.fromkeys(guaranteed_gem_templates):
            row = database.items_by_id.get(gem_template)
            auto_pick = "None"
            if row is not None:
                if row.get("ItemCategory") != "EquipmentGem":
                    raise ValueError(f"guaranteed gem {gem_template!r} is not an equipment gem")
                auto_pick = str(row.get("AutoPickUp") or "None")
            specifications.append((
                LootItemDefinition(
                    gem_template, "EquipmentGem",
                    auto_pick, "0", "0", "",
                ),
                1, 1, "", 0,
            ))

        event_collectible_ids = {
            str(template_id)
            for template_id, _amount in additional_instant_consumables
        }
        # Event progress amounts arrive already sized by the event catalog:
        # a paged bar pays a boss a bigger stack than a trash mob, and a
        # difficulty-ladder bar pays the retail per-source, per-difficulty
        # stack. Scaling them again here multiplied the Undefeatable boss
        # rooms' 600 progress by 25 into 15000.
        for template_id, amount in additional_instant_consumables:
            row = database.items_by_id.get(str(template_id))
            if row is None:
                raise ValueError(
                    f"event collectible {template_id!r} is not an item"
                )
            # Most collectibles are consumed on pickup; some are stored, like
            # the Rise of Dragan key retail drops for its event's first page,
            # which goes to the inventory and advances progress as well.
            item_category = str(
                row.get("ItemCategory") or "InstantConsumable"
            )
            specifications.append((
                LootItemDefinition(
                    str(template_id),
                    item_category,
                    str(row.get("AutoPickUp") or "All"),
                    "0", "0", "",
                ),
                max(1, int(amount)),
                1,
                "",
                0,
            ))

        # Event Loot-list rolls (christmas sugar beets) are ordinary items of
        # any category; the event already sized them per monster rank.
        for template_id, amount in additional_event_loot:
            if (
                str(template_id).casefold().startswith("mystic_cube_diff_")
                and not mystic_cube_eligible
            ):
                continue
            row = database.items_by_id.get(str(template_id))
            if row is None:
                raise ValueError(f"event loot {template_id!r} is not an item")
            item_category = str(row.get("ItemCategory") or "General")
            rarity_name = str(row.get("DefaultRarity") or "Common")
            # Event ingredients can have a visual Rare/Epic rarity without
            # being equipment. Only equipment categories may enter the
            # random-enchantment path.
            equipment_rarity = (
                EQUIPMENT_RARITIES.index(rarity_name)
                if (
                    item_category in EQUIPMENT_ITEM_CATEGORIES
                    and rarity_name in EQUIPMENT_RARITIES
                )
                else 0
            )
            specifications.append((
                LootItemDefinition(
                    str(template_id),
                    item_category,
                    str(row.get("AutoPickUp") or "None"),
                    "0", "0", "",
                ),
                max(1, int(amount)),
                1,
                "",
                equipment_rarity,
            ))

        # PW fragments and the event/PW/world-boss crafting cores are
        # server-authored guaranteed rewards. Resolve them before the final
        # item pass so they use the same item serialization and pickup rules
        # as every other monster drop.
        from dso_server.gameplay.parallel_world_rewards import (
            guaranteed_boss_core,
            roll_parallel_world_fragment,
        )

        reward_map_ids = (map_id, map_access_id)
        pw_fragment = roll_parallel_world_fragment(
            map_ids=reward_map_ids,
            rank=profile.rank_kind,
            difficulty=map_difficulty,
            rng=generator,
        )
        core_reward = (
            None
            if m2_bonus_loot
            else guaranteed_boss_core(
                map_ids=reward_map_ids,
                rank=profile.rank_kind,
                difficulty=map_difficulty,
                rng=generator,
            )
        )
        for reward in (pw_fragment, core_reward):
            if reward is None:
                continue
            guaranteed_template, amount = reward
            if not guaranteed_template or int(amount) <= 0:
                continue
            row = database.items_by_id.get(guaranteed_template)
            if row is None:
                continue
            rarity_name = str(row.get("DefaultRarity") or "Common")
            specifications.append((
                LootItemDefinition(
                    guaranteed_template,
                    str(row.get("ItemCategory") or "General"),
                    str(row.get("AutoPickUp") or "None"),
                    str(row.get("MinSocketCount") or "0"),
                    str(row.get("MaxSocketCount") or "0"),
                    str(row.get("AppearanceCollection") or ""),
                    slot_types=_tokens(row.get("SlotType")),
                    char_classes=_tokens(row.get("CharClass")),
                    base_enchantments=_resource_ids(row.get("BaseEnchantments")),
                    enchantment_specification=str(row.get("Enchantments") or ""),
                ),
                int(amount),
                max(1, int(player_level)),
                "",
                EQUIPMENT_RARITIES.index(rarity_name)
                if rarity_name in EQUIPMENT_RARITIES else 0,
            ))

        if profile.rank_kind in {"boss", "worldboss"} or "boss" in str(template_id).casefold():
            if boss_drop_settings is None:
                try:
                    from dso_server.gameplay.monster_loot_settings import read_monster_loot_config
                    boss_cfg = read_monster_loot_config().get("boss_drops", {})
                except Exception:
                    boss_cfg = {}
            else:
                boss_cfg = boss_drop_settings

            max_uniques = max(1, int(boss_cfg.get("max_uniques_per_kill", 1)))
            guaranteed = bool(boss_cfg.get("guaranteed_unique", True))
            secret_lair_map = _is_secret_lair_map(
                static_database_path, map_access_id, map_id,
            )

            selected_boss_templates = []
            selected_secret_lair_rune = ""
            if secret_lair_map:
                # Secret Lair Possible Rewards have a fixed 5% chance for one
                # class- and access-tier-matched unique. Do not apply item-find,
                # difficulty, or CMS multipliers, and never force a fallback.
                unique_pool = [
                    str(template)
                    for template, _chance in additional_boss_loot
                    if str(template) not in SECRET_LAIR_LESSER_RUNES
                ]
                if unique_pool and (
                    force_drops
                    or generator.random() < SECRET_LAIR_UNIQUE_DROP_CHANCE
                ):
                    selected_boss_templates.append(
                        generator.choice(unique_pool)
                    )

                # MapConfig uses difficulties 4..10 for Infernal I..VII.
                # Roll one of the five lesser runes independently from the
                # unique item chance, so either reward can drop on one kill.
                infernal_tier = max(
                    0,
                    min(
                        7,
                        int(map_difficulty)
                        - SECRET_LAIR_FIRST_INFERNAL_DIFFICULTY + 1,
                    ),
                )
                rune_chance = infernal_tier / 100.0
                rune_pool = tuple(
                    template
                    for template in SECRET_LAIR_LESSER_RUNES
                    if template in database.items_by_id
                    and str(
                        database.items_by_id[template].get("ItemCategory") or ""
                    ) == "EquipmentGem"
                )
                if rune_pool and infernal_tier and (
                    force_drops or generator.random() < rune_chance
                ):
                    selected_secret_lair_rune = generator.choice(rune_pool)
            elif additional_boss_loot:
                shuffled_loot = list(additional_boss_loot)
                generator.shuffle(shuffled_loot)

                for template_id_drop, chance in shuffled_loot:
                    if force_drops:
                        selected_boss_templates.append(template_id_drop)
                        continue

                    diff_bonus = 1.0 + (max(0, int(map_difficulty)) * 0.10)
                    effective_chance = min(1.0, max(0.0, float(chance)) * item_find_multiplier * diff_bonus * reward_rates["unique_set"])
                    if generator.random() < effective_chance:
                        selected_boss_templates.append(template_id_drop)
                        if len(selected_boss_templates) >= max_uniques:
                            break

                if not selected_boss_templates and guaranteed and not force_drops:
                    chosen_drop = generator.choice(shuffled_loot)
                    selected_boss_templates.append(chosen_drop[0])

            # Encounter-specific bonus items are added after the ordinary
            # boss unique roll so they do not replace or consume its configured
            # unique-drop allowance.
            selected_boss_templates.extend(
                str(template_id_drop)
                for template_id_drop in additional_boss_bonus_loot
                if str(template_id_drop) in database.items_by_id
            )
            for template_id_drop in selected_boss_templates:
                row = database.items_by_id.get(str(template_id_drop))
                if row is None:
                    continue
                rarity_name = str(row.get("DefaultRarity") or "Unique")
                specifications.append((
                    LootItemDefinition(
                        str(template_id_drop),
                        str(row.get("ItemCategory") or "Armor"),
                        str(row.get("AutoPickUp") or "None"),
                        str(row.get("MinSocketCount") or "0"),
                        str(row.get("MaxSocketCount") or "0"),
                        str(row.get("AppearanceCollection") or ""),
                        slot_types=_tokens(row.get("SlotType")),
                        char_classes=_tokens(row.get("CharClass")),
                        base_enchantments=_resource_ids(row.get("BaseEnchantments")),
                        enchantment_specification=str(row.get("Enchantments") or ""),
                    ),
                    1,
                    equipment_item_level,
                    "",
                    EQUIPMENT_RARITIES.index(rarity_name)
                    if rarity_name in EQUIPMENT_RARITIES else 5,
                ))

            if selected_secret_lair_rune:
                row = database.items_by_id[selected_secret_lair_rune]
                specifications.append((
                    LootItemDefinition(
                        selected_secret_lair_rune,
                        "EquipmentGem",
                        str(row.get("AutoPickUp") or "None"),
                        "0",
                        "0",
                        "",
                    ),
                    1,
                    1,
                    "",
                    0,
                ))

        # Apply the database's map-difficulty stack curve in one final pass so
        # every generated Currency item, including future loot-list additions,
        # follows its GroupTags. Event progress uses the same VC curve even
        # for legacy rows that predate the tag.
        specifications = [
            (
                definition,
                _difficulty_scaled_stack_amount(
                    database,
                    definition.template_id,
                    amount,
                    map_difficulty,
                    event_progress=(
                        definition.template_id in event_collectible_ids
                    ),
                    override_multiplier=(
                        currency_stack_multiplier
                        if definition.template_id == "money_vc"
                        else None
                    ),
                )
                if (
                    definition.item_category == "Currency"
                    or definition.template_id in event_collectible_ids
                )
                else amount,
                item_level,
                appearance,
                rarity,
            )
            for definition, amount, item_level, appearance, rarity
            in specifications
        ]

        guarantee_rank = profile.rank_kind
        if guarantee_rank == "monster" or guarantee_rank.startswith((
            "monster_", "monster ",
        )):
            # Legacy content uses many normal-mob rank IDs (for example
            # monster_event and monster_scalingDungeon). One CMS "monster"
            # guarantee applies to all of them.
            guarantee_rank = "monster"
        configured_template_key = str(template_id).casefold()
        chance_reward_entries = []
        for entry in (template_chance_drops or {}).get(
            configured_template_key, ()
        ):
            try:
                chance_percent = float(entry.get("chance_percent", 0))
            except (AttributeError, TypeError, ValueError):
                continue
            if generator.random() * 100.0 >= chance_percent:
                continue
            options = tuple(entry.get("item_options", ()))
            item_template = str(entry.get("template_id", "")).strip()
            if options:
                item_template = str(generator.choice(options)).strip()
            try:
                amount = int(entry.get("amount", 1))
            except (AttributeError, TypeError, ValueError):
                continue
            if item_template and amount > 0:
                chance_reward_entries.append({
                    "template_id": item_template,
                    "amount": amount,
                })
        guaranteed_entries = (
            *(rank_guaranteed_drops or {}).get(guarantee_rank, ()),
            *(template_guaranteed_drops or {}).get(
                configured_template_key, ()
            ),
            *chance_reward_entries,
        )
        for entry in guaranteed_entries:
            if not isinstance(entry, dict):
                continue
            guaranteed_template = str(entry.get("template_id", ""))
            if (
                guaranteed_template.casefold().startswith("mystic_cube_diff_")
                and not mystic_cube_eligible
            ):
                continue
            item_row = database.items_by_id.get(guaranteed_template)
            if item_row is None:
                continue
            try:
                remaining = int(entry.get("amount", 1))
            except (TypeError, ValueError):
                continue
            if remaining <= 0:
                continue
            item_category = str(item_row.get("ItemCategory") or "General")
            rarity_name = str(item_row.get("DefaultRarity") or "Common")
            rarity = (
                EQUIPMENT_RARITIES.index(rarity_name)
                if rarity_name in EQUIPMENT_RARITIES else 0
            )
            definition = LootItemDefinition(
                guaranteed_template,
                item_category,
                str(item_row.get("AutoPickUp") or "None"),
                str(item_row.get("MinSocketCount") or "0"),
                str(item_row.get("MaxSocketCount") or "0"),
                str(item_row.get("AppearanceCollection") or ""),
                slot_types=_tokens(item_row.get("SlotType")),
                char_classes=_tokens(item_row.get("CharClass")),
                base_enchantments=_resource_ids(item_row.get("BaseEnchantments")),
                enchantment_specification=str(item_row.get("Enchantments") or ""),
            )
            is_equipment = (
                item_category in EQUIPMENT_ITEM_CATEGORIES
                or _is_equipment_row(item_row)
            )
            try:
                item_level = (
                    equipment_item_level if is_equipment
                    else max(1, int(item_row.get("CharLevel") or 1))
                )
            except (TypeError, ValueError):
                item_level = equipment_item_level if is_equipment else 1
            appearance = ""
            if definition.appearance_collection:
                appearance = _appearance(
                    database,
                    definition.appearance_collection,
                    item_level,
                    generator,
                    rarity=rarity_name,
                    drop_region=appearance_region,
                )
            max_stack = max(1, int(item_row.get("MaxStackSize") or 1))
            while remaining > 0:
                stack_amount = min(remaining, max_stack)
                specifications.append((
                    definition, stack_amount, item_level, appearance, rarity,
                ))
                remaining -= stack_amount

        if pw_boss_add_only:
            # Adds in PW boss rooms can leave only a Minor Healing Sphere.
            # Keep the authored health-drop chance, while discarding their
            # equipment, currencies, gems, event loot, and configured rewards.
            specifications = [
                specification for specification in specifications
                if specification[0].template_id == "healthglobe_singleTarget"
            ]

        # Vargulf's Claw is a quest-delivery drop, not a probabilistic event
        # reward. Some kill paths use map loot tables while others call this
        # generator without an EventCatalog, so enforce exactly one copy here
        # after every table/rank filter has run.
        from dso_server.gameplay.monster_loot_settings import (
            FULL_MOON_VARGULF_CLAW_ITEM_ID,
            FULL_MOON_VARGULF_TEMPLATE_IDS,
        )
        if str(template_id).casefold() in FULL_MOON_VARGULF_TEMPLATE_IDS:
            claw_row = database.items_by_id.get(
                FULL_MOON_VARGULF_CLAW_ITEM_ID
            )
            if claw_row is not None:
                claw_definition = LootItemDefinition(
                    FULL_MOON_VARGULF_CLAW_ITEM_ID,
                    str(claw_row.get("ItemCategory") or "TrashLoot"),
                    str(claw_row.get("AutoPickUp") or "None"),
                    "0",
                    "0",
                    "",
                )
                specifications = [
                    specification for specification in specifications
                    if specification[0].template_id.casefold()
                    != FULL_MOON_VARGULF_CLAW_ITEM_ID.casefold()
                ]
                specifications.append((claw_definition, 1, 1, "", 0))

        tutorial_weapon_item_template_id = ""
        if tutorial_map:
            # The tutorial uses a deliberately small reward set: common VC
            # and only the authored level-1 gray equipment rewards. Drop-list
            # IDs in the client DB do not carry
            # their server-side contents, so resolve these three rewards from
            # the local class/level eligible equipment templates.
            specifications = [
                specification for specification in specifications
                if specification[0].template_id == "money_vc"
            ]
            if profile.loot_list_id and generator.random() <= min(
                1.0, max(0.0, profile.drop_chance)
            ):
                amount = max(
                    1,
                    round(profile.monster_level * generator.uniform(2.5, 3.5)),
                )
                specifications.append((
                    LootItemDefinition("money_vc", "Currency", "All", "0", "0", ""),
                    amount, 1, "", 0,
                ))

            tutorial_template = str(template_id).casefold()
            tutorial_slot = ""
            if tutorial_template == "a0001_gen_anderworld_creature":
                # This map's authored first generic creature receives the
                # first fixed actor id (0x31000). Other copies keep the normal
                # tutorial Common/money-only drop table.
                first_tutorial_creature = (
                    monster_actor_id is None
                    or int(monster_actor_id) == 0x31000
                )
                if first_tutorial_creature:
                    tutorial_slot = "weapon"
            elif tutorial_template in {
                "a0001_gen_anderworld_creature_1st_loot",
                "a0001_gen_anderworld_creature_2nd_loot",
            }:
                tutorial_slot = "armor"
            if tutorial_slot:
                candidates = list(_equipment_with_regional_appearance(
                    database,
                    _eligible_equipment(database, class_name, 1),
                    item_level=1,
                    region=appearance_region,
                ))
                if tutorial_slot == "weapon":
                    tutorial_weapon_item_template_id = (
                        TUTORIAL_WEAPON_TEMPLATE_BY_CLASS.get(
                            str(class_name).casefold(), "",
                        )
                    )
                    row = database.items_by_id.get(
                        tutorial_weapon_item_template_id
                    )
                    if row is not None:
                        definition = LootItemDefinition(
                            template_id=tutorial_weapon_item_template_id,
                            item_category=str(row.get("ItemCategory") or "Weapon"),
                            auto_pick_up=str(row.get("AutoPickUp") or "None"),
                            min_socket_count=str(row.get("MinSocketCount") or "0"),
                            max_socket_count=str(row.get("MaxSocketCount") or "0"),
                            appearance_collection=str(row.get("AppearanceCollection") or ""),
                            slot_types=_tokens(row.get("SlotType")),
                            char_classes=_tokens(row.get("CharClass")),
                            base_enchantments=_resource_ids(row.get("BaseEnchantments")),
                            enchantment_specification=str(row.get("Enchantments") or ""),
                        )
                    else:
                        definition = None
                else:
                    candidates = [
                        candidate for candidate in candidates
                        if candidate.item_category.casefold() == "armor"
                    ]
                    definition = generator.choice(candidates) if candidates else None
                if definition is not None:
                    appearance = _appearance(
                        database,
                        definition.appearance_collection,
                        1,
                        generator,
                        rarity="Common",
                        drop_region=appearance_region,
                    )
                    specifications.append((definition, 1, 1, appearance, 0))

            map_candidates = {
                str(candidate).strip().casefold()
                for candidate in (map_id, map_access_id)
                if candidate
            }
            if (
                TUTORIAL_GRIMMAG_MAP_ID in map_candidates
                and tutorial_template == TUTORIAL_GRIMMAG_TEMPLATE_ID
            ):
                eligible = _equipment_with_regional_appearance(
                    database,
                    _eligible_equipment(database, class_name, 5),
                    item_level=5,
                    region=appearance_region,
                )
                two_handed_weapons = [
                    candidate for candidate in eligible
                    if candidate.item_category.casefold() == "weapon"
                    and {"righthandslot", "lefthandslot"}.issubset(
                        {slot.casefold() for slot in candidate.slot_types}
                    )
                ]
                if two_handed_weapons:
                    weapon = generator.choice(two_handed_weapons)
                    appearance = _appearance(
                        database,
                        weapon.appearance_collection,
                        5,
                        generator,
                        rarity="Magic",
                        drop_region=appearance_region,
                    )
                    specifications.append((weapon, 1, 5, appearance, 2))

                lowest_gems = database.gems_for_rank("a")
                if lowest_gems:
                    specifications.append((
                        generator.choice(lowest_gems), 1, 1, "", 0,
                    ))

                green_equipment = _eligible_equipment(
                    database, class_name, 5
                )
                green_equipment = _equipment_with_regional_appearance(
                    database,
                    green_equipment,
                    item_level=5,
                    region=appearance_region,
                )
                if green_equipment:
                    for green_item in generator.choices(
                        green_equipment, k=2
                    ):
                        appearance = _appearance(
                            database,
                            green_item.appearance_collection,
                            5,
                            generator,
                            rarity="Uncommon",
                            drop_region=appearance_region,
                        )
                        specifications.append((
                            green_item, 1, 5, appearance, 1,
                        ))

        # Common Yarn is a global Possible Reward in the R225 item catalog,
        # but unlike map-owned event ingredients it has no server-side loot
        # list. Its static MinDropLevel is the eligibility gate; the CMS rate
        # and item-find bonus tune the server's per-kill chance.
        yarn_row = database.items_by_id.get(COMMON_YARN_ITEM_TEMPLATE)
        yarn_min_level = _positive_level(
            yarn_row.get("MinDropLevel") if yarn_row else None,
            30,
        )
        if (
            yarn_row is not None
            and main_enabled
            and profile.monster_level >= yarn_min_level
            and (
                force_drops
                or generator.random() < min(
                    1.0,
                    BASE_COMMON_YARN_DROP_CHANCE
                    * item_find_multiplier
                    * reward_rates["ingredient"],
                )
            )
        ):
            specifications.append((
                LootItemDefinition(
                    COMMON_YARN_ITEM_TEMPLATE,
                    str(yarn_row.get("ItemCategory") or "IngredientItem"),
                    str(yarn_row.get("AutoPickUp") or "None"),
                    "0",
                    "0",
                    "",
                ),
                1,
                max(1, _positive_level(yarn_row.get("RequiredLevel"), 1)),
                "",
                0,
            ))

        positions = _scatter_positions(
            position,
            len(specifications),
            generator,
            position_projector,
            occupied_positions,
        )
        now = datetime.now(timezone.utc)
        drops = []
        item_id = int(next_item_id)
        for (
            definition,
            amount,
            item_level,
            appearance,
            rarity,
        ), item_position in zip(
            specifications, positions, strict=True
        ):
            item_level = _context_item_level(
                database, definition, item_level
            )
            socket_count = (
                _threshold_value(definition.min_socket_count, item_level)
                if definition.item_category not in {"Currency", "InstantConsumable"}
                else 0
            )
            item_row = database.items_by_id.get(definition.template_id, {})
            instance_level = max(1, int(item_level))
            if is_ammunition_item(item_row):
                instance_level = max(
                    1, int(item_row.get("RequiredLevel") or 1)
                )
            is_mercenary = (
                definition.item_category in MERCENARY_EQUIPMENT_CATEGORIES
            )
            is_equipment = (
                is_mercenary
                or definition.item_category in EQUIPMENT_ITEM_CATEGORIES
                or _is_equipment_row(item_row)
            )
            if is_mercenary:
                item_tier = max(database.enchantment_tiers, default=0)
            elif is_equipment and int(map_difficulty) > 0:
                item_tier = _roll_item_tier(database, map_difficulty, generator)
            else:
                item_tier = 0

            enchantment_tier = (
                item_tier
                if item_tier > 0
                else (int(map_difficulty) if int(map_difficulty) in database.enchantment_tiers else 0)
            )

            item = ItemInfo(
                item_id=item_id,
                amount=amount,
                field_08=rarity,
                socket_count=socket_count,
                field_18=generator.randrange(1, 0x8000),
                field_28="none",
                item_level=instance_level,
                field_30=(
                    int(amount)
                    if definition.item_category in {"Currency", "InstantConsumable"}
                    else 0
                ),
                field_34=0,
                field_3c=bool(rarity > 0 and item_row.get("NeedsIdentify", False)),
                field_3d=False,
                template_id=definition.template_id,
                field_100=item_position,
                field_80=appearance,
                field_38=item_tier,
                field_3e=True,
                enchantments=(
                    _roll_item_enchantments(
                        database,
                        definition,
                        class_name=class_name,
                        item_level=instance_level,
                        rarity=rarity,
                        enchantment_tier=enchantment_tier,
                        rng=generator,
                    )
                    # Lootboxes keep their authored rarity (the christmas
                    # presents' glow) but carry no enchantments.
                    if definition.item_category
                    not in {"Currency", "InstantConsumable", "LootGenItem"}
                    else []
                ),
                socketed_templates=[""] * socket_count,
                created_at=(
                    now.year,
                    now.month,
                    now.day,
                    now.hour,
                    now.minute,
                    now.second,
                ),
            )
            if definition.item_category not in {"Currency", "InstantConsumable"}:
                item.field_30 = item_stack_vc_value(item, item_row)
                item.field_34 = equipment_melt_value(
                    item,
                    item_row,
                    database.enchantments_by_id,
                    base_tier_factors_by_tier=(
                        database.base_enchantment_tier_factors
                    ),
                )
            drops.append(
                WorldLootDrop(item, definition.item_category, definition.auto_pick_up)
            )
            item_id += 1
        return WorldLootGeneration(profile, tuple(drops), item_id)
    finally:
        database.close()


def encode_new_item_batch(
    drops: tuple[WorldLootDrop, ...] | list[WorldLootDrop], *, actor_id: int = 0
) -> tuple[bytes, int]:
    if not drops:
        raise ValueError("NewItem batch requires at least one drop")
    writer = BitWriter()
    writer.write_uint8(0x85)
    for index, drop in enumerate(drops):
        if index:
            writer.write_uint8(0xFF)
        writer.write_bytes(NEW_ITEM_COMMAND.to_bytes(2, "little"))
        encode_item_info(writer, drop.item)
        writer.write_uint32_le(actor_id)
    writer.write_uint8(0xFF)
    return writer.finish()


def decode_new_item_batch(
    payload: bytes, bit_length: int
) -> tuple[tuple[ItemInfo, int], ...]:
    reader = BitReader(payload, bit_length)
    if reader.read_uint8() != 0x85:
        raise ValueError("NewItem message is not a server batch")
    result = []
    while True:
        command_id = int.from_bytes(reader.read_bytes(2), "little")
        if command_id != NEW_ITEM_COMMAND:
            raise ValueError(f"expected NewItem 0x002d, got 0x{command_id:04x}")
        result.append((decode_item_info(reader), reader.read_uint32_le()))
        if reader.read_uint8() != 0xFF:
            raise ValueError("NewItem command is not followed by 0xff")
        if not reader.remaining:
            break
    return tuple(result)


def encode_discard_item_batch(
    item_ids: tuple[int, ...] | list[int],
    *,
    notify: bool = False,
    actor_id: int = 0,
) -> tuple[bytes, int]:
    if not item_ids:
        raise ValueError("DiscardItem batch requires at least one item")
    writer = BitWriter()
    writer.write_uint8(0x85)
    for index, item_id in enumerate(item_ids):
        if index:
            writer.write_uint8(0xFF)
        writer.write_bytes(DISCARD_ITEM_COMMAND.to_bytes(2, "little"))
        writer.write_uint32_le(int(item_id))
        writer.write_uint32_le(actor_id)
    writer.write_uint8(0xFF)
    return writer.finish()


def encode_pickup_info_batch(
    template_id: str,
    *,
    actor_id: int = 0,
) -> tuple[bytes, int]:
    """Publish the retail post-pickup staging notification.

    The native ``PickupInfoCommand`` serializer writes one resource-id string.
    The recorded boss session sends the picked template (for example
    ``money_vc``), followed by the normal server actor context.
    """

    if not template_id:
        raise ValueError("PickupInfo requires a template id")
    writer = BitWriter()
    writer.write_uint8(0x85)
    writer.write_bytes(PICKUP_INFO_COMMAND.to_bytes(2, "little"))
    writer.write_string(str(template_id))
    writer.write_uint32_le(int(actor_id))
    writer.write_uint8(0xFF)
    return writer.finish()


def decode_pickup_info_batch(
    payload: bytes, bit_length: int
) -> tuple[str, int]:
    reader = BitReader(payload, bit_length)
    if reader.read_uint8() != 0x85:
        raise ValueError("PickupInfo message is not a server batch")
    command_id = int.from_bytes(reader.read_bytes(2), "little")
    if command_id != PICKUP_INFO_COMMAND:
        raise ValueError(f"expected PickupInfo 0x0065, got 0x{command_id:04x}")
    result = (reader.read_string(), reader.read_uint32_le())
    if reader.read_uint8() != 0xFF or reader.remaining:
        raise ValueError("PickupInfo has trailing data")
    return result


def _write_currency_changed_body(
    writer: BitWriter, value: CurrencyChanged
) -> None:
    if len(value.values) != 3:
        raise ValueError("CurrencyChanged requires three uint32 values")
    writer.write_uint32_le(value.currency_type)
    writer.write_uint64_le(value.amount)
    for number in value.values:
        writer.write_uint32_le(number)
    writer.write_uint64_le(value.delta)
    writer.write_bool(value.notify)


def _read_currency_changed_body(reader: BitReader) -> CurrencyChanged:
    return CurrencyChanged(
        reader.read_uint32_le(),
        reader.read_uint64_le(),
        tuple(reader.read_uint32_le() for _ in range(3)),
        reader.read_uint64_le(),
        reader.read_bool(),
    )


def _loot_received_currency_type(drop: WorldLootDrop) -> int:
    if drop.item.template_id in GOLD_ITEM_TEMPLATES:
        return 0
    if drop.item.template_id == ANDERMANT_ITEM_TEMPLATE:
        return 1
    if drop.item.template_id == WISDOM_ITEM_TEMPLATE:
        # The client's loot-received case shows types 3 and 5 as GrindCurrency
        # (the violet text); its currency names put Ancient Wisdom at 3.
        return 3
    if drop.item.template_id == MATERI_FRAGMENT_ITEM_TEMPLATE:
        # The generic received-item toast names the fragment and its amount;
        # the grind-currency toast is not displayed for this wallet item.
        return 7
    if drop.item.template_id == REALM_FRAGMENT_ITEM_TEMPLATE:
        # The client renders type 5 as GrindCurrency for realm fragments.
        return 5
    if str(drop.item_category).strip().casefold() == "itemcurrency":
        # Other currencies backed by the game-currency wallet use the same
        # client toast as realm fragments.
        return 5
    raise ValueError(
        f"item {drop.item.template_id!r} is not a direct currency"
    )


def inventory_loot_text_type(item_category: str) -> int | None:
    """Known loot-received text kind for auto-picked items.

    The 2026-10-28 amphora capture showed 6 for the event's progress key and
    7 for Draken (another session: 7 for an ore ingredient). ItemCurrency
    drops that stay in inventory and instant consumables use the same generic
    received-item text.
    """

    category = str(item_category).strip().casefold()
    return {
        "key": 6,
        "noautousecurrency": 7,
        "ingredientitem": 7,
        "itemcurrency": 7,
        "instantconsumable": 7,
    }.get(category)


def _write_loot_received(
    writer: BitWriter, drop: WorldLootDrop, actor_id: int,
    text_type: int | None = None,
) -> None:
    """MessageCommand 0x19: the "<amount> <currency> received" text over the player."""

    writer.write_bytes(MESSAGE_COMMAND.to_bytes(2, "little"))
    writer.write_uint8(LOOT_RECEIVED_MESSAGE)
    writer.write_uint32_le(4)
    writer.write_uint8(1)
    writer.write_uint32_le(
        _loot_received_currency_type(drop) if text_type is None else int(text_type)
    )
    writer.write_uint8(1)
    writer.write_uint32_le(max(0, int(drop.item.amount)))
    writer.write_uint8(4)
    writer.write_uint32_le(int(drop.item.item_id))
    writer.write_uint8(2)
    writer.write_string(drop.item.template_id)
    writer.write_uint32_le(int(actor_id))
    writer.write_uint8(0xFF)


def encode_wisdom_pickup_response(drop: WorldLootDrop, *, actor_id: int) -> tuple[bytes, int]:
    """Ancient Wisdom pickup text, discard, and PickupInfo in one batch.

    Wisdom is credited to talent progression, not to a wallet, so no currency
    state follows; keep the loot notification and world-item removal together
    so the client cannot retain a picked drop until its next map refresh.
    """

    if drop.item.template_id != WISDOM_ITEM_TEMPLATE:
        raise ValueError("wisdom pickup requires the wisdom item")
    writer = BitWriter()
    writer.write_uint8(0x85)
    _write_loot_received(writer, drop, actor_id)
    writer.write_bytes(DISCARD_ITEM_COMMAND.to_bytes(2, "little"))
    writer.write_uint32_le(int(drop.item.item_id))
    writer.write_uint32_le(0)
    writer.write_uint8(0xFF)
    writer.write_bytes(PICKUP_INFO_COMMAND.to_bytes(2, "little"))
    writer.write_string(drop.item.template_id)
    writer.write_uint32_le(0)
    writer.write_uint8(0xFF)
    return writer.finish()


def encode_world_pickup_response(
    drop: WorldLootDrop,
    *,
    actor_id: int,
    currency: CurrencyChanged | None = None,
    game_currency: GameCurrencyChanged | None = None,
    inventory: InventoryLootMutation | None = None,
    loot_text_type: int | None = None,
    suppress_pickup_info: bool = False,
) -> tuple[bytes, int]:
    """Serialize the retail pickup transaction as one ordered command batch.

    Retail does not publish the discard, pickup notification, and destination
    state as independent application messages. Currency pickup additionally
    begins with ``MessageCommand`` type ``0x19`` so the still-registered world
    item can anchor the loot text before ``DiscardItem`` removes it. Automatic
    bag pickups can also publish the matching loot-received text before the
    world item is discarded.
    """

    if game_currency is not None:
        if currency is not None or inventory is not None:
            raise ValueError("game-currency pickup requires only wallet state")
    elif drop.item_category == "Currency":
        if currency is None or inventory is not None:
            raise ValueError("currency pickup requires only currency state")
    elif drop.item_category == "InstantConsumable":
        if currency is not None or game_currency is not None or inventory is not None:
            raise ValueError("instant pickup has no persistent state")
    elif inventory is None or currency is not None:
        raise ValueError("inventory pickup requires only inventory mutation")

    is_equipment = is_equipment_item_category(drop.item_category)
    writer = BitWriter()
    writer.write_uint8(0x85)
    if currency is not None or game_currency is not None:
        _write_loot_received(writer, drop, actor_id)
    elif loot_text_type is not None and not is_equipment:
        _write_loot_received(writer, drop, actor_id, loot_text_type)

    writer.write_bytes(DISCARD_ITEM_COMMAND.to_bytes(2, "little"))
    writer.write_uint32_le(int(drop.item.item_id))
    writer.write_uint32_le(0)
    writer.write_uint8(0xFF)
    # PickupInfo stages the generic item notification. Equipment uses its
    # inventory allocation, and Materi uses its loot-received text, so neither
    # should also get this item-card notification.
    include_pickup_info = (
        not is_equipment
        and drop.item.template_id != MATERI_FRAGMENT_ITEM_TEMPLATE
        and not suppress_pickup_info
    )
    if include_pickup_info:
        writer.write_bytes(PICKUP_INFO_COMMAND.to_bytes(2, "little"))
        writer.write_string(drop.item.template_id)
        writer.write_uint32_le(0)

    if currency is not None:
        if include_pickup_info:
            writer.write_uint8(0xFF)
        writer.write_bytes(CURRENCY_CHANGED_COMMAND.to_bytes(2, "little"))
        _write_currency_changed_body(writer, currency)
        writer.write_uint32_le(int(actor_id))
    elif game_currency is not None:
        if include_pickup_info:
            writer.write_uint8(0xFF)
        writer.write_bytes(GAME_CURRENCY_CHANGED_COMMAND.to_bytes(2, "little"))
        write_game_currency_changed_body(writer, game_currency)
        writer.write_uint32_le(int(actor_id))
    elif inventory is not None:
        if is_equipment:
            # Keep the allocation incremental. Replaying the full inventory
            # as an allocation attempts to place already-occupied storage
            # slots again and asserts in the client.
            equipment_delta = copy.deepcopy(inventory.delta)
            # Preserve changed_item_ids: when the pickup rekeys an existing
            # stack, the client must release the old ID's occupied slot
            # before allocating the replacement ID in that same slot.
            for state_index, state in enumerate((equipment_delta, inventory.final)):
                if state_index:
                    writer.write_uint8(0xFF)
                writer.write_bytes(INVENTORY_INFO_COMMAND.to_bytes(2, "little"))
                write_inventory_info_body(writer, state)
                writer.write_uint32_le(int(actor_id))
        else:
            for state_index, state in enumerate((inventory.delta, inventory.final)):
                if include_pickup_info or state_index > 0:
                    writer.write_uint8(0xFF)
                writer.write_bytes(INVENTORY_INFO_COMMAND.to_bytes(2, "little"))
                write_inventory_info_body(writer, state)
                writer.write_uint32_le(int(actor_id))
    writer.write_uint8(0xFF)
    return writer.finish()


def decode_world_pickup_response(
    payload: bytes, bit_length: int
) -> WorldPickupResponse:
    """Decode the fully modeled pickup topology used by the local server."""

    reader = BitReader(payload, bit_length)
    if reader.read_uint8() != 0x85:
        raise ValueError("world pickup response is not a server batch")
    command_id = int.from_bytes(reader.read_bytes(2), "little")
    loot_received = None
    if command_id == MESSAGE_COMMAND:
        message_type = reader.read_uint8()
        if message_type != LOOT_RECEIVED_MESSAGE:
            raise ValueError(f"unexpected pickup message type {message_type}")
        if reader.read_uint32_le() != 4:
            raise ValueError("loot-received message requires four arguments")
        if reader.read_uint8() != 1:
            raise ValueError("loot currency type is not an integer")
        currency_type = reader.read_uint32_le()
        if reader.read_uint8() != 1:
            raise ValueError("loot amount is not an integer")
        amount = reader.read_uint32_le()
        if reader.read_uint8() != 4:
            raise ValueError("loot item id is not an item-id argument")
        message_item_id = reader.read_uint32_le()
        if reader.read_uint8() != 2:
            raise ValueError("loot template is not a string argument")
        message_template = reader.read_string()
        message_actor_id = reader.read_uint32_le()
        loot_received = LootReceivedMessage(
            currency_type,
            amount,
            message_item_id,
            message_template,
            message_actor_id,
        )
        if reader.read_uint8() != 0xFF:
            raise ValueError("loot message is not followed by a marker")
        command_id = int.from_bytes(reader.read_bytes(2), "little")

    if command_id != DISCARD_ITEM_COMMAND:
        raise ValueError(
            f"expected DiscardItem 0x002e, got 0x{command_id:04x}"
        )
    item_id = reader.read_uint32_le()
    discard_actor_id = reader.read_uint32_le()
    if reader.read_uint8() != 0xFF:
        raise ValueError("DiscardItem is not followed by a marker")
    command_id = int.from_bytes(reader.read_bytes(2), "little")
    template_id = ""
    pickup_actor_id = 0
    pending_state_command = None
    if command_id == PICKUP_INFO_COMMAND:
        template_id = reader.read_string()
        pickup_actor_id = reader.read_uint32_le()
    else:
        # Equipment pickup responses omit PickupInfo and begin their inventory
        # state immediately after DiscardItem's separator marker.
        pending_state_command = command_id

    currency = None
    game_currency = None
    inventory_states = []
    state_actor_ids = []
    while True:
        if pending_state_command is None:
            if reader.read_uint8() != 0xFF:
                raise ValueError("pickup command is not followed by a marker")
            if not reader.remaining:
                break
            command_id = int.from_bytes(reader.read_bytes(2), "little")
        else:
            command_id = pending_state_command
            pending_state_command = None
        if command_id == CURRENCY_CHANGED_COMMAND:
            if currency is not None or game_currency is not None or inventory_states:
                raise ValueError("duplicate or mixed pickup destination state")
            currency = _read_currency_changed_body(reader)
            state_actor_ids.append(reader.read_uint32_le())
        elif command_id == GAME_CURRENCY_CHANGED_COMMAND:
            if currency is not None or game_currency is not None or inventory_states:
                raise ValueError("duplicate or mixed pickup destination state")
            game_currency = read_game_currency_changed_body(reader)
            state_actor_ids.append(reader.read_uint32_le())
        elif command_id == INVENTORY_INFO_COMMAND:
            if currency is not None or game_currency is not None:
                raise ValueError("mixed currency and inventory pickup state")
            inventory_states.append(read_inventory_info_body(reader))
            state_actor_ids.append(reader.read_uint32_le())
        else:
            raise ValueError(
                f"unmodeled pickup state command 0x{command_id:04x}"
            )

    if loot_received is not None:
        if loot_received.item_id != item_id:
            raise ValueError("loot message and discard item ids disagree")
        if template_id and loot_received.template_id != template_id:
            raise ValueError("loot message and pickup templates disagree")
    return WorldPickupResponse(
        loot_received,
        item_id,
        False,
        discard_actor_id,
        template_id,
        pickup_actor_id,
        currency,
        tuple(inventory_states),
        tuple(state_actor_ids),
        game_currency,
    )


def decode_pickup_item(payload: bytes, bit_length: int | None = None) -> int:
    if bit_length is None:
        bit_length = len(payload) * 8
    reader = BitReader(payload, bit_length)
    if reader.read_uint8() != 0x8B:
        raise ValueError("PickupItem is not a client command")
    command_id = int.from_bytes(reader.read_bytes(2), "little")
    if command_id != PICKUP_ITEM_COMMAND:
        raise ValueError(f"expected PickupItem 0x0064, got 0x{command_id:04x}")
    item_id = reader.read_uint32_le()
    if reader.remaining:
        padding = reader.remaining
        if padding >= 8 or reader.read_bits(padding):
            raise ValueError("PickupItem has trailing data")
    return item_id


def credit_currency_drop(
    state: CurrencyChanged, drop: WorldLootDrop
) -> CurrencyChanged:
    """Credit a ground currency item using its denomination value."""

    amount = max(0, int(drop.item.amount))
    if drop.item.template_id == ANDERMANT_ITEM_TEMPLATE:
        value = int(state.currency_type) + amount
        if value > 0xFFFFFFFF:
            raise ValueError("Andermant balance overflows uint32")
        return CurrencyChanged(
            value, state.amount, state.values, state.delta, True,
            wallet_base=state.wallet_base,
        )
    coin_value = VIRTUAL_COIN_ITEM_VALUES.get(drop.item.template_id)
    if coin_value is not None:
        value = int(state.amount) + amount * coin_value
        if value > 0xFFFFFFFFFFFFFFFF:
            raise ValueError("gold balance overflows uint64")
        return CurrencyChanged(
            state.currency_type, value, state.values, state.delta, True,
            wallet_base=state.wallet_base,
        )
    raise ValueError(f"item {drop.item.template_id!r} is not a direct currency")


def add_world_drop_to_inventory(
    info: InventoryInfo, drop: WorldLootDrop, *, max_stack_size: int = 1,
    next_item_id: int = 0, reserved_item_ids=(),
    ingredient_bag: bool = False,
) -> InventoryLootMutation:
    """Move one non-currency world item to its configured inventory bag.

    A stack it lands on is reissued under a fresh id, past ``next_item_id``
    and every ``reserved_item_ids`` (the items still on the ground: one loot's
    drops have consecutive ids, so the inventory's highest id + 1 can be the
    next drop's, which then could no longer be picked up). Ingredient-bag
    items use the inventory's dedicated ``field_180`` allocation and do not
    consume an ordinary storage slot.
    """

    if drop.item_category in {"Currency", "InstantConsumable"}:
        raise ValueError(f"{drop.item_category} is not stored in ordinary inventory")
    inventory = copy.deepcopy(info)
    if any(item.item_id == drop.item.item_id for item in inventory.items):
        raise ValueError(f"inventory already contains item {drop.item.item_id}")
    stored = copy.deepcopy(drop.item)
    stored.quest_id = drop.quest_id
    stored.field_100 = (0.0, 0.0, 0.0)
    changed_item_ids: list[int] = []
    replacements: dict[int, int] = {}
    remaining = max(1, int(stored.amount))
    maximum = max(1, int(max_stack_size))
    for old_item in tuple(inventory.items):
        in_destination = (
            int(old_item.item_id) in inventory.field_180
            if ingredient_bag
            else (
                int(old_item.item_id) in inventory.storage_58
                or int(old_item.item_id) in inventory.storage_80
            )
        )
        if (
            remaining <= 0 or old_item.template_id != stored.template_id
            or old_item.quest_id != stored.quest_id
            or int(old_item.amount) >= maximum
            or not in_destination
            or old_item.field_1c != stored.field_1c
            or old_item.field_04 != stored.field_04
            or old_item.item_level != stored.item_level
            or old_item.enchantments or stored.enchantments
            or old_item.socketed_templates or stored.socketed_templates
            or old_item.socketed_runes or stored.socketed_runes
        ):
            continue
        added = min(remaining, maximum - int(old_item.amount))
        new_id = max(
            [int(item.item_id) for item in inventory.items]
            + [int(stored.item_id), int(next_item_id) - 1]
            + [int(value) for value in reserved_item_ids]
        ) + 1
        reserved_item_ids = (*reserved_item_ids, new_id)
        replacement = replace(
            old_item,
            item_id=new_id,
            amount=int(old_item.amount) + added,
            field_18=new_id & 0xFFFF,
            field_30=(
                (int(old_item.field_30) // max(1, int(old_item.amount)))
                * (int(old_item.amount) + added)
            ),
        )
        inventory.items[inventory.items.index(old_item)] = replacement
        for values in (
            inventory.equipment_slots, inventory.storage_58,
            inventory.storage_80, inventory.storage_a8, inventory.storage_d0,
        ):
            if int(old_item.item_id) in values:
                values[new_id] = values.pop(int(old_item.item_id))
        for values in (inventory.field_f8, inventory.field_118, inventory.field_180):
            for index, value in enumerate(values):
                if int(value) == int(old_item.item_id):
                    values[index] = new_id
        changed_item_ids.append(int(old_item.item_id))
        replacements[new_id] = int(old_item.item_id)
        remaining -= added
        if remaining <= 0:
            break
    if remaining > 0:
        stored.amount = remaining
        inventory.items.append(stored)
        if ingredient_bag:
            inventory.field_180.append(int(stored.item_id))
            if stored.template_id not in inventory.field_1a0:
                inventory.field_1a0.append(stored.template_id)
        else:
            location = free_inventory_location(inventory)
            if location is None:
                raise ValueError("ordinary inventory storage is full")
            storage_name, slot = location
            getattr(inventory, storage_name)[stored.item_id] = slot
    # Return changed stacks as authoritative item records; the pickup delta
    # also carries their retail ID replacement map.
    inventory.changed_item_ids = []
    inventory.field_158 = {}
    inventory.field_1e0 = False

    # Even with field_1e0=true, the client applies the equipment map as the
    # complete authoritative allocation. An empty map therefore unequips
    # everything. Carry the current allocation while limiting item/storage
    # records to the newly picked object.
    delta = copy.deepcopy(inventory)
    changed_ids = set(replacements) | {int(stored.item_id)}
    delta.items = [
        copy.deepcopy(item) for item in inventory.items
        if int(item.item_id) in changed_ids
    ]
    delta.equipment_slots = copy.deepcopy(inventory.equipment_slots)
    for name in ("storage_58", "storage_80", "storage_a8", "storage_d0"):
        allocation = getattr(inventory, name)
        setattr(delta, name, {
            int(allocated_id): int(slot)
            for allocated_id, slot in allocation.items()
            if int(allocated_id) in changed_ids
        })
    delta.field_f8 = []
    delta.field_118 = []
    delta.changed_item_ids = changed_item_ids
    delta.field_158 = replacements
    delta.field_180 = (
        copy.deepcopy(inventory.field_180) if ingredient_bag else []
    )
    delta.field_1a0 = (
        copy.deepcopy(inventory.field_1a0) if ingredient_bag else []
    )
    delta.field_1e0 = True

    # The second retail InventoryInfo closes the transaction. It also needs
    # the authoritative equipment map: an empty map is a real clear request,
    # not an omitted field.
    final = copy.deepcopy(inventory)
    final.items = []
    final.equipment_slots = copy.deepcopy(inventory.equipment_slots)
    final.storage_58 = {}
    final.storage_80 = {}
    final.storage_a8 = {}
    final.storage_d0 = {}
    final.field_f8 = []
    final.field_118 = []
    final.changed_item_ids = []
    final.field_158 = {}
    final.field_180 = (
        copy.deepcopy(inventory.field_180) if ingredient_bag else []
    )
    final.field_1a0 = (
        copy.deepcopy(inventory.field_1a0) if ingredient_bag else []
    )
    return InventoryLootMutation(inventory, delta, final)
