"""Database-driven population policy for boss encounter maps."""

from __future__ import annotations

from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
import sqlite3
import struct
from dso_server.persistence import static_schema_compat as compat

from dso_server.gameplay.map_hazards import is_map_hazard


# A few event maps contain only a generic portal or a removed legacy phase
# template. Their concrete encounter actor still exists in the same static
# database. Keep these exceptional content aliases here instead of teaching
# the population builder about event-specific names.
_BOSS_TEMPLATE_OVERRIDES = {
    "e_bgh_boss_balor": "boss_balor_bgh_single",
    "e_bgh_boss_guardian_black": "bgh_guardian_boss_andermagic",
    "e_bgh_boss_herald": "boss_herald_bgh_single",
    "e_bgh_boss_heredur": "boss_heredur_bgh_single",
    "e_bgh_boss_mortis": "boss_mortis_mounted_bgh_single",
    "e_bgh_boss_nefertari": "boss_nefertari_bgh_single",
    "e_bgh_boss_sargon": "boss_sargon_bgh_single",
    "e_bos_mortis_pw_boss": "boss_mortis_mounted",
}

# This is the Between-Group-Hunt portal selector, not an encounter arena. Its
# authored boss rows are menu previews for the destination choices and must
# never be materialized as local combat actors.
_BOSS_SELECTOR_MAPS = {"e_bgh_boss_all"}

# These arenas reveal their boss only when the player reaches its entrance.
APPROACH_BOSS_MAPS = frozenset({"a0407_boss", "c2310_boss", "a0404_culttower03"})

# Parallel World maps use the generic ``boss_*`` actor templates, several of
# which start directly in Idle. Try the authored entrance variants when they
# can also play the combat template's skills.
PARALLEL_WORLD_BOSS_ENTRANCE_VISUALS = {
    "pw003_grimmag_01_boss": "pw003_02_boss_grimmag_heroic",
    "pw006_arachna_01_boss": "a0503_g_miniboss_02_witch_q_FoulArtefact05",
    "pw009_heredur_01_boss": "a0203_normal_g_skeleton_warrior_q_HeredursSarcophagus01",
    "pw012_bearach_01_boss": "a0406_normal_g_miniboss_03_bear_q_goddessOfHunt03",
    "pw015_khalys_boss_01": "pw015_01_boss_khalys_heroic",
    "pw018_herold_01_boss": "pw018_01_boss_herald",
    "pw021_sigrismarr_01_boss": "pw021_01_boss_sigrismarr",
    "pw024_medusa_01_boss": "boss_medusa",
}


def is_boss_rank(rank: str) -> bool:
    """Recognize the rank spellings used by both client and server data.

    The release-225 static database stores rank *ids* such as ``boss`` and
    ``worldboss_scalingDungeon``.  Newer encounter code also sees wire values
    such as ``Rank_boss``.  Comparing only against the latter silently treated
    static bosses as ordinary monsters.
    """

    value = str(rank or "").strip().casefold().removeprefix("rank_")
    return value.startswith(("boss", "worldboss"))


@lru_cache(maxsize=32)
def boss_entrance_presentation(
    static_database_path: str | Path, template_id: str, *, map_id: str = "",
) -> tuple[str, float]:
    """Use an entrance template only if it can play the boss's skills."""

    visual_id = str(template_id)
    visual_id = PARALLEL_WORLD_BOSS_ENTRANCE_VISUALS.get(
        str(map_id).casefold(), visual_id,
    )
    candidates = (
        "a0406_normal_g_miniboss_03_bear_q_goddessOfHunt03_scale",
        "a0503_g_miniboss_02_witch_q_FoulArtefact05_scale",
        "c2310_boss_snake_scale",
        "a0404_normal_boss_cultistleader_scale",
    )
    if visual_id in candidates:
        visual_id = visual_id.removesuffix("_scale")
    path = Path(static_database_path)
    with sqlite3.connect(f"file:{path.as_posix()}?mode=ro", uri=True) as database:
        rows = {
            resource: (duration, state, skills)
            for resource, duration, state, skills in database.execute(
                "SELECT Id, COALESCE(StartupDuration, 0), "
                "COALESCE(StartAnimationState, ''), COALESCE(Skills, '') "
                "FROM _Template_Monster WHERE Id IN (?, ?)",
                (template_id, visual_id),
            )
        }
    row = rows.get(visual_id)
    combat_row = rows.get(template_id)
    if visual_id != template_id and (
        row is None
        or combat_row is None
        or not set(_skill_ids(combat_row[2])).issubset(_skill_ids(row[2]))
    ):
        # NewMonster selects the client's actual skill roster. A template
        # with the same model but a different roster rejects the normal casts.
        visual_id, row = template_id, combat_row
    duration = max(0.0, float(row[0])) if row else 0.0
    if row and "spawn" in str(row[1]).casefold().split(";"):
        # Medusa's authored Spawn state has no StartupDuration value. Keep a
        # short entrance window so the clip can finish before the first hit.
        duration = max(duration, 1.0)
    return visual_id, duration


@dataclass(frozen=True)
class MapEncounterPolicy:
    """Static map classification used by the monster population builder."""

    area_type: str = ""
    map_type: str = ""

    @property
    def is_boss_room(self) -> bool:
        return self.area_type.casefold() == "boss"

    @property
    def is_wilderness(self) -> bool:
        """Whether ordinary outdoor mobs use authored respawn timers."""

        return self.area_type.casefold() == "openpve"

    @property
    def permits_density_population(self) -> bool:
        # Boss-map SpawnArea rows drive encounter staging and arena bounds.
        # Treating them as ordinary density areas duplicates the authored boss
        # over the complete room and can start many boss skill streams at once.
        return not self.is_boss_room


@lru_cache(maxsize=512)
def load_map_encounter_policy(
    static_database_path: str | Path,
    map_id: str,
) -> MapEncounterPolicy:
    """Resolve a map's encounter policy from ``_Template_MapTemplate``."""

    path = Path(static_database_path)
    with compat.connect_with_legacy_maps(
        f"file:{path.as_posix()}?mode=ro", uri=True
    ) as database:
        row = database.execute(
            "SELECT AreaType, MapType, MapAccess, CloseSignal "
            "FROM _Template_MapTemplate WHERE MapTemplate=? LIMIT 1",
            (str(map_id),),
        ).fetchone()
    if str(map_id).casefold() in APPROACH_BOSS_MAPS:
        # These encounter entrances have an empty AreaType in the legacy map
        # template row. Treat them as boss rooms so map-entry population and
        # the later BOSS_spawn EventSet select the same normal/scaling boss.
        area_type = str(row[0] or "Boss") if row is not None else "Boss"
    elif row is not None:
        area_type = str(row[0] or "")
        map_type = str(row[1] or "")
        map_access = str(row[2] or "")
        close_signal = str(row[3] or "")
        map_key = str(map_id).casefold()
        # R225 stores the route in MapConfig and has no AreaType column. Its
        # private dungeons are still identifiable by their authored close
        # signal; the legacy encounter loader previously returned an empty
        # area type for these maps, so they never received a per-run instance.
        if not area_type:
            if "boss" in map_key:
                area_type = "Boss"
            elif (
                close_signal
                or map_type.casefold() == "heroic"
                or map_access.casefold() == "mapaccesswindow"
                and any(token in map_key for token in ("_dun", "_miniboss"))
            ):
                area_type = "ClosedPVE"
    else:
        area_type = "Boss" if "boss" in str(map_id).casefold() else ""
    if row is None:
        return MapEncounterPolicy(area_type, "Standard" if area_type else "")
    return MapEncounterPolicy(area_type, str(row[1] or ""))


@lru_cache(maxsize=512)
def load_map_close_signals(
    static_database_path: str | Path,
    map_id: str,
) -> tuple[str, ...]:
    """Return the map's authored CloseSignal values."""

    path = Path(static_database_path)
    try:
        with compat.connect_with_legacy_maps(
            f"file:{path.as_posix()}?mode=ro", uri=True
        ) as database:
            row = database.execute(
                """
                SELECT COALESCE(CloseSignal, '')
                FROM _Template_MapTemplate
                WHERE LOWER(MapTemplate)=LOWER(?)
                ORDER BY rowid
                LIMIT 1
                """,
                (str(map_id),),
            ).fetchone()
    except (OSError, sqlite3.Error):
        return ()
    if row is None:
        return ()
    return tuple(
        token.strip()
        for token in str(row[0] or "").replace(",", ";").split(";")
        if token.strip()
    )


def _skill_ids(raw: str) -> tuple[str, ...]:
    return tuple(
        token.strip().partition(":")[0].strip()
        for token in str(raw or "").replace(";", ",").split(",")
        if token.strip().partition(":")[0].strip()
    )


@lru_cache(maxsize=4096)
def _monster_profile(
    static_database_path: str | Path,
    template_id: str,
) -> tuple[str, str, str] | None:
    path = Path(static_database_path)
    with sqlite3.connect(
        f"file:{path.as_posix()}?mode=ro", uri=True
    ) as database:
        row = database.execute(
            "SELECT COALESCE(Rank, ''), COALESCE(Skills, ''), "
            "COALESCE(SummonMonsterId, '') "
            "FROM _Template_Monster WHERE Id=? "
            "AND COALESCE(Obsolete, 0)=0 LIMIT 1",
            (str(template_id),),
        ).fetchone()
    return None if row is None else tuple(str(value) for value in row)


def _is_concrete_boss(
    static_database_path: str | Path,
    template_id: str,
) -> bool:
    profile = _monster_profile(static_database_path, template_id)
    if profile is None or not profile[1].strip():
        return False
    # These are scene actors that trigger the real boss when they die, or
    # emit a boss projectile. Their rank is boss-like so they stay out of
    # density pools, but they are not the encounter's concrete boss actor.
    template = str(template_id).casefold()
    if any(marker in template for marker in (
        "spawner", "bullet_spawn", "bulletspawn",
    )):
        return False
    if is_boss_rank(profile[0]):
        return True

    # Some quest bosses are authored with a champion rank because the client
    # presents them as story characters. Their boss-specific combat skill
    # resources are the reliable marker when a staging actor's death effect
    # points at the concrete actor (for example, the Fortress Grimmag).
    return any(
        skill_id.casefold().startswith("boss_")
        for skill_id in _skill_ids(profile[1])
    )


@lru_cache(maxsize=4096)
def _status_effect_minions(
    static_database_path: str | Path,
    skill_ids: tuple[str, ...],
) -> tuple[str, ...]:
    """Resolve server-side ``Minion`` modifiers used by boss spawners."""

    if not skill_ids:
        return ()
    path = Path(static_database_path)
    result = []
    database = compat.read_only_connection(path)
    for skill_id in skill_ids:
        row = database.execute(
            "SELECT COALESCE(UserStatusEffects, '') "
            "FROM _Template_Skill WHERE Id=? LIMIT 1",
            (skill_id,),
        ).fetchone()
        if row is None:
            continue
        for effect_spec in str(row[0]).split(";"):
            effect_id = effect_spec.partition(",")[0].strip()
            if not effect_id:
                continue
            effect = database.execute(
                "SELECT COALESCE(StartModifiers, '') "
                "FROM _Template_StatusEffect WHERE Id=? LIMIT 1",
                (effect_id,),
            ).fetchone()
            if effect is None:
                continue
            for modifier in str(effect[0]).split(";"):
                kind, separator, arguments = modifier.partition(":")
                if not separator or kind.strip().casefold() != "minion":
                    continue
                minion_id = arguments.partition(",")[0].strip()
                if minion_id and minion_id not in result:
                    result.append(minion_id)
    return tuple(result)


@lru_cache(maxsize=4096)
def _direct_status_effect_minions(
    static_database_path: str | Path,
    effect_ids: tuple[str, ...],
) -> tuple[str, ...]:
    """Resolve ``Minion`` programs from already-known status effects.

    Legacy normal boss rooms commonly place a suicide/staging monster whose
    *IncidentActorStatusEffects* points at a same-named status effect.  The
    concrete normal boss lives in that effect, not in the staging skill's
    UserStatusEffects.  Skipping this second hop made the explicit scaling
    actor look like the only usable boss in those rooms.
    """

    if not effect_ids:
        return ()
    path = Path(static_database_path)
    result = []
    database = compat.read_only_connection(path)
    for effect_id in effect_ids:
        row = database.execute(
            "SELECT COALESCE(StartModifiers, '') "
            "FROM _Template_StatusEffect WHERE Id=? LIMIT 1",
            (str(effect_id),),
        ).fetchone()
        if row is None:
            continue
        for modifier in str(row[0]).split(";"):
            kind, separator, arguments = modifier.partition(":")
            if not separator or kind.strip().casefold() != "minion":
                continue
            minion_id = arguments.partition(",")[0].strip()
            if minion_id and minion_id not in result:
                result.append(minion_id)
    return tuple(result)


@lru_cache(maxsize=4096)
def _monster_status_effect_ids(
    static_database_path: str | Path,
    template_id: str,
) -> tuple[str, ...]:
    path = Path(static_database_path)
    with sqlite3.connect(
        f"file:{path.as_posix()}?mode=ro", uri=True
    ) as database:
        row = database.execute(
            "SELECT COALESCE(PermanentStatusEffect, ''), "
            "COALESCE(IncidentActorStatusEffects, '') "
            "FROM _Template_Monster WHERE Id=? LIMIT 1",
            (str(template_id),),
        ).fetchone()
    values = [str(template_id)]
    if row is not None:
        for encoded in row:
            values.extend(
                entry.partition(",")[0].strip()
                for entry in str(encoded).split(";")
                if entry.partition(",")[0].strip()
            )
    return tuple(dict.fromkeys(values))


@lru_cache(maxsize=4096)
def resolve_boss_template_id(
    static_database_path: str | Path,
    template_id: str,
) -> str:
    """Materialize a concrete boss hidden behind a map staging actor."""

    path = Path(static_database_path)
    template_id = str(template_id)
    profile = _monster_profile(path, template_id)
    if profile is None:
        return ""
    rank, skills, summoned = profile
    if _is_concrete_boss(path, template_id):
        return template_id

    for candidate in _skill_ids(summoned):
        if _is_concrete_boss(path, candidate):
            return candidate
    for candidate in _status_effect_minions(path, _skill_ids(skills)):
        if _is_concrete_boss(path, candidate):
            return candidate
    for candidate in _direct_status_effect_minions(
        path, _monster_status_effect_ids(path, template_id)
    ):
        if _is_concrete_boss(path, candidate):
            return candidate

    # New Moon's map rows use a generic SuicideSpawner and encode the spawned
    # witch in the staging actor's own resource name.
    if "_spawner" in template_id.casefold():
        candidate = template_id.replace("_spawner", "")
        if _is_concrete_boss(path, candidate):
            return candidate
    return ""


@lru_cache(maxsize=4096)
def is_boss_spawn_template(
    static_database_path: str | Path,
    template_id: str,
) -> bool:
    """Bosses and staging actors belong to authored points, not density pools."""

    profile = _monster_profile(static_database_path, template_id)
    return bool(
        profile is not None
        and (
            is_boss_rank(profile[0])
            # Several quest/event actors are authored as champion or leader
            # rank even though they are suicide spawners for a boss. Their
            # concrete child can use a quest-specific template whose rank is
            # also non-boss, so resolving only by child rank misses the
            # staging actor. Keep explicit spawner actors out of every
            # density source regardless of their authored rank.
            or "spawner" in str(template_id).casefold()
            or resolve_boss_template_id(static_database_path, template_id)
        )
    )


def density_spawn_templates(
    static_database_path: str | Path,
    template_ids: tuple[str, ...],
) -> tuple[str, ...]:
    """Keep supporting monsters without copying a boss or its spawner.

    Statue traps are fixed scenery placed by the map, never density mobs.
    """

    return tuple(
        template_id for template_id in template_ids
        if not is_boss_spawn_template(static_database_path, template_id)
        and not is_map_hazard(static_database_path, template_id)
    )


@lru_cache(maxsize=4096)
def _boss_skill_difficulty_variant(
    static_database_path: str | Path,
    template_id: str,
) -> int | None:
    """Read a uniform ``_diff_N`` variant encoded in the boss skill refs."""

    profile = _monster_profile(static_database_path, template_id)
    if profile is None:
        return None
    variants = set()
    for raw_skill in profile[1].replace(";", ",").split(","):
        skill_id = raw_skill.strip().partition(":")[0].casefold()
        marker = "_diff_"
        if marker not in skill_id:
            continue
        suffix = skill_id.partition(marker)[2]
        digits = "".join(char for char in suffix if char.isdigit())
        if digits:
            variants.add(int(digits))
    return next(iter(variants)) if len(variants) == 1 else None


@lru_cache(maxsize=4096)
def _boss_spawn_signature(
    static_database_path: str | Path,
    template_id: str,
) -> tuple[str, ...] | None:
    """Return authored combat fields used to recognize identical boss copies."""

    path = Path(static_database_path)
    with sqlite3.connect(
        f"file:{path.as_posix()}?mode=ro", uri=True
    ) as database:
        row = database.execute(
            "SELECT COALESCE(Rank, ''), COALESCE(CharacterSet, ''), "
            "COALESCE(Skills, ''), COALESCE(IncidentActorStatusEffects, ''), "
            "COALESCE(PermanentStatusEffect, ''), "
            "COALESCE(SummonMonsterId, ''), COALESCE(HitPoints, 0), "
            "COALESCE(MinDamage, 0), COALESCE(MaxDamage, 0), "
            "COALESCE(Resistances, '') "
            "FROM _Template_Monster WHERE Id=? LIMIT 1",
            (str(template_id),),
        ).fetchone()
    if row is None:
        return None
    return tuple(str(value).strip().casefold() for value in row)


def _hard_boss_variant(template_id: str) -> tuple[str, bool]:
    value = str(template_id).casefold()
    if "_hard_" in value:
        return value.replace("_hard_", "_", 1), True
    if value.endswith("_hard"):
        return value[:-5], True
    return value, False


def _co_located_boss_variants(
    static_database_path: str | Path,
    rows: list[tuple],
    *,
    scaling_difficulty: int,
) -> list[tuple]:
    """Choose one tier from difficulty-specific bosses sharing one spawnpoint.

    The Zahir encounter authors three horseman templates at the same position
    and event set. Sargon also has overlapping normal/hard template pairs.
    Choose the tier represented by the instance and collapse identical copies.
    """

    by_event_set: dict[
        int, list[tuple[tuple[float, float, float], list[tuple[int, tuple, int | None]]]]
    ] = {}
    for index, row in enumerate(rows):
        template_id = str(row[2]) if len(row) > 2 else ""
        if not _is_concrete_boss(static_database_path, template_id):
            continue
        transform = row[1] if len(row) > 1 else None
        if isinstance(transform, (bytes, bytearray, memoryview)):
            if len(transform) != 64:
                continue
            position = struct.unpack("<16f", bytes(transform))[12:15]
        elif isinstance(transform, (tuple, list)) and len(transform) >= 3:
            # Event publication passes an already-decoded XYZ tuple; map
            # population passes the original 4x4 transform blob.
            position = transform[:3]
        else:
            continue
        event_set = int(row[3]) if len(row) > 3 else -1
        point = tuple(float(value) for value in position)
        variant = _boss_skill_difficulty_variant(
            static_database_path, str(row[2]),
        )
        clusters = by_event_set.setdefault(event_set, [])
        cluster = next(
            (
                members for anchor, members in clusters
                if sum(
                    (point[axis] - anchor[axis]) ** 2
                    for axis in range(3)
                ) <= 0.15 ** 2
            ),
            None,
        )
        if cluster is None:
            clusters.append((point, [(index, row, variant)]))
        else:
            cluster.append((index, row, variant))

    replacements: dict[int, int] = {}
    for clusters in by_event_set.values():
        for _anchor, members in clusters:
            if len(members) < 2:
                continue
            variants = [
                int(variant) for _, _, variant in members
                if variant is not None
            ]
            if all(variant is not None for _, _, variant in members) and len(
                set(variants)
            ) == len(members):
                target = max(0, int(scaling_difficulty))
                selected_index, _selected_row, _variant = min(
                    members,
                    key=lambda item: (
                        abs(int(item[2]) - target),
                        int(item[2]),
                        item[0],
                    ),
                )
            else:
                hard_families = [
                    _hard_boss_variant(str(row[2]))
                    for _index, row, _variant in members
                ]
                if (
                    len({family for family, _hard in hard_families}) == 1
                    and len({hard for _family, hard in hard_families}) > 1
                ):
                    want_hard = int(scaling_difficulty) > 0
                    matching = [
                        members[index] for index, (_family, hard)
                        in enumerate(hard_families) if hard == want_hard
                    ]
                    selected_index = min(matching, key=lambda item: item[0])[0]
                else:
                    signatures = [
                        _boss_spawn_signature(static_database_path, str(row[2]))
                        for _index, row, _variant in members
                    ]
                    if signatures[0] is None or any(
                        signature != signatures[0] for signature in signatures[1:]
                    ):
                        continue
                    selected_index = members[0][0]
            for index, _row, _variant in members:
                if index != selected_index:
                    replacements[index] = selected_index

    return [
        row for index, row in enumerate(rows)
        if index not in replacements
    ]


def _select_boss_spawn_candidates(
    static_database_path: str | Path,
    map_id: str,
    rows: tuple[tuple, ...],
    *,
    scaling_difficulty: int = 0,
) -> tuple[tuple, ...]:
    """Select one authored boss phase and resolve its staging actors.

    Map databases retain mutually exclusive EventSet versions of an
    encounter. Spawning rows from every EventSet simultaneously creates every
    phase and difficulty variant. The ordinary group is preferred when it
    contains a concrete boss; otherwise the first authored event group that
    does is selected. Other rows in that same group are preserved as the
    encounter's intentional adds or mechanics.
    """

    policy = load_map_encounter_policy(static_database_path, map_id)
    rows = tuple(rows)
    if not rows:
        return rows
    if not policy.is_boss_room:
        # Story dungeons also place staging actors whose death status creates
        # the real boss. Preserve every row and event gate; only resolve the
        # actor template, just as in dedicated boss rooms.
        resolved_rows = tuple(
            (*row[:2], resolve_boss_template_id(static_database_path, str(row[2]))
             or row[2], *row[3:])
            for row in rows
        )
        return tuple(_co_located_boss_variants(
            static_database_path, list(resolved_rows),
            scaling_difficulty=scaling_difficulty,
        ))
    if str(map_id).casefold() in _BOSS_SELECTOR_MAPS:
        return ()

    groups: dict[int, list[tuple]] = {}
    for row in rows:
        groups.setdefault(int(row[3]), []).append(row)
    ordered_event_sets = sorted(
        groups, key=lambda value: (value != -1, value)
    )
    wants_scaling = int(scaling_difficulty) > 0
    candidates_by_event_set = []
    for event_set in ordered_event_sets:
        ordinary_bosses = []
        scaling_bosses = []
        non_boss_rows = []
        for row in groups[event_set]:
            authored_template_id = str(row[2])
            resolved = resolve_boss_template_id(
                static_database_path, authored_template_id
            )
            if resolved:
                row = (*row[:2], resolved, *row[3:])
            template_id = str(row[2])
            if not _is_concrete_boss(static_database_path, template_id):
                non_boss_rows.append(row)
                continue
            authored_key = authored_template_id.casefold()
            is_scaling_variant = (
                resolved == authored_template_id
                and any(
                    marker in authored_key
                    for marker in ("scaling", "_scale", "_heroic", "_pw_")
                )
            )
            (scaling_bosses if is_scaling_variant else ordinary_bosses).append(
                row
            )
        candidates_by_event_set.append(
            (non_boss_rows, ordinary_bosses, scaling_bosses)
        )

    # Search every authored phase for the requested difficulty before falling
    # back. Returning the first ordinary event immediately made later scaling
    # phases unreachable on maps that store them in separate EventSets.
    for exact_match in (True, False):
        for non_boss_rows, ordinary_bosses, scaling_bosses in (
            candidates_by_event_set
        ):
            preferred = scaling_bosses if wants_scaling else ordinary_bosses
            fallback = ordinary_bosses if wants_scaling else scaling_bosses
            selected_bosses = preferred if exact_match else fallback
            if not selected_bosses:
                continue
            selected = list(non_boss_rows)
            concrete_bosses: set[str] = set()
            for row in selected_bosses:
                boss_key = str(row[2]).casefold()
                if boss_key in concrete_bosses:
                    continue
                concrete_bosses.add(boss_key)
                selected.append(row)
            return tuple(selected)

    override = _BOSS_TEMPLATE_OVERRIDES.get(str(map_id).casefold())
    if override and _is_concrete_boss(static_database_path, override):
        anchor = rows[0]
        return ((*anchor[:2], override, -1, *anchor[4:]),)
    return rows


@lru_cache(maxsize=1024)
def _preferred_boss_templates(
    static_database_path: str | Path, map_id: str, scaling_difficulty: int,
) -> tuple[frozenset[str], frozenset[str]]:
    """Choose the encounter once across both baseline and event-gated rows."""

    from dso_server.gameplay.local_map_state import map_database_path

    path = map_database_path(static_database_path, map_id)
    if not path.is_file():
        return frozenset(), frozenset()
    with sqlite3.connect(f"file:{path.as_posix()}?mode=ro", uri=True) as database:
        spawn_sets = {
            int(row_id) for row_id, flags in database.execute(
                "SELECT Id, EventFlags FROM _Instance_EventSets"
            )
            if "boss_spawn=true" in {
                token.strip().replace(" ", "").casefold()
                for token in str(flags or "").split(";")
            }
        }
        rows = tuple(database.execute(
            "SELECT rowid, Transform, NpcId, COALESCE(EventSetRow, -1) "
            "FROM _Instance_SpawnPoint "
            "WHERE TRIM(COALESCE(NpcId, ''))<>'' "
            "AND COALESCE(AlliedToPlayer, 0)=0 ORDER BY rowid"
        ))
    rows = tuple(row for row in rows if int(row[3]) == -1 or int(row[3]) in spawn_sets)
    # Only reconcile normal/scaling alternatives of the entry encounter.
    # Later scripted phase bosses keep their own event-owned lifecycles.
    if not any(
        resolve_boss_template_id(static_database_path, str(row[2])) == str(row[2])
        and any(marker in str(row[2]).casefold() for marker in ("scaling", "_scale"))
        for row in rows
    ):
        return frozenset(), frozenset()
    alternatives = frozenset(
        resolved.casefold() for row in rows
        if (resolved := resolve_boss_template_id(static_database_path, str(row[2])))
    )
    selected = _select_boss_spawn_candidates(
        static_database_path, map_id, rows,
        scaling_difficulty=scaling_difficulty,
    )
    preferred = frozenset(
        str(row[2]).casefold() for row in selected
        if _is_concrete_boss(static_database_path, str(row[2]))
    )
    return preferred, alternatives


def select_boss_spawn_rows(
    static_database_path: str | Path, map_id: str, rows: tuple[tuple, ...],
    *, scaling_difficulty: int = 0,
) -> tuple[tuple, ...]:
    """Keep baseline loading and event spawning on the same boss variant.

    Selecting from each active subset independently admitted the normal boss
    at map load and a second scaling boss when BOSS_spawn opened later.
    """

    if str(map_id).casefold() == "pw214_mortis_boss":
        # These invisible suicide actors drive the retail staging graph.
        # Mortis' server controller owns their freeze/gate transitions instead.
        from dso_server.gameplay.mortis_arena import CONTROLLERS
        rows = tuple(row for row in rows if str(row[2]).casefold() not in CONTROLLERS)
    if load_map_encounter_policy(static_database_path, map_id).is_boss_room:
        preferred, alternatives = _preferred_boss_templates(
            static_database_path, map_id, int(scaling_difficulty)
        )
        if preferred:
            rows = tuple(
                row for row in rows
                if not (resolved := resolve_boss_template_id(
                    static_database_path, str(row[2])
                )) or resolved.casefold() not in alternatives
                or resolved.casefold() in preferred
            )
    selected = _select_boss_spawn_candidates(
        static_database_path, map_id, rows,
        scaling_difficulty=scaling_difficulty,
    )
    return tuple(_co_located_boss_variants(
        static_database_path, list(selected),
        scaling_difficulty=scaling_difficulty,
    ))
