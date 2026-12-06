"""Prepare an R225 *client* catalog after generating shop enchantment variants.

The workbench treats zero ProbabilityWeighting as a legacy enchantment.
The server catalog retains zero weights so shop variants never roll as loot.
"""
import argparse
from contextlib import closing
from pathlib import Path
import re
import sqlite3


def prepare_client_catalog(path):
    with closing(sqlite3.connect(Path(path).resolve().as_uri() + "?mode=rw", uri=True)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        weights = dict(db.execute("SELECT Id, ProbabilityWeighting FROM _Template_Enchantment"))
        updates = []
        variants = 0
        for name, weight in weights.items():
            if not name.startswith("old55_shop_"):
                continue
            match = re.fullmatch(r"old55_shop_(.+)_[0-9a-f]{16}", name)
            if not match or match[1] not in weights:
                raise ValueError(f"Cannot identify shop enchantment source for {name}")
            variants += 1
            # Inherit only crafting eligibility. Genuine legacy sources stay legacy.
            expected = int(weights[match[1]] != 0)
            if weight != expected:
                updates.append((expected, name))
        db.executemany("UPDATE _Template_Enchantment SET ProbabilityWeighting=? WHERE Id=?", updates)
        if db.execute("PRAGMA quick_check").fetchall() != [("ok",)]:
            raise ValueError("Client catalog integrity check failed")
        return variants, len(updates)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("client_catalog", type=Path, nargs="+")
    for path in parser.parse_args().client_catalog:
        count, changed = prepare_client_catalog(path)
        print(f"{path}: {changed} updated, {count} shop variants checked")
