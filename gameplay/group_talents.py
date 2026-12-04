"""Runtime helpers for the Group talent tree's party auras.

The selected Group Aura nodes install their hidden ``*_trigger`` and stack
effects on the owner. Those effects only fill ActorVariables; the visible
stat program is the opposing ``*_effect`` status. Build that receiver status
from the selected rank so every grouped player's authoritative combat
snapshot includes the same aura the client displays.
"""

from __future__ import annotations

import sqlite3
from functools import lru_cache
from pathlib import Path
from typing import Iterable

from dso_server.gameplay.local_combat_state import LocalCombatState
from dso_server.persistence.readonly_db import connect
from dso_server.runtime import file_revisions
from dso_server.protocol.player_init_protocol import (
    StatusEffectEntry,
    TalentSelectionEntry,
)
from dso_server.protocol.talent_protocol import TalentDatabase


GROUP_TALENT_RANGE = 20.0


@lru_cache(maxsize=8)
def _group_talent_effect_ids_cached(
    database_path: str, mtime_ns: int, size: int,
) -> frozenset[int]:
    del mtime_ns, size
    with connect(database_path) as database:
        rows = database.execute("""
            SELECT DISTINCT effect.rowid - 1
            FROM _Template_StatusEffect AS effect
            JOIN (
                SELECT BaseStatusEffectId AS Id
                FROM _Template_Talents WHERE TalentCategory = 'Group'
                UNION
                SELECT StackStatusEffectId AS Id
                FROM _Template_Talents WHERE TalentCategory = 'Group'
            ) AS talent_effect ON talent_effect.Id = effect.Id
        """).fetchall()
    return frozenset(int(row[0]) for row in rows)


def group_talent_effect_ids(database_path: str | Path) -> frozenset[int]:
    """Wire ids for Group-tree effects, used to gate them by party range.

    ``_active_skill_modifier_sources`` calls this for every damage event while
    no group is in range, which is every hit of a solo fight. Resolving the
    path and stat()-ing the database on each call cost 67 us, and the 08:46
    stress log made it the single hottest site in the process: 50.4% of the
    gameplay-deadline thread, ahead of the outbound drain. The catalog is
    already cached; only the key was being recomputed, so take the key from
    the shared revision table (runtime/file_revisions.py) the way the other
    content loaders do.
    """

    resolved = file_revisions.resolved_path(str(database_path))
    revision = file_revisions.observed_revision(resolved)
    if revision is None:
        return frozenset()
    return _group_talent_effect_ids_cached(str(resolved), *revision)


def _actor_variable_updates(
    program: str,
    variables: dict[str, float],
    *,
    details: tuple[float, ...] = (),
) -> tuple[str, ...]:
    """Apply the ActorVariable instructions in one status program."""

    changed = []
    for raw in str(program or "").split(";"):
        kind, separator, encoded = raw.partition(":")
        if not separator or kind.strip().casefold() != "actorvariable":
            continue
        args = tuple(part.strip() for part in encoded.split(","))
        if len(args) < 3:
            continue
        token = args[0].split("#", 1)[0].strip()
        try:
            if token.startswith("$") and token[1:].isdigit():
                index = int(token[1:])
                value = float(details[index]) if index < len(details) else 0.0
            else:
                value = float(token)
        except ValueError:
            value = float(variables.get(token.lstrip("$").casefold(), 0.0))
        key = args[2].split("#", 1)[0].strip().casefold()
        current = float(variables.get(key, 0.0))
        variables[key] = (
            current * (1.0 + value)
            if args[1].casefold() == "relative"
            else current + value
        )
        changed.append(key)
    return tuple(changed)


def _resolved_details(definition, variables, fallback: float) -> tuple[float, ...]:
    values = list(getattr(definition, "values", ()))
    if len(values) < 5:
        values.extend([0.0] * (5 - len(values)))
    for index, variable in enumerate(
        getattr(definition, "value_actor_variables", ())
    ):
        if index >= len(values):
            break
        if variable:
            values[index] = float(
                variables.get(str(variable).casefold(), fallback)
            )
    # Group Aura opposing effects take the owner's resolved talent value in
    # their first parameter (the trigger status itself carries no parameters).
    if not any(getattr(definition, "value_actor_variables", ())) and values[0] == 0.0:
        values[0] = float(fallback)
    return tuple(float(value) for value in values[:5])


def _entries_for_aura(
    database: sqlite3.Connection,
    *,
    aura_effect_id: str,
    actor_variables: dict[str, float],
    source_value: float,
    source_actor_id: int,
    source_level: int,
    first_instance_id: int,
) -> tuple[StatusEffectEntry, ...]:
    """Materialize the paired buff and any immediate status children."""

    result = []
    pending = [(str(aura_effect_id), float(source_value), 0)]
    seen = set()
    while pending and len(result) < 12:
        resource_id, bound_value, depth = pending.pop(0)
        if resource_id.casefold() in seen or depth > 3:
            continue
        seen.add(resource_id.casefold())
        definitions = LocalCombatState._load_victim_status_effects(
            database, resource_id, default_trigger="immediate",
        )
        for definition in definitions:
            if definition.trigger.casefold() not in {
                "immediate", "immediatemanaged", "skillstart",
            }:
                continue
            details = _resolved_details(
                definition, actor_variables, bound_value,
            )
            row = database.execute(
                "SELECT COALESCE(StartModifiers, ''), "
                "COALESCE(TickModifiers, '') "
                "FROM _Template_StatusEffect WHERE rowid - 1 = ? LIMIT 1",
                (int(definition.effect_id),),
            ).fetchone()
            if row is not None:
                for program in row:
                    _actor_variable_updates(
                        str(program or ""), actor_variables, details=details,
                    )
            result.append(StatusEffectEntry(
                effect_id=int(definition.effect_id),
                field_04=int(first_instance_id) + len(result),
                field_0c=0,
                field_14=25,
                field_08=0,
                field_18=0,
                field_10=max(1, int(definition.duration_ticks)),
                field_1c=max(1, int(source_level)),
                field_20=int(source_actor_id),
                field_25=False,
                field_26=False,
                field_39=False,
                has_details=True,
                values=details,
                field_38=False,
                field_3c=0xFF,
                shape_values=(),
            ))
            # Some aura pairs tick an immediate child (armor and ranger
            # critical rating). Resolve those children now for server stats.
            if row is None:
                continue
            for program in row:
                for raw in str(program or "").split(";"):
                    kind, separator, encoded = raw.partition(":")
                    if not separator or kind.strip().casefold() != "actorstatuseffect":
                        continue
                    args = tuple(part.strip() for part in encoded.split(","))
                    if len(args) < 2 or not args[0].casefold().startswith("add"):
                        continue
                    metadata = {
                        name.strip().casefold(): value.strip()
                        for name, sep, value in (
                            token.partition(":") for token in args[2:]
                        ) if sep
                    }
                    if metadata.get("on", "immediate").casefold() not in {
                        "", "immediate", "immediatemanaged",
                    }:
                        continue
                    child_specs = LocalCombatState._load_victim_status_effects(
                        database,
                        ",".join(args[1:]),
                        default_trigger="immediate",
                    )
                    for child in child_specs:
                        if child.trigger.casefold() in {
                            "immediate", "immediatemanaged", "skillstart",
                        }:
                            pending.append((
                                child.resource_id, bound_value, depth + 1,
                            ))
    return tuple(result)


def group_aura_modifier_sources(
    database_path: str | Path,
    grouped_sessions: Iterable[object],
) -> tuple[StatusEffectEntry, ...]:
    """Return the active Group Aura receiver effects for one party member."""

    sessions = []
    seen_sessions = set()
    for session in grouped_sessions:
        identity = id(session)
        if identity in seen_sessions:
            continue
        seen_sessions.add(identity)
        sessions.append(session)
    sessions = tuple(sessions)
    if not sessions:
        return ()
    talent_database = TalentDatabase(database_path)
    selected = []
    for source in sessions:
        character = getattr(source, "gameplay_character", None)
        if character is None:
            continue
        with source.flow_lock:
            categories = tuple(source.gameplay_talent_categories)
            actor_id = int(
                getattr(source, "gameplay_remote_actor_id", 0)
                or 0
            )
            level = max(1, int(getattr(character, "level", 1)))
            selections = (
                tuple(categories[2].selected_skills)
                if len(categories) > 2 else ()
            )
        if not actor_id:
            actor_id = int(character.character_id)
        selected.extend((source, actor_id, level, entry) for entry in selections)

    result_by_effect: dict[int, StatusEffectEntry] = {}
    with connect(database_path) as database:
        for _source, actor_id, level, selection in selected:
            talent_id = str(selection.resource_id)
            if not talent_id.casefold().startswith("trait_groupaura_"):
                continue
            rank = max(1, int(selection.field_00))
            try:
                talent = talent_database.definition(talent_id)
            except (OSError, ValueError, sqlite3.Error):
                continue
            if talent.category_id != 2:
                continue
            status_ids = TalentDatabase.status_effect_ids_for_rank(
                talent, rank,
            )
            variables: dict[str, float] = {}
            source_variable_names = []
            for index, status_id in enumerate(status_ids):
                row = database.execute(
                    "SELECT COALESCE(StartModifiers, '') "
                    "FROM _Template_StatusEffect WHERE Id = ? LIMIT 1",
                    (status_id,),
                ).fetchone()
                if row is None:
                    continue
                repeats = 1 if index == 0 else max(1, rank - 1)
                for _ in range(repeats):
                    changed = _actor_variable_updates(
                        str(row[0] or ""), variables,
                    )
                    source_variable_names.extend(changed)
            if not source_variable_names:
                continue
            source_value = float(
                variables.get(source_variable_names[0], 0.0)
            )
            paired = database.execute(
                "SELECT OpposingEffectId FROM _Template_StatusEffect "
                "WHERE Id = ? LIMIT 1",
                (talent.base_status_effect_id,),
            ).fetchone()
            aura_effect_id = str(paired[0] or "") if paired else ""
            if not aura_effect_id:
                continue
            entries = _entries_for_aura(
                database,
                aura_effect_id=aura_effect_id,
                actor_variables=variables,
                source_value=source_value,
                source_actor_id=actor_id,
                source_level=level,
                first_instance_id=(
                    0x76000000
                    + ((int(getattr(_source, "gameplay_character").character_id) & 0xFFFF) << 8)
                ),
            )
            for entry in entries:
                current = result_by_effect.get(int(entry.effect_id))
                entry_strength = max(
                    (abs(float(value)) for value in entry.values), default=0.0,
                )
                current_strength = max(
                    (abs(float(value)) for value in current.values), default=0.0,
                ) if current is not None else -1.0
                if current is None or entry_strength > current_strength:
                    result_by_effect[int(entry.effect_id)] = entry
    return tuple(result_by_effect[key] for key in sorted(result_by_effect))


__all__ = [
    "GROUP_TALENT_RANGE",
    "group_aura_modifier_sources",
    "group_talent_effect_ids",
]
