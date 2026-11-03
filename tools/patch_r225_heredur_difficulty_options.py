"""Author the scaling difficulty options of Heredur's Tomb (a0204_boss).

Retail R225 ships ``a0204_boss`` with a single ``_Template_MapConfig`` row, so
``boss_heredur_travelitem``'s map-access window offers only "Normal". Every
other boss room (``a0407_boss``, ``b1203_boss``, ``c2310_boss``) exposes seven
rows: the base row plus ``<map>_01``..``<map>_06`` with ``Difficulty`` 1..6.

This migration appends those six rows next to the existing one in both the
server's ``static.db4`` and the client's export. The new rows copy the base
row, which keeps the entry free of a new key cost (``KeyId`` stays empty) and
keeps one travel ration as the price of every tier.
"""

from __future__ import annotations

import argparse
import os
from pathlib import Path
import shutil
import sqlite3
import sys


MAP_TEMPLATE = "a0204_boss"
TIER_LEVELS = {1: 16, 2: 40, 3: 50, 4: 55, 5: 55, 6: 55}
PROJECT_ROOT = Path(__file__).resolve().parents[1]


def default_database_paths() -> tuple[Path, ...]:
    paths = [PROJECT_ROOT / "data" / "db" / "static.db4"]
    local_app_data = os.environ.get("LOCALAPPDATA")
    if local_app_data:
        paths.append(
            Path(local_app_data)
            / "Temp"
            / "DSOClient"
            / "dlcache"
            / "export_win32"
            / "db"
            / "static.db4"
        )
    return tuple(path for path in paths if path.is_file())


def tier_overrides(difficulty: int) -> dict[str, object]:
    level = TIER_LEVELS[difficulty]
    scaled = difficulty >= 4
    return {
        "Id": f"{MAP_TEMPLATE}_{difficulty:02d}",
        "Difficulty": difficulty,
        "RequiredLevel": level,
        "RecommendedLevel": level,
        "LevelRangeMin": level,
        "LevelRangeMax": 55,
        "MonsterScaleLevel": 1,
        "EventId": "scaling_difficulty_unlock" if scaled else "",
        "MapStatusEffect": "difficulty_mode" if scaled else "",
        # Sibling boss rooms price every tier higher (a0407_boss_06 asks for
        # seven rations). The server charges this list on travel-item entry,
        # minus the ration that opened the window, so the ladder is what a
        # tier really costs.
        "TeleportKeyId": f"boss_heredur_travelitem:{difficulty + 1}",
        # The client colours scaled tiers' loot by the player's level.
        "ItemDropLevelContext": "Player",
    }


def patch_database(path: Path) -> tuple[int, Path]:
    path = path.expanduser().resolve()
    if not path.is_file():
        raise FileNotFoundError(path)

    backup = path.with_name(
        f"{path.stem}.before-r225-heredur-difficulties{path.suffix}"
    )
    if not backup.exists():
        shutil.copy2(path, backup)

    database = sqlite3.connect(path)
    try:
        columns = [
            row[1]
            for row in database.execute('PRAGMA table_info("_Template_MapConfig")')
        ]
        if not columns:
            raise RuntimeError(
                f"{path} does not contain a _Template_MapConfig table"
            )
        rows = {
            row[0]: dict(zip(columns, row))
            for row in database.execute(
                f'SELECT * FROM "_Template_MapConfig" WHERE MapTemplate=?',
                (MAP_TEMPLATE,),
            )
        }
        base = rows.get(MAP_TEMPLATE)
        if base is None:
            raise RuntimeError(f"{path} has no {MAP_TEMPLATE!r} MapConfig row")

        written = 0
        with database:
            for difficulty in TIER_LEVELS:
                overrides = tier_overrides(difficulty)
                row = {**base, **overrides}
                existing = rows.get(str(overrides["Id"]))
                if existing is None:
                    names = ", ".join(f'"{name}"' for name in columns)
                    marks = ", ".join("?" for _ in columns)
                    database.execute(
                        f'INSERT INTO "_Template_MapConfig" ({names}) '
                        f"VALUES ({marks})",
                        tuple(row[name] for name in columns),
                    )
                else:
                    changed = {
                        name: row[name]
                        for name in overrides
                        if existing.get(name) != row[name]
                    }
                    if not changed:
                        continue
                    assignments = ", ".join(
                        f'"{name}"=?' for name in changed
                    )
                    database.execute(
                        f'UPDATE "_Template_MapConfig" SET {assignments} '
                        "WHERE Id=?",
                        (*changed.values(), row["Id"]),
                    )
                written += 1
        return written, backup
    finally:
        database.close()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--database", type=Path, action="append", default=None,
        help="static.db4 to patch; repeatable (default: server and client)",
    )
    args = parser.parse_args()
    try:
        databases = tuple(args.database or default_database_paths())
        if not databases:
            raise RuntimeError("no static.db4 found; pass --database")
        for database in databases:
            written, backup = patch_database(database)
            print(
                f"{MAP_TEMPLATE}: {written} difficulty row(s) in "
                f"{database.resolve()}; backup: {backup}"
            )
    except (OSError, RuntimeError, sqlite3.Error) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
