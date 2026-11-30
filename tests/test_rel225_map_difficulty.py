from __future__ import annotations

from pathlib import Path
import sqlite3
from dso_server.protocol import command_ids
from dso_server.gameplay.map_difficulty_state import RELEASE225_MAX_MAP_DIFFICULTY
from dso_server.services.events import _release225_difficulty_key_state
from dso_server.protocol.inventory_codec import (
    InventoryInfo,
    ItemInfo,
    repair_r225_two_hand_weapon_allocations,
)

TABLE = Path(__file__).resolve().parents[1] / "docs" / "command_ids_rel225_13.json"


def test_rel225_difficulty_unlock_events_and_tags(monkeypatch):
    monkeypatch.setenv("DSO_COMMAND_IDS", str(TABLE))
    assert command_ids.is_release225()

    updates, _progress = _release225_difficulty_key_state("data/db/static.db4")
    assert len(updates) > 0

    pw_unlock = next((u for u in updates if u.event_name == "pw_difficulty_unlock"), None)
    assert pw_unlock is not None
    assert pw_unlock.flags[0] is True  # active
    assert pw_unlock.tags == ("6",)

    scaling_unlock = next((u for u in updates if u.event_name == "scaling_difficulty_unlock"), None)
    assert scaling_unlock is not None
    assert scaling_unlock.flags[0] is True  # active
    assert scaling_unlock.tags == ("6",)

    # The client renders a row's KeyId only while its tier event is active.
    names = {u.event_name for u in updates}
    for tier in (4, 5, 6):
        tier_event = f"season_difficulty_0{tier}_key"
        assert tier_event in names
        entry = next(u for u in updates if u.event_name == tier_event)
        assert entry.flags[0] is True
        assert entry.tags == ()
    assert not {name for name in names if name.endswith("_no_key")}


def test_rel225_map_config_no_difficulties_above_infernal_3():
    conn = sqlite3.connect("data/db/static.db4")
    count_above_6 = conn.execute(
        "SELECT COUNT(*) FROM _Template_MapConfig WHERE CAST(Difficulty AS INTEGER) > ?",
        (RELEASE225_MAX_MAP_DIFFICULTY,),
    ).fetchone()[0]
    assert count_above_6 == 0

    difficulties = {
        row[0] for row in conn.execute(
            "SELECT DISTINCT CAST(Difficulty AS INTEGER) FROM _Template_MapConfig ORDER BY 1"
        )
    }
    assert {0, 1, 2, 3, 4, 5, 6}.issubset(difficulties)


def test_rel225_standard_dungeons_keep_retail_entry_keys():
    # Retail leaves these Standard dungeon Hell rows without a KeyId; the
    # server does not invent entry costs the client cannot show.
    conn = sqlite3.connect("data/db/static.db4")
    rows = conn.execute(
        "SELECT Id, KeyId FROM _Template_MapConfig "
        "WHERE Id IN ('a0504_dun_04','a0504_dun_05','a0504_dun_06')"
    ).fetchall()
    assert len(rows) == 3
    assert all(key_id == "" for _row_id, key_id in rows)


def test_heredur_travel_item_exposes_r225_difficulties():
    conn = sqlite3.connect("data/db/static.db4")
    rows = conn.execute(
        "SELECT Id, CAST(Difficulty AS INTEGER), MapAccess, EventId, "
        "MapStatusEffect, KeyId, TeleportKeyId "
        "FROM _Template_MapConfig WHERE MapTemplate='a0204_boss' "
        "ORDER BY CAST(Difficulty AS INTEGER)"
    ).fetchall()
    assert len(rows) == 7
    assert rows[0] == (
        "a0204_boss", 0, "MapAccessWindow", "", "", "",
        "boss_heredur_travelitem:1"
    )
    for difficulty, row in enumerate(rows[1:], start=1):
        assert row == (
            f"a0204_boss_{difficulty:02d}",
            difficulty,
            "MapAccessWindow",
            "scaling_difficulty_unlock" if difficulty >= 4 else "",
            "difficulty_mode" if difficulty >= 4 else "",
            f"scaling_dungeon_boss_key_01:{difficulty}",
            f"boss_heredur_travelitem:{difficulty + 1};"
            f"scaling_dungeon_boss_key_01:{difficulty}",
        )


def test_rel225_two_hand_weapon_occupies_both_hands(monkeypatch):
    monkeypatch.setenv("DSO_COMMAND_IDS", str(TABLE))
    assert command_ids.is_release225()

    inv = InventoryInfo(
        items=[
            ItemInfo(
                item_id=1001,
                template_id="ranger_unique_2h_bow_pw_herald_set",
                amount=1,
                created_at=(2026, 1, 1, 0, 0, 0),
            )
        ],
        equipment_slots={1001: (5,)},  # Stale single-slot allocation
    )
    repaired = repair_r225_two_hand_weapon_allocations(inv, "data/db/static.db4")
    assert 1001 in repaired
    assert inv.equipment_slots[1001] == (5, 6)
