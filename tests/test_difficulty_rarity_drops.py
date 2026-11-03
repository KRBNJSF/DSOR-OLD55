from collections import Counter
import random
import unittest

from dso_server.paths import DEFAULT_STATIC_DB_PATH
from dso_server.gameplay.monster_loot_settings import difficulty_loot_settings
from dso_server.protocol.world_loot_protocol import (
    generate_monster_loot,
    EQUIPMENT_RARITIES,
    EQUIPMENT_ITEM_CATEGORIES,
)


class TestDifficultyRarityDrops(unittest.TestCase):
    def test_infernal_3_drops_multiple_rarities(self):
        """Verify that Cehennem III drops green, blue, purple, and orange items instead of only legendary."""
        settings = difficulty_loot_settings(6)
        raw_weights = settings.get("rarity_weights")
        rarity_weights = (
            tuple(float(raw_weights[k]) for k in ("common", "uncommon", "magic", "rare", "epic"))
            if isinstance(raw_weights, dict)
            else None
        )

        rarities_seen = set()
        for i in range(200):
            loot = generate_monster_loot(
                DEFAULT_STATIC_DB_PATH,
                "a0301_normal_g_gen_skeleton_warrior",
                class_name="Dragonknight",
                player_level=55,
                monster_level=55,
                position=(0.0, 0.0, 0.0),
                next_item_id=100 + i * 10,
                force_drops=False,
                map_difficulty=6,
                rng=random.Random(5000 + i),
                rarity_weights=rarity_weights,
            )
            for drop in loot.drops:
                if drop.item_category in EQUIPMENT_ITEM_CATEGORIES:
                    rarity_name = EQUIPMENT_RARITIES[drop.item.field_08]
                    rarities_seen.add(rarity_name)

        # In Cehennem III, Uncommon, Magic, Rare, and Epic should all be able to drop
        self.assertIn("Uncommon", rarities_seen)
        self.assertIn("Magic", rarities_seen)
        self.assertIn("Rare", rarities_seen)
        self.assertIn("Epic", rarities_seen)
        # Common should not drop in Cehennem III
        self.assertNotIn("Common", rarities_seen)

    def test_custom_rarity_weights_override(self):
        """Verify that passing custom rarity weights overrides defaults."""
        custom_weights = (0.0, 0.0, 100.0, 0.0, 0.0)  # 100% Magic
        loot = generate_monster_loot(
            DEFAULT_STATIC_DB_PATH,
            "a0301_normal_g_gen_skeleton_warrior",
            class_name="Spellweaver",
            player_level=55,
            monster_level=55,
            position=(0.0, 0.0, 0.0),
            next_item_id=100,
            force_drops=False,
            map_difficulty=6,
            rng=random.Random(42),
            rarity_weights=custom_weights,
        )
        eq_drops = [d for d in loot.drops if d.item_category in EQUIPMENT_ITEM_CATEGORIES]
        for drop in eq_drops:
            self.assertEqual(drop.item.field_08, 2)  # Magic


if __name__ == "__main__":
    unittest.main()
