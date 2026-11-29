"""Typed protocol and database loader for ordinary NPC shops.

The ordinary NPC commerce flow is separate from the OCP commands used by the
global store. This module models the generated client serializers for
``RequestOfferCommand`` and ``OfferCommand``. Their IDs are resolved from the
active client release table. Shop contents are resolved from
``_Template_Shop``/``_Template_Offer`` in ``static.db4``; no captured
application payload is replayed.
"""

from __future__ import annotations

from dso_server.runtime import resident_content
from dso_server.protocol.command_ids import command_id, is_release225
from dataclasses import dataclass, replace
from pathlib import Path
import re
import sqlite3

from dso_server.protocol.character_selection import BitReader, BitWriter, CLASS_NAMES
from dso_server.protocol.inventory_codec import ItemInfo, encode_item_info, decode_item_info


REQUEST_OFFER_COMMAND = command_id("Commands::RequestOfferCommand", 0x0059)
OFFER_COMMAND = command_id("Commands::OfferCommand", 0x005A)
TIMED_OFFERS_INFO_COMMAND = command_id("Commands::TimedOffersInfoCommand", 0x0082)
# Values are IngamePaymentData::StringToOfferCategory results recovered from
# dro_client64.exe. R225 omits SeasonPassItem so unknown strings (Misc, Key)
# fall back to 45 (0x2d) and QA is 46 (0x2e); R261 shifts Misc/Key to 46 and QA to 47.
_BASE_OFFER_CATEGORY_IDS = {
    "Potion": 0,
    "Elixir": 1,
    "Tonic": 2,
    "BuffItem": 3,
    "ItemGem": 4,
    "OneHand": 5,
    "TwoHand": 6,
    "Armor": 7,
    "Shield": 8,
    "Jewelry": 9,
    "Glyph": 10,
    "Essence": 11,
    "Color": 12,
    "Mount": 13,
    "Pakete": 14,
    "Pet": 15,
    "Event": 16,
    "GamblerBarter": 17,
    "Privileged": 18,
    "PrivilegedDaily": 19,
    "Cloak": 20,
    "OneUseEmote": 21,
    "Emote": 22,
    "TempCostume": 23,
    "Costume": 24,
    "RCSurpriseBoxes": 25,
    "ECSurpriseBoxes": 26,
    "ECOffers": 27,
    "LimitedOffers": 28,
    "TransferItem": 29,
    "ItemGemCe55": 30,
    "RecipeVC": 31,
    "RecipeRC": 32,
    "RecipeDraken": 33,
    "RecipeMateriFragment": 34,
    "RecipeHonor": 35,
    "IngredientVC": 36,
    "IngredientRC": 37,
    "IngredientDraken": 38,
    "IngredientMateriFragment": 39,
    "IngredientHonor": 40,
    "TravelItem": 41,
    "TravelItemEvent": 42,
    "TravelItemParallelWorld": 43,
    "SkinConsumable": 44,
}


def offer_category_ids() -> dict[str, int]:
    """Return the active OfferCategory enum mapping for the selected client build."""
    if is_release225():
        return {**_BASE_OFFER_CATEGORY_IDS, "Misc": 45, "Key": 45, "QA": 46}
    return {
        **_BASE_OFFER_CATEGORY_IDS,
        "SeasonPassItem": 45,
        "Misc": 46,
        "Key": 46,
        "QA": 47,
    }


def offer_category_id(name: str) -> int:
    """Resolve an OfferCategory name to its wire uint16 enum value."""
    return offer_category_ids()[str(name)]


OFFER_CATEGORY_IDS = offer_category_ids()

# MembershipType::StringToMembershipType values recovered from dro_client64.exe (0x1408d9fec).
# Used on the wire by R225 ShopOffer::Decode field +0x1a8 (privilege_discounts).
MEMBERSHIP_TYPE_IDS = {
    "noprivilege": 0,
    "nopremium": 0,
    "nomembership": 0,
    "premium": 1,
    "fullpremium": 1,
    "premiumgold": 1,
    "premium_gold": 1,
    "deluxe": 2,
}
MEMBERSHIP_TYPE_NAMES = {
    0: "NoPrivilege",
    1: "Premium",
    2: "Deluxe",
}

# Game::ItemRarity::FromString values recovered from this client executable.
# Offer rows also use "None" to mean that no rarity presentation is requested;
# the retail jeweler response confirms that it is encoded as zero.
OFFER_RARITY_IDS = {
    "None": 0,
    "Common": 0,
    "Uncommon": 1,
    "Magic": 2,
    "Rare": 3,
    "Epic": 4,
    "Unique": 5,
    "Set": 6,
    "Mythic": 7,
}


@dataclass(frozen=True)
class RequestOffer:
    field_20: bool
    npc_actor_id: int
    offer_id: str


@dataclass(frozen=True)
class OfferStringFloat:
    resource_id: str
    value: float


@dataclass(frozen=True)
class ShopOffer:
    resource_id: str
    price_rc: int
    price_vc: int
    price_gc: int
    price_ec: int
    price_uc: int
    price_arena: int
    price_ic: int
    amount: int
    difficulty: int
    timed_offer_amount: int
    min_player_level: int
    max_player_level: int
    is_recommended: bool
    dynamic_price: bool
    is_new: bool
    auto_identify: bool
    once_per_character: bool
    scale_to_player_level: bool
    hide_not_suitable: bool
    event_timed: bool
    directly_buy_offer: bool
    rarity: int
    category: int
    icon_brush: str
    icon_configuration: str
    item_id: str
    discount_events: tuple[OfferStringFloat, ...] = ()
    privilege_discounts: tuple[OfferStringFloat, ...] = ()
    disabled_events: tuple[str, ...] = ()
    completed_quest_requirements: tuple[str, ...] = ()
    conversion_stories: tuple[OfferStringFloat, ...] = ()
    veteran_discounts: tuple[OfferStringFloat, ...] = ()
    timed_offer: bool = False
    # Server-side purchase metadata; these values are not part of the wire
    # offer, but let special jeweler offers grant a fully socketed item.
    unlocked_socket_count: int = 0
    item_level_override: int = 0
    enchantment_roll_quality_override: int = -1
    base_enchantment_tier_override: int = -1


@dataclass(frozen=True)
class PaymentItem:
    resource_id: str
    payment_item_id: int


@dataclass(frozen=True)
class OfferCommand:
    shop_id: str
    field_60: bool
    player_can_sell: bool
    offers: tuple[ShopOffer | None, ...]
    payment_items: tuple[PaymentItem | None, ...]
    categories: tuple[int, ...]
    sold_items: tuple[ItemInfo, ...] = ()


def decode_request_offer(
    payload: bytes, bit_length: int | None = None
) -> RequestOffer:
    """Decode the generated RequestOfferCommand body.

    NPC requests use an empty offer id (73 meaningful bits), while the global
    premium store carries ``global_rc_trader`` in the same string field.
    """

    if bit_length is None:
        bit_length = len(payload) * 8
    reader = BitReader(payload, bit_length)
    if reader.read_uint8() != 0x8B:
        raise ValueError("RequestOffer is not a client command")
    command_id = int.from_bytes(reader.read_bytes(2), "little")
    if command_id != REQUEST_OFFER_COMMAND:
        raise ValueError(
            "expected RequestOffer "
            f"0x{REQUEST_OFFER_COMMAND:04x}, got 0x{command_id:04x}"
        )
    result = RequestOffer(
        reader.read_bool(), reader.read_uint32_le(), reader.read_string()
    )
    if reader.remaining >= 8:
        raise ValueError(f"RequestOffer has {reader.remaining} unread bits")
    if reader.remaining and reader.read_bits(reader.remaining):
        raise ValueError("RequestOffer has non-zero padding")
    return result


def _write_string_floats(
    writer: BitWriter, values: tuple[OfferStringFloat, ...]
) -> None:
    writer.write_uint32_le(len(values))
    for value in values:
        writer.write_string(value.resource_id)
        writer.write_float(value.value)


def _read_string_floats(reader: BitReader) -> tuple[OfferStringFloat, ...]:
    return tuple(
        OfferStringFloat(reader.read_string(), reader.read_float())
        for _ in range(reader.read_uint32_le())
    )


def _write_privilege_discounts(
    writer: BitWriter, values: tuple[OfferStringFloat, ...]
) -> None:
    """Write R225 ShopOffer +0x1a8: array of (uint32 MembershipType <= 2, float)."""
    writer.write_uint32_le(len(values))
    for value in values:
        key = value.resource_id.strip().casefold()
        if key not in MEMBERSHIP_TYPE_IDS:
            raise ValueError(f"unsupported R225 membership privilege type {value.resource_id!r}")
        writer.write_uint32_le(MEMBERSHIP_TYPE_IDS[key])
        writer.write_float(value.value)


def _read_privilege_discounts(reader: BitReader) -> tuple[OfferStringFloat, ...]:
    """Read R225 ShopOffer +0x1a8: array of (uint32 MembershipType <= 2, float)."""
    entries = []
    for _ in range(reader.read_uint32_le()):
        membership_id = reader.read_uint32_le()
        if membership_id not in MEMBERSHIP_TYPE_NAMES:
            raise ValueError(f"invalid R225 membership privilege id {membership_id}")
        entries.append(OfferStringFloat(MEMBERSHIP_TYPE_NAMES[membership_id], reader.read_float()))
    return tuple(entries)


def _write_strings(writer: BitWriter, values: tuple[str, ...]) -> None:
    writer.write_uint32_le(len(values))
    for value in values:
        writer.write_string(value)


def _read_strings(reader: BitReader) -> tuple[str, ...]:
    return tuple(reader.read_string() for _ in range(reader.read_uint32_le()))


def _write_shop_offer(writer: BitWriter, value: ShopOffer | None) -> None:
    writer.write_bool(value is not None)
    if value is None:
        return
    writer.write_string(value.resource_id)
    for number in (
        value.price_rc,
        value.price_vc,
        # Native Offer +0x60 is Honor; +0x68 is Draken. The database
        # columns are not in wire order (0x140a04e14 / 0x140517d94).
        value.price_arena,
        value.price_gc,
        value.price_ec,
        value.price_uc,
        value.price_ic,
        value.amount,
        value.difficulty,
        value.timed_offer_amount,
        value.min_player_level,
        value.max_player_level,
    ):
        writer.write_uint32_le(number)
    if is_release225():
        for flag in (
            value.is_recommended,
            value.dynamic_price,
            value.is_new,
            value.auto_identify,
            value.once_per_character,
            value.scale_to_player_level,
            value.hide_not_suitable,
        ):
            writer.write_bool(flag)
        writer.write_uint8(value.rarity)
        writer.write_bytes(int(value.category).to_bytes(2, "little"))
        writer.write_string(value.icon_brush)
        writer.write_string(value.item_id)
        _write_string_floats(writer, value.discount_events)
        # R225 ShopOffer::Decode reads +0x180 (ConversionStory string->float map)
        # before +0xf8/+0x118 string arrays, and +0x1a8 (PrivilegeDiscount enum->float pairs) last.
        _write_string_floats(writer, value.conversion_stories)
        _write_strings(writer, value.disabled_events)
        _write_strings(writer, value.completed_quest_requirements)
        _write_privilege_discounts(writer, value.privilege_discounts)
    else:
        for flag in (
            value.is_recommended,
            value.dynamic_price,
            value.is_new,
            value.auto_identify,
            value.once_per_character,
            value.scale_to_player_level,
            value.hide_not_suitable,
            value.event_timed,
            # release261 reads DirectlyBuyOffer as the ninth flag before Rarity.
            value.directly_buy_offer,
        ):
            writer.write_bool(flag)
        writer.write_uint8(value.rarity)
        writer.write_bytes(int(value.category).to_bytes(2, "little"))
        writer.write_string(value.icon_brush)
        writer.write_string(value.icon_configuration)
        writer.write_string(value.item_id)
        _write_string_floats(writer, value.discount_events)
        _write_string_floats(writer, value.privilege_discounts)
        _write_strings(writer, value.disabled_events)
        _write_strings(writer, value.completed_quest_requirements)
        _write_string_floats(writer, value.conversion_stories)
        _write_string_floats(writer, value.veteran_discounts)
        writer.write_bool(value.timed_offer)


def _read_shop_offer(reader: BitReader) -> ShopOffer | None:
    if not reader.read_bool():
        return None
    resource_id = reader.read_string()
    wire = tuple(reader.read_uint32_le() for _ in range(12))
    numbers = (wire[0], wire[1], wire[3], wire[4], wire[5], wire[2], *wire[6:])
    if is_release225():
        flags = tuple(reader.read_bool() for _ in range(7))
        rarity = reader.read_uint8()
        category = int.from_bytes(reader.read_bytes(2), "little")
        icon_brush = reader.read_string()
        item_id = reader.read_string()
        discount_events = _read_string_floats(reader)
        conversion_stories = _read_string_floats(reader)
        disabled_events = _read_strings(reader)
        completed_quest_requirements = _read_strings(reader)
        privilege_discounts = _read_privilege_discounts(reader)
        return ShopOffer(
            resource_id,
            *numbers,
            *flags,
            False,
            False,
            rarity,
            category,
            icon_brush,
            "",
            item_id,
            discount_events,
            privilege_discounts,
            disabled_events,
            completed_quest_requirements,
            conversion_stories,
            (),
            False,
        )
    else:
        flags = tuple(reader.read_bool() for _ in range(9))
        rarity = reader.read_uint8()
        category = int.from_bytes(reader.read_bytes(2), "little")
        strings = tuple(reader.read_string() for _ in range(3))
        discount_events = _read_string_floats(reader)
        privilege_discounts = _read_string_floats(reader)
        disabled_events = _read_strings(reader)
        completed_quest_requirements = _read_strings(reader)
        conversion_stories = _read_string_floats(reader)
        veteran_discounts = _read_string_floats(reader)
        timed_offer = reader.read_bool()
        return ShopOffer(
            resource_id,
            *numbers,
            *flags,
            rarity,
            category,
            *strings,
            discount_events,
            privilege_discounts,
            disabled_events,
            completed_quest_requirements,
            conversion_stories,
            veteran_discounts,
            timed_offer,
        )


def write_offer_command_body(writer: BitWriter, value: OfferCommand) -> None:
    writer.write_string(value.shop_id)
    writer.write_bool(value.field_60)
    writer.write_bool(value.player_can_sell)
    writer.write_uint32_le(len(value.offers))
    for offer in value.offers:
        _write_shop_offer(writer, offer)
    writer.write_uint32_le(len(value.payment_items))
    for item in value.payment_items:
        writer.write_bool(item is not None)
        if item is not None:
            writer.write_string(item.resource_id)
            writer.write_uint32_le(item.payment_item_id)
    writer.write_uint32_le(len(value.categories))
    for category in value.categories:
        writer.write_bytes(int(category).to_bytes(2, "little"))
    # ClientTradingManager::HandleOfferCommand (0x14027b128) rebuilds its
    # repurchase list from +0xc8, including when field_60 is true (refresh).
    writer.write_uint32_le(len(value.sold_items))
    for item in value.sold_items:
        encode_item_info(writer, item)


def read_offer_command_body(reader: BitReader) -> OfferCommand:
    shop_id = reader.read_string()
    field_60 = reader.read_bool()
    player_can_sell = reader.read_bool()
    offers = tuple(
        _read_shop_offer(reader) for _ in range(reader.read_uint32_le())
    )
    payment_items = []
    for _ in range(reader.read_uint32_le()):
        payment_items.append(
            PaymentItem(reader.read_string(), reader.read_uint32_le())
            if reader.read_bool()
            else None
        )
    categories = tuple(
        int.from_bytes(reader.read_bytes(2), "little")
        for _ in range(reader.read_uint32_le())
    )
    sold_items = tuple(
        decode_item_info(reader) for _ in range(reader.read_uint32_le())
    )
    return OfferCommand(
        shop_id,
        field_60,
        player_can_sell,
        offers,
        tuple(payment_items),
        categories,
        sold_items,
    )


def encode_offer_command(
    value: OfferCommand, *, actor_id: int = 0
) -> tuple[bytes, int]:
    writer = BitWriter()
    writer.write_uint8(0x84)
    writer.write_bytes(OFFER_COMMAND.to_bytes(2, "little"))
    write_offer_command_body(writer, value)
    writer.write_uint32_le(actor_id)
    return writer.finish()


def decode_offer_command(
    payload: bytes, bit_length: int
) -> tuple[OfferCommand, int]:
    reader = BitReader(payload, bit_length)
    if reader.read_uint8() != 0x84:
        raise ValueError("OfferCommand is not a single server command")
    command_id = int.from_bytes(reader.read_bytes(2), "little")
    if command_id != OFFER_COMMAND:
        raise ValueError(f"expected OfferCommand, got 0x{command_id:04x}")
    value = read_offer_command_body(reader)
    actor_id = reader.read_uint32_le()
    if reader.remaining:
        raise ValueError(f"OfferCommand has {reader.remaining} unread bits")
    return value, actor_id


def encode_offer_response_batch(
    value: OfferCommand,
    *,
    timed_offers_actor_id: int,
    offer_actor_id: int = 0,
) -> tuple[bytes, int]:
    """Encode the retail 0x0082 -> 0x005a response ordering."""

    writer = BitWriter()
    writer.write_uint8(0x85)
    writer.write_bytes(TIMED_OFFERS_INFO_COMMAND.to_bytes(2, "little"))
    writer.write_uint64_le(0)  # server time; zero in the captured response
    writer.write_uint32_le(0)  # no active timed offers
    writer.write_uint32_le(timed_offers_actor_id)
    writer.write_uint8(0xFF)
    writer.write_bytes(OFFER_COMMAND.to_bytes(2, "little"))
    write_offer_command_body(writer, value)
    writer.write_uint32_le(offer_actor_id)
    writer.write_uint8(0xFF)
    return writer.finish()


def _split_strings(value: object, separator: str = ";") -> tuple[str, ...]:
    return tuple(
        part.strip()
        for part in str(value or "").split(separator)
        if part.strip()
    )


def _parse_string_floats(value: object) -> tuple[OfferStringFloat, ...]:
    result = []
    for part in re.split(r"[;|]", str(value or "")):
        part = part.strip()
        if not part:
            continue
        resource_id, separator, number = part.partition(":")
        if not separator:
            raise ValueError(f"invalid shop modifier {part!r}")
        result.append(OfferStringFloat(resource_id.strip(), float(number)))
    return tuple(result)


def _row_val(row: object, key: str, default: object = None) -> object:
    try:
        val = row[key]  # type: ignore[index]
        return default if val is None else val
    except (IndexError, KeyError):
        return default


def _open_read_only(path: Path) -> sqlite3.Connection:
    if not resident_content.is_file(path):
        raise FileNotFoundError(f"static database not found: {path}")
    database = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    database.row_factory = sqlite3.Row
    return database


def _magic_royal_gems(database: sqlite3.Connection) -> tuple[sqlite3.Row, ...]:
    """Return all authored Magic-tier Royal Gems."""
    return tuple(database.execute(
        "SELECT * FROM _Template_Item WHERE Id LIKE 'gem_%_i_magic' AND Obsolete=0 ORDER BY Id"
    ).fetchall())


def _supreme_runes(database: sqlite3.Connection, class_name: str) -> tuple[sqlite3.Row, ...]:
    """Return the max-tier (Supreme) variant of every rune."""
    rows = database.execute(
        "SELECT * FROM _Template_Item WHERE ItemCategory='EquipmentGem' "
        "AND (Name LIKE '%rune%' OR Id LIKE '%rune%') AND Obsolete=0 "
        "ORDER BY Id"
    ).fetchall()
    groups: dict[str, list[tuple[int, sqlite3.Row]]] = {}
    for r in rows:
        item_class = str(r["CharClass"] or "").lower()
        if item_class and class_name not in item_class and item_class != "none":
            continue
        m = re.match(r"^(.*?)_0(\d)$", str(r["Id"]))
        if m:
            base, tier = m.group(1), int(m.group(2))
            groups.setdefault(base, []).append((tier, r))
        else:
            groups.setdefault(str(r["Id"]), []).append((0, r))
    results = []
    for _, items in sorted(groups.items()):
        items.sort(key=lambda x: x[0], reverse=True)
        results.append(items[0][1])
    return tuple(results)


def _all_jewels(database: sqlite3.Connection, class_name: str) -> tuple[sqlite3.Row, ...]:
    """Return unique/event jewels and the Magic variant of ranked jewels."""
    rows = database.execute(
        "SELECT * FROM _Template_Item WHERE ItemCategory='EquipmentGem' "
        "AND Id NOT LIKE 'gem_%' AND Name NOT LIKE '%rune%' AND Id NOT LIKE '%rune%' AND Obsolete=0 "
        "ORDER BY Id"
    ).fetchall()
    groups: dict[str, list[tuple[int, sqlite3.Row]]] = {}
    # The jeweler should offer the Magic version of ranked jewel families,
    # rather than selecting their stronger Epic variant.
    rarity_order = {
        "common": 0,
        "uncommon": 1,
        "rare": 2,
        "epic": 3,
        "magic": 4,
        "unique": 5,
    }
    for j in rows:
        jid = str(j["Id"])
        item_class = str(j["CharClass"] or "").lower()
        if item_class and class_name not in item_class and item_class != "none":
            continue
        m = re.match(r"^(.*?)_(common|uncommon|magic|rare|epic)$", jid)
        if m:
            base, rar = m.group(1), m.group(2)
            groups.setdefault(base, []).append((rarity_order[rar], j))
            continue
        m = re.match(r"^(.*?)_0(\d)$", jid)
        if m:
            base, tier = m.group(1), int(m.group(2))
            groups.setdefault(base, []).append((tier, j))
            continue
        groups.setdefault(jid, []).append((0, j))
    results = []
    for _, items in sorted(groups.items()):
        items.sort(key=lambda x: x[0], reverse=True)
        results.append(items[0][1])
    return tuple(results)


def _smith_equipment_rows(
    database: sqlite3.Connection,
    class_name: str,
    *,
    include_a0200_extras: bool = False,
) -> tuple[sqlite3.Row, ...]:
    """Return PW sets, Dragan sets, Witch sets, Mystery Cube sets, boss cloaks, and mythics."""
    item_cols = {r[1] for r in database.execute("PRAGMA table_info(_Template_Item)").fetchall()}
    icon_conf_expr = "IconConfiguration" if "IconConfiguration" in item_cols else "'' AS IconConfiguration"
    
    rows = database.execute(f"""
        SELECT Id, DefaultRarity, CharClass, SlotType, ItemCategory, MaxSocketCount, IconBrush, {icon_conf_expr}
        FROM _Template_Item
        WHERE DefaultRarity IN ('Unique', 'Set', 'Mythic')
          AND Obsolete = 0
        ORDER BY Id
    """).fetchall()
    
    pw_keywords = (
        '_pw_', '_pw0', 'ammon', 'grimmag', 'heredur', 'bearach', 'arachna',
        'khalys', 'herald', 'sigrismarr', 'gorga', 'mortis', 'medusa',
        'destruct', 'nefertari', 'balor', 'asar'
    )
    dragan_keywords = ('dragan',)
    witch_keywords = ('newmoon', 'karabossa', 'magotina', 'witch', 'bloodmage', 'vargulf', 'fullmoon')
    cube_keywords = ('mysticcube', 'mysticcubes')
    smith_extra_t7_items = {
        "mage_unique_2h_staff2h_bloodmoon_set",
        "mage_unique_torso_pw",
        "mage_unique_belt_bloodmoon_set",
        "mage_unique_ring_bloodmoon_set",
        "all_unique_belt_premium_01",
        "all_unique_ring_premium_01",
    }
    boss_cloak_keywords = (
        'heredur', 'grimmag', 'arachna', 'bearach', 'khalys', 'herald',
        'sigris', 'gorga', 'mortis', 'destruct', 'balor', 'dragan',
        'karabossa', 'magotina', 'nefertari', 'kaylin', 'gwenfara',
        'sargon', 'asar', 'medusa', 'e_bos'
    )
    
    matched = []
    for r in rows:
        item_id = str(r['Id']).lower()
        item_class = str(r['CharClass'] or '').lower()
        if item_class and class_name not in item_class and item_class != 'none':
            continue
            
        slot = str(r['SlotType'] or '').lower()
        cat = str(r['ItemCategory'] or '')
        
        is_cloak = (
            cat in ('Cloak', 'OffenseBackitem', 'DefenseBackitem')
            or 'cloak' in slot or 'backitem' in slot or 'banner' in slot
        )
        is_boss_cloak = is_cloak and any(k in item_id for k in boss_cloak_keywords)
        is_pw = any(k in item_id for k in pw_keywords) and not is_cloak
        is_dragan = any(k in item_id for k in dragan_keywords) and not is_cloak
        is_witch = any(k in item_id for k in witch_keywords) and not is_cloak
        is_cube = any(k in item_id for k in cube_keywords)
        is_mythic = str(r['DefaultRarity']) == 'Mythic'
        is_smith_extra = include_a0200_extras and item_id in smith_extra_t7_items
        
        if (is_pw or is_dragan or is_witch or is_cube or is_boss_cloak
                or is_mythic or is_smith_extra):
            matched.append(r)
            
    return tuple(matched)


_PW_MATERI_TRADER_SET_TAGS = {
    "pw003": "grimmag",
    "pw006": "arachna",
    "pw009": "heredur",
    "pw012": "bearach",
    "pw015": "khalys",
    "pw018": "herald",
    "pw021": "sigrismarr",
    "pw024": "medusa",
}
_PW_MATERI_TRADER_BASE_PRICE = 2_000


def _pw_materi_trader_offer_category(item) -> int | None:
    """Map a PW set item to the shop category used by the equipment UI."""

    item_category = str(item["ItemCategory"] or "")
    slot_types = {
        value.strip().casefold()
        for value in str(item["SlotType"] or "").split(",")
        if value.strip()
    }
    if item_category in {"Cloak", "OffenseBackitem", "DefenseBackitem"}:
        category_name = "Cloak"
    elif item_category in {
        "Shield", "Absorber", "Orb", "DefenseQuiver", "Offhand", "Book",
    }:
        category_name = "Shield"
    elif item_category == "Jewelry" or slot_types.intersection({
        "ringslot", "amuletslot", "neckslot", "beltslot",
    }):
        category_name = "Jewelry"
    elif item_category in {"WeaponModifier", "Armor"}:
        category_name = "Armor"
    elif item_category in {"Weapon", "SmallWeapon", "OneHand", "TwoHand"}:
        if (
            {"lefthandslot", "righthandslot"}.issubset(slot_types)
            or "twohand" in item_category.casefold()
        ):
            category_name = "TwoHand"
        else:
            category_name = "OneHand"
    elif "lefthandslot" in slot_types:
        category_name = "TwoHand"
    else:
        category_name = "Armor"
    return OFFER_CATEGORY_IDS.get(category_name)


def _pw_materi_trader_base_price(item) -> int:
    """Return the tier-1 Materi cost for a PW set item's equipment slot."""

    item_category = str(item["ItemCategory"] or "").casefold()
    class_name = str(item["CharClass"] or "").strip().casefold()
    slots = {
        value.strip().casefold()
        for value in str(item["SlotType"] or "").split(",")
        if value.strip()
    }

    if item_category in {"cloak", "offensebackitem", "defensebackitem"} \
            or "cloakslot" in slots:
        return 2_500
    if item_category in {"shield", "absorber", "orb", "defensequiver", "offhand", "book"}:
        return 2_500 if item_category == "shield" else _PW_MATERI_TRADER_BASE_PRICE
    if item_category == "jewelry" or slots.intersection({
        "ringslot", "amuletslot", "neckslot", "beltslot",
    }):
        return _PW_MATERI_TRADER_BASE_PRICE if "beltslot" in slots else 2_500
    if item_category in {"weapon", "smallweapon", "onehand", "twohand"}:
        two_handed = (
            {"lefthandslot", "righthandslot"}.issubset(slots)
            or item_category == "twohand"
        )
        if not two_handed:
            return 3_000
        # The warrior's two-handed mace is the premium weapon in the PW sets;
        # the staff, bow and rifle use the lower two-handed price point.
        return 4_000 if class_name == "warrior" else 3_500
    if "weaponmodslot" in slots or item_category == "weaponmodifier":
        return _PW_MATERI_TRADER_BASE_PRICE
    if item_category == "armor" or slots.intersection({
        "helmetslot", "shoulderslot", "torsoslot", "glovesslot", "bootsslot",
    }):
        return 2_000 if "torsoslot" in slots else 1_500
    return _PW_MATERI_TRADER_BASE_PRICE


def _pw_materi_trader_offers(
    database: sqlite3.Connection,
    shop_id: str,
    class_name: str,
    *,
    existing_item_ids: set[str],
) -> tuple[ShopOffer, ...]:
    """Build the class and boss-specific Materi inventory for a PW trader."""

    match = re.fullmatch(
        r"(pw\d{3})_materi_trader_diff_(\d{2})",
        str(shop_id).strip().casefold(),
    )
    if match is None:
        return ()
    map_prefix, raw_difficulty = match.groups()
    boss_tag = _PW_MATERI_TRADER_SET_TAGS.get(map_prefix)
    difficulty = int(raw_difficulty)
    class_name = str(class_name or "").strip().casefold()
    if boss_tag is None or not 1 <= difficulty <= 10 or class_name not in {
        "warrior", "mage", "ranger", "dwarf",
    }:
        return ()

    set_id = (
        f"set_{class_name}_pw_medusa"
        if boss_tag == "medusa"
        else f"set_{class_name}_{boss_tag}_T3"
    )
    set_row = database.execute(
        "SELECT SetParts FROM _Template_ItemSet WHERE Id=? LIMIT 1",
        (set_id,),
    ).fetchone()
    if set_row is None:
        return ()

    item_ids = tuple(dict.fromkeys(
        variant.strip()
        for part in str(set_row["SetParts"] or "").split(";")
        for variant in part.split("|")
        if "_pw_" in variant.casefold()
        and variant.strip().casefold().endswith("_set")
    ))
    offers = []
    for item_id in item_ids:
        if item_id in existing_item_ids:
            continue
        item = database.execute(
            "SELECT Id,DefaultRarity,CharClass,SlotType,ItemCategory,"
            "RequiredLevel,Obsolete,IconBrush FROM _Template_Item WHERE Id=? LIMIT 1",
            (item_id,),
        ).fetchone()
        if item is None or bool(item["Obsolete"]):
            continue
        item_classes = {
            value.strip().casefold()
            for value in str(item["CharClass"] or "").split(",")
            if value.strip()
        }
        if item_classes and class_name not in item_classes:
            continue
        category = _pw_materi_trader_offer_category(item)
        if category is None:
            continue
        rarity_name = str(item["DefaultRarity"] or "Unique")
        rarity = OFFER_RARITY_IDS.get(
            rarity_name, OFFER_RARITY_IDS["Unique"],
        )
        offers.append(ShopOffer(
            resource_id=(
                f"pw_materi_{map_prefix}_{difficulty:02d}_{item_id}"
            ),
            price_rc=0,
            price_vc=0,
            price_gc=0,
            price_ec=0,
            price_uc=0,
            price_arena=0,
            price_ic=_pw_materi_trader_base_price(item) * difficulty,
            amount=1,
            difficulty=0,
            timed_offer_amount=0,
            min_player_level=max(1, int(item["RequiredLevel"] or 1)),
            max_player_level=200,
            is_recommended=False,
            dynamic_price=False,
            is_new=False,
            auto_identify=False,
            once_per_character=False,
            scale_to_player_level=False,
            hide_not_suitable=False,
            event_timed=False,
            directly_buy_offer=False,
            rarity=rarity,
            category=category,
            icon_brush=str(item["IconBrush"] or ""),
            icon_configuration="",
            item_id=item_id,
        ))
    return tuple(offers)


def _socket_limit_at_level(schedule: object, level: int) -> int:
    text = str(schedule or "0")
    if ":" not in text:
        return max(0, int(text))
    result = 0
    for entry in text.split(","):
        if not entry.strip():
            continue
        threshold, count = (int(value) for value in entry.split(":", 1))
        if level >= threshold:
            result = count
    return max(0, min(255, result))


def _maximum_socket_setup(schedule: object, max_item_level: int) -> tuple[int, int]:
    """Return the allowed item level and socket count at its highest tier."""

    text = str(schedule or "0")
    if ":" not in text:
        return 1, max(0, min(255, int(text)))
    thresholds = [
        int(entry.split(":", 1)[0])
        for entry in text.split(",")
        if entry.strip()
    ]
    if not thresholds:
        return 1, 0
    level = min(max(1, max_item_level), max(thresholds))
    return level, _socket_limit_at_level(text, level)


def _resolve_shop_icon(offer_icon: str, item_icon: str) -> str:
    offer_icon = (offer_icon or "").strip()
    item_icon = (item_icon or "").strip()
    if offer_icon and offer_icon != "icons/icon_name" and not offer_icon.startswith("icons_recipebook"):
        return offer_icon
    if item_icon and item_icon != "icons/icon_name" and not item_icon.startswith("icons_recipebook"):
        return item_icon
    if (offer_icon and "generic" in offer_icon) or (item_icon and "generic" in item_icon):
        return "icons/event_bos01_bossbox_03"
    return item_icon or offer_icon


def load_shop_offers(
    static_database_path: str | Path,
    shop_id: str,
    *,
    player_level: int,
    class_id: int,
    active_event_ids: tuple[str, ...] | frozenset[str] = (),
) -> OfferCommand:
    """Build the visible offers for one NPC shop from the shared database."""

    database = _open_read_only(Path(static_database_path))
    try:
        shop = database.execute(
            "SELECT * FROM _Template_Shop WHERE Id=?", (shop_id,)
        ).fetchone()
        if shop is None:
            raise ValueError(f"unknown NPC shop {shop_id!r}")
        from dso_server.persistence.npc_shop_overrides import NpcShopOverrideStore
        cms_overrides = NpcShopOverrideStore(static_database_path).overrides(shop_id)
        class_name = CLASS_NAMES.get(int(class_id), "").casefold()
        active_events = {
            str(value).strip().casefold()
            for value in active_event_ids
            if str(value).strip()
        }
        offers: list[ShopOffer] = []
        categories: list[int] = []
        for offer_id in _split_strings(shop["Offers"]):
            row = database.execute(
                "SELECT * FROM _Template_Offer WHERE Id=?", (offer_id,)
            ).fetchone()
            if row is None:
                continue
            offer_events = {
                value.casefold()
                for value in _split_strings(row["EventId"])
            }
            disabled_events = {
                value.casefold()
                for value in _split_strings(row["DisabledForEvents"])
            }
            item_row = None
            item_id = str(row["Item"] or "")
            if item_id:
                item_row = database.execute(
                    "SELECT ActiveEvents, EventId, OnlyActiveDuringEvent, IconBrush "
                    "FROM _Template_Item WHERE Id=? LIMIT 1",
                    (item_id,),
                ).fetchone()
            item_events = set()
            item_event_only = False
            if item_row is not None:
                item_events.update(
                    value.casefold()
                    for value in _split_strings(item_row["ActiveEvents"])
                )
                item_events.update(
                    value.casefold()
                    for value in _split_strings(item_row["EventId"])
                )
                item_event_only = bool(item_row["OnlyActiveDuringEvent"])
            required_events = offer_events | item_events
            if required_events and not required_events.intersection(
                active_events
            ):
                continue
            if item_event_only and not active_events:
                continue
            if disabled_events.intersection(active_events):
                continue
            if not (
                int(row["MinPlayerLevel"])
                <= int(player_level)
                <= int(row["MaxPlayerLevel"])
            ):
                continue
            allowed_classes = {
                name.casefold() for name in _split_strings(row["CharClass"])
            }
            if allowed_classes and class_name not in allowed_classes:
                continue
            try:
                category = offer_category_id(str(row["OfferCategory"]))
                rarity = OFFER_RARITY_IDS[str(row["Rarity"])]
            except KeyError as exc:
                raise ValueError(
                    f"shop {shop_id!r} uses an unrecovered enum {exc.args[0]!r}"
                ) from exc
            price_override = cms_overrides["prices"].get(str(row["Id"]), {})
            offers.append(
                ShopOffer(
                    resource_id=str(row["Id"]),
                    price_rc=int(price_override.get("price_rc", _row_val(row, "PriceRC", 0))),
                    price_vc=int(price_override.get("price_vc", _row_val(row, "PriceVC", 0))),
                    price_gc=int(price_override.get("price_gc", _row_val(row, "PriceGC", 0))),
                    price_ec=int(price_override.get("price_ec", _row_val(row, "PriceEC", 0))),
                    price_uc=int(price_override.get("price_uc", _row_val(row, "PriceUC", 0))),
                    price_arena=int(price_override.get("price_arena", _row_val(row, "PriceArena", 0))),
                    price_ic=int(price_override.get("price_ic", _row_val(row, "PriceIC", 0))),
                    amount=int(_row_val(row, "Amount", 1)),
                    difficulty=int(_row_val(row, "Difficulty", 0)),
                    timed_offer_amount=int(_row_val(row, "TimedOfferAmount", 0)),
                    min_player_level=int(_row_val(row, "MinPlayerLevel", 1)),
                    max_player_level=int(_row_val(row, "MaxPlayerLevel", 200)),
                    is_recommended=bool(_row_val(row, "IsRecommended", False)),
                    dynamic_price=bool(_row_val(row, "DynamicPrice", False)),
                    is_new=bool(_row_val(row, "IsNew", False)),
                    auto_identify=bool(_row_val(row, "AutoIdentify", False)),
                    once_per_character=bool(_row_val(row, "OncePerCharacter", False)),
                    scale_to_player_level=bool(_row_val(row, "ScaleToPlayerLevel", False)),
                    hide_not_suitable=bool(_row_val(row, "HideNotSuitable", False)),
                    event_timed=bool(_row_val(row, "EventTimed", False)),
                    directly_buy_offer=bool(_row_val(row, "DirectlyBuyOffer", False)),
                    rarity=rarity,
                    category=category,
                    icon_brush=_resolve_shop_icon(
                        str(_row_val(row, "IconBrush", "") or ""),
                        str(_row_val(item_row, "IconBrush", "") or "") if item_row is not None else ""
                    ),
                    icon_configuration=str(_row_val(row, "IconConfiguration", "") or ""),
                    item_id=item_id,
                    discount_events=_parse_string_floats(_row_val(row, "DiscountEvent", "")),
                    privilege_discounts=_parse_string_floats(
                        _row_val(row, "PrivilegeDiscount", "")
                    ),
                    disabled_events=_split_strings(_row_val(row, "DisabledForEvents", "")),
                    completed_quest_requirements=_split_strings(
                        _row_val(row, "CompletedQuestsRequirements", "")
                    ),
                    conversion_stories=_parse_string_floats(
                        _row_val(row, "ConversionStory", "")
                    ),
                    veteran_discounts=_parse_string_floats(
                        _row_val(row, "VeteranDiscount", "")
                    ),
                    timed_offer=bool(_row_val(row, "TimedOffer", False)),
                )
            )
            if category not in categories:
                categories.append(category)
        for category in cms_overrides["categories"]:
            category_id = int(category["category_id"])
            if category_id not in categories:
                categories.append(category_id)
        cms_offers = []
        # The game client resolves shop offers by their resource id against
        # its static offer templates. CMS-created ids do not exist there, so
        # use an otherwise-unused static offer id for the same item on the
        # wire. Keep the CMS id in the override database for administration.
        # The purchase handler keys off the ShopOffer sent here, so purchasing
        # the aliased id still uses this CMS row's item and prices.
        used_offer_ids = set(_split_strings(shop["Offers"]))
        # If the same item was added repeatedly while troubleshooting, give
        # the single client-known static offer id to the newest CMS row.
        # Older duplicate rows retain their CMS ids and cannot steal the
        # visible slot from the latest addition.
        custom_rows = sorted(
            cms_overrides["offers"],
            key=lambda row: float(row.get("created_at", 0)),
            reverse=True,
        )
        for row in custom_rows:
            category_id = int(row["category_id"])
            if category_id not in categories:
                categories.append(category_id)
            item = database.execute(
                "SELECT DefaultRarity, CharClass, IconBrush FROM _Template_Item WHERE Id=?",
                (row["item_id"],),
            ).fetchone()
            if item is None:
                continue
            allowed_classes = {
                name.casefold()
                for name in _split_strings(item["CharClass"], ",")
            }
            if allowed_classes and class_name not in allowed_classes:
                continue
            rarity_name = str(item["DefaultRarity"] or "Common")
            try:
                rarity = OFFER_RARITY_IDS[rarity_name]
            except KeyError as exc:
                raise ValueError(
                    f"item {row['item_id']!r} uses unknown rarity {rarity_name!r}"
                ) from exc
            candidates = database.execute(
                "SELECT Id,OfferCategory FROM _Template_Offer WHERE Item=? "
                "ORDER BY Id",
                (row["item_id"],),
            ).fetchall()
            category_candidates = [
                str(candidate["Id"])
                for candidate in candidates
                if offer_category_ids().get(str(candidate["OfferCategory"]), offer_category_id("Misc"))
                == category_id
            ]
            other_candidates = [
                str(candidate["Id"])
                for candidate in candidates
                if str(candidate["Id"]) not in category_candidates
            ]
            resource_id = next(
                (
                    candidate_id
                    for candidate_id in category_candidates
                    if candidate_id not in used_offer_ids
                ),
                None,
            )
            if resource_id is None and not category_candidates:
                resource_id = next(
                    (
                        candidate_id
                        for candidate_id in other_candidates
                        if candidate_id not in used_offer_ids
                    ),
                    str(row["offer_id"]),
                )
            elif resource_id is None:
                resource_id = str(row["offer_id"])
            used_offer_ids.add(resource_id)
            cms_offers.append(
                ShopOffer(
                    resource_id=resource_id,
                    price_rc=int(row["price_rc"]),
                    price_vc=int(row["price_vc"]),
                    price_gc=int(row["price_gc"]),
                    price_ec=int(row["price_ec"]),
                    price_uc=int(row["price_uc"]),
                    price_arena=int(row["price_arena"]),
                    price_ic=int(row["price_ic"]),
                    amount=int(row["amount"]),
                    difficulty=0,
                    timed_offer_amount=0,
                    min_player_level=1,
                    max_player_level=200,
                    is_recommended=False,
                    dynamic_price=False,
                    is_new=False,
                    auto_identify=False,
                    once_per_character=False,
                    scale_to_player_level=False,
                    hide_not_suitable=False,
                    event_timed=False,
                    directly_buy_offer=False,
                    rarity=rarity,
                    category=category_id,
                    icon_brush=str(_row_val(item, "IconBrush", "") or ""),
                    icon_configuration="",
                    item_id=str(row["item_id"]),
                )
            )
        # Place CMS additions before static offers. The client preserves offer
        # order within a category, and long NPC inventories otherwise bury new
        # items at the very end of the shop list.
        offers = cms_offers + offers
        if "smith" in str(shop["Id"]).casefold():
            present_items = {offer.item_id for offer in offers}
            for item in _smith_equipment_rows(
                database,
                class_name,
                include_a0200_extras=str(shop["Id"]) == "smith_hub_a0200",
            ):
                template_id = str(item["Id"])
                cat = str(item["ItemCategory"] or "")
                slot = str(item["SlotType"] or "").lower()
                slot_types = tuple(
                    value.strip()
                    for value in str(item["SlotType"] or "").split(",")
                    if value.strip()
                )
                if cat in ("Cloak", "OffenseBackitem", "DefenseBackitem") or "cloak" in slot or "backitem" in slot or "banner" in slot:
                    category_name = "Cloak"
                elif cat in ("Shield", "Absorber", "Orb", "DefenseQuiver", "Offhand"):
                    category_name = "Shield"
                elif cat == "Jewelry" or any(s in slot for s in ("ringslot", "amuletslot", "neckslot", "beltslot")):
                    category_name = "Jewelry"
                elif cat in ("WeaponModifier", "Armor"):
                    category_name = "Armor"
                elif cat in ("Weapon", "SmallWeapon", "OneHand", "TwoHand"):
                    if "lefthandslot" in slot and "righthandslot" in slot:
                        category_name = "TwoHand"
                    elif "twohand" in cat.lower():
                        category_name = "TwoHand"
                    else:
                        category_name = "OneHand"
                elif "lefthandslot" in slot:
                    category_name = "TwoHand"
                else:
                    category_name = "Armor"

                category = OFFER_CATEGORY_IDS[category_name]
                if category not in categories:
                    categories.append(category)
                socket_count = _socket_limit_at_level(
                    item["MaxSocketCount"], 55
                )
                if template_id in present_items:
                    offers = [
                        replace(
                            offer,
                            unlocked_socket_count=socket_count,
                            item_level_override=55,
                            enchantment_roll_quality_override=100,
                            base_enchantment_tier_override=7,
                        )
                        if offer.item_id == template_id else offer
                        for offer in offers
                    ]
                    continue
                rarity = OFFER_RARITY_IDS.get(str(item["DefaultRarity"] or "Unique"), OFFER_RARITY_IDS["Unique"])
                offers.append(
                    ShopOffer(
                        resource_id=f"smith_t7_55_{template_id}",
                        price_rc=0,
                        price_vc=1,
                        price_gc=0,
                        price_ec=0,
                        price_uc=0,
                        price_arena=0,
                        price_ic=0,
                        amount=1,
                        difficulty=0,
                        timed_offer_amount=0,
                        min_player_level=1,
                        max_player_level=200,
                        is_recommended=False,
                        dynamic_price=False,
                        is_new=False,
                        auto_identify=False,
                        once_per_character=False,
                        scale_to_player_level=False,
                        hide_not_suitable=False,
                        event_timed=False,
                        directly_buy_offer=False,
                        rarity=rarity,
                        category=category,
                        icon_brush=str(_row_val(item, "IconBrush", "") or ""),
                        icon_configuration=str(_row_val(item, "IconConfiguration", "") or ""),
                        item_id=template_id,
                        unlocked_socket_count=socket_count,
                        item_level_override=55,
                        enchantment_roll_quality_override=100,
                        base_enchantment_tier_override=7,
                    )
                )
                present_items.add(template_id)
        if str(shop["Id"]) == "jewelry_hub_all":
            # 1. Magic Royal Gems
            for item in _magic_royal_gems(database):
                template_id = str(item["Id"])
                resource_id = f"jewelry_royal_magic_{template_id}"
                price_override = cms_overrides["prices"].get(resource_id, {})
                offers.append(
                    ShopOffer(
                        resource_id=resource_id,
                        price_rc=int(price_override.get("price_rc", 0)),
                        price_vc=int(price_override.get("price_vc", 1)),
                        price_gc=int(price_override.get("price_gc", 0)),
                        price_ec=int(price_override.get("price_ec", 0)),
                        price_uc=int(price_override.get("price_uc", 0)),
                        price_arena=int(price_override.get("price_arena", 0)),
                        price_ic=int(price_override.get("price_ic", 0)),
                        amount=1,
                        difficulty=0,
                        timed_offer_amount=0,
                        min_player_level=1,
                        max_player_level=200,
                        is_recommended=False,
                        dynamic_price=False,
                        is_new=False,
                        auto_identify=False,
                        once_per_character=False,
                        scale_to_player_level=False,
                        hide_not_suitable=False,
                        event_timed=False,
                        directly_buy_offer=False,
                        rarity=OFFER_RARITY_IDS["Magic"],
                        category=OFFER_CATEGORY_IDS["ItemGem"],
                        icon_brush=str(_row_val(item, "IconBrush", "") or ""),
                        icon_configuration=str(_row_val(item, "IconConfiguration", "") or ""),
                        item_id=template_id,
                    )
                )
                if OFFER_CATEGORY_IDS["ItemGem"] not in categories:
                    categories.append(OFFER_CATEGORY_IDS["ItemGem"])

            # 2. Supreme Runes
            for item in _supreme_runes(database, class_name):
                template_id = str(item["Id"])
                resource_id = f"jewelry_supreme_rune_{template_id}"
                price_override = cms_overrides["prices"].get(resource_id, {})
                rarity_name = str(item["DefaultRarity"] or "Unique")
                rarity = OFFER_RARITY_IDS.get(rarity_name, OFFER_RARITY_IDS["Unique"])
                offers.append(
                    ShopOffer(
                        resource_id=resource_id,
                        price_rc=int(price_override.get("price_rc", 0)),
                        price_vc=int(price_override.get("price_vc", 1)),
                        price_gc=int(price_override.get("price_gc", 0)),
                        price_ec=int(price_override.get("price_ec", 0)),
                        price_uc=int(price_override.get("price_uc", 0)),
                        price_arena=int(price_override.get("price_arena", 0)),
                        price_ic=int(price_override.get("price_ic", 0)),
                        amount=1,
                        difficulty=0,
                        timed_offer_amount=0,
                        min_player_level=1,
                        max_player_level=200,
                        is_recommended=False,
                        dynamic_price=False,
                        is_new=False,
                        auto_identify=False,
                        once_per_character=False,
                        scale_to_player_level=False,
                        hide_not_suitable=False,
                        event_timed=False,
                        directly_buy_offer=False,
                        rarity=rarity,
                        category=OFFER_CATEGORY_IDS["ItemGemCe55"],
                        icon_brush=str(_row_val(item, "IconBrush", "") or ""),
                        icon_configuration=str(_row_val(item, "IconConfiguration", "") or ""),
                        item_id=template_id,
                    )
                )
                if OFFER_CATEGORY_IDS["ItemGemCe55"] not in categories:
                    categories.append(OFFER_CATEGORY_IDS["ItemGemCe55"])

            # 3. All Jewels
            for item in _all_jewels(database, class_name):
                template_id = str(item["Id"])
                resource_id = f"jewelry_jewel_{template_id}"
                price_override = cms_overrides["prices"].get(resource_id, {})
                rarity_name = str(item["DefaultRarity"] or "Unique")
                rarity = OFFER_RARITY_IDS.get(rarity_name, OFFER_RARITY_IDS["Unique"])
                offers.append(
                    ShopOffer(
                        resource_id=resource_id,
                        price_rc=int(price_override.get("price_rc", 0)),
                        price_vc=int(price_override.get("price_vc", 1)),
                        price_gc=int(price_override.get("price_gc", 0)),
                        price_ec=int(price_override.get("price_ec", 0)),
                        price_uc=int(price_override.get("price_uc", 0)),
                        price_arena=int(price_override.get("price_arena", 0)),
                        price_ic=int(price_override.get("price_ic", 0)),
                        amount=1,
                        difficulty=0,
                        timed_offer_amount=0,
                        min_player_level=1,
                        max_player_level=200,
                        is_recommended=False,
                        dynamic_price=False,
                        is_new=False,
                        auto_identify=False,
                        once_per_character=False,
                        scale_to_player_level=False,
                        hide_not_suitable=False,
                        event_timed=False,
                        directly_buy_offer=False,
                        rarity=rarity,
                        category=OFFER_CATEGORY_IDS["ItemGemCe55"],
                        icon_brush=str(_row_val(item, "IconBrush", "") or ""),
                        icon_configuration=str(_row_val(item, "IconConfiguration", "") or ""),
                        item_id=template_id,
                    )
                )
                if OFFER_CATEGORY_IDS["ItemGemCe55"] not in categories:
                    categories.append(OFFER_CATEGORY_IDS["ItemGemCe55"])
        materi_offers = _pw_materi_trader_offers(
            database,
            str(shop["Id"]),
            class_name,
            existing_item_ids={offer.item_id for offer in offers},
        )
        for offer in materi_offers:
            offers.append(offer)
            if offer.category not in categories:
                categories.append(offer.category)
        return OfferCommand(
            str(shop["Id"]),
            False,
            bool(shop["PlayerCanSell"]),
            tuple(offers),
            (),
            tuple(categories),
        )
    finally:
        database.close()
