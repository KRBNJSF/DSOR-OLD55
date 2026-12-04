"""Repair transmog source records and normalize client inventory storage."""

from __future__ import annotations

from collections.abc import Iterable
from functools import lru_cache
from pathlib import Path
import sqlite3

from dso_server.runtime import file_revisions, resident_content
from dso_server.protocol.inventory_codec import (
    InventoryInfo,
    R225_MAX_BANK_STORAGE_SLOTS,
)
from dso_server.protocol.player_init_protocol import ItemCustomization

MAX_BANK_STORAGE_SLOTS = R225_MAX_BANK_STORAGE_SLOTS
_PREVIOUS_R225_MAX_BANK_STORAGE_SLOTS = 135


def load_skin_unlock_customizations(
    static_database_path: str | Path,
    *,
    class_name: str,
) -> tuple[ItemCustomization, ...]:
    """Build the client's transmog offer list for one character class."""

    class_name = str(class_name).strip().lower()
    database = sqlite3.connect(
        resident_content.resolved(static_database_path).as_uri() + "?mode=ro",
        uri=True,
    )
    try:
        rows = database.execute(
            "SELECT Id FROM _Template_EquipmentSkin "
            "WHERE Visible=1 AND "
            "(';' || lower(COALESCE(CharClass, '')) || ';') LIKE ? "
            "ORDER BY Id",
            (f"%;{class_name};%",),
        ).fetchall()
    finally:
        database.close()
    # The transmog manager consumes these records as skin offers. Supplying
    # the skin resource in both string fields seeds the offer and its matching
    # customization entry without fabricating inventory items.
    return tuple(
        ItemCustomization(str(row[0]), str(row[0])) for row in rows
    )


@lru_cache(maxsize=16)
def _skin_source_templates(
    path: str, mtime_ns: int, size: int, class_name: str,
) -> frozenset[str]:
    """Item templates that a class's visible skins resolve to.

    A three-way join between ``_Template_EquipmentSkin`` and two
    ``_Template_Item`` roles: 14 ms of every map entry, for a character whose
    skins were already repaired by the previous entry. The answer depends only
    on the database and the class, so it is cached against the database
    revision the way the other content loaders are.
    """

    del mtime_ns, size
    database = sqlite3.connect(
        resident_content.resolved(path).as_uri() + "?mode=ro",
        uri=True,
    )
    try:
        rows = database.execute(
            "SELECT skin.Id, skin.TooltipItem, item.Id "
            "FROM _Template_EquipmentSkin AS skin "
            "LEFT JOIN _Template_Item AS consumable "
            "ON consumable.EquipmentSkinId=skin.Id "
            "AND consumable.ItemCategory='SkinConsumable' "
            "LEFT JOIN _Template_Item AS item "
            "ON item.Id=CASE WHEN COALESCE(skin.TooltipItem, '') <> '' "
            "THEN skin.TooltipItem ELSE consumable.Id END "
            "WHERE skin.Visible=1 AND "
            "(';' || lower(COALESCE(skin.CharClass, '')) || ';') LIKE ? "
            "AND item.Id IS NOT NULL ORDER BY item.Id",
            (f"%;{class_name};%",),
        ).fetchall()
    finally:
        database.close()
    return frozenset(str(row[2]) for row in rows if row[2])


def warm_skin_source_templates(
        static_database_path: str | Path,
        class_names: Iterable[str],
) -> tuple[str, ...]:
    """Prime the cold per-class skin-source cache before a player enters.

    The first inventory repair otherwise runs the three-table lookup while
    map initialization holds the player's input transaction gate. Later map
    entries use the cached result, so doing this once during catalog warm-up
    moves that one-time cost out of the player's ingress queue.
    """

    revision = file_revisions.observed_revision(static_database_path)
    if revision is None:
        return ()
    path = str(static_database_path)
    warmed = []
    for class_name in dict.fromkeys(
            str(value).strip().lower() for value in class_names):
        if not class_name:
            continue
        _skin_source_templates(path, *revision, class_name)
        warmed.append(class_name)
    return tuple(warmed)


def repair_skin_source_inventory(
    inventory: InventoryInfo,
    *,
    static_database_path: str | Path,
    class_name: str,
) -> InventoryInfo:
    """Remove invalid source records from older unlock attempts.

    Every item in InventoryInfo needs a concrete equipment or storage slot.
    Previous attempts expanded the bank beyond the native limit and later
    left some source records unallocated; both shapes crash the client while
    processing inventory setup.
    """

    class_name = str(class_name).strip().lower()
    revision = file_revisions.observed_revision(static_database_path)
    if revision is None:
        source_templates = frozenset()
    else:
        source_templates = _skin_source_templates(
            str(static_database_path), *revision, class_name,
        )
    # Earlier builds omitted the five base slots and capped the bank at 135,
    # leaving Box VII's last row disabled. Promote that old maximum in saved
    # inventories, then keep other purchased capacities within the native cap.
    bank_storage_size = max(0, int(inventory.bank_storage_size))
    if (bank_storage_size == _PREVIOUS_R225_MAX_BANK_STORAGE_SLOTS
            and inventory.bank_storage_upgrade >= 27):
        bank_storage_size = MAX_BANK_STORAGE_SLOTS
    inventory.bank_storage_size = min(bank_storage_size, MAX_BANK_STORAGE_SLOTS)
    inventory.storage_a8 = {
        item_id: slot
        for item_id, slot in inventory.storage_a8.items()
        if 0 <= int(slot) < inventory.bank_storage_size
    }
    allocated_item_ids = (
        set(inventory.equipment_slots)
        | set(inventory.storage_58)
        | set(inventory.storage_80)
        | set(inventory.storage_a8)
        | set(inventory.storage_d0)
        | set(inventory.field_180)
    )
    # Remove only source records made unreachable by the previous grant
    # implementation. InventoryInfo requires every wire item to resolve to a
    # client slot; leaving one unallocated trips LocateItem during login.
    inventory.items = [
        item for item in inventory.items
        if int(item.item_id) in allocated_item_ids
        or str(item.template_id) not in source_templates
    ]
    return inventory
