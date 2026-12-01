from __future__ import annotations

import unittest
from unittest.mock import MagicMock, patch
from pathlib import Path
import threading
from types import SimpleNamespace

from dso_server.paths import DEFAULT_STATIC_DB_PATH
from dso_server.gameplay.local_map_state import MapCoordinateFrame
from dso_server.gameplay.local_monster_state import _DirectNavigationMesh
from dso_server.gameplay.map_collision_terrain import (
    MapCollisionTerrain, _SurfaceTriangle,
)
from dso_server.gameplay.map_event_state import (
    load_map_event_content,
    load_map_signal_catalog,
    MapEventRuntime,
    MapPropDefinition,
    ZERO_GUID,
    is_ingredient_prop,
    selected_map_difficulty,
    PROP_INDEX_LIMIT,
)
from dso_server.services.base import CharacterService
from dso_server.services.map_events import (
    MapEventService,
    WIRE_PROP_OPERATION,
)


def _make_prop(
    *,
    prop_id: int,
    template_id: str,
    operation: str = "",
    loot_list_id: str = "",
    chest_id: str = "",
    event_set_row: int = -1,
    position: tuple[float, float, float] = (0.0, 0.0, 0.0),
) -> MapPropDefinition:
    return MapPropDefinition(
        prop_id=prop_id,
        row_id=prop_id,
        kind="spawn",
        instance_id=f"inst_{prop_id}",
        template_id=template_id,
        instance_guid=ZERO_GUID,
        position=position,
        rotation=0.0,
        event_set_row=event_set_row,
        operation=operation,
        one_shot=True,
        individual_usage=True,
        loot_list_id=loot_list_id,
        chest_id=chest_id,
        signal_referenced=False,
        workbench=False,
    )


class DummySession:
    def __init__(self, difficulty: int = 0):
        self.gameplay_map_difficulty = difficulty
        self.gameplay_map = "a0402_culttower01"
        self.gameplay_monster_encounter = None
        self.gameplay_last_move = None
        self.gameplay_next_item_id = 1000
        self.gameplay_world_loot = {}
        self.gameplay_announced_world_item_ids = set()
        self.gameplay_client_command_state = {}
        self.flow_lock = threading.RLock()
        self.sent = []

    def reliable_backlog_size(self):
        return 0

    def send_reliable_ordered(self, packet, *, track=False, label=""):
        self.sent.append((packet, label))


class MockCharacterServiceImpl:
    @staticmethod
    def _gameplay_instance_key(s):
        return ("test_key",)

    @staticmethod
    def _reconcile_world_loot_visibility(s, label=""):
        pass


class HerbOreSpawningTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        try:
            CharacterService.bind(MockCharacterServiceImpl)
        except Exception:
            pass

    def test_is_ingredient_prop(self):
        prop_ore = _make_prop(
            prop_id=1, template_id="ore_duria_01", operation="ingredient_ore_channeling",
        )
        prop_herb = _make_prop(
            prop_id=2, template_id="herb_health_restore", operation="ingredient_herb_channeling",
        )
        prop_chest = _make_prop(
            prop_id=3, template_id="chest_wooden", operation="OpenChestWidget", loot_list_id="chest_loot_01",
        )
        self.assertTrue(is_ingredient_prop(prop_ore))
        self.assertTrue(is_ingredient_prop(prop_herb))
        self.assertFalse(is_ingredient_prop(prop_chest))

    def test_network_prop_includes_always_present_operations(self):
        prop_ore = _make_prop(
            prop_id=1, template_id="ore_duria_01", operation="ingredient_ore_channeling",
        )
        self.assertTrue(prop_ore.always_present)
        self.assertTrue(prop_ore.network_prop)

    def test_dungeon_runtime_selects_subset_of_ores_and_herbs(self):
        content = load_map_event_content(DEFAULT_STATIC_DB_PATH, "a0402_culttower01")
        catalog = load_map_signal_catalog(DEFAULT_STATIC_DB_PATH)
        runtime = MapEventRuntime(content, catalog, ("test_session",), frozenset())

        published = runtime.published_props()
        published_ores = [p for p in published if p.definition.template_id.startswith("ore_")]
        published_herbs = [p for p in published if p.definition.template_id.startswith("herb_")]

        # Keep 20-40% of the 6 ore and 36 herb locations authored on this map.
        self.assertGreaterEqual(len(published_ores), 2)
        self.assertLessEqual(len(published_ores), 3)
        self.assertGreaterEqual(len(published_herbs), 8)
        self.assertLessEqual(len(published_herbs), 15)

        # Check all published props have unique prop IDs
        prop_ids = [p.definition.prop_id for p in published]
        self.assertEqual(len(prop_ids), len(set(prop_ids)))

    def test_ingredient_tier_scaling_by_map_difficulty(self):
        service = object.__new__(MapEventService)

        # Difficulty 0 (Normal) -> tier 1
        s0 = DummySession(difficulty=0)
        ore_def = _make_prop(
            prop_id=1, template_id="ore_duria_01", operation="ingredient_ore_channeling",
        )
        loot0 = service._roll_ingredient_loot(s0, ore_def)
        self.assertEqual(len(loot0), 1)
        self.assertEqual(loot0[0][0], "ore_duria_rarity_01")
        self.assertIn(loot0[0][1], (1, 2))

        # Difficulty 1 (Painful) -> tier 1
        s1 = DummySession(difficulty=1)
        loot1 = service._roll_ingredient_loot(s1, ore_def)
        self.assertEqual(loot1[0][0], "ore_duria_rarity_01")

        # Difficulty 2 (Excruciating) -> tier 2
        s2 = DummySession(difficulty=2)
        loot2 = service._roll_ingredient_loot(s2, ore_def)
        self.assertEqual(loot2[0][0], "ore_duria_rarity_02")

        # Difficulty 3 (Fatal) -> tier 2
        s3 = DummySession(difficulty=3)
        loot3 = service._roll_ingredient_loot(s3, ore_def)
        self.assertEqual(loot3[0][0], "ore_duria_rarity_02")

        # Difficulty 4 (Infernal I) -> tier 3
        s4 = DummySession(difficulty=4)
        loot4 = service._roll_ingredient_loot(s4, ore_def)
        self.assertEqual(loot4[0][0], "ore_duria_rarity_03")

        # Difficulty 8 (Bloodshed) -> tier 3
        s8 = DummySession(difficulty=8)
        loot8 = service._roll_ingredient_loot(s8, ore_def)
        self.assertEqual(loot8[0][0], "ore_duria_rarity_03")

        # Herb scaling
        herb_def = _make_prop(
            prop_id=2, template_id="herb_health_restore", operation="ingredient_herb_channeling",
        )
        herb_loot_norm = service._roll_ingredient_loot(s0, herb_def)
        self.assertEqual(herb_loot_norm[0][0], "herb_health_restore_rarity_01")

        herb_loot_inf = service._roll_ingredient_loot(s4, herb_def)
        self.assertEqual(herb_loot_inf[0][0], "herb_health_restore_rarity_03")

    def test_spawn_map_chest_loot_spawns_ingredient_world_loot(self):
        service = object.__new__(MapEventService)
        service.static_database_path = DEFAULT_STATIC_DB_PATH
        service.gameplay_world_lock = threading.Lock()

        # Test Excruciating difficulty (tier 2)
        session = DummySession(difficulty=2)
        prop = _make_prop(
            prop_id=42, template_id="ore_duria_01", operation="ingredient_ore_channeling",
        )

        dropped_count = service._spawn_map_chest_loot(session, prop)
        self.assertGreaterEqual(dropped_count, 1)
        self.assertEqual(len(session.gameplay_world_loot), dropped_count)

        for drop in session.gameplay_world_loot.values():
            self.assertEqual(drop.item.template_id, "ore_duria_rarity_02")
            self.assertEqual(drop.item_category, "IngredientItem")
            self.assertEqual(drop.auto_pick_up, "All")

    def test_chest_loot_samples_the_floor_at_each_scatter_position(self):
        service = object.__new__(MapEventService)
        service.static_database_path = DEFAULT_STATIC_DB_PATH
        service.gameplay_world_lock = threading.Lock()
        session = DummySession()
        session.gameplay_monster_encounter = SimpleNamespace(
            coordinate_frame=MapCoordinateFrame((0.0, 0.0, 0.0)),
            navigation=_DirectNavigationMesh(),
            terrain=MapCollisionTerrain((
                _SurfaceTriangle.create(
                    (0.0, 0.0, 0.0), (4.0, 4.0, 0.0), (0.0, 0.0, 4.0),
                ),
            )),
        )
        prop = _make_prop(
            prop_id=42, template_id="ore_duria_01",
            operation="ingredient_ore_channeling", position=(0.5, 0.5, 2.0),
        )
        with (
            patch.object(service, "_roll_ingredient_loot", return_value=(
                ("ore_duria_rarity_01", 1), ("ore_duria_rarity_01", 1),
            )),
            patch.object(CharacterService, "_pickup_nearby_auto_loot"),
        ):
            self.assertEqual(service._spawn_map_chest_loot(session, prop), 2)
        positions = [drop.item.field_100 for drop in session.gameplay_world_loot.values()]
        for actual, expected in zip(positions[1], (1.16, 1.16, 1.34), strict=True):
            self.assertAlmostEqual(actual, expected)

    def test_ingredient_item_is_included_in_auto_pickup_and_loot_text(self):
        from dso_server.protocol.world_loot_protocol import inventory_loot_text_type, WorldLootDrop
        self.assertEqual(inventory_loot_text_type("IngredientItem"), 7)

        from dso_server.services.world import WorldService
        session = DummySession()
        mock_frame = type("Frame", (), {"wire_to_world": staticmethod(lambda pos: pos)})()
        session.gameplay_monster_encounter = type("Encounter", (), {"coordinate_frame": mock_frame})()

        drop = WorldLootDrop(
            item=type("Item", (), {"item_id": 1001, "field_100": (10.0, 0.0, 10.0)})(),
            item_category="IngredientItem",
            auto_pick_up="All",
        )
        session.gameplay_world_loot[1001] = drop

        picked = []
        impl = CharacterService._implementation
        old_impl_pickup = getattr(impl, "_pickup_world_item", None)
        try:
            setattr(impl, "_pickup_world_item", staticmethod(lambda s, item_id, automatic: picked.append((item_id, automatic))))
            WorldService._pickup_nearby_auto_loot(session, (10.5, 0.0, 10.5))
        finally:
            if old_impl_pickup is None:
                delattr(impl, "_pickup_world_item")
            else:
                setattr(impl, "_pickup_world_item", old_impl_pickup)

        self.assertEqual(picked, [(1001, True)])

    def test_ingredient_pickup_response_sends_full_view_without_delta(self):
        from dso_server.protocol.inventory_codec import InventoryInfo, ItemInfo
        from dso_server.protocol.world_loot_protocol import (
            WorldLootDrop,
            add_world_drop_to_inventory,
            encode_world_pickup_response,
            decode_world_pickup_response,
        )

        inv = InventoryInfo(storage_size=28)
        item = ItemInfo(item_id=1001, template_id="ore_duria_rarity_02", amount=1)
        drop = WorldLootDrop(item=item, item_category="IngredientItem", auto_pick_up="All")

        mutation = add_world_drop_to_inventory(inv, drop, ingredient_bag=True)
        self.assertIn(1001, mutation.inventory.field_180)
        self.assertNotIn(1001, mutation.inventory.storage_58)
        self.assertIn('ore_duria_rarity_02', mutation.inventory.field_1a0)

        packet, bits = encode_world_pickup_response(
            drop, actor_id=1, inventory=mutation, loot_text_type=7,
        )

        decoded = decode_world_pickup_response(packet, bits)
        from dso_server.protocol.command_ids import is_release225
        if is_release225():
            self.assertEqual(len(decoded.inventory_states), 2)
        else:
            self.assertEqual(len(decoded.inventory_states), 1)
        self.assertIn(1001, decoded.inventory_states[0].field_180)

    def test_travel_item_difficulty_target_matching(self):
        import re
        from dso_server.gameplay.map_difficulty_state import resolve_map_access

        expected_target = "pw102_01_mortis_01_boss"
        requested_target = "pw102_06_mortis_01_boss"

        exp_access = resolve_map_access(DEFAULT_STATIC_DB_PATH, expected_target, player_level=55, scaling_difficulty=6)
        req_access = resolve_map_access(DEFAULT_STATIC_DB_PATH, requested_target, player_level=55, scaling_difficulty=6)

        expected_target_norm = re.sub(r"_\d\d_", "_XX_", expected_target).casefold()
        requested_target_norm = re.sub(r"_\d\d_", "_XX_", requested_target).casefold()
        expected_group_norm = re.sub(r"_\d\d_", "_XX_", exp_access.access_group_id).casefold()
        requested_group_norm = re.sub(r"_\d\d_", "_XX_", req_access.access_group_id).casefold()

        # Both normalized target and access group must match across difficulty tiers
        self.assertEqual(expected_target_norm, requested_target_norm)
        self.assertEqual(expected_group_norm, requested_group_norm)

    def test_prop_slot_within_client_prop_entities_limit(self):
        content = load_map_event_content(DEFAULT_STATIC_DB_PATH, "a0504_dun")
        for prop in content.props:
            index = prop.prop_id & 0xFFFF
            self.assertGreaterEqual(index, 0)
            self.assertLess(index, PROP_INDEX_LIMIT)


if __name__ == "__main__":
    unittest.main()
