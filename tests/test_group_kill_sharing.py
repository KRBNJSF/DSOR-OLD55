from types import SimpleNamespace
import threading

from dso_server.services.character_server import CharacterServer


def test_group_kill_rewards_reach_nearby_members_in_the_same_instance(
    monkeypatch,
):
    group = SimpleNamespace(group_id=12)

    class SocialStore:
        def group_for(self, character_id):
            return group if int(character_id) in {1, 2, 3} else None

    def session(character_id, *, instance_id="", x=0.0):
        return SimpleNamespace(
            gameplay_character=SimpleNamespace(
                character_id=character_id, class_id=1, level=30,
            ),
            gameplay_map="a0302_wildforest",
            gameplay_map_access_group_id="a0302_wildforest",
            gameplay_map_difficulty=0,
            gameplay_scaling_difficulty=0,
            gameplay_instance_id=instance_id,
            gameplay_presence_departed=False,
            connected=True,
            gameplay_mode=True,
            gameplay_last_move=SimpleNamespace(
                relative_position=(x, 0.0, 0.0),
            ),
        )

    source = session(1)
    same_instance_peer = session(2, x=30.0)
    other_instance_peer = session(3, instance_id="different-run", x=1.0)
    source.gameplay_monster_encounter = SimpleNamespace(
        static_database_path="static.db4",
    )
    monster = SimpleNamespace(template_id="test_wilderness_mob")
    server = CharacterServer.__new__(CharacterServer)
    server.social_store = SocialStore()
    calls = []

    monkeypatch.setattr(
        CharacterServer, "_active_gameplay_sessions",
        lambda _self, **_kwargs: (
            same_instance_peer, other_instance_peer,
        ),
    )
    monkeypatch.setattr(
        CharacterServer, "_on_monsters_killed",
        lambda _self, _session, _monsters: None,
    )
    monkeypatch.setattr(
        CharacterServer, "_award_monster_kill_xp",
        staticmethod(lambda peer, *_a, **_k: calls.append(("xp", peer))),
    )
    monkeypatch.setattr(
        CharacterServer, "_quest_on_monsters_killed",
        lambda _self, peer, _monsters, *, group_only=False:
            calls.append(("quest", peer, group_only)),
    )
    monkeypatch.setattr(
        CharacterServer, "_achievement_on_monsters_killed",
        lambda _self, peer, _monsters: calls.append(("achievement", peer)),
    )
    monkeypatch.setattr(
        CharacterServer, "_ranking_on_monsters_killed",
        lambda _self, peer, _monsters: calls.append(("ranking", peer)),
    )

    server._handle_presence_event(source, ("monsters_killed", (monster,)))

    assert calls == [
        ("xp", same_instance_peer),
        ("quest", same_instance_peer, True),
        ("achievement", same_instance_peer),
        ("ranking", same_instance_peer),
    ]


def test_player_kill_generates_and_publishes_a_personal_group_loot_drop(
    monkeypatch,
):
    group = SimpleNamespace(group_id=5)

    class SocialStore:
        def group_for(self, character_id):
            return group if int(character_id) in {11, 12} else None

    def session(character_id, x):
        return SimpleNamespace(
            gameplay_character=SimpleNamespace(
                character_id=character_id,
                class_id=1,
                level=30,
                name=f"P{character_id}",
            ),
            gameplay_map="a0302_wildforest",
            gameplay_map_access_group_id="a0302_wildforest",
            gameplay_map_difficulty=0,
            gameplay_scaling_difficulty=0,
            gameplay_instance_id="",
            gameplay_presence_departed=False,
            connected=True,
            gameplay_mode=True,
            gameplay_last_move=SimpleNamespace(
                relative_position=(x, 0.0, 0.0),
            ),
            gameplay_chase_server_tick=100,
            gameplay_remote_actor_id=0x10000 + character_id,
            gameplay_world_loot_allocator=None,
            gameplay_world_loot={},
            gameplay_next_item_id=1,
            gameplay_spawned_monster_actor_ids=set(),
            gameplay_delivered_monster_positions={},
            gameplay_announced_monster_actor_ids=set(),
            gameplay_requested_actor_ids=set(),
            gameplay_monsters_spawned=False,
            flow_lock=threading.RLock(),
        )

    killer = session(11, 0.0)
    peer = session(12, 20.0)
    encounter = SimpleNamespace(static_database_path="static.db4")
    monster = SimpleNamespace(template_id="test_mob")
    combat = SimpleNamespace(
        encounter=encounter,
        monsters={77: monster},
        ground_loot_position=lambda _actor, position: position,
    )
    killer.gameplay_combat_state = peer.gameplay_combat_state = combat
    killer.gameplay_monster_encounter = peer.gameplay_monster_encounter = encounter
    drops = (SimpleNamespace(item=SimpleNamespace(item_id=901)),)
    generation = SimpleNamespace(drops=drops, next_item_id=902)
    allocations = []

    def allocate(recipient, **_kwargs):
        allocations.append(recipient)
        return generation

    peer.gameplay_world_loot_allocator = allocate
    server = CharacterServer.__new__(CharacterServer)
    server.social_store = SocialStore()
    monkeypatch.setattr(
        CharacterServer, "_active_gameplay_sessions",
        lambda _self, **_kwargs: (peer,),
    )
    monkeypatch.setattr(
        CharacterServer, "_schedule_monster_death_despawn",
        lambda *_args, **_kwargs: None,
    )
    monkeypatch.setattr(
        CharacterServer, "_reconcile_world_loot_visibility",
        lambda *_args, **_kwargs: None,
    )
    resolution = SimpleNamespace(
        killed=True,
        target_actor_id=77,
        attacker_actor_id=0x1000B,
        source_actor_id=0x1000B,
        position=(2.0, 0.0, 3.0),
    )

    server._handle_presence_event(
        killer,
        ("player_combat_resolution", resolution, "player-lethal-hit", None),
    )

    assert allocations == [peer]
    assert peer.gameplay_world_loot == {901: drops[0]}
    assert peer.gameplay_next_item_id == 902
