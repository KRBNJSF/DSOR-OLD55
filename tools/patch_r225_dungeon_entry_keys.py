"""Author R225 Hell entry-key costs for Standard dungeon map-access rows.

Retail R225 leaves the Standard dungeon rows for Hell I-III without a ``KeyId``,
so the client's map-access window shows no entry requirement and the server has
nothing to charge. This migration writes the same ``pw_enter_locked_difficulty_key``
costs that the parallel-world dungeons already use, scoped to the difficulty
tier events so the client renders them (``season_difficulty_0X_key``).
"""

from __future__ import annotations

import argparse
import os
from pathlib import Path
import shutil
import sqlite3
import sys


KEY_ITEM_ID = "pw_enter_locked_difficulty_key"
DIFFICULTY_KEY_AMOUNTS = {4: 10, 5: 15, 6: 20}


def default_database_path() -> Path:
    local_app_data = os.environ.get("LOCALAPPDATA")
    if not local_app_data:
        raise RuntimeError("LOCALAPPDATA is not set; pass --database explicitly")
    return (
        Path(local_app_data)
        / "Temp"
        / "DSOClient"
        / "dlcache"
        / "export_win32"
        / "db"
        / "static.db4"
    )


def patch_database(path: Path) -> tuple[int, tuple[str, ...], Path]:
    path = path.expanduser().resolve()
    if not path.is_file():
        raise FileNotFoundError(path)

    backup = path.with_name(f"{path.stem}.before-r225-dungeon-entry-keys{path.suffix}")
    if not backup.exists():
        shutil.copy2(path, backup)

    database = sqlite3.connect(path)
    try:
        columns = {
            row[1]
            for row in database.execute('PRAGMA table_info("_Template_MapConfig")')
        }
        required = {"MapTemplate", "MapType", "MapAccess", "Difficulty", "KeyId"}
        if not required.issubset(columns):
            raise RuntimeError(
                f"{path} does not contain a compatible _Template_MapConfig"
            )

        templates = tuple(
            row[0]
            for row in database.execute(
                "SELECT MapTemplate FROM _Template_MapConfig "
                "WHERE MapType='Standard' AND MapAccess='MapAccessWindow' "
                "AND CAST(Difficulty AS INTEGER) BETWEEN 4 AND 6 "
                "GROUP BY MapTemplate "
                "HAVING SUM(CASE WHEN TRIM(COALESCE(KeyId,''))<>'' THEN 1 ELSE 0 END)=0 "
                "ORDER BY MapTemplate"
            )
        )
        if not templates:
            return 0, (), backup

        placeholders = ",".join("?" for _ in templates)
        updated = 0
        with database:
            for difficulty, amount in DIFFICULTY_KEY_AMOUNTS.items():
                token = (
                    f"{KEY_ITEM_ID}:{amount}:season_difficulty_0{difficulty}_key"
                )
                cursor = database.execute(
                    "UPDATE _Template_MapConfig SET KeyId=? "
                    "WHERE MapType='Standard' AND MapAccess='MapAccessWindow' "
                    "AND CAST(Difficulty AS INTEGER)=? "
                    "AND TRIM(COALESCE(KeyId,''))='' "
                    f"AND MapTemplate IN ({placeholders})",
                    (token, difficulty, *templates),
                )
                updated += cursor.rowcount
        return updated, templates, backup
    finally:
        database.close()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--database", type=Path, default=None)
    args = parser.parse_args()
    try:
        database = args.database or default_database_path()
        updated, templates, backup = patch_database(database)
    except (OSError, RuntimeError, sqlite3.Error) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    print(
        f"Authored {KEY_ITEM_ID} entry costs on {updated} row(s) across "
        f"{len(templates)} Standard dungeon template(s) in {database.resolve()}; "
        f"backup: {backup}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
