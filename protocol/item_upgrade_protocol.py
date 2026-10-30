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
    cost: int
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


def _item_upgrade_cost(
    connection: sqlite3.Connection,
    item: ItemInfo,
    *,
    upgrade_count: int,
    price_kind: str,
) -> int:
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
    rows = connection.execute(
        f'SELECT Level, "{price_column}", PriceFactor, "{factor_column}" '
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
        * max(0.0, float(row[3] or 0))
        for row in rows
    )
    cost = max(0, int(total + 0.5))
    if cost <= 0:
        raise ValueError(
            f"item {item.template_id!r} has no positive {kind} upgrade cost"
        )
    return cost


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
    """Upgrade an owned item and debit its authored Andermant price."""

    count = int(upgrade_count)
    if count <= 0 or count > 255:
        raise ValueError("item upgrade count must be in [1, 255]")
    builder = InventoryMutationBuilder(inventory, next_item_id)
    item = builder.item(item_id)
    if int(item.amount) != 1:
        raise ValueError("stacked items cannot be upgraded")
    old_level = int(item.item_level)
    if old_level <= 0:
        raise ValueError("items at level zero cannot be upgraded")
    new_level = old_level + count

    connection = _open_static_db(static_database_path)
    try:
        cost = _item_upgrade_cost(
            connection,
            item,
            upgrade_count=count,
            price_kind=price_kind,
        )
    finally:
        connection.close()
    if int(currency.andermant) < cost:
        raise ValueError(
            f"item upgrade requires {cost} Andermant; "
            f"balance is {currency.andermant}"
        )

    if int(getattr(item, "upgrade_base_level", 0)) <= 0:
        item.upgrade_base_level = old_level
    item.item_level = new_level
    builder.changed_items.append(copy.deepcopy(item))
    mutation = builder.finish()
    updated_currency = replace(
        currency,
        currency_type=int(currency.andermant) - cost,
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
        cost=cost,
        old_level=old_level,
        new_level=new_level,
        next_item_id=mutation.next_item_id,
        price_kind=str(price_kind).capitalize(),
    )
