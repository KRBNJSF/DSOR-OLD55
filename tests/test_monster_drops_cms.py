import unittest
import tempfile
from pathlib import Path
from dso_server.paths import DEFAULT_STATIC_DB_PATH
from dso_server.persistence.account_registry import AccountRegistry
from dso_server.persistence.account_state import AccountStateStore
from dso_server.services.admin import AdminService


class TestMonsterDropsCMS(unittest.TestCase):
    def setUp(self):
        self._temp_dir = tempfile.TemporaryDirectory()
        self.tmp_path = Path(self._temp_dir.name)
        self.registry = AccountRegistry(self.tmp_path / "accounts.sqlite3")
        self.store = AccountStateStore(self.tmp_path / "players.sqlite3")
        self.admin = self.registry.register("TestAdmin", "pass123")
        self.service = AdminService(
            registry=self.registry,
            store=self.store,
            static_database_path=DEFAULT_STATIC_DB_PATH,
            port=0,
        )

    def tearDown(self):
        from dso_server.gameplay.monster_loot_settings import read_monster_loot_config, save_monster_loot_config
        cfg = read_monster_loot_config()
        cfg["region_drops"] = {}
        save_monster_loot_config(cfg)
        self.store.close()
        self.registry.close()
        self._temp_dir.cleanup()

    def test_get_monster_drops_page(self):
        data = self.service.get("/api/monster-drops", {}, self.admin, "")
        self.assertIn("config", data)
        self.assertIn("regions", data)
        self.assertIn("boss_drops", data["config"])
        self.assertEqual(data["config"]["boss_drops"]["max_uniques_per_kill"], 1)

        data_grimmag = self.service.get("/api/monster-drops", {"region": "Parallel_World_grimmag"}, self.admin, "")
        self.assertEqual(data_grimmag["selected_region"], "Parallel_World_grimmag")
        self.assertGreater(len(data_grimmag["items"]), 0)

        first_item = data_grimmag["items"][0]
        self.assertIn("template_id", first_item)
        self.assertIn("chance_percent", first_item)
        self.assertIn("enabled", first_item)

    def test_post_boss_drops_settings(self):
        payload = {
            "boss_drops": {
                "guaranteed_unique": False,
                "max_uniques_per_kill": 2,
                "default_chance_percent": 20.0,
            },
            "reason": "Test adjusting boss drop settings",
        }
        res = self.service.post("/api/monster-drops", payload, self.admin, "")
        self.assertTrue(res.get("ok"))
        self.assertIn("boss_drops", res.get("changed", []))
        self.assertEqual(res["config"]["boss_drops"]["max_uniques_per_kill"], 2)
        self.assertFalse(res["config"]["boss_drops"]["guaranteed_unique"])

        # Reset back to default
        reset_payload = {
            "boss_drops": {
                "guaranteed_unique": True,
                "max_uniques_per_kill": 1,
                "default_chance_percent": 15.0,
            },
            "reason": "Reset to defaults",
        }
        self.service.post("/api/monster-drops", reset_payload, self.admin, "")

    def test_post_region_drops_custom_chances(self):
        data = self.service.get("/api/monster-drops", {"region": "Parallel_World_grimmag"}, self.admin, "")
        items = data["items"]
        self.assertGreater(len(items), 0)

        target_template = items[0]["template_id"]
        updated_items = [
            {"template_id": target_template, "chance_percent": 42.5, "enabled": True}
        ]
        payload = {
            "region": "Parallel_World_grimmag",
            "items": updated_items,
            "reason": "Test custom grimmag drop rate",
        }
        res = self.service.post("/api/monster-drops", payload, self.admin, "")
        self.assertTrue(res.get("ok"))
        self.assertIn("region:Parallel_World_grimmag", res.get("changed", []))

        data_after = self.service.get("/api/monster-drops", {"region": "Parallel_World_grimmag"}, self.admin, "")
        saved_item = next(it for it in data_after["items"] if it["template_id"] == target_template)
        self.assertEqual(saved_item["chance_percent"], 42.5)
        self.assertTrue(saved_item["enabled"])


if __name__ == "__main__":
    unittest.main()
