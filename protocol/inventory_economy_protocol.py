"""Authoritative inventory economy mutations and client request codecs.

The retail client predicts destructive inventory operations before their
commands reach the server.  The server must nevertheless commit the same
change and publish a complete allocation snapshot; otherwise the removed item
returns on refresh and its stale slot becomes an invisible occupied slot.
"""

from __future__ import annotations

from dso_server.runtime import resident_content
from dso_server.protocol.command_ids import command_id
import copy
from dataclasses import dataclass, replace
from functools import lru_cache
from pathlib import Path
import sqlite3
from collections import Counter

from dso_server.protocol.character_selection import BitReader
from dso_server.protocol.commerce_protocol import (
    InventoryPurchaseMutation,
    PurchaseItemDefinition,
    PurchasePrice,
    add_purchased_item,
    load_purchase_item_definition,
    free_inventory_location,
)
from dso_server.protocol.currency_protocol import (
    GAME_CURRENCY_BY_WIRE_ID,
    GameCurrencyChanged,
    normalize_game_currency_balances,
)
from dso_server.protocol.inventory_codec import (
    InventoryInfo,
    ItemInfo,
    clear_inventory_storage_allocations,
    clone_inventory_info,
    retain_inventory_storage_allocations,
)
from dso_server.protocol.player_init_protocol import CurrencyChanged
from dso_server.protocol.membership_protocol import (
    DELUXE_MEMBERSHIP,
    PREMIUM_MEMBERSHIP,
)


SALVAGE_COMMAND = command_id("Commands::SalvageCommand", 0x0031)
CRAFTING_COMMAND = command_id("Commands::CraftingCommand", 0x005B)
CRAFTING_RESULT_ACCEPTANCE_COMMAND = command_id(
    "Commands::CraftingResultAcceptanceCommand", 0x005D
)


@dataclass(frozen=True)
class SalvageRequest:
    item_ids: tuple[int, ...]
    mode: int = 0


@dataclass(frozen=True)
class CraftingRequest:
    item_ids: tuple[int, ...]
    recipe_id: str
    amount: int
    mode: int = 0
    payment_currency: int = 0
    source_slot: int = 0xFF
    field_00: int = 0
    field_10: int = 0
    field_14: int = 0


@dataclass(frozen=True)
class CraftingResultAcceptance:
    accepted: bool


@dataclass(frozen=True)
class CraftingRecipe:
    resource_id: str
    result_template_id: str
    result_amount: int
    result_is_loot_table: bool
    ingredients: tuple[tuple[str, int], ...]
    price: PurchasePrice
    unlock_resource_id: str
    minimum_level: int
    crafting_recipe_type: str = ""
    scale_price_rc: bool = False
    scale_price_vc: bool = False
    # Recipe ingredient slots can accept several templates (R225 encodes
    # these with ``|``). ``ingredients`` keeps one canonical option for
    # callers that only need to display or inspect the recipe; the gameplay
    # handler resolves the actual selected templates before consuming items.
    ingredient_options: tuple[tuple[tuple[str, int], ...], ...] = ()
    # Dynamic equipment recipes describe their accepted inputs by item
    # category/rarity instead of fixed ingredient template IDs.
    crafting_category: str = ""
    ingredient_item_category: tuple[str, ...] = ()
    ingredient_rarity: str = ""


@dataclass(frozen=True)
class InventoryMutation:
    inventory: InventoryInfo
    delta: InventoryInfo
    final: InventoryInfo
    next_item_id: int
    changed_items: tuple[ItemInfo, ...]
    removed_item_ids: tuple[int, ...]
    replacements: dict[int, int]


@dataclass(frozen=True)
class CurrencyItemCredit:
    currency: CurrencyChanged
    game_currencies: dict[str, int]
    game_currency_update: GameCurrencyChanged | None
    amount: int
    name: str


@dataclass(frozen=True)
class ItemMeltReward:
    glyphs: int = 0
    dust_template_id: str = ""
    dust_amount: int = 0


def _request_reader(payload: bytes, expected: int) -> BitReader:
    reader = BitReader(payload)
    if reader.read_uint8() != 0x8B:
        raise ValueError("request is not a client command")
    command_id = int.from_bytes(reader.read_bytes(2), "little")
    if command_id != expected:
        raise ValueError(
            f"expected command 0x{expected:04x}, got 0x{command_id:04x}"
        )
    return reader


def _consume_zero_padding(reader: BitReader, label: str) -> None:
    if reader.remaining and reader.read_bits(reader.remaining):
        raise ValueError(f"{label} has non-zero trailing data")


def decode_salvage_request(payload: bytes) -> SalvageRequest:
    """Decode retail ``SalvageCommand`` (0x0031)."""

    reader = _request_reader(payload, SALVAGE_COMMAND)
    count = reader.read_uint32_le()
    if count > 128:
        raise ValueError("salvage request contains too many items")
    item_ids = tuple(reader.read_uint32_le() for _ in range(count))
    mode = reader.read_uint32_le() if reader.remaining >= 32 else 0
    _consume_zero_padding(reader, "SalvageCommand")
    return SalvageRequest(item_ids, mode)


def decode_crafting_request(payload: bytes) -> CraftingRequest:
    """Decode the generated workbench ``CraftingCommand`` (0x005b)."""

    reader = _request_reader(payload, CRAFTING_COMMAND)
    field_00 = reader.read_uint8()
    count = reader.read_uint32_le()
    if count > 32:
        raise ValueError("crafting request contains too many ingredient IDs")
    item_ids = tuple(reader.read_uint32_le() for _ in range(count))
    # Live command order after the item ids:
    #
    #   payment selector (0=gold, 1=Andermant, 5=special recipe branch),
    #   source slot, requested recipe executions, recipe resource, operation
    #   mode, two reserved uint32s.
    #
    # Dismantling proves the distinction between the two uint32 fields.  The
    # value before the recipe tracks the selected stack (56, 54, ...), while
    # the value after every ``*_dismantle0`` recipe remains the mode value 2.
    payment_currency = reader.read_uint8()
    source_slot = reader.read_uint8()
    amount = reader.read_uint32_le()
    recipe_id = reader.read_string()
    # R225 sends the operation tail on some workbench paths, but other valid
    # CraftingCommand variants end immediately after the recipe resource.
    # Read each optional uint32 only when the complete field is present; any
    # remaining sub-word bits are checked as zero padding below.
    mode = reader.read_uint32_le() if reader.remaining >= 32 else 0
    field_10 = reader.read_uint32_le() if reader.remaining >= 32 else 0
    field_14 = reader.read_uint32_le() if reader.remaining >= 32 else 0
    # Selector 5 is used by special workbench recipes. Enchantment-transfer
    # recipes are identified by their recipe resource and do not debit a
    # wallet balance; other selector-5 recipes can charge their authored UC
    # price (the mercenary equipment recipes do this).
    if payment_currency not in (0, 1, 5):
        raise ValueError(
            f"CraftingCommand payment currency {payment_currency} "
            "is unsupported"
        )
    _consume_zero_padding(reader, "CraftingCommand")
    return CraftingRequest(
        item_ids=item_ids,
        recipe_id=recipe_id,
        amount=amount,
        mode=mode,
        payment_currency=payment_currency,
        source_slot=source_slot,
        field_00=field_00,
        field_10=field_10,
        field_14=field_14,
    )


def decode_crafting_result_acceptance(
    payload: bytes,
) -> CraftingResultAcceptance:
    """Decode the R225 one-bit accept/revert response (0x005d)."""

    reader = _request_reader(payload, CRAFTING_RESULT_ACCEPTANCE_COMMAND)
    accepted = reader.read_bool()
    _consume_zero_padding(reader, "CraftingResultAcceptanceCommand")
    return CraftingResultAcceptance(accepted=accepted)


def _open_database(path: str) -> sqlite3.Connection:
    database_path = Path(path)
    if not resident_content.is_file(database_path):
        raise FileNotFoundError(f"static database not found: {database_path}")
    database = sqlite3.connect(f"file:{database_path}?mode=ro", uri=True)
    database.row_factory = sqlite3.Row
    return database


def _parse_ingredient(value: object) -> tuple[str, int] | None:
    encoded = str(value or "").strip()
    if not encoded:
        return None
    template_id, separator, raw_amount = encoded.partition(":")
    amount = int(raw_amount) if separator and raw_amount else 1
    if not template_id or amount <= 0:
        raise ValueError(f"invalid crafting ingredient {encoded!r}")
    return template_id, amount


def _parse_recipe_ingredient(
    value: object,
) -> tuple[tuple[str, int], ...] | None:
    """Parse one R225 ingredient slot, including its ``|`` alternatives."""

    encoded = str(value or "").strip()
    if not encoded:
        return None
    alternatives = []
    for alternative in encoded.split("|"):
        template_id, separator, raw_amount = alternative.strip().partition(":")
        template_id = template_id.strip()
        amount = int(raw_amount) if separator and raw_amount else 1
        if not template_id or amount <= 0:
            raise ValueError(f"invalid crafting ingredient {encoded!r}")
        alternatives.append((template_id, amount))
    if len({template_id for template_id, _amount in alternatives}) != len(alternatives):
        raise ValueError(f"invalid crafting ingredient {encoded!r}")
    return tuple(alternatives)


def resolve_crafting_ingredients(
    recipe: CraftingRecipe,
    selected_template_ids: tuple[str, ...] | list[str],
) -> tuple[tuple[str, int], ...]:
    """Match selected inventory items to each authored recipe ingredient slot."""

    options = recipe.ingredient_options
    if not options:
        if recipe.ingredients and len(selected_template_ids) != len(recipe.ingredients):
            raise ValueError(
                f"recipe {recipe.resource_id!r} requires "
                f"{len(recipe.ingredients)} selected ingredient items"
            )
        return recipe.ingredients

    selected = tuple(str(template) for template in selected_template_ids)
    if len(selected) != len(options):
        raise ValueError(
            f"recipe {recipe.resource_id!r} requires {len(options)} "
            f"selected ingredient items; received {len(selected)}"
        )
    remaining = Counter(selected)
    resolved: list[str | None] = [None] * len(options)
    # Resolve the most constrained slots first, while restoring the original
    # recipe order for ingredient consumption and audit logs.
    slot_order = sorted(range(len(options)), key=lambda index: len(options[index]))

    def assign(slot_position: int) -> bool:
        if slot_position == len(slot_order):
            return not any(remaining.values())
        slot_index = slot_order[slot_position]
        for template, amount in options[slot_index]:
            if remaining[template] <= 0:
                continue
            remaining[template] -= 1
            resolved[slot_index] = template
            if assign(slot_position + 1):
                return True
            remaining[template] += 1
            resolved[slot_index] = None
        return False

    if not assign(0):
        accepted = tuple(
            "|".join(
                f"{template}:{amount}" if amount != 1 else template
                for template, amount in slot
            )
            for slot in options
        )
        raise ValueError(
            f"selected items {selected!r} do not match recipe "
            f"{recipe.resource_id!r} ingredient slots {accepted!r}"
        )
    return tuple(
        next(
            (template, amount)
            for template, amount in options[index]
            if template == resolved[index]
        )
        for index in range(len(resolved))
        if resolved[index] is not None
    )


@lru_cache(maxsize=2048)
def _load_recipe_cached(
    path: str,
    recipe_id: str,
    selected_template_ids: tuple[str, ...] = (),
) -> CraftingRecipe:
    database = _open_database(path)
    try:
        row = database.execute(
            "SELECT * FROM _Template_CraftingRecipes WHERE Id=? AND IsLive=1",
            (recipe_id,),
        ).fetchone()
        # The client appends a decimal result selector to some direct recipes
        # (for example gem_diamond_fire_e_to_f0).
        if row is None and recipe_id[-1:].isdigit():
            row = database.execute(
                "SELECT * FROM _Template_CraftingRecipes "
                "WHERE Id=? AND IsLive=1",
                (recipe_id[:-1],),
            ).fetchone()
        if row is None:
            raise ValueError(f"unknown or locked recipe {recipe_id!r}")
        ingredient_slots = tuple(
            parsed
            for parsed in (
                _parse_recipe_ingredient(row[f"IngredientItemId{index}"])
                for index in range(1, 5)
            )
            if parsed is not None
        )
        ingredient_options = ingredient_slots
        ingredients = tuple(
            slot[0] for slot in ingredient_slots
        )
        crafting_recipe_type = str(row["CraftingRecipeType"] or "")
        price_factor = 1.0
        encoded_result = str(row["CraftedItemId"] or "")
        if not ingredients and crafting_recipe_type == "OpalCreation":
            selected = Counter(str(value) for value in selected_template_ids)
            if len(selected_template_ids) != 4:
                raise ValueError(
                    "opal crafting requires exactly three gems and gem dust"
                )
            for opal_row in database.execute(
                "SELECT * FROM _Template_OpalCrafting"
            ):
                candidate_slots = tuple(
                    parsed
                    for parsed in (
                        _parse_recipe_ingredient(
                            opal_row[f"IngredientItemId{index}"]
                        )
                        for index in range(1, 5)
                    )
                    if parsed is not None
                )
                if (
                Counter(slot[0][0] for slot in candidate_slots)
                    != selected
                ):
                    continue
                ingredients = tuple(
                    slot[0] for slot in candidate_slots
                )
                ingredient_options = candidate_slots
                encoded_result = str(opal_row["CraftedItemId"] or "")
                price_factor = max(
                    0.0, float(opal_row["PriceFactor"] or 1.0)
                )
                break
            if not ingredients:
                raise ValueError(
                    "selected gems do not form an authored opal recipe"
                )
        elif not ingredients and crafting_recipe_type not in {
            "InheritEnchantmentsIncreaseRarity",
            "InheritEnchantmentsKeepRarity",
            "UpdateRarity",
        }:
            raise ValueError(f"recipe {row['Id']!r} has no item ingredients")
        result_is_loot_table = bool(row["ResultIsLootTable"])
        if result_is_loot_table:
            result_template_id = encoded_result
            result_amount = 1
        else:
            parsed_result = _parse_ingredient(encoded_result)
            if parsed_result is None and crafting_recipe_type in {
                "InheritEnchantmentsIncreaseRarity",
                "InheritEnchantmentsKeepRarity",
                "UpdateRarity",
            }:
                parsed_result = ("", 1)
            if parsed_result is None:
                raise ValueError(
                    f"recipe {row['Id']!r} has no crafted item"
                )
            result_template_id, result_amount = parsed_result
        keys = set(row.keys()) if hasattr(row, "keys") else set()
        price_rc = int(row["PriceRC"] or 0) if "PriceRC" in keys or not keys else 0
        price_vc = int(row["PriceVC"] or 0) if "PriceVC" in keys or not keys else 0
        price_uc = int(row["PriceUC"] or 0) if "PriceUC" in keys else 0
        return CraftingRecipe(
            str(row["Id"]),
            result_template_id,
            result_amount,
            result_is_loot_table,
            ingredients,
            PurchasePrice(
                rc=max(0, round(price_rc * price_factor)),
                vc=max(0, round(price_vc * price_factor)),
                uc=max(0, round(price_uc * price_factor)),
            ),
            str(row["RecipeItemReference"] or "") if "RecipeItemReference" in keys or not keys else "",
            max(1, int(row["UnlockLevel"] or 1)) if "UnlockLevel" in keys or not keys else 1,
            crafting_recipe_type,
            str(row["ScalePriceRC"] or "NoScaling").casefold()
            in {"toplayerlevel", "toplayerandtierlevel"}
            if "ScalePriceRC" in keys or not keys else False,
            str(row["ScalePriceVC"] or "NoScaling").casefold()
            in {"toplayerlevel", "toplayerandtierlevel"}
            if "ScalePriceVC" in keys or not keys else False,
            ingredient_options,
            str(row["CraftingCategory"] or "") if "CraftingCategory" in keys else "",
            tuple(
                value.strip()
                for value in str(row["IngredientItemCategory"] or "").split(";")
                if value.strip()
            ) if "IngredientItemCategory" in keys else (),
            str(row["IngredientRarity"] or "") if "IngredientRarity" in keys else "",
        )
    finally:
        database.close()


def load_crafting_recipe(
    static_database_path: str | Path,
    recipe_id: str,
    *,
    selected_template_ids: tuple[str, ...] = (),
) -> CraftingRecipe:
    return _load_recipe_cached(
        str(Path(static_database_path)),
        str(recipe_id),
        tuple(sorted(str(value) for value in selected_template_ids)),
    )


def load_enchantment_transfer_factor(
    static_database_path: str | Path, recipe_id: str,
) -> int:
    """Read the authored Glyphs of Power factor for a transfer recipe."""

    recipe_id = str(recipe_id or "").strip()
    database = _open_database(static_database_path)
    try:
        cols = {c[1] for c in database.execute("PRAGMA table_info(_Template_CraftingRecipes)")}
        has_factor = "FactorUC" in cols
        select_clause = "CraftingRecipeType, FactorUC" if has_factor else "CraftingRecipeType, NULL AS FactorUC"
        row = database.execute(
            f"SELECT {select_clause} "
            "FROM _Template_CraftingRecipes WHERE Id=? AND IsLive=1",
            (recipe_id,),
        ).fetchone()
        if row is None and recipe_id[-1:].isdigit():
            row = database.execute(
                f"SELECT {select_clause} "
                "FROM _Template_CraftingRecipes WHERE Id=? AND IsLive=1",
                (recipe_id[:-1],),
            ).fetchone()
        if row is None or str(row["CraftingRecipeType"] or "") not in {
            "EnchantmentTransfer", "SingleEnchantmentTransfer",
        }:
            raise ValueError(
                f"unknown enchantment transfer recipe {recipe_id!r}"
            )
        factor = int(round(float(row["FactorUC"] or 0))) if has_factor else 1
        if factor <= 0:
            raise ValueError(
                f"enchantment transfer recipe {recipe_id!r} has no cost factor"
            )
        return factor
    finally:
        database.close()


def crafting_execution_count(
    recipe: CraftingRecipe, request: CraftingRequest,
) -> int:
    """Return actual result executions for the generated request shape.

    The uint32 before the recipe id is the requested output count for both
    ordinary recipes and OpalCreation. An opal happens to consume three
    different component gems per execution; treating the common value ``3``
    as a component count incorrectly capped every request to one result.
    """

    count = int(request.amount)
    if count <= 0:
        raise ValueError("crafting execution count must be positive")
    if recipe.crafting_recipe_type in {
        "StackSpecialItemCreationNoMulti",
        "InheritEnchantmentsIncreaseRarity",
        "InheritEnchantmentsKeepRarity",
        "UpdateRarity",
        "TempItemRefresh",
    } and count != 1:
        raise ValueError(
            f"recipe type {recipe.crafting_recipe_type!r} only supports one execution"
        )
    if (
        recipe.crafting_recipe_type == "ItemUpgrade"
        and recipe.result_template_id.startswith("REROLL_")
        and count != 1
    ):
        raise ValueError("unique-item rerolls only support one execution")
    return count


@lru_cache(maxsize=256)
def _dynamic_crafting_price_multipliers(
    path: str, level: int,
) -> tuple[float, float]:
    database = _open_database(path)
    try:
        row = database.execute(
            "SELECT RealCurrencyCostMultiplier, "
            "VirtualCurrencyCostMultiplier "
            "FROM _Template_DynamicLevelCosts WHERE Level<=? "
            "ORDER BY Level DESC LIMIT 1",
            (max(1, int(level)),),
        ).fetchone()
        if row is None:
            row = database.execute(
                "SELECT RealCurrencyCostMultiplier, "
                "VirtualCurrencyCostMultiplier "
                "FROM _Template_DynamicLevelCosts ORDER BY Level ASC LIMIT 1"
            ).fetchone()
        if row is None:
            raise ValueError("static database has no dynamic crafting prices")
        return (
            max(0.0, float(row["RealCurrencyCostMultiplier"] or 0.0)),
            max(0.0, float(row["VirtualCurrencyCostMultiplier"] or 0.0)),
        )
    finally:
        database.close()


@lru_cache(maxsize=8)
def _crafting_discount_for_privilege(
    path: str, privilege: str,
) -> float:
    database = _open_database(path)
    try:
        row = database.execute(
            "SELECT CraftingDiscount FROM _Template_Privileges WHERE Id=?",
            (privilege,),
        ).fetchone()
        if row is None:
            return 0.0
        return max(0.0, min(1.0, float(row["CraftingDiscount"] or 0.0)))
    finally:
        database.close()


def crafting_membership_discount(
    static_database_path: str | Path, membership_type: int,
) -> float:
    privilege = {
        PREMIUM_MEMBERSHIP: "Premium",
        DELUXE_MEMBERSHIP: "Deluxe",
    }.get(int(membership_type))
    if privilege is None:
        return 0.0
    return _crafting_discount_for_privilege(
        str(static_database_path), privilege,
    )


def crafting_price_for_payment(
    price: PurchasePrice,
    payment_currency: int,
    executions: int,
    *,
    player_level: int = 1,
    scale_rc_to_player_level: bool = False,
    scale_vc_to_player_level: bool = False,
    static_database_path: str | Path | None = None,
    membership_discount: float = 0.0,
) -> PurchasePrice:
    """Select and price the R225 workbench currency branch.

    Recipe prices marked ``ToPlayerLevel`` or ``ToPlayerAndTierLevel`` use
    the matching dynamic-level multiplier. Active Premium/Deluxe discounts
    then reduce either supported currency branch before client-compatible
    nearest-integer rounding.
    """

    count = int(executions)
    if count <= 0:
        raise ValueError("crafting execution count must be positive")
    level = max(1, int(player_level))
    discount = max(0.0, min(1.0, float(membership_discount)))
    discount_factor = 1.0 - discount
    real_multiplier = virtual_multiplier = 1.0
    if scale_rc_to_player_level or scale_vc_to_player_level:
        if static_database_path is None:
            raise ValueError("scaled crafting prices require the static database")
        real_multiplier, virtual_multiplier = (
            _dynamic_crafting_price_multipliers(
                str(static_database_path), level,
            )
        )
    if int(payment_currency) == 1:
        if int(price.rc) <= 0:
            raise ValueError("recipe cannot be paid with Andermant")
        multiplier = real_multiplier if scale_rc_to_player_level else 1.0
        return PurchasePrice(rc=_client_round_nonnegative(
            int(price.rc) * multiplier * count * discount_factor
        ))
    if int(payment_currency) == 5:
        if int(price.uc) <= 0:
            raise ValueError(
                "recipe cannot be paid with legacy progression currency"
            )
        return PurchasePrice(uc=int(price.uc) * count)
    if int(payment_currency) != 0:
        raise ValueError("unsupported crafting payment currency")
    if int(price.vc) > 0:
        multiplier = virtual_multiplier if scale_vc_to_player_level else 1.0
        return PurchasePrice(vc=_client_round_nonnegative(
            int(price.vc) * multiplier * count * discount_factor
        ))
    if int(price.uc) > 0:
        return PurchasePrice(uc=int(price.uc) * count)
    # Free recipes have no price branch at all.
    if not any(price.as_tuple()):
        return PurchasePrice()
    raise ValueError("recipe cannot be paid with gold")


@lru_cache(maxsize=8)
def _recipe_book_resources_cached(path: str) -> tuple[str, ...]:
    database = _open_database(path)
    try:
        return tuple(
            sorted({
                str(row[0])
                for row in database.execute(
                    "SELECT RecipeItemReference "
                    "FROM _Template_CraftingRecipes "
                    "WHERE IsLive=1 AND RecipeItemReference IS NOT NULL "
                    "AND RecipeItemReference != ''"
                )
            })
        )
    finally:
        database.close()


def load_recipe_book_resources(
    static_database_path: str | Path,
) -> tuple[str, ...]:
    """Return all live recipe unlock resources for the development server."""

    return _recipe_book_resources_cached(str(Path(static_database_path)))


@lru_cache(maxsize=8)
def _recipe_unlock_achievements_cached(
    path: str,
) -> tuple[tuple[str, int], ...]:
    database = _open_database(path)
    try:
        cols = {c[1] for c in database.execute("PRAGMA table_info(_Template_CraftingRecipes)")}
        if "AchievementReference" not in cols:
            return ()
        return tuple(
            (str(row[0]), max(1, int(row[1] or 1)))
            for row in database.execute(
                "SELECT DISTINCT achievement.Id, achievement.Amount "
                "FROM _Template_CraftingRecipes AS recipe "
                "JOIN _Template_Achievements AS achievement "
                "ON achievement.Id=recipe.AchievementReference "
                "WHERE recipe.IsLive=1 "
                "AND recipe.AchievementReference IS NOT NULL "
                "AND recipe.AchievementReference != '' "
                "AND achievement.EnabledLive=1 "
                "ORDER BY achievement.Id"
            )
        )
    finally:
        database.close()


def load_recipe_unlock_achievements(
    static_database_path: str | Path,
) -> tuple[tuple[str, int], ...]:
    """Return achievement progress required by client-side recipe gates."""

    return _recipe_unlock_achievements_cached(
        str(Path(static_database_path))
    )


def _replace_item_id(info: InventoryInfo, old_id: int, new_id: int) -> None:
    for values in (
        info.equipment_slots,
        info.storage_58,
        info.storage_80,
        info.storage_a8,
        info.storage_d0,
    ):
        if old_id in values:
            values[new_id] = values.pop(old_id)
    for values in (info.field_f8, info.field_118, info.field_180):
        for index, value in enumerate(values):
            if int(value) == old_id:
                values[index] = new_id


def _remove_item_references(info: InventoryInfo, item_id: int) -> None:
    info.equipment_slots.pop(item_id, None)
    for storage in (
        info.storage_58,
        info.storage_80,
        info.storage_a8,
        info.storage_d0,
    ):
        storage.pop(item_id, None)
    info.field_f8 = [value for value in info.field_f8 if value != item_id]
    info.field_118 = [value for value in info.field_118 if value != item_id]
    info.field_180 = [value for value in info.field_180 if value != item_id]


class InventoryMutationBuilder:
    """Apply a set of inventory changes and publish one coherent delta."""

    def __init__(self, inventory: InventoryInfo, next_item_id: int) -> None:
        self.inventory = clone_inventory_info(inventory)
        self.next_item_id = int(next_item_id)
        self.changed_items: list[ItemInfo] = []
        self.removed_item_ids: list[int] = []
        self.replacements: dict[int, int] = {}

    def item(self, item_id: int) -> ItemInfo:
        result = next(
            (
                item for item in self.inventory.items
                if int(item.item_id) == int(item_id)
            ),
            None,
        )
        if result is None:
            raise ValueError(f"inventory item {item_id} does not exist")
        return result

    def rekey_item(
        self, item_id: int, *, preserve_seed: bool = False,
    ) -> ItemInfo:
        """Publish an existing item as a new client object under a fresh ID.

        The replacement map lets the client move equipment/storage references
        before discarding the old object. This is needed when mutable item
        fields cannot be refreshed in place by the workbench result handler.
        ``preserve_seed`` keeps its randomized base stats stable when a new ID
        is needed only to invalidate the client's cached item object.
        """

        item = self.item(item_id)
        old_id = int(item.item_id)
        old_seed = int(item.field_18)
        new_id = int(self.next_item_id)
        if new_id <= 0 or new_id > 0xFFFFFFFF:
            raise ValueError("inventory item ID allocator is exhausted")
        self.next_item_id += 1
        item.item_id = new_id
        item.field_18 = old_seed if preserve_seed else new_id & 0xFFFF
        _replace_item_id(self.inventory, old_id, new_id)
        self.removed_item_ids.append(old_id)
        self.replacements[new_id] = old_id
        self.changed_items.append(copy.deepcopy(item))
        return item

    def restore_item(self, item: ItemInfo, *, ingredient_bag: bool = False) -> None:
        """Restore an exact sold item, retaining its identity and upgrades."""
        if any(int(existing.item_id) == int(item.item_id)
               for existing in self.inventory.items):
            raise ValueError("repurchase item is already in inventory")
        restored = copy.deepcopy(item)
        if ingredient_bag:
            self.inventory.field_180.append(restored.item_id)
            if restored.template_id not in self.inventory.field_1a0:
                self.inventory.field_1a0.append(restored.template_id)
        else:
            location = free_inventory_location(self.inventory)
            if location is None:
                raise ValueError("ordinary inventory storage is full")
            storage, slot = location
            getattr(self.inventory, storage)[restored.item_id] = slot
        self.inventory.items.append(restored)
        self.changed_items.append(copy.deepcopy(restored))
        self.next_item_id = max(self.next_item_id, int(restored.item_id) + 1)

    def consume(
        self,
        item_id: int,
        amount: int | None = None,
        *,
        preserve_item_id: bool = False,
    ) -> ItemInfo:
        item = self.item(item_id)
        consume_amount = int(item.amount if amount is None else amount)
        if consume_amount <= 0 or consume_amount > int(item.amount):
            raise ValueError(
                f"cannot consume {consume_amount} from item stack "
                f"{item_id} x{item.amount}"
            )
        old_item = copy.deepcopy(item)
        old_id = int(item.item_id)
        self.removed_item_ids.append(old_id)
        if consume_amount == int(item.amount):
            self.inventory.items.remove(item)
            _remove_item_references(self.inventory, old_id)
            return old_item

        if preserve_item_id:
            # Retail workbench mutations keep partially consumed ingredient
            # stack IDs stable and publish the reduced ItemInfo in place.
            # Replacing every selected stack ID causes the client's predicted
            # workbench allocations to drift into invisible/unequipped state.
            item.amount = int(item.amount) - consume_amount
            self.changed_items.append(copy.deepcopy(item))
            self.removed_item_ids.pop()
            return old_item

        new_id = self.next_item_id
        self.next_item_id += 1
        item.item_id = new_id
        item.amount = int(item.amount) - consume_amount
        item.field_18 = new_id & 0xFFFF
        _replace_item_id(self.inventory, old_id, new_id)
        self.changed_items.append(copy.deepcopy(item))
        self.replacements[new_id] = old_id
        return old_item

    def consume_template(
        self,
        template_id: str,
        amount: int,
        *,
        preferred_item_ids: tuple[int, ...] = (),
        preserve_item_ids: bool = False,
        exclude_item_ids: tuple[int, ...] = (),
    ) -> None:
        remaining = int(amount)
        excluded = {int(item_id) for item_id in exclude_item_ids}
        preferred = {int(item_id) for item_id in preferred_item_ids}
        candidates = sorted(
            (
                item for item in self.inventory.items
                if item.template_id == template_id
                and int(item.item_id) not in excluded
            ),
            key=lambda item: (
                int(item.item_id) not in preferred,
                int(item.item_id),
            ),
        )
        if sum(int(item.amount) for item in candidates) < remaining:
            raise ValueError(
                f"insufficient crafting ingredient {template_id!r}: "
                f"need {amount}"
            )
        for candidate in candidates:
            if not remaining:
                break
            consumed = min(remaining, int(candidate.amount))
            current_id = int(candidate.item_id)
            self.consume(
                current_id,
                consumed,
                preserve_item_id=preserve_item_ids,
            )
            remaining -= consumed

    # ``Game::Inventory`` names the four containers storage, extra storage,
    # bank storage, and extra bank storage.  Every slot-addressed inventory
    # operation selects one of them in that order.
    STORAGE_NAMES = ("storage_58", "storage_80", "storage_a8", "storage_d0")

    def _storage_capacity(self, storage_name: str) -> int:
        capacities = {
            "storage_58": int(self.inventory.storage_size),
            "storage_80": int(self.inventory.extra_storage_size),
            "storage_a8": int(self.inventory.bank_storage_size),
            "storage_d0": int(self.inventory.extra_bank_storage_size),
        }
        if storage_name not in capacities:
            raise ValueError(f"unknown inventory storage {storage_name!r}")
        return capacities[storage_name]

    def split_stack(
        self,
        item_id: int,
        remaining_amount: int,
        *,
        storage_name: str,
        storage_slot: int,
    ) -> ItemInfo:
        """Split one stack, leaving ``remaining_amount`` in the source.

        ``Messaging::SplitStack`` carries the amount that stays behind, not
        the amount that moves: ``InventoryProperty::OnSplitStack`` assigns it
        straight onto the source item's amount and only when it is smaller
        than the current one.  The moved stack therefore receives
        ``amount - remaining_amount``.

        The new stack is a copy of the source, so enchantments, item level,
        rarity and sockets survive the split.  The source keeps the retail
        identity transition every other partial-stack mutation uses: it is
        republished under a fresh item id with ``field_158`` mapping new to
        old, because the client rebuilds a changed stack as a new object.
        """

        item = self.item(item_id)
        remaining_amount = int(remaining_amount)
        total = int(item.amount)
        if remaining_amount <= 0 or remaining_amount >= total:
            raise ValueError(
                f"cannot leave {remaining_amount} of stack {item_id} x{total}"
            )
        source_storage_name, source_storage_slot = self._stored_location(item_id)
        if storage_name != source_storage_name:
            raise ValueError(
                f"split destination {storage_name!r} does not match source "
                f"container {source_storage_name!r}"
            )
        capacity = self._storage_capacity(storage_name)
        storage_slot = int(storage_slot)
        if capacity <= 0:
            raise ValueError(
                f"inventory storage {storage_name!r} is unavailable"
            )
        if not 0 <= storage_slot < capacity:
            raise ValueError(
                f"storage slot {storage_slot} is outside {storage_name!r} "
                f"capacity {capacity}"
            )
        target = getattr(self.inventory, storage_name)
        if storage_slot == source_storage_slot or storage_slot in {
            int(slot) for slot in target.values()
        }:
            raise ValueError(
                f"storage slot {storage_slot} in {storage_name!r} is occupied"
            )

        moved_amount = total - remaining_amount
        unit_value = int(item.field_30) // total if total else 0
        source = copy.deepcopy(item)
        # Reduce and re-key the source first so the split-off stack cannot be
        # be handed the id the source is about to release.  ``consume`` leaves
        # the reduced source in ``changed_items`` under its new id.
        self.consume(item_id, moved_amount)
        self.item(self.next_item_id - 1).field_30 = unit_value * remaining_amount
        for published in self.changed_items:
            if int(published.item_id) == self.next_item_id - 1:
                published.field_30 = unit_value * remaining_amount

        new_id = self.next_item_id
        self.next_item_id += 1
        moved = replace(
            source,
            item_id=new_id,
            amount=moved_amount,
            field_18=new_id & 0xFFFF,
            field_30=unit_value * moved_amount,
            enchantments=copy.deepcopy(source.enchantments),
            socketed_templates=list(source.socketed_templates),
            socketed_runes=list(source.socketed_runes),
        )
        self.inventory.items.append(moved)
        target[new_id] = storage_slot
        self.changed_items.append(copy.deepcopy(moved))
        return moved

    def move_item(
        self,
        item_id: int,
        *,
        storage_name: str,
        storage_slot: int,
    ) -> ItemInfo:
        """Relocate one allocated item to an explicit slot.

        This is the drag-and-drop path (``Messaging::MoveItem``).  The client
        has already applied it locally and does not need the item definition
        back, only the authoritative allocation, so no item is published as
        changed.  Empty destinations use operations 0x07 through 0x0a;
        occupied destinations use the generic swap operation 0x0b.
        """

        item = self.item(item_id)
        capacity = self._storage_capacity(storage_name)
        storage_slot = int(storage_slot)
        if capacity <= 0:
            raise ValueError(
                f"inventory storage {storage_name!r} is unavailable"
            )
        if not 0 <= storage_slot < capacity:
            raise ValueError(
                f"storage slot {storage_slot} is outside {storage_name!r} "
                f"capacity {capacity}"
            )
        target = getattr(self.inventory, storage_name)
        occupant = next(
            (
                int(allocated_id)
                for allocated_id, slot in target.items()
                if int(slot) == storage_slot
                and int(allocated_id) != int(item_id)
            ),
            None,
        )
        if occupant is not None:
            raise ValueError(
                f"storage slot {storage_slot} in {storage_name!r} is held by "
                f"item {occupant}"
            )
        self.inventory.equipment_slots.pop(int(item_id), None)
        for name in self.STORAGE_NAMES:
            getattr(self.inventory, name).pop(int(item_id), None)
        target[int(item_id)] = storage_slot
        return item

    def _stored_location(self, item_id: int) -> tuple[str, int]:
        if item_id in self.inventory.equipment_slots:
            raise ValueError(f'inventory item {item_id} is equipped')
        locations = [
            (name, int(getattr(self.inventory, name)[item_id]))
            for name in self.STORAGE_NAMES
            if item_id in getattr(self.inventory, name)
        ]
        if len(locations) != 1:
            raise ValueError(
                f'inventory item {item_id} has {len(locations)} storage '
                'allocations; expected one'
            )
        return locations[0]

    def swap_storage_items(
        self, item_id: int, displaced_item_id: int
    ) -> tuple[ItemInfo, ItemInfo]:
        '''Exchange two items' exact storage-container allocations.'''

        item_id = int(item_id)
        displaced_item_id = int(displaced_item_id)
        if item_id == displaced_item_id:
            raise ValueError('cannot swap an inventory item with itself')
        item = self.item(item_id)
        displaced = self.item(displaced_item_id)
        source_name, source_slot = self._stored_location(item_id)
        target_name, target_slot = self._stored_location(displaced_item_id)
        getattr(self.inventory, source_name).pop(item_id)
        getattr(self.inventory, target_name).pop(displaced_item_id)
        getattr(self.inventory, target_name)[item_id] = target_slot
        getattr(self.inventory, source_name)[displaced_item_id] = source_slot
        return item, displaced

    def add_item(
        self,
        definition: PurchaseItemDefinition,
        amount: int,
        *,
        item_level: int,
    ) -> None:
        mutation: InventoryPurchaseMutation = add_purchased_item(
            self.inventory,
            definition,
            amount,
            next_item_id=self.next_item_id,
            item_level=item_level,
        )
        self.next_item_id = mutation.next_item_id
        self.changed_items.extend(copy.deepcopy(mutation.changed_items))
        self.removed_item_ids.extend(mutation.replaced_item_ids)
        self.replacements.update(mutation.replacements)

    def finish(self) -> InventoryMutation:
        self.inventory.changed_item_ids = []
        self.inventory.field_158 = {}
        self.inventory.field_1e0 = False
        delta = clone_inventory_info(self.inventory, self.changed_items)
        retain_inventory_storage_allocations(
            delta, (item.item_id for item in self.changed_items),
        )
        delta.changed_item_ids = list(dict.fromkeys(self.removed_item_ids))
        delta.field_158 = dict(self.replacements)
        delta.field_1e0 = True
        final = clone_inventory_info(self.inventory, ())
        clear_inventory_storage_allocations(final)
        final.changed_item_ids = []
        final.field_158 = {}
        final.field_1e0 = False
        return InventoryMutation(
            self.inventory,
            delta,
            final,
            self.next_item_id,
            tuple(self.changed_items),
            tuple(dict.fromkeys(self.removed_item_ids)),
            dict(self.replacements),
        )


@lru_cache(maxsize=4096)
def _item_economy_row(path: str, template_id: str) -> dict[str, object]:
    database = _open_database(path)
    try:
        row = database.execute(
            "SELECT Id, ItemCategory, BaseValue, VCSellFactor, "
            "PriceVC, PriceRC, PriceGC, SlotType, RequiredLevel, "
            "BaseEnchantments "
            "FROM _Template_Item WHERE Id=?",
            (template_id,),
        ).fetchone()
        if row is None:
            raise ValueError(f"unknown item template {template_id!r}")
        return dict(row)
    finally:
        database.close()


@lru_cache(maxsize=64)
def _item_sell_economy_tables(path: str) -> dict[str, object]:
    """Load client-authored sale curves and rarity multipliers."""

    database = _open_database(path)
    try:
        dynamic_levels = {
            int(row["Level"]): {
                "vc": float(row["VirtualCurrencyCostMultiplier"] or 0.0),
                "value": float(row["ItemLevelValueProgression"] or 0.0),
            }
            for row in database.execute(
                "SELECT Level, VirtualCurrencyCostMultiplier, "
                "ItemLevelValueProgression FROM _Template_DynamicLevelCosts"
            )
        }
        globals_row = database.execute(
            "SELECT RaritySellFactorUncommon, RaritySellFactorMagic, "
            "RaritySellFactorRare, RaritySellFactorEpic, "
            "RaritySellFactorUnique FROM _Globals LIMIT 1"
        ).fetchone()
        if globals_row is None:
            raise ValueError("static database has no _Globals row")
        rarity_sell_factors = (0.0, *(
            max(0.0, float(globals_row[index] or 0.0))
            for index in range(5)
        ))
        enchantment_tiers = {
            int(row["Tier"]): dict(row)
            for row in database.execute(
                "SELECT * FROM _Template_EnchantmentTiers"
            )
        }
        return {
            "dynamic_levels": dynamic_levels,
            "rarity_sell_factors": rarity_sell_factors,
            "enchantment_tiers": enchantment_tiers,
        }
    finally:
        database.close()


def _client_round_nonnegative(value: float) -> int:
    """Match the client's nonnegative ``value + 0.5`` integer conversion."""

    return max(0, int(float(value) + 0.5))


def _level_economy_value(
    dynamic_levels: dict[int, dict[str, float]], level: int, field: str,
) -> float:
    if not dynamic_levels:
        return 0.0
    clamped_level = min(max(dynamic_levels), max(min(dynamic_levels), int(level)))
    return float(dynamic_levels[clamped_level].get(field, 0.0))


def _rarity_sell_factor(profile: dict[str, object], rarity: int) -> float:
    factors = profile["rarity_sell_factors"]
    index = max(0, int(rarity))
    return float(factors[index]) if index < len(factors) else 0.0


def _enchantment_vc_value(
    profile: dict[str, object],
    row: dict[str, object],
    *,
    rarity: int,
    tier: int,
    roll: float,
) -> int:
    minimum = max(0.0, float(row.get("MinVCValue") or 0.0))
    maximum = max(minimum, float(row.get("MaxVCValue") or minimum))
    if bool(row.get("UseRarityFactor")):
        tier_row = profile["enchantment_tiers"].get(int(tier))
        rarity_names = (
            "Common", "Uncommon", "Magic", "Rare", "Epic", "Unique",
        )
        if tier_row is not None and 0 <= int(rarity) < len(rarity_names):
            rarity_name = rarity_names[int(rarity)]
            minimum_factor = max(
                0.0, float(tier_row.get(f"MinPowerFactor{rarity_name}") or 0.0)
            )
            maximum_factor = max(
                minimum_factor,
                float(tier_row.get(f"MaxPowerFactor{rarity_name}") or 0.0),
            )
            # The client rounds each rarity-scaled endpoint before it
            # interpolates the modifier's current value between them.
            minimum = _client_round_nonnegative(minimum * minimum_factor)
            maximum = _client_round_nonnegative(maximum * maximum_factor)
    fraction = min(1.0, max(0.0, float(roll)))
    return _client_round_nonnegative(minimum + (maximum - minimum) * fraction)


def item_sell_value(
    static_database_path: str | Path, item: ItemInfo, amount: int,
) -> int:
    path = str(Path(static_database_path))
    row = _item_economy_row(path, item.template_id)
    unit_vc_price = max(0, int(row.get("PriceVC") or 0))
    sell_factor = max(0.0, float(row.get("VCSellFactor") or 0.0))
    try:
        profile = _item_sell_economy_tables(path)
    except (sqlite3.OperationalError, ValueError):
        # Older server databases lack these client progression tables.
        if not unit_vc_price:
            unit_vc_price = max(0, int(row.get("BaseValue") or 0))
        return _client_round_nonnegative(unit_vc_price * sell_factor) * int(amount)

    dynamic_levels = profile["dynamic_levels"]
    rarity = max(0, int(item.field_08))
    rarity_factor = _rarity_sell_factor(profile, rarity)
    item_level = max(1, int(item.item_level))
    upgrade_level_delta = max(
        0,
        item_level - int(item.upgrade_base_level)
        if int(getattr(item, "upgrade_base_level", 0)) > 0
        else int(item.field_04),
    )
    max_level = max(dynamic_levels) if dynamic_levels else item_level
    item_level = min(item_level, max_level)
    socketed_gem_value = 0
    for gem_template_id in getattr(item, "socketed_templates", ()):
        try:
            gem_row = _item_economy_row(path, str(gem_template_id))
        except ValueError:
            continue
        socketed_gem_value += max(0, int(gem_row.get("PriceVC") or 0))

    # The retail client scales equipment value by level and rarity, then adds
    # the live VC value of its modifiers before applying VCSellFactor.
    if unit_vc_price > 0 and str(row.get("SlotType") or "") not in {
        "", "AmmoSlot", "ConsumableSlot",
    } and dynamic_levels:
        required_level = max(1, int(row.get("RequiredLevel") or 1))
        base_level_ratio = (
            _level_economy_value(dynamic_levels, item_level, "vc")
            / max(0.000001, _level_economy_value(
                dynamic_levels, required_level, "vc"
            ))
        )
        modifier_value = 0.0
        from dso_server.gameplay.item_random import (
            deterministic_base_enchantment_rolls,
        )

        base_rolls = deterministic_base_enchantment_rolls(
            int(getattr(item, "field_18", 0))
        )
        modifiers: list[tuple[str, int, float, bool, int]] = []
        for base_id in (
            token.strip()
            for token in str(row.get("BaseEnchantments") or "").split(";")
            if token.strip()
        ):
            base_row = _enchantment_economy_row(path, base_id)
            if not base_row:
                continue
            has_range = "|" in str(base_row.get("Modifiers") or "")
            uses_tier_factor = bool(base_row.get("UseRarityFactor"))
            # Identified base modifiers have a concrete seeded tier roll
            # even when their authored stat is fixed. Unidentified items
            # retain the visible template value for those fixed modifiers.
            needs_base_roll = has_range or (
                uses_tier_factor and not item.field_3c
            )
            base_roll = next(base_rolls) if needs_base_roll else 0.0
            modifiers.append((
                base_id, max(0, int(item.field_38)), base_roll, True,
                item_level,
            ))
        # Identification hides random modifier details in the tooltip, but
        # the client still values those stored modifiers when selling.
        modifiers.extend(
            (
                str(enchantment.template_id),
                max(0, int(enchantment.field_08)),
                float(enchantment.value),
                False,
                max(1, int(enchantment.field_0c)),
            )
            for enchantment in item.enchantments
        )
        for template_id, tier, roll, is_base, origin_level in modifiers:
            enchantment_row = _enchantment_economy_row(path, template_id)
            if not enchantment_row:
                continue
            if (
                is_base
                and item.field_3c
                and "|" not in str(enchantment_row.get("Modifiers") or "")
            ):
                # A fixed base modifier has no rolled value range in the
                # client, so Modifier::CalculateModifierVCValue returns its
                # authored minimum VC value directly.
                modifier_vc = max(
                    0, int(enchantment_row.get("MinVCValue") or 0)
                )
            else:
                modifier_vc = _enchantment_vc_value(
                    profile, enchantment_row, rarity=rarity, tier=tier,
                    roll=roll,
                )
                if item.field_3c and not is_base:
                    # The retail tooltip values a hidden random roll at half
                    # of its identified modifier value until the item is
                    # identified.
                    modifier_vc *= 0.5
            reference_level = max(
                1, int(enchantment_row.get("ScaleReferenceLevel") or 1)
            )
            max_origin_level = max(
                1, int(enchantment_row.get("MaxOriginItemLevel") or item_level)
            )
            modifier_level = min(
                max_level, upgrade_level_delta + min(origin_level, max_origin_level)
            )
            modifier_level_ratio = (
                _level_economy_value(dynamic_levels, modifier_level, "vc")
                / max(0.000001, _level_economy_value(
                    dynamic_levels, reference_level, "vc"
                ))
            )
            modifier_value += modifier_vc * modifier_level_ratio

        total = (
            unit_vc_price * base_level_ratio * rarity_factor
            + (rarity_factor + 1.0) * modifier_value
            + socketed_gem_value
        ) * sell_factor
    else:
        # Non-equipment follows the client's item-level value progression path.
        total = (
            unit_vc_price
            + _level_economy_value(dynamic_levels, item_level, "value")
            * rarity_factor
            + socketed_gem_value
        ) * sell_factor

    return _client_round_nonnegative(total) * max(0, int(amount))


def item_salvage_value(
    static_database_path: str | Path, item: ItemInfo,
) -> int:
    """Resolve deterministic glyph yield from authored item progression.

    This client database has no separate salvage table.  Retail derives the
    melt yield from the item's level, rarity and VC base value; keep those
    same authored inputs and never trust a client-provided amount.
    """

    reward = item_melt_reward(static_database_path, item)
    if reward.dust_template_id:
        raise ValueError(
            f"{item.template_id!r} melts into {reward.dust_template_id}, "
            "not Glyphs of Power"
        )
    return reward.glyphs


@lru_cache(maxsize=8192)
def _enchantment_economy_row(path: str, template_id: str) -> dict[str, object]:
    database = _open_database(path)
    try:
        row = database.execute(
            "SELECT Id, MinVCValue, MaxVCValue, UseRarityFactor, "
            "ScaleReferenceLevel, MaxOriginItemLevel, Modifiers "
            "FROM _Template_Enchantment WHERE Id=?",
            (template_id,),
        ).fetchone()
        return {} if row is None else dict(row)
    finally:
        database.close()


@lru_cache(maxsize=64)
def _base_enchantment_tier_rows(path: str) -> dict[int, dict[str, object]]:
    """Load rarity-specific base-stat tier factors used by melt values."""

    database = _open_database(path)
    try:
        has_base_tiers = database.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' "
            "AND name='_Template_EnchantmentBaseTiers'"
        ).fetchone()
        table = (
            "_Template_EnchantmentBaseTiers"
            if has_base_tiers
            else "_Template_EnchantmentTiers"
        )
        return {
            int(row["Tier"]): dict(row)
            for row in database.execute(f'SELECT * FROM "{table}"')
        }
    finally:
        database.close()


def refresh_item_economy_values(
    static_database_path: str | Path,
    item: ItemInfo,
    *,
    force_melt_value: bool = False,
) -> ItemInfo:
    """Populate the client-required VC and melt values on one item."""

    from dso_server.gameplay.item_economy_values import (
        equipment_melt_value,
        is_meltable_equipment,
        item_stack_vc_value,
    )

    path = str(Path(static_database_path))
    try:
        row = _item_economy_row(path, item.template_id)
    except (ValueError, KeyError):
        return item
    item.field_30 = item_stack_vc_value(item, row)
    upgrade_glyphs_spent = max(
        0, int(getattr(item, "upgrade_glyphs_spent", 0))
    )
    if not is_meltable_equipment(row):
        item.field_34 = 0
    elif upgrade_glyphs_spent > 0:
        item.field_34 = upgrade_glyphs_spent
    elif force_melt_value or int(item.field_34) <= 0:
        enchantments = {
            enchantment.template_id: _enchantment_economy_row(
                path, enchantment.template_id
            )
            for enchantment in item.enchantments
        }
        item.field_34 = equipment_melt_value(
            item,
            row,
            enchantments,
            base_tier_factors_by_tier=_base_enchantment_tier_rows(path),
        )
    return item


def refresh_inventory_economy_values(
    static_database_path: str | Path,
    inventory: InventoryInfo,
    *,
    item_ids: tuple[int, ...] | None = None,
    force_melt_value: bool = False,
) -> InventoryInfo:
    selected = None if item_ids is None else {int(value) for value in item_ids}
    for item in inventory.items:
        if selected is not None and int(item.item_id) not in selected:
            continue
        refresh_item_economy_values(
            static_database_path,
            item,
            force_melt_value=force_melt_value,
        )
    return inventory


def item_melt_reward(
    static_database_path: str | Path,
    item: ItemInfo,
) -> ItemMeltReward:
    """Resolve the authoritative melt destination and amount for an item."""

    from dso_server.gameplay.item_economy_values import (
        GEM_MELT_CATEGORIES,
        RUNE_MELT_CATEGORIES,
        equipment_melt_value,
        is_meltable_equipment,
        item_stack_vc_value,
    )

    path = str(Path(static_database_path))
    row = _item_economy_row(path, item.template_id)
    category = str(row.get("ItemCategory") or "")
    if category in GEM_MELT_CATEGORIES:
        amount = int(item.field_30) or item_stack_vc_value(item, row)
        if amount <= 0:
            raise ValueError(f"gem {item.template_id!r} has no dust value")
        return ItemMeltReward(0, "ingredient_gem_dust", amount)
    if category in RUNE_MELT_CATEGORIES:
        amount = int(item.field_30) or item_stack_vc_value(item, row)
        if amount <= 0:
            raise ValueError(f"rune {item.template_id!r} has no dust value")
        return ItemMeltReward(0, "ingredient_rune_dust", amount)
    if not is_meltable_equipment(row):
        raise ValueError(f"item {item.template_id!r} cannot be melted")
    glyphs = int(item.field_34)
    if glyphs <= 0:
        enchantments = {
            enchantment.template_id: _enchantment_economy_row(
                path, enchantment.template_id
            )
            for enchantment in item.enchantments
        }
        glyphs = equipment_melt_value(
            item,
            row,
            enchantments,
            base_tier_factors_by_tier=_base_enchantment_tier_rows(path),
        )
    if glyphs <= 0:
        raise ValueError(f"equipment {item.template_id!r} has no glyph value")
    return ItemMeltReward(glyphs=glyphs)


def credit_fixed_currency(
    state: CurrencyChanged,
    *,
    andermant: int = 0,
    gold: int = 0,
    glyph: int = 0,
    badge: int = 0,
    legacy: int = 0,
    draken: int = 0,
) -> CurrencyChanged:
    values = (andermant, gold, glyph, badge, legacy, draken)
    if any(int(value) < 0 for value in values):
        raise ValueError("currency credit cannot be negative")
    return CurrencyChanged(
        int(state.andermant) + int(andermant),
        int(state.gold) + int(gold),
        (
            int(state.badge_of_honor) + int(badge),
            int(state.legacy_progression) + int(legacy),
            int(state.draken) + int(draken),
        ),
        int(state.glyph_of_power) + int(glyph),
        False,
        state.wallet_base,
    )


def credit_currency_item(
    static_database_path: str | Path,
    state: CurrencyChanged,
    game_currencies: dict[str, int],
    item: ItemInfo,
) -> CurrencyItemCredit | None:
    return credit_currency_template(
        static_database_path,
        state,
        game_currencies,
        item.template_id,
        max(1, int(item.amount)),
    )


def credit_currency_template(
    static_database_path: str | Path,
    state: CurrencyChanged,
    game_currencies: dict[str, int],
    template_id: str,
    amount: int,
    *,
    scale_by_item_value: bool = True,
) -> CurrencyItemCredit | None:
    """Credit a mapped currency reward without materializing an item first."""

    if int(amount) <= 0:
        raise ValueError("currency reward amount must be positive")
    row = _item_economy_row(
        str(Path(static_database_path)), str(template_id)
    )
    category = str(row.get("ItemCategory") or "")
    template_id = str(template_id)
    if (
        category not in {"Currency", "NoAutoUseCurrency", "ItemCurrency"}
        and template_id not in GAME_CURRENCY_BY_WIRE_ID
    ):
        return None
    stack = int(amount)
    unit = 1
    if scale_by_item_value:
        unit = max(
            1,
            int(row.get("PriceRC") or 0),
            int(row.get("PriceVC") or 0),
            int(row.get("PriceGC") or 0),
            int(row.get("BaseValue") or 0),
        )
    amount = stack * unit
    fixed_name = {
        "money_rc": "andermant",
        "money_vc": "gold",
        "money_vc_gold": "gold",
        "money_gc_no_auto_use": "glyph",
        "money_uc_no_auto_use": "legacy",
        "money_hc_no_auto_use": "badge",
        "e_chr_2012_event_currency": "draken",
    }.get(template_id)
    if fixed_name is not None:
        return CurrencyItemCredit(
            credit_fixed_currency(state, **{fixed_name: amount}),
            normalize_game_currency_balances(game_currencies),
            None,
            amount,
            fixed_name,
        )
    if template_id in GAME_CURRENCY_BY_WIRE_ID:
        wallet = normalize_game_currency_balances(game_currencies)
        wallet[template_id] = int(wallet.get(template_id, 0)) + amount
        return CurrencyItemCredit(
            state,
            wallet,
            GameCurrencyChanged(template_id, wallet[template_id]),
            amount,
            GAME_CURRENCY_BY_WIRE_ID[template_id].name,
        )
    return None
