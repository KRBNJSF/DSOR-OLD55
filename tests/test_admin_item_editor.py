from dso_server.paths import DEFAULT_STATIC_DB_PATH
from dso_server.protocol.inventory_codec import ItemEnchantmentInfo, ItemInfo
from dso_server.services.admin_item_editor import ItemEditor


def test_item_editor_reads_and_writes_inventory_enchantment_fields():
    item = ItemInfo(
        item_id=1,
        field_08=5,
        field_34=10,
        field_38=1,
        item_level=55,
        template_id="unique_warrior_helmet_01",
        enchantments=[ItemEnchantmentInfo(
            value=0.7,
            kind=5,
            field_08=1,
            field_0c=55,
            template_id="helmet_damage_relative_high",
        )],
    )
    editor = ItemEditor(DEFAULT_STATIC_DB_PATH, item, "warrior")

    document = editor.document()
    assert document["editable"]
    assert document["item"]["rarity"] == 5
    assert document["item"]["base_enchantment_tier"] == 1
    assert document["enchantments"][0]["tier"] == 1
    assert document["enchantments"][0]["origin_item_level"] == 55

    updated = editor.apply({"enchantments": [{
        "template_id": "helmet_damage_relative_high",
        "value": 0.95,
        "tier": 1,
        "kind": 5,
        "origin_item_level": 55,
    }]})
    finished = editor.finish(updated)

    assert finished.enchantments == [ItemEnchantmentInfo(
        value=0.95,
        kind=5,
        field_08=1,
        field_0c=55,
        template_id="helmet_damage_relative_high",
    )]
    assert finished.field_34 > 0
