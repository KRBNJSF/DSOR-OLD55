"""Every upgradeable template must price exactly like the client's panel.

The upgrade price is derived from static data, so a single wrong table, column
or slot mapping silently misprices whole item families at once: reading the
Smith rarity column overcharged 26 templates at five times the panel price, and
reading the Smith factor table undercharged two-handed weapons by two thirds.
These sweeps recompute the price from raw SQL for every template in the
database and compare it with what the server would actually charge.
"""

from pathlib import Path
import sqlite3
import struct

import pytest

from dso_server.protocol.inventory_codec import ItemInfo
from dso_server.protocol.item_upgrade_protocol import _item_upgrade_glyph_cost


STATIC_DB_PATH = Path("data/db/static.db4")
MAX_LEVEL = 60

# Independent restatement of the client's rule, written against the raw tables
# so a mistake in the server's mapping cannot hide behind a shared helper.
RARITY_COLUMNS = {
    "Epic": "EpicPrice",
    "Rare": "RarePrice",
    "Magic": "MagicPrice",
    "Uncommon": "UncommonPrice",
    "Common": "CommonPrice",
}
SLOT_FACTOR_COLUMNS = {
    "HelmetSlot": "HelmetFactor",
    "ShoulderSlot": "ShoulderFactor",
    "TorsoSlot": "TorsoFactor",
    "GlovesSlot": "GlovesFactor",
    "BootsSlot": "BootsFactor",
    "RightHandSlot": "RightHandFactor",
    "LeftHandSlot": "LeftHandFactor",
    "CloakSlot": "CloakFactor",
    "RingSlot": "RingFactor",
    "AmuletSlot": "AmuletFactor",
    "BeltSlot": "BeltFactor",
    "WeaponModSlot": "WeaponModFactor",
}
PREMIUM_DISCOUNT = 0.75

pytestmark = pytest.mark.skipif(
    not STATIC_DB_PATH.is_file(), reason="R225 static database required"
)


def _float32(value: float) -> float:
    return struct.unpack("<f", struct.pack("<f", float(value)))[0]


def panel_price(exact: float, *, premium_member: bool) -> int:
    """What the client shows: (int)(float32)(price + 0.5), member price first."""

    if not premium_member:
        exact /= PREMIUM_DISCOUNT
    return int(_float32(exact + 0.5))


@pytest.fixture(scope="module")
def catalog():
    connection = sqlite3.connect(STATIC_DB_PATH)
    connection.row_factory = sqlite3.Row
    price_rows = {
        row["Level"]: row
        for row in connection.execute(
            "SELECT * FROM _Template_ItemUpgradePriceEnchanter"
        )
    }
    templates = connection.execute(
        "SELECT Id, SlotType, ItemUpgradePriceEnchanter FROM _Template_Item "
        "WHERE ItemUpgradeEnchanter LIKE 'Enabled%' ORDER BY Id"
    ).fetchall()
    yield connection, price_rows, templates
    connection.close()


def expected_price(price_rows, template, item_level, upgrade_count):
    """Rebuild the panel's Glyph price straight from the Enchanter table."""

    slot_types = {
        token.strip()
        for token in str(template["SlotType"] or "").replace(";", ",").split(",")
        if token.strip()
    }
    if {"RightHandSlot", "LeftHandSlot"}.issubset(slot_types):
        factor_column = "TwoHandedFactor"
    else:
        factor_column = SLOT_FACTOR_COLUMNS[
            next(slot for slot in sorted(slot_types) if slot in SLOT_FACTOR_COLUMNS)
        ]
    price_column = RARITY_COLUMNS[str(template["ItemUpgradePriceEnchanter"])]

    levels = range(item_level + 1, item_level + upgrade_count + 1)
    exact = sum(
        float(price_rows[level][price_column]) * float(price_rows[level][factor_column])
        for level in levels
    )
    if item_level + upgrade_count >= MAX_LEVEL:
        exact += (
            float(price_rows[MAX_LEVEL][price_column])
            * float(price_rows[MAX_LEVEL][factor_column])
        )
    return exact


def _item(template_id, item_level):
    return ItemInfo(
        item_id=41,
        amount=1,
        field_08=7,
        template_id=template_id,
        item_level=item_level,
    )


def test_every_upgradeable_template_prices_like_the_panel(catalog):
    connection, price_rows, templates = catalog
    mismatches = []
    for template in templates:
        for item_level in (55, 56, 57, 58, 59):
            exact = expected_price(price_rows, template, item_level, 1)
            for premium in (True, False):
                want = panel_price(exact, premium_member=premium)
                got = _item_upgrade_glyph_cost(
                    connection,
                    _item(template["Id"], item_level),
                    upgrade_count=1,
                    price_kind="Smith",
                    premium_member=premium,
                )
                if got != want:
                    mismatches.append(
                        (template["Id"], item_level, premium, got, want)
                    )
    assert not mismatches, (
        f"{len(mismatches)} of {len(templates) * 10} prices disagree, e.g. "
        f"{mismatches[:5]}"
    )


def test_every_upgradeable_template_accepts_a_bulk_upgrade(catalog):
    connection, price_rows, templates = catalog
    failures = []
    for template in templates:
        exact = expected_price(price_rows, template, 55, 5)
        want = panel_price(exact, premium_member=True)
        try:
            got = _item_upgrade_glyph_cost(
                connection,
                _item(template["Id"], 55),
                upgrade_count=5,
                price_kind="Smith",
            )
        except (KeyError, TypeError, ValueError) as exc:
            failures.append((template["Id"], str(exc)[:60]))
            continue
        if got != want:
            failures.append((template["Id"], got, want))
    assert not failures, f"{len(failures)} templates failed, e.g. {failures[:5]}"


def test_price_is_positive_at_every_level_for_every_slot(catalog):
    connection, price_rows, templates = catalog
    seen = set()
    broken = []
    for template in templates:
        key = (template["SlotType"], template["ItemUpgradePriceEnchanter"])
        if key in seen:
            continue
        seen.add(key)
        for item_level in range(1, 60):
            got = _item_upgrade_glyph_cost(
                connection,
                _item(template["Id"], item_level),
                upgrade_count=1,
                price_kind="Smith",
            )
            if got <= 0:
                broken.append((template["Id"], item_level, got))
                break
    assert not broken, f"zero-priced upgrades: {broken[:5]}"


def test_price_rises_with_level_inside_the_endgame_band(catalog):
    # The level-55 row is deliberately dearer than the 56..60 rows in the
    # Enchanter table (jewellery 1.0 against 0.75), so 54 -> 55 can cost more
    # than 55 -> 56. Within the band the panel charges more for every level.
    connection, price_rows, templates = catalog
    seen = set()
    broken = []
    for template in templates:
        key = (template["SlotType"], template["ItemUpgradePriceEnchanter"])
        if key in seen:
            continue
        seen.add(key)
        previous = 0
        for item_level in range(55, 60):
            got = _item_upgrade_glyph_cost(
                connection,
                _item(template["Id"], item_level),
                upgrade_count=1,
                price_kind="Smith",
            )
            if got < previous:
                broken.append((template["Id"], item_level, got, previous))
                break
            previous = got
    assert not broken, f"price fell inside the endgame band: {broken[:5]}"


def test_low_level_upgrades_use_the_same_table(catalog):
    connection, price_rows, templates = catalog
    mismatches = []
    seen = set()
    for template in templates:
        key = (template["SlotType"], template["ItemUpgradePriceEnchanter"])
        if key in seen:
            continue
        seen.add(key)
        for item_level in (1, 10, 20, 30, 40, 50, 54, 55, 56, 59):
            exact = expected_price(price_rows, template, item_level, 1)
            want = panel_price(exact, premium_member=True)
            got = _item_upgrade_glyph_cost(
                connection,
                _item(template["Id"], item_level),
                upgrade_count=1,
                price_kind="Smith",
            )
            if got != want:
                mismatches.append((template["Id"], item_level, got, want))
    assert not mismatches, f"{len(mismatches)} low-level prices disagree: {mismatches[:5]}"
