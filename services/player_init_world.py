"""Map load, command construction, and delivery for player initialization.

The phases here run after
:class:`~dso_server.services.player_init_state.PlayerInitializationState` is
committed to the session: the map and its encounter are loaded, the typed 0x85
batch is built and split, and the follow-up snapshots the client does not
request on its own are sent.
"""

from __future__ import annotations

import time
from dataclasses import dataclass
from typing import Any

from dso_server.runtime.context import *
from dso_server.runtime.transport import Session
from dso_server.persistence.static_schema_compat import LEGACY_HUB_MAPS
from dso_server.services.player_init_state import PlayerInitializationState
from dso_server.protocol.reward_protocol import daily_login_offers
from dso_server.protocol.gem_protocol import encode_item_info_response
from dso_server.protocol.player_init_protocol import (
    ACTORS_ENTER_VICINITY_COMMAND,
    CURRENCY_CHANGED_COMMAND,
    CurrencyChanged,
    FIGHTING_CAPABILITY_UPDATE_COMMAND,
    FightingCapability,
    GROUP_XP_CHANGED_COMMAND,
    GroupXPChanged,
    NEW_NPC_COMMAND,
    OBSTACLE_UPDATE_COMMAND,
    SKILL_BOOK_INFO_COMMAND,
    QuickSlotInfo,
    QuickSlotsInfo,
    SeasonPassRewardsInfoResult,
    TIMED_CHALLENGES_INFO_COMMAND,
    VARIATION_INFO_COMMAND,
)
from dso_server.protocol.gameplay_protocol import (
    ActorStatsUpdate,
    ActorsEnterVicinity,
    ActorsEnterVicinityBatch,
    encode_actor_stats_update_batch,
    encode_actors_enter_vicinity_batch,
)
from dso_server.protocol.skill_book_protocol import skill_book_snapshot
from dso_server.protocol.currency_protocol import (
    GAME_CURRENCY_CHANGED_COMMAND,
    GameCurrencyChanged,
    normalize_game_currency_balances,
)
from dso_server.gameplay.skin_unlocks import load_skin_unlock_customizations
from dso_server.gameplay.stickerbook_state import (
    release225_mount_quickbar_resources,
)


@dataclass
class PlayerInitializationWorld:
    """Map content and combat state loaded for one initialization."""

    map_commands: Any
    exit_info: Any
    crafting_props: Any
    monster_encounter: Any
    skill_book_ids: tuple
    combat_state: Any
    event_bound_exit_guids: frozenset[bytes]


class PlayerInitializationWorldService:
    """Load the map, build the initialization batch, and deliver it."""

    @staticmethod
    def _game_currency_snapshot_commands(s: Session, actor_id: int):
        """Build a complete R225 keyed-wallet snapshot, including new IDs."""

        with s.flow_lock:
            balances = normalize_game_currency_balances(
                getattr(s, "gameplay_game_currencies", {}) or {},
                include_defaults=False,
            )
        return tuple(
            ServerCommand(
                GAME_CURRENCY_CHANGED_COMMAND,
                GameCurrencyChanged(str(resource_id), max(0, int(amount))),
                actor_id,
            )
            for resource_id, amount in balances.items()
        )

    @staticmethod
    def _legacy_currency_snapshot_command(
            s: Session, actor_id: int) -> ServerCommand | None:
        """Replay the fixed R225 wallet fields after the pouch UI is ready."""

        with s.flow_lock:
            currency = getattr(s, "gameplay_currency_state", None)
        if not isinstance(currency, CurrencyChanged):
            return None
        snapshot = CurrencyChanged(
            max(0, int(currency.currency_type)),
            max(0, int(currency.amount)),
            tuple(max(0, int(value)) for value in currency.values),
            max(0, int(currency.delta)),
            False,
        )
        return ServerCommand(CURRENCY_CHANGED_COMMAND, snapshot, actor_id)

    def _send_town_rest_vitals(
            self, s: Session, state: PlayerInitializationState) -> None:
        """Publish town-rested health after the client finishes map setup.

        The initialization snapshot updates the server inventory and combat
        state, but the returning client can keep its old HUD health through a
        map handoff. ActorStatsUpdate is the live vital update the HUD consumes.
        """

        try:
            ruleset = self.static_database.gameplay_map_ruleset(
                state.gameplay_map
            )
        except (AttributeError, KeyError, OSError, ValueError):
            ruleset = (
                5
                if state.gameplay_map in {"a0200_kingscity", "b1200_hub"}
                else 1
            )
        if (
            int(ruleset) != 5
            and str(state.gameplay_map) not in LEGACY_HUB_MAPS
        ):
            return

        persisted_inventory = getattr(state.persisted_state, "inventory", None)
        previous_health = max(
            0,
            int(round(getattr(
                persisted_inventory, "health_points", state.maximum_health
            ))),
        )
        actor_id = (
            int(state.local_actor_id)
            if is_release225()
            else LOCAL_PLAYER_ACTOR_ID
        )
        maximum_health = max(1, int(state.maximum_health))
        maximum_resource = max(1, int(state.maximum_resource))
        with s.flow_lock:
            combat = s.gameplay_combat_state
            inventory = s.gameplay_inventory or state.inventory
        if combat is not None:
            with combat.lock:
                # The initialization snapshot has just recalculated these
                # maxima from the current equipment and effects. A combat
                # pool carried across a map handoff can still have the old
                # maximum, so town rest must replace both halves of each pool.
                health_pool = combat.player_health.setdefault(
                    actor_id, [maximum_health, maximum_health]
                )
                health_pool[0] = maximum_health
                health_pool[1] = maximum_health
                if int(combat.player_actor_id) == actor_id:
                    combat.player_current_health = maximum_health
                    combat.player_maximum_health = maximum_health
                resource_pool = combat.player_resource.setdefault(
                    actor_id,
                    [float(maximum_resource), float(maximum_resource)],
                )
                resource_pool[0] = float(maximum_resource)
                resource_pool[1] = float(maximum_resource)
        with s.flow_lock:
            if inventory is not None:
                inventory.health_points = float(maximum_health)
                inventory.secondary_resource = float(maximum_resource)
        s.send_reliable_ordered(
            encode_actor_stats_update_batch(
                ActorStatsUpdate(
                    maximum_health,
                    float(maximum_resource),
                ),
                actor_id=actor_id,
            ),
            track=True,
            label="town-rest-vitals",
        )
        # R225's HUD updates its current/max pair from Hit. ActorStatsUpdate
        # alone leaves the old map's current health visible after a transfer.
        update_tick = max(
            int(s.gameplay_chase_server_tick),
            int(s.gameplay_last_heal_server_tick) + 1,
        ) & 0xFFFFFFFF
        with s.flow_lock:
            s.gameplay_last_heal_server_tick = update_tick
        CharacterService._send_player_heal_transition(
            s,
            current_health=maximum_health,
            maximum_health=maximum_health,
            recovered=max(1, maximum_health - min(
                maximum_health, previous_health
            )),
            server_tick=update_tick,
            label="town-rest-health",
            show_combat_text=False,
        )

    def _load_initialization_world(
            self, s: Session,
            state: PlayerInitializationState) -> PlayerInitializationWorld:
        """Load map content, join or create the shared encounter state."""

        character = state.character
        gameplay_map = state.gameplay_map
        map_access = state.map_access
        # PropInfo is keyed to the concrete player actor for this map session,
        # even on hub maps that do not create a combat encounter.
        CharacterService._session_remote_actor_id(self, s)
        # Before anything reads the quest log (reveal flags, spawns, the
        # client's QuestLogInfo): event quests out of season are set aside.
        try:
            CharacterService._quest_park_out_of_season(self, s)
        except Exception as exc:
            print(
                f"[{GAMEPLAY_SERVICE_NAME}] parking out-of-season quests "
                f"failed: {type(exc).__name__}: {exc}"
            )
        active_event_flags = frozenset({
            *CharacterService._event_catalog(
                self
            ).active_event_flags(),
            *map_access.event_set_flags,
        })
        try:
            active_event_flags |= frozenset(
                CharacterService._quest_reveal_flags(self, s, gameplay_map)
            )
        except Exception:
            pass
        map_commands, exit_info = load_local_map_initialization(
            self.static_database_path,
            gameplay_map,
            active_event_flags=active_event_flags,
            # Register every map NPC before a map-local EventUpdate can
            # activate its scene set. The client owns event visibility; if a
            # gated NPC is first announced after that update, the client has
            # already reserved the row's actor id and rejects our NewNPC.
            include_inactive_event_sets=True,
            selected_map_difficulty=map_access.map_difficulty,
            selected_map_access_id=map_access.request_map_id,
        )
        event_bound_exit_guids = frozenset(
            bytes(definition.instance_guid)
            for definition in load_local_map_exits(
                self.static_database_path,
                gameplay_map,
                include_inactive_event_sets=True,
            )
            if int(getattr(definition, "event_set_row", -1)) >= 0
        )
        # Quest state is restored by this phase. Rebuild the authoritative
        # exits from the same reveal flags as the scene snapshot, rather than
        # retaining the earlier snapshot built before quest restoration.
        revealed_exits = tuple(
            definition
            for definition in load_local_map_exits(
                self.static_database_path, gameplay_map,
                active_event_flags=active_event_flags,
            )
            if definition.active and definition.destination_map_id
        )
        with s.flow_lock:
            s.gameplay_map_exits = tuple(filter_parallel_world_exits_for_access(
                self.static_database_path, gameplay_map, revealed_exits,
                selected_map_access_id=map_access.request_map_id,
                selected_map_difficulty=map_access.map_difficulty,
            ))
        native_exit_commands = tuple(
            command for command in map_commands
            if command.command_id == VARIATION_INFO_COMMAND
        )
        if native_exit_commands:
            print(
                f"[{GAMEPLAY_SERVICE_NAME}] explicit native exit creation on "
                f"{gameplay_map}: access={map_access.request_map_id!r}, "
                f"entities={sum(len(c.value.entries) for c in native_exit_commands)}"
            )
        boss_player_count = CharacterService._boss_encounter_player_count(
            self, s,
        )
        monster_encounter = load_local_monster_encounter(
            self.static_database_path,
            gameplay_map,
            monster_level=map_access.monster_level,
            scaling_difficulty=map_access.monster_scaling_difficulty,
            player_position=state.spawn_position,
            active_event_flags=active_event_flags,
            boss_player_count=boss_player_count,
        )
        if monster_encounter is None:
            # Some maps spawn every monster from a map-local event (arena
            # waves, boss phases). They still need a combat world to spawn
            # into once the event fires.
            monster_encounter = (
                CharacterService._map_event_encounter_fallback(
                    self.static_database_path, gameplay_map,
                    scaling_difficulty=map_access.monster_scaling_difficulty,
                    boss_player_count=boss_player_count,
                )
            )
        if monster_encounter is None and CharacterService._entering_battleground(
            self, s, gameplay_map
        ):
            # A battleground spawns no monsters, and "no monsters" otherwise
            # means "no combat state", which leaves the players unregistered
            # and every cast rejected. The arena needs the combat world even
            # though nothing in it is a monster.
            monster_encounter = load_local_player_only_encounter(
                self.static_database_path, gameplay_map
            )
            print(
                f"[{GAMEPLAY_SERVICE_NAME}] {gameplay_map} is a battleground "
                "with no monster population; using a player-only combat "
                "encounter"
            )
        if monster_encounter is None and bool(
            getattr(character, "admin_privileges", False)
        ):
            # Hubs normally have no combat world, so the client rejects
            # skill casts there. Give GM characters an empty player-only
            # combat state while keeping city monster spawns disabled.
            try:
                ruleset = self.static_database.gameplay_map_ruleset(gameplay_map)
            except (AttributeError, KeyError, OSError, ValueError):
                ruleset = 5 if gameplay_map in {"a0200_kingscity", "b1200_hub"} else 1
            if int(ruleset) == 5:
                monster_encounter = load_local_player_only_encounter(
                    self.static_database_path, gameplay_map
                )
        skill_book_ids = tuple(
            self.static_database.player_skill_manager_indices(
                character.class_id
            )
        )
        combat_state = None
        if monster_encounter is not None:
            server_player_actor_id = (
                CharacterService._session_remote_actor_id(self, s)
            )
            match_registry = getattr(self, "_pvp_matchmaking", None)
            match = (
                match_registry.match_for_character(
                    int(character.character_id)
                )
                if match_registry is not None
                and CharacterService._entering_battleground(
                    self, s, gameplay_map
                )
                else None
            )

            if match is not None:
                # Match entrants may both be inside world initialization at
                # once, so neither is discoverable through the ready-peer
                # presence list yet. Publish one combat state on the roster
                # under its lock and have both sessions register in that state.
                with match.lock:
                    combat_state = match.gameplay_combat_state
                if combat_state is None:
                    candidate = LocalCombatState(
                        monster_encounter,
                        player_actor_id=server_player_actor_id,
                        player_health=state.maximum_health,
                        player_current_health=max(
                            1, int(round(state.inventory.health_points))
                        ),
                        player_health_regeneration_fraction=(
                            state.health_regeneration_fraction
                        ),
                        player_health_regeneration_absolute=(
                            state.health_regeneration_absolute
                        ),
                        player_health_regeneration_interval=(
                            state.health_regeneration_interval
                        ),
                        player_maximum_resource=state.maximum_resource,
                        player_current_resource=float(
                            state.inventory.secondary_resource
                        ),
                        player_resource_regeneration_fraction=(
                            state.resource_regeneration_fraction
                        ),
                        player_resource_regeneration_absolute=(
                            state.resource_regeneration_absolute
                        ),
                        player_resource_regeneration_interval=(
                            state.resource_regeneration_interval
                        ),
                        player_resource_regeneration_delay=(
                            state.resource_regeneration_delay
                        ),
                        initially_active=False,
                    )
                    with match.lock:
                        if match.gameplay_combat_state is None:
                            match.gameplay_combat_state = candidate
                        combat_state = match.gameplay_combat_state

            def shared_combat_state():
                return next(
                    (
                        peer.gameplay_combat_state
                        for peer in self._active_gameplay_sessions(
                            map_id=gameplay_map,
                            excluding=s,
                            instance_of=s,
                        )
                        if (
                            peer.gameplay_combat_state is not None
                            and peer.gameplay_monster_encounter is not None
                        )
                    ),
                    None,
                )

            if combat_state is None:
                with self.gameplay_world_lock:
                    combat_state = shared_combat_state()
            if combat_state is None:
                candidate = LocalCombatState(
                    monster_encounter,
                    player_actor_id=server_player_actor_id,
                    player_health=state.maximum_health,
                    player_current_health=max(
                        1, int(round(state.inventory.health_points))
                    ),
                    player_health_regeneration_fraction=(
                        state.health_regeneration_fraction
                    ),
                    player_health_regeneration_absolute=(
                        state.health_regeneration_absolute
                    ),
                    player_health_regeneration_interval=(
                        state.health_regeneration_interval
                    ),
                    player_maximum_resource=state.maximum_resource,
                    player_current_resource=float(
                        state.inventory.secondary_resource
                    ),
                    player_resource_regeneration_fraction=(
                        state.resource_regeneration_fraction
                    ),
                    player_resource_regeneration_absolute=(
                        state.resource_regeneration_absolute
                    ),
                    player_resource_regeneration_interval=(
                        state.resource_regeneration_interval
                    ),
                    player_resource_regeneration_delay=(
                        state.resource_regeneration_delay
                    ),
                    initially_active=False,
                )
                # Construction performs database/cache work outside the world
                # registry lock. A second entrant may have published a shared
                # state meanwhile, so select it under one short recheck.
                with self.gameplay_world_lock:
                    combat_state = shared_combat_state() or candidate
            monster_encounter = combat_state.encounter
            with combat_state.lock:
                combat_state.register_player(
                    server_player_actor_id,
                    state.maximum_health,
                    current_health=max(
                        1, int(round(state.inventory.health_points))
                    ),
                    regeneration_fraction=(
                        state.health_regeneration_fraction
                    ),
                    regeneration_absolute=(
                        state.health_regeneration_absolute
                    ),
                    regeneration_interval=(
                        state.health_regeneration_interval
                    ),
                    maximum_resource=state.maximum_resource,
                    current_resource=float(
                        state.inventory.secondary_resource
                    ),
                    resource_regeneration_fraction=(
                        state.resource_regeneration_fraction
                    ),
                    resource_regeneration_absolute=(
                        state.resource_regeneration_absolute
                    ),
                    resource_regeneration_interval=(
                        state.resource_regeneration_interval
                    ),
                    resource_regeneration_delay=(
                        state.resource_regeneration_delay
                    ),
                )
        with self.gameplay_world_lock:
            peers_present = bool(self._active_gameplay_sessions(
                map_id=gameplay_map, excluding=s, instance_of=s,
            ))
        map_event_runtime = CharacterService._attach_map_event_runtime(
            self, s,
            map_id=gameplay_map,
            initial_flags=active_event_flags,
            monster_level=map_access.monster_level,
            scaling_difficulty=map_access.monster_scaling_difficulty,
            boss_player_count=(
                monster_encounter.boss_player_count
                if monster_encounter is not None else boss_player_count
            ),
            # Match entrants initialize concurrently, before either is a
            # presence-ready peer. Their instance key is the match's own
            # (pvp-match-<id>), so they always join one runtime -- like the
            # match's shared combat state -- instead of each starting one.
            fresh_instance=not peers_present and not (
                CharacterService._entering_battleground(self, s, gameplay_map)
            ),
        )
        CharacterService._quest_prepare_map(self, s)
        crafting_props = CharacterService._map_event_prop_info(s)
        if crafting_props is None:
            crafting_props = load_local_crafting_props(
                self.static_database_path,
                gameplay_map,
            )
        if map_event_runtime is not None and map_event_runtime.running:
            # A late joiner sees the exits, props and NPCs the instance's
            # events already revealed.
            with map_event_runtime.lock:
                runtime_flags = map_event_runtime.active_flags()
            try:
                reveal_flags = frozenset(
                    CharacterService._quest_reveal_flags(self, s, gameplay_map)
                )
            except Exception:
                reveal_flags = frozenset()
            map_commands, exit_info = load_local_map_initialization(
                self.static_database_path,
                gameplay_map,
                active_event_flags=active_event_flags | runtime_flags | reveal_flags,
                include_inactive_event_sets=True,
                selected_map_difficulty=map_access.map_difficulty,
                selected_map_access_id=map_access.request_map_id,
            )
            event_bound_exit_guids = frozenset(
                bytes(definition.instance_guid)
                for definition in load_local_map_exits(
                    self.static_database_path,
                    gameplay_map,
                    include_inactive_event_sets=True,
                )
                if int(getattr(definition, "event_set_row", -1)) >= 0
            )
            with s.flow_lock:
                late_join_exits = tuple(
                    definition
                    for definition in load_local_map_exits(
                        self.static_database_path,
                        gameplay_map,
                        active_event_flags=active_event_flags | runtime_flags | reveal_flags,
                    )
                    if definition.active and definition.destination_map_id
                )
                s.gameplay_map_exits = tuple(
                    definition
                    for definition in filter_parallel_world_exits_for_access(
                        self.static_database_path,
                        gameplay_map,
                        late_join_exits,
                        selected_map_access_id=map_access.request_map_id,
                    )
                )
        with s.flow_lock:
            old_chase_timer = s.gameplay_chase_timer
            old_projectile_timers = tuple(
                s.gameplay_projectile_timers.values()
            )
            # Track which event NPCs were sent in this map's initialization.
            try:
                from dso_server.protocol.player_init_protocol import (
                    NEW_NPC_COMMAND as _INIT_NEW_NPC,
                )
                s.gameplay_announced_npc_actor_ids = {
                    int(command.value.actor_id)
                    for command in map_commands
                    if getattr(command, "command_id", None) == _INIT_NEW_NPC
                }
            except Exception:
                s.gameplay_announced_npc_actor_ids = set()
            s.gameplay_projectile_timers.clear()
            s.gameplay_runtime_status_effects.clear()
            s.gameplay_victim_status_effect_instances.clear()
            s.gameplay_effect_cast_applications = {}
            s.gameplay_chase_generation += 1
            s.gameplay_chase_timer = None
            s.gameplay_chase_last_at = None
            s.gameplay_chase_server_tick = server_clock_tick()
            s.gameplay_monster_encounter = monster_encounter
            s.gameplay_combat_state = combat_state
            # A session can survive map transfers. Never validate the first
            # move on a new map against its previous map's coordinates.
            s.gameplay_last_move = None
            s.gameplay_move_budget = 0.0
            s.gameplay_movement_allowance = None
            s.gameplay_move_correction_at = 0.0
            s.gameplay_skill_book_ids = frozenset(skill_book_ids)
            s.gameplay_vicinity_announced = False
            s.gameplay_announced_monster_actor_ids.clear()
            s.gameplay_requested_actor_ids.clear()
            s.gameplay_monsters_spawned = False
            s.gameplay_spawned_monster_actor_ids.clear()
            s.gameplay_new_monster_sent_actor_ids.clear()
            s.gameplay_delivered_monster_positions.clear()
            s.gameplay_no_target_cast_streak = 0
            s.gameplay_last_monster_resync_at = 0.0
            s.gameplay_tower_beam_started_at = {}
            s.gameplay_summon_actor_ids.clear()
            s.gameplay_location_effect_ids.clear()
            s.gameplay_remote_visual_status_effects.clear()
        if old_chase_timer is not None:
            old_chase_timer.cancel()
        for projectile_timer in old_projectile_timers:
            projectile_timer.cancel()
        if map_event_runtime is not None and combat_state is not None:
            # Trigger volumes can fire while this first initialization is
            # constructing the combat state. If an event is already running,
            # materialize its gated actors now; the normal post-PlayerReady
            # pass below announces them after the initialization stream.
            with map_event_runtime.lock:
                running_event_sets = frozenset(
                    map_event_runtime.enabled_event_sets
                )
            CharacterService._spawn_event_monsters(
                self, map_event_runtime, (s,), running_event_sets
            )
        return PlayerInitializationWorld(
            map_commands=map_commands,
            exit_info=exit_info,
            crafting_props=crafting_props,
            monster_encounter=monster_encounter,
            skill_book_ids=skill_book_ids,
            combat_state=combat_state,
            event_bound_exit_guids=event_bound_exit_guids,
        )

    def _build_initialization_commands(
            self, s: Session, state: PlayerInitializationState,
            world: PlayerInitializationWorld) -> tuple:
        """Construct the client-supported command list and pin QuickSlots."""

        character = state.character
        persisted_state = state.persisted_state
        actor_id = state.local_actor_id
        now = datetime.now(timezone.utc)
        claims = (
            dict(persisted_state.timed_offer_purchases)
            if persisted_state is not None
            else {}
        )
        daily_day = pending_daily_login_day(claims, today=now.date())
        class_name = CLASS_NAMES[int(character.class_id)].lower()
        # Pending OCP bookings are shown when created through the live store
        # flow. Replaying them in every login/map bootstrap leaves stale
        # Important Message indicators on the character's first entry.
        notifications = ()
        if DAILY_LOGIN_REWARDS_ENABLED and daily_day is not None:
            notifications += (
                make_notification_entry(
                    6,
                    uuid.uuid5(
                        uuid.NAMESPACE_URL,
                        "dso-local-daily-login:"
                        + str(getattr(character, "character_id", 0))
                        + ":"
                        + now.date().isoformat(),
                    ).bytes,
                    (
                        0x0DB05EC2,
                        server_time() & 0xFFFFFFFF,
                        server_time() & 0xFFFFFFFF,
                    ),
                    {
                        "reward": daily_login_reward_group(
                            class_name, daily_day
                        ),
                        "dailyLoginCount": daily_day,
                        "rewardIndex": daily_day - 1,
                        "premiumReward": premium_daily_login_reward_group(
                            class_name, daily_day
                        ),
                    },
                ),
            )
        # Announce the active events.json entries once per login session.
        # They ride in the same NotificationCommand as the daily login popup;
        # see docs/EVENT_NOTIFICATIONS.md for the client contract.
        notifications += (
            CharacterService._event_notification_entries_for_session(
                self, s, character, now=now
            )
        )
        activity_days = []
        for key, sequence in sorted(claims.items()):
            if not key.startswith("activity-signin:"):
                continue
            try:
                calendar_date = datetime.strptime(
                    key.removeprefix("activity-signin:"), "%Y-%m-%d"
                ).date()
            except ValueError:
                continue
            activity_days.append(
                ActivitySigninDay(
                    (
                        calendar_date.year * 10000
                        + calendar_date.month * 100
                        + calendar_date.day,
                        0,
                        0xFFFFFFFF,
                        int(sequence),
                    )
                )
            )
        (
            event_update,
            event_progress_info,
            event_participation_info,
        ) = CharacterService._event_initialization_state(
            self,
            s,
            character,
            map_id=state.gameplay_map,
            map_access_group_id=state.map_access.access_group_id,
        )
        self._season_pass_daily_login(s)
        season_pass_state = CharacterService._season_pass_document(s)
        route_quick_slots = getattr(character, "route_quick_slots", None)
        route_map_handoff = bool(
            getattr(character, "route_map_handoff", False)
        )
        with s.flow_lock:
            s.gameplay_route_map_handoff = route_map_handoff
        if isinstance(s.gameplay_quick_slots, QuickSlotsInfo):
            quick_slots_info = copy.deepcopy(s.gameplay_quick_slots)
        elif isinstance(route_quick_slots, QuickSlotsInfo):
            quick_slots_info = copy.deepcopy(route_quick_slots)
        elif persisted_state is not None:
            quick_slots_info = copy.deepcopy(persisted_state.quick_slots)
        else:
            quick_slots_info = None
        if is_release225() and isinstance(quick_slots_info, QuickSlotsInfo):
            # Sanitize by ActionSlot index: entry 10 is the dedicated R225
            # MountSlot, while a mount in any other entry is invalid. The
            # initial batch carries the skill slots; an empty client echo is
            # corrected immediately by the QuickSlots command handler.
            empty_slot = QuickSlotInfo(0xFFFFFFFF, None)
            sanitized_bars = []
            discarded_unsupported_icons = []
            accepted_mounts = []
            for bar_index, quickbar in enumerate(quick_slots_info.quickbars):
                slots = list(quickbar)
                for index, slot in enumerate(slots):
                    if not release225_quickbar_slot_allowed(
                        self.static_database_path, slot, slot_index=index
                    ):
                        if slot.kind != 0xFFFFFFFF:
                            discarded_unsupported_icons.append(
                                (bar_index, index, str(slot.resource_id or ""))
                            )
                        slots[index] = empty_slot
                    elif (
                        index == 10
                        and slot.kind == 2
                        and slot.resource_id
                    ):
                        accepted_mounts.append(
                            (bar_index, str(slot.resource_id))
                        )
                sanitized_bars.append(tuple(slots))
            quick_slots_info = QuickSlotsInfo(tuple(sanitized_bars))
            with s.flow_lock:
                s.gameplay_quick_slots = quick_slots_info
            if discarded_unsupported_icons:
                print(
                    f"[{GAMEPLAY_SERVICE_NAME}] removed unsupported R225 "
                    "quickbar entries at "
                    + ", ".join(
                        f"bar {bar}:slot {slot}={resource_id}"
                        for bar, slot, resource_id
                        in discarded_unsupported_icons
                    )
                )
            if accepted_mounts:
                print(
                    f"[{GAMEPLAY_SERVICE_NAME}] restoring R225 MountSlot "
                    "entry 10: "
                    + ", ".join(
                        f"bar {bar}={resource_id}"
                        for bar, resource_id in accepted_mounts
                    )
                )
        saved_quickbar_skill_slots = getattr(
            character, "quickbar_skill_slots", None
        )
        if (
            is_release225()
            and isinstance(quick_slots_info, QuickSlotsInfo)
            and quick_slots_info.quickbars
        ):
            # R225 carries 10 action-slot skills (LMB, RMB, Tab, 1..7). Keep
            # them aligned with QuickSlotsInfo so its older snapshot cannot
            # overwrite recent bar edits during the map handoff.
            active_bar = quick_slots_info.quickbars[0]
            saved_quickbar_skill_slots = tuple(
                slot.resource_id
                if slot.kind == 0 and slot.resource_id else None
                for slot in active_bar[:10]
            )
        commands = list(build_local_player_init_commands(
            state.new_player,
            state.inventory,
            CharacterService._quest_decorate_map_commands(
                self, s, world.map_commands,
            ),
            exit_info=world.exit_info,
            event_bound_exit_guids=world.event_bound_exit_guids,
            actor_id=actor_id,
            player_level=max(1, int(character.level)),
            quest_log=CharacterService._quest_log_info(self, s),
            chapter_progress=CharacterService._quest_chapter_progress(self, s),
            timed_challenges=CharacterService._daily_challenge_initialization_info(self, s),
            item_customizations=load_skin_unlock_customizations(
                self.static_database_path,
                class_name=class_name,
            ),
            special_offer=(daily_login_offers(self.static_database_path, class_name)
                           if DAILY_LOGIN_REWARDS_ENABLED else None),
            skill_book_ids=world.skill_book_ids,
            skill_book=(
                None if is_release225() and route_map_handoff else
                skill_book_snapshot(
                    self.static_database_path,
                    character.class_id,
                    character.level,
                )
            ),
            include_skill_book_info=not is_release225(),
            quickbar_skill_slots=self.static_database.quickbar_skill_slots(
                character.class_id,
                character.level,
                saved_quickbar_skill_slots,
            ),
            quick_slots_info=quick_slots_info,
            active_mount_resource_id=(
                state.mount_ride.definition.stickerbook_resource_id
                if state.mount_ride is not None else None
            ),
            allowed_quickbar_sticker_ids=(
                tuple(
                    resource_id
                    for resource_id in s.gameplay_stickerbook_entries
                    if release225_quickbar_sticker_allowed(
                        self.static_database_path, resource_id
                    )
                )
                if is_release225() else None
            ),
            allowed_mount_slot_ids=(
                release225_mount_quickbar_resources(
                    self.static_database_path,
                    tuple(s.gameplay_stickerbook_entries),
                )
                if is_release225() else ()
            ),
            static_database_path=self.static_database_path,
            stickerbook_entries=tuple(
                s.gameplay_stickerbook_entries[key]
                for key in sorted(s.gameplay_stickerbook_entries)
            ),
            recipe_book=RecipeBookInfo(tuple(
                RecipeBookEntry(resource_id, resource_id)
                for resource_id in s.gameplay_recipe_book_resources
            )),
            # Replay earned progress and the original completion stamps.
            achievements=CharacterService._achievement_init_info(self, s),
            persistent_status_effects=(
                tuple(
                    s.gameplay_persistent_status_effects[key]
                    for key in sorted(
                        s.gameplay_persistent_status_effects
                    )
                )
                + tuple(
                    s.gameplay_item_set_effects[key]
                    for key in sorted(s.gameplay_item_set_effects)
                )
                + tuple(
                    s.gameplay_socket_effects[key]
                    for key in sorted(s.gameplay_socket_effects)
                )
            ),
            talent_categories=state.talent_categories,
            talent_category_points=state.talent_category_points,
            unlocked_skill_presets=(
                0 if is_release225() else state.unlocked_skill_presets
            ),
            prop_info=world.crafting_props,
            notifications=notifications,
            activity_signin_calendar=ActivitySigninCalendar(
                tuple(activity_days[-32:])
            ),
            membership_update=membership_update_from_expiry(
                state.membership_expires_at,
                membership_type=state.membership_type,
                active=state.membership_active,
            ),
            event_update=event_update,
            event_progress_info=event_progress_info,
            event_participation_info=event_participation_info,
            season_pass_info=SeasonPassRewardsInfoResult(
                int(season_pass_state["level"]),
                int(season_pass_state["experience"]),
                tuple(season_pass_state["pass_types"]),
                tuple(season_pass_state["claimed_awards"]),
            ),
            # Persisted incubations (services/seasonal_activities.py); also
            # records a 2026 recall returner from the previous save stamp.
            hatch_eggs_info=CharacterService._seasonal_initialization(
                self, s, persisted_state,
            ),
        ))
        # Restore obstacle collision before PlayerReady, alongside the quest
        # EventUpdate. Scene visibility alone does not open physical gates.
        obstacles = CharacterService._quest_obstacle_update(
            self, s, state.gameplay_map,
        )
        if obstacles.obstacles:
            commands = [
                ServerCommand(OBSTACLE_UPDATE_COMMAND, obstacles, actor_id)
                if command.command_id == OBSTACLE_UPDATE_COMMAND else command
                for command in commands
            ]
        with s.flow_lock:
            spender_state = s.gameplay_daily_challenges
            spender_progress = int(
                getattr(spender_state, "spender_progress", 0)
            )
        if spender_progress:
            timed_index = next(
                (index for index, command in enumerate(commands)
                 if command.command_id == TIMED_CHALLENGES_INFO_COMMAND),
                None,
            )
            if timed_index is not None:
                commands.insert(timed_index + 1, ServerCommand(
                    UPDATE_PROGRESS_TIER_SPENDER_CHALLENGES_COMMAND,
                    UpdateProgressTierSpenderChallenges(spender_progress),
                    0,
                ))
        # The generic initialization builder defaults to one bar. Restore the
        # character's purchased unlock count whenever they enter a map.
        saved_quickbar_info = getattr(
            s, "gameplay_quickbar_info", QuickbarInfo(1, 0)
        )
        commands = [
            replace(command, value=saved_quickbar_info)
            if command.command_id == QUICKBAR_INFO_COMMAND else command
            for command in commands
        ]
        quick_slots_snapshot = next(
            (
                command.value
                for command in commands
                if command.command_id == QUICK_SLOTS_INFO_COMMAND
            ),
            None,
        )
        if not isinstance(quick_slots_snapshot, QuickSlotsInfo):
            raise ValueError(
                "local initialization did not construct QuickSlotsInfo"
            )
        with s.flow_lock:
            s.gameplay_quick_slots = copy.deepcopy(quick_slots_snapshot)
            if is_release225():
                s.gameplay_quick_slots_init_echo_until = (
                    time.monotonic() + 15.0
                )
                s.gameplay_quick_slots_init_echo_pending_bars = set(
                    range(len(quick_slots_snapshot.quickbars))
                )
                s.gameplay_quick_slots_init_echo_correction_sent = False
        # In R225, QuickSlotsInfo is sent in the initial packet so the client
        # displays the skillbar and mount immediately without delay.
        return local_client_player_init_commands(commands)

    def _send_initialization_commands(
            self, s: Session, commands: tuple) -> bytes:
        """Encode and split the typed 0x85 initialization batch."""

        # Register map NPC actors in their own reliable-ordered frame before
        # the 0x85 batch creates them. Runtime and quest NPC spawns use this
        # same 0x84 -> NewNPC ordering; embedding ActorsEnterVicinity inside
        # player initialization can leave scene NPCs visible but unselectable.
        npc_actor_ids = tuple(
            int(command.value.actor_id)
            for command in commands
            if command.command_id == NEW_NPC_COMMAND
        )
        if npc_actor_ids:
            packet, _packet_bits = encode_actors_enter_vicinity_batch(
                ActorsEnterVicinityBatch(
                    ActorsEnterVicinity(npc_actor_ids),
                    actor_id=0,
                    commands=(),
                )
            )
            s.send_reliable_ordered(
                packet,
                track=True,
                label="local-initialization-npc-actor-vicinity",
            )
            commands = tuple(
                command for command in commands
                if command.command_id != ACTORS_ENTER_VICINITY_COMMAND
            )
        initialization, initialization_bits = encode_player_init_prefix(
            commands, include_terminator=True
        )
        s.send_reliable_ordered_split(
            initialization,
            total_bit_length=initialization_bits,
            track=True,
            label_prefix='local-player-initialization-split',
        )
        return initialization

    def _send_initialization_followups(
            self, s: Session, state: PlayerInitializationState) -> None:
        """Send the snapshots this client does not request after a handoff."""

        route_map_handoff = bool(
            getattr(state.character, "route_map_handoff", False)
        )
        # The initial StickerbookInfo precedes PlayerReady. On a cold login,
        # the native RebuildStickerbookUI handler (0x1401a17ce) ignores that
        # event while the collection widget is absent; its later Load builds
        # the default catalog. Publish the owned entries again after readiness
        # using the same UI refresh operation as a favorite change.
        with s.flow_lock:
            stickerbook_entries = tuple(
                s.gameplay_stickerbook_entries[key]
                for key in sorted(s.gameplay_stickerbook_entries)
            )
            quick_slots = copy.deepcopy(s.gameplay_quick_slots)
        # Newer profiles need the allocation-only refresh after PlayerReady.
        # R225 receives allocations with the original ItemInfo array so every
        # item has a primary slot during LocateItem; replaying the equipment
        # map would apply each equip twice.
        followup_commands = []
        with s.flow_lock:
            talent_category_points = tuple(
                s.gameplay_talent_category_points
            )
        if len(talent_category_points) == 4:
            group_xp = max(0, int(talent_category_points[2]))
            group_level = self.talent_database.progression_level(2, group_xp)
            followup_commands.append(ServerCommand(
                GROUP_XP_CHANGED_COMMAND,
                GroupXPChanged(
                    group_xp,
                    group_level,
                ),
                state.local_actor_id,
            ))
        # R225's NewPlayer schema has no keyed currency wallet. Publish a
        # complete wallet snapshot after PlayerReady so the currency pouch is
        # populated on first login and rebuilt map connections, including
        # explicit zeroes for currencies absent from a character's save.
        if is_release225():
            followup_commands.extend(
                self._game_currency_snapshot_commands(
                    s, state.local_actor_id
                )
            )
            legacy_currency = self._legacy_currency_snapshot_command(
                s, state.local_actor_id
            )
            if legacy_currency is not None:
                followup_commands.append(legacy_currency)
        if not is_release225():
            followup_commands.append(ServerCommand(
                INVENTORY_INFO_COMMAND,
                equipment_allocation_snapshot(state.inventory),
                state.local_actor_id,
            ))
        if isinstance(quick_slots, QuickSlotsInfo):
            # The client can discard the quickbar snapshot sent inside the
            # initial map batch while it is rebuilding its UI. Reapply the
            # server's persisted bars after PlayerReady so shortcuts (notably
            # the mount bound to O) survive map handoffs.
            followup_commands.append(ServerCommand(
                QUICK_SLOTS_INFO_COMMAND,
                quick_slots,
                state.local_actor_id,
            ))
            quickbar_info = getattr(s, "gameplay_quickbar_info", None)
            if isinstance(quickbar_info, QuickbarInfo):
                followup_commands.append(ServerCommand(
                    QUICKBAR_INFO_COMMAND,
                    quickbar_info,
                    state.local_actor_id,
                ))
        if is_release225():
            # Reapply allocations after PlayerReady. The first map batch can
            # arrive before the R225 inventory widgets finish rebuilding,
            # which otherwise leaves ammunition/essence items in their old
            # bag slots on the client until the next inventory action.
            followup_commands.append(ServerCommand(
                INVENTORY_INFO_COMMAND,
                equipment_allocation_snapshot(state.inventory),
                state.local_actor_id,
            ))
            from dso_server.gameplay.fighting_capability import (
                calculate_fighting_capability,
            )
            capability = calculate_fighting_capability(
                self.static_database_path,
                class_name=CLASS_NAMES.get(int(state.character.class_id), "mage"),
                level=max(1, int(state.character.level)),
                inventory=state.inventory,
                modifier_sources=CharacterService._active_skill_modifier_sources(s),
                pvp=bool(getattr(s, "gameplay_pvp_enabled", False)),
            )
            followup_commands.append(ServerCommand(
                FIGHTING_CAPABILITY_UPDATE_COMMAND,
                FightingCapability(capability),
                state.local_actor_id,
            ))
            with s.flow_lock:
                s.gameplay_fighting_capability = capability
        followup_commands.append(ServerCommand(
            STICKERBOOK_INFO_COMMAND,
            StickerbookInfo(2, stickerbook_entries),
            state.local_actor_id,
        ))
        CharacterService._send_stickerbook_commands(
            s,
            tuple(followup_commands),
            label="restore-player-ui-state",
        )
        if is_release225():
            # Replay currency, inventory and bar-lock state after the map UI
            # settles. The map transition also needs a current/max HP pair:
            # InventoryInfo and ActorStatsUpdate carry current HP only, while
            # R225's HUD learns the maximum from HitCommand.
            restore_to_full = False
            try:
                restore_to_full = (
                    int(self.static_database.gameplay_map_ruleset(
                        state.gameplay_map
                    )) == 5
                    or str(state.gameplay_map) in LEGACY_HUB_MAPS
                )
            except (AttributeError, KeyError, OSError, ValueError):
                restore_to_full = (
                    str(state.gameplay_map) in LEGACY_HUB_MAPS
                    or str(state.gameplay_map) in {
                        "a0200_kingscity", "b1200_hub"
                    }
                )
            persisted_inventory = getattr(
                state.persisted_state, "inventory", None
            )
            previous_health = max(
                0,
                int(round(getattr(
                    persisted_inventory,
                    "health_points",
                    state.inventory.health_points,
                ))),
            )
            player_vitals = (
                max(0, int(round(state.inventory.health_points))),
                max(1, int(state.maximum_health)),
                max(0.0, float(state.inventory.secondary_resource)),
                max(1, int(state.maximum_resource)),
                previous_health,
                bool(restore_to_full),
            )
            with s.flow_lock:
                old_ui_timer = getattr(
                    s, "gameplay_player_ui_refresh_timer", None
                )
                s.gameplay_player_ui_refresh_timer = None
                s.gameplay_player_ui_refresh_vitals = player_vitals
            if old_ui_timer is not None:
                old_ui_timer.cancel()
            ui_timer = threading.Timer(
                0.4,
                CharacterService._restore_initial_player_ui_after_load,
                args=(
                    self,
                    s,
                    int(state.local_actor_id),
                    str(state.gameplay_map),
                    equipment_allocation_snapshot(state.inventory),
                    player_vitals,
                ),
            )
            ui_timer.daemon = True
            with s.flow_lock:
                s.gameplay_player_ui_refresh_timer = ui_timer
            ui_timer.start()
        # Persisted egg incubations (services/seasonal_activities.py); the
        # init batch omits UserHatchEggsInfo for this client build.
        CharacterService._seasonal_send_initial_hatch_info(self, s)

        # Global PvP mode belongs to the character, not the socket.  Always
        # restore both values: after a character/map handoff, omitting the
        # false case can leave a client-side PvP nameplate/color from its
        # previous actor state visible until the user relogs.
        pvp_packet = encode_pvp_flag_response(
            PVPFlag(
                bool(s.gameplay_pvp_enabled),
                (server_time() // 40) & 0xFFFFFFFF,
            ),
            actor_id=state.local_actor_id,
        )
        s.send_reliable_ordered(
            pvp_packet,
            track=True,
            label="restore-pvp-flag",
        )

        # Ensure the client's GamePlayer +0x5e4 mirrors the restored career honor points.
        honor = int(getattr(s, "gameplay_honor_points", 0) or 0)
        s.send_reliable_ordered(
            encode_honor_points_changed(
                HonorPointsChanged(honor, state.local_actor_id)
            ),
            track=True,
            label="sync-initial-honor-points",
        )

        # Social membership is durable server state. The client does not
        # reliably request GroupStatus after a relog/map handoff, so without
        # these snapshots it can look groupless while the server correctly
        # rejects invitations as already grouped.
        character_id = getattr(state.character, "character_id", None)
        social_snapshots = []
        if (
            character_id is not None
            and self.social_store.guild_for(character_id) is not None
        ):
            social_snapshots.append(
                (
                    encode_guild_status(
                        self._guild_status_for(character_id)
                    ),
                    "initial-guild-status",
                )
            )
        elif (
            character_id is not None
            and self.social_store.ignored_for(character_id)
        ):
            # The guild snapshot above already carries IgnoredStatus; a
            # guildless character with ignores gets the list on its own.
            social_snapshots.append(
                (
                    CharacterService._ignored_status_packet(self, character_id),
                    "initial-ignored-status",
                )
            )
        if (
            character_id is not None
            and self.social_store.group_for(character_id) is not None
        ):
            social_snapshots.append(
                (
                    encode_group_status(
                        self._group_status_for(character_id)
                    ),
                    "initial-group-status",
                )
            )
        for social_packet, social_label in social_snapshots:
            s.send_reliable_ordered(
                social_packet,
                track=True,
                label=social_label,
            )
        # A complete TalentSelectionInfo snapshot restores every saved tree,
        # but this older client still initializes the skill-layout selector
        # to layout zero. Re-emit the same branch-3 activation used after a
        # live 0x0119 switch so a nonzero last-active layout remains selected
        # after relogging.
        if state.active_skill_preselection:
            activation, activation_bits = encode_server_command_batch(
                (
                    ServerCommand(
                        TALENT_SELECTION_INFO_COMMAND,
                        TalentSelectionInfo(
                            3,
                            preselection=state.active_skill_preselection,
                            selections=state.active_skill_selections,
                        ),
                        0,
                    ),
                ),
                include_terminator=True,
            )
            if activation_bits != len(activation) * 8:
                raise ValueError(
                    "skill-layout activation must be byte aligned"
                )
            s.send_reliable_ordered(
                activation,
                track=True,
                label="restore-active-skill-talent-preset",
            )

        with s.flow_lock:
            active_mercenary = str(s.gameplay_active_mercenary or "")
            restore_mercenary = bool(
                active_mercenary and s.gameplay_mercenary_restore_pending
            )
            if restore_mercenary and s.gameplay_combat_state is not None:
                s.gameplay_mercenary_restore_pending = False
            else:
                restore_mercenary = False
        if restore_mercenary:
            definition = load_sticker_definition(
                self.static_database_path, active_mercenary
            )
            if definition is not None and definition.kind == "mercenary":
                CharacterService._activate_mercenary(
                    self, s, definition, source="map transition restore"
                )

        if is_release225():
            # R225's initialization batch omits SkillBookInfo while its
            # SkillBook manager is being rebuilt. Restore the authoritative
            # class/level snapshot after PlayerReady and the active talent
            # layout so a map or party handoff cannot leave the skill list
            # empty or stale.
            CharacterService._send_stickerbook_commands(
                s,
                (ServerCommand(
                    SKILL_BOOK_INFO_COMMAND,
                    skill_book_snapshot(
                        self.static_database_path,
                        state.character.class_id,
                        state.character.level,
                        quick_slots=quick_slots,
                    ),
                    state.local_actor_id,
                ),),
                label="restore-skill-book-after-map-handoff",
            )

    def _restore_initial_player_ui_after_load(
            self, s: Session, actor_id: int, map_id: str,
            inventory_snapshot: InventoryInfo,
            player_vitals: tuple[float | int | bool, ...] | None = None) -> None:
        """Restore currency and inventory after the map UI finishes loading."""

        if not self.is_session_current(s):
            return
        with s.flow_lock:
            s.gameplay_player_ui_refresh_timer = None
            if (
                not s.gameplay_presence_ready
                or s.gameplay_map != map_id
                or int(s.gameplay_remote_actor_id or 0) != actor_id
            ):
                return
            if player_vitals is None:
                player_vitals = getattr(
                    s, "gameplay_player_ui_refresh_vitals", None
                )
            s.gameplay_player_ui_refresh_vitals = None
        character = s.gameplay_character
        if character is None:
            return
        commands = []
        commands.extend(
            self._game_currency_snapshot_commands(s, actor_id)
        )
        legacy_currency = self._legacy_currency_snapshot_command(
            s, actor_id
        )
        if legacy_currency is not None:
            commands.append(legacy_currency)
        commands.append(ServerCommand(
            INVENTORY_INFO_COMMAND,
            equipment_allocation_snapshot(inventory_snapshot),
            actor_id,
        ))
        with s.flow_lock:
            quick_slots = copy.deepcopy(s.gameplay_quick_slots)
            quickbar_info = copy.deepcopy(s.gameplay_quickbar_info)
        if isinstance(quick_slots, QuickSlotsInfo):
            commands.append(ServerCommand(
                QUICK_SLOTS_INFO_COMMAND,
                quick_slots,
                actor_id,
            ))
        if isinstance(quickbar_info, QuickbarInfo):
            commands.append(ServerCommand(
                QUICKBAR_INFO_COMMAND,
                quickbar_info,
                actor_id,
            ))
        CharacterService._send_stickerbook_commands(
            s, tuple(commands), label="late-restore-player-ui-state"
        )
        if player_vitals is not None:
            (
                fallback_current_health,
                fallback_maximum_health,
                fallback_current_resource,
                fallback_maximum_resource,
                previous_health,
                restore_to_full,
            ) = player_vitals
            with s.flow_lock:
                if (
                    not s.connected
                    or not s.gameplay_presence_ready
                    or s.gameplay_map != map_id
                    or int(s.gameplay_remote_actor_id or 0) != actor_id
                    or s.gameplay_inventory is None
                ):
                    return
                combat = s.gameplay_combat_state
                inventory = s.gameplay_inventory
                current_health = max(0, int(fallback_current_health))
                maximum_health = max(1, int(fallback_maximum_health))
                current_resource = max(0.0, float(fallback_current_resource))
                maximum_resource = max(1, int(fallback_maximum_resource))
            if combat is not None:
                with combat.lock:
                    pool = combat.player_health.get(actor_id)
                    if pool is None:
                        pool = [current_health, maximum_health]
                        combat.player_health[actor_id] = pool
                    if restore_to_full:
                        pool[1] = maximum_health
                    else:
                        maximum_health = max(1, int(pool[1]))
                    current_health = (
                        maximum_health if restore_to_full
                        else min(maximum_health, max(0, int(pool[0])))
                    )
                    pool[0] = current_health
                    if int(combat.player_actor_id) == actor_id:
                        combat.player_current_health = current_health
                        if restore_to_full:
                            combat.player_maximum_health = maximum_health
                    resource_pool = combat.player_resource.get(actor_id)
                    if resource_pool is None:
                        resource_pool = [
                            float(current_resource), float(maximum_resource)
                        ]
                        combat.player_resource[actor_id] = resource_pool
                    if restore_to_full:
                        resource_pool[1] = float(maximum_resource)
                    else:
                        maximum_resource = max(1, int(resource_pool[1]))
                    current_resource = (
                        float(maximum_resource) if restore_to_full
                        else min(
                            float(maximum_resource),
                            max(0.0, float(resource_pool[0])),
                        )
                    )
                    resource_pool[0] = float(current_resource)
            with s.flow_lock:
                if s.gameplay_inventory is not inventory:
                    return
                inventory.health_points = float(current_health)
                inventory.secondary_resource = float(current_resource)
            s.send_reliable_ordered(
                encode_actor_stats_update_batch(
                    ActorStatsUpdate(current_health, float(current_resource)),
                    actor_id=actor_id,
                ),
                track=True,
                label="late-player-vitals",
            )
            if restore_to_full:
                update_tick = max(
                    int(s.gameplay_chase_server_tick),
                    int(s.gameplay_last_heal_server_tick) + 1,
                ) & 0xFFFFFFFF
                with s.flow_lock:
                    s.gameplay_last_heal_server_tick = update_tick
                CharacterService._send_player_heal_transition(
                    s,
                    current_health=current_health,
                    maximum_health=maximum_health,
                    recovered=max(1, maximum_health - min(
                        maximum_health, int(previous_health)
                    )),
                    server_tick=update_tick,
                    label="late-town-rest-health",
                    show_combat_text=False,
                )
            else:
                CharacterService._send_player_vitals_snapshot(
                    s,
                    current_health=current_health,
                    maximum_health=maximum_health,
                    label="late-map-vitals-sync",
                )

    def _refresh_local_equipment_skins_after_model_load(
            self, s: Session, actor_id: int, map_id: str,
            inventory) -> None:
        """Trigger R225's local item skin update after the actor is ready."""

        if not self.is_session_current(s):
            return
        with s.flow_lock:
            if (
                not s.gameplay_presence_ready
                or s.gameplay_map != map_id
                or int(s.gameplay_remote_actor_id or 0) != actor_id
            ):
                return
        items = {int(item.item_id): item for item in inventory.items}
        refreshed = 0
        for item_id in inventory.equipment_slots:
            item = items.get(int(item_id))
            if item is None or not bool(item.field_3e):
                continue
            for render_skins in (False, True):
                update = copy.deepcopy(item)
                update.field_3e = render_skins
                packet, _bits = encode_item_info_response(
                    update, actor_id=actor_id
                )
                s.send_reliable_ordered(
                    packet,
                    track=True,
                    label="local-player-equipment-skin-refresh",
                )
            refreshed += 1
        print(
            f"[{GAMEPLAY_SERVICE_NAME}] applied R225 equipment skin refresh "
            f"for actor {actor_id}: refreshed={refreshed}, "
            f"equipment={len(inventory.equipment_slots)}"
        )

    @staticmethod
    def _log_initialization_summary(
            s: Session, state: PlayerInitializationState,
            world: PlayerInitializationWorld, commands: tuple,
            initialization: bytes) -> None:
        """Report what the finished initialization batch carried."""

        monster_encounter = world.monster_encounter
        monster_population = (
            "0"
            if monster_encounter is None
            else (
                f"{len(monster_encounter.actor_ids)} "
                f"(fixed={monster_encounter.fixed_monster_count}, "
                f"spawn_area={monster_encounter.spawn_area_monster_count}, "
                f"density_target="
                f"{monster_encounter.spawn_area_target_count})"
            )
        )
        map_access = state.map_access
        timed_challenges = next(
            (command.value for command in commands
             if command.command_id == TIMED_CHALLENGES_INFO_COMMAND),
            None,
        )
        timed_challenge_counts = (
            "missing"
            if timed_challenges is None
            else (
                f"daily={len(timed_challenges.daily)}, "
                f"bonus={len(timed_challenges.weekly)}, "
                f"spender={len(timed_challenges.monthly)}"
            )
        )
        print(
            f"[{GAMEPLAY_SERVICE_NAME}] sent complete typed 0x85 player "
            f"initialization ({len(commands)} client-supported commands, "
            f"{len(initialization)} bytes, timed-challenges: "
            f"{timed_challenge_counts}), including InventoryInfo, "
            f"QuickSlots, QuickbarInfo, map entities and PlayerReady "
            f"for actor {state.local_actor_id} "
            f"(template row {state.template_row_index}, "
            f"spawn={state.spawn_position}, "
            f"unlocked_maps={len(state.unlocked_travel_maps)}, "
            f"stickerbook={len(s.gameplay_stickerbook_entries)}, "
            f"difficulty={map_access.map_difficulty}/"
            f"{map_access.scaling_difficulty}, "
            f"monster_level={map_access.monster_level}, "
            f"monsters={monster_population})"
        )
