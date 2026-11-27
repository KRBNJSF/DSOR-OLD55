"""Map evidence for ClearRegion tasks whose declared map lacks the region.

A task's ``map`` attribute is normally where its objective lives, and the
quest filters keep using it. pw208-hide-and-seek-03-n declares
pw208_rangervillage_dun for every task, but the spawn area of its
ClearRegion only exists in pw208_lost_woods_dun_04: it is gated by event set
4088 (``pw208_hide_and_seek_03_spawn_enemies=True``), and that event is
started by the quest's own server signal while
``pw208-hide-and-seek-03-n:pw208-hide-and-seek-03-clear-01`` is not done.
The ranger village exports the same EventSets rows but no spawn source gated
by them.

A ClearRegion "lives" on a map that places one of its monster templates
(``_Instance_SpawnPoint.NpcId``/``_Instance_Monster.Id``) or whose spawn
source is gated by an event that a signal conditioned on this exact task
starts (``_Template_Signal.QuestTaskDone/QuestTaskNotDone`` ->
``_Template_Events.StartSignalId``). A task is relocated to the current map
only when every declared map is exported, none of them contains any of the
task's regions, and the current map contains all of them.

Explore triggers need no relocation: PlayerHitTrigger feeds the quest event
by trigger id on any map.
"""

from __future__ import annotations

from contextlib import closing
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
import sqlite3
from typing import TYPE_CHECKING

from dso_server.runtime import resident_content
from dso_server.gameplay.local_map_state import map_database_path
from dso_server.gameplay.map_event_state import (
    load_map_event_content,
    load_map_signal_catalog,
    map_key,
)
from dso_server.gameplay.quest_content import explore_trigger_for_task, load_quest_catalog
from dso_server.paths import DEFAULT_QUESTS_PATH

if TYPE_CHECKING:
    from dso_server.gameplay.local_monster_state import _MonsterSpawnArea


def _signature(path):
    path = resident_content.resolved(path)
    try:
        stat = resident_content.stat(path)
    except OSError:
        return None
    return str(path), stat.st_mtime_ns, stat.st_size


def _connect(signature):
    return closing(sqlite3.connect(f"file:{Path(signature[0]).as_posix()}?mode=ro", uri=True))


def _tokens(value):
    return tuple(part.strip() for part in str(value or "").split(";") if part.strip())


def _rows(database, sql):
    try:
        return database.execute(sql).fetchall()
    except sqlite3.Error:  # a table/column this export does not have
        return []


@lru_cache(maxsize=512)
def _map_spawn_content(map_signature):
    """(placed monster templates, events whose EventSet gates a spawn row)."""
    with _connect(map_signature) as database:
        placed = frozenset(str(row[0]).casefold() for row in (
            _rows(database, "SELECT NpcId FROM _Instance_SpawnPoint")
            + _rows(database, "SELECT Id FROM _Instance_Monster")) if row[0])
        gating = {int(row[0]) for table in ("_Instance_SpawnArea", "_Instance_SpawnPoint",
                                            "_Instance_Monster")
                  for row in _rows(database, f"SELECT EventSetRow FROM {table}")
                  if row[0] is not None and int(row[0]) >= 0}
        events = set()
        for row_id, flags in _rows(database, "SELECT Id, EventFlags FROM _Instance_EventSets"):
            try:
                if int(row_id) not in gating:
                    continue
            except (TypeError, ValueError):
                continue
            for flag in _tokens(flags):
                name, _, value = flag.partition("=")
                if value.strip().casefold() == "true":
                    events.add(name.strip().casefold())
    return placed, frozenset(events)


@lru_cache(maxsize=4)
def _task_started_events(static_signature):
    """``quest:task`` -> events started by signals conditioned on that task."""
    with _connect(static_signature) as database:
        signals = {}
        for signal_id, done, not_done in _rows(database, (
                "SELECT SignalId, QuestTaskDone, QuestTaskNotDone FROM _Template_Signal "
                "WHERE COALESCE(Enabled, 1) <> 0")):
            for task in _tokens(done) + _tokens(not_done):
                signals.setdefault(str(signal_id).casefold(), set()).add(task.casefold())
        result = {}
        for event_id, starts in _rows(database, "SELECT Id, StartSignalId FROM _Template_Events"):
            for signal in _tokens(starts):
                for task in signals.get(signal.casefold(), ()):
                    result.setdefault(task, set()).add(str(event_id).casefold())
    return {task: frozenset(events) for task, events in result.items()}


def _regions_on_map(static_database_path, map_id, quest, task):
    """Per-region containment on ``map_id``; None when it is not exported."""
    signature = _signature(map_database_path(static_database_path, map_id))
    static = _signature(static_database_path)
    if signature is None or static is None:
        return None
    placed, gated_events = _map_spawn_content(signature)
    own = _task_started_events(static).get(f"{quest.quest_id}:{task.title}".casefold(), frozenset())
    gated_here = bool(own & gated_events)
    return tuple(
        gated_here or bool({value.strip().casefold() for value in monsters.split(";")
                            if value.strip()} & placed)
        for monsters in task.clear_regions.values()
    )


def clear_region_relocated_to(static_database_path, quest, task, map_id):
    """Whether ``map_id`` hosts ClearRegions their declared map cannot contain."""
    if not task.clear_regions or not task.maps or not map_id:
        return False
    if map_key(map_id) in {map_key(value) for value in task.maps}:
        return False
    for declared in task.maps:
        found = _regions_on_map(static_database_path, declared, quest, task)
        if found is None or any(found):  # absent map = missing content
            return False
    found = _regions_on_map(static_database_path, map_id, quest, task)
    return bool(found) and all(found)


@dataclass(frozen=True)
class ClearRegionSpawn:
    templates: tuple[str, ...]
    areas: tuple[_MonsterSpawnArea, ...]

    def contains(self, position: tuple[float, float, float]) -> bool:
        return any(area.contains(position) for area in self.areas)


def _clear_spawn_list(name: str) -> str:
    # The R225 Jungle list spells one variant "areaclaer"; higher
    # difficulties use scale_areaclear with the same placement.
    name = name.casefold().removeprefix("scale_").replace("_", "")
    name = name.replace("areaclaer", "areaclear")
    return name if any(part in name for part in ("areaclear", "cleararea", "clearregion")) else ""


def _region_templates(monsters: str, known: frozenset[str]) -> tuple[str, ...]:
    result = []
    for template in _tokens(monsters.casefold()):
        if template in known:
            result.append(template)
            continue
        # Some Lor'Tac ClearRegion entries lost their semicolons. Recover
        # adjacent IDs only if every piece exists in the monster catalog.
        prefix = template.partition("_")[0] + "_"
        pieces = template.split(prefix)
        if len(pieces) > 2 and not pieces[0]:
            parts = tuple(prefix + part for part in pieces[1:])
            if all(part in known for part in parts):
                result.extend(parts)
    return tuple(dict.fromkeys(result))


def resolve_clear_region_spawns(
    static_database_path, map_id: str, areas: tuple[_MonsterSpawnArea, ...],
) -> dict[str, ClearRegionSpawn]:
    """Bind quest-specific density lists to map evidence for their objectives."""

    by_list: dict[str, list[_MonsterSpawnArea]] = {}
    for area in areas:
        name = _clear_spawn_list(area.spawn_list_id)
        if name:
            by_list.setdefault(name, []).append(area)
    if not by_list:
        return {}

    map_id = map_key(map_id)
    catalog = load_quest_catalog(DEFAULT_QUESTS_PATH)
    objectives = [
        (quest, tasks)
        for quest in catalog.quests.values()
        if not quest.bound_to_map
        and (tasks := tuple(
            task for task in quest.tasks if task.clear_regions and map_id in task.maps
        ))
    ]
    if not objectives:
        return {}
    content = load_map_event_content(static_database_path, map_id)
    signals = load_map_signal_catalog(static_database_path)
    triggers: dict[str, list[tuple[float, float, float]]] = {}
    for volume in content.trigger_volumes:
        if volume.triggered_event_id:
            triggers.setdefault(volume.triggered_event_id.casefold(), []).append(volume.matrix[12:15])
    props: dict[str, list[tuple[float, float, float]]] = {}
    for prop in content.props:
        props.setdefault(prop.instance_id.casefold(), []).append(prop.position)
    # A gated list may also identify its quest through its start signals.
    event_rules = {}
    for name, placements in by_list.items():
        event_rules[name] = tuple(
            rule
            for area in placements
            if (event_set := content.event_sets.get(area.event_set_row)) is not None
            for flag in event_set.required
            if (event := signals.event(flag)) is not None
            for start in event.start_signals
            if (rule := signals.rule(start)) is not None and rule.enabled
        )

    claims: dict[str, list[tuple[str, tuple[str, ...]]]] = {}
    for quest, tasks in objectives:
        for task in tasks:
            parents = {title.casefold() for title in task.pre_tasks}
            title = task.title.casefold()
            explored = []
            anchors = []
            for related in quest.tasks:
                if related.maps and map_id not in related.maps:
                    continue
                is_parent = related.title.casefold() in parents
                if is_parent:
                    trigger_ids = {
                        event.value.casefold()
                        for event in related.events if event.kind == "trigger"
                    }
                    trigger_ids.add(explore_trigger_for_task(quest, related).casefold())
                    explored.extend(point for trigger in trigger_ids for point in triggers.get(trigger, ()))
                if is_parent or any(before.casefold() == title for before in related.pre_tasks):
                    anchors.extend(
                        point for switch in related.switch_definitions
                        for point in props.get(switch.prop.casefold(), ())
                    )
            own_task = f"{quest.key}:{title}"
            previous_tasks = {f"{quest.key}:{parent}" for parent in parents}
            # An explicit task dependency on the start is stronger evidence
            # than the generic quest guard used by several successive waves.
            scripted = {
                name for name, rules in event_rules.items()
                if any(previous_tasks.intersection(rule.quest_task_done) for rule in rules)
            }
            if not scripted and len(tasks) == 1:
                scripted = {
                    name for name, rules in event_rules.items()
                    if any(
                        own_task in rule.quest_task_not_done
                        or quest.key in rule.quest_accepted
                        or (rule.event_type == "playeropenedquest" and quest.key in rule.params)
                        for rule in rules
                    )
                }
            if not scripted and len(tasks) > 1:
                # The first wave can be gated by the next clear task still
                # being pending, before any clear task is finished.
                next_tasks = {
                    f"{quest.key}:{other.title.casefold()}" for other in tasks
                    if title in {before.casefold() for before in other.pre_tasks}
                }
                scripted = {
                    name for name, rules in event_rules.items()
                    if any(
                        quest.key in rule.quest_accepted
                        and next_tasks.intersection(rule.quest_task_not_done)
                        for rule in rules
                    )
                }
            candidates = {
                name for name, placements in by_list.items()
                if any(area.contains(point) for area in placements for point in (explored or anchors))
                and (not event_rules[name] or name in scripted)
            } or scripted
            if len(candidates) == 1:
                claims.setdefault(next(iter(candidates)), []).extend(task.clear_regions.items())

    if not claims:
        return {}
    with closing(sqlite3.connect(Path(static_database_path).resolve().as_uri() + "?mode=ro", uri=True)) as db:
        known = frozenset(
            str(row[0]).casefold() for row in _rows(db, "SELECT Id FROM _Template_Monster")
        )
    bindings = {}
    for name, regions in claims.items():
        pools = {region.casefold(): _region_templates(monsters, known) for region, monsters in regions}
        # If distinct objectives disagree on a list's population, there is
        # insufficient evidence to override the map's spawn list.
        if len({frozenset(templates) for templates in pools.values()}) != 1:
            continue
        for region, templates in pools.items():
            if templates:
                bindings[region] = ClearRegionSpawn(templates, tuple(by_list[name]))
    return bindings


__all__ = ["ClearRegionSpawn", "clear_region_relocated_to", "resolve_clear_region_spawns"]
