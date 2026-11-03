"""Authored MapConfig KeyId costs gate and consume on real entry paths.

Anderworld (``i000X``) and scaling boss lairs are entered through authored
map exits, so the exit path owns their key cost; fast travel and travel-item
requests use the same requirement table.
"""

from __future__ import annotations

import time
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from dso_server.gameplay.map_difficulty_state import (
    MapEntryKey,
    map_entry_requirements,
    resolve_map_access,
)
from dso_server.paths import DEFAULT_STATIC_DB_PATH
from dso_server.protocol.gameplay_protocol import (
    MapTravelRequest,
    UseTravelItemRequest,
)
from dso_server.protocol.inventory_codec import InventoryInfo, ItemInfo
from dso_server.runtime.transport import Session
from dso_server.services.character_server import CharacterServer
from dso_server.services.map_transition import _charge_after_armed_travel_item
from dso_server.tests.fixtures.characters import character_server


ANDERWORLD = "i0001_andermagic_small_dun_balor_diff_00"
ANDERWORLD_ENTRY = "entry_i0001_andermagic_balor_normal_02"
BOSS_LAIR = "a0506_boss"
ELEMENTAL_KEY = "elemental_dungeon_key"
BOSS_KEY = "scaling_dungeon_boss_key_01"
BOSS_TRAVEL_ITEM = "boss_bearach_travelitem"


def requirements(access_id, *, scaling=0, active=(), include_teleport=False):
    access = resolve_map_access(
        DEFAULT_STATIC_DB_PATH,
        access_id,
        player_level=100,
        scaling_difficulty=scaling,
    )
    return map_entry_requirements(
        DEFAULT_STATIC_DB_PATH,
        access,
        active_event_ids=active,
        include_teleport=include_teleport,
    )


class MapEntryKeyDataTests(unittest.TestCase):
    def test_anderworld_tiers_require_one_elemental_key(self):
        for access_id in (
            ANDERWORLD,
            "i0001_andermagic_small_dun_scale_balor_diff_04",
            "i0012_poison_big_dun_event_arachna_diff_00",
        ):
            with self.subTest(access_id=access_id):
                self.assertEqual(
                    requirements(access_id),
                    (MapEntryKey(ELEMENTAL_KEY, 1),),
                )

    def test_boss_lair_difficulty_sets_the_key_count(self):
        for difficulty in (1, 3, 6):
            with self.subTest(difficulty=difficulty):
                self.assertEqual(
                    requirements(f"{BOSS_LAIR}_0{difficulty}"),
                    (MapEntryKey(BOSS_KEY, difficulty),),
                )

    def test_bare_template_uses_the_selected_difficulty_row(self):
        self.assertEqual(requirements(BOSS_LAIR), ())
        self.assertEqual(
            requirements(BOSS_LAIR, scaling=5),
            (MapEntryKey(BOSS_KEY, 5),),
        )

    def test_plain_dungeon_has_no_authored_entry_key(self):
        self.assertEqual(requirements("a0503_dun_01"), ())

    def test_release225_no_key_events_disable_the_infernal_cost(self):
        gated = (MapEntryKey("pw_enter_locked_difficulty_key", 80),)
        self.assertEqual(requirements("pw001_04_grimmagstone_01_dun"), gated)
        self.assertEqual(
            requirements(
                "pw001_04_grimmagstone_01_dun",
                active=("season_difficulty_04_no_key",),
            ),
            (),
        )
        self.assertEqual(
            requirements(
                "pw001_grimmagstone_01_dun",
                scaling=4,
                active=("season_difficulty_04_no_key",),
            ),
            (),
        )

    def test_teleport_keys_merge_with_entry_keys_by_template(self):
        merged = requirements(BOSS_LAIR + "_01", include_teleport=True)
        self.assertIn(MapEntryKey("boss_arachna_travelitem", 2), merged)
        self.assertIn(MapEntryKey(BOSS_KEY, 1), merged)

    def test_boss_tiers_charge_the_window_price_after_the_armed_ration(self):
        # The window lists 2..7 rations; the armed ration is one of them, so
        # the entry charges the remainder on top of it.
        for map_id, template, price in (
            ("a0204_boss_04", "boss_heredur_travelitem", 5),
            ("a0407_boss_06", BOSS_TRAVEL_ITEM, 7),
            ("c2310_boss_02", "boss_gorga_travelitem", 3),
        ):
            with self.subTest(map_id=map_id):
                listed = requirements(map_id, include_teleport=True)
                self.assertIn(MapEntryKey(template, price), listed)
                charged = {
                    key.template_id: key.amount
                    for key in _charge_after_armed_travel_item(
                        listed, template,
                    )
                }
                self.assertEqual(charged.get(template, 0), price - 1)


class MapExitEntryKeyTests(unittest.TestCase):
    def setUp(self):
        self.server = character_server(self)
        self.server.sock = SimpleNamespace()
        self.s = Session(("127.0.0.1", 51910), self.server.sock)
        self.s.connected = self.s.gameplay_mode = True
        self.s.gameplay_map = "a0204_boss"
        self.s.gameplay_character = (
            self.server.character_selection.active_character
        )
        self.s.gameplay_character.level = 100
        self.s.gameplay_quest_log = {}
        self.s.gameplay_fractured_planes_run = False
        self.give_item()

    def give_item(self, template_id="", amount=0, item_id=50):
        self.s.gameplay_inventory = InventoryInfo(
            items=(
                [ItemInfo(item_id=item_id, template_id=template_id, amount=amount)]
                if template_id else []
            ),
            storage_58=({item_id: 0} if template_id else {}),
        )
        self.s.gameplay_next_item_id = item_id + 1

    def exit_definition(self, destination=ANDERWORLD, entry=ANDERWORLD_ENTRY):
        return SimpleNamespace(
            name="andermagic_exit",
            destination_map_id=destination,
            destination_entry_name=entry,
        )

    def activate(self, definition=None):
        with patch.object(
            CharacterServer, "_begin_map_transfer", return_value=True
        ) as transfer:
            started = self.server._activate_map_exit(
                self.s, definition or self.exit_definition(),
                trigger="test",
            )
        return started, transfer

    def test_entry_without_the_key_is_rejected_and_transfers_nothing(self):
        started, transfer = self.activate()
        self.assertFalse(started)
        transfer.assert_not_called()
        self.assertEqual(self.s.gameplay_inventory.items, [])

    def test_entry_consumes_one_key_and_keeps_the_stack_id(self):
        self.give_item(ELEMENTAL_KEY, 2)
        started, transfer = self.activate()
        self.assertTrue(started)
        transfer.assert_called_once()
        self.assertEqual(transfer.call_args.args[2], ANDERWORLD)
        items = self.s.gameplay_inventory.items
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0].item_id, 50)
        self.assertEqual(items[0].amount, 1)

    def test_consuming_the_last_key_removes_the_stack(self):
        self.give_item(ELEMENTAL_KEY, 1)
        started, _transfer = self.activate()
        self.assertTrue(started)
        self.assertEqual(self.s.gameplay_inventory.items, [])

    def test_transfer_failure_restores_the_spent_key(self):
        self.give_item(ELEMENTAL_KEY, 1)
        with patch.object(
            CharacterServer, "_begin_map_transfer",
            side_effect=OSError("handoff failed"),
        ):
            started = self.server._activate_map_exit(
                self.s, self.exit_definition(), trigger="test",
            )
        self.assertFalse(started)
        self.assertEqual(len(self.s.gameplay_inventory.items), 1)
        self.assertEqual(
            self.s.gameplay_inventory.items[0].template_id, ELEMENTAL_KEY,
        )

    def test_aborted_transfer_restores_the_spent_key(self):
        self.give_item(ELEMENTAL_KEY, 1)
        with patch.object(
            CharacterServer, "_begin_map_transfer", return_value=False,
        ):
            started = self.server._activate_map_exit(
                self.s, self.exit_definition(), trigger="test",
            )
        self.assertFalse(started)
        self.assertEqual(
            self.s.gameplay_inventory.items[0].template_id, ELEMENTAL_KEY,
        )

    def test_partial_boss_key_stack_is_rejected(self):
        self.give_item(BOSS_KEY, 4)
        started, transfer = self.activate(
            self.exit_definition(BOSS_LAIR + "_05", "entry")
        )
        self.assertFalse(started)
        transfer.assert_not_called()
        self.assertEqual(self.s.gameplay_inventory.items[0].amount, 4)

    def test_key_free_exit_does_not_touch_the_inventory(self):
        self.give_item(ELEMENTAL_KEY, 1)
        started, transfer = self.activate(
            self.exit_definition("a0200_kingscity", "Respawnpoint")
        )
        self.assertTrue(started)
        transfer.assert_called_once()
        self.assertEqual(self.s.gameplay_inventory.items[0].amount, 1)

    def test_release225_no_key_event_keeps_infernal_travel_free(self):
        # The suite pins a non-R225 command table, so opt into the R225 key
        # updates and install the no-key event the client receives.
        updates = (SimpleNamespace(event_name="season_difficulty_04_no_key"),)
        with patch(
            "dso_server.services.map_transition.is_release225",
            return_value=True,
        ), patch(
            "dso_server.services.events._release225_difficulty_key_state",
            return_value=(updates, None),
        ), patch.object(
            CharacterServer, "_map_quest_accessible", return_value=True,
        ):
            started, transfer = self.activate(
                self.exit_definition(
                    "pw001_04_grimmagstone_01_dun", "missing_entry",
                )
            )
        self.assertTrue(started)
        transfer.assert_called_once()
        self.assertEqual(self.s.gameplay_inventory.items, [])


class MapTravelEntryKeyTests(unittest.TestCase):
    def setUp(self):
        self.server = character_server(self)
        self.server.sock = SimpleNamespace()
        self.s = Session(("127.0.0.1", 51920), self.server.sock)
        self.s.connected = self.s.gameplay_mode = True
        self.s.gameplay_map = "a0505_dun"
        self.s.gameplay_character = (
            self.server.character_selection.active_character
        )
        self.s.gameplay_character.level = 100
        self.s.gameplay_quest_log = {}
        self.s.gameplay_pending_travel_item = None
        self.s.gameplay_currency_state = None
        self.s.gameplay_inventory = InventoryInfo(
            items=[ItemInfo(item_id=70, template_id=BOSS_KEY, amount=5)],
            storage_58={70: 0},
        )
        self.s.gameplay_next_item_id = 71

    def travel(self, request):
        with patch.object(
            CharacterServer, "_travel_map_unlocked", return_value=True,
        ), patch.object(
            CharacterServer, "_begin_map_transfer", return_value=True,
        ) as transfer:
            self.server._perform_map_travel(self.s, request, command_id=0x0061)
        return transfer

    def test_scaling_difficulty_travel_charges_the_tier_key(self):
        transfer = self.travel(
            MapTravelRequest(5, BOSS_LAIR, 0, False)
        )
        transfer.assert_called_once()
        self.assertEqual(
            transfer.call_args.kwargs["scaling_difficulty"], 5,
        )
        self.assertEqual(self.s.gameplay_inventory.items, [])

    def test_travel_without_the_tier_keys_is_rejected(self):
        self.s.gameplay_inventory = InventoryInfo(
            items=[ItemInfo(item_id=70, template_id=BOSS_KEY, amount=4)],
            storage_58={70: 0},
        )
        transfer = self.travel(
            MapTravelRequest(5, BOSS_LAIR, 0, False)
        )
        transfer.assert_not_called()
        self.assertEqual(self.s.gameplay_inventory.items[0].amount, 4)

    def test_aborted_travel_restores_the_charged_keys(self):
        with patch.object(
            CharacterServer, "_travel_map_unlocked", return_value=True,
        ), patch.object(
            CharacterServer, "_begin_map_transfer", return_value=False,
        ):
            self.server._perform_map_travel(
                self.s, MapTravelRequest(5, BOSS_LAIR, 0, False),
                command_id=0x0061,
            )
        self.assertEqual(self.s.gameplay_inventory.items[0].amount, 5)


class BossTravelItemPriceTests(unittest.TestCase):
    """A boss travel item charges the difficulty price its window shows."""

    def setUp(self):
        self.server = character_server(self)
        self.server.sock = SimpleNamespace()
        self.s = Session(("127.0.0.1", 51930), self.server.sock)
        self.s.connected = self.s.gameplay_mode = True
        self.s.gameplay_map = "a0505_dun"
        self.s.gameplay_character = (
            self.server.character_selection.active_character
        )
        self.s.gameplay_character.level = 100
        self.s.gameplay_quest_log = {}
        self.s.gameplay_currency_state = None
        self.give(BOSS_TRAVEL_ITEM, 7, item_id=80)
        self.s.gameplay_pending_travel_item = {
            "item_id": 80,
            "template_id": BOSS_TRAVEL_ITEM,
            "target_map_id": "a0407_boss",
            "expires_at": time.perf_counter() + 15.0,
        }

    def give(self, template_id, amount, item_id):
        self.s.gameplay_inventory = InventoryInfo(
            items=[ItemInfo(item_id=item_id, template_id=template_id,
                            amount=amount)],
            storage_58={item_id: 0},
        )
        self.s.gameplay_next_item_id = item_id + 1

    def add(self, template_id, amount, item_id):
        self.s.gameplay_inventory = InventoryInfo(
            items=[
                *self.s.gameplay_inventory.items,
                ItemInfo(item_id=item_id, template_id=template_id,
                         amount=amount),
            ],
            storage_58={**self.s.gameplay_inventory.storage_58, item_id: 0},
        )
        self.s.gameplay_next_item_id = item_id + 1

    def travel(self, request):
        with patch.object(
            CharacterServer, "_travel_map_unlocked", return_value=True,
        ), patch.object(
            CharacterServer, "_begin_map_transfer", return_value=True,
        ) as transfer:
            self.server._perform_map_travel(
                self.s, request, command_id=0x0079,
                required_item_id=request.item_id,
            )
        return transfer

    def stacks(self):
        return {
            item.template_id: item.amount
            for item in self.s.gameplay_inventory.items
        }

    def test_tier_price_is_charged_including_the_armed_ration(self):
        # a0407_boss_02 lists 3 rations and 2 boss keys in its window.
        self.add(BOSS_KEY, 3, item_id=81)
        transfer = self.travel(UseTravelItemRequest(80, "a0407_boss_02"))
        transfer.assert_called_once()
        self.assertEqual(self.stacks(), {BOSS_TRAVEL_ITEM: 4, BOSS_KEY: 1})

    def test_missing_tier_price_keeps_the_armed_ration_and_pending(self):
        self.travel(UseTravelItemRequest(80, "a0407_boss_02"))
        self.assertEqual(self.stacks(), {BOSS_TRAVEL_ITEM: 7})
        self.assertIsNotNone(self.s.gameplay_pending_travel_item)

    def test_normal_difficulty_costs_the_armed_ration_alone(self):
        # a0407_boss lists a single ration; nothing extra is charged.
        self.travel(UseTravelItemRequest(80, "a0407_boss"))
        self.assertEqual(self.stacks(), {BOSS_TRAVEL_ITEM: 6})


if __name__ == "__main__":
    unittest.main()
