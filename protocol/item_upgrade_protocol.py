"""Server-authoritative item-level upgrades for the release225 client."""

from __future__ import annotations

import copy
from dataclasses import dataclass, replace
from pathlib import Path
import sqlite3
import struct

from dso_server.protocol.inventory_codec import InventoryInfo, ItemInfo
from dso_server.protocol.inventory_economy_protocol import (
    InventoryMutationBuilder,
    refresh_item_economy_values,
)
from dso_server.protocol.player_init_protocol import CurrencyChanged


_RARITY_PRICE_COLUMNS = {
    "Epic": "EpicPrice",
    "Rare": "RarePrice",
    "Magic": "MagicPrice",
    "Uncommon": "UncommonPrice",
    "Common": "CommonPrice",
}
_ROLLED_UPGRADE_RARITIES = (
    "Common", "Uncommon", "Magic", "Rare", "Epic",
)
# The client's upgrade panel always prices from the Enchanter table, whatever
# NPC opened it: its factors are exactly the Smith ones times 1/0.75, i.e. the
# premium-member price (amulet 0.75 vs Smith 0.25, two-handed 3.0 vs 1.0, ring,
# belt, torso and every armour slot 0.75 vs 0.25). Pricing a 55 -> 56 amulet at
# Smith rates charged 908,784 Glyphs where the panel quoted 2,726,351, and a
# 55 -> 60 two-handed staff at Smith rates charged 25,080,868 where the panel
# quoted 75,242,608.
_PREMIUM_UPGRADE_TABLE = "_Template_ItemUpgradePriceEnchanter"
# Premium and Deluxe members pay 25% less for Glyph upgrades, and the panel
# strikes through the list price next to the discounted one. The Enchanter
# factors already carry that discount, so a non-member is billed the table
# total divided by this factor.
_PREMIUM_GLYPH_DISCOUNT = 0.75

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


def _per_level_glyph_cost(row) -> float:
    """Exact Glyphs one price row costs, before the total is rounded.

    The panel rounds the finished total once, so the rows stay unrounded here
    and are summed as floats.
    """

    return max(0.0, float(row[1] or 0)) * max(0.0, float(row[2] or 0))


def _client_glyph_price(value: float) -> int:
    """Round a Glyph total the way the client's panel does.

    The client rounds half up by adding 0.5 and truncating, but the sum lives
    in a single-precision float, so the addition itself is rounded to float32
    first. That is what produces the panels' odd trailing digits: the staff's
    10,905,405 exact Glyphs display as 10,905,406, its 75,242,604 as
    75,242,608, and the amulet's 18,810,651 as 18,810,652. Summing the rows
    and rounding afterwards, or rounding each row, reproduces none of these.
    """

    return int(struct.unpack("<f", struct.pack("<f", float(value) + 0.5))[0])


def _item_upgrade_glyph_cost(
    connection: sqlite3.Connection,
    item: ItemInfo,
    *,
    upgrade_count: int,
    price_kind: str,
    premium_member: bool = True,
    include_level_cap_fee: bool = True,
) -> int:
    """Sum the client's glyph price rows for the requested level range.

    ``premium_member`` selects the panel's own price. Members pay the
    Enchanter table total; non-members pay the list price the panel strikes
    through, which is that total divided by ``_PREMIUM_GLYPH_DISCOUNT``.

    ``include_level_cap_fee`` reproduces the panel's second charge for the
    step that lands on the client's maximum item level. Callers that need the
    plain row sum (the affordability fallback) pass ``False``.
    """

    kind = str(price_kind).capitalize()
    if kind not in {"Smith", "Enchanter"}:
        raise ValueError(f"unsupported item-upgrade workbench {price_kind!r}")
    rarity_column = _RARITY_PRICE_COLUMNS
    template = connection.execute(
        "SELECT ItemUpgradeSmith, ItemUpgradeEnchanter, "
        "ItemUpgradePriceSmith, ItemUpgradePriceEnchanter, SlotType, "
        "DefaultRarity "
        "FROM _Template_Item WHERE Id=? LIMIT 1",
        (str(item.template_id),),
    ).fetchone()
    if template is None:
        raise ValueError(f"unknown item template {item.template_id!r}")

    slot_types = {
        token.strip()
        for token in str(template["SlotType"] or "")
        .replace(";", ",")
        .split(",")
        if token.strip()
    }
    enabled = str(template[f"ItemUpgrade{kind}"] or "")
    # The price comes from the Enchanter table, so the rarity column must come
    # from the same table. 26 templates disagree (Epic at the Smith, Rare at
    # the Enchanter) and reading the Smith column charged them at EpicPrice —
    # five times the panel's price. The seven Smith-only tutorial templates
    # leave the Enchanter rarity empty, so they fall back to their own value.
    rarity = str(template["ItemUpgradePriceEnchanter"] or "")
    if not rarity:
        rarity = str(template[f"ItemUpgradePrice{kind}"] or "")
    if not enabled.casefold().startswith("enabled"):
        # Generic equipment templates use DefaultRarity=Common even when a
        # cube/drop rolls a better per-item rarity into ItemInfo.field_08.
        # Those templates omit the per-workbench flags and price rarity, so
        # use the rolled rarity only for supported equipment slots. Explicit
        # non-empty disabled values and fixed-rarity items remain ineligible.
        rarity_id = int(getattr(item, "field_08", 0))
        if (
            enabled.strip()
            or str(template["DefaultRarity"] or "").casefold() != "common"
            or not 0 < rarity_id < len(_ROLLED_UPGRADE_RARITIES)
            or not any(slot in _SLOT_IDS for slot in slot_types)
        ):
            raise ValueError(
                f"item {item.template_id!r} cannot be upgraded at the {kind}"
            )
        rarity = _ROLLED_UPGRADE_RARITIES[rarity_id]
    try:
        price_column = rarity_column[rarity]
    except KeyError as exc:
        raise ValueError(
            f"item {item.template_id!r} has unsupported {kind} price rarity "
            f"{rarity!r}"
        ) from exc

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

    # The panel's price always comes from the Enchanter table; ``kind`` only
    # decides which template flag/rarity column makes the item eligible.
    table = _PREMIUM_UPGRADE_TABLE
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

    total = sum(_per_level_glyph_cost(row) for row in rows)
    if (
        include_level_cap_fee
        and target_level >= _maximum_client_item_level(connection)
    ):
        # The panel bills the level-cap step a second time, and it does so for
        # a single-level upgrade too: 55 -> 60 amulet quotes 18,810,652 for
        # 18,810,651 exact Glyphs, and 59 -> 60 alone bills the level-60 row
        # twice. Charging it only on multi-level upgrades left a player who
        # upgraded one level at a time at 61,474,782 Glyphs for a 55 -> 60
        # staff the panel priced at 75,242,608.
        total += _per_level_glyph_cost(rows[-1])
    if not premium_member:
        # The panel shows the list price struck through beside the member
        # price; a non-member is actually charged the struck figure.
        total /= _PREMIUM_GLYPH_DISCOUNT
    cost = _client_glyph_price(total)
    if cost <= 0:
        raise ValueError(
            f"item {item.template_id!r} has no positive {kind} upgrade cost"
        )
    return cost


def item_upgrade_glyph_spend_for_item(
    item: ItemInfo,
    *,
    static_database_path: str | Path,
    price_kind: str,
    premium_member: bool = True,
) -> int:
    """Calculate cumulative upgrade glyph spend from the tracked base level."""

    base_level = int(getattr(item, "upgrade_base_level", 0))
    current_level = int(item.item_level)
    if base_level <= 0 or current_level <= base_level:
        return 0
    connection = _open_static_db(static_database_path)
    try:
        return _item_upgrade_glyph_cost(
            connection,
            replace(item, item_level=base_level),
            upgrade_count=current_level - base_level,
            price_kind=price_kind,
            premium_member=premium_member,
        )
    finally:
        connection.close()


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


def _item_upgrade_andermant_price_factor(
    connection: sqlite3.Connection,
    *,
    target_level: int,
    price_kind: str,
) -> float:
    """Read the upgrade table's Andermant quote factor for a target level."""

    kind = str(price_kind).capitalize()
    if kind not in {"Smith", "Enchanter"}:
        raise ValueError(f"unsupported item-upgrade workbench {price_kind!r}")
    # PriceFactor is identical in both tables today, but the quote must follow
    # whichever table the Glyph price came from, so read the Enchanter one.
    table = _PREMIUM_UPGRADE_TABLE
    row = connection.execute(
        f'SELECT PriceFactor FROM "{table}" WHERE Level=? LIMIT 1',
        (int(target_level),),
    ).fetchone()
    if row is None:
        raise ValueError(
            f"item level {target_level} is outside the {kind} upgrade table"
        )
    factor = float(row[0] or 0)
    if not factor > 0:
        raise ValueError(
            f"item level {target_level} has an invalid {kind} price factor"
        )
    return factor


def item_upgrade_andermant_price_factor(
    static_database_path: str | Path,
    *,
    target_level: int,
    price_kind: str,
) -> float:
    """Return the static Andermant quote factor for an upgrade target."""

    connection = _open_static_db(static_database_path)
    try:
        return _item_upgrade_andermant_price_factor(
            connection,
            target_level=target_level,
            price_kind=price_kind,
        )
    finally:
        connection.close()


def maximum_item_upgrade_andermant_price_factor(
    static_database_path: str | Path,
    *,
    price_kind: str,
) -> float:
    """Return the highest quote factor of the table the price comes from."""

    kind = str(price_kind).capitalize()
    if kind not in {"Smith", "Enchanter"}:
        raise ValueError(f"unsupported item-upgrade workbench {price_kind!r}")
    connection = _open_static_db(static_database_path)
    try:
        # The Glyph price always comes from the Enchanter table, so the quote
        # ceiling has to be read from it too; both tables share the same
        # PriceFactor column today, which is exactly why the mismatch would go
        # unnoticed if the data ever diverged.
        table = _PREMIUM_UPGRADE_TABLE
        row = connection.execute(
            f'SELECT MAX(PriceFactor) FROM "{table}"'
        ).fetchone()
        factor = float(row[0] or 0) if row is not None else 0.0
        if not factor > 0:
            raise ValueError(f"{kind} upgrade table has no price factor")
        return factor
    finally:
        connection.close()


def _andermant_cost_for_glyphs(glyphs: int, factor: float) -> int:
    """Return the Andermant price the client displays for ``glyphs``.

    The workbench divides the glyph amount by the upgrade row's PriceFactor
    with the client's integer truncation, so 2,726,351 glyphs at factor 10
    quote 272,635 Andermant (272,635.1 truncated), never 272,636. Rounding
    the quote up here rejected every Buy Now whose wallet held exactly the
    price the panel had shown.
    """

    glyphs = int(glyphs)
    if glyphs <= 0:
        raise ValueError("glyph amount must be positive")
    rate = float(factor)
    if not rate > 0:
        raise ValueError("Andermant to glyph conversion factor must be positive")
    return max(1, int(glyphs / rate))


def upgrade_item_level(
    inventory: InventoryInfo,
    currency: CurrencyChanged,
    *,
    item_id: int,
    upgrade_count: int,
    static_database_path: str | Path,
    next_item_id: int,
    price_kind: str = "Smith",
    glyph_cost_override: int | None = None,
    premium_member: bool = True,
) -> ItemUpgradeMutation:
    """Upgrade an owned item with Glyphs, buying only a shortfall.

    ``glyph_cost_override`` carries the quote from the client's bulk-upgrade
    Buy Now flow when its currency command was received before the item action.
    ``premium_member`` mirrors the panel's 25% Premium/Deluxe Glyph discount.
    """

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
            premium_member=premium_member,
        )
        plain_glyph_cost = None
        if glyph_cost_override is not None:
            quoted_cost = int(glyph_cost_override)
            if quoted_cost <= 0:
                raise ValueError("item upgrade glyph quote must be positive")
            glyph_cost = quoted_cost
        else:
            plain_glyph_cost = _item_upgrade_glyph_cost(
                connection,
                item,
                upgrade_count=applied_count,
                price_kind=price_kind,
                premium_member=premium_member,
                include_level_cap_fee=False,
            )
        previous_glyphs_spent = max(
            0, int(getattr(item, "upgrade_glyphs_spent", 0))
        )
        if previous_glyphs_spent == 0 and old_level > base_level:
            # Older tracked upgrades persisted only the base level and a
            # calculated melt value. Backfill their cumulative upgrade cost
            # from the current workbench's table before adding this charge.
            previous_glyphs_spent = _item_upgrade_glyph_cost(
                connection,
                replace(item, item_level=base_level),
                upgrade_count=old_level - base_level,
                price_kind=price_kind,
                premium_member=premium_member,
            )
        glyphs = int(currency.glyph_of_power)
        factor = _item_upgrade_andermant_price_factor(
            connection,
            target_level=new_level,
            price_kind=price_kind,
        )
        glyphs_purchased = max(0, glyph_cost - glyphs)
        andermant_cost = (
            _andermant_cost_for_glyphs(glyphs_purchased, factor)
            if glyphs_purchased else 0
        )
        if (
            plain_glyph_cost is not None
            and plain_glyph_cost < glyph_cost
            and int(currency.andermant) < andermant_cost
        ):
            # The panel's extra cap-step charge is only measurable on the
            # ranges we have captured. Never refuse an upgrade the client
            # already allowed: fall back to the plain row sum when the wallet
            # cannot cover the measured total.
            glyph_cost = plain_glyph_cost
            glyphs_purchased = max(0, glyph_cost - glyphs)
            andermant_cost = (
                _andermant_cost_for_glyphs(glyphs_purchased, factor)
                if glyphs_purchased else 0
            )
        total_glyphs_spent = previous_glyphs_spent + glyph_cost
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
    item.upgrade_glyphs_spent = total_glyphs_spent
    refresh_item_economy_values(
        static_database_path,
        item,
    )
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
