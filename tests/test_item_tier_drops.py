import random
import unittest
from pathlib import Path
from dso_server.protocol.world_loot_protocol import (
    generate_monster_loot,
    prime_world_loot_cache,
    EQUIPMENT_ITEM_CATEGORIES,
)
from dso_server.paths import DEFAULT_STATIC_DB_PATH


class TestItemTierDrops(unittest.TestCase):
    def test_item_tier_on_normal_difficulty(self):
        loot = generate_monster_loot(
            DEFAULT_STATIC_DB_PATH,
            "a0301_normal_g_gen_skeleton_warrior",
            class_name="Dragonknight",
            player_level=55,
            monster_level=55,
            position=(0.0, 0.0, 0.0),
            next_item_id=100,
            force_drops=True,
            map_difficulty=0,
            rng=random.Random(42),
        )
        eq_drops = [d for d in loot.drops if d.item_category in EQUIPMENT_ITEM_CATEGORIES]
        self.assertGreater(len(eq_drops), 0)
        for drop in eq_drops:
            self.assertEqual(drop.item.field_38, 0)
            for ench in drop.item.enchantments:
                self.assertEqual(ench.field_08, 0)

    def test_item_tier_on_infernal_3(self):
        # Infernal 3 = map_difficulty 6
        loot = generate_monster_loot(
            DEFAULT_STATIC_DB_PATH,
            "a0301_normal_g_gen_skeleton_warrior",
            class_name="Spellweaver",
            player_level=55,
            monster_level=55,
            position=(0.0, 0.0, 0.0),
            next_item_id=100,
            force_drops=True,
            map_difficulty=6,
            rng=random.Random(42),
        )
        eq_drops = [d for d in loot.drops if d.item_category in EQUIPMENT_ITEM_CATEGORIES]
        self.assertGreater(len(eq_drops), 0)
        for drop in eq_drops:
            # Difficulty 6 authored tiers: DropChanceTier5=0.20, DropChanceTier6=0.795, DropChanceTier7=0.005
            self.assertIn(drop.item.field_38, {5, 6, 7})
            # Ensure enchantment tier matches item tier
            for ench in drop.item.enchantments:
                self.assertEqual(ench.field_08, drop.item.field_38)

    def test_item_tier_on_painful(self):
        # Painful = map_difficulty 1
        loot = generate_monster_loot(
            DEFAULT_STATIC_DB_PATH,
            "a0301_normal_g_gen_skeleton_warrior",
            class_name="Ranger",
            player_level=55,
            monster_level=55,
            position=(0.0, 0.0, 0.0),
            next_item_id=100,
            force_drops=True,
            map_difficulty=1,
            rng=random.Random(123),
        )
        eq_drops = [d for d in loot.drops if d.item_category in EQUIPMENT_ITEM_CATEGORIES]
        self.assertGreater(len(eq_drops), 0)
        for drop in eq_drops:
            self.assertIn(drop.item.field_38, {1, 2})
            for ench in drop.item.enchantments:
                self.assertEqual(ench.field_08, drop.item.field_38)


if __name__ == '__main__':
    unittest.main()
