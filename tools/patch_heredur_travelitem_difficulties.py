"""Add R225 difficulty choices to Heredur's standard travel item.

The retail Heredur MapConfig exposes a direct ``Standard`` destination with no
difficulty rows. Scaling boss travel items use a MapAccessWindow and one
MapConfig row per supported tier, so this migration exposes Heredur through
Infernal III, matching the other R225 scaling boss arenas.
"""

from __future__ import annotations

import argparse
import os
from pathlib import Path
import shutil
import sqlite3
import sys


MAX_DIFFICULTY = 6
MAP_ID = "a0204_boss"
TRAVEL_ITEM_ID = "boss_heredur_travelitem"
DIFFICULTY_KEY_ID = "scaling_dungeon_boss_key_01"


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


def patch_database(path: Path) -> tuple[int, int, int, Path]:
    path = path.expanduser().resolve()
    if not path.is_file():
        raise FileNotFoundError(path)

    backup = path.with_name(f"{path.stem}.before-heredur-difficulties{path.suffix}")
    if not backup.exists():
        shutil.copy2(path, backup)

    database = sqlite3.connect(path)
    try:
        columns = [
            row[1]
            for row in database.execute(
                'PRAGMA table_info("_Template_MapConfig")'
            )
        ]
        required = {
            "Id", "MapTemplate", "Difficulty", "MapType", "MapAccess",
            "AccessGroup", "EventId", "MapStatusEffect", "KeyId",
            "TeleportKeyId", "RecommendedLevel",
            "LevelRangeMin", "LevelRangeMax", "MonsterScaleLevel",
            "OfferId", "ItemDropLevelContext",
        }
        if not required.issubset(columns):
            missing = ", ".join(sorted(required - set(columns)))
            raise RuntimeError(
                f"{path} has an incompatible _Template_MapConfig; missing {missing}"
            )

        base_result = database.execute(
            f'SELECT {", ".join(f"\"{column}\"" for column in columns)} '
            'FROM "_Template_MapConfig" WHERE "Id"=? LIMIT 1',
            (MAP_ID,),
        ).fetchone()
        if base_result is None:
            raise RuntimeError(f"{path} does not contain MapConfig {MAP_ID!r}")
        base = dict(zip(columns, base_result))

        required_level = max(
            1, int(base.get("RecommendedLevel") or base.get("RequiredLevel") or 1)
        )
        tier_levels = {
            1: required_level,
            2: max(required_level, 40),
            3: max(required_level, 50),
            4: 55,
            5: 55,
            6: 55,
        }
        replacements = 0
        removed = 0
        with database:
            database.execute(
                'UPDATE "_Template_MapConfig" SET "MapAccess"=? WHERE "Id"=?',
                ("MapAccessWindow", MAP_ID),
            )
            cursor = database.execute(
                'DELETE FROM "_Template_MapConfig" '
                'WHERE "MapTemplate"=? AND CAST("Difficulty" AS INTEGER)>?',
                (MAP_ID, MAX_DIFFICULTY),
            )
            removed = cursor.rowcount

            for difficulty in range(1, MAX_DIFFICULTY + 1):
                row = dict(base)
                tier_level = tier_levels[difficulty]
                row.update({
                    "Id": f"{MAP_ID}_{difficulty:02d}",
                    "RequiredLevel": tier_level,
                    "Difficulty": difficulty,
                    "MapTemplate": MAP_ID,
                    "MapType": "Standard",
                    "MapAccess": "MapAccessWindow",
                    "AccessGroup": MAP_ID,
                    "EventId": (
                        "scaling_difficulty_unlock" if difficulty >= 4 else ""
                    ),
                    "KeyId": f"{DIFFICULTY_KEY_ID}:{difficulty}",
                    "TeleportKeyId": (
                        f"{TRAVEL_ITEM_ID}:{difficulty + 1};"
                        f"{DIFFICULTY_KEY_ID}:{difficulty}"
                    ),
                    "RecommendedLevel": tier_level,
                    "LevelRangeMin": tier_level,
                    "LevelRangeMax": 55,
                    "MonsterScaleLevel": 1,
                    "MapStatusEffect": "difficulty_mode" if difficulty >= 4 else "",
                    "OfferId": "global_scaling_dungeon_boss_key_01",
                    "ItemDropLevelContext": "Player",
                    "ItemDropLevelVariation": 1,
                })
                values = [row[column] for column in columns]
                quoted_columns = ", ".join(f'"{column}"' for column in columns)
                placeholders = ", ".join("?" for _ in columns)
                updates = ", ".join(
                    f'"{column}"=excluded."{column}"'
                    for column in columns if column != "Id"
                )
                cursor = database.execute(
                    f'INSERT INTO "_Template_MapConfig" ({quoted_columns}) '
                    f'VALUES ({placeholders}) '
                    f'ON CONFLICT("Id") DO UPDATE SET {updates}',
                    values,
                )
                replacements += int(cursor.rowcount > 0)

        return MAX_DIFFICULTY, replacements, removed, backup
    finally:
        database.close()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--database", type=Path, default=None)
    args = parser.parse_args()
    try:
        database = args.database or default_database_path()
        _max_difficulty, updated, removed, backup = patch_database(database)
    except (OSError, RuntimeError, sqlite3.Error) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    print(
        f"Enabled Heredur difficulty choices through Infernal III "
        f"(0-{MAX_DIFFICULTY}) "
        f"in {database.resolve()}; added/updated {updated} access rows, "
        f"removed {removed} rows above Infernal III; "
        f"backup: {backup}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
