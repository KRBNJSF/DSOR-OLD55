"""Reset per-character progress when a scheduled event run changes state."""

from __future__ import annotations

import copy
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
import sqlite3
from typing import Iterable

from dso_server.gameplay.map_event_state import map_key
from dso_server.gameplay.map_unlocks import quest_map_unlocks
from dso_server.gameplay.quest_content import (
    QUEST_STATE_CLOSED,
    load_quest_catalog,
)
from dso_server.paths import DEFAULT_QUESTS_PATH
from dso_server.protocol.commerce_protocol import load_purchase_item_definition
from dso_server.protocol.inventory_codec import owned_inventory_items
from dso_server.protocol.inventory_economy_protocol import InventoryMutationBuilder
from dso_server.protocol.world_loot_protocol import quest_item_template_id


@dataclass(frozen=True)
class EventRunResetPlan:
    event_instance_ids: frozenset[str]
    quest_ids: frozenset[str]
    map_unlock_ids: frozenset[str]


def event_run_transitions(previous, current, *, now=None) -> tuple:
    """Runs whose active status changed, including new activations.

    A new activation is a fresh run even when CMS reuses its instance row.
    """

    if previous is None:
        return ()
    now = now or datetime.now(timezone.utc)
    old_events = {event.event_id: event for event in previous.events}
    new_events = {event.event_id: event for event in current.events}
    transitions = []
    for event_id in old_events.keys() | new_events.keys():
        old = old_events.get(event_id)
        new = new_events.get(event_id)
        was_active = bool(old and old.active_at(now))
        is_active = bool(new and new.active_at(now))
        if was_active != is_active:
            transitions.append(new or old)
    return tuple(transitions)


def build_event_run_reset_plan(
    static_database_path: str | Path,
    *,
    events: Iterable = (),
    event_templates: Iterable[str] = (),
    quests_path: str | Path | None = None,
) -> EventRunResetPlan:
    """Resolve the event's quest chain and the map gates those quests grant."""

    runs = tuple(events)
    instance_ids = frozenset(str(event.event_id) for event in runs)
    templates = {
        str(event.template.resource_id).strip().casefold()
        for event in runs
        if getattr(event, "template", None) is not None
    }
    # CMS event tags are also published as active event flags and can be the
    # identifiers stored on quest definitions. Include them in the transition
    # plan so tagged quest chains are reset together with their parent run.
    templates.update(
        str(value).strip().casefold()
        for event in runs
        for value in getattr(event, "tags", ())
        if str(value).strip()
    )
    templates.update(
        str(value).strip().casefold()
        for value in event_templates
        if str(value).strip()
    )
    if not templates:
        return EventRunResetPlan(instance_ids, frozenset(), frozenset())

    catalog = load_quest_catalog(quests_path or DEFAULT_QUESTS_PATH)
    by_key = {quest.key: quest for quest in catalog.quests.values()}
    templates = {value.casefold() for value in templates}
    quest_ids = {
        quest.key
        for quest in by_key.values()
        if templates.intersection(_event_tokens(quest.event_id))
    }

    # Some one-time event chains put ``event`` only on their first quest.
    # Include their linked local/event/heroic stages so later objectives,
    # doors, and quest-state records also restart with the event.
    requiring: dict[str, set[str]] = {}
    for quest in by_key.values():
        for requirement in quest.required:
            requiring.setdefault(str(requirement).casefold(), set()).add(
                quest.key
            )
    branch_types = {"event", "local", "heroic"}
    frontier = list(quest_ids)
    while frontier:
        current_id = frontier.pop()
        quest = by_key.get(current_id)
        if quest is None:
            continue
        for linked_id in (*quest.followups, *requiring.get(current_id, ())):
            linked = by_key.get(str(linked_id).casefold())
            if (
                linked is None
                or linked.key in quest_ids
                or linked.repeatable
                or linked.quest_type.casefold() not in branch_types
            ):
                continue
            quest_ids.add(linked.key)
            frontier.append(linked.key)

    try:
        unlocks = {
            map_key(value)
            for value in quest_map_unlocks(
                str(static_database_path), quest_ids,
            )
            if map_key(value)
        }
    except (OSError, ValueError, sqlite3.Error):
        unlocks = set()
    return EventRunResetPlan(
        instance_ids, frozenset(quest_ids), frozenset(unlocks),
    )


def _event_tokens(value: object) -> frozenset[str]:
    return frozenset(
        token.strip().casefold()
        for token in str(value or "").replace(",", ";").replace(" ", ";").split(";")
        if token.strip()
    )


def _quest_state(progress) -> int:
    if isinstance(progress, dict):
        return int(progress.get("state", -1))
    return int(getattr(progress, "state", -1))


def _quest_item_templates(quest) -> set[str]:
    templates = set()
    for task in quest.tasks:
        for event in task.events:
            templates.update(drop.item_id for drop in event.drops)
            if event.kind == "collect":
                templates.add(event.value)
        for barter in task.barters:
            templates.update(barter.items)
        for switch in task.switch_definitions:
            if switch.item:
                templates.add(switch.item)
    return {
        quest_item_template_id(value).casefold()
        for value in templates if value
    }


def _event_quest_inventory_mutation(
    inventory, next_item_id, quest_ids, quest_log, quest_catalog,
    static_database_path,
):
    """Remove event-owned items while retaining items needed by other quests."""

    if inventory is None or not quest_ids:
        return None
    items = tuple(owned_inventory_items(inventory))
    remove = {
        int(item.item_id)
        for item in items
        if str(getattr(item, "quest_id", "") or "").casefold() in quest_ids
    }
    legacy = set()
    for quest_id in quest_ids:
        quest = quest_catalog.quest(quest_id)
        if quest is not None:
            legacy.update(_quest_item_templates(quest))
    for quest_id, progress in quest_log.items():
        if str(quest_id).casefold() in quest_ids or _quest_state(progress) == QUEST_STATE_CLOSED:
            continue
        quest = quest_catalog.quest(quest_id)
        if quest is not None:
            legacy.difference_update(_quest_item_templates(quest))
    legacy_item_templates = {
        str(item.template_id).casefold(): str(item.template_id)
        for item in items
        if not getattr(item, "quest_id", "")
        and str(item.template_id).casefold() in legacy
    }
    for template_key, template_id in legacy_item_templates.items():
        try:
            definition = load_purchase_item_definition(
                static_database_path, template_id,
            )
        except (OSError, ValueError, sqlite3.Error):
            continue
        if definition.item_category == "QuestItem":
            remove.update(
                int(item.item_id)
                for item in items
                if not getattr(item, "quest_id", "")
                and str(item.template_id).casefold() == template_key
            )
    if not remove:
        return None

    builder = InventoryMutationBuilder(inventory, next_item_id)
    removed_ingredients = {
        item.template_id for item in inventory.items
        if int(item.item_id) in remove and int(item.item_id) in inventory.field_180
    }
    for item in inventory.items:
        if int(item.item_id) in remove:
            builder.consume(int(item.item_id))
    for name in ("premium_inventory_overflow", "premium_storage_overflow"):
        setattr(
            builder.inventory, name,
            [item for item in getattr(builder.inventory, name)
             if int(item.item_id) not in remove],
        )
    remaining_ingredients = {
        item.template_id for item in builder.inventory.items
        if int(item.item_id) in builder.inventory.field_180
    }
    builder.inventory.field_1a0 = [
        template for template in builder.inventory.field_1a0
        if template not in removed_ingredients - remaining_ingredients
    ]
    return builder.finish()


def _map_unlocks_to_revoke(closed_quests, plan, static_database_path):
    if not plan.map_unlock_ids:
        return frozenset()
    independent = {
        str(quest_id).casefold()
        for quest_id in closed_quests
        if str(quest_id).casefold() not in plan.quest_ids
    }
    try:
        preserved = {
            map_key(value)
            for value in quest_map_unlocks(
                str(static_database_path), independent,
            )
            if map_key(value)
        }
    except (OSError, ValueError, sqlite3.Error):
        # If map ownership cannot be resolved, keep unlocks. This avoids
        # revoking a map that another completed quest also grants.
        return frozenset()
    return plan.map_unlock_ids - preserved


def reset_saved_account_state(
    state, plan, static_database_path, *, quests_path=None,
) -> bool:
    """Reset one persisted character snapshot, preserving unrelated unlocks."""

    changed = False
    for event_id in plan.event_instance_ids:
        changed |= state.event_progress.pop(event_id, None) is not None
        changed |= state.event_participation.pop(event_id, None) is not None

    closed_quests = {
        str(quest_id).casefold()
        for quest_id, progress in state.quest_log.items()
        if int(progress.get("state", -1)) == QUEST_STATE_CLOSED
    }
    for quest_id in tuple(state.quest_log):
        if str(quest_id).casefold() in plan.quest_ids:
            state.quest_log.pop(quest_id, None)
            changed = True

    inventory_mutation = _event_quest_inventory_mutation(
        state.inventory, state.next_item_id, plan.quest_ids,
        state.quest_log, load_quest_catalog(quests_path or DEFAULT_QUESTS_PATH),
        static_database_path,
    )
    if inventory_mutation is not None:
        state.inventory = inventory_mutation.inventory
        state.next_item_id = inventory_mutation.next_item_id
        changed = True

    revoke = _map_unlocks_to_revoke(
        closed_quests, plan, static_database_path,
    )
    unlocked = tuple(
        value for value in state.unlocked_maps
        if map_key(value) not in revoke
    )
    if unlocked != state.unlocked_maps:
        state.unlocked_maps = unlocked
        changed = True
    return changed


def reset_session_event_state(
    session, plan, static_database_path, *, quests_path=None,
):
    """Apply the same reset to live gameplay state; caller owns mutation gate."""

    from dso_server.gameplay.quest_content import QUEST_STATE_CLOSED

    with session.flow_lock:
        progress = dict(getattr(session, "gameplay_event_progress", {}) or {})
        participation = dict(
            getattr(session, "gameplay_event_participation", {}) or {}
        )
        changed = False
        for event_id in plan.event_instance_ids:
            changed |= progress.pop(event_id, None) is not None
            changed |= participation.pop(event_id, None) is not None
        if changed:
            session.gameplay_event_progress = progress
            session.gameplay_event_participation = participation

        live = getattr(session, "gameplay_quest_log", None) or {}
        dormant = getattr(session, "gameplay_dormant_quests", None) or {}
        all_progress = (*live.items(), *dormant.items())
        closed_quests = {
            str(quest_id).casefold()
            for quest_id, value in all_progress
            if value.state == QUEST_STATE_CLOSED
        }
        removed_quests = set()
        for log in (live, dormant):
            for quest_id in tuple(log):
                if str(quest_id).casefold() in plan.quest_ids:
                    log.pop(quest_id, None)
                    removed_quests.add(str(quest_id).casefold())
                    changed = True

        inventory_mutation = _event_quest_inventory_mutation(
            getattr(session, "gameplay_inventory", None),
            getattr(session, "gameplay_next_item_id", 0),
            plan.quest_ids,
            {**dormant, **live},
            load_quest_catalog(quests_path or DEFAULT_QUESTS_PATH),
            static_database_path,
        )
        if inventory_mutation is not None:
            session.gameplay_inventory = inventory_mutation.inventory
            session.gameplay_next_item_id = inventory_mutation.next_item_id
            changed = True
        world_loot = getattr(session, "gameplay_world_loot", {})
        removed_drops = [
            item_id for item_id, drop in world_loot.items()
            if str(getattr(drop, "quest_id", "") or "").casefold() in plan.quest_ids
        ]
        for item_id in removed_drops:
            del world_loot[item_id]
        if removed_drops:
            changed = True
        tracking = getattr(session, "gameplay_quest_tracking", None)
        if tracking and str(tracking[0]).casefold() in plan.quest_ids:
            session.gameplay_quest_tracking = None
            changed = True

        revoke = _map_unlocks_to_revoke(
            closed_quests, plan, static_database_path,
        )
        unlocked_maps = getattr(session, "gameplay_unlocked_maps", set())
        before = len(unlocked_maps)
        unlocked_maps.difference_update(revoke)
        changed |= len(unlocked_maps) != before
    return (
        changed, frozenset(removed_quests), inventory_mutation,
        bool(removed_drops),
    )


def reset_account_store(
    store, plan, static_database_path, *, quests_path=None,
) -> int:
    """Queue and flush event cleanup for every saved (online or offline) toon."""

    if store is None or not plan.event_instance_ids and not plan.quest_ids:
        return 0
    changed_count = 0
    with store.lock:
        for character_id, state in tuple(store.states.items()):
            updated = copy.deepcopy(state)
            if not reset_saved_account_state(
                updated, plan, static_database_path,
                quests_path=quests_path,
            ):
                continue
            store.put(updated)
            changed_count += 1
    if changed_count:
        store.flush()
    return changed_count
