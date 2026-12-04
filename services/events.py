"""Runtime event participation, progress updates, and reward delivery."""

from __future__ import annotations

from dso_server.runtime import resident_content
from dso_server.protocol.command_ids import command_id
from datetime import datetime, timezone
from functools import lru_cache
import os
import sqlite3
import threading
import time
import uuid

from dso_server.gameplay.map_event_state import load_map_event_content, map_key
from dso_server.gameplay.map_difficulty_state import (
    RELEASE225_MAX_MAP_DIFFICULTY,
    RELEASE225_MAX_PARALLEL_WORLD_DIFFICULTY,
)
from dso_server.persistence.account_registry import DEFAULT_SESSION_TTL_SECONDS
from dso_server.runtime.context import *
from dso_server.runtime.transport import Session
from dso_server.protocol.player_init_protocol import (
    EventProgressInfo,
)


SET_EVENT_PARTICIPATION_COMMAND = command_id("Commands::SetEventParticipationCommand", 0x0078)
# Notification kinds follow the ``_Template_Notifications`` row order of the
# shipped database: a live check on 2026-09-09 showed kind 6 rendering as the
# daily-reward popup, which is row 6 (``loginreward``). Row 7 is
# ``eventnonpersistent``, the dismissable event popup whose JSON payload names
# the event; row 8 ``eventpersistent`` is the next candidate if 7 shows
# nothing. Override with DSO_EVENT_NOTIFICATION_KIND while measuring; see
# docs/EVENT_NOTIFICATIONS.md.
EVENT_NOTIFICATION_KIND = max(
    0, int(os.environ.get("DSO_EVENT_NOTIFICATION_KIND", "7"))
)
# Every event command carries an actor id that the client resolves through its
# own actor manager; an id it has not spawned is rejected with "Received
# <Command> with unknown actor id" and the whole command is dropped.  Event
# pushes therefore have to name the local player's map actor (the same value
# map initialization uses), not the LOCAL_PLAYER_ACTOR_ID placeholder that
# inventory-style commands accept.
EVENT_NOTIFICATION_GUID_PREFIX = "dso-local-event-notification:"
# A login session lasts at most the registry TTL, so memory of what it was
# told can be dropped after that; the cap bounds the map for a busy server.
EVENT_NOTIFICATION_MEMORY_LIMIT = 4096
_EVENT_NOTIFICATION_MEMORY_LOCK = threading.Lock()


def event_notification_guid(event_id: int) -> bytes:
    """Deterministic per-event GUID; the client discards repeats by GUID."""

    return uuid.uuid5(
        uuid.NAMESPACE_URL, f"{EVENT_NOTIFICATION_GUID_PREFIX}{int(event_id)}"
    ).bytes


def _epoch_seconds(moment: datetime | None) -> int:
    return int(moment.timestamp()) if moment is not None else 0


def _release225_difficulty_key_state(
    static_database_path,
) -> tuple[tuple[EventUpdateEntry, ...], EventProgressInfo]:
    """Expose R225 Parallel World tiers through Infernal VII.

    Rows for difficulties 4–6 gate their visibility behind shared unlock
    events (``pw_difficulty_unlock``, ``scaling_difficulty_unlock``).  Each
    keyed row also tags its ``KeyId`` with a tier event such as
    ``season_difficulty_06_key``; the client only renders the cost while that
    event is active, so both the unlock gates and the ``*_key`` tier events
    are activated here.  The ``*_no_key`` counterparts stay off: retail turns
    them on only for the scheduled free-access promotions, and the server
    waives the cost exactly when they are active.

    The extracted R225 Parallel World MapConfig also authors tiers 7–10 with
    matching ``season_difficulty_07_key`` through ``season_difficulty_10_key``
    events. Those rows are PW-only; the general scaling-difficulty unlock
    remains at the non-PW cap of 6.
    """

    path = resident_content.resolved(static_database_path)
    try:
        with sqlite3.connect(f"file:{path.as_posix()}?mode=ro", uri=True) as database:
            access_events: set[str] = set()
            key_cost_events: set[str] = set()
            for map_event, key_id, teleport_key_id in database.execute(
                "SELECT EventId, KeyId, TeleportKeyId FROM _Template_MapConfig "
                "WHERE CAST(Difficulty AS INTEGER) BETWEEN 4 AND 6 "
                "OR (LOWER(MapTemplate) LIKE 'pw%' "
                "AND CAST(Difficulty AS INTEGER) BETWEEN 7 AND 10)"
            ):
                if str(map_event or "").strip():
                    access_events.add(str(map_event).strip().casefold())
                for raw in (key_id, teleport_key_id):
                    for token in str(raw or "").split(";"):
                        fields = [field.strip() for field in token.split(":")]
                        event_id = fields[2].casefold() if len(fields) > 2 else ""
                        if event_id.endswith("_key") and not event_id.endswith(
                            "_no_key"
                        ):
                            key_cost_events.add(event_id)
            if not access_events:
                return (), EventProgressInfo(())
            wanted_events = access_events | key_cost_events
            placeholders = ",".join("?" for _ in wanted_events)
            event_rows = database.execute(
                "SELECT rowid - 1, LOWER(Id) FROM _Template_Events "
                f"WHERE LOWER(Id) IN ({placeholders})",
                tuple(sorted(wanted_events)),
            ).fetchall()
    except sqlite3.Error:
        return (), EventProgressInfo(())

    starts_at = (2000, 1, 1, 0, 0, 0)
    ends_at = (2099, 12, 31, 23, 59, 59)
    updates = []
    pw_difficulty_tag = (str(RELEASE225_MAX_PARALLEL_WORLD_DIFFICULTY),)
    scaling_difficulty_tag = (str(RELEASE225_MAX_MAP_DIFFICULTY),)
    for event_id, resource_id in sorted(event_rows):
        resource_id = str(resource_id)
        if resource_id == "pw_difficulty_unlock":
            tags = pw_difficulty_tag
        elif resource_id == "scaling_difficulty_unlock":
            tags = scaling_difficulty_tag
        else:
            tags = ()
        updates.append(EventUpdateEntry(
            int(event_id), resource_id, (True, False, False, False),
            starts_at, ends_at, tags,
        ))
    return tuple(updates), EventProgressInfo(())


def event_notification_entries(
    catalog, *, now: datetime, already_sent=frozenset(),
) -> tuple[NotificationEntry, ...]:
    """Build one announcement per active event not yet shown this session.

    Client-only and Silent templates do not produce server announcements. The
    three values carry the event id and its schedule bounds; nothing is known
    to read them, so they are the harmless, informative choice.
    """

    entries = []
    for event in catalog.active_events(now):
        event_id = int(event.event_id)
        if (event_id in already_sent or event.template.client_only
                or event.template.category.casefold() == "silent"):
            continue
        entries.append(
            make_notification_entry(
                EVENT_NOTIFICATION_KIND,
                event_notification_guid(event_id),
                (
                    event_id,
                    _epoch_seconds(event.starts_at),
                    _epoch_seconds(event.ends_at),
                ),
                {
                    "eventId": event_id,
                    "templateId": event.template.resource_id,
                },
            )
        )
    return tuple(entries)


def event_notification_session_key(s: Session, character) -> str | None:
    """Identity under which announcements are remembered.

    The login session GUID survives map transfers and is rotated on relog,
    so it is the natural "once per session" key. Loopback development never
    logs in; there the character id stands in, which announces once per
    server run per character rather than once per login.
    """

    session_id = getattr(s, "login_session_id", None)
    if session_id:
        return f"session:{session_id}"
    character_id = getattr(character, "character_id", None)
    if character_id is None:
        return None
    return f"character:{int(character_id)}"


class EventNotificationMemory:
    """Which events each login session has already been told about."""

    def __init__(
        self,
        *,
        ttl_seconds: float = DEFAULT_SESSION_TTL_SECONDS,
        limit: int = EVENT_NOTIFICATION_MEMORY_LIMIT,
        clock=time.monotonic,
    ) -> None:
        self.ttl_seconds = max(1.0, float(ttl_seconds))
        self.limit = max(1, int(limit))
        self._clock = clock
        self._lock = threading.Lock()
        # key -> [first recorded at, announced event ids]
        self._sent: dict[str, list] = {}

    def claim(self, key: str, event_ids) -> tuple[int, ...]:
        """Record ``event_ids`` for ``key``; return the ones not seen before.

        Claiming is the step that makes "once" hold across both gameplay
        routes and two initializations racing for one session: whichever
        builds its batch first owns the announcement.
        """

        now = self._clock()
        with self._lock:
            self._prune_locked(now)
            entry = self._sent.get(key)
            if entry is None:
                entry = self._sent[key] = [now, set()]
                # Hold the cap after the insert too, evicting the oldest
                # sessions; the one just added is the newest and survives.
                self._enforce_limit_locked()
            fresh = tuple(
                int(event_id)
                for event_id in dict.fromkeys(int(value) for value in event_ids)
                if int(event_id) not in entry[1]
            )
            entry[1].update(fresh)
            return fresh

    def forget(self, key: str) -> None:
        with self._lock:
            self._sent.pop(key, None)

    def __len__(self) -> int:
        with self._lock:
            return len(self._sent)

    def _prune_locked(self, now: float) -> None:
        expired = [
            key for key, (recorded_at, _ids) in self._sent.items()
            if now - recorded_at >= self.ttl_seconds
        ]
        for key in expired:
            del self._sent[key]
        self._enforce_limit_locked()

    def _enforce_limit_locked(self) -> None:
        if len(self._sent) <= self.limit:
            return
        for key, _entry in sorted(
            self._sent.items(), key=lambda item: item[1][0]
        )[: len(self._sent) - self.limit]:
            del self._sent[key]


@lru_cache(maxsize=16)
def _baseline_map_local_event_entries(
    database_path: str | Path,
    map_id: str,
    additional_resource_ids: tuple[str, ...] = (),
) -> tuple[EventUpdateEntry, ...]:
    '''Build client activations for selected map-local EventSets.

    Permanent baseline unlocks and logical routes both control authored map
    rows published by the server. Their matching EventUpdate is required or
    the client keeps that scene EventSet disabled even when initialization
    contains its actors.
    '''

    resource_ids = tuple(sorted({
        *(
            str(value).casefold()
            for value in BASELINE_MAP_EVENT_FLAGS.get(
                str(map_id), frozenset(),
            )
        ),
        *(
            str(value).casefold()
            for value in additional_resource_ids
            if str(value).strip()
        ),
    }))
    if not resource_ids:
        return ()
    placeholders = ','.join('?' for _value in resource_ids)
    database = resident_content.resolved(database_path)
    with sqlite3.connect(
        f'file:{database.as_posix()}?mode=ro', uri=True
    ) as connection:
        rows = connection.execute(
            'SELECT rowid - 1, Id, ClientOnly, MapLocal '
            'FROM _Template_Events '
            f'WHERE LOWER(Id) IN ({placeholders})',
            resource_ids,
        ).fetchall()
    return tuple(
        EventUpdateEntry(
            # Map-local controllers are keyed by name and always use event 0.
            # The catalog row id belongs to scheduled/global events; sending
            # it here makes the client ignore the scene EventSet update.
            event_id=0,
            event_name=str(row[1]),
            flags=(True, True, False, False),
            starts_at=None,
            ends_at=None,
            tags=(),
        )
        for row in sorted(rows, key=lambda value: str(value[1]))
        if bool(int(row[3] or 0))
    )


def _map_gated_events(map_path, content) -> frozenset[str]:
    """Events named by the EventSets this map's own placed objects use."""

    used_rows: set[int] = set()
    try:
        with sqlite3.connect(
            f'file:{map_path.as_posix()}?mode=ro', uri=True
        ) as connection:
            tables = [
                str(row[0]) for row in connection.execute(
                    "SELECT name FROM sqlite_master WHERE type='table' "
                    "AND name LIKE '\\_Instance\\_%' ESCAPE '\\' "
                    "AND name != '_Instance_EventSets'"
                )
            ]
            for table in tables:
                columns = {
                    str(row[1])
                    for row in connection.execute(f'PRAGMA table_info("{table}")')
                }
                if 'EventSetRow' not in columns:
                    continue
                used_rows.update(
                    int(row[0]) for row in connection.execute(
                        f'SELECT DISTINCT EventSetRow FROM "{table}" '
                        'WHERE EventSetRow IS NOT NULL AND EventSetRow >= 0'
                    )
                )
    except sqlite3.Error:
        return frozenset()
    return frozenset(
        event
        for row in used_rows
        for definition in (content.event_sets.get(row),)
        if definition is not None
        for event in definition.events
    )


@lru_cache(maxsize=64)
def _declared_map_local_event_entries(
    database_path: str | Path, map_id: str,
) -> tuple[EventUpdateEntry, ...]:
    """Explicit "not running" entries for every event the map's sets name.

    The client resolves an EventSet from the event states it was told, so an
    event it never heard about leaves the sets that reference it unresolved
    and the actors they gate inert, even when initialization already carried
    them. The baseline unlocks and the instance runtime override these with
    running entries where the event is on.

    The client validates a map-local name against the event's template map
    and aborts the whole update on the first mismatching entry, so names
    authored for other maps are excluded even though this map's sets still
    reference them. Generic events with an empty Map (BOSS_death, BOSS_spawn)
    belong to every map; retail declares all of them stopped on entry. The
    client only acts on a change of state (a stopped entry stops a running
    controller), so this is a reset, not what keeps their sets hidden: an
    EventSet naming only Event=True stays inactive until that event starts.
    """

    try:
        content = load_map_event_content(database_path, map_id)
    except Exception:
        return ()
    referenced = content.referenced_events
    if not referenced:
        return ()
    database = resident_content.resolved(database_path)
    target_map = map_key(map_id)
    # Every map carries the same shared EventSets table, so a generic event
    # is declared only where one of this map's own objects stands behind a
    # set naming it; an unrelated name could abort the client's update.
    gated_events = _map_gated_events(
        database.parent.parent / "maps" / f"{map_id}.db4", content,
    )
    with sqlite3.connect(
        f'file:{database.as_posix()}?mode=ro', uri=True
    ) as connection:
        rows = connection.execute(
            'SELECT rowid - 1, Id, Map FROM _Template_Events '
            'WHERE MapLocal=1 AND LOWER(Id) IN '
            f'({",".join("?" for _value in referenced)})',
            tuple(sorted(referenced)),
        ).fetchall()
    def event_maps(row) -> set[str]:
        return {map_key(part) for part in str(row[2] or '').split(';') if part.strip()}

    matched_rows = [
        row for row in rows
        if target_map in event_maps(row)
        or (not event_maps(row) and str(row[1]).casefold() in gated_events)
    ]
    return tuple(
        EventUpdateEntry(
            # Match targeted map-event updates and the retail map-local
            # controller contract: local events always carry id 0.
            event_id=0,
            event_name=str(row[1]),
            flags=(False, True, False, False),
            starts_at=None,
            ends_at=None,
            tags=(),
        )
        for row in sorted(matched_rows, key=lambda value: str(value[1]))
    )


class EventService:
    """Bridge the static event catalog to one character session."""

    def _event_catalog(self):
        return load_event_catalog(
            self.static_database_path,
            EVENT_SCHEDULE_PATH,
        )

    def _event_notification_memory(self) -> EventNotificationMemory:
        """Lazily attach the announcement memory to this service instance.

        Both the character service and the legacy 2190 route initialize
        players, so the memory lives on whichever service instance is doing
        it rather than on the character server alone.
        """

        memory = getattr(self, "event_notification_memory", None)
        if memory is None:
            with _EVENT_NOTIFICATION_MEMORY_LOCK:
                memory = getattr(self, "event_notification_memory", None)
                if memory is None:
                    registry = getattr(self, "account_registry", None)
                    memory = EventNotificationMemory(
                        ttl_seconds=getattr(
                            registry,
                            "session_ttl_seconds",
                            DEFAULT_SESSION_TTL_SECONDS,
                        ),
                    )
                    self.event_notification_memory = memory
        return memory

    def _event_notification_entries_for_session(
        self, s: Session, character, *, now: datetime | None = None,
    ) -> tuple[NotificationEntry, ...]:
        """Announce the active events this login session has not seen yet.

        Called while the initialization batch is built; the ids are claimed
        at that point, not on acknowledgement. A failed initialization
        retries through a new UDP session with the same login GUID, and the
        client discards a repeated GUID anyway.
        """

        key = event_notification_session_key(s, character)
        if key is None:
            return ()
        moment = now or datetime.now(timezone.utc)
        catalog = CharacterService._event_catalog(self)
        candidates = tuple(
            int(event.event_id)
            for event in catalog.active_events(moment)
            if not event.template.client_only
            and event.template.category.casefold() != "silent"
        )
        if not candidates:
            return ()
        fresh = CharacterService._event_notification_memory(self).claim(
            key, candidates
        )
        if not fresh:
            return ()
        entries = event_notification_entries(
            catalog,
            now=moment,
            already_sent=frozenset(candidates).difference(fresh),
        )
        if entries:
            print(
                f"[{GAMEPLAY_SERVICE_NAME}] announcing "
                f"{len(entries)} active event(s) to {s.addr} "
                f"({key}): {', '.join(str(value) for value in fresh)}"
            )
        return entries

    def _event_initialization_state(
        self, s: Session, character_override=None, *, map_id=None,
        map_access_group_id=None,
    ):
        catalog = CharacterService._event_catalog(self)
        active_event_instances = {
            str(event.event_id) for event in catalog.active_events()
        }
        stale_event_state = False
        with s.flow_lock:
            s.gameplay_event_catalog = catalog
            s.gameplay_event_progress_callback = (
                lambda session, collectible_id, amount:
                CharacterService._advance_event_progress(
                    self, session,
                    collectible_id=collectible_id,
                    amount=amount,
                )
            )
            character = copy.deepcopy(
                character_override or s.gameplay_character
            )
            progress = copy.deepcopy(s.gameplay_event_progress)
            participation = dict(s.gameplay_event_participation)
            for event_id in tuple(progress):
                if str(event_id) not in active_event_instances:
                    progress.pop(event_id, None)
                    stale_event_state = True
            for event_id in tuple(participation):
                if str(event_id) not in active_event_instances:
                    participation.pop(event_id, None)
                    stale_event_state = True
            if stale_event_state:
                s.gameplay_event_progress = progress
                s.gameplay_event_participation = participation
            active_map_id = str(map_id or s.gameplay_map or '')
            active_access_group_id = str(
                map_access_group_id
                or getattr(
                    s,
                    'gameplay_map_access_group_id',
                    None,
                )
                or s.gameplay_map_access_id
                or active_map_id
            )
        if stale_event_state:
            CharacterService._request_account_save(
                s, "inactive event progress reset", flush=True,
            )
        if character is None:
            raise ValueError("event initialization requires a character")
        player_level = max(1, int(getattr(character, "level", 1)))
        scheduled_update = catalog.event_update()
        difficulty_key_updates, _difficulty_key_progress = (
            _release225_difficulty_key_state(self.static_database_path)
        )
        try:
            quest_reveal_flags = tuple(
                CharacterService._quest_reveal_flags(
                    self, s, active_map_id,
                )
            )
        except Exception:
            quest_reveal_flags = ()
        local_entries = _baseline_map_local_event_entries(
            self.static_database_path,
            active_map_id,
            (active_access_group_id, *quest_reveal_flags),
        )
        scheduled_names = {
            entry.event_name.casefold()
            for entry in scheduled_update.events
        }
        local_entries = tuple(local_entries) + tuple(
            CharacterService._running_map_event_entries(self, s)
        ) + _declared_map_local_event_entries(
            self.static_database_path, active_map_id
        )
        seen_local: set[str] = set()
        update = EventUpdate((
            *scheduled_update.events,
            *(
                entry for entry in local_entries
                if entry.event_name.casefold() not in scheduled_names
                and not (
                    entry.event_name.casefold() in seen_local
                    or seen_local.add(entry.event_name.casefold())
                )
            ),
        ))
        if difficulty_key_updates:
            # R225 MapConfig rows gate Hell I–III on pw_difficulty_unlock and
            # tag their KeyId with a *_key tier event. Activate both so the
            # client shows the requirement; the *_no_key waivers stay off.
            forced_names = {
                entry.event_name.casefold()
                for entry in difficulty_key_updates
            }
            update = EventUpdate((
                *(
                    entry for entry in update.events
                    if entry.event_name.casefold() not in forced_names
                ),
                *difficulty_key_updates,
            ))
            progress_info = catalog.progress_info(
                progress, player_level=player_level
            )
            if int(character.level) >= 55:
                print(
                    f"[{GAMEPLAY_SERVICE_NAME}] enabled R225 Hell I–III "
                    f"difficulty unlock and key-cost events for {character.name}: "
                    + ", ".join(
                        entry.event_name for entry in difficulty_key_updates
                    )
                )
        else:
            progress_info = catalog.progress_info(
                progress, player_level=player_level
            )
        if os.getenv("DSO_NPC_TRACE") == "1":
            local_state = [
                f"{entry.event_name}={'on' if entry.flags[0] else 'off'}"
                for entry in update.events if entry.flags[1]
            ]
            print(
                f"[npc-trace] init EventUpdate {active_map_id}: "
                f"{len(update.events)} entries; map-local: {local_state}"
            )
        return (
            update,
            progress_info,
            catalog.participation_info(participation),
        )

    @staticmethod
    def _restore_event_state(s: Session, persisted_state) -> None:
        s.gameplay_event_progress = (
            copy.deepcopy(persisted_state.event_progress)
            if persisted_state is not None else {}
        )
        s.gameplay_event_participation = (
            dict(persisted_state.event_participation)
            if persisted_state is not None else {}
        )
        s.gameplay_pending_travel_item = None

    def _arm_travel_item(self, s: Session, inventory_item) -> bool:
        if inventory_item is None:
            return False
        catalog = CharacterService._event_catalog(self)
        definition = catalog.travel_item(inventory_item.template_id)
        if definition is None:
            return False
        character = s.gameplay_character
        player_level = max(1, int(getattr(character, "level", 1)))
        if not catalog.travel_item_available(
            definition, player_level=player_level
        ):
            print(
                f"[{GAMEPLAY_SERVICE_NAME}] rejected inactive or "
                f"level-locked TravelItem {inventory_item.template_id!r}"
            )
            return True
        with s.flow_lock:
            s.gameplay_pending_travel_item = {
                "item_id": int(inventory_item.item_id),
                "template_id": str(inventory_item.template_id),
                "target_map_id": str(definition.target_map_id),
                "expires_at": time.perf_counter() + 15.0,
            }
        print(
            f"[{GAMEPLAY_SERVICE_NAME}] armed TravelItem "
            f"{inventory_item.template_id!r} -> "
            f"{definition.target_map_id!r}"
        )
        return True

    def _handle_active_events_request(
        self, s: Session, payload: bytes
    ) -> None:
        if (
            len(payload) < 3
            or payload[0] != 0x8B
            or int.from_bytes(payload[1:3], "little")
            != ACTIVE_EVENTS_COMMAND
        ):
            raise ValueError("ActiveEvents request has an invalid header")
        update, progress, participation = self._event_initialization_state(s)
        # The client asks for this snapshot when its Events window (re)opens, so
        # the line tells us whether an open window re-reads progress at all.
        print(
            f"[{GAMEPLAY_SERVICE_NAME}] ActiveEvents request from {s.addr}: "
            f"{len(update.events)} event(s), "
            f"{len(progress.events)} progress entr(ies), "
            f"{len(participation.events)} participation entr(ies)"
        )
        update_packet, update_bits = encode_event_update(update)
        CharacterService._send_world_loot_state_batch(
            s, update_packet, update_bits, label="active-events-update"
        )
        packet, packet_bits = encode_server_command_batch((
            ServerCommand(
                EVENT_PROGRESS_INFO_COMMAND,
                progress,
                CharacterService._inventory_actor_id(s),
            ),
            ServerCommand(
                EVENT_PARTICIPATION_INFO_COMMAND,
                participation,
                CharacterService._inventory_actor_id(s),
            ),
        ), include_terminator=True)
        CharacterService._send_world_loot_state_batch(
            s, packet, packet_bits, label="active-events-state"
        )
        CharacterService._accept_gameplay_state_command(
            s, ACTIVE_EVENTS_COMMAND
        )

    def _handle_set_event_participation(
        self, s: Session, payload: bytes
    ) -> None:
        reader = BitReader(payload, len(payload) * 8)
        if reader.read_uint8() != 0x8B:
            raise ValueError("event participation is not a client command")
        command_id = int.from_bytes(reader.read_bytes(2), "little")
        if command_id != SET_EVENT_PARTICIPATION_COMMAND:
            raise ValueError(
                f"expected SetEventParticipation 0x0078, got 0x{command_id:04x}"
            )
        event_id = reader.read_uint32_le()
        participating = reader.read_bool()
        if reader.remaining:
            padding = reader.remaining
            if padding >= 8 or reader.read_bits(padding):
                raise ValueError("SetEventParticipation has trailing data")
        catalog = CharacterService._event_catalog(self)
        event = next(
            (
                value for value in catalog.active_events()
                if value.event_id == event_id
            ),
            None,
        )
        if event is None:
            raise ValueError(f"event {event_id} is not active")
        with s.flow_lock:
            participation_state = dict(s.gameplay_event_participation)
            participation_state[str(event_id)] = bool(participating)
            s.gameplay_event_participation = participation_state
        snapshot = catalog.participation_info(participation_state)
        packet, packet_bits = encode_server_command_batch((
            ServerCommand(
                EVENT_PARTICIPATION_INFO_COMMAND,
                snapshot,
                CharacterService._inventory_actor_id(s),
            ),
        ), include_terminator=True)
        CharacterService._send_world_loot_state_batch(
            s, packet, packet_bits, label="event-participation"
        )
        CharacterService._request_account_save(
            s, "event participation changed"
        )

    def _advance_event_progress(
        self,
        s: Session,
        *,
        collectible_id: str,
        amount: int,
    ) -> bool:
        catalog = CharacterService._event_catalog(self)
        with s.flow_lock:
            progress = copy.deepcopy(s.gameplay_event_progress)
            participation = dict(s.gameplay_event_participation)
            character = copy.deepcopy(s.gameplay_character)
            runtime = getattr(s, "gameplay_map_event_runtime", None)
            map_id = str(
                getattr(runtime, "map_id", "")
                or getattr(s, "gameplay_map", "")
                or ""
            )
            map_aliases = tuple(
                str(value or "")
                for value in (
                    getattr(s, "gameplay_map_access_group_id", ""),
                    getattr(s, "gameplay_map_access_id", ""),
                )
                if value
            )
        if character is None:
            return False
        class_name = CLASS_NAMES.get(int(character.class_id), "Mage")
        advance = catalog.advance(
            progress,
            collectible_id=collectible_id,
            amount=max(0, int(amount)),
            player_level=max(1, int(character.level)),
            class_name=class_name,
            map_id=map_id,
            map_aliases=map_aliases,
        )
        if advance is None:
            return False
        progress[str(advance.event.event_id)] = advance.progress
        with s.flow_lock:
            s.gameplay_event_progress = progress

        CharacterService._achievement_feed(
            self, s, "eventprogresscollected", (advance.event.template.resource_id,),
            progress=int(advance.progress["amount"]),
        )

        # Send the retail R225 progress-change notification, then refresh the
        # event's active state and authoritative progress/participation
        # snapshots so the open Events window and next map snapshot agree.
        event_update = next((
            entry for entry in catalog.event_update().events
            if int(entry.event_id) == int(advance.event.event_id)
        ), None)
        if event_update is not None:
            update_packet, update_bits = encode_event_update(
                EventUpdate((event_update,))
            )
            CharacterService._send_world_loot_state_batch(
                s, update_packet, update_bits, label="event-progress-update",
            )
        progress_snapshot = catalog.progress_info(
            progress,
            player_level=max(1, int(character.level)),
        )
        participation_snapshot = catalog.participation_info(participation)
        event_actor_id = CharacterService._inventory_actor_id(s)
        progress_commands = []
        progress_bar = advance.event.template.progress_bar(
            max(1, int(character.level))
        )
        currency_level = int(advance.progress["currency_level"])
        item_level = int(advance.progress["level"])
        wire_item_level = 0 if item_level == UINT32_MAX else item_level
        currency_rewards = (
            progress_bar.currency_rewards if progress_bar is not None else ()
        )
        currency_reward_levels = {
            int(reward.tier) for reward in currency_rewards
        }
        # R225's live progress path resolves the currency level through the
        # event template's CurrencyReward dictionary. A level with no authored
        # currency key (including UINT32_MAX before the first reward and on
        # Dragan's item-only main bar) asserts in the client. The full progress
        # snapshot below still carries the updated amount and item level.
        if currency_level in currency_reward_levels:
            progress_commands.append(ServerCommand(
                EVENT_PROGRESS_CHANGED_COMMAND,
                EventProgressChanged((
                    int(advance.event.event_id),
                    int(advance.progress["amount"]),
                    wire_item_level,
                    currency_level,
                )),
                event_actor_id,
            ))
        progress_commands.extend((
            ServerCommand(
                EVENT_PROGRESS_INFO_COMMAND,
                progress_snapshot,
                event_actor_id,
            ),
            ServerCommand(
                EVENT_PARTICIPATION_INFO_COMMAND,
                participation_snapshot,
                event_actor_id,
            ),
        ))
        packet, packet_bits = encode_server_command_batch(
            tuple(progress_commands), include_terminator=True
        )
        CharacterService._send_world_loot_state_batch(
            s, packet, packet_bits, label="event-progress"
        )

        item_definitions = tuple(
            RewardDefinition(
                f"event:{advance.event.event_id}:{reward.key}",
                reward.item_for_class(class_name),
                reward.amount,
            )
            for reward in advance.item_rewards
            if reward.item_for_class(class_name)
        )
        if item_definitions:
            CharacterService._deliver_rewards(
                self,
                s,
                item_definitions,
                claim_keys=None,
                label=f"event-{advance.event.event_id}-reward",
                enchant_equipment=True,
            )

        event_currency = sum(
            reward.amount for reward in advance.currency_rewards
        )
        if event_currency:
            with s.flow_lock:
                current = s.gameplay_currency_state
                if current is None:
                    raise ValueError("event currency state is unavailable")
                values = (
                    int(current.values[0]),
                    int(current.values[1]),
                    min(UINT32_MAX, int(current.values[2]) + event_currency),
                )
                updated = CurrencyChanged(
                    int(current.currency_type),
                    int(current.amount),
                    values,
                    int(current.delta),
                    False,
                    current.wallet_base,
                )
                s.gameplay_currency_state = updated
            packet, packet_bits = encode_server_command_batch((
                ServerCommand(
                    CURRENCY_CHANGED_COMMAND,
                    updated,
                    CharacterService._inventory_actor_id(s),
                ),
            ), include_terminator=True)
            CharacterService._send_world_loot_state_batch(
                s, packet, packet_bits, label="event-currency-reward"
            )

        CharacterService._request_account_save(s, "event progress changed")
        print(
            f"[{GAMEPLAY_SERVICE_NAME}] event {advance.event.event_id} "
            f"progress +{amount} {collectible_id!r} -> "
            f"{advance.progress['amount']}; item rewards="
            f"{[(value.item_id, value.amount) for value in item_definitions]}, "
            f"Draken={event_currency}"
        )
        return True


__all__ = ["EventService", "SET_EVENT_PARTICIPATION_COMMAND"]
