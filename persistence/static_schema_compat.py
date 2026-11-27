"""Serve current-generation static-database queries from an older client build.

The legacy-client fork (``dso_server_legacy``) runs these same protocol modules
against a ``static.db4`` from an earlier content generation, where tables were
consolidated differently and columns come and go. ``tools/audit_legacy_schema.py``
enumerates the gaps; this module is what call sites use to survive them.

Two rules keep this safe to put in the shared modules:

* **The current schema must be unaffected.** When every requested column is
  present, :func:`projection` returns exactly the column list it was given, so
  the emitted SQL is identical to what the call site used to build by hand.
* **Absence is expressed as NULL, not as a missing key.** Padding with
  ``NULL AS <name>`` keeps ``row["Name"]`` valid, so the existing
  ``value or default`` guards absorb the gap without a second code path. Call
  sites that coerce without a guard -- a bare ``float(row[...])`` -- still need
  an explicit check, because ``None`` is not a number.

Where a column was renamed rather than dropped, pass ``aliases`` to map the
current name onto the legacy one. Where a whole table was consolidated into an
ancestor, the call site has to branch on :func:`table_exists`, because that is a
change of meaning rather than of spelling.
"""

from __future__ import annotations

import sqlite3

__all__ = [
    "columns",
    "table_exists",
    "projection",
    "has_columns",
    "map_template_query",
    "map_template_row_query",
]

# ``_Template_MapConfig`` is the legacy ancestor of ``_Template_MapTemplate``.
# It also carries the difficulty and access columns that the current build moved
# out into ``_Template_MapDifficulty`` and ``_Template_MapAccessGroup``.
MAP_TEMPLATE_TABLE = "_Template_MapTemplate"
MAP_CONFIG_TABLE = "_Template_MapConfig"
MAP_TEMPLATE_ALIASES = {"MapLevel": "RecommendedLevel"}

# R225 MapConfig has no AreaType. Explicit shared map identities, checked
# against the supplied map layouts and the later AreaType export, supply the
# missing urban classification. Never infer a safe zone from a name fragment:
# a0702_kingscity_past_dun and a0700_hidden_village_dun are combat maps.
LEGACY_HUB_MAPS = frozenset({
    'a0000_char', 'a0002_start_hub', 'a0006_grimford_hub',
    'a0200_kingscity', 'a0401_oldchapel', 'a0501_princecamp',
    'b1100_hub', 'b1200_hub', 'c2100_hub', 'c2200_hub',
    'f4100_hub', 'g0000_outpost_01_hub', 'g0003_tribe_01_hub',
    'h0001_hub', 'pw000_hub', 'home', 'preview',
    'e_time_01_main_hub',
})

# R225 MapConfig also predates AreaType. These are the outdoor OpenPVE maps
# present in this release's map bundles. Keeping this list explicit avoids
# treating dungeons (or PvP arenas that also use OpenPVE) as wilderness maps
# when selecting actors that should respawn after death.
LEGACY_OPEN_PVE_MAPS = frozenset({
    'a0007_pastures_pve',
    'a0302_wildforest', 'a0400_deadlands', 'a0500_canyon',
    'a0502_burningcoast',
    'b1101_pve', 'b1201_pve',
    'c2101_pve', 'c2201_pve', 'c2202_pve',
    'f4101_pve', 'f4201_pve',
    'g0004_corrupted_jungle_01_pve', 'g0009_templecity_01_pve',
    # The Great Desert is outdoor PvE despite using MapAccessWindow. Its
    # authored SpawnArea and SpawnPoint rows carry 120s/200s respawn timers.
    'h0002_desert_pve',
})


def _legacy_area_type_sql() -> str:
    hubs = ', '.join(
        "'" + name.replace("'", "''") + "'"
        for name in sorted(LEGACY_HUB_MAPS)
    )
    open_pve = ', '.join(
        "'" + name.replace("'", "''") + "'"
        for name in sorted(LEGACY_OPEN_PVE_MAPS)
    )
    return (
        f"CASE WHEN MapTemplate IN ({hubs}) THEN 'Hub' "
        f"WHEN MapTemplate IN ({open_pve}) THEN 'OpenPVE' "
        "ELSE NULL END"
    )


def columns(connection: sqlite3.Connection, table: str) -> frozenset[str]:
    """Column names of ``table``, or an empty set when it does not exist."""

    # PRAGMA cannot be parameterised, and the table names here are module-level
    # literals rather than anything reaching this from a client.
    rows = connection.execute(f'PRAGMA table_info("{table}")').fetchall()
    return frozenset(str(row[1]) for row in rows)


def table_exists(connection: sqlite3.Connection, table: str) -> bool:
    """Whether ``table`` exists, as a table or as a compatibility view."""

    return bool(columns(connection, table))


def has_columns(
    connection: sqlite3.Connection, table: str, *names: str
) -> bool:
    """Whether every named column is present on ``table``."""

    present = columns(connection, table)
    return all(name in present for name in names)


def projection(
    connection: sqlite3.Connection,
    table: str,
    wanted: tuple[str, ...],
    *,
    aliases: dict[str, str] | None = None,
) -> str:
    """Build a select list for ``wanted`` that an older schema can still serve.

    Present columns are named as given. A column named in ``aliases`` whose
    source exists is selected through it. Anything else becomes ``NULL AS name``
    so the result rows keep their shape.
    """

    present = columns(connection, table)
    if not present:
        raise LookupError(f"{table} does not exist in this database")
    parts = []
    for name in wanted:
        if name in present:
            parts.append(name)
            continue
        if name == 'AreaType' and table == MAP_CONFIG_TABLE and 'MapTemplate' in present:
            parts.append(_legacy_area_type_sql() + ' AS AreaType')
            continue
        source = (aliases or {}).get(name)
        if source and source in present:
            parts.append(f"{source} AS {name}")
            continue
        parts.append(f"NULL AS {name}")
    return ", ".join(parts)


def map_template_query(
    connection: sqlite3.Connection, wanted: tuple[str, ...]
) -> str:
    """A complete SELECT serving map templates from either generation.

    Neither build is one row per map, and they vary along different axes. The
    current ``_Template_MapTemplate`` varies by region -- 570 rows over 321
    distinct ``MapTemplate`` values, the duplicates being regional variants added
    after the legacy client shipped. The legacy ``_Template_MapConfig`` has no
    ``Region`` at all and varies by difficulty instead: 1,031 rows over 232 maps,
    keyed by a per-variant ``Id`` the current schema does not have.

    So the current table is passed through untouched, keeping its regional rows,
    while the legacy one collapses to its lowest-difficulty variant per map.
    Selecting ``Difficulty = 0`` instead would look equivalent and quietly lose
    the 36 maps whose variants all start above zero; the ``MIN(Difficulty)``
    aggregate is what makes the other bare columns resolve to that same row.

    Callers that need every variant must not use this -- it is for the lookups
    that ask what a map *is*, not which difficulties it offers.
    """

    if table_exists(connection, MAP_TEMPLATE_TABLE):
        return f"SELECT {', '.join(wanted)} FROM {MAP_TEMPLATE_TABLE}"
    selected = projection(
        connection, MAP_CONFIG_TABLE, wanted, aliases=MAP_TEMPLATE_ALIASES
    )
    return (
        f"SELECT {selected}, MIN(Difficulty) AS _base_difficulty "
        f"FROM {MAP_CONFIG_TABLE} GROUP BY MapTemplate"
    )


def map_template_row_query(
    connection: sqlite3.Connection, wanted: tuple[str, ...]
) -> str:
    """A single-map lookup, taking ``MapTemplate`` as its one parameter.

    The same two-generation problem as :func:`map_template_query`, but for the
    ``WHERE MapTemplate=? LIMIT 1`` shape. On the legacy table the difficulty
    variants are ordered so the lowest is returned, matching the representative
    that the grouped query picks.

    Legacy ``AreaType`` is absent from the database. The projection restores
    known hub and outdoor OpenPVE map identities; other legacy maps retain an
    unknown area type.
    """

    if table_exists(connection, MAP_TEMPLATE_TABLE):
        return (
            f"SELECT {', '.join(wanted)} FROM {MAP_TEMPLATE_TABLE} "
            "WHERE MapTemplate=? LIMIT 1"
        )
    selected = projection(
        connection, MAP_CONFIG_TABLE, wanted, aliases=MAP_TEMPLATE_ALIASES
    )
    return (
        f"SELECT {selected} FROM {MAP_CONFIG_TABLE} "
        "WHERE MapTemplate=? ORDER BY Difficulty LIMIT 1"
    )


def prepare_legacy_map_views(connection: sqlite3.Connection) -> sqlite3.Connection:
    """Expose legacy map routes through connection-local, read-only projections.

    The original database is never changed. Difficulty variants remain separate
    in the access view, and the template view selects the lowest variant.
    """
    if table_exists(connection, MAP_TEMPLATE_TABLE) or not table_exists(connection, MAP_CONFIG_TABLE):
        return connection
    connection.execute("""
        CREATE TEMP VIEW IF NOT EXISTS _Template_MapAccessGroup AS
        SELECT rowid AS rowid, Id,
               COALESCE(NULLIF(AccessGroup, ''), MapTemplate) AS AccessGroup,
               Difficulty, MapStatusEffect, MapTemplate, UnlockingQuest,
               RequiredLevel, KeyId, TeleportKeyId, UnlockKeyId, EventId,
               MapAccess, OfferId, RecommendedLevel, LevelRangeMin, LevelRangeMax
        FROM main._Template_MapConfig
    """)
    area_type = _legacy_area_type_sql()
    connection.execute(f"""
        CREATE TEMP VIEW IF NOT EXISTS _Template_MapTemplate AS
        SELECT rowid AS rowid, *, RecommendedLevel AS MapLevel,
               {area_type} AS AreaType, 0 AS IgnoreDifficultySelection,
               MIN(Difficulty) AS _base_difficulty
        FROM main._Template_MapConfig GROUP BY MapTemplate
    """)
    return connection


def connect_with_legacy_maps(database, *args, **kwargs):
    connection = sqlite3.connect(database, *args, **kwargs)
    try:
        return prepare_legacy_map_views(connection)
    except Exception:
        connection.close()
        raise
