"""Resolve authored player skill resources to this build's static row indexes."""

from functools import lru_cache
import sqlite3

from dso_server.paths import DEFAULT_STATIC_DB_PATH


@lru_cache(maxsize=None)
def skill_index(resource_id: str) -> int:
    with sqlite3.connect(
        f"file:{DEFAULT_STATIC_DB_PATH.as_posix()}?mode=ro", uri=True
    ) as database:
        row = database.execute(
            "SELECT rowid - 1 FROM _Template_Skill WHERE Id = ? LIMIT 1",
            (str(resource_id),),
        ).fetchone()
    if row is None:
        raise AssertionError(f"skill {resource_id!r} is missing from this static DB")
    return int(row[0])
