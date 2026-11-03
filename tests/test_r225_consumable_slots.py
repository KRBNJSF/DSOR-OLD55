"""R225's four potion widgets equip through EquipmentSlotId 15..18.

Dropping a potion onto R/H/U/D makes ``BottombarWidget::OnDropIcon`` map the
action slot through ``0x14087e528`` (12->16, 13->18, 14->15, 15->17) and send
that id with its equip request. The server resolved ``ConsumableSlot`` to the
later allocation table's 37..40, rejected the drop, and the widget stayed
empty after every map load.
"""

from __future__ import annotations

import contextlib
import io
import os
import sqlite3
import unittest
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from dso_server.protocol.gameplay_protocol import (
    InventoryItemAction,
    encode_inventory_item_action,
)
from dso_server.protocol.inventory_codec import (
    InventoryInfo,
    ItemInfo,
    consumable_equipment_slots,
    decode_inventory_info,
    encode_bootstrap_inventory_info,
    repair_consumable_slot_allocations,
)
from dso_server.runtime.transport import Session
from dso_server.tests.fixtures.characters import character_server


ROOT = Path(__file__).resolve().parents[1]
R225_TABLE = ROOT / "docs" / "command_ids_rel225_13.json"
RESTORE_POTION = "potion_resource_restore_rarity_03"
POTION_ITEM_ID = 900_101


class FakeSocket:
    def __init__(self) -> None:
        self.sent = []

    def sendto(self, data, address) -> None:
        self.sent.append((data, address))


class ReleaseTableTests(unittest.TestCase):
    def setUp(self) -> None:
        self.database = character_server(self).static_database

    def test_r225_maps_the_four_potion_widgets_to_slots_15_through_18(self):
        with mock.patch.dict(
            os.environ, {"DSO_COMMAND_IDS": str(R225_TABLE)}
        ):
            self.assertEqual(
                consumable_equipment_slots(), (15, 16, 17, 18)
            )
            # Auto-placement takes the first potion slot.
            self.assertEqual(
                self.database.item_equipment_slots(RESTORE_POTION), (15,)
            )
            # Every widget's own slot id is honoured, including 18.
            for slot in (15, 16, 17, 18):
                self.assertEqual(
                    self.database.item_equipment_slots(
                        RESTORE_POTION, preferred_slots=(slot,)
                    ),
                    (slot,),
                )

    def test_later_clients_keep_the_extended_consumable_table(self):
        with mock.patch.dict(os.environ, {"DSO_COMMAND_IDS": "builtin"}):
            self.assertEqual(
                consumable_equipment_slots(), (37, 38, 39, 40)
            )
            self.assertEqual(
                self.database.item_equipment_slots(RESTORE_POTION), (37,)
            )


class R225PotionEquipTests(unittest.TestCase):
    """Drive the real inventory action handler with R225 slot ids."""

    def setUp(self) -> None:
        self.enterContext(
            mock.patch.dict(os.environ, {"DSO_COMMAND_IDS": str(R225_TABLE)})
        )
        self.server = character_server(self)
        self.server.sock = FakeSocket()

    def _session(self) -> Session:
        packet, bits = encode_bootstrap_inventory_info(
            actor_id=1, class_name="mage", item_level=100
        )
        inventory = decode_inventory_info(packet, bits)
        inventory.items.append(
            ItemInfo(
                item_id=POTION_ITEM_ID,
                template_id=RESTORE_POTION,
                amount=40,
                item_level=1,
            )
        )
        inventory.storage_58[POTION_ITEM_ID] = 0
        session = Session(("127.0.0.1", 40800), self.server.sock)
        session.gameplay_mode = True
        session.gameplay_inventory = inventory
        session.gameplay_character = SimpleNamespace(
            class_id=1, character_id=0, level=100, name="Potion"
        )
        session.gameplay_next_item_id = 1_000_000
        return session

    def _equip(self, session, slot: int) -> str:
        action = InventoryItemAction(
            POTION_ITEM_ID, 0x01 | (1 << 8), 0, int(slot), 0
        )
        payload, _bits = encode_inventory_item_action(action)
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            self.server._handle_inventory_item_action(session, payload)
        return output.getvalue()

    def test_dropping_a_potion_onto_each_widget_is_accepted(self):
        for slot in (15, 16, 17, 18):
            session = self._session()
            output = self._equip(session, slot)
            self.assertNotIn("rejected", output)
            self.assertEqual(
                session.gameplay_inventory.equipment_slots[POTION_ITEM_ID],
                (slot,),
            )
            self.assertNotIn(
                POTION_ITEM_ID, session.gameplay_inventory.storage_58
            )

    def test_slot_18_is_not_treated_as_a_locked_rune_slot(self):
        session = self._session()
        session.gameplay_rune_trinket_unlocked_slots = set()
        output = self._equip(session, 18)
        self.assertNotIn("locked", output)
        self.assertNotIn("rejected", output)


class SavedConsumableRepairTests(unittest.TestCase):
    """Saved potions written with the later 37..40 table must not crash R225."""

    def setUp(self) -> None:
        self.enterContext(
            mock.patch.dict(os.environ, {"DSO_COMMAND_IDS": str(R225_TABLE)})
        )

    @staticmethod
    def _potion(item_id: int) -> ItemInfo:
        return ItemInfo(item_id=item_id, template_id=RESTORE_POTION, amount=5)

    def test_legacy_ids_move_to_the_matching_widgets(self):
        inventory = InventoryInfo(
            items=[self._potion(900 + slot) for slot in (37, 38, 39, 40)],
            equipment_slots={
                937: (37,), 938: (38,), 939: (39,), 940: (40,)
            },
        )
        repaired, moved = repair_consumable_slot_allocations(inventory)
        self.assertEqual(moved, (937, 938, 939, 940))
        self.assertEqual(
            repaired.equipment_slots,
            {937: (15,), 938: (16,), 939: (17,), 940: (18,)},
        )
        # The input snapshot is left untouched.
        self.assertEqual(inventory.equipment_slots[937], (37,))

    def test_an_occupied_target_uses_the_next_free_potion_slot(self):
        inventory = InventoryInfo(
            items=[self._potion(937), self._potion(950)],
            equipment_slots={950: (16,), 937: (37,)},
        )
        repaired, moved = repair_consumable_slot_allocations(inventory)
        self.assertEqual(moved, (937,))
        self.assertEqual(repaired.equipment_slots[937], (15,))

        inventory.equipment_slots[950] = (15,)
        repaired, _moved = repair_consumable_slot_allocations(inventory)
        self.assertEqual(repaired.equipment_slots[937], (16,))

    def test_every_potion_slot_occupied_falls_back_to_the_bag(self):
        inventory = InventoryInfo(
            items=[self._potion(937)],
            equipment_slots={
                950: (15,), 951: (16,), 952: (17,), 953: (18,), 937: (37,)
            },
        )
        inventory.storage_size = 10
        repaired, moved = repair_consumable_slot_allocations(inventory)
        self.assertEqual(moved, (937,))
        self.assertNotIn(937, repaired.equipment_slots)
        self.assertEqual(repaired.storage_58[937], 0)

    def test_full_inventory_parks_the_potion_in_overflow(self):
        inventory = InventoryInfo(
            items=[self._potion(937)],
            equipment_slots={
                950: (15,), 951: (16,), 952: (17,), 953: (18,), 937: (37,)
            },
        )
        inventory.storage_size = 0
        repaired, moved = repair_consumable_slot_allocations(inventory)
        self.assertEqual(moved, (937,))
        self.assertNotIn(937, repaired.equipment_slots)
        self.assertEqual(
            [item.item_id for item in repaired.premium_inventory_overflow],
            [937],
        )
        self.assertEqual(
            [item.item_id for item in repaired.items], []
        )

    def test_later_clients_keep_their_saved_allocations(self):
        inventory = InventoryInfo(equipment_slots={937: (37,)})
        with mock.patch.dict(os.environ, {"DSO_COMMAND_IDS": "builtin"}):
            repaired, moved = repair_consumable_slot_allocations(inventory)
        self.assertIs(repaired, inventory)
        self.assertEqual(moved, ())


class EquipmentSlotDomainTests(unittest.TestCase):
    """Under R225 no allocation may leave the client's 0..18 domain."""

    def test_every_slot_type_in_the_static_database_stays_in_range(self):
        server = character_server(self)
        database = server.static_database
        with closing(sqlite3.connect(server.static_database_path)) as reader:
            templates_by_type = reader.execute(
                'SELECT DISTINCT "SlotType", MIN("Id") FROM "_Template_Item" '
                'WHERE "SlotType"<>"" GROUP BY "SlotType"'
            ).fetchall()
        self.assertTrue(templates_by_type)
        with mock.patch.dict(
            os.environ, {"DSO_COMMAND_IDS": str(R225_TABLE)}
        ):
            for slot_type, template_id in templates_by_type:
                slots = database.item_equipment_slots(template_id)
                self.assertTrue(slots, template_id)
                self.assertTrue(
                    all(0 <= slot <= 18 for slot in slots),
                    f"{slot_type} resolves outside R225's domain: {slots}",
                )
            self.assertEqual(consumable_equipment_slots(), (15, 16, 17, 18))


if __name__ == "__main__":
    unittest.main()
