"""Shared item-category groups used by inventory and loot protocols."""

# Categories used by the current client data for equipment that can generate
# an item-received toast. Keep this set aligned with the equipable categories
# authored by the active client revision.
EQUIPMENT_ITEM_CATEGORIES = frozenset((
    'Absorber',
    'AncientTrinket',
    'Armor',
    'Book',
    'DefenseBackitem',
    'DefenseQuiver',
    'EquipmentJewel',
    'JewelTrinket',
    'Jewelry',
    'LootGenItem',
    'MercenaryDefenseBackitem',
    'MercenaryJewelry',
    'OffenseBackitem',
    'OffenseQuiver',
    'OffenseShield',
    'Orb',
    'RuneTrinket',
    'Shield',
    'SkinConsumable',
    'SmallWeapon',
    'Weapon',
    'WeaponModifier',
    'Wrench',
))

_EQUIPMENT_ITEM_CATEGORY_KEYS = frozenset(
    category.casefold() for category in EQUIPMENT_ITEM_CATEGORIES
)


def is_equipment_item_category(item_category: object) -> bool:
    """Match equipment categories regardless of database casing or padding."""

    category = str(item_category or "").strip().casefold()
    return category in _EQUIPMENT_ITEM_CATEGORY_KEYS
