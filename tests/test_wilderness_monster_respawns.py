from __future__ import annotations

import threading
from types import SimpleNamespace

import pytest

from dso_server.gameplay.boss_encounter_policy import load_map_encounter_policy
from dso_server.gameplay.local_combat_state import (
    DamageResolution,
    LocalCombatState,
)
from dso_server.gameplay.local_monster_state import load_local_monster_encounter
from dso_server.paths import DEFAULT_STATIC_DB_PATH
from dso_server.persistence.static_schema_compat import LEGACY_OPEN_PVE_MAPS
from dso_server.services.character_server import CharacterServer


@pytest.mark.parametrize("map_id", sorted(LEGACY_OPEN_PVE_MAPS))
def test_every_wilderness_map_uses_its_authored_respawn_profiles(map_id):
    assert load_map_encounter_policy(
        DEFAULT_STATIC_DB_PATH, map_id,
    ).is_wilderness

    encounter = load_local_monster_encounter(DEFAULT_STATIC_DB_PATH, map_id)
    assert encounter is not None
    assert encounter.respawn_profiles
    assert all(
        actor_id in encounter.actor_ids and profile.delay_seconds > 0
        for actor_id, profile in encounter.respawn_profiles
    )


@pytest.mark.parametrize("map_id", ("a0303_wildcave", "a0203_kingscrypt02"))
def test_dungeons_do_not_receive_wilderness_respawn_profiles(map_id):
    encounter = load_local_monster_encounter(DEFAULT_STATIC_DB_PATH, map_id)
    assert encounter is not None
    assert not encounter.respawn_profiles


@pytest.mark.parametrize("map_id", ("a0302_wildforest", "h0002_desert_pve"))
def test_authored_respawn_timer_recreates_the_dead_mob(monkeypatch, map_id):
    encounter = load_local_monster_encounter(
        DEFAULT_STATIC_DB_PATH, map_id,
    )
    assert encounter is not None
    actor_id, profile = next(
        (actor_id, profile)
        for actor_id, profile in encounter.respawn_profiles
        if profile.event_set_row < 0
    )
    combat = LocalCombatState(
        encounter,
        player_actor_id=0x10001,
        player_health=1000,
        initially_active=False,
    )
    combat.monster_health[actor_id] = 0

    class Timer:
        def __init__(self, delay, callback, args):
            self.delay = delay
            self.callback = callback
            self.args = args
            self.started = False

        def start(self):
            self.started = True

    class Scheduler:
        def __init__(self):
            self.timers = []

        def timer(self, delay, callback, args):
            timer = Timer(delay, callback, args)
            self.timers.append(timer)
            return timer

    runtime = SimpleNamespace(
        instance_key=("wilderness-respawn-test",),
        map_id=encounter.map_id,
        lock=threading.RLock(),
        transition_lock=threading.RLock(),
        scheduler=Scheduler(),
        monster_despawn_timers={},
        monster_respawn_timers={},
        event_set_actor_ids={},
        enabled_event_sets=set(),
    )
    viewer = SimpleNamespace(
        gameplay_map_event_runtime=runtime,
        gameplay_combat_state=combat,
        gameplay_spawned_monster_actor_ids={actor_id},
        gameplay_chase_server_tick=100,
    )
    announcements = []
    server = CharacterServer.__new__(CharacterServer)
    monkeypatch.setattr(
        CharacterServer, "_map_event_runtime_is_live",
        lambda _self, candidate: candidate is runtime,
    )
    monkeypatch.setattr(
        CharacterServer, "_map_event_sessions",
        lambda _self, _runtime: (viewer,),
    )
    monkeypatch.setattr(
        CharacterServer, "_announce_runtime_group",
        lambda _self, session, _combat, group: announcements.append(
            (session, group)
        ),
    )

    monster = combat.monsters[actor_id]
    resolution = DamageResolution(
        target_actor_id=actor_id,
        attacker_actor_id=0x10001,
        current_health=0,
        maximum_health=monster.maximum_health,
        damage=monster.maximum_health,
        killed=True,
        position=combat.monster_positions[actor_id],
        server_tick=100,
        hit_tags=(),
        skill_index=0,
    )
    server._schedule_monster_death_despawn(
        viewer, combat, ((resolution, "", None),), (viewer,),
    )
    timer = runtime.monster_respawn_timers[actor_id]
    assert timer.started
    assert timer.delay == pytest.approx(profile.delay_seconds)

    timer.callback(*timer.args)

    new_actor_id = max(combat.monsters)
    assert new_actor_id != actor_id
    assert (
        combat.monsters[new_actor_id].template_id
        == combat.monsters[actor_id].template_id
    )
    assert combat.monster_health[new_actor_id] > 0
    assert combat.monster_respawn_profiles[new_actor_id] == profile
    assert announcements and announcements[0][0] is viewer
