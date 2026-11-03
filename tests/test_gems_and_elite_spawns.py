"""Tests for Champion & Leader monster spawning and Gem drops."""

from collections import Counter
import random
import pytest

from dso_server.paths import DEFAULT_STATIC_DB_PATH
from dso_server.gameplay.local_monster_state import load_local_monster_encounter
from dso_server.protocol.gameplay_protocol import NewMonsterServerCommand
from dso_server.protocol.world_loot_protocol import generate_monster_loot


def test_champion_and_leader_spawns_across_difficulties():
    # Difficulty 0 (Normal)
    enc_0 = load_local_monster_encounter(
        DEFAULT_STATIC_DB_PATH, "a0203_kingscrypt02",
        monster_level=55, scaling_difficulty=0
    )
    monsters_0 = [
        c.value for g in enc_0.spawn_groups
        for c in g.spawn_batch.commands if isinstance(c, NewMonsterServerCommand)
    ]
    champions_0 = [m for m in monsters_0 if "champion" in m.rank]
    leaders_0 = [m for m in monsters_0 if "leader" in m.rank]
    assert len(champions_0) >= 8, f"Expected at least 8 champions at diff 0, got {len(champions_0)}"
    assert len(leaders_0) >= 1, f"Expected at least 1 leader at diff 0, got {len(leaders_0)}"

    # Difficulty 6 (Infernal 3 / Cehennem III)
    enc_6 = load_local_monster_encounter(
        DEFAULT_STATIC_DB_PATH, "a0203_kingscrypt02",
        monster_level=55, scaling_difficulty=6
    )
    monsters_6 = [
        c.value for g in enc_6.spawn_groups
        for c in g.spawn_batch.commands if isinstance(c, NewMonsterServerCommand)
    ]
    champions_6 = [m for m in monsters_6 if "champion" in m.rank]
    leaders_6 = [m for m in monsters_6 if "leader" in m.rank]
    assert len(champions_6) >= 14, f"Expected at least 14 champions at diff 6, got {len(champions_6)}"
    assert len(leaders_6) >= 6, f"Expected at least 6 leaders at diff 6, got {len(leaders_6)}"


def test_normal_mob_gem_drop_rate_and_max_quality():
    # Normal mob: ~1% drop chance, never exceeds rank 'e' (Cilalı / Polished)
    trials = 1000
    gem_drops = []
    gem_ranks = set()

    for seed in range(trials):
        gen = generate_monster_loot(
            DEFAULT_STATIC_DB_PATH,
            "power_test",
            class_name="dragonknight",
            player_level=55,
            monster_level=55,
            position=(0.0, 0.0, 0.0),
            next_item_id=1,
            rng=random.Random(seed),
            map_difficulty=6,
            monster_rank="Rank_monster",
        )
        gems = [d for d in gen.drops if d.item_category == "EquipmentGem"]
        if gems:
            gem_drops.append(len(gems))
            for g in gems:
                rank_char = g.item.template_id[-1]
                gem_ranks.add(rank_char)

    drop_rate = len(gem_drops) / trials
    # Expected rate ~1% (between 0.3% and 2.5% in 1000 trials)
    assert 0.003 <= drop_rate <= 0.025, f"Unexpected drop rate for normal mob: {drop_rate}"
    # When it drops, it drops 1 gem
    assert all(count == 1 for count in gem_drops)
    # Ranks must be at most 'e' (Cilalı)
    assert gem_ranks.issubset({"a", "b", "c", "d", "e"}), f"Gems exceeded 'e': {gem_ranks}"


@pytest.mark.parametrize("rank", ["Rank_champion", "Rank_leader", "boss", "worldboss"])
def test_elites_and_bosses_drop_1_to_4_gems_guaranteed(rank):
    # Champions, Leaders, and Bosses: 100% chance to drop between 1 and 4 gems, max rank 'e'
    trials = 100
    gem_counts = []
    gem_ranks = set()

    for seed in range(trials):
        gen = generate_monster_loot(
            DEFAULT_STATIC_DB_PATH,
            "power_test",
            class_name="mage",
            player_level=55,
            monster_level=55,
            position=(0.0, 0.0, 0.0),
            next_item_id=1,
            rng=random.Random(seed),
            map_difficulty=6,
            monster_rank=rank,
        )
        gems = [d for d in gen.drops if d.item_category == "EquipmentGem"]
        gem_counts.append(len(gems))
        for g in gems:
            rank_char = g.item.template_id[-1]
            gem_ranks.add(rank_char)

    # 100% chance: every single kill dropped at least 1 gem
    assert all(1 <= count <= 4 for count in gem_counts), f"Gem counts out of bounds: {Counter(gem_counts)}"
    # Distinct counts observed over 100 trials should vary between 1 and 4
    assert len(set(gem_counts)) > 1, f"Gem counts did not vary: {set(gem_counts)}"
    # Max quality must be Cilalı ('e'), never 'f', 'g', etc.
    assert gem_ranks.issubset({"a", "b", "c", "d", "e"}), f"Gem ranks exceeded 'e': {gem_ranks}"
    assert "e" in gem_ranks, f"Expected 'e' (Cilalı) in drops on difficulty 6, got: {gem_ranks}"


def test_dungeon_elites_set_r225_rank_override():
    """R225 ignores the NewMonster rank unless the override flag is set."""
    from dso_server.gameplay.local_monster_state import (
        _load_monster_template_values,
    )
    from pathlib import Path

    enc = load_local_monster_encounter(
        DEFAULT_STATIC_DB_PATH, "a0504_dun", monster_level=55,
        scaling_difficulty=6,
    )
    monsters = [
        c.value for g in enc.spawn_groups
        for c in g.spawn_batch.commands if isinstance(c, NewMonsterServerCommand)
    ]
    elites = [m for m in monsters if m.rank in ("champion", "leader", "guardian")]
    assert elites, "expected elite monsters"
    for monster in elites:
        assert monster.field_e4, f"{monster.template_id} did not set the rank override"
        assert monster.rank_id, f"{monster.template_id} sent no wire rank id"
        assert monster.rank_id.casefold().startswith(monster.rank), (
            f"{monster.template_id}: rank_id {monster.rank_id!r} != {monster.rank!r}"
        )
        character_set = _load_monster_template_values(
            Path(DEFAULT_STATIC_DB_PATH), monster.template_id,
        )[-1]
        assert not character_set.casefold().endswith("_miniboss"), (
            f"{monster.template_id} would receive a duplicate _miniboss suffix"
        )


def test_monster_spawn_groups_fit_in_unfragmented_datagram():
    from dso_server.protocol.gameplay_protocol import encode_monster_spawn_batch, decode_monster_spawn_batch
    from dso_server.gameplay.local_monster_state import load_local_monster_encounter, MonsterSpawnBatch
    from dso_server.services.world import WorldService

    enc = load_local_monster_encounter(
        DEFAULT_STATIC_DB_PATH, 'a0504_dun', monster_level=55, scaling_difficulty=6,
    )
    # Check that each group packet is well under UDP limit (1232 bytes)
    for i, group in enumerate(enc.spawn_groups):
        pkt, bits = encode_monster_spawn_batch(group.spawn_batch)
        assert len(pkt) <= 1000, f"Group {i} exceeded safe datagram size: {len(pkt)} bytes"

    # Test that _send_monster_spawn_batch chunks oversized batches without loss
    sent_datagrams = []
    class DummySession:
        def send_reliable_ordered(self, payload_and_bits, track=True, label=None):
            sent_datagrams.append(payload_and_bits)

    # Combine two groups to force an oversized batch (>1000 bytes)
    combined_commands = tuple(enc.spawn_groups[0].spawn_batch.commands + enc.spawn_groups[1].spawn_batch.commands)
    large_batch = MonsterSpawnBatch(combined_commands)
    full_pkt, _ = encode_monster_spawn_batch(large_batch)

    session = DummySession()
    WorldService._send_monster_spawn_batch(session, large_batch, max_chunk_bytes=800)
    assert len(sent_datagrams) >= 2, "Expected large batch to be split into sub-batches"
    total_commands_received = 0
    for pkt, bits in sent_datagrams:
        assert len(pkt) <= 800
        decoded = decode_monster_spawn_batch(pkt, bits)
        total_commands_received += len(decoded.commands)
    assert total_commands_received == len(combined_commands)

