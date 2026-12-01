"""Publish CMS schedule changes through native online event/status commands."""

from dataclasses import replace
from datetime import datetime, timezone

from dso_server.gameplay.event_run_reset import (
    build_event_run_reset_plan,
    event_run_transitions,
    reset_session_event_state,
)
from dso_server.gameplay.quest_content import (
    NO_TIMESTAMP,
    QUEST_STATE_CANCELLED,
)
from dso_server.gameplay.event_system import event_status_effect_specs, event_status_entry
from dso_server.protocol.gameplay_protocol import StatusEffect, encode_status_effect_batch
from dso_server.protocol.inventory_codec import INVENTORY_INFO_COMMAND
from dso_server.protocol.player_init_protocol import (
    CHAPTER_PROGRESS_COMMAND, EVENT_PROGRESS_INFO_COMMAND,
    EVENT_PARTICIPATION_INFO_COMMAND, EventUpdate,
    Notification, ServerCommand, encode_event_update, encode_server_command_batch,
)
from dso_server.protocol.quest_protocol import QUEST_UPDATE_COMMAND, QuestUpdate
from dso_server.protocol.reward_protocol import NOTIFICATION_COMMAND
from dso_server.runtime.context import CharacterService
from dso_server.services.admin_live import ready
from dso_server.services.events import EventService
from dso_server.services.player_persistence import PlayerPersistenceService


def refresh_session_events(
    server, s, cid, context, previous, catalog, *, reset_plan=None,
):
    if not server.is_session_current(s):
        return False
    with s.flow_lock:
        if not ready(s, cid) or context != (s.gameplay_map, s.gameplay_chase_generation):
            return False
        level = s.gameplay_character.level
    specs = event_status_effect_specs(catalog, server.static_database_path, player_level=level)
    desired = {(spec.effect_id, spec.values): spec for spec in specs}
    with s.flow_lock:
        if not ready(s, cid) or context != (s.gameplay_map, s.gameplay_chase_generation):
            return False
        s.gameplay_event_catalog = catalog
    if reset_plan is None:
        transitions = event_run_transitions(previous, catalog)
        reset_plan = build_event_run_reset_plan(
            server.static_database_path,
            events=transitions,
            quests_path=getattr(server, "quests_path", None),
        )
    reset_changed, removed_quests, inventory_mutation, removed_drops = reset_session_event_state(
        s, reset_plan, server.static_database_path,
        quests_path=getattr(server, "quests_path", None),
    )
    if reset_changed:
        quest_catalog = server._quest_catalog()
        quest_commands = []
        if inventory_mutation is not None:
            quest_commands.extend(
                ServerCommand(
                    INVENTORY_INFO_COMMAND, record,
                    CharacterService._inventory_actor_id(s),
                )
                for record in (inventory_mutation.delta, inventory_mutation.final)
            )
        quest_commands.extend(
            ServerCommand(
                QUEST_UPDATE_COMMAND,
                QuestUpdate.quest_state(
                    quest_catalog.quest(quest_id).quest_id,
                    QUEST_STATE_CANCELLED,
                    NO_TIMESTAMP,
                ),
                1,
            )
            for quest_id in sorted(removed_quests)
            if quest_catalog.quest(quest_id) is not None
        )
        quest_commands.extend(server._quest_npc_info_commands(s))
        quest_commands.append(ServerCommand(
            CHAPTER_PROGRESS_COMMAND,
            server._quest_chapter_progress(s),
            1,
        ))
        server._send_quest_commands(
            s, quest_commands, label="event-run-reset",
        )
        CharacterService._quest_refresh_event_state(server, s)
        server._quest_spawn_revealed_npcs(s)
        server._quest_refresh_map_phases(s)
        server._quest_sync_props(s)
        if removed_drops:
            CharacterService._reconcile_world_loot_visibility(
                s, label="event-run-reset",
            )
        runtime = getattr(s, "gameplay_map_event_runtime", None)
        if runtime is not None:
            CharacterService._publish_map_exits(server, runtime, (s,))
        PlayerPersistenceService._persist_gameplay_session(
            server, s, reason="event run progress reset", flush=True,
        )
    with s.flow_lock:
        if not ready(s, cid) or context != (s.gameplay_map, s.gameplay_chase_generation):
            return False
        changes, keep = [], set()
        for instance_id in tuple(s.gameplay_event_status_effect_instance_ids):
            entry = s.gameplay_persistent_status_effects.get(instance_id)
            if entry is None:
                continue
            key = (entry.effect_id, tuple(entry.values))
            if key in desired:
                desired.pop(key)
                keep.add(instance_id)
            else:
                s.gameplay_persistent_status_effects.pop(instance_id)
                changes.append(replace(entry, has_details=False, values=()))
        for spec in desired.values():
            instance_id = s.gameplay_next_status_effect_instance_id
            s.gameplay_next_status_effect_instance_id += 1
            entry = event_status_entry(spec, instance_id=instance_id, actor_id=1)
            s.gameplay_persistent_status_effects[instance_id] = entry
            keep.add(instance_id)
            changes.append(entry)
        s.gameplay_event_status_effect_instance_ids = keep
    if changes:
        status = StatusEffect(clear_existing=False, entries=tuple(changes))
        s.send_reliable_ordered(encode_status_effect_batch(status, actor_id=1), track=True, label="admin-event-effects")
        if s.gameplay_presence_callback is not None:
            s.gameplay_presence_callback(s, ("status_effects", (status,)))
    CharacterService._refresh_moon_attire_deadline(s, catalog)
    update, progress, participation = EventService._event_initialization_state(server, s)
    current_ids = {entry.event_id for entry in update.events}
    # EventUpdate also carries incremental activations. Explicitly send the
    # removed global instances as inactive; omission alone may leave client UI.
    now = datetime.now(timezone.utc)
    ended = (now.year, now.month, now.day, now.hour, now.minute, now.second)
    removed = tuple(replace(entry, flags=(False, *entry.flags[1:]), ends_at=ended)
                    for entry in previous.event_update().events if entry.event_id not in current_ids)
    packet, bits = encode_event_update(EventUpdate((*update.events, *removed)))
    s.send_reliable_ordered_split(packet, total_bit_length=bits, track=True, label_prefix="admin-events-update")
    commands = [
        ServerCommand(
            EVENT_PROGRESS_INFO_COMMAND, progress,
            CharacterService._inventory_actor_id(s),
        ),
        ServerCommand(
            EVENT_PARTICIPATION_INFO_COMMAND, participation,
            CharacterService._inventory_actor_id(s),
        ),
    ]
    notifications = EventService._event_notification_entries_for_session(server, s, s.gameplay_character)
    if notifications:
        commands.append(ServerCommand(NOTIFICATION_COMMAND, Notification(1, notifications), 0))
    packet, bits = encode_server_command_batch(tuple(commands), include_terminator=True)
    s.send_reliable_ordered_split(packet, total_bit_length=bits, track=True, label_prefix="admin-events-state")
    return True
