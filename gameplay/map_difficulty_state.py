"""Database-owned map-access selection and monster difficulty state.

R225 resolves a route directly from ``_Template_MapConfig``: one row identifies
the access ID, map template, map type, difficulty, and level bounds. R261 moved
those concerns into ``_Template_MapAccessGroup`` and ``_Template_MapTemplate``.
The two models stay separate here because their IDs and difficulty semantics
are not interchangeable.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path
import sqlite3
from dso_server.persistence import static_schema_compat as compat
from dso_server.protocol.command_ids import is_release225
from dso_server.runtime.player_level import PLAYER_LEVEL_CAP
from dso_server.gameplay.parallel_world_rewards import is_parallel_world_map


# Non-Parallel-World R225 selectors stop at difficulty 6. The extracted R225
# MapConfig already authors Parallel World accesses through difficulty 10
# (Infernal VII), and DifficultyFactors contains matching rows 0–10.
RELEASE225_MAX_MAP_DIFFICULTY = 6
RELEASE225_MAX_PARALLEL_WORLD_DIFFICULTY = 10


@dataclass(frozen=True)
class MapAccessSelection:
    request_map_id: str
    physical_map_id: str
    access_group_id: str
    map_difficulty: int
    scaling_difficulty: int
    monster_level: int | None

    @property
    def monster_scaling_difficulty(self) -> int:
        """Difficulty-factor row used by authoritative monster stats.

        Access-group travel encodes the selected tier in ``map_difficulty``
        (for example Bloodshed is 8), while slider-based encounters encode it
        in ``scaling_difficulty``.  Both select the same database factor curve;
        ignoring either value silently reduced those monsters to factor 0.
        """

        return max(0, int(self.map_difficulty), int(self.scaling_difficulty))

    @property
    def event_set_flags(self) -> frozenset[str]:
        '''EventSet resource names selected by this logical map route.'''

        return frozenset((str(self.access_group_id).casefold(),))


def _open_read_only(path: str | Path) -> sqlite3.Connection:
    path = Path(path)
    return sqlite3.connect(f"file:{path}?mode=ro", uri=True)


def is_concrete_map_access(
    static_database_path: str | Path,
    request_map_id: str,
) -> bool:
    """Return whether the client-supplied ID names an access row directly.

    ``resolve_map_access`` can normalize a concrete heroic difficulty-zero
    row to the first positive difficulty. Callers validating the wire ID must
    distinguish that normalization from a template ID that is not an access.
    """

    with _open_read_only(static_database_path) as database:
        table = (
            "_Template_MapConfig"
            if is_release225() or not compat.table_exists(database, "_Template_MapAccessGroup")
            else "_Template_MapAccessGroup"
        )
        return database.execute(
            f"SELECT 1 FROM {table} WHERE Id=? LIMIT 1",
            (str(request_map_id),),
        ).fetchone() is not None


def _physical_map_for_access_group(
    database: sqlite3.Connection,
    access_group_id: str,
) -> str:
    '''Resolve a logical access group to its shared physical map assets.'''

    table = (
        compat.MAP_TEMPLATE_TABLE
        if compat.table_exists(database, compat.MAP_TEMPLATE_TABLE)
        else compat.MAP_CONFIG_TABLE
    )
    selected = compat.projection(
        database, table, ("MapTemplate", "AccessGroup")
    )
    row = database.execute(
        f"SELECT MapTemplate FROM (SELECT {selected} FROM {table}) "
        "WHERE AccessGroup=? LIMIT 1",
        (str(access_group_id),),
    ).fetchone()
    return str(row[0]) if row is not None else str(access_group_id)


def map_teleport_access_group_override(
    static_database_path: str | Path,
    map_id: str,
) -> str:
    """Return the access group exposed by a map's teleport access window."""

    with _open_read_only(static_database_path) as database:
        table = (
            compat.MAP_CONFIG_TABLE
            if is_release225() or not compat.table_exists(database, compat.MAP_TEMPLATE_TABLE)
            else compat.MAP_TEMPLATE_TABLE
        )
        selected = compat.projection(
            database,
            table,
            ("TeleportAccessGroupOverride", "MapTemplate", "AccessGroup"),
        )
        row = database.execute(
            f"SELECT COALESCE(TeleportAccessGroupOverride, '') "
            f"FROM (SELECT {selected} FROM {table}) "
            "WHERE MapTemplate=? OR AccessGroup=? "
            "ORDER BY CASE WHEN MapTemplate=? THEN 0 ELSE 1 END LIMIT 1",
            (str(map_id), str(map_id), str(map_id)),
        ).fetchone()
    return str(row[0] or "") if row is not None else ""


def _resolve_map_config_access(
    database: sqlite3.Connection,
    request_map_id: str,
    *,
    player_level: int,
    scaling_difficulty: int,
) -> MapAccessSelection:
    """Resolve an R225 route using only the legacy MapConfig row model."""

    columns = compat.columns(database, compat.MAP_CONFIG_TABLE)
    if not columns:
        raise ValueError("release225_13 requires _Template_MapConfig")
    wanted = (
        "Id", "MapTemplate", "AccessGroup", "Difficulty", "MapType",
        "MonsterScaleLevel", "LevelRangeMin", "LevelRangeMax",
        "Region", "ItemDropLevelContext",
    )
    selected = compat.projection(database, compat.MAP_CONFIG_TABLE, wanted)
    row = database.execute(
        f"SELECT {selected} FROM _Template_MapConfig "
        "WHERE Id=? ORDER BY rowid LIMIT 1",
        (request_map_id,),
    ).fetchone()
    if row is None:
        # A bare map template means its default access. MapConfig varies by
        # difficulty, so choose the lowest available supported row, not an
        # arbitrary R261 access-group alias.
        row = database.execute(
            f"SELECT {selected} FROM _Template_MapConfig "
            "WHERE MapTemplate=? "
            "ORDER BY CASE WHEN CAST(Difficulty AS INTEGER)=0 THEN 0 ELSE 1 END, "
            "CAST(Difficulty AS INTEGER), Id LIMIT 1",
            (request_map_id,),
        ).fetchone()
    if row is None:
        raise ValueError(f"unknown R225 map access {request_map_id!r}")

    (
        access_id, physical_map_id, authored_access_group, raw_difficulty,
        raw_map_type, raw_scale_level, raw_level_min, raw_level_max,
        raw_region, raw_item_drop_level_context,
    ) = row
    difficulty = int(raw_difficulty or 0)
    map_type = str(raw_map_type or "").casefold()
    parallel_world = is_parallel_world_map(
        str(access_id), str(physical_map_id), str(authored_access_group),
    )
    max_difficulty = (
        RELEASE225_MAX_PARALLEL_WORLD_DIFFICULTY
        if parallel_world else RELEASE225_MAX_MAP_DIFFICULTY
    )
    if (
        map_type in {"standard", "heroic"}
        and difficulty > max_difficulty
    ):
        raise ValueError(
            f"R225 supports map difficulties through {max_difficulty} "
            f"for this route; access {access_id!r} "
            f"requests difficulty {difficulty}"
        )

    factor_difficulty = max(difficulty, scaling_difficulty)
    if database.execute(
        "SELECT 1 FROM _Template_DifficultyFactors "
        "WHERE CAST(Id AS INTEGER)=? LIMIT 1",
        (factor_difficulty,),
    ).fetchone() is None:
        raise ValueError(f"unknown R225 difficulty factor {factor_difficulty}")

    level = None
    if int(raw_scale_level or 0):
        region = str(raw_region or "").casefold()
        item_drop_level_context = str(
            raw_item_drop_level_context or ""
        ).casefold()
        is_secret_lair = region.startswith("secretlair")
        if is_secret_lair:
            # Secret-lair MapConfig rows use 1..1 as a placeholder range.
            # Their actual monster level is described by
            # ItemDropLevelContext/MonsterScaleLevel: Player entries scale
            # with this character, while boss-specific base entries use the
            # authored fixed MonsterScaleLevel.
            if item_drop_level_context == "player" or int(raw_scale_level) == 1:
                level = min(
                    PLAYER_LEVEL_CAP, max(1, int(player_level)),
                )
            else:
                level = max(1, int(raw_scale_level))
        else:
            level_min = max(1, int(raw_level_min or 1))
            level_max = int(raw_level_max or player_level)
            level = max(level_min, min(level_max, int(player_level)))

    physical_map_id = str(physical_map_id or access_id)
    access_group_id = str(authored_access_group or physical_map_id)
    return MapAccessSelection(
        str(access_id), physical_map_id, access_group_id, difficulty,
        scaling_difficulty, level,
    )


def _default_heroic_access(
    database: sqlite3.Connection,
    physical_map_id: str,
) -> tuple[str, str, int] | None:
    """Return the first client-valid difficulty for a Heroic map.

    Heroic map databases expose a difficulty-zero staging row, but the
    client's gauntlet UI treats zero as ``InvalidMapDifficulty`` once the map
    is loaded. Retail enters these maps through a positive-difficulty access
    ID. Prefer difficulty one and retain a deterministic positive fallback.
    """

    row = database.execute(
        """
        SELECT Id, AccessGroup, Difficulty
        FROM _Template_MapAccessGroup
        WHERE AccessGroup=? AND CAST(Difficulty AS INTEGER)>0
        ORDER BY CASE WHEN CAST(Difficulty AS INTEGER)=1 THEN 0 ELSE 1 END,
                 CAST(Difficulty AS INTEGER), Id
        LIMIT 1
        """,
        (str(physical_map_id),),
    ).fetchone()
    if row is None:
        return None
    return str(row[0]), str(row[1]), int(row[2])


def resolve_map_access(
    static_database_path: str | Path,
    request_map_id: str,
    *,
    player_level: int,
    scaling_difficulty: int = 0,
) -> MapAccessSelection:
    """Resolve a client travel choice to a physical map and monster level."""

    request_map_id = str(request_map_id).strip()
    if not request_map_id:
        raise ValueError("map access id cannot be empty")
    scaling_difficulty = int(scaling_difficulty)
    if scaling_difficulty < 0:
        raise ValueError("scaling difficulty cannot be negative")
    parallel_world = is_parallel_world_map(request_map_id)
    if (
        is_release225()
        and scaling_difficulty > RELEASE225_MAX_MAP_DIFFICULTY
        and not parallel_world
    ):
        raise ValueError(
            f"R225 supports scaling difficulties through "
            f"{RELEASE225_MAX_MAP_DIFFICULTY}; received {scaling_difficulty}"
        )
    if (
        is_release225()
        and parallel_world
        and scaling_difficulty > RELEASE225_MAX_PARALLEL_WORLD_DIFFICULTY
    ):
        raise ValueError(
            f"R225 Parallel World supports scaling difficulties through "
            f"{RELEASE225_MAX_PARALLEL_WORLD_DIFFICULTY}; "
            f"received {scaling_difficulty}"
        )

    with _open_read_only(static_database_path) as database:
        if is_release225() or not compat.table_exists(database, "_Template_MapAccessGroup"):
            return _resolve_map_config_access(
                database,
                request_map_id,
                player_level=player_level,
                scaling_difficulty=scaling_difficulty,
            )
        row = database.execute(
            """
            SELECT mag.AccessGroup, mag.Difficulty,
                   COALESCE(mt.MapTemplate, mag.AccessGroup)
            FROM _Template_MapAccessGroup AS mag
            LEFT JOIN _Template_MapTemplate AS mt
              ON mt.AccessGroup=mag.AccessGroup
            WHERE mag.Id=?
            ORDER BY mt.rowid
            LIMIT 1
            """,
            (request_map_id,),
        ).fetchone()
        if row is None:
            direct_template = database.execute(
                """
                SELECT COALESCE(MapType, ''), COALESCE(AccessGroup, '')
                FROM _Template_MapTemplate
                WHERE MapTemplate=? LIMIT 1
                """,
                (request_map_id,),
            ).fetchone()
            direct_access_template = database.execute(
                '''
                SELECT MapTemplate
                FROM _Template_MapTemplate
                WHERE AccessGroup=?
                ORDER BY rowid
                LIMIT 1
                ''',
                (request_map_id,),
            ).fetchone()
            promoted = (
                (request_map_id, request_map_id, 0)
                if direct_template is None
                and direct_access_template is not None
                else _default_heroic_access(
                    database,
                    str(direct_template[1] or request_map_id),
                )
                if (
                    direct_template is not None
                    and str(direct_template[0]).casefold() == "heroic"
                )
                else None
            )
            if promoted is None:
                return MapAccessSelection(
                    request_map_id,
                    request_map_id,
                    request_map_id,
                    0,
                    scaling_difficulty,
                    None,
                )
            request_map_id, access_group_id, map_difficulty = promoted
            physical_map_id = _physical_map_for_access_group(
                database, access_group_id
            )
        else:
            access_group_id = str(row[0] or request_map_id)
            physical_map_id = str(row[2] or access_group_id)
            map_difficulty = int(row[1] or 0)

        template = database.execute(
            """
            SELECT MonsterScaleLevel, IgnoreDifficultySelection,
                   COALESCE(MapType, '')
            FROM _Template_MapTemplate
            WHERE AccessGroup=? OR MapTemplate=?
            ORDER BY CASE WHEN AccessGroup=? THEN 0 ELSE 1 END, rowid
            LIMIT 1
            """,
            (access_group_id, physical_map_id, access_group_id),
        ).fetchone()
        if (
            template is not None
            and str(template[2]).casefold() == "heroic"
            and map_difficulty <= 0
        ):
            promoted = _default_heroic_access(database, access_group_id)
            if promoted is None:
                raise ValueError(
                    f"heroic map {physical_map_id!r} has no positive "
                    "difficulty access"
                )
            request_map_id, access_group_id, map_difficulty = promoted
            physical_map_id = _physical_map_for_access_group(
                database, access_group_id
            )

        difficulty = database.execute(
            """
            SELECT MonsterLevelPlus
            FROM _Template_MapDifficulty
            WHERE CAST(Id AS INTEGER)=? LIMIT 1
            """,
            (map_difficulty,),
        ).fetchone()
        if difficulty is None:
            raise ValueError(
                f"map access {request_map_id!r} uses unknown difficulty "
                f"{map_difficulty}"
            )
        level_plus = int(difficulty[0] or 0)

        # A map is level-scaled when its access group exposes difficulty
        # choices or its template explicitly owns a scaling level.  The
        # selected MapDifficulty adds the exact offset seen in retail
        # (the captured R261 flow used level 100 + difficulty 3's 15 =
        # monster level 115). The active R225 player-level cap is applied
        # below before that authored offset is added.
        scaled = bool(
            map_difficulty
            or (
                template is not None
                and int(template[1] or 0) != 0
            )
        )
        monster_level = (
            min(PLAYER_LEVEL_CAP, max(1, int(player_level))) + level_plus
            if scaled else None
        )

        factor = database.execute(
            """
            SELECT 1 FROM _Template_DifficultyFactors
            WHERE CAST(Id AS INTEGER)=? LIMIT 1
            """,
            (scaling_difficulty,),
        ).fetchone()
        if factor is None:
            raise ValueError(
                f"unknown scaling difficulty {scaling_difficulty}"
            )

    return MapAccessSelection(
        request_map_id,
        physical_map_id,
        access_group_id,
        map_difficulty,
        scaling_difficulty,
        monster_level,
    )


@dataclass(frozen=True)
class MapEntryKey:
    """One authored item the player must carry to enter a map access row."""

    template_id: str
    amount: int


def _parse_entry_key_tokens(
    key_id: str,
    teleport_key_id: str,
    *,
    active_event_ids: frozenset[str],
) -> tuple[MapEntryKey, ...]:
    """Merge ``item[:amount[:event]]`` tokens, keeping the largest amount.

    ``TeleportKeyId`` repeats the difficulty keys already listed in ``KeyId``
    next to the travel-item cost; merging by template avoids charging twice.
    A token gated by ``<event>`` is skipped while the corresponding
    ``<event without _key>_no_key`` event is active (R225's key-free Hell
    difficulties).
    """

    merged: dict[str, int] = {}
    for raw in (key_id, teleport_key_id):
        for token in str(raw or "").split(";"):
            fields = [field.strip() for field in token.split(":")]
            template_id = fields[0]
            if not template_id:
                continue
            amount_text = fields[1] if len(fields) > 1 else ""
            amount = int(amount_text) if amount_text.isdecimal() else 1
            if amount <= 0:
                continue
            event_id = fields[2].casefold() if len(fields) > 2 else ""
            if event_id.endswith("_key") and (
                event_id[:-len("_key")] + "_no_key"
            ) in active_event_ids:
                continue
            merged[template_id] = max(merged.get(template_id, 0), amount)
    return tuple(
        MapEntryKey(template_id, merged[template_id])
        for template_id in sorted(merged)
    )


def map_entry_requirements(
    static_database_path: str | Path,
    access: MapAccessSelection | str,
    *,
    include_teleport: bool = False,
    active_event_ids: Iterable[str] = (),
) -> tuple[MapEntryKey, ...]:
    """Return the items an entry into ``access`` consumes.

    ``KeyId`` is the entry cost for the selected MapConfig row.  A bare
    template row (for example ``a0506_boss``) keeps its per-difficulty keys on
    the sibling rows, so the selected scaling difficulty selects that row.
    """

    request_map_id = (
        access.request_map_id
        if isinstance(access, MapAccessSelection)
        else str(access)
    )
    scaling_difficulty = (
        max(0, int(access.scaling_difficulty))
        if isinstance(access, MapAccessSelection)
        else 0
    )
    with _open_read_only(static_database_path) as database:
        present = compat.columns(database, compat.MAP_CONFIG_TABLE)
        if "KeyId" not in present:
            return ()
        wanted = ("Id", "MapTemplate", "Difficulty", "KeyId", "TeleportKeyId")
        selected = compat.projection(database, compat.MAP_CONFIG_TABLE, wanted)
        row = database.execute(
            f"SELECT {selected} FROM {compat.MAP_CONFIG_TABLE} "
            "WHERE Id=? ORDER BY rowid LIMIT 1",
            (request_map_id,),
        ).fetchone()
        if row is None:
            row = database.execute(
                f"SELECT {selected} FROM {compat.MAP_CONFIG_TABLE} "
                "WHERE MapTemplate=? "
                "ORDER BY CASE WHEN CAST(Difficulty AS INTEGER)=0 THEN 0 ELSE 1 END, "
                "CAST(Difficulty AS INTEGER), Id LIMIT 1",
                (request_map_id,),
            ).fetchone()
        if row is None:
            return ()
        _row_id, map_template, raw_difficulty, key_id, teleport_key_id = row
        difficulty = int(raw_difficulty or 0)
        if scaling_difficulty > max(0, difficulty):
            tier = database.execute(
                f"SELECT {selected} FROM {compat.MAP_CONFIG_TABLE} "
                "WHERE MapTemplate=? AND CAST(Difficulty AS INTEGER)=? "
                "ORDER BY rowid LIMIT 1",
                (str(map_template), scaling_difficulty),
            ).fetchone()
            if tier is not None and (
                str(tier[3] or "").strip() or str(tier[4] or "").strip()
            ):
                key_id, teleport_key_id = tier[3], tier[4]
    return _parse_entry_key_tokens(
        str(key_id or ""),
        str(teleport_key_id or "") if include_teleport else "",
        active_event_ids=frozenset(
            str(event_id).casefold() for event_id in active_event_ids
        ),
    )
