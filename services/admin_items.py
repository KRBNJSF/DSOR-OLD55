"""Item metadata and validated, template-aware equipment booking options."""

from contextlib import closing
from functools import lru_cache
import html
import os
from pathlib import Path
import re
import sqlite3
import unicodedata
import xml.etree.ElementTree as ElementTree

from dataclasses import replace
from dso_server.paths import DEFAULT_LANGUAGE_ROOT, PACKAGE_ROOT
from dso_server.protocol.commerce_protocol import load_purchase_item_definition, add_purchased_item
from dso_server.protocol.inventory_codec import InventoryInfo
from dso_server.protocol.character_selection import CLASS_NAMES
from dso_server.protocol.world_loot_protocol import (
    _is_equipment_row, EQUIPMENT_RARITIES, MERCENARY_EQUIPMENT_CATEGORIES,
    roll_new_equipment_enchantments,
)


# Locales are only used to label item templates, so the first readable one wins.
LANGUAGE_PREFERENCE = ("tr", "en", "de", "ru", "cs", "bg", "ar")

# Fallback language roots when DSO_LANGUAGE_DIR is not set and data/language/<locale> is empty.
_FALLBACK_LANGUAGE_ROOTS = [
    PACKAGE_ROOT / "cdndata" / "export_win32" / "language",
]


def _has_locale_files(directory):
    """True if a directory contains at least one db.*.xml file."""
    return any(Path(directory).glob("db.*.xml"))


def item_language_directory():
    """The client locale folder that supplies item titles, or None for template names."""
    wanted = str(os.getenv("DSO_ITEM_LANGUAGE", "")).strip().casefold()
    if wanted:
        candidate = DEFAULT_LANGUAGE_ROOT / wanted
        if candidate.is_dir() and _has_locale_files(candidate):
            return candidate
        # Also check fallback roots (e.g., cdndata/export_win32/language/tr).
        for root in _FALLBACK_LANGUAGE_ROOTS:
            candidate = root / wanted
            if candidate.is_dir() and _has_locale_files(candidate):
                return candidate
        return None
    # Keep locale preference ahead of root preference so a German fallback
    # cannot override Turkish or English files shipped with the client.
    for name in LANGUAGE_PREFERENCE:
        for root in (DEFAULT_LANGUAGE_ROOT, *_FALLBACK_LANGUAGE_ROOTS):
            candidate = root / name
            if candidate.is_dir() and _has_locale_files(candidate):
                return candidate
    return None


@lru_cache(maxsize=64)
def locale_titles(language_directory):
    """Index every ``db.*.xml`` locale key the client would display."""
    titles = {}
    if language_directory is None:
        return titles
    for path in sorted(Path(language_directory).glob("db.*.xml")):
        for entry in ElementTree.parse(path).getroot().iter("item"):
            key = str(entry.get("name") or "")
            text = str(entry.text or "").strip()
            if key and text:
                titles[key] = text
    return titles


def item_language_directories(display_directory=None):
    """Return the configured display locale and English for item searches."""
    roots = (DEFAULT_LANGUAGE_ROOT, *_FALLBACK_LANGUAGE_ROOTS)
    directories = []
    if display_directory is None:
        display_directory = item_language_directory()
    if display_directory is not None:
        directories.append(display_directory)
    for root in roots:
        english_directory = root / "en"
        if (english_directory.is_dir() and _has_locale_files(english_directory)
                and english_directory not in directories):
            directories.append(english_directory)
            break
    return tuple(directories)


def _display_name(titles, template_id, name, locale_key):
    localized = titles.get(str(locale_key or ""))
    if not localized or localized.startswith("Localize:"):
        # Cosmetic templates often leave LocaleIdTitle empty even though the
        # client resolves their display name from db.switchable.xml using
        # ``<template id>Title`` (for example epicmount_doomhound_01Title).
        localized = titles.get(f"{template_id}Title")
    if localized and not localized.startswith("Localize:"):
        return localized
    return str(name or "").strip() or str(template_id)


def normalize_item_search(value):
    """Normalize plain user input and rich-text localized item titles alike."""
    text = html.unescape(str(value or ""))
    text = re.sub(r"<[^>]*>", " ", text)
    text = unicodedata.normalize("NFKD", text)
    text = "".join(char for char in text if not unicodedata.combining(char))
    return " ".join(text.casefold().replace("ı", "i").split())


def item_search_match(query, value):
    """Match a query against a localized name, including names with markup."""
    return item_search_match_normalized(
        normalize_item_search(query), normalize_item_search(value)
    )


def item_search_match_normalized(wanted, candidate):
    """Match already-normalized search text without repeating Unicode work."""
    if not wanted or not candidate:
        return False
    if wanted in candidate:
        return True
    # In-game titles can insert rarity or formatting tokens between words.
    # Matching all query words also allows a user to omit those separators.
    return all(token in candidate for token in wanted.split())


@lru_cache(maxsize=4)
def _catalog(static_database_path, language_directory, search_language_directories):
    titles = locale_titles(language_directory)
    search_titles = tuple(locale_titles(directory) for directory in search_language_directories)
    with closing(sqlite3.connect(
            Path(static_database_path).resolve().as_uri() + "?mode=ro", uri=True)) as db:
        rows = db.execute(
            "SELECT Id,Name,LocaleIdTitle,ItemCategory,DefaultRarity,RequiredLevel,MaxStackSize,SlotType "
            "FROM _Template_Item").fetchall()
    catalog = []
    for row in rows:
        template_id = str(row[0])
        template_name = str(row[1] or "").strip()
        locale_key = str(row[2] or "")
        name = _display_name(titles, template_id, template_name, locale_key)
        category = str(row[3] or "")
        search_names = {name, template_name}
        localized_names = []
        for directory, localized_titles in zip(search_language_directories, search_titles):
            for key in (locale_key, f"{template_id}Title"):
                localized = str(localized_titles.get(key) or "").strip()
                if localized and not localized.startswith("Localize:"):
                    search_names.add(localized)
                    localized_names.append((directory.name, localized))
        normalized_search_values = tuple({
            normalize_item_search(value)
            for value in (template_id, category, name, template_name, *search_names)
            if value
        })
        normalized_localized_names = tuple(
            (locale, localized_name, normalize_item_search(localized_name))
            for locale, localized_name in dict.fromkeys(localized_names)
        )
        catalog.append({
            "template_id": template_id, "category": category,
            "name": name, "template_name": template_name,
            "search_names": tuple(sorted(search_names, key=str.casefold)),
            "localized_names": tuple(dict.fromkeys(localized_names)),
            "normalized_search_values": normalized_search_values,
            "normalized_localized_names": normalized_localized_names,
            "rarity": row[4], "required_level": row[5], "max_stack_size": row[6], "slot_types": row[7],
        })
    return tuple(catalog)


def item_catalog(static_database_path):
    """All item templates, indexed for the display locale and English searches."""
    language_directory = item_language_directory()
    return _catalog(Path(static_database_path).resolve(), language_directory,
                    item_language_directories(language_directory))


def item_slot_catalog(static_database_path):
    """Slot types present in this build's item templates, in stable order."""
    slots = set()
    for item in item_catalog(static_database_path):
        slots.update(value.strip() for value in str(item["slot_types"] or "").replace(";", ",").split(",")
                     if value.strip())
    return tuple(sorted(slots, key=str.casefold))


def socket_limit(schedule, level):
    """Resolve either a constant or the game's level:value socket progression."""
    text = str(schedule or "0")
    if ":" not in text:
        return max(0, min(255, int(text)))
    result = 0
    for entry in text.split(","):
        if entry.strip():
            threshold, count = map(int, entry.split(":"))
            if level >= threshold:
                result = count
    return max(0, min(255, result))


def item_metadata(path, template_id):
    definition = load_purchase_item_definition(path, template_id)
    with closing(sqlite3.connect(Path(path).resolve().as_uri() + "?mode=ro", uri=True)) as db:
        db.row_factory = sqlite3.Row
        columns = {entry[1] for entry in db.execute("PRAGMA table_info(_Template_Item)")}
        icon_column = "IconConfiguration" if "IconConfiguration" in columns else "IconBrush"
        row = dict(db.execute(
            f"SELECT Id,ItemCategory,SlotType,{icon_column} AS IconConfiguration,CharClass,MaxSocketCount,Name,LocaleIdTitle "
            "FROM _Template_Item WHERE Id=?", (template_id,),
        ).fetchone())
        tiers = sorted({0, *(int(r[0]) for r in db.execute("SELECT Tier FROM _Template_EnchantmentTiers"))})
    equipment = _is_equipment_row(row)
    item_tiers = ([max(tiers)] if str(row["ItemCategory"] or "") in MERCENARY_EQUIPMENT_CATEGORIES
                  else tiers)
    rarities = list(range(5)) if definition.rarity < 5 else [definition.rarity]
    return {
        "template_id": template_id, "category": definition.item_category,
        "name": _display_name(locale_titles(item_language_directory()), template_id,
                              row.get("Name"), row.get("LocaleIdTitle")),
        "template_name": str(row.get("Name") or "").strip(),
        "equipment": equipment, "rarity": definition.rarity,
        "rarity_name": EQUIPMENT_RARITIES[definition.rarity],
        "max_stack_size": definition.max_stack_size, "required_level": definition.required_level,
        "min_level": definition.minimum_item_level, "max_level": definition.maximum_item_level,
        "slot_types": list(definition.slot_types),
        "classes": [v for v in str(row["CharClass"] or "").replace(";", ",").split(",") if v],
        "socket_limits": [socket_limit(row["MaxSocketCount"], level)
                          for level in range(definition.maximum_item_level + 1)],
        "rarities": [{"value": value, "name": EQUIPMENT_RARITIES[value]} for value in rarities],
        "enchantment_tiers": tiers,
        "item_tiers": item_tiers,
        "bookable": definition.item_category not in {"Currency", "InstantConsumable"},
        "destination": "Ingredients" if definition.ingredient_bag else "Inventory",
    }


def equipment_options(metadata, options, *, level=1):
    if options is None:
        options = {}
    if not isinstance(options, dict):
        raise ValueError("item options must be an object")
    if not metadata["equipment"]:
        if options:
            raise ValueError("non-equipment items support stack size only")
        return {}
    allowed = {"item_level", "rarity", "socket_count", "item_tier", "enchantment_tier", "roll_quality"}
    if options.keys() - allowed:
        raise ValueError("unknown equipment option")
    result = {"item_level": min(metadata["max_level"], max(metadata["min_level"], level)),
              "rarity": metadata["rarity"], "socket_count": 0,
              "item_tier": metadata["item_tiers"][0],
              "enchantment_tier": 0, "roll_quality": None, **options}
    for field in allowed - {"roll_quality"}:
        if type(result[field]) is not int:
            raise ValueError(f"{field} must be a whole number")
    if not metadata["min_level"] <= result["item_level"] <= metadata["max_level"]:
        raise ValueError("item level is outside the template's allowed range")
    if result["rarity"] not in [r["value"] for r in metadata["rarities"]]:
        raise ValueError("rarity is not supported by this template")
    if result["item_tier"] not in metadata["item_tiers"]:
        raise ValueError("unknown item tier")
    if not 0 <= result["socket_count"] <= metadata["socket_limits"][result["item_level"]]:
        raise ValueError("socket count exceeds this template's limit at the selected level")
    if result["enchantment_tier"] not in metadata["enchantment_tiers"]:
        raise ValueError("unknown enchantment tier")
    quality = result["roll_quality"]
    if quality is not None and (type(quality) is not int or not 0 <= quality <= 100):
        raise ValueError("roll quality must be a whole percentage from 0 to 100, or null for random")
    return result


def validate_equipment_rolls(path, metadata, options, class_id):
    """Check enchantment compatibility before accepting an undeliverable booking.

    Some crafting bases have no enchantment affinities; their higher-rarity
    combinations must report the game's normal validation error at creation.
    """
    definition = replace(load_purchase_item_definition(path, metadata["template_id"]),
                         rarity=options["rarity"], max_stack_size=1)
    inventory = InventoryInfo()
    add_purchased_item(inventory, definition, 1, next_item_id=1, item_level=options["item_level"])
    class_name = CLASS_NAMES.get(class_id, "mage")
    if metadata["classes"] and class_name not in metadata["classes"]:
        class_name = metadata["classes"][0]
    roll_new_equipment_enchantments(path, inventory, (1,), class_name=class_name,
                                   map_difficulty=options["enchantment_tier"])
