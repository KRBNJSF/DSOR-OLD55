"""Live quest mutations shared by CMS and map-worker control handlers."""

from dso_server.gameplay.quest_content import (
    QUEST_STATE_ACCEPTED,
    QUEST_STATE_CANCELLED,
    QUEST_STATE_CLOSED,
    QUEST_STATE_FINISHED,
    NO_TIMESTAMP,
    QuestProgress,
)
from dso_server.protocol.player_init_protocol import (
    CHAPTER_PROGRESS_COMMAND,
    ServerCommand,
)
from dso_server.protocol.quest_protocol import QUEST_UPDATE_COMMAND, QuestUpdate
from dso_server.services.admin_live import ready
from dso_server.services.player_persistence import PlayerPersistenceService
from dso_server.services.quests import _quest_log


def replay_completed_quest_locked(server, session, character_id, quest_id):
    """Remove one completed quest from a live session so it can be replayed.

    Caller must hold ``session.gameplay_mutation_lock``. Rewards and permanent
    map unlocks are intentionally left untouched.
    """
    if not server.is_session_current(session):
        raise ValueError("character session changed; refresh and retry")
    if not isinstance(quest_id, str) or not quest_id.strip():
        raise ValueError("select a completed quest")
    quest = server._quest_catalog().quest(quest_id.strip())
    if quest is None:
        raise ValueError("selected quest is not in the quest catalog")

    with session.flow_lock:
        if not ready(session, character_id):
            raise ValueError("character must remain fully loaded in a map")
        log = _quest_log(session)
        stored_id = next(
            (key for key in log if str(key).casefold() == quest.key), None,
        )
        progress = log.get(stored_id) if stored_id is not None else None
        if progress is None or progress.state != QUEST_STATE_CLOSED:
            raise ValueError("selected quest is no longer completed")
        del log[stored_id]

        tracking = getattr(session, "gameplay_quest_tracking", None)
        if tracking and str(tracking[0]).casefold() == quest.key:
            session.gameplay_quest_tracking = None
        commands = [ServerCommand(
            QUEST_UPDATE_COMMAND,
            QuestUpdate.quest_state(
                quest.quest_id, QUEST_STATE_CANCELLED, NO_TIMESTAMP,
            ),
            1,
        )]
        commands.extend(server._quest_npc_info_commands(session))
        commands.append(ServerCommand(
            CHAPTER_PROGRESS_COMMAND, server._quest_chapter_progress(session), 1,
        ))

    PlayerPersistenceService._persist_gameplay_session(
        server, session, reason="CMS selected quest reset for replay", flush=True,
    )
    # Quest-derived map events and NPC offers must be recalculated after the
    # completed record disappears, while the client is still on this map.
    server._quest_refresh_event_state(session)
    server._send_quest_commands(
        session, commands, label="admin-quest-replay-reset",
    )
    server._quest_spawn_revealed_npcs(session)
    server._quest_refresh_map_phases(session)
    server._quest_sync_props(session)
    return {"ok": True, "quest_id": quest.quest_id, "online": True}


def complete_active_quests_locked(server, session, character_id):
    """Complete the session's open quests through the normal reward pipeline.

    Caller must hold ``session.gameplay_mutation_lock``.
    """
    if not server.is_session_current(session):
        raise ValueError("character session changed; refresh and retry")
    active, completed, failed = [], [], []
    catalog = server._quest_catalog()
    with session.flow_lock:
        if not ready(session, character_id):
            raise ValueError("character must remain fully loaded in a map")
        for quest_id, progress in _quest_log(session).items():
            if progress.state not in (QUEST_STATE_ACCEPTED, QUEST_STATE_FINISHED):
                continue
            quest = catalog.quest(quest_id)
            if quest is None:
                failed.append(quest_id)
                continue
            progress.finished_mask = sum(1 << task.index for task in quest.tasks)
            active.append(quest.quest_id)
    if not active and not failed:
        raise ValueError("character has no active quests")
    for quest_id in active:
        try:
            closed = server._quest_turn_in(session, quest_id)
        except Exception:
            closed = False
        (completed if closed else failed).append(quest_id)
    PlayerPersistenceService._persist_gameplay_session(
        server, session, reason="CMS active quests completed", flush=True
    )
    return {"ok": True, "completed": len(completed), "failed": failed}


def complete_main_quests_locked(server, session, character_id, quest_ids, stamp):
    """Close the CMS main-story selection and refresh the live client state.

    Caller must hold ``session.gameplay_mutation_lock``. The selection is made
    and class-filtered by the authenticated CMS request before crossing IPC.
    """
    if not server.is_session_current(session):
        raise ValueError("character session changed; refresh and retry")
    if not isinstance(quest_ids, (list, tuple)) or not all(
        isinstance(quest_id, str) for quest_id in quest_ids
    ):
        raise ValueError("invalid main quest selection")
    if not isinstance(stamp, str) or not stamp:
        raise ValueError("invalid quest completion timestamp")
    catalog = server._quest_catalog()
    selected = {quest_id.casefold() for quest_id in quest_ids}
    quests = tuple(
        quest for quest in catalog.quests.values()
        if quest.key in selected and not quest.repeatable
    )
    if not quests:
        raise ValueError("no main story quests are available")

    newly_completed = 0
    newly_closed = []
    with session.flow_lock:
        if not ready(session, character_id):
            raise ValueError("character must remain fully loaded in a map")
        log = _quest_log(session)
        commands = []
        for quest in quests:
            progress = log.get(quest.quest_id)
            if progress is None or progress.state != QUEST_STATE_CLOSED:
                newly_completed += 1
                newly_closed.append(quest)
            finished_mask = sum(1 << task.index for task in quest.tasks)
            if progress is None:
                progress = QuestProgress(quest.quest_id)
                log[quest.quest_id] = progress
            progress.state = QUEST_STATE_CLOSED
            progress.finished_mask = finished_mask
            progress.completed_at = stamp
            progress.tokens.clear()
            commands.append(ServerCommand(
                QUEST_UPDATE_COMMAND,
                QuestUpdate.quest_state(quest.quest_id, QUEST_STATE_CLOSED, stamp),
                1,
            ))
        commands.extend(server._quest_npc_info_commands(session))
        commands.append(ServerCommand(
            CHAPTER_PROGRESS_COMMAND, server._quest_chapter_progress(session), 1,
        ))
    for quest in quests:
        server._quest_unlock_maps(session, quest.quest_id)
    # Main-story doors opened while taking a quest stay open after its
    # turn-in; start the authored exits this grant satisfies right away.
    runtime = getattr(session, "gameplay_map_event_runtime", None)
    if runtime is not None:
        server._reveal_durable_exit_events(session, runtime)
    PlayerPersistenceService._persist_gameplay_session(
        server, session, reason="CMS main quests completed", flush=True,
    )
    server._send_quest_commands(
        session, commands, label="admin-main-quests-completed",
    )
    for quest in newly_closed:
        server._quest_fire_signal(session, "PlayerClosedQuest", (quest.quest_id,))
    server._quest_spawn_revealed_npcs(session)
    server._quest_refresh_map_phases(session)
    server._quest_sync_props(session)
    return {
        "ok": True,
        "quest_count": len(quests),
        "newly_completed": newly_completed,
        "online": True,
    }


def undo_main_quests_locked(server, session, character_id, quest_ids):
    """Remove completed main-story records so the story can be replayed.

    Caller must hold ``session.gameplay_mutation_lock``. Rewards and permanent
    map unlocks are left untouched.
    """
    if not server.is_session_current(session):
        raise ValueError("character session changed; refresh and retry")
    if not isinstance(quest_ids, (list, tuple)) or not all(
        isinstance(quest_id, str) for quest_id in quest_ids
    ):
        raise ValueError("invalid main quest selection")
    selected = {quest_id.casefold() for quest_id in quest_ids}
    with session.flow_lock:
        if not ready(session, character_id):
            raise ValueError("character must remain fully loaded in a map")
        log = _quest_log(session)
        undone = []
        for quest_id, progress in tuple(log.items()):
            if quest_id.casefold() not in selected:
                continue
            if progress.state != QUEST_STATE_CLOSED:
                continue
            del log[quest_id]
            undone.append(quest_id)
        if not undone:
            raise ValueError("character has no completed main quests to undo")
        tracking = getattr(session, "gameplay_quest_tracking", None)
        if tracking and str(tracking[0]).casefold() in {
            quest_id.casefold() for quest_id in undone
        }:
            session.gameplay_quest_tracking = None
        commands = [ServerCommand(
            QUEST_UPDATE_COMMAND,
            QuestUpdate.quest_state(quest_id, QUEST_STATE_CANCELLED, NO_TIMESTAMP),
            1,
        ) for quest_id in undone]
        commands.extend(server._quest_npc_info_commands(session))
        commands.append(ServerCommand(
            CHAPTER_PROGRESS_COMMAND, server._quest_chapter_progress(session), 1,
        ))
    PlayerPersistenceService._persist_gameplay_session(
        server, session, reason="CMS main quests undone", flush=True,
    )
    server._send_quest_commands(session, commands, label="admin-main-quests-undone")
    server._quest_spawn_revealed_npcs(session)
    server._quest_refresh_map_phases(session)
    server._quest_sync_props(session)
    return {"ok": True, "undone": len(undone), "online": True}


def complete_ammon_parallel_world_quests_locked(
    server, session, character_id, quest_ids, stamp,
):
    """Close selected PW quests and refresh the live client state.

    Caller must hold ``session.gameplay_mutation_lock``. Quest IDs are selected
    and class-filtered by the authenticated CMS request before crossing IPC.
    """
    if not server.is_session_current(session):
        raise ValueError("character session changed; refresh and retry")
    if not isinstance(quest_ids, (list, tuple)) or not all(
        isinstance(quest_id, str) for quest_id in quest_ids
    ):
        raise ValueError("invalid Parallel Worlds quest selection")
    if not isinstance(stamp, str) or not stamp:
        raise ValueError("invalid quest completion timestamp")
    catalog = server._quest_catalog()
    selected = {quest_id.casefold() for quest_id in quest_ids}
    quests = tuple(
        quest for quest in catalog.quests.values()
        if quest.quest_id.casefold() in selected and not quest.repeatable
    )
    if not quests:
        raise ValueError("no Ammon Parallel Worlds quests are available")

    newly_completed = 0
    with session.flow_lock:
        if not ready(session, character_id):
            raise ValueError("character must remain fully loaded in a map")
        log = _quest_log(session)
        commands = []
        for quest in quests:
            progress = log.get(quest.quest_id)
            if progress is None or progress.state != QUEST_STATE_CLOSED:
                newly_completed += 1
            finished_mask = sum(1 << task.index for task in quest.tasks)
            if progress is None:
                progress = QuestProgress(quest.quest_id)
                log[quest.quest_id] = progress
            progress.state = QUEST_STATE_CLOSED
            progress.finished_mask = finished_mask
            progress.completed_at = stamp
            progress.tokens.clear()
            commands.append(ServerCommand(
                QUEST_UPDATE_COMMAND,
                QuestUpdate.quest_state(quest.quest_id, QUEST_STATE_CLOSED, stamp),
                1,
            ))
        commands.extend(server._quest_npc_info_commands(session))
        commands.append(ServerCommand(
            CHAPTER_PROGRESS_COMMAND, server._quest_chapter_progress(session), 1,
        ))
    for quest in quests:
        server._quest_unlock_maps(session, quest.quest_id)
    # Hub portals opened by taking an unlock quest stay open after its
    # turn-in; start them now so the current instance reflects the grant.
    runtime = getattr(session, "gameplay_map_event_runtime", None)
    if runtime is not None:
        server._reveal_durable_exit_events(session, runtime)
    server._quest_spawn_revealed_npcs(session)
    server._quest_refresh_map_phases(session)
    server._quest_sync_props(session)
    PlayerPersistenceService._persist_gameplay_session(
        server, session,
        reason="CMS Ammon Parallel Worlds quests completed", flush=True,
    )
    server._send_quest_commands(
        session, commands, label="admin-ammon-pw-quests-completed",
    )
    return {
        "ok": True,
        "quest_count": len(quests),
        "newly_completed": newly_completed,
    }
