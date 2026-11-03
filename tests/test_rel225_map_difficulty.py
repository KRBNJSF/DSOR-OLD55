from __future__ import annotations

from pathlib import Path
import sqlite3
from dso_server.protocol import command_ids
from dso_server.gameplay.map_difficulty_state import (
    RELEASE225_MAX_MAP_DIFFICULTY, resolve_map_access,
)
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


def test_rel225_standard_dungeons_charge_hell_entry_keys():
    conn = sqlite3.connect("data/db/static.db4")
    rows = conn.execute(
        "SELECT Id, KeyId FROM _Template_MapConfig "
        "WHERE MapType='Standard' AND MapAccess='MapAccessWindow' "
        "AND CAST(Difficulty AS INTEGER) BETWEEN 4 AND 6"
    ).fetchall()
    assert rows
    for row_id, key_id in rows:
        assert key_id, f"{row_id} has no authored Hell entry key"

    amounts = dict(
        conn.execute(
            "SELECT CAST(Difficulty AS INTEGER), KeyId FROM _Template_MapConfig "
            "WHERE Id IN ('a0504_dun_04','a0504_dun_05','a0504_dun_06')"
        ).fetchall()
    )
    assert amounts[4] == "pw_enter_locked_difficulty_key:10:season_difficulty_04_key"
    assert amounts[5] == "pw_enter_locked_difficulty_key:15:season_difficulty_05_key"
    assert amounts[6] == "pw_enter_locked_difficulty_key:20:season_difficulty_06_key"
    normal = conn.execute(
        "SELECT KeyId FROM _Template_MapConfig WHERE Id='a0504_dun_03'"
    ).fetchone()[0]
    assert normal == ""


def test_heredur_tomb_offers_its_scaling_difficulties(monkeypatch):
    # Retail ships a0204_boss with one Standard row, so the travel ration's
    # window showed a single "Normal" stop. tools/patch_r225_heredur_
    # difficulty_options.py appends the six scaling rows its sibling boss
    # rooms already carry, without adding an entry cost.
    monkeypatch.setenv("DSO_COMMAND_IDS", str(TABLE))
    assert command_ids.is_release225()
    conn = sqlite3.connect("data/db/static.db4")
    rows = conn.execute(
        "SELECT Id, CAST(Difficulty AS INTEGER), KeyId, TeleportKeyId "
        "FROM _Template_MapConfig WHERE MapTemplate='a0204_boss' "
        "ORDER BY CAST(Difficulty AS INTEGER)"
    ).fetchall()
    assert [row[1] for row in rows] == [0, 1, 2, 3, 4, 5, 6]
    assert rows[0][0] == "a0204_boss"
    assert not any(row[2] for row in rows)

    # The window's price list rises one ration per tier, as a0407_boss does;
    # no entry key is asked for.
    assert [row[3] for row in rows] == [
        f"boss_heredur_travelitem:{tier + 1}" for tier in range(7)
    ]

    for row_id, difficulty, _, _ in rows:
        selection = resolve_map_access(
            "data/db/static.db4", row_id, player_level=55,
        )
        assert selection.physical_map_id == "a0204_boss"
        assert selection.access_group_id == "a0204_boss"
        assert selection.monster_scaling_difficulty == difficulty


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
