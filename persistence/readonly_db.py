"""Reusable read-only SQLite connections, one per thread per database.

Opening ``static.db4`` costs ~56us -- small on its own, but the combat path did
it per item-set effect resolution and per skill cast, so a busy server paid it
thousands of times a second for a file that never changes.

Connections are cached **per thread** rather than shared. A single shared
connection would need ``check_same_thread=False`` plus external serialisation,
and this server runs timer threads alongside the receive thread; a per-thread
cache gets the same saving with none of that risk.

The cache is keyed by the path as given. Resolving it first would let
differently-spelled paths share a connection, but ``Path.resolve()`` touches
the filesystem and measured *slower than simply reopening the database* -- it
turned the whole optimisation into a no-op. The key is normalised through
``os.fspath`` instead, which is free and is enough to stop a ``Path`` argument
and the same path as a ``str`` from opening two connections to one file: both
spellings pay ``prepare_legacy_map_views`` again, and the 08:46 stress log
showed that work at 9.9% of the gameplay-deadline thread.
"""

from __future__ import annotations

import os
import sqlite3
from dso_server.persistence.static_schema_compat import (
    attach_schema_memo,
    forget_schema_memo,
    prepare_legacy_map_views,
)
import threading
from pathlib import Path

_local = threading.local()


def connect(path: str | Path) -> sqlite3.Connection:
    """Return this thread's read-only connection for ``path``."""

    cache = getattr(_local, "connections", None)
    if cache is None:
        cache = _local.connections = {}
    key = os.fspath(path)
    connection = cache.get(key)
    if connection is not None:
        return connection
    connection = sqlite3.connect(
        f"file:{Path(path).as_posix()}?mode=ro", uri=True
    )
    prepare_legacy_map_views(connection)
    # The views exist now, so the schema answers this connection gives are
    # stable for its lifetime (persistence/static_schema_compat.py).
    attach_schema_memo(connection)
    cache[key] = connection
    return connection


def close_all() -> None:
    """Close this thread's cached connections (test/shutdown hygiene)."""

    cache = getattr(_local, "connections", None)
    if not cache:
        return
    for connection in cache.values():
        forget_schema_memo(connection)
        try:
            connection.close()
        except sqlite3.Error:
            pass
    cache.clear()
