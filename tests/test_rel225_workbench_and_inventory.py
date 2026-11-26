from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from dso_server.protocol.inventory_economy_protocol import (
    load_crafting_recipe,
    load_enchantment_transfer_factor,
    load_recipe_unlock_achievements,
    resolve_crafting_ingredients,
)
from dso_server.runtime.transport import Session
from dso_server.services.character_server import CharacterServer
from dso_server.services.inventory_interactions import InventoryInteractionService
from dso_server.services.inventory_map import InventoryMapService


STATIC_DB_PATH = Path("data/db/static.db4")


@pytest.mark.skipif(not STATIC_DB_PATH.is_file(), reason="Legacy static database required")
def test_r225_crafting_recipes_load_without_schema_crash():
    # Regular gem 3-to-1 craft
    recipe = load_crafting_recipe(STATIC_DB_PATH, "gem_amethyst_a_to_b")
    assert recipe.resource_id == "gem_amethyst_a_to_b"
    assert recipe.result_template_id == "gem_amethyst_b"
    assert recipe.price.rc == 2
    assert recipe.price.vc == 192
    assert recipe.price.uc == 0

    # Core crafting / enchantment transfer factor
    factor = load_enchantment_transfer_factor(STATIC_DB_PATH, "all_unique_amulet_dragonsilver_set_base")
    assert factor == 1

    # Unlock achievements without AchievementReference column
    achievements = load_recipe_unlock_achievements(STATIC_DB_PATH)
    assert isinstance(achievements, tuple)


@pytest.mark.skipif(not STATIC_DB_PATH.is_file(), reason="Legacy static database required")
def test_r225_recipe_alternatives_resolve_to_the_selected_item_templates():
    recipe = load_crafting_recipe(
        STATIC_DB_PATH,
        "all_unique_amulet_nefertari_upgrade",
        selected_template_ids=(
            "unique_item_upgrade_mage",
            "unique_all_amulet_nefertari",
        ),
    )

    assert resolve_crafting_ingredients(
        recipe,
        ("unique_item_upgrade_mage", "unique_all_amulet_nefertari"),
    ) == (
        ("unique_all_amulet_nefertari", 1),
        ("unique_item_upgrade_mage", 1),
    )
    with pytest.raises(ValueError, match="do not match recipe"):
        resolve_crafting_ingredients(
            recipe,
            ("unique_item_upgrade_dwarf", "all_unique_amulet_nefertari"),
        )


def test_inventory_actor_id_resolves_session_actor():
    s = Session(("127.0.0.1", 52123), Mock())
    s.gameplay_remote_actor_id = 0x203C2

    assert InventoryInteractionService._inventory_actor_id(s) == 0x203C2
    assert InventoryMapService._inventory_actor_id(s) == 0x203C2

    s.gameplay_remote_actor_id = None
    s.gameplay_character = SimpleNamespace(character_id=200_000_002)
    expected_fallback = 0x103C2  # Character 200_000_002 maps to 0x103c2 via _remote_actor_id
    assert InventoryInteractionService._inventory_actor_id(s) == expected_fallback
    assert InventoryMapService._inventory_actor_id(s) == expected_fallback


@pytest.mark.skipif(not STATIC_DB_PATH.is_file(), reason="Legacy static database required")
@pytest.mark.parametrize("class_name", ["Dragonknight", "Spellweaver", "Ranger", "SteamMechanic"])
def test_r225_monster_loot_generation_for_all_classes(class_name):
    from dso_server.protocol.world_loot_protocol import generate_monster_loot

    loot = generate_monster_loot(
        STATIC_DB_PATH,
        "a0301_normal_g_gen_skeleton_warrior",
        class_name=class_name,
        player_level=14,
        monster_level=14,
        position=(10.0, 0.0, 10.0),
        next_item_id=1,
        force_drops=True,
    )
    EQUIPMENT_CATEGORIES = {
        "Armor", "WeaponModifier", "Weapon", "SmallWeapon",
        "Wrench", "Absorber", "Shield", "Book", "Orb",
        "OffenseQuiver", "DefenseQuiver", "Jewelry",
    }
    assert len(loot.drops) >= 5
    equipment_drops = [d for d in loot.drops if d.item_category in EQUIPMENT_CATEGORIES]
    assert len(equipment_drops) >= 5
    # Verify rolled common/magic/rare/epic equipment item levels match monster level
    for eq in equipment_drops:
        if eq.item.field_08 < 5:  # Rolled rarities (Common..Epic)
            assert eq.item.item_level == 14


@pytest.mark.skipif(not STATIC_DB_PATH.is_file(), reason="Legacy static database required")
def test_r225_monster_encounter_loads_without_scaling_shield_crash():
    from dso_server.gameplay.local_monster_state import load_local_monster_encounter

    encounter = load_local_monster_encounter(STATIC_DB_PATH, "a0008_crypt_dun")
    assert encounter is not None
    assert len(encounter.actor_ids) > 0
    assert encounter.fixed_monster_count + encounter.spawn_area_monster_count > 0


def test_r225_new_monster_wire_layout():
    from dso_server.protocol.gameplay_protocol import (
        NewMonster, ActorPlacement, MonsterStat, NewMonsterServerCommand,
        MonsterSpawnBatch, encode_monster_spawn_batch, decode_monster_spawn_batch,
    )
    m = NewMonster(
        template_id='skeleton_warrior',
        stats=(MonsterStat(0, 100.0),),
        field_88=5000,
        field_90=5000,
        field_98=0,
        field_9c=14,
        field_a0=0.0,
        position=(10.0, 20.0, 30.0),
        category=0,
        field_c4=0,
        placement=ActorPlacement(0x10001, 0x103c1, 2, False, False),
        field_d8=0,
        field_dc=True,
        field_e0=0xFFFFFFFF,
        field_e4=False,
        rank='normal',
        field_f0='',
        actor_id=0x103c1,
    )
    payload, bits = encode_monster_spawn_batch(MonsterSpawnBatch((NewMonsterServerCommand(m),)))
    decoded = decode_monster_spawn_batch(payload, bits)
    assert decoded.commands[0].value.actor_id == 0x103c1
    assert decoded.commands[0].value.template_id == 'skeleton_warrior'


def test_r225_new_monster_rank_override_round_trip():
    from dso_server.protocol.gameplay_protocol import (
        NewMonster, ActorPlacement, MonsterStat, NewMonsterServerCommand,
        MonsterSpawnBatch, encode_monster_spawn_batch, decode_monster_spawn_batch,
    )
    m = NewMonster(
        template_id='a0504_g_gen_skeleton_archer',
        stats=(MonsterStat(0, 100.0),),
        field_88=5000,
        field_90=5000,
        field_98=0,
        field_9c=14,
        field_a0=0.0,
        position=(10.0, 20.0, 30.0),
        category=0,
        field_c4=0,
        placement=ActorPlacement(0x10001, 0x103c1, 2, False, False),
        field_d8=0,
        field_dc=True,
        field_e0=0xFFFFFFFF,
        field_e4=True,
        rank='leader',
        field_f0='',
        actor_id=0x103c1,
        rank_id='leader_scalingDungeon',
    )
    payload, bits = encode_monster_spawn_batch(MonsterSpawnBatch((NewMonsterServerCommand(m),)))
    decoded = decode_monster_spawn_batch(payload, bits).commands[0].value
    assert decoded.field_e4 is True
    assert decoded.rank_id == 'leader_scalingDungeon'
