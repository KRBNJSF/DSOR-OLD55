"""Batched publication of autonomous player-owned combat results."""

from __future__ import annotations

from types import SimpleNamespace

from dso_server.runtime.context import *
from dso_server.protocol.gameplay_protocol import (
    ActorStatsUpdate,
    encode_actor_stats_update_batch,
)


class PlayerOwnedResolutionDispatchService:
    """Publish DoT, summon, aura, and reflection hits by owner and tick."""

    @staticmethod
    def _remove_managed_player_aura_effects(s, definitions) -> None:
        """End a location-owned buff and its healing when its owner leaves."""
        entries = []
        timers = []
        with s.flow_lock:
            for definition in definitions:
                running = CharacterService._running_player_status_effect(s, definition.effect_id, now=time.perf_counter())
                if running is None:
                    continue
                instance_id, entry = running
                s.gameplay_runtime_status_effects.pop(instance_id, None)
                entries.append(replace(entry, has_details=False, values=()))
                for key in (("player-status-tick", instance_id), ("runtime-effect-expire", instance_id)):
                    timer = s.gameplay_projectile_timers.pop(key, None)
                    if timer is not None:
                        timers.append(timer)
        for timer in timers:
            timer.cancel()
        if entries:
            value = StatusEffect(False, tuple(entries))
            s.send_reliable_ordered(
                encode_status_effect_batch(
                    value,
                    actor_id=(
                        CharacterService._inventory_actor_id(s)
                    ),
                ),
                track=True, label="player-left-managed-aura",
            )
            if s.gameplay_presence_callback is not None:
                s.gameplay_presence_callback(s, ("status_effects", (value,)))
            CharacterService._refresh_player_combat_vitals(s, inventory_changed=False)

    @staticmethod
    def _dispatch_location_aura_applications(
            target_sessions, applications) -> None:
        """Send same-tick ground-aura receivers in multi-actor batches.

        The shared status encoder retains one command/actor context and the
        session-local ADD-versus-refresh cache for every target. Its MTU
        chunking therefore preserves wire semantics without producing a
        targets-by-viewers datagram burst.
        """

        applications = tuple(applications)
        if not applications:
            return
        for application in applications:
            wearer = target_sessions.get(int(application.target_actor_id))
            if wearer is None:
                if int(getattr(application, "healed_amount", 0)) > 0:
                    combat = next(
                        (
                            viewer.gameplay_combat_state
                            for viewer in target_sessions.values()
                            if getattr(viewer, "gameplay_combat_state", None)
                            is not None
                        ),
                        None,
                    )
                    target_actor_id = int(application.target_actor_id)
                    if (
                        combat is not None
                        and target_actor_id in combat.monsters
                    ):
                        with combat.lock:
                            monster_position = combat.monster_positions.get(
                                target_actor_id,
                                combat.monsters[target_actor_id].position,
                            )
                        resolution = DamageResolution(
                            target_actor_id=target_actor_id,
                            attacker_actor_id=int(application.source_actor_id),
                            current_health=int(application.current_health),
                            maximum_health=int(application.maximum_health),
                            damage=0,
                            killed=False,
                            position=tuple(monster_position),
                            server_tick=int(application.server_tick),
                            hit_tags=(),
                            skill_index=int(
                                getattr(application, "source_skill_index", 0)
                            ),
                            victim_status_effects=tuple(
                                application.status_effects
                            ),
                            source_actor_id=int(application.source_actor_id),
                            health_changed=True,
                        )
                        for viewer in {
                            id(value): value
                            for value in target_sessions.values()
                        }.values():
                            if (
                                viewer.gameplay_combat_state is combat
                                and target_actor_id in getattr(
                                    viewer,
                                    "gameplay_spawned_monster_actor_ids",
                                    set(),
                                )
                            ):
                                CharacterService._send_combat_resolution(
                                    viewer,
                                    resolution,
                                    label="monster-aura-heal",
                                    include_item_set_procs=False,
                                )
                continue
            if application.remove:
                CharacterService._remove_managed_player_aura_effects(wearer, application.status_effects)
            else:
                owner = target_sessions.get(
                    int(application.source_actor_id)
                )
                hostile_pvp = bool(
                    owner is not None
                    and owner is not wearer
                    and owner.gameplay_combat_state is not None
                    and owner.gameplay_combat_state
                    is wearer.gameplay_combat_state
                    and CharacterService._pvp_target_is_hostile(
                        owner, wearer
                    )
                )
                if hostile_pvp:
                    combat = owner.gameplay_combat_state
                    with combat.lock:
                        health = combat.player_health.get(
                            int(application.target_actor_id), (1, 1)
                        )
                        current, maximum = map(int, health)
                    resolution = DamageResolution(
                        target_actor_id=int(application.target_actor_id),
                        attacker_actor_id=int(application.source_actor_id),
                        current_health=current,
                        maximum_health=maximum,
                        damage=0,
                        killed=False,
                        position=tuple(
                            application.position or (0.0, 0.0, 0.0)
                        ),
                        server_tick=int(application.server_tick)
                        & 0xFFFFFFFF,
                        hit_tags=(),
                        skill_index=int(application.source_skill_index),
                        victim_status_effects=tuple(
                            application.status_effects
                        ),
                        source_actor_id=int(application.source_actor_id),
                    )
                    callback = owner.gameplay_presence_callback
                    if callback is not None:
                        # A zero-damage resolution still serializes the
                        # victim's status effect with the real aura owner as
                        # causer, which lets PvP DoT timers bind to the
                        # installed effect instance.
                        callback(
                            owner,
                            ("pvp_combat_resolution", resolution),
                        )
                    else:
                        CharacterService._send_combat_resolution(
                            wearer,
                            resolution,
                            label="player-pvp-aura-status-effects",
                            include_item_set_procs=False,
                        )
                    pending = SimpleNamespace(
                        target_session=wearer,
                        target_actor_id=int(application.target_actor_id),
                        source_actor_id=int(application.source_actor_id),
                        skill_index=int(application.source_skill_index),
                        position=tuple(
                            application.position or (0.0, 0.0, 0.0)
                        ),
                        player_damage_range=tuple(
                            application.player_damage_range
                        ),
                        combat=combat,
                        round_token=CharacterService._pvp_round_token(
                            owner
                        ),
                    )
                    CharacterService._schedule_pvp_status_damage(
                        owner,
                        owner.gameplay_chase_generation,
                        pending,
                        application.status_effects,
                    )
                elif (
                    wearer.gameplay_combat_state is not None
                    and int(application.source_actor_id)
                    in wearer.gameplay_combat_state.monsters
                ):
                    # A monster's location aura can poison a player and keep
                    # its receiver status after the player leaves the radius.
                    # Publish it as a victim effect so the normal timed DoT
                    # scheduler owns the full authored duration; the aura pass
                    # itself only applies the immediate StartModifiers.
                    combat = wearer.gameplay_combat_state
                    actor_id = int(application.target_actor_id)
                    with combat.lock:
                        current, maximum = map(
                            int, combat.player_health.get(actor_id, (1, 1))
                        )
                    resolution = DamageResolution(
                        target_actor_id=actor_id,
                        attacker_actor_id=int(application.source_actor_id),
                        current_health=current,
                        maximum_health=maximum,
                        damage=0,
                        killed=False,
                        position=tuple(
                            application.position or (0.0, 0.0, 0.0)
                        ),
                        server_tick=int(application.server_tick)
                        & 0xFFFFFFFF,
                        hit_tags=(),
                        skill_index=int(application.source_skill_index),
                        victim_status_effects=tuple(
                            application.status_effects
                        ),
                        source_actor_id=int(application.source_actor_id),
                        location_aura_hit=True,
                    )
                    CharacterService._send_combat_resolution(
                        wearer,
                        resolution,
                        label="monster-location-aura-status-effects",
                        include_item_set_procs=False,
                    )
                else:
                    CharacterService._send_player_skill_status_effects(
                        wearer,
                        application.status_effects,
                        server_tick=application.server_tick,
                        label="player-managed-aura-status-effects",
                        managed_aura=bool(
                            getattr(application, "managed_aura", False)
                        ),
                        managed_aura_refresh=bool(
                            getattr(
                                application,
                                "managed_aura_refresh",
                                False,
                            )
                        ),
                        force_fresh_effect_ids={
                            effect.effect_id
                            for effect in application.status_effects
                        },
                    )
        actor_applications = tuple(
            (
                int(application.target_actor_id),
                None,
                tuple(application.status_effects),
            )
            for application in applications
            if int(application.target_actor_id) not in target_sessions and not application.remove
        )
        server_tick = max(
            int(application.server_tick)
            for application in applications
        )
        viewers = {
            id(target_session): target_session
            for target_session in target_sessions.values()
        }
        for target_session in viewers.values():
            CharacterService._send_socket_actor_applications(
                target_session,
                actor_applications,
                server_tick=server_tick,
                label="player-location-aura-status-effects",
            )
        for application in applications:
            if (
                int(getattr(application, "healed_amount", 0)) <= 0
                or int(application.target_actor_id) in target_sessions
            ):
                continue
            packet = encode_actor_stats_update_batch(
                ActorStatsUpdate(
                    max(0, int(application.current_health)), 0.0,
                ),
                actor_id=int(application.target_actor_id),
            )
            for target_session in viewers.values():
                try:
                    target_session.send_reliable_ordered(
                        packet,
                        track=True,
                        label="monster-location-aura-heal",
                    )
                except OSError:
                    continue

    @staticmethod
    def _dispatch_player_owned_resolutions(
            combat, target_sessions, resolutions) -> None:
        """Publish one tick's autonomous damage as an ordered transaction.

        Direct casts coalesce equal-deadline target impacts. Autonomous
        player-owned damage must retain that property: one area effect can
        touch many actors in the same 40 ms simulation frame, and publishing
        each result independently multiplies presence scans and reliable UDP
        datagrams by both target and viewer count.

        Life leech, loot ownership, and result ordering are owner scoped.
        Loot is still rolled independently for every lethal target; only its
        world-state publication is consolidated.
        """

        grouped_by_owner = {}
        for resolution in tuple(resolutions):
            # Monster-owned ground auras can resolve an immediate hit against
            # a player. Such a result has no player owner session to dispatch
            # through; send it to the affected player's session instead.
            # The accompanying location-aura application installs the
            # receiver status and its periodic ticks separately.
            target_actor_id = int(resolution.target_actor_id)
            source_actor_id = int(
                resolution.source_actor_id
                if resolution.source_actor_id is not None
                else resolution.attacker_actor_id
            )
            if (
                bool(getattr(resolution, "location_aura_hit", False))
                and target_actor_id in target_sessions
                and source_actor_id not in target_sessions
            ):
                CharacterService._send_combat_resolution(
                    target_sessions[target_actor_id],
                    resolution,
                    label="monster-location-aura-hit",
                    include_item_set_procs=False,
                )
                continue
            owner_actor_id = int(
                resolution.source_actor_id
                if resolution.source_actor_id is not None
                else resolution.attacker_actor_id
            )
            owner_session = target_sessions.get(owner_actor_id)
            if owner_session is None:
                continue
            owner_key = id(owner_session)
            group = grouped_by_owner.get(owner_key)
            if group is None:
                group = [owner_session, []]
                grouped_by_owner[owner_key] = group
            group[1].append(resolution)

        for owner_session, owner_values in grouped_by_owner.values():
            owner_resolutions = tuple(owner_values)
            # Summon and periodic damage still credit the owning player for
            # equipment kill effects. Resolve one event per defeated target
            # so counted bonuses advance once per kill.
            for resolution in owner_resolutions:
                if not resolution.killed:
                    continue
                from dso_server.services.item_set_events import (
                    dispatch_item_set_event,
                )
                dispatch_item_set_event(
                    owner_session, "kill",
                    server_tick=int(resolution.server_tick),
                    event_seed=(
                        (int(resolution.server_tick) << 16)
                        ^ int(resolution.target_actor_id)
                    ),
                )
            if any(
                getattr(resolution, "triggered_location_effects", ())
                for resolution in owner_resolutions
            ):
                with owner_session.flow_lock:
                    owner_character = owner_session.gameplay_character
                    owner_inventory = owner_session.gameplay_inventory
                if owner_character is not None:
                    owner_stats = calculate_player_combat_stats(
                        combat.encounter.static_database_path,
                        cache_owner=owner_session,
                        class_name=CLASS_NAMES.get(
                            int(owner_character.class_id), "mage"
                        ),
                        level=max(1, int(owner_character.level)),
                        inventory=owner_inventory,
                        modifier_sources=(
                            CharacterService._active_skill_modifier_sources(
                                owner_session
                            )
                        ),
                    )
                    for resolution in owner_resolutions:
                        CharacterService._activate_triggered_location_effects(
                            owner_session, combat, resolution,
                            player_damage_range=(
                                owner_stats.minimum_damage,
                                owner_stats.maximum_damage,
                            ),
                        )
            CharacterService._apply_player_damage_healing(
                owner_session,
                owner_resolutions,
                label="player-owned-life-leech",
            )
            CharacterService._apply_player_kill_healing(
                owner_session,
                owner_resolutions,
                label="player-owned-kill-heal",
            )

            dispatches = []
            killed_monsters = []
            owner_encounter = owner_session.gameplay_monster_encounter
            for resolution in owner_resolutions:
                loot_generation = None
                if resolution.killed:
                    monster = combat.monsters.get(
                        resolution.target_actor_id
                    )
                    character = owner_session.gameplay_character
                    encounter = owner_encounter
                    if monster is not None and encounter is not None:
                        killed_monsters.append(monster)
                    if (
                        monster is not None
                        and character is not None
                        and encounter is not None
                    ):
                        try:
                            allocator = (
                                owner_session.gameplay_world_loot_allocator
                            )
                            if allocator is not None:
                                loot_generation = allocator(
                                    owner_session,
                                    encounter=encounter,
                                    monster=monster,
                                    class_name=CLASS_NAMES.get(
                                        int(character.class_id), "mage"
                                    ),
                                    player_level=max(
                                        1, int(character.level)
                                    ),
                                    position=resolution.position,
                                    position_projector=(
                                        lambda candidate, target_actor_id=int(
                                            resolution.target_actor_id
                                        ): combat.ground_loot_position(
                                            target_actor_id,
                                            candidate,
                                            max_horizontal_snap=4.0,
                                        )
                                    ),
                                )
                        except Exception as exc:
                            print(
                                f"[{GAMEPLAY_SERVICE_NAME}] player-owned "
                                "periodic/summon loot generation failed for "
                                f"{monster.template_id!r}: "
                                f"{type(exc).__name__}: {exc}"
                            )
                label = (
                    "player-lethal-status-hit"
                    if resolution.killed
                    else "player-status-hit-monster"
                )
                dispatches.append((resolution, label, loot_generation))

            callback = owner_session.gameplay_presence_callback
            if callback is not None:
                CharacterService._apply_caster_hosted_hit_effects(
                    owner_session, owner_resolutions
                )
                CharacterService._apply_receiver_hosted_hit_auras(
                    owner_session, owner_resolutions
                )
                event = (
                    (
                        "player_combat_resolution",
                        dispatches[0][0],
                        dispatches[0][1],
                        dispatches[0][2],
                    )
                    if len(dispatches) == 1
                    else (
                        "player_combat_resolutions",
                        tuple(dispatches),
                    )
                )
                callback(owner_session, event)
                if killed_monsters and owner_encounter is not None:
                    CharacterService._award_monster_kill_xp(
                        owner_session,
                        tuple(killed_monsters),
                        database_path=owner_encounter.static_database_path,
                    )
                    CharacterService._notify_monsters_killed(
                        owner_session, tuple(killed_monsters)
                    )
                continue

            CharacterService._send_combat_resolutions(
                owner_session,
                owner_resolutions,
                label=(
                    dispatches[0][1]
                    if len(dispatches) == 1
                    else "player-owned-hit-batch"
                ),
            )
            if killed_monsters and owner_encounter is not None:
                CharacterService._award_monster_kill_xp(
                    owner_session,
                    tuple(killed_monsters),
                    database_path=owner_encounter.static_database_path,
                )
                CharacterService._notify_monsters_killed(
                    owner_session, tuple(killed_monsters)
                )
            loot_generations = tuple(
                generation
                for _resolution, _label, generation in dispatches
                if generation is not None and generation.drops
            )
            if not loot_generations:
                continue
            with owner_session.flow_lock:
                owner_session.gameplay_next_item_id = max(
                    owner_session.gameplay_next_item_id,
                    *(
                        generation.next_item_id
                        for generation in loot_generations
                    ),
                )
                owner_session.gameplay_world_loot.update(
                    {
                        drop.item.item_id: drop
                        for generation in loot_generations
                        for drop in generation.drops
                    }
                )
            CharacterService._reconcile_world_loot_visibility(
                owner_session,
                label="world-loot-spawn",
            )


__all__ = ["PlayerOwnedResolutionDispatchService"]
