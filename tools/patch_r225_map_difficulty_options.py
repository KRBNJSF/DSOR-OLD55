"""Hide release-261 Standard/Heroic difficulties above Hell III in an R225 client DB.

The official client builds its difficulty picker from its local
``_Template_MapConfig`` rows. The R225 server clamps out-of-range travel
requests, but it cannot remove choices from a client's local catalog. This
small migration keeps that client-facing catalog aligned with the R225 cap.
"""

from __future__ import annotations

import argparse
import os
from pathlib import Path
import shutil
import sqlite3
import sys


MAX_RELEASE225_MAP_DIFFICULTY = 6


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


def patch_database(path: Path) -> tuple[int, Path]:
    path = path.expanduser().resolve()
    if not path.is_file():
        raise FileNotFoundError(path)

    backup = path.with_name(f"{path.stem}.before-r225-difficulty-cap{path.suffix}")
    if not backup.exists():
        shutil.copy2(path, backup)

    database = sqlite3.connect(path)
    try:
        columns = {
            row[1] for row in database.execute(
                'PRAGMA table_info("_Template_MapConfig")'
            )
        }
        if not {"Difficulty", "MapType"}.issubset(columns):
            raise RuntimeError(
                f"{path} does not contain a compatible _Template_MapConfig"
            )
        with database:
            cursor = database.execute(
                "DELETE FROM _Template_MapConfig "
                "WHERE CAST(Difficulty AS INTEGER)>?",
                (MAX_RELEASE225_MAP_DIFFICULTY,),
            )
        return cursor.rowcount, backup
    finally:
        database.close()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--database", type=Path, default=None)
    args = parser.parse_args()
    try:
        database = args.database or default_database_path()
        removed, backup = patch_database(database)
    except (OSError, RuntimeError, sqlite3.Error) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    print(
        f"Removed {removed} Standard/Heroic map difficulty row(s) above "
        f"{MAX_RELEASE225_MAP_DIFFICULTY} from {database.resolve()}; "
        f"backup: {backup}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
