import pytest
from dso_server.protocol.command_ids import is_release225
from dso_server.protocol.player_init_protocol import QuickSlotsInfo, QuickSlotInfo
from dso_server.services.player_persistence import PlayerPersistenceService

def test_rel225_quick_slots_preserves_slots_8_and_9(monkeypatch):
    monkeypatch.setenv("DSO_COMMAND_IDS", "docs/command_ids_rel225_13.json")
    assert is_release225() is True

    # 18 slots in each bar
    empty = QuickSlotInfo(0xFFFFFFFF, None)
    bar0 = [empty] * 18
    # Slot 0..7: some skills
    for i in range(8):
        bar0[i] = QuickSlotInfo(0, f"skill_{i}")
    # Slot 8 (Key 6) and Slot 9 (Key 7): skills on bar 0
    bar0[8] = QuickSlotInfo(0, "skill_key6")
    bar0[9] = QuickSlotInfo(0, "skill_key7")
    bar0[10] = QuickSlotInfo(2, "mount_dragon")
    bar0[13] = QuickSlotInfo(1, "potion_health")

    # Bar 1: empty slots 8 and 9 (different skills or empty)
    bar1 = [empty] * 18
    for i in range(8):
        bar1[i] = QuickSlotInfo(0, f"alt_skill_{i}")
    # bar 1 has empty 8 and 9

    info = QuickSlotsInfo((tuple(bar0), tuple(bar1)))

    merged = PlayerPersistenceService._merge_quick_slots(info, None)
    assert merged is not None
    assert len(merged.quickbars) == 2

    # Bar 0 should still have skill_key6 and skill_key7
    assert merged.quickbars[0][8] == QuickSlotInfo(0, "skill_key6")
    assert merged.quickbars[0][9] == QuickSlotInfo(0, "skill_key7")

    # Bar 1 should NOT have bar 0's skills mirrored onto slots 8 and 9!
    assert merged.quickbars[1][8] == empty
    assert merged.quickbars[1][9] == empty

    # Common slots (10 = mount, 13 = potion) SHOULD be mirrored to bar 1
    assert merged.quickbars[1][10] == QuickSlotInfo(2, "mount_dragon")
    assert merged.quickbars[1][13] == QuickSlotInfo(1, "potion_health")
