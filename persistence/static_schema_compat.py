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

import os
import sqlite3
import threading
from pathlib import Path

__all__ = [
    "columns",
    "table_exists",
    "projection",
    "has_columns",
    "map_template_query",
    "map_template_row_query",
    "prepare_legacy_map_views",
    "connect_with_legacy_maps",
    "read_only_connection",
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


# ``PRAGMA table_info`` re-parses the CREATE statement on every call: 12 us for
# a 4-column view, 46 us for the 34-column ``_Template_MapConfig`` and 106 us
# for the 98-column ``_Template_Monster``. The 08:46 stress log put
# ``columns <- table_exists`` at 20.6% of the gameplay-deadline thread while
# 250 monsters fought, and the answer it kept recomputing is a constant: a
# static database's schema cannot change while a connection is open.
#
# ``sqlite3.Connection`` carries no attribute dictionary and cannot be weakly
# referenced, so the memo lives beside the connection in a registry keyed by
# ``id()`` that also stores the connection. Holding the connection is what
# makes the key sound: an id can never be matched to a different object while
# its entry keeps the original alive. Only long-lived shared connections are
# registered (``read_only_connection`` and ``readonly_db.connect``); a
# connection opened for one query keeps paying the PRAGMA, which is the price
# of never answering from a memo that belongs to a different database.
_MEMOS: dict[int, tuple[sqlite3.Connection, dict]] = {}
_MEMOS_LOCK = threading.Lock()


def attach_schema_memo(connection: sqlite3.Connection) -> None:
    """Memoise :func:`columns` for a connection that outlives one query.

    Call this only after any DDL the connection needs has run -- for the
    static database that is ``prepare_legacy_map_views`` -- and pair it with
    :func:`forget_schema_memo` when the connection is closed.
    """

    with _MEMOS_LOCK:
        _MEMOS[id(connection)] = (connection, {})


def forget_schema_memo(connection: sqlite3.Connection) -> None:
    """Stop memoising :func:`columns` for ``connection``."""

    with _MEMOS_LOCK:
        _MEMOS.pop(id(connection), None)


def _schema_memo(connection: sqlite3.Connection) -> dict | None:
    """The column memo owned by ``connection``, if it has one."""

    with _MEMOS_LOCK:
        entry = _MEMOS.get(id(connection))
    if entry is None or entry[0] is not connection:
        return None
    return entry[1]


def _forget_columns(connection: sqlite3.Connection) -> None:
    """Drop ``connection``'s memo, for callers that change its schema."""

    forget_schema_memo(connection)


def columns(connection: sqlite3.Connection, table: str) -> frozenset[str]:
    """Column names of ``table``, or an empty set when it does not exist."""

    memo = _schema_memo(connection)
    if memo is not None:
        cached = memo.get(table)
        if cached is not None:
            return cached
    # PRAGMA cannot be parameterised, and the table names here are module-level
    # literals rather than anything reaching this from a client.
    rows = connection.execute(f'PRAGMA table_info("{table}")').fetchall()
    present = frozenset(str(row[1]) for row in rows)
    if memo is not None:
        memo[table] = present
    return present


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
    # This is the only DDL any static connection ever sees, and it lands
    # between the two probes above and the first content query. Drop any memo
    # so a view cannot be reported absent by an answer given before it existed.
    _forget_columns(connection)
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


# One read-only connection per thread and database file. Per-template lookups
# used to open their own, and every open pays prepare_legacy_map_views: two
# PRAGMA table_info probes plus two CREATE TEMP VIEW statements. A cold
# monster-encounter build opened 237 connections, so 1002 of the 1676
# statements it ran were that per-open work rather than content reads.
_READ_ONLY_CONNECTIONS = threading.local()
_READ_ONLY_CONNECTION_LIMIT = 8


def read_only_connection(database) -> sqlite3.Connection:
    """A reusable read-only connection to ``database``.

    The caller must treat it as read-only and must not close it: it is shared
    by every lookup on this thread that reads the same file. The entry is
    revalidated against the file's stat signature, so a rewritten or replaced
    database -- which is how the fixtures swap content -- gets a fresh
    connection instead of a stale one.
    """

    path = Path(os.fspath(database))
    try:
        info = path.stat()
        signature = (info.st_ino, info.st_mtime_ns, info.st_size)
    except OSError:
        signature = None
    cache = getattr(_READ_ONLY_CONNECTIONS, "entries", None)
    if cache is None:
        cache = _READ_ONLY_CONNECTIONS.entries = {}
    key = path.as_posix()
    cached = cache.get(key)
    if cached is not None and signature is not None and cached[0] == signature:
        return cached[1]
    connection = connect_with_legacy_maps(
        f"file:{key}?mode=ro", uri=True
    )
    # The temp views must outlive this call. They are created in autocommit
    # mode, but committing makes that explicit now that the connection is
    # shared instead of discarded after a single ``with`` block.
    connection.commit()
    if signature is None:
        return connection
    if cached is not None:
        _discard_connection(cached[1])
    cache[key] = (signature, connection)
    # The views already exist, so every answer this connection gives from here
    # on is stable.
    attach_schema_memo(connection)
    while len(cache) > _READ_ONLY_CONNECTION_LIMIT:
        stale_key = next(iter(cache))
        if stale_key == key:
            break
        _, stale = cache.pop(stale_key)
        _discard_connection(stale)
    return connection


def _discard_connection(connection: sqlite3.Connection) -> None:
    """Close an evicted shared connection and drop its schema memo."""

    forget_schema_memo(connection)
    try:
        connection.close()
    except sqlite3.Error:
        pass
