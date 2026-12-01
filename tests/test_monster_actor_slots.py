import pytest

from dso_server.gameplay.local_combat_state import LocalCombatState
from dso_server.gameplay.local_monster_state import (
    load_local_monster_encounter,
    load_local_player_only_encounter,
)
from dso_server.paths import DEFAULT_STATIC_DB_PATH
from dso_server.protocol.gameplay_commands import LOCAL_PLAYER_ACTOR_ID
from dso_server.protocol.gameplay_protocol import NewMonsterServerCommand


@pytest.mark.parametrize("map_id", ["a0202_kingscrypt01", "b1201_pve"])
def test_monster_spawn_packets_leave_the_local_move_slot_free(map_id):
    encounter = load_local_monster_encounter(DEFAULT_STATIC_DB_PATH, map_id)
    spawns = [
        command.value
        for command in encounter.spawn_batch.commands
        if isinstance(command, NewMonsterServerCommand)
    ]
    if map_id == "a0202_kingscrypt01":
        assert any(
            spawn.template_id == "a0203_normal_g_undead_mage_q_PriestMurder03"
            for spawn in spawns
        )
    slots = {spawn.actor_id & 0xFFFF for spawn in spawns}
    assert len(slots) == len(spawns) > 1
    assert LOCAL_PLAYER_ACTOR_ID not in slots


@pytest.mark.parametrize("batch_sizes", [(3,), (1, 1, 1)])
def test_runtime_monster_allocations_skip_the_local_move_slot(batch_sizes):
    encounter = load_local_player_only_encounter(
        DEFAULT_STATIC_DB_PATH, "a0202_kingscrypt01"
    )
    state = LocalCombatState(encounter, player_actor_id=0x103C1, player_health=1000)
    actor_ids = [
        actor_id
        for size in batch_sizes
        for actor_id in state.allocate_runtime_actor_ids(size)
    ]
    slots = {actor_id & 0xFFFF for actor_id in actor_ids}
    assert len(slots) == sum(batch_sizes)
    assert LOCAL_PLAYER_ACTOR_ID not in slots
