"""Logout and authoritative map-transition service.

``LogoutCommand`` (0x0063) distinguishes switch-character from full logout.
In a hub (ruleset 5) the requested action happens at once. Anywhere else it
happens after a countdown of :data:`LOGOUT_COUNTDOWN_SECONDS` that hits on the
player cancel. The P-key Urban Area Teleportation likewise has an interruptible
channel, using the authored status effect and duration when available.
"""

from __future__ import annotations

import os
import re
import time
from dataclasses import dataclass, field, replace
from pathlib import Path
import sqlite3
from dso_server.persistence.static_schema_compat import read_only_connection

from dso_server.runtime.context import *
from dso_server.runtime import progression_queue
from dso_server.runtime.transport import Session
from dso_server.protocol.gameplay_protocol import (
    PLAYER_LOGOUT_INFO_COMMAND,
    encode_player_logout_info,
)
from dso_server.gameplay.map_event_state import map_key
from dso_server.gameplay.map_unlocks import FULL_MOON_BLOODMOON_MAP_PREFIX
from dso_server.gameplay.map_difficulty_state import (
    MapEntryKey,
    is_concrete_map_access,
    is_secret_lair_access,
    map_entry_requirements,
    map_teleport_access_group_override,
)
from dso_server.gameplay.quest_content import QUEST_STATE_ACCEPTED, active_tasks
from dso_server.gameplay.status_modifier_runtime import (
    evaluate_active_status_modifiers,
    load_status_modifier_catalog,
)
from dso_server.services.map_events import _PARALLEL_WORLD_TIERED_EXIT_MAPS


LOGOUT_COUNTDOWN_SECONDS = 10.0
HOME_TELEPORT_DEFAULT_DURATION = 6.0
HOME_TELEPORT_STATUS_EFFECT_ID = 656
GROUP_SECRET_LAIR_ROUTE_TTL_SECONDS = 120.0


@dataclass
class _GroupSecretLairRoute:
    """A short-lived destination reservation while a party enters a lair."""

    group_id: int
    source_map_id: str
    request_map_id: str
    scaling_difficulty: int
    expected_character_ids: set[int]
    expires_at: float
    in_flight: dict[int, int] = field(default_factory=dict)
    arrived_character_ids: set[int] = field(default_factory=set)


def _reserve_group_secret_lair_route(
    server, session: Session, request_map_id: str, scaling_difficulty: int,
) -> tuple[str, int, _GroupSecretLairRoute | None]:
    """Make concurrent members of one group use the same Secret Lair roll."""

    request_map_id = str(request_map_id)
    scaling_difficulty = max(0, int(scaling_difficulty))
    character = getattr(session, "gameplay_character", None)
    store = getattr(server, "social_store", None)
    if character is None or store is None:
        return request_map_id, scaling_difficulty, None
    original_access = resolve_map_access(
        server.static_database_path,
        request_map_id,
        player_level=max(1, int(getattr(character, "level", 1))),
        scaling_difficulty=scaling_difficulty,
    )
    if not is_secret_lair_access(original_access):
        return request_map_id, scaling_difficulty, None
    group = store.group_for(int(character.character_id))
    if group is None or len(group.members) < 2:
        return request_map_id, scaling_difficulty, None

    source_map_id = str(getattr(session, "gameplay_map", "") or "").casefold()
    if not source_map_id:
        return request_map_id, scaling_difficulty, None
    key = (int(group.group_id), source_map_id)
    now = time.monotonic()
    lock = getattr(server, "gameplay_world_lock", None)
    if lock is None:
        return request_map_id, scaling_difficulty, None

    with lock:
        routes = getattr(server, "_group_secret_lair_routes", None)
        if routes is None:
            routes = {}
            server._group_secret_lair_routes = routes
        for stale_key, stale_route in tuple(routes.items()):
            if stale_route.expires_at <= now:
                routes.pop(stale_key, None)

        route = routes.get(key)
        if route is None:
            expected = {int(character.character_id)}
            for peer in tuple(getattr(server, "sessions", {}).values()):
                peer_character = getattr(peer, "gameplay_character", None)
                if (
                    peer is session
                    or peer_character is None
                    or not getattr(peer, "connected", False)
                    or not getattr(peer, "gameplay_mode", False)
                    or getattr(peer, "gameplay_presence_departed", False)
                    or getattr(peer, "gameplay_exit_transition_started", False)
                    or str(getattr(peer, "gameplay_map", "") or "").casefold()
                    != source_map_id
                ):
                    continue
                peer_group = store.group_for(int(peer_character.character_id))
                if peer_group is not None and int(peer_group.group_id) == key[0]:
                    expected.add(int(peer_character.character_id))
            if len(expected) < 2:
                return request_map_id, scaling_difficulty, None
            route = _GroupSecretLairRoute(
                key[0],
                source_map_id,
                request_map_id,
                scaling_difficulty,
                expected,
                now + GROUP_SECRET_LAIR_ROUTE_TTL_SECONDS,
            )
            routes[key] = route

        character_id = int(character.character_id)
        route.expected_character_ids.add(character_id)
        route.in_flight[character_id] = route.in_flight.get(character_id, 0) + 1
        route.expires_at = now + GROUP_SECRET_LAIR_ROUTE_TTL_SECONDS
        if route.request_map_id.casefold() != request_map_id.casefold():
            print(
                f"[{GAMEPLAY_SERVICE_NAME}] group {route.group_id} shares "
                f"Secret Lair destination {route.request_map_id!r}; "
                f"overriding {request_map_id!r} for character {character_id}"
            )
        return route.request_map_id, route.scaling_difficulty, route


def _finish_group_secret_lair_route(
    server, session: Session, route: _GroupSecretLairRoute | None, *,
    started: bool,
) -> None:
    """Retire a party route after a transfer succeeds or fails."""

    if route is None:
        return
    character = getattr(session, "gameplay_character", None)
    if character is None:
        return
    lock = getattr(server, "gameplay_world_lock", None)
    if lock is None:
        return
    key = (route.group_id, route.source_map_id)
    with lock:
        routes = getattr(server, "_group_secret_lair_routes", None)
        if not routes or routes.get(key) is not route:
            return
        character_id = int(character.character_id)
        pending = route.in_flight.get(character_id, 0)
        if pending <= 1:
            route.in_flight.pop(character_id, None)
        else:
            route.in_flight[character_id] = pending - 1
        if started:
            route.arrived_character_ids.add(character_id)
        if (
            not route.arrived_character_ids
            and not route.in_flight
        ) or (
            route.expected_character_ids <= route.arrived_character_ids
            and not route.in_flight
        ):
            routes.pop(key, None)


def _load_home_teleport_config(database_path: str) -> tuple[int, float]:
    """Read the client's authored home-teleport effect and cast duration."""
    try:
        with sqlite3.connect(
            f"file:{Path(database_path).resolve().as_posix()}?mode=ro", uri=True
        ) as database:
            row = database.execute(
                "SELECT rowid - 1, COALESCE(StatusEffectDuration, 6.0) "
                "FROM _Template_StatusEffect WHERE Id='hometeleport' LIMIT 1"
            ).fetchone()
            if row is not None:
                return int(row[0]), float(row[1] or HOME_TELEPORT_DEFAULT_DURATION)
    except Exception:
        pass
    return HOME_TELEPORT_STATUS_EFFECT_ID, HOME_TELEPORT_DEFAULT_DURATION

# This regional route can report the client's current f4102 map as ExitURL
# while the selected MapId or server route points at the hub.
_LEGACY_EXIT_URL_REDIRECTS = {
    ("f4102_dun", "f4102_exit_to_f4100"): ("f4100_hub", "f4102_dun"),
}

NEW_MOON_CITY_MAP_ID = "e_newmoon_blakborg_city_dun"
NEW_MOON_REALM_MAP_IDS = frozenset({
    "e_newmoon_blakborg_white_dun",
    "e_newmoon_blakborg_black_dun",
})
NEW_MOON_PORTAL_SCROLL_TEMPLATE_ID = "e_new_01_scroll_fairy_fire_buff_01"


_KEYED_MAP_EXIT_ROUTES = {
    ("c2302_dun", "c2303_dun"): (
        "exit_key_lock", "key_from_c2302_to_c2303",
    ),
    ("f4101_pve", "f4100_hub"): (
        "exit_key_lock", "key_from_f4101_to_f4100",
    ),
    ("f4102_dun", "f4201_pve"): (
        "exit_key_lock", "key_from_f4102_to_f4201",
    ),
    ("f4201_pve", "f4202_dun"): (
        "exit_key_lock", "key_from_f4201_to_f4202",
    ),
    ("pw028_gleaming_mountains_01_dun", "f4201_pve"): (
        "exit_key_lock", "key_from_f4102_to_f4201",
    ),
    ("g0004_corrupted_jungle_01_pve", "g0005_temple_ice_01_dun"): (
        "g0004_exit_to_g0005", "key_from_g0004_to_g0005",
    ),
    ("g0004_corrupted_jungle_01_pve", "g0006_temple_water_01_dun"): (
        "g0004_exit_to_g0006", "key_from_g0004_to_g0006",
    ),
    ("g0004_corrupted_jungle_01_pve", "g0007_temple_fire_01_dun"): (
        "g0004_exit_to_g0007", "key_from_g0004_to_g0007",
    ),
    ("g0004_corrupted_jungle_01_pve", "g0009_templecity_01_pve"): (
        "g0004_exit_to_g0009", "key_from_g0004_to_g0009",
    ),
    ("g0009_templecity_01_pve", "g0010_temple_life_01_dun"): (
        "g0009_exit_to_g0010", "key_from_g0009_to_g0010",
    ),
    ("g0009_templecity_01_pve", "g0011_temple_death_01_dun"): (
        "g0009_exit_to_g0011", "key_from_g0009_to_g0011",
    ),
}


def _charge_after_armed_travel_item(requirements, template_id: str):
    """Drop the ration the armed travel item already paid for.

    A scaling MapConfig's ``TeleportKeyId`` is the access window's total
    price for that difficulty, travel item included.  The armed one is
    consumed before this list is charged, so its template is billed for the
    remainder only.
    """

    return tuple(
        discounted
        for discounted in (
            replace(requirement, amount=requirement.amount - 1)
            if requirement.template_id == template_id else requirement
            for requirement in requirements
        )
        if discounted.amount > 0
    )


class MapTransitionService:
    """Validate map exits/travel and coordinate the local server handoff."""

    def _artaya_clearing_shortcut(self, s: Session, gameplay_map: str):
        """Return the matching Artaya access while its discovery task is active.

        The authored route to Artaya winds through a difficulty-tiered branch
        maze. During the specific "Find Artaya's Clearing" objective, any
        Twisted Woods exit can serve as a temporary direct route to the quest
        map. Normal routing resumes as soon as that objective is complete.
        """
        raw_source = str(gameplay_map or "").strip().casefold()
        source = map_key(raw_source)
        if not (
            source == "pw208_rangervillage_dun"
            or raw_source.startswith("pw208_rangervillage_dun_")
            or raw_source.startswith("pw208_lost_woods_dun_")
        ):
            return None

        quest_log = getattr(s, "gameplay_quest_log", None) or {}
        catalog = CharacterService._quest_catalog(self)
        route_objectives = {
            # Find Artaya's Clearing (the task's map target is Flute).
            "pw208-lost-woods-02-n": {
                "pw208-lost-woods-02-explore-01",
            },
            # Nerina's follow-up asks for a clear on the same Flute map.
            "pw208-lost-woods-03-n": {
                "pw208-lost-woods-03-clear-01",
            },
        }
        route_is_active = False
        for quest_id, task_titles in route_objectives.items():
            quest = catalog.quest(quest_id)
            progress = next((
                state
                for key, state in quest_log.items()
                if str(key).casefold() == quest_id
            ), None)
            if (
                quest is None
                or progress is None
                or progress.state != QUEST_STATE_ACCEPTED
            ):
                continue
            if any(
                task.title.casefold() in task_titles
                and any(
                    map_key(map_id) == "pw208_lost_woods_flute_dun"
                    for map_id in task.maps
                )
                for task in active_tasks(quest, progress)
            ):
                route_is_active = True
                break
        if not route_is_active:
            return None

        difficulty = max(
            0, int(getattr(s, "gameplay_map_difficulty", 0) or 0),
        )
        with connect_with_legacy_maps(
            f"file:{Path(self.static_database_path).resolve().as_posix()}?mode=ro",
            uri=True,
        ) as database:
            rows = database.execute(
                "SELECT Id, Difficulty FROM _Template_MapAccessGroup "
                "WHERE AccessGroup='pw208_lost_woods_flute_dun'",
            ).fetchall()
        if not rows:
            return None
        return min(
            rows,
            key=lambda row: (
                abs(int(row[1] or 0) - difficulty), int(row[1] or 0),
            ),
        )[0]

    def _nerina_talk_destination(self, s: Session, gameplay_map: str):
        """Return Nerina's map access while her Twisted Woods talk is active."""
        if map_key(gameplay_map) != "pw208_lost_woods_flute_dun":
            return None

        quest_id = "pw208-lost-woods-02-n"
        quest = CharacterService._quest_catalog(self).quest(quest_id)
        progress = next((
            state
            for key, state in (
                getattr(s, "gameplay_quest_log", None) or {}
            ).items()
            if str(key).casefold() == quest_id
        ), None)
        if (
            quest is None
            or progress is None
            or progress.state != QUEST_STATE_ACCEPTED
            or not any(
                task.title.casefold() == "pw208-lost-woods-02-talk-01"
                and task.task_type.casefold() == "talktask"
                for task in active_tasks(quest, progress)
            )
        ):
            return None

        difficulty = max(
            0, int(getattr(s, "gameplay_map_difficulty", 0) or 0),
        )
        with connect_with_legacy_maps(
            f"file:{Path(self.static_database_path).resolve().as_posix()}?mode=ro",
            uri=True,
        ) as database:
            rows = database.execute(
                "SELECT Id, Difficulty FROM _Template_MapAccessGroup "
                "WHERE AccessGroup='pw208_lost_woods_clearing_dun'",
            ).fetchall()
        if not rows:
            return None
        return min(
            rows,
            key=lambda row: (
                abs(int(row[1] or 0) - difficulty), int(row[1] or 0),
            ),
        )[0]

    def _handle_logout(self, s: Session, payload: bytes) -> None:
        try:
            request = decode_logout(payload)
        except ValueError as exc:
            print(
                f"[{GAMEPLAY_SERVICE_NAME}] rejected malformed "
                f"LogoutCommand: {exc}"
            )
            return

        # field_20 is the client's cancel action; field_21 distinguishes
        # returning to character selection from exiting the game.
        if request.field_20:
            self._cancel_pending_logout(s, "cancelled by the player")
            return

        gameplay_map = str(s.gameplay_map or "")
        try:
            ruleset = (
                self.static_database.gameplay_map_ruleset(gameplay_map)
                if self.static_database is not None
                else 5
                if gameplay_map in {"a0200_kingscity", "b1200_hub"}
                else 1
            )
        except (OSError, ValueError) as exc:
            action_desc = "logout" if request.field_21 else "switch-character"
            print(
                f"[{GAMEPLAY_SERVICE_NAME}] rejected {action_desc} "
                f"request: cannot classify map {gameplay_map!r}: {exc}"
            )
            return
        with s.flow_lock:
            if s.gameplay_exit_transition_started:
                return
            pending = getattr(s, "gameplay_logout_timer", None)
        action_name = "logout" if request.field_21 else "switch-character"
        if pending is not None:
            print(
                f"[{GAMEPLAY_SERVICE_NAME}] {action_name} already counting "
                f"down on {gameplay_map!r}; repeated request ignored"
            )
            return
        if ruleset == 5:
            if request.field_21:
                self._logout_player(s, request, reason="hub")
            else:
                self._switch_character(s, request, reason="hub")
            return

        # Outside a hub either action waits through the countdown. Damage does
        # not interrupt it; the player can still cancel manually. The R225
        # client does not register PlayerLogoutInfo, but the server-side delay
        # still applies.
        with s.flow_lock:
            generation = int(getattr(s, "gameplay_logout_generation", 0)) + 1
            s.gameplay_logout_generation = generation
            s.gameplay_client_command_state[0x0063] = request
            timer = s.gameplay_deadline_timer(
                LOGOUT_COUNTDOWN_SECONDS,
                self._complete_delayed_logout,
                args=(s, generation, request),
            )
            timer.daemon = True
            s.gameplay_logout_timer = timer
        timer.start()
        CharacterService._accept_gameplay_state_command(s, 0x0063)
        if PLAYER_LOGOUT_INFO_COMMAND != 0xFFFF:
            packet, packet_bits = encode_player_logout_info(
                int(LOGOUT_COUNTDOWN_SECONDS)
            )
            s.send_reliable_ordered(
                (packet, packet_bits), track=True, label="logout-countdown",
            )
        print(
            f"[{GAMEPLAY_SERVICE_NAME}] {action_name} on {gameplay_map!r} "
            f"(ruleset {ruleset}) in {LOGOUT_COUNTDOWN_SECONDS:.0f} s unless "
            "the player is attacked"
        )

    def _complete_delayed_logout(
            self, s: Session, generation: int, request) -> None:
        with s.flow_lock:
            if (
                int(getattr(s, "gameplay_logout_generation", 0)) != generation
                or getattr(s, "gameplay_logout_timer", None) is None
            ):
                return
            s.gameplay_logout_timer = None
        if not s.connected:
            return
        try:
            current = self.is_session_current(s)
        except Exception:
            current = True
        if not current:
            return
        progression_queue.wait_for_session(s)
        CharacterService._flush_monster_kill_progress(self, s)
        if request.field_21:
            self._logout_player(s, request, reason="countdown elapsed")
        else:
            self._switch_character(s, request, reason="countdown elapsed")

    @staticmethod
    def _cancel_pending_logout(s: Session, reason: str) -> bool:
        """Stop a running logout countdown; returns whether one ran."""

        with s.flow_lock:
            timer = getattr(s, "gameplay_logout_timer", None)
            if timer is None:
                return False
            s.gameplay_logout_timer = None
            s.gameplay_logout_generation = (
                int(getattr(s, "gameplay_logout_generation", 0)) + 1
            )
        timer.cancel()
        if PLAYER_LOGOUT_INFO_COMMAND != 0xFFFF:
            packet, packet_bits = encode_player_logout_info(0)
            s.send_reliable_ordered(
                (packet, packet_bits), track=True, label="logout-cancelled",
            )
        print(
            f"[{GAMEPLAY_SERVICE_NAME}] logout countdown "
            f"cancelled: {reason}"
        )
        return True

    @staticmethod
    def _cancel_home_teleport(s: Session, reason: str = "disturbed") -> bool:
        """Cancel an in-progress P-key teleport channel and remove its effect."""
        with s.flow_lock:
            state = getattr(s, "gameplay_home_teleport_state", None)
            if state is None:
                return False
            s.gameplay_home_teleport_state = None
            timer_key = state.get("timer_key")
            timer = (
                s.gameplay_projectile_timers.pop(timer_key, None)
                if timer_key else None
            )
            entry = state.get("entry")
            server_tick = (
                getattr(s, "gameplay_chase_server_tick", 0) & 0xFFFFFFFF
            )
        if timer is not None:
            timer.cancel()
        if entry is not None and s.connected:
            cleanup = CharacterService._consumable_cleanup_entry(
                entry, server_tick=server_tick
            )
            s.send_reliable_ordered(
                encode_status_effect_batch(
                    StatusEffect(clear_existing=False, entries=(cleanup,)),
                    actor_id=CharacterService._inventory_actor_id(s),
                ),
                track=True,
                label="home-teleport-cancel",
            )
        print(
            f"[{GAMEPLAY_SERVICE_NAME}] home teleport channeling "
            f"cancelled: {reason}"
        )
        return True

    def _start_home_teleport(
        self,
        s: Session,
        *,
        target_map_id: str,
        spawn_position,
        difficulty: int = 0,
        command_id: int = 0x0061,
    ) -> None:
        """Start the interruptible Urban Area Teleportation cast (P key)."""
        with s.flow_lock:
            active = getattr(s, "gameplay_home_teleport_state", None)
            if active is not None and (
                str(active.get("target_map_id", "")).casefold()
                == str(target_map_id).casefold()
                and int(active.get("difficulty", -1)) == int(difficulty)
            ):
                # The client repeats this TravelCommand while the talent's
                # teleport cast is active. Restarting here continually removes
                # and reapplies hometeleport, preventing its start animation
                # and six-second channel from ever finishing.
                CharacterService._accept_gameplay_state_command(
                    s, command_id
                )
                return
            if getattr(s, "gameplay_exit_transition_started", False):
                return
        if active is not None:
            CharacterService._cancel_home_teleport(s, "re-triggered")
        # End an existing ride before the P-key cast, but let an in-flight
        # mount summon finish so it can overlap with the teleport channel.
        CharacterService._remove_mount_ride(
            s, reason="home teleport", label="home-teleport-dismount"
        )
        duration_modifiers = evaluate_active_status_modifiers(
            load_status_modifier_catalog(self.static_database_path),
            CharacterService._active_skill_modifier_sources(s),
        ).status_group_duration(("HomeTeleport",))
        with s.flow_lock:
            if getattr(s, "gameplay_exit_transition_started", False):
                return
            configured_duration = os.getenv("DSO_HOME_TELEPORT_DURATION")
            try:
                duration_sec = (
                    float(configured_duration)
                    if configured_duration is not None
                    else _load_home_teleport_config(
                        self.static_database_path
                    )[1]
                )
            except (TypeError, ValueError):
                duration_sec = HOME_TELEPORT_DEFAULT_DURATION
            duration_sec = duration_modifiers.apply_float(
                duration_sec, minimum=0.0
            )
            if duration_sec <= 0.0:
                immediate = True
            else:
                immediate = False
                generation = s.gameplay_chase_generation
                server_tick = (
                    getattr(s, "gameplay_chase_server_tick", 0) & 0xFFFFFFFF
                )
                duration_ticks = max(
                    1, int(duration_sec * SERVER_TICKS_PER_SECOND)
                )
                end_tick = (server_tick + duration_ticks) & 0xFFFFFFFF
                instance_id = int(
                    getattr(s, "gameplay_next_status_effect_instance_id", 1)
                )
                s.gameplay_next_status_effect_instance_id = instance_id + 1
                effect_id, _ = _load_home_teleport_config(
                    self.static_database_path
                )
                entry = StatusEffectEntry(
                    effect_id=effect_id,
                    field_04=instance_id,
                    field_0c=end_tick,
                    field_14=SERVER_TICKS_PER_SECOND,
                    field_08=server_tick,
                    field_18=0,
                    field_10=duration_ticks,
                    field_1c=100,
                    field_20=LOCAL_PLAYER_ACTOR_ID,
                    field_25=False,
                    field_26=False,
                    field_39=False,
                    has_details=True,
                    values=(),
                )
                timer_key = ("home-teleport", instance_id)
                timer = s.gameplay_deadline_timer(
                    duration_sec,
                    self._complete_home_teleport,
                    args=(s, generation, instance_id),
                )
                timer.daemon = True
                s.gameplay_projectile_timers[timer_key] = timer
                last_move = getattr(s, "gameplay_last_move", None)
                s.gameplay_home_teleport_state = {
                    "generation": generation,
                    "instance_id": instance_id,
                    "target_map_id": target_map_id,
                    "spawn_position": spawn_position,
                    "difficulty": difficulty,
                    "command_id": command_id,
                    "entry": entry,
                    "timer_key": timer_key,
                    "start_time": time.perf_counter(),
                    "initial_position": (
                        last_move.relative_position if last_move is not None else None
                    ),
                }

        if immediate:
            CharacterService._accept_gameplay_state_command(s, command_id)
            CharacterService._begin_map_transfer(
                self,
                s,
                target_map_id,
                spawn_position=spawn_position,
                reason="fast-travel",
                scaling_difficulty=difficulty,
            )
            return

        s.send_reliable_ordered(
            encode_status_effect_batch(
                StatusEffect(clear_existing=False, entries=(entry,)),
                actor_id=CharacterService._inventory_actor_id(s),
            ),
            track=True,
            label="home-teleport-start",
        )
        CharacterService._accept_gameplay_state_command(s, command_id)
        timer.start()
        print(
            f"[{GAMEPLAY_SERVICE_NAME}] started home teleport to "
            f"{target_map_id!r} ({duration_sec}s channeling)"
        )

    def _complete_home_teleport(
        self, s: Session, generation: int, instance_id: int
    ) -> None:
        """Finish the P-key cast and transfer the player to the hub."""
        with s.flow_lock:
            state = getattr(s, "gameplay_home_teleport_state", None)
            if state is None or (
                generation != s.gameplay_chase_generation
                or state.get("instance_id") != instance_id
                or not s.connected
                or getattr(s, "gameplay_exit_transition_started", False)
            ):
                return
            timer_key = state.get("timer_key")
            if timer_key:
                s.gameplay_projectile_timers.pop(timer_key, None)
            s.gameplay_home_teleport_state = None
            target_map_id = state["target_map_id"]
            spawn_position = state["spawn_position"]
            difficulty = state["difficulty"]
            entry = state["entry"]
            server_tick = (
                getattr(s, "gameplay_chase_server_tick", 0) & 0xFFFFFFFF
            )

        cleanup = CharacterService._consumable_cleanup_entry(
            entry, server_tick=server_tick
        )
        s.send_reliable_ordered(
            encode_status_effect_batch(
                StatusEffect(clear_existing=False, entries=(cleanup,)),
                actor_id=CharacterService._inventory_actor_id(s),
            ),
            track=True,
            label="home-teleport-cleanup",
        )
        print(
            f"[{GAMEPLAY_SERVICE_NAME}] home teleport channeling completed, "
            f"transferring to {target_map_id!r}"
        )
        CharacterService._begin_map_transfer(
            self,
            s,
            target_map_id,
            spawn_position=spawn_position,
            reason="fast-travel",
            scaling_difficulty=difficulty,
        )

    def _switch_character(self, s: Session, request, *, reason: str) -> None:
        CharacterService._cancel_home_teleport(s, "switch-character")
        with s.flow_lock:
            if s.gameplay_exit_transition_started:
                return
            s.gameplay_exit_transition_started = True
            s.gameplay_logout_timer = None
            s.gameplay_client_command_state[0x0063] = request
        CharacterService._accept_gameplay_state_command(s, 0x0063)
        CharacterService._quest_leave_map(self, s)
        if s.gameplay_presence_callback is not None:
            s.gameplay_presence_callback(s, "disconnect")
        with s.gameplay_inventory_action_lock:
            CharacterService._persist_gameplay_session(
                self,
                s,
                reason="switch-character source",
                flush=True,
            )

        gameplay_router = getattr(self, "gameplay_router", None)
        login_port = getattr(gameplay_router, "port", self.port)
        login_address = f"{self.advertised_host}:{login_port}"
        transition = GameplaySwitchMapPacket(
            login_address,
            enter_character_selection=False,
        ).encode()
        s.send_reliable_ordered(
            transition,
            track=True,
            label="switch-character",
        )
        print(
            f"[{GAMEPLAY_SERVICE_NAME}] accepted LogoutCommand "
            f"({request!r}; {reason}); returning through {login_address} to "
            "character selection"
        )

    def _logout_player(self, s: Session, request, *, reason: str) -> None:
        CharacterService._cancel_home_teleport(s, "logout")
        with s.flow_lock:
            if s.gameplay_exit_transition_started:
                return
            s.gameplay_exit_transition_started = True
            s.gameplay_logout_timer = None
            s.gameplay_client_command_state[0x0063] = request
        CharacterService._accept_gameplay_state_command(s, 0x0063)
        CharacterService._quest_leave_map(self, s)
        if s.gameplay_presence_callback is not None:
            s.gameplay_presence_callback(s, "disconnect")
        with s.gameplay_inventory_action_lock:
            CharacterService._persist_gameplay_session(
                self,
                s,
                reason="logout source",
                flush=True,
            )
        s.send_reliable_ordered(
            b"\x15",
            track=True,
            label="logout-disconnect",
        )
        print(
            f"[{GAMEPLAY_SERVICE_NAME}] accepted LogoutCommand "
            f"({request!r}; {reason}); disconnecting client to exit game"
        )

    def _entry_key_requirements(
            self, s: Session, access, *,
            include_teleport: bool = False) -> tuple:
        """Authored entry keys for a resolved destination access row.

        ``include_teleport`` adds the map-access window's ``TeleportKeyId``
        list.  Only the travel-item path asks for it: that list is the price
        the window shows for the chosen difficulty, travel ration included.
        """

        active_event_ids = set(
            CharacterService._event_catalog(self).active_template_ids()
        )
        from dso_server.services.events import (
            _release225_difficulty_key_state,
        )
        updates, _progress = _release225_difficulty_key_state(
            self.static_database_path
        )
        active_event_ids.update(
            entry.event_name for entry in updates
        )
        return map_entry_requirements(
            self.static_database_path,
            access,
            include_teleport=include_teleport,
            active_event_ids=active_event_ids,
        )

    @staticmethod
    def _consume_entry_keys(s: Session, requirements) -> object | None:
        """Take the entry keys, or raise before changing any session state."""

        if not requirements:
            return None
        with s.flow_lock:
            inventory = s.gameplay_inventory
            if inventory is None:
                raise ValueError("the map entry requires an inventory")
            carried: dict[str, int] = {}
            for item in inventory.items:
                carried[item.template_id] = (
                    carried.get(item.template_id, 0) + int(item.amount)
                )
            missing = [
                f"{requirement.amount}x {requirement.template_id} "
                f"(carried {carried.get(requirement.template_id, 0)})"
                for requirement in requirements
                if carried.get(requirement.template_id, 0) < requirement.amount
            ]
            if missing:
                raise ValueError(
                    "the map entry requires " + ", ".join(missing)
                )
            builder = InventoryMutationBuilder(
                inventory, s.gameplay_next_item_id
            )
            for requirement in requirements:
                builder.consume_template(
                    requirement.template_id,
                    requirement.amount,
                    preserve_item_ids=True,
                )
            mutation = builder.finish()
            s.gameplay_inventory = mutation.inventory
            s.gameplay_next_item_id = max(
                int(s.gameplay_next_item_id), int(mutation.next_item_id),
            )
        return mutation

    def _begin_map_transfer(
            self, s: Session, destination_map_id: str, *,
            spawn_position=None, reason: str,
            gameplay_switch: bool = False,
            scaling_difficulty: int = 0) -> bool:
        character = s.gameplay_character
        event_catalog = CharacterService._event_catalog(self)
        if (
            reason not in {"admin-chat", "admin-cms"}
            and not event_catalog.map_available(destination_map_id)
        ):
            raise ValueError(
                f"map {destination_map_id!r} requires an active event"
            )
        player_level = max(1, int(getattr(character, "level", 1)))
        map_access = resolve_map_access(
            self.static_database_path,
            destination_map_id,
            player_level=player_level,
            scaling_difficulty=scaling_difficulty,
        )
        if (
            reason not in {"admin-chat", "admin-cms"}
            and map_key(map_access.request_map_id).startswith(
                FULL_MOON_BLOODMOON_MAP_PREFIX
            )
            and not CharacterService._map_quest_accessible(
                self, s, map_access.request_map_id,
            )
        ):
            raise ValueError(
                f"map {map_access.request_map_id!r} requires its unlocking quest"
            )
        physical_map_id = map_access.physical_map_id
        destination_path = map_database_path(
            self.static_database_path, physical_map_id
        )
        if not destination_path.is_file():
            raise ValueError(
                "map-transfer destination has no local map database: "
                f"{physical_map_id}"
            )
        # Every travel request is an entry, including another difficulty of
        # the same physical map. Saved positions are reserved for reconnects.
        if spawn_position is None:
            spawn_position = load_local_spawn_position(self.static_database_path, physical_map_id)
        gameplay_router = getattr(self, 'gameplay_router', None)
        # Both travel paths return to the login service.  Retail's actorless
        # gameplay batch leaves the address empty because its configured
        # primary endpoint is UDP/2190.  Our client is configured with the
        # auth gateway on UDP/80, so leaving it empty incorrectly inserts an
        # auth connection and loses the in-game loading/UI state.  Keep the
        # captured 0x85 transport for an exit, but serialize the logically
        # equivalent local UDP/2190 target explicitly.
        login_port = getattr(gameplay_router, 'port', 2190)
        login_address = f'{self.advertised_host}:{login_port}'
        transition = (
            GameplaySwitchMapPacket(login_address).encode()
            if gameplay_switch
            else switch_map_payload(
                login_address,
                enter_character_selection=False,
            )
        )
        with s.flow_lock:
            if (
                s.gameplay_exit_transition_started
            ):
                return False
            s.gameplay_exit_transition_started = True
            mount_ride = copy.deepcopy(s.gameplay_mount_ride)
            # The old RakNet connection has to remain alive long enough to
            # deliver SwitchMap, but it no longer owns any source-map work.
            # Cancel its timers now instead of waiting for the destination
            # connection or a UDP reset to retire it.
            s.gameplay_chase_generation += 1
            chase_timer = s.gameplay_chase_timer
            s.gameplay_chase_timer = None
            projectile_timers = tuple(
                s.gameplay_projectile_timers.values()
            )
            s.gameplay_projectile_timers.clear()
        CharacterService._quest_leave_map(self, s, physical_map_id)
        if chase_timer is not None:
            chase_timer.cancel()
        for projectile_timer in projectile_timers:
            projectile_timer.cancel()
        if s.gameplay_presence_callback is not None:
            # Retail removes the actor from the source instance before the
            # redirected gameplay connection announces it in the destination.
            # Waiting for the old UDP socket to disconnect leaves a stale
            # same-character session which breaks the later re-entry snapshot.
            s.gameplay_presence_callback(s, 'disconnect')
        with s.gameplay_inventory_action_lock:
            CharacterService._persist_gameplay_session(
                self, s, reason=f'{reason} source', flush=True
            )
        # Build the one-shot route from the state after the durable source
        # snapshot. A QuickSlotsCommand already in flight can be applied after
        # the transition flag is set; taking the route copy before the flush
        # lets that older copy override the newer persisted shortcuts on the
        # destination map.
        with s.flow_lock:
            quick_slots = copy.deepcopy(s.gameplay_quick_slots)
            route_inventory = copy.deepcopy(s.gameplay_inventory)
            # The keyed wallet decides what the currency badge shows for this
            # map. Carry the live copy on the route: the destination may start
            # before the async writer has published the source snapshot, and a
            # document without a "game" block decodes to the starter defaults,
            # which is how every badge but Glyph of Power ended up at 0.
            route_game_currencies = dict(s.gameplay_game_currencies or {})
        account_store = getattr(self, 'account_store', None)
        character_id = getattr(character, 'character_id', None)
        if account_store is not None and character_id is not None:
            persisted_state = account_store.get(character_id)
            persisted_quick_slots = getattr(
                persisted_state, 'quick_slots', None
            )
            if persisted_quick_slots is not None:
                if quick_slots is None:
                    quick_slots = copy.deepcopy(persisted_quick_slots)
                else:
                    quick_slots = CharacterService._merge_quick_slots(
                        quick_slots, persisted_quick_slots
                    )
        route_character = copy.deepcopy(character)
        if route_character is not None:
            route_character.map_id = physical_map_id
            # Carry the latest client-assigned shortcuts on the one-shot map
            # route so initialization cannot reuse a stale account snapshot.
            route_character.route_quick_slots = quick_slots
            # The destination connection continues the same live character.
            # R225 keeps the client's loaded SkillBook across map handoffs.
            route_character.route_map_handoff = True
            # Carry the authoritative copy-on-write inventory as well. The
            # destination connection can initialize before the asynchronous
            # SQLite writer finishes publishing the source-map snapshot; this
            # keeps ammo/essence allocations intact across the handoff.
            route_character.route_inventory = route_inventory
            # Wallet copy for the same reason as the inventory: the pouch must
            # show the balances the source map had, not a parallel default.
            route_character.route_game_currencies = route_game_currencies
            # CharacterRecord intentionally remains a compact wire model.
            # Route-only difficulty metadata is attached to its private copy
            # and consumed by PlayerInitializationService on reconnect.
            route_character.map_access_id = map_access.request_map_id
            route_character.map_difficulty = map_access.map_difficulty
            route_character.scaling_difficulty = (
                map_access.scaling_difficulty
            )
        self.arm_gameplay(
            s.addr[0],
            physical_map_id,
            route_character,
            s.gameplay_template_row_index,
            mount_ride,
            spawn_position,
        )
        if gameplay_router is not None:
            arm_login_handoff = getattr(
                gameplay_router,
                'arm_gameplay_handoff',
                gameplay_router.arm_gameplay,
            )
            arm_login_handoff(
                s.addr[0],
                physical_map_id,
                route_character,
                s.gameplay_template_row_index,
                mount_ride,
                spawn_position,
            )
        s.send_reliable_ordered(
            transition,
            track=True,
            label=f'{reason}-switch-map',
        )
        print(
            f"[{GAMEPLAY_SERVICE_NAME}] sent {reason} SwitchMapCommand "
            f"to {s.addr}: {s.gameplay_map} -> {map_access.request_map_id} "
            f"via {login_address}; message=0x{transition[0][0]:02x}, "
            f"bits={transition[1]}, spawn={spawn_position}; awaiting reconnect"
        )
        return True

    def _activate_map_exit(
            self, s: Session, definition, *, trigger: str,
            destination_access_id: str | None = None,
            unlock_key_id: str | None = None) -> bool:
        consumed_entry_keys = False
        group_lair_route = None
        entry_mutation = None
        requires_new_moon_scroll = False
        original_inventory = None
        original_next_item_id = 0
        try:
            character = s.gameplay_character
            selected_access_id = str(
                destination_access_id or definition.destination_map_id
            )
            home_exit = selected_access_id.casefold() in {"home", "hub"}
            if home_exit:
                # Arena return stones use a symbolic ExitURL, not a map file.
                # Mortis' Exile returns to Cardhun regardless of the last town.
                selected_access_id = (
                    "pw000_hub" if str(s.gameplay_map).casefold() == "pw214_mortis_boss"
                    else CharacterService._resolve_hub_travel_destination(self, s)
                )
            (
                selected_access_id,
                _,
                group_lair_route,
            ) = _reserve_group_secret_lair_route(
                self, s, selected_access_id, 0,
            )
            destination_access = resolve_map_access(
                self.static_database_path,
                selected_access_id,
                player_level=max(
                    1,
                    int(getattr(character, 'level', 1)),
                ),
            )
            destination_physical_map_id = (
                destination_access.physical_map_id
            )
            requires_new_moon_scroll = (
                map_key(s.gameplay_map) == NEW_MOON_CITY_MAP_ID
                and map_key(destination_physical_map_id)
                in NEW_MOON_REALM_MAP_IDS
            )
            if not CharacterService._map_quest_accessible(
                self, s, destination_access.request_map_id
            ):
                raise ValueError("the destination requires its unlocking quest")
            try:
                if home_exit:
                    destination_position = load_local_travel_point_position(
                        self.static_database_path, destination_physical_map_id,
                    )
                else:
                    destination_position = load_local_entry_position(
                        self.static_database_path,
                        destination_physical_map_id,
                        definition.destination_entry_name,
                    )
            except ValueError as exc:
                destination_position = load_local_spawn_position(
                    self.static_database_path,
                    destination_physical_map_id,
                )
                print(
                    f"[{GAMEPLAY_SERVICE_NAME}] map exit "
                    f"{definition.name!r} has no matching destination entry; "
                    f"using respawn point ({exc})"
                )
            entry_requirements = CharacterService._entry_key_requirements(
                self, s, destination_access
            )
            # R225's realm MapConfig rows already charge this scroll through
            # KeyId. Add a fallback only if a compatible database omits it.
            if requires_new_moon_scroll and not any(
                str(requirement.template_id).casefold()
                == NEW_MOON_PORTAL_SCROLL_TEMPLATE_ID
                for requirement in entry_requirements
            ):
                entry_requirements = (
                    *entry_requirements,
                    MapEntryKey(NEW_MOON_PORTAL_SCROLL_TEMPLATE_ID, 1),
                )
            if unlock_key_id:
                entry_requirements = (
                    *entry_requirements,
                    MapEntryKey(str(unlock_key_id), 1),
                )
            if entry_requirements:
                with s.flow_lock:
                    original_inventory = copy.deepcopy(s.gameplay_inventory)
                    original_next_item_id = int(s.gameplay_next_item_id)
                entry_mutation = CharacterService._consume_entry_keys(
                    s, entry_requirements
                )
                consumed_entry_keys = True
                print(
                    f"[{GAMEPLAY_SERVICE_NAME}] map exit "
                    f"{definition.name!r} consumed entry keys: "
                    + ", ".join(
                        f"{requirement.amount}x {requirement.template_id}"
                        for requirement in entry_requirements
                    )
                )
            started = CharacterService._begin_map_transfer(
                self,
                s,
                selected_access_id,
                spawn_position=destination_position,
                reason='map-exit',
                gameplay_switch=True,
            )
        except (OSError, ValueError) as exc:
            _finish_group_secret_lair_route(
                self, s, group_lair_route, started=False,
            )
            if consumed_entry_keys:
                with s.flow_lock:
                    s.gameplay_inventory = original_inventory
                    s.gameplay_next_item_id = original_next_item_id
            print(
                f"[{GAMEPLAY_SERVICE_NAME}] rejected map exit "
                f"{definition.name!r} ({trigger}): {exc}"
            )
            return False
        if not started:
            _finish_group_secret_lair_route(
                self, s, group_lair_route, started=False,
            )
            if consumed_entry_keys:
                with s.flow_lock:
                    s.gameplay_inventory = original_inventory
                    s.gameplay_next_item_id = original_next_item_id
            return False
        _finish_group_secret_lair_route(
            self, s, group_lair_route, started=True,
        )
        if requires_new_moon_scroll and entry_mutation is not None:
            packet, packet_bits = encode_server_command_batch((
                ServerCommand(
                    INVENTORY_INFO_COMMAND,
                    entry_mutation.delta,
                    LOCAL_PLAYER_ACTOR_ID,
                ),
                ServerCommand(
                    INVENTORY_INFO_COMMAND,
                    entry_mutation.final,
                    LOCAL_PLAYER_ACTOR_ID,
                ),
            ), include_terminator=True)
            CharacterService._send_world_loot_state_batch(
                s, packet, packet_bits, label="new-moon-portal-scroll",
            )
            CharacterService._request_account_save(
                s, "New Moon portal scroll spent",
            )
            print(
                f"[{GAMEPLAY_SERVICE_NAME}] spent 1 "
                f"{NEW_MOON_PORTAL_SCROLL_TEMPLATE_ID} to enter "
                f"{destination_physical_map_id}"
            )
        print(
            f"[{GAMEPLAY_SERVICE_NAME}] activated map exit via {trigger}: "
            f"{definition.name!r}: {s.gameplay_map} -> "
            f"{selected_access_id} at entry "
            f"{definition.destination_entry_name!r}; sent actorless typed "
            f"SwitchMapCommand to {self.advertised_host}:"
            f"{getattr(getattr(self, 'gameplay_router', None), 'port', 2190)}"
        )
        return True

    def _handle_map_exit(self, s: Session, payload: bytes) -> None:
        try:
            request = decode_unlock_map_request(payload)
            gameplay_map = str(s.gameplay_map or "")
            with s.flow_lock:
                s.gameplay_client_command_state[0x0060] = request
                candidates = tuple(
                    definition
                    for definition in s.gameplay_map_exits
                    if (
                        definition.exit_id == request.exit_id
                        or definition.name == request.exit_id
                    )
                )
                last_move = s.gameplay_last_move
                coordinate_frame = s.gameplay_coordinate_frame
                world_position = s.gameplay_spawn_position
            if not candidates:
                authored_exits = load_local_map_exits(
                    self.static_database_path,
                    gameplay_map,
                    include_inactive_event_sets=True,
                )
                matching_authored = tuple(
                    d for d in authored_exits
                    if (
                        d.exit_id == request.exit_id
                        or d.name == request.exit_id
                    )
                )
                # A client that cached a different difficulty alias can
                # request an authored exit GUID that is no longer in the
                # selected-tier session list. Preserve the quest shortcut in
                # that case too, before the ordinary stale-exit rejection.
                artaya_access_id = (
                    self._artaya_clearing_shortcut(s, gameplay_map)
                    if matching_authored else None
                )
                if artaya_access_id:
                    shortcut = replace(
                        matching_authored[0],
                        destination_map_id=artaya_access_id,
                        destination_entry_name=(
                            "entry_pw208_lost_woods_flute_dun"
                        ),
                    )
                    if CharacterService._activate_map_exit(
                        self,
                        s,
                        shortcut,
                        trigger="Artaya quest shortcut (cached exit alias)",
                        destination_access_id=artaya_access_id,
                    ):
                        CharacterService._accept_gameplay_state_command(
                            s, 0x0060,
                        )
                        print(
                            f"[{GAMEPLAY_SERVICE_NAME}] routed cached "
                            f"Twisted Woods exit directly to Artaya's "
                            f"Clearing ({artaya_access_id})"
                        )
                        return
                nerina_access_id = (
                    self._nerina_talk_destination(s, gameplay_map)
                    if matching_authored else None
                )
                if nerina_access_id:
                    shortcut = replace(
                        matching_authored[0],
                        destination_map_id=nerina_access_id,
                        destination_entry_name=(
                            "entry_pw208_lost_woods_clearing_dun"
                        ),
                    )
                    if CharacterService._activate_map_exit(
                        self,
                        s,
                        shortcut,
                        trigger="Nerina talk quest shortcut",
                        destination_access_id=nerina_access_id,
                    ):
                        CharacterService._accept_gameplay_state_command(
                            s, 0x0060,
                        )
                        print(
                            f"[{GAMEPLAY_SERVICE_NAME}] routed Flute exit "
                            f"to Nerina's map ({nerina_access_id})"
                        )
                        return
                if matching_authored:
                    clicked_authored = matching_authored[0]
                    player_level = max(
                        1,
                        int(getattr(s.gameplay_character, 'level', 1)),
                    )
                    try:
                        clicked_dest = resolve_map_access(
                            self.static_database_path,
                            clicked_authored.destination_map_id,
                            player_level=player_level,
                        )
                    except ValueError:
                        clicked_dest = None
                    if clicked_dest is not None:
                        for active_exit in s.gameplay_map_exits:
                            if (
                                math.hypot(
                                    active_exit.position[0] - clicked_authored.position[0],
                                    active_exit.position[2] - clicked_authored.position[2],
                                ) <= 2.0
                                or (
                                    clicked_authored.event_set_row >= 0
                                    and active_exit.event_set_row == clicked_authored.event_set_row
                                )
                            ):
                                try:
                                    active_dest = resolve_map_access(
                                        self.static_database_path,
                                        active_exit.destination_map_id,
                                        player_level=player_level,
                                    )
                                except ValueError:
                                    continue
                                if (
                                    active_dest.physical_map_id.casefold()
                                    == clicked_dest.physical_map_id.casefold()
                                    or (
                                        gameplay_map.casefold() == "f4202_dun"
                                        and clicked_dest.access_group_id.casefold()
                                        == map_teleport_access_group_override(
                                            self.static_database_path,
                                            active_dest.physical_map_id,
                                        ).casefold()
                                    )
                                ):
                                    candidates = (active_exit,)
                                    break
                    # These regional routes are authored as inactive locked
                    # exits, but the client still sends UnlockMap for the
                    # clicked scene entity. The server should accept that
                    # request with its matching key, then remember the map on
                    # entry so later trips no longer need the key.
                    keyed_route = _KEYED_MAP_EXIT_ROUTES.get((
                        gameplay_map.casefold(),
                        clicked_dest.physical_map_id.casefold()
                        if clicked_dest is not None else "",
                    ))
                    if (
                        keyed_route is None
                        and gameplay_map.casefold() == "g0009_templecity_01_pve"
                        and clicked_authored.exit_id.casefold()
                        == "g0009_exit_to_g0013"
                    ):
                        # The Secret Grave route's physical destination varies
                        # with its authored access group. Match its stable exit
                        # and use the same key/discovery gate as nearby routes.
                        keyed_route = (
                            "g0009_exit_to_g0013",
                            "key_from_g0009_to_g0013",
                        )
                    if (
                        not candidates
                        and keyed_route is not None
                        and clicked_authored.exit_id.casefold() == keyed_route[0]
                        and clicked_dest is not None
                    ):
                        required_key = keyed_route[1].casefold()
                        known_maps = {
                            map_key(value)
                            for value in getattr(s, "gameplay_unlocked_maps", ())
                        }
                        already_discovered = bool(known_maps.intersection({
                            map_key(clicked_dest.request_map_id),
                            map_key(clicked_dest.access_group_id),
                            map_key(clicked_dest.physical_map_id),
                        }))
                        with s.flow_lock:
                            inventory = s.gameplay_inventory
                            has_access_key = bool(
                                inventory is not None
                                and any(
                                    str(item.template_id).casefold() == required_key
                                    for item in inventory.items
                                )
                            )
                        if has_access_key or already_discovered:
                            candidates = (clicked_authored,)
            if not candidates:
                raise ValueError(
                    f"unknown or unavailable exit {request.exit_id!r}"
                )
            if last_move is not None and coordinate_frame is not None:
                world_position = coordinate_frame.wire_to_world(
                    last_move.relative_position
                )
            if len(candidates) == 1:
                definition = candidates[0]
            elif world_position is not None:
                definition = min(
                    candidates,
                    key=lambda candidate: math.hypot(
                        world_position[0] - candidate.position[0],
                        world_position[2] - candidate.position[2],
                    ),
                )
            else:
                raise ValueError(
                    f"exit id {request.exit_id!r} is ambiguous without a "
                    "player position"
                )
            artaya_access_id = self._artaya_clearing_shortcut(
                s, gameplay_map,
            )
            if artaya_access_id:
                # Reuse the portal the player already reached. The destination
                # entry puts them at the clearing's quest exploration area;
                # after the task advances, all original Twisted Woods exits
                # work normally again.
                shortcut = replace(
                    definition,
                    destination_map_id=artaya_access_id,
                    destination_entry_name=(
                        "entry_pw208_lost_woods_flute_dun"
                    ),
                )
                if CharacterService._activate_map_exit(
                    self,
                    s,
                    shortcut,
                    trigger="Artaya quest shortcut",
                    destination_access_id=artaya_access_id,
                ):
                    CharacterService._accept_gameplay_state_command(
                        s, 0x0060,
                    )
                    print(
                        f"[{GAMEPLAY_SERVICE_NAME}] routed active Artaya "
                        f"discovery quest directly to {artaya_access_id!r} "
                        f"from {gameplay_map!r}"
                    )
                    return
            nerina_access_id = self._nerina_talk_destination(
                s, gameplay_map,
            )
            if nerina_access_id:
                shortcut = replace(
                    definition,
                    destination_map_id=nerina_access_id,
                    destination_entry_name=(
                        "entry_pw208_lost_woods_clearing_dun"
                    ),
                )
                if CharacterService._activate_map_exit(
                    self,
                    s,
                    shortcut,
                    trigger="Nerina talk quest shortcut",
                    destination_access_id=nerina_access_id,
                ):
                    CharacterService._accept_gameplay_state_command(
                        s, 0x0060,
                    )
                    print(
                        f"[{GAMEPLAY_SERVICE_NAME}] routed Flute exit "
                        f"to Nerina's map ({nerina_access_id})"
                    )
                    return
            # UnlockMap serializes the selected MapAccess config first and the
            # clicked ExitProperty's authored URL second.  For a higher PW
            # tier those values intentionally differ (for example _02/_01).
            # Shared/template exits are the other captured representation and
            # put the active map in both fields; they select the authored
            # destination without an explicit alternate tier.
            authored_exit_url = str(definition.destination_map_id)
            selected_map_id = str(request.map_id)
            request_exit_url = str(request.exit_url)
            redirect = _LEGACY_EXIT_URL_REDIRECTS.get((
                gameplay_map.casefold(), definition.name.casefold(),
            ))
            redirected_destination = (
                redirect[0]
                if (
                    redirect is not None
                    and authored_exit_url.casefold() == redirect[0].casefold()
                    and request_exit_url.casefold() == redirect[1].casefold()
                    and selected_map_id.casefold() in {
                        redirect[0].casefold(), redirect[1].casefold(),
                    }
                )
                else None
            )
            current_map_representation = (
                selected_map_id == gameplay_map
                and request_exit_url == gameplay_map
            )
            if redirected_destination is not None:
                destination_access_id = redirected_destination
            elif current_map_representation:
                destination_access_id = authored_exit_url
            else:
                player_level = max(
                    1,
                    int(getattr(s.gameplay_character, 'level', 1)),
                )
                authored_access = resolve_map_access(
                    self.static_database_path,
                    authored_exit_url,
                    player_level=player_level,
                )
                teleport_access_group_override = (
                    map_teleport_access_group_override(
                        self.static_database_path,
                        authored_access.physical_map_id,
                    ).casefold()
                )
                if request_exit_url != authored_exit_url:
                    try:
                        request_access = resolve_map_access(
                            self.static_database_path,
                            request_exit_url,
                            player_level=player_level,
                        )
                    except ValueError:
                        request_access = None
                    request_access_matches = bool(
                        request_access is not None
                        and (
                            (
                                request_access.physical_map_id.casefold()
                                == authored_access.physical_map_id.casefold()
                                and request_access.access_group_id.casefold()
                                == authored_access.access_group_id.casefold()
                            )
                            or (
                                teleport_access_group_override
                                and request_access.access_group_id.casefold()
                                == teleport_access_group_override
                            )
                        )
                    )
                    if not request_access_matches:
                        raise ValueError(
                            f"request ExitURL {request_exit_url!r} does not match "
                            f"authored exit destination {authored_exit_url!r}"
                        )
                selected_access = resolve_map_access(
                    self.static_database_path,
                    selected_map_id,
                    player_level=player_level,
                )
                if not is_concrete_map_access(
                    self.static_database_path, selected_map_id,
                ):
                    raise ValueError(
                        f"selected MapId {selected_map_id!r} is not a "
                        "concrete map access"
                    )
                selected_access_matches = (
                    selected_access.access_group_id.casefold()
                    == authored_access.access_group_id.casefold()
                    and selected_access.physical_map_id.casefold()
                    == authored_access.physical_map_id.casefold()
                ) or bool(
                    teleport_access_group_override
                    and selected_access.access_group_id.casefold()
                    == teleport_access_group_override
                )
                if not selected_access_matches:
                    raise ValueError(
                        f"selected MapId {selected_map_id!r} is not a "
                        f"tier of exit destination "
                        f"{authored_exit_url!r}"
                    )
                if (
                    request.exit_id != definition.exit_id
                    and map_key(gameplay_map) in _PARALLEL_WORLD_TIERED_EXIT_MAPS
                ):
                    destination_access_id = authored_exit_url
                else:
                    destination_access_id = selected_access.request_map_id
            unlock_key_id = None
            try:
                final_destination = resolve_map_access(
                    self.static_database_path,
                    destination_access_id,
                    player_level=max(
                        1,
                        int(getattr(s.gameplay_character, 'level', 1)),
                    ),
                )
            except ValueError:
                final_destination = None
            keyed_route = (
                _KEYED_MAP_EXIT_ROUTES.get((
                    gameplay_map.casefold(),
                    final_destination.physical_map_id.casefold(),
                ))
                if final_destination is not None else None
            )
            if (
                keyed_route is None
                and gameplay_map.casefold() == "g0009_templecity_01_pve"
                and definition.exit_id.casefold() == "g0009_exit_to_g0013"
            ):
                keyed_route = (
                    "g0009_exit_to_g0013",
                    "key_from_g0009_to_g0013",
                )
            if (
                keyed_route is not None
                and definition.exit_id.casefold() == keyed_route[0]
            ):
                required_key = keyed_route[1].casefold()
                known_maps = {
                    map_key(value)
                    for value in getattr(s, "gameplay_unlocked_maps", ())
                }
                already_discovered = bool(
                    final_destination is not None
                    and known_maps.intersection({
                        map_key(final_destination.request_map_id),
                        map_key(final_destination.access_group_id),
                        map_key(final_destination.physical_map_id),
                    })
                )
                with s.flow_lock:
                    inventory = s.gameplay_inventory
                    matching_key = next((
                        item.template_id
                        for item in (inventory.items if inventory else ())
                        if str(item.template_id).casefold() == required_key
                    ), None)
                if matching_key is not None and not already_discovered:
                    # UnlockKeyId is a one-time door cost. Consume it on the
                    # first successful use; map discovery then persists the
                    # opened route so a later visit needs no replacement key.
                    unlock_key_id = matching_key
            CharacterService._accept_gameplay_state_command(s, 0x0060)
        except ValueError as exc:
            print(
                f"[{GAMEPLAY_SERVICE_NAME}] rejected UnlockMap/map-exit "
                f"request: {exc}"
            )
            return
        CharacterService._activate_map_exit(
            self,
            s,
            definition,
            trigger='client cmd 0x0060',
            destination_access_id=destination_access_id,
            unlock_key_id=unlock_key_id,
        )

    def _handle_map_travel(self, s: Session, payload: bytes) -> None:
        try:
            request = decode_map_travel_request(
                payload, getattr(s, "current_message_bit_length", None))
        except ValueError as exc:
            # A body the codec cannot identify must not abort the datagram's
            # remaining messages; log the raw bytes so the form can be added.
            print(
                f"[{GAMEPLAY_SERVICE_NAME}] rejected malformed "
                f"TravelCommand: {exc}"
            )
            return
        if request.travel_point_id:
            print(
                f"[{GAMEPLAY_SERVICE_NAME}] travel object "
                f"{request.travel_point_id!r} (mode {request.mode}) "
                f"selected {request.map_id!r} entry {request.entry_name or request.entry_index!r}"
            )
        CharacterService._perform_map_travel(
            self,
            s,
            request,
            command_id=0x0061,
        )

    def _handle_use_travel_item(
            self, s: Session, payload: bytes) -> None:
        request = decode_use_travel_item_request(payload)
        CharacterService._perform_map_travel(
            self,
            s,
            request,
            command_id=USE_TRAVEL_ITEM_COMMAND,
            required_item_id=request.item_id,
        )

    def _resolve_hub_travel_destination(self, s: Session) -> str:
        """Turn the client's symbolic ``Hub`` into a real, local hub map.

        Preference order: the hub the character last stood in (tracked for
        the respawn-to-town flow), then the nearest hub reachable from the
        current map through authored exits, then Kingshill.  A candidate
        must be a ruleset-5 hub with a local map database.
        """

        with s.flow_lock:
            last_town = str(getattr(s, "gameplay_last_visited_town", "") or "")
            current_map = str(s.gameplay_map or "")
        candidates = [last_town]
        if current_map:
            try:
                candidates.append(self._nearest_login_hub(current_map))
            except Exception:
                pass
        candidates.append(DEFAULT_GAMEPLAY_MAP)
        for candidate in candidates:
            if not candidate:
                continue
            try:
                is_hub = self.static_database.gameplay_map_ruleset(candidate) == 5
            except Exception:
                continue
            if is_hub and map_database_path(
                self.static_database_path, candidate
            ).is_file():
                return candidate
        return DEFAULT_GAMEPLAY_MAP

    def _perform_event_travel(self, s: Session, request, *, command_id: int) -> None:
        """Authorize an event preview's map/entry pair against the schedule.

        The command has no event id. Only a currently eligible event's exact
        authored destination can authorize this shortcut past map discovery.
        """
        catalog = CharacterService._event_catalog(self)
        player_level = max(1, int(getattr(s.gameplay_character, "level", 1)))
        requested = (str(request.map_id).casefold(), str(request.entry_name or "").casefold())
        destination = None
        for event in catalog.active_events():
            template = event.template
            if (template.client_only or template.category.casefold() == "silent"
                    or not template.minimum_level <= player_level <= template.maximum_level):
                continue
            target_map, _, target_entry = template.teleport_target.strip().partition(":")
            target_map, target_entry = target_map.strip(), target_entry.strip()
            if not target_map:
                # Empty event targets can arrive empty or with the fallback
                # already filled in. Neither permits an arbitrary destination.
                if requested in {("", ""), (DEFAULT_GAMEPLAY_MAP, ""),
                                 (DEFAULT_GAMEPLAY_MAP, "respawnpoint")}:
                    destination = (DEFAULT_GAMEPLAY_MAP, "")
                    break
            elif requested == (target_map.casefold(), target_entry.casefold()):
                destination = (target_map, target_entry)
                break
        if destination is None:
            print(f"[{GAMEPLAY_SERVICE_NAME}] rejected event travel: no eligible active event "
                  f"targets {request.map_id!r}:{request.entry_name or ''}")
            return
        map_id, entry_name = destination
        try:
            if not catalog.map_available(map_id):
                raise ValueError("the destination requires an active event")
            if not CharacterService._map_quest_accessible(self, s, map_id):
                raise ValueError("the destination requires its unlocking quest")
            access = resolve_map_access(self.static_database_path, map_id, player_level=player_level)
            try:
                spawn_position = load_local_entry_position(
                    self.static_database_path, access.physical_map_id, entry_name)
            except ValueError:
                # Some older event templates name an entry missing from the
                # installed map. Use that destination's authored default spawn.
                spawn_position = load_local_spawn_position(
                    self.static_database_path, access.physical_map_id)
            with s.flow_lock:
                s.gameplay_client_command_state[command_id] = request
            CharacterService._accept_gameplay_state_command(s, command_id)
            CharacterService._begin_map_transfer(
                self, s, map_id, spawn_position=spawn_position,
                reason="event-travel", scaling_difficulty=0)
        except (OSError, ValueError) as exc:
            print(f"[{GAMEPLAY_SERVICE_NAME}] rejected event travel: {exc}")

    def _perform_map_travel(
            self, s: Session, request, *, command_id: int,
            required_item_id: int | None = None) -> None:
        """Validate, consume, and transfer either travel command variant."""

        if (getattr(request, "entry_name", None) is not None
                and not getattr(request, "travel_point_id", "")
                and required_item_id is None):
            CharacterService._perform_event_travel(self, s, request, command_id=command_id)
            return

        difficulty = max(0, int(getattr(request, "difficulty", 0)))
        map_id = str(request.map_id)
        is_hub_teleport = map_id.casefold() == "hub"
        spawn_position = None
        if is_hub_teleport:
            # The "teleport to the last visited city hub" talent names its
            # destination symbolically.  Resolve it to a real hub and arrive
            # at that hub's travel stone.
            map_id = CharacterService._resolve_hub_travel_destination(
                self, s
            )
            spawn_position = load_local_travel_point_position(
                self.static_database_path, map_id
            )
            print(
                f"[{GAMEPLAY_SERVICE_NAME}] resolved travel destination "
                f"'Hub' to {map_id!r}"
            )
        catalog = CharacterService._event_catalog(self)
        with s.flow_lock:
            s.gameplay_client_command_state[command_id] = request
            pending = copy.deepcopy(s.gameplay_pending_travel_item)
            character = copy.deepcopy(s.gameplay_character)
            original_inventory = copy.deepcopy(s.gameplay_inventory)
            original_next_item_id = int(s.gameplay_next_item_id)
        if not catalog.map_available(map_id):
            print(
                f"[{GAMEPLAY_SERVICE_NAME}] rejected event-locked map "
                f"travel to {map_id!r}"
            )
            return

        if not CharacterService._map_quest_accessible(self, s, map_id):
            print(f"[{GAMEPLAY_SERVICE_NAME}] rejected quest-locked map travel to {map_id!r}")
            return
        consumed_travel_item = False
        consumed_entry_keys = False
        group_lair_route = None
        if pending is not None:
            if float(pending.get("expires_at", 0.0)) < time.perf_counter():
                with s.flow_lock:
                    if s.gameplay_pending_travel_item == pending:
                        s.gameplay_pending_travel_item = None
                pending = None
        if required_item_id is not None and pending is None:
            print(
                f"[{GAMEPLAY_SERVICE_NAME}] rejected UseTravelItem "
                f"for {map_id!r}: no armed inventory item"
            )
            return
        if pending is not None:
            if (
                required_item_id is not None
                and int(pending["item_id"]) != int(required_item_id)
            ):
                print(
                    f"[{GAMEPLAY_SERVICE_NAME}] rejected UseTravelItem "
                    f"item mismatch: armed {pending['item_id']}, got "
                    f"{required_item_id}"
                )
                return
            try:
                player_level = max(
                    1, int(getattr(character, "level", 1))
                )
                expected_access = resolve_map_access(
                    self.static_database_path,
                    str(pending["target_map_id"]),
                    player_level=player_level,
                    scaling_difficulty=difficulty,
                )
                requested_access = resolve_map_access(
                    self.static_database_path,
                    map_id,
                    player_level=player_level,
                    scaling_difficulty=difficulty,
                )
                expected_target_norm = re.sub(
                    r"_diff_\d+$", "", str(pending["target_map_id"]),
                    flags=re.IGNORECASE,
                ).casefold()
                requested_target_norm = re.sub(
                    r"_diff_\d+$", "", str(map_id),
                    flags=re.IGNORECASE,
                ).casefold()
                expected_group_norm = re.sub(
                    r"_diff_\d+$", "", expected_access.access_group_id,
                    flags=re.IGNORECASE,
                ).casefold()
                requested_group_norm = re.sub(
                    r"_diff_\d+$", "", requested_access.access_group_id,
                    flags=re.IGNORECASE,
                ).casefold()
                same_physical_map = (
                    expected_access.physical_map_id.casefold()
                    == requested_access.physical_map_id.casefold()
                )
                if (
                    expected_target_norm != requested_target_norm
                    and expected_group_norm != requested_group_norm
                    and not same_physical_map
                ):
                    print(
                        f"[{GAMEPLAY_SERVICE_NAME}] rejected TravelItem "
                        f"target mismatch: expected "
                        f"{pending['target_map_id']!r}, got "
                        f"{map_id!r}"
                    )
                    return
                with s.flow_lock:
                    inventory = copy.deepcopy(s.gameplay_inventory)
                    if inventory is None:
                        raise ValueError("TravelItem inventory is unavailable")
                    item = next(
                        (
                            value for value in inventory.items
                            if value.item_id == int(pending["item_id"])
                            and value.template_id
                            == str(pending["template_id"])
                        ),
                        None,
                    )
                    if item is None:
                        raise ValueError("armed TravelItem no longer exists")
                    builder = InventoryMutationBuilder(
                        inventory, s.gameplay_next_item_id
                    )
                    builder.consume(
                        item.item_id, 1, preserve_item_id=True
                    )
                    mutation = builder.finish()
                    s.gameplay_inventory = mutation.inventory
                    s.gameplay_next_item_id = mutation.next_item_id
                    s.gameplay_pending_travel_item = None
                    consumed_travel_item = True
            except (KeyError, OSError, ValueError) as exc:
                print(
                    f"[{GAMEPLAY_SERVICE_NAME}] rejected TravelItem "
                    f"inventory request: {exc}"
                )
                return
        if (not consumed_travel_item and str(request.map_id).casefold() != "hub"
                and not CharacterService._travel_map_unlocked(self, s, map_id)):
            print(f"[{GAMEPLAY_SERVICE_NAME}] rejected locked map travel to {map_id!r}")
            return
        if is_hub_teleport:
            self._start_home_teleport(
                s,
                target_map_id=map_id,
                spawn_position=spawn_position,
                difficulty=difficulty,
                command_id=command_id,
            )
            return
        CharacterService._accept_gameplay_state_command(s, command_id)
        # A travel stone's journey costs the destination's TravelCosts (gold;
        # gui.window travelmap travelCostHeading). Checked before leaving,
        # debited once the transfer starts.
        # UNVERIFIED: the Premium "free traveling to all activated Travel
        # Stones" privilege is not applied.
        stone_price = 0
        if getattr(request, "travel_point_id", "") and required_item_id is None:
            try:
                # This is immutable static content. Reuse the worker-local
                # connection so every travel command does not reopen SQLite
                # and repeat the legacy-schema PRAGMA/view setup.
                db = read_only_connection(self.static_database_path)
                row = db.execute(
                    "SELECT PriceVC FROM _Template_TravelCosts WHERE Id=?",
                    (map_id,),
                ).fetchone()
                stone_price = max(0, int(row[0] or 0)) if row else 0
            except sqlite3.Error:
                stone_price = 0
            with s.flow_lock:
                currency = s.gameplay_currency_state
            if stone_price and (currency is None or int(currency.gold) < stone_price):
                print(f"[{GAMEPLAY_SERVICE_NAME}] rejected travel to {map_id!r}: {stone_price} copper needed")
                return
        try:
            requested_map_id = map_id
            (
                map_id,
                difficulty,
                group_lair_route,
            ) = _reserve_group_secret_lair_route(
                self, s, map_id, difficulty,
            )
            shared_lair_destination = (
                map_id.casefold() != requested_map_id.casefold()
            )
            if shared_lair_destination:
                if not catalog.map_available(map_id):
                    raise ValueError(
                        "the shared Secret Lair destination requires an active event"
                    )
                if not CharacterService._map_quest_accessible(
                    self, s, map_id,
                ):
                    raise ValueError(
                        "the shared Secret Lair destination requires its unlocking quest"
                    )
                if (
                    not consumed_travel_item
                    and str(request.map_id).casefold() != "hub"
                    and not CharacterService._travel_map_unlocked(
                        self, s, map_id,
                    )
                ):
                    raise ValueError(
                        "the shared Secret Lair destination is locked"
                    )
            access = resolve_map_access(
                self.static_database_path,
                map_id,
                player_level=max(1, int(getattr(character, "level", 1))),
                scaling_difficulty=difficulty,
            )
            if shared_lair_destination and getattr(request, "entry_name", None):
                try:
                    spawn_position = load_local_entry_position(
                        self.static_database_path,
                        access.physical_map_id,
                        request.entry_name,
                    )
                except ValueError:
                    spawn_position = load_local_spawn_position(
                        self.static_database_path, access.physical_map_id,
                    )
            elif getattr(request, "entry_name", None):
                spawn_position = load_local_entry_position(
                    self.static_database_path, access.physical_map_id, request.entry_name)
            elif spawn_position is None:
                if shared_lair_destination:
                    try:
                        spawn_position = load_local_travel_point_position(
                            self.static_database_path, access.physical_map_id,
                        )
                    except ValueError:
                        spawn_position = load_local_spawn_position(
                            self.static_database_path, access.physical_map_id,
                        )
                else:
                    spawn_position = load_local_travel_point_position(
                        self.static_database_path, access.physical_map_id)
            entry_requirements = CharacterService._entry_key_requirements(
                self, s, access, include_teleport=consumed_travel_item,
            )
            if consumed_travel_item:
                entry_requirements = _charge_after_armed_travel_item(
                    entry_requirements, str(pending["template_id"])
                )
            if entry_requirements:
                CharacterService._consume_entry_keys(
                    s, entry_requirements
                )
                consumed_entry_keys = True
                paid = ", ".join(
                    f"{requirement.amount}x {requirement.template_id}"
                    for requirement in entry_requirements
                )
                if consumed_travel_item:
                    paid += f", 1x {pending['template_id']} (armed)"
                print(
                    f"[{GAMEPLAY_SERVICE_NAME}] travel to {map_id!r} "
                    f"consumed entry keys: {paid}"
                )
            started = CharacterService._begin_map_transfer(
                self,
                s,
                map_id,
                spawn_position=spawn_position,
                reason=(
                    'travel-item'
                    if command_id == USE_TRAVEL_ITEM_COMMAND
                    else 'fast-travel'
                ),
                scaling_difficulty=difficulty,
            )
        except (OSError, ValueError) as exc:
            _finish_group_secret_lair_route(
                self, s, group_lair_route, started=False,
            )
            if consumed_travel_item or consumed_entry_keys:
                with s.flow_lock:
                    s.gameplay_inventory = original_inventory
                    s.gameplay_next_item_id = original_next_item_id
                    s.gameplay_pending_travel_item = pending
            print(f"[{GAMEPLAY_SERVICE_NAME}] rejected map travel: {exc}")
            return
        if not started:
            _finish_group_secret_lair_route(
                self, s, group_lair_route, started=False,
            )
            if consumed_travel_item or consumed_entry_keys:
                with s.flow_lock:
                    s.gameplay_inventory = original_inventory
                    s.gameplay_next_item_id = original_next_item_id
                    s.gameplay_pending_travel_item = pending
            return
        _finish_group_secret_lair_route(
            self, s, group_lair_route, started=True,
        )
        if stone_price:
            from dso_server.protocol.commerce_protocol import PurchasePrice, debit_currency
            with s.flow_lock:
                updated, updated_ic = debit_currency(s.gameplay_currency_state, PurchasePrice(vc=stone_price),
                                                     ic_balance=s.gameplay_currency_ic)
                s.gameplay_currency_state = replace(updated, notify=True)
                s.gameplay_currency_ic = updated_ic
                updated = s.gameplay_currency_state
            s.send_reliable_ordered(encode_server_command_batch((ServerCommand(
                CURRENCY_CHANGED_COMMAND, updated,
                CharacterService._inventory_actor_id(s)),),
                include_terminator=True),
                track=True, label='travel-stone-costs')
            CharacterService._request_account_save(s, 'travel stone costs')
            print(f"[{GAMEPLAY_SERVICE_NAME}] travel to {map_id!r} cost {stone_price} copper")
        print(
            f"[{GAMEPLAY_SERVICE_NAME}] accepted typed travel request for "
            f"{map_id} (scaling difficulty {difficulty}); "
            "armed the next local gameplay connection and sent "
            f"SwitchMapCommand to {self.advertised_host}:2190"
        )
