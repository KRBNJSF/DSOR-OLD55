import pytest

from dso_server.paths import DEFAULT_STATIC_DB_PATH
from dso_server.protocol.inventory_codec import (
    BitReader, BitWriter, ItemEnchantmentInfo, ItemInfo,
    decode_item_info, encode_item_info,
)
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


def test_herald_weapon_max_game_quality_preserves_rare_origin_on_wire():
    high = ItemEnchantmentInfo(
        value=1.0, kind=5, field_08=10, field_0c=55,
        template_id="2h_weapon_damage_improved_high",
    )
    item = ItemInfo(
        item_id=1, field_08=5, field_38=10, item_level=60, upgrade_base_level=55,
        field_18=14469,
        template_id="warrior_unique_2h_mace_pw_herald_set", enchantments=[high] * 4,
    )
    editor = ItemEditor(DEFAULT_STATIC_DB_PATH, item, "warrior")
    preview = editor.document()
    base = preview["base"]["stats"][0]
    assert base["value"] == pytest.approx(1121.635, abs=0.001)
    assert base["damage_bounds"] == pytest.approx((1121.635, 1421.156), abs=0.001)
    assert round(base["quality"] * 100) == 99
    lines = preview["enchantments"]
    assert lines[0]["lines"][0]["value"] == pytest.approx(0.690594)
    assert round(lines[0]["lines"][0]["quality"] * 100) == 72
    assert not any(choice["template_id"].startswith("1h_weapon_")
                   for choice in preview["options"]["enchantments"])

    edits = [line["best_quality_roll"] for line in lines]
    assert edits[0] == {
        "template_id": "2h_weapon_damage_improved_golden_rare",
        "value": 1.0, "tier": 10, "kind": 3, "origin_item_level": 55,
    }
    with pytest.raises(ValueError, match="origin rarity and level"):
        editor.apply({"enchantments": [{**edits[0], "kind": 5}]})
    updated = editor.finish(editor.apply({"enchantments": edits}))

    writer = BitWriter()
    encode_item_info(writer, updated)
    decoded = decode_item_info(BitReader(bytes(writer.data), writer.position))
    assert decoded.field_08 == 5
    assert decoded.item_level == 60
    assert decoded.enchantments == updated.enchantments
    effect = editor.enchantment_lines(decoded.enchantments[0])[0]
    assert effect["relative"]
    assert effect["tooltip_tint"] == "unique"
    assert effect["value"] == pytest.approx(0.920792)
    assert round(effect["quality"] * 100) == 100


def test_cms_100_percent_means_the_full_native_game_quality_range():
    high = ItemEnchantmentInfo(
        value=1.0, kind=5, field_08=10, field_0c=55,
        template_id="2h_weapon_damage_improved_high",
    )
    item = ItemInfo(
        item_id=1, field_08=5, field_38=10, item_level=60,
        template_id="warrior_unique_2h_mace_pw_herald_set",
        enchantments=[high] * 4,
    )
    editor = ItemEditor(DEFAULT_STATIC_DB_PATH, item, "warrior")
    initial = editor.document()
    assert round(initial["enchantments"][0]["game_quality"] * 100) == 72

    draft = [{
        "template_id": high.template_id,
        "value": high.value,
        "game_quality": 1.0,
        "tier": high.field_08,
        "kind": high.kind,
        "origin_item_level": high.field_0c,
    }] * 4
    updated = editor.apply({"enchantments": draft})
    assert [entry.template_id for entry in updated.enchantments] == [
        "2h_weapon_damage_improved_golden_rare",
    ] * 4
    assert [(entry.kind, entry.field_0c, entry.value) for entry in updated.enchantments] == [
        (3, 55, 1.0),
    ] * 4

    result = editor.document(updated)
    effect = result["enchantments"][0]["lines"][0]
    assert result["enchantments"][0]["game_quality"] == pytest.approx(1.0)
    assert effect["value"] == pytest.approx(0.920792)
    assert effect["quality"] == pytest.approx(1.0)


def test_r225_concrete_enchantment_tier_stays_in_client_table():
    assert ItemEnchantmentInfo(field_08=16).field_08 == 10
