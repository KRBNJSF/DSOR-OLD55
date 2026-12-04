"""Count the SQL statements one cold monster-encounter build issues.

The build runs 1.4 s on ``h0006_valley_dun`` and 0.7 s of that is SQLite, over
1677 statements. This groups them by normalised text so the N+1 pattern is
visible::

    python tools/profile_encounter_sql.py h0006_valley_dun

``sqlite3.Connection`` is immutable, so the statements are collected through a
trace callback installed on every connection opened while the probe runs.
"""

from __future__ import annotations

from collections import Counter
import re
import runpy
import sqlite3
import sys
import time

runpy.run_path("run.py")["load_package"]()

from dso_server.paths import DEFAULT_STATIC_DB_PATH
from dso_server.gameplay.local_monster_state import load_local_monster_encounter

_COUNTS: Counter[str] = Counter()
_original_connect = sqlite3.connect
_installing = True


def _normalize(sql: str) -> str:
    text = " ".join(str(sql).split())
    # Collapse literal lists and IN (...) bodies so one shape counts once.
    text = re.sub(r"IN \([^)]*\)", "IN (...)", text, flags=re.IGNORECASE)
    text = re.sub(r"'[^']*'", "?", text)
    text = re.sub(r"\b\d+(?:\.\d+)?\b", "?", text)
    return text[:150]


def _tracer(sql: str) -> None:
    if _installing:
        return
    _COUNTS[_normalize(sql)] += 1


def _counting_connect(*args, **kwargs):
    connection = _original_connect(*args, **kwargs)
    connection.set_trace_callback(_tracer)
    return connection


sqlite3.connect = _counting_connect
_installing = False
try:
    started = time.perf_counter()
    load_local_monster_encounter(
        str(DEFAULT_STATIC_DB_PATH),
        sys.argv[1] if len(sys.argv) > 1 else "h0006_valley_dun",
        monster_level=1,
        scaling_difficulty=0,
        player_position=(0.0, 0.0, 0.0),
        active_event_flags=frozenset(),
        boss_player_count=1,
    )
    elapsed = time.perf_counter() - started
finally:
    _installing = False
    sqlite3.connect = _original_connect

total = sum(_COUNTS.values())
print(f"{total} statements, {elapsed * 1000.0:.0f} ms total\n")
print(f"{'calls':>7}  statement")
for label, count in _COUNTS.most_common(22):
    print(f"{count:7d}  {label}")
