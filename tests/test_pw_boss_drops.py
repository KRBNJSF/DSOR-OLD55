import math
import random
import unittest
from pathlib import Path
import tempfile

from dso_server.paths import DEFAULT_STATIC_DB_PATH
from dso_server.gameplay.monster_loot_settings import (
    configured_boss_drops,
    region_equipment,
    map_region,
    cms_region_catalog,
    save_monster_loot_config,
    read_monster_loot_config,
)
from dso_server.protocol.world_loot_protocol import (
    generate_monster_loot,
    prime_world_loot_cache,
)


class TestParallelWorldBossDrops(unittest.TestCase):
    def test_configured_boss_drops_for_grimmag(self):
        drops = configured_boss_drops(
            DEFAULT_STATIC_DB_PATH,
            "pw003_01_grimmag_01_boss",
            class_name="Spellweaver",
            item_level=55,
        )
        drop_templates = {d[0] for d in drops}
        expected_mage_items = {
            "all_unique_ring_pw_fire",
            "mage_unique_boots_pw_grimmag_set",
            "mage_unique_boots_pw_ammon_set",
            "mage_unique_torso_pw",
            "mage_unique_weaponmod_pw_grimmag_set",
            "mage_unique_amulet_pw_alliance_set",
        }
        self.assertTrue(expected_mage_items.issubset(drop_templates), f"Missing: {expected_mage_items - drop_templates}")

    def test_configured_boss_drops_for_heredur_dragonknight(self):
        drops = configured_boss_drops(
            DEFAULT_STATIC_DB_PATH,
            "pw009_01_heredur_01_boss",
            class_name="Dragonknight",
            item_level=55,
        )
        drop_templates = {d[0] for d in drops}
        expected_items = {
            "all_unique_ring_pw_order",
            "warrior_unique_lh_shield_pw_heredur_set",
            "warrior_unique_helmet_pw_heredur_set",
            "warrior_unique_helmet_pw_ammon_set",
        }
        self.assertTrue(expected_items.issubset(drop_templates), f"Missing: {expected_items - drop_templates}")

    def test_configured_boss_drops_for_herald_ranger(self):
        drops = configured_boss_drops(
            DEFAULT_STATIC_DB_PATH,
            "pw018_01_herold_01_boss",
            class_name="Ranger",
            item_level=55,
        )
        drop_templates = {d[0] for d in drops}
        expected_items = {
            "all_unique_ring_pw_fire",
            "ranger_unique_2h_bow_pw_herald_set",
            "ranger_unique_gloves_pw_herald_set",
            "ranger_unique_amulet_pw_alliance_set",
        }
        self.assertTrue(expected_items.issubset(drop_templates), f"Missing: {expected_items - drop_templates}")

    def test_configured_boss_drops_for_khalys_and_mortis(self):
        khalys_drops = configured_boss_drops(
            DEFAULT_STATIC_DB_PATH,
            "pw015_01_khalys_boss",
            class_name="Spellweaver",
            item_level=55,
        )
        khalys_templates = {d[0] for d in khalys_drops}
        self.assertIn("all_unique_ring_pw_chaos", khalys_templates)
        self.assertIn("mage_unique_helmet_pw_khalys_set", khalys_templates)

        mortis_drops = configured_boss_drops(
            DEFAULT_STATIC_DB_PATH,
            "pw102_01_mortis_01_boss",
            class_name="Dragonknight",
            item_level=55,
        )
        mortis_templates = {d[0] for d in mortis_drops}
        self.assertIn("all_unique_ring_pw_death", mortis_templates)
        self.assertIn("warrior_unique_helmet_pw_mortis_set", mortis_templates)

    def test_all_pw_boss_maps_have_possible_rewards_configured(self):
        pw_boss_maps = [
            ("pw003_01_grimmag_01_boss", "Spellweaver"),
            ("pw006_01_arachna_01_boss", "Ranger"),
            ("pw009_01_heredur_01_boss", "Dragonknight"),
            ("pw012_01_bearach_01_boss", "Steammechanicus"),
            ("pw015_01_khalys_boss", "Spellweaver"),
            ("pw018_01_herold_01_boss", "Ranger"),
            ("pw021_01_sigrismarr_01_boss", "Dragonknight"),
            ("pw024_01_medusa_01_boss", "Steammechanicus"),
            ("pw102_01_mortis_01_boss", "Dragonknight"),
        ]
        for map_id, char_class in pw_boss_maps:
            drops = configured_boss_drops(
                DEFAULT_STATIC_DB_PATH,
                map_id,
                class_name=char_class,
                item_level=55,
            )
            self.assertGreater(
                len(drops), 0, f"Map {map_id} returned no drops for {char_class}"
            )

    def test_all_pw_boss_arena_main_actors_generate_loot(self):
        # Exercise the exact access-map/physical-map pair used by live arena
        # kills. This catches map-specific filters that can silently return an
        # empty generation even though the authored boss and reward pool are
        # both valid (as happened for the shared boss_herald template).
        boss_cases = (
            (
                "pw003_10_grimmag_01_boss", "pw003_grimmag_01_boss",
                "boss_grimmag", "Spellweaver",
            ),
            (
                "pw006_10_arachna_01_boss", "pw006_arachna_01_boss",
                "boss_arachna", "Ranger",
            ),
            (
                "pw009_10_heredur_01_boss", "pw009_heredur_01_boss",
                "boss_heredur", "Dragonknight",
            ),
            (
                "pw012_10_bearach_01_boss", "pw012_bearach_01_boss",
                "boss_bearach", "Steammechanicus",
            ),
            (
                "pw015_10_khalys_boss", "pw015_khalys_boss_01",
                "boss_khalys", "Spellweaver",
            ),
            (
                "pw018_10_herold_01_boss", "pw018_herold_01_boss",
                "boss_herald", "Ranger",
            ),
            (
                "pw021_10_sigrismarr_01_boss", "pw021_sigrismarr_01_boss",
                "boss_sigrismarr", "Dragonknight",
            ),
            (
                "pw024_10_medusa_01_boss", "pw024_medusa_01_boss",
                "boss_medusa", "Steammechanicus",
            ),
            (
                "pw102_10_mortis_01_boss", "pw102_mortis_01_boss",
                "boss_mortis_phase2", "Dragonknight",
            ),
        )
        loot_config = read_monster_loot_config()
        prime_world_loot_cache(DEFAULT_STATIC_DB_PATH)

        for access_id, map_id, boss_template, char_class in boss_cases:
            with self.subTest(map_id=map_id, boss_template=boss_template):
                boss_drops = configured_boss_drops(
                    DEFAULT_STATIC_DB_PATH,
                    map_id,
                    class_name=char_class,
                    item_level=55,
                )
                self.assertTrue(boss_drops, f"{map_id} has no configured boss pool")

                loot = generate_monster_loot(
                    DEFAULT_STATIC_DB_PATH,
                    boss_template,
                    class_name=char_class,
                    player_level=55,
                    monster_level=55,
                    position=(0.0, 0.0, 0.0),
                    next_item_id=1,
                    rng=random.Random(42),
                    map_difficulty=6,
                    map_access_id=access_id,
                    map_id=map_id,
                    additional_boss_loot=boss_drops,
                    boss_drop_settings=loot_config["boss_drops"],
                    rank_guaranteed_drops=loot_config["rank_guaranteed_drops"],
                )

                dropped_templates = {drop.item.template_id for drop in loot.drops}
                expected_uniques = {template for template, _chance in boss_drops}
                self.assertTrue(
                    loot.drops,
                    f"{boss_template} on {map_id} generated no loot",
                )
                self.assertEqual(
                    len(dropped_templates.intersection(expected_uniques)),
                    1,
                    f"{boss_template} on {map_id} did not drop exactly "
                    "one configured unique",
                )

    def test_boss_kill_guarantees_at_least_one_unique_drop(self):
        boss_drops = configured_boss_drops(
            DEFAULT_STATIC_DB_PATH,
            "pw009_01_heredur_01_boss",
            class_name="Dragonknight",
            item_level=55,
        )
        self.assertGreater(len(boss_drops), 0)
        boss_item_pool = {d[0] for d in boss_drops}

        loot = generate_monster_loot(
            DEFAULT_STATIC_DB_PATH,
            "boss_heredur",
            class_name="Dragonknight",
            player_level=55,
            monster_level=55,
            position=(0.0, 0.0, 0.0),
            next_item_id=1,
            force_drops=False,
            map_difficulty=6,
            additional_boss_loot=boss_drops,
            boss_drop_settings={"guaranteed_unique": True, "max_uniques_per_kill": 1},
        )
        dropped_templates = {d.item.template_id for d in loot.drops}
        dropped_boss_items = dropped_templates.intersection(boss_item_pool)
        self.assertEqual(len(dropped_boss_items), 1, f"Expected exactly 1 unique item drop, got {dropped_boss_items}")

    def test_default_chance_is_total_pool_chance_when_guarantee_is_off(self):
        with tempfile.TemporaryDirectory() as folder:
            config_path = Path(folder) / "monster_loot.json"
            config = read_monster_loot_config()
            config["region_drops"] = {}
            config["boss_drops"] = {
                "guaranteed_unique": False,
                "max_uniques_per_kill": 3,
                "default_chance_percent": 15.0,
            }
            save_monster_loot_config(config, config_path)

            drops = configured_boss_drops(
                DEFAULT_STATIC_DB_PATH,
                "pw009_01_heredur_01_boss",
                config_path=config_path,
                class_name="Dragonknight",
                item_level=55,
            )

        self.assertGreater(len(drops), 1)
        pool_chance = 1.0 - math.prod(1.0 - chance for _item, chance in drops)
        self.assertAlmostEqual(pool_chance, 0.15)

    def test_disabled_guarantee_does_not_add_a_fallback_unique(self):
        boss_items = {
            "all_unique_ring_pw_order",
            "warrior_unique_lh_shield_pw_heredur_set",
            "warrior_unique_helmet_pw_heredur_set",
        }
        loot = generate_monster_loot(
            DEFAULT_STATIC_DB_PATH,
            "boss_heredur",
            class_name="Dragonknight",
            player_level=55,
            monster_level=55,
            position=(0.0, 0.0, 0.0),
            next_item_id=1,
            rng=random.Random(42),
            additional_boss_loot=tuple((item, 0.0) for item in boss_items),
            boss_drop_settings={
                "guaranteed_unique": False,
                "max_uniques_per_kill": 3,
                "default_chance_percent": 15.0,
            },
        )
        dropped_templates = {drop.item.template_id for drop in loot.drops}
        self.assertFalse(dropped_templates.intersection(boss_items))

    def test_boss_does_not_drop_all_items_simultaneously(self):
        # Even if all items have 100% chance (1.0), max_uniques_per_kill prevents dropping all items at once!
        all_100_percent_loot = (
            ("all_unique_ring_pw_order", 1.0),
            ("warrior_unique_lh_shield_pw_heredur_set", 1.0),
            ("warrior_unique_helmet_pw_heredur_set", 1.0),
            ("warrior_unique_helmet_pw_ammon_set", 1.0),
        )
        loot = generate_monster_loot(
            DEFAULT_STATIC_DB_PATH,
            "boss_heredur",
            class_name="Dragonknight",
            player_level=55,
            monster_level=55,
            position=(0.0, 0.0, 0.0),
            next_item_id=1,
            force_drops=False,
            map_difficulty=6,
            additional_boss_loot=all_100_percent_loot,
            boss_drop_settings={"guaranteed_unique": True, "max_uniques_per_kill": 1},
        )
        dropped_templates = {d.item.template_id for d in loot.drops}
        boss_templates = {item[0] for item in all_100_percent_loot}
        dropped_uniques = dropped_templates.intersection(boss_templates)
        # Should be capped at 1!
        self.assertEqual(len(dropped_uniques), 1, f"Expected 1 unique item, got {dropped_uniques}")

    def test_cms_catalog_display_names_and_pw_ordering(self):
        catalog = cms_region_catalog(DEFAULT_STATIC_DB_PATH)
        self.assertGreater(len(catalog), 0)
        # First entry should be a Parallel World boss
        first_entry = catalog[0]
        self.assertTrue(
            "Ara Dünya" in first_entry["display_name"] or "Parallel" in first_entry["region"],
            f"Expected PW boss at the top of CMS catalog, got {first_entry}"
        )

    def test_boss_kill_drops_uniques_with_correct_tier_on_infernal_3(self):
        prime_world_loot_cache(DEFAULT_STATIC_DB_PATH)
        boss_template = "a0604_normal_g_Herold"
        boss_drops = configured_boss_drops(
            DEFAULT_STATIC_DB_PATH,
            "pw018_01_herold_01_boss",
            class_name="Ranger",
            item_level=55,
        )
        self.assertGreater(len(boss_drops), 0)

        loot = generate_monster_loot(
            DEFAULT_STATIC_DB_PATH,
            boss_template,
            class_name="Ranger",
            player_level=55,
            monster_level=55,
            position=(0.0, 0.0, 0.0),
            next_item_id=1,
            force_drops=True,
            map_difficulty=6,
            additional_boss_loot=boss_drops,
        )
        dropped_templates = {d.item.template_id for d in loot.drops}
        self.assertIn("ranger_unique_2h_bow_pw_herald_set", dropped_templates)

        bow_drop = next(d for d in loot.drops if d.item.template_id == "ranger_unique_2h_bow_pw_herald_set")
        self.assertIn(bow_drop.item.field_38, {5, 6, 7})
        for ench in bow_drop.item.enchantments:
            self.assertEqual(ench.field_08, bow_drop.item.field_38)


if __name__ == "__main__":
    unittest.main()
