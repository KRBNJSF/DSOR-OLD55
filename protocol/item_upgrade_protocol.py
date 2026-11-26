"""Server-authoritative item-level upgrades for the release225 client."""

from __future__ import annotations

import copy
from dataclasses import dataclass, replace
from pathlib import Path
import sqlite3

from dso_server.protocol.inventory_codec import InventoryInfo, ItemInfo
from dso_server.protocol.inventory_economy_protocol import (
    InventoryMutationBuilder,
)
from dso_server.protocol.player_init_protocol import CurrencyChanged


_RARITY_PRICE_COLUMNS = {
    "Epic": "EpicPrice",
    "Rare": "RarePrice",
    "Magic": "MagicPrice",
    "Uncommon": "UncommonPrice",
    "Common": "CommonPrice",
}

# These indices match the equipment-slot enum used by the release225 client.
# The price-row accessor uses the slot id as its category-factor index. Paired
# right/left hand slots are mapped to the separate TwoHandedFactor by the
# native accessor.
_SLOT_FACTOR_COLUMNS = {
    0: "HelmetFactor",
    1: "ShoulderFactor",
    2: "TorsoFactor",
    3: "GlovesFactor",
    4: "BootsFactor",
    5: "RightHandFactor",
    6: "LeftHandFactor",
    7: "CloakFactor",
    8: "RingFactor",
    9: "RingFactor",
    10: "AmuletFactor",
    11: "BeltFactor",
    12: "WeaponModFactor",
}
_SLOT_IDS = {
    "HelmetSlot": 0,
    "ShoulderSlot": 1,
    "TorsoSlot": 2,
    "GlovesSlot": 3,
    "BootsSlot": 4,
    "RightHandSlot": 5,
    "LeftHandSlot": 6,
    "CloakSlot": 7,
    "RingSlot": 8,
    "AmuletSlot": 10,
    "BeltSlot": 11,
    "WeaponModSlot": 12,
}


@dataclass(frozen=True)
class ItemUpgradeMutation:
    inventory: InventoryInfo
    delta: InventoryInfo
    final: InventoryInfo
    item: ItemInfo
    currency: CurrencyChanged
    glyph_cost: int
    andermant_cost: int
    glyphs_purchased: int
    old_level: int
    new_level: int
    next_item_id: int
    price_kind: str


def _open_static_db(path: str | Path) -> sqlite3.Connection:
    db_path = Path(path)
    if not db_path.is_file():
        raise FileNotFoundError(f"static database not found: {db_path}")
    connection = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    connection.row_factory = sqlite3.Row
    return connection


def _maximum_client_item_level(connection: sqlite3.Connection) -> int:
    row = connection.execute(
        "SELECT MAX(Level) FROM _Template_DynamicLevelCosts"
    ).fetchone()
    maximum = int(row[0] or 0) if row is not None else 0
    if maximum <= 0:
        raise ValueError("R225 dynamic-level cost table has no levels")
    return maximum


def normalize_server_upgraded_item_levels(
    inventory: InventoryInfo,
    *,
    static_database_path: str | Path,
) -> tuple[int, ...]:
    """Undo unsupported server upgrades and cap items to client data."""

    candidates = [
        item
        for item in (
            *inventory.items,
            *inventory.premium_inventory_overflow,
            *inventory.premium_storage_overflow,
        )
        if int(getattr(item, "upgrade_base_level", 0)) > 0
    ]
    if not candidates:
        return ()
    connection = _open_static_db(static_database_path)
    try:
        maximum_level = _maximum_client_item_level(connection)
    finally:
        connection.close()
    changed = []
    for item in candidates:
        did_change = False
        # Older server builds wrote the absolute base level into field_04
        # while leaving item_level absolute too. The R225 wire representation
        # is now encoded as base level + upgrade delta, so keep the server's
        # absolute level model clean and discard that malformed cached field.
        if int(getattr(item, "field_04", 0)) != 0:
            item.field_04 = 0
            did_change = True
        if int(item.item_level) > maximum_level:
            item.item_level = maximum_level
            did_change = True
        if did_change:
            changed.append(int(item.item_id))
    return tuple(changed)


def _item_upgrade_glyph_cost(
    connection: sqlite3.Connection,
    item: ItemInfo,
    *,
    upgrade_count: int,
    price_kind: str,
) -> int:
    """Sum the table's glyph price rows for the requested level range."""

    kind = str(price_kind).capitalize()
    if kind not in {"Smith", "Enchanter"}:
        raise ValueError(f"unsupported item-upgrade workbench {price_kind!r}")
    rarity_column = _RARITY_PRICE_COLUMNS
    template = connection.execute(
        "SELECT ItemUpgradeSmith, ItemUpgradeEnchanter, "
        "ItemUpgradePriceSmith, ItemUpgradePriceEnchanter, SlotType "
        "FROM _Template_Item WHERE Id=? LIMIT 1",
        (str(item.template_id),),
    ).fetchone()
    if template is None:
        raise ValueError(f"unknown item template {item.template_id!r}")

    enabled = str(template[f"ItemUpgrade{kind}"] or "")
    rarity = str(template[f"ItemUpgradePrice{kind}"] or "")
    if not enabled.casefold().startswith("enabled"):
        raise ValueError(
            f"item {item.template_id!r} cannot be upgraded at the {kind}"
        )
    try:
        price_column = rarity_column[rarity]
    except KeyError as exc:
        raise ValueError(
            f"item {item.template_id!r} has unsupported {kind} price rarity "
            f"{rarity!r}"
        ) from exc

    slot_types = {
        token.strip()
        for token in str(template["SlotType"] or "")
        .replace(";", ",")
        .split(",")
        if token.strip()
    }
    if not slot_types:
        raise ValueError(f"item {item.template_id!r} has no equipment slot")
    if {"RightHandSlot", "LeftHandSlot"}.issubset(slot_types):
        factor_column = "TwoHandedFactor"
    else:
        slot_id = next(
            (
                _SLOT_IDS[slot]
                for slot in sorted(slot_types)
                if slot in _SLOT_IDS
            ),
            None,
        )
        if slot_id is None:
            raise ValueError(
                f"item {item.template_id!r} has unsupported upgrade slot "
                f"{sorted(slot_types)!r}"
            )
        factor_column = _SLOT_FACTOR_COLUMNS[slot_id]

    table = f"_Template_ItemUpgradePrice{kind}"
    start_level = max(0, int(item.item_level))
    target_level = start_level + int(upgrade_count)
    # PriceFactor applies to the Andermant quote. Glyphs use the base price
    # scaled by the item's equipment slot factor.
    rows = connection.execute(
        f'SELECT Level, "{price_column}", "{factor_column}" '
        f'FROM "{table}" WHERE Level>? AND Level<=? ORDER BY Level',
        (start_level, target_level),
    ).fetchall()
    if len(rows) != upgrade_count:
        raise ValueError(
            f"item level {target_level} is outside the {kind} upgrade table"
        )

    total = sum(
        max(0.0, float(row[1] or 0))
        * max(0.0, float(row[2] or 0))
        for row in rows
    )
    cost = max(0, int(total + 0.5))
    if cost <= 0:
        raise ValueError(
            f"item {item.template_id!r} has no positive {kind} upgrade cost"
        )
    return cost


def _andermant_glyph_conversion_factor(
    connection: sqlite3.Connection,
) -> float:
    row = connection.execute(
        "SELECT AndermantGCConversionFactor FROM _Globals LIMIT 1"
    ).fetchone()
    if row is None:
        raise ValueError("static database has no _Globals row")
    factor = float(row[0])
    if not factor > 0:
        raise ValueError("invalid Andermant to glyph conversion factor")
    return factor


def _andermant_cost_for_glyphs(glyphs: int, factor: float) -> int:
    """Return the smallest Andermant amount that buys ``glyphs``."""

    cost = int(glyphs / factor)
    while cost * factor < glyphs:
        cost += 1
    while cost > 1 and (cost - 1) * factor >= glyphs:
        cost -= 1
    return max(1, cost)


def upgrade_item_level(
    inventory: InventoryInfo,
    currency: CurrencyChanged,
    *,
    item_id: int,
    upgrade_count: int,
    static_database_path: str | Path,
    next_item_id: int,
    price_kind: str = "Smith",
) -> ItemUpgradeMutation:
    """Upgrade an owned item with Glyphs, buying only a shortfall."""

    requested_delta = int(upgrade_count)
    if requested_delta <= 0 or requested_delta > 255:
        raise ValueError("item upgrade count must be in [1, 255]")
    builder = InventoryMutationBuilder(inventory, next_item_id)
    item = builder.item(item_id)
    if int(item.amount) != 1:
        raise ValueError("stacked items cannot be upgraded")
    old_level = int(item.item_level)
    if old_level <= 0:
        raise ValueError("items at level zero cannot be upgraded")
    base_level = int(getattr(item, "upgrade_base_level", 0))
    if base_level <= 0:
        base_level = old_level
    # R225 sends the selected cumulative upgrade delta from the item's
    # original level (e.g. base 55, current 58, selected delta 4 => target 59),
    # not the number of additional levels to apply from the current level.
    new_level = base_level + requested_delta
    applied_count = new_level - old_level
    if applied_count <= 0:
        raise ValueError(
            f"selected upgrade delta {requested_delta} already targets "
            f"level {new_level}; current item level is {old_level}"
        )
    connection = _open_static_db(static_database_path)
    try:
        maximum_level = _maximum_client_item_level(connection)
        if new_level > maximum_level:
            raise ValueError(
                f"selected upgrade delta {requested_delta} from base level "
                f"{base_level} targets level {new_level}; R225 client "
                f"maximum is {maximum_level}"
            )
        glyph_cost = _item_upgrade_glyph_cost(
            connection,
            item,
            upgrade_count=applied_count,
            price_kind=price_kind,
        )
        glyphs = int(currency.glyph_of_power)
        glyphs_purchased = max(0, glyph_cost - glyphs)
        andermant_cost = 0
        if glyphs_purchased:
            factor = _andermant_glyph_conversion_factor(connection)
            andermant_cost = _andermant_cost_for_glyphs(
                glyphs_purchased, factor
            )
    finally:
        connection.close()
    if int(currency.andermant) < andermant_cost:
        raise ValueError(
            f"item upgrade needs {glyph_cost} Glyphs of Power; balance is "
            f"{glyphs}; buying the missing {glyphs_purchased} Glyphs costs "
            f"{andermant_cost} Andermant; balance is {currency.andermant}"
        )

    if int(getattr(item, "upgrade_base_level", 0)) <= 0:
        item.upgrade_base_level = base_level
    # Keep the server model's opaque wire field clean. The R225 serializer
    # emits upgrade_base_level plus the level delta for the client.
    item.field_04 = 0
    item.item_level = new_level
    builder.changed_items.append(copy.deepcopy(item))
    mutation = builder.finish()
    updated_currency = replace(
        currency,
        currency_type=int(currency.andermant) - andermant_cost,
        delta=glyphs + glyphs_purchased - glyph_cost,
        notify=True,
    )
    upgraded_item = next(
        candidate
        for candidate in mutation.inventory.items
        if int(candidate.item_id) == int(item_id)
    )
    return ItemUpgradeMutation(
        inventory=mutation.inventory,
        delta=mutation.delta,
        final=mutation.final,
        item=copy.deepcopy(upgraded_item),
        currency=updated_currency,
        glyph_cost=glyph_cost,
        andermant_cost=andermant_cost,
        glyphs_purchased=glyphs_purchased,
        old_level=old_level,
        new_level=new_level,
        next_item_id=mutation.next_item_id,
        price_kind=str(price_kind).capitalize(),
    )
