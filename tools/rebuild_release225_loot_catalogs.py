"""Adapt the R261-authored loot catalogs to the active R225 static database.

The loot lists themselves are server-owned data and are not in static.db4.
This tool therefore keeps the R261 catalog entries where R225 templates and
map/event references still support them, rebuilds template metadata from the
R225 database, and records referenced server lists that still lack source
contents instead of silently treating R261-only templates as valid rewards.

Usage:
  python tools/rebuild_release225_loot_catalogs.py --source-dir <R261 data/catalogs>
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import sqlite3


ROOT = Path(__file__).resolve().parents[1]
CONTAINER_CATEGORIES = {
    "LootGenItem", "LootGenItemAutoIdent", "Selective",
    "LotteryTicket", "Consumable", "HatchEgg",
}


def read_json(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def write_json(path: Path, value: dict) -> None:
    path.write_text(
        json.dumps(value, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )


def template_rows(database: sqlite3.Connection) -> dict[str, dict]:
    return {
        str(row[0]): {
            "category": str(row[1] or ""),
            "required_level": row[2],
            "loot": str(row[3] or ""),
            "name": str(row[4] or ""),
            "obsolete": bool(row[5]),
        }
        for row in database.execute(
            "SELECT Id, ItemCategory, RequiredLevel, Loot, Name, Obsolete "
            "FROM _Template_Item"
        )
    }


def item_id(value: object) -> str:
    return str(value or "").split(",", 1)[0].strip()


def filter_entry(entry: dict, items: dict[str, dict]) -> dict | None:
    value = entry.get("item")
    if value:
        resolved_id = item_id(value)
        if resolved_id not in items:
            return None
        if entry.get("amount") is None and "," in str(value):
            try:
                entry["amount"] = int(str(value).split(",", 1)[1])
            except ValueError:
                pass
        entry["item"] = resolved_id
        entry["item_name"] = items[resolved_id]["name"] or entry.get("item_name")
        entry["item_category"] = items[resolved_id]["category"]
        entry["known_template"] = True
    if "candidates" in entry:
        candidates = [
            value for value in entry.get("candidates", ())
            if item_id(value) in items
        ]
        entry["candidates"] = candidates
        entry["ambiguous"] = len(candidates) > 1
        entry["match"] = (
            "none" if not candidates else "exact" if len(candidates) == 1
            else "ambiguous"
        )
    return entry


def referenced_prop_lists(database: sqlite3.Connection, maps_dir: Path) -> set[str]:
    result: set[str] = set()
    for table in ("_Template_StateObject", "_Template_DestroyableProp"):
        exists = database.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
            (table,),
        ).fetchone()
        if exists:
            result.update(
                str(row[0]).casefold()
                for row in database.execute(
                    f"SELECT DISTINCT LootListId FROM \"{table}\" "
                    "WHERE COALESCE(LootListId,'')<>''"
                )
            )
    for path in maps_dir.glob("*.db4"):
        try:
            connection = sqlite3.connect(f"file:{path.resolve()}?mode=ro", uri=True)
            for table in ("_Instance_StateObject", "_Instance_DestroyableProp"):
                if connection.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
                    (table,),
                ).fetchone():
                    result.update(
                        str(row[0]).casefold()
                        for row in connection.execute(
                            f"SELECT DISTINCT LootListId FROM \"{table}\" "
                            "WHERE COALESCE(LootListId,'')<>''"
                        )
                    )
            connection.close()
        except sqlite3.Error:
            continue
    return result


def rebuild(source_dir: Path, database_path: Path, output_dir: Path) -> dict:
    database = sqlite3.connect(f"file:{database_path.resolve()}?mode=ro", uri=True)
    items = template_rows(database)
    active_items = {
        key: value for key, value in items.items()
        if not value["obsolete"]
    }

    # Props: carry over authored R261 lists, but only retain aliases actually
    # referenced by the R225 templates/maps. Keep unknown references visible.
    prop = read_json(source_dir / "prop_loot.json")
    refs = referenced_prop_lists(database, database_path.parent.parent / "maps")
    prop_lists = prop.get("loot_lists", {})
    prop_aliases = {
        alias: target for alias, target in prop.get("aliases", {}).items()
        if str(alias).casefold() in refs
    }
    known_prop_ids = {str(k).casefold() for k in prop_lists} | {
        str(k).casefold() for k in prop_aliases
    }
    prop["aliases"] = prop_aliases
    prop["target_release"] = "release225_13"
    prop["source_release"] = "release261 data catalog"
    prop["unmodeled_loot_lists"] = sorted(refs - known_prop_ids)
    write_json(output_dir / "prop_loot.json", prop)

    # Events: only expose lists referenced by this database and only rewards
    # whose item templates exist in the R225 item table.
    event_lists = {
        str(row[0]) for row in database.execute(
            "SELECT DISTINCT Loot FROM _Template_Events "
            "WHERE COALESCE(Loot,'')<>''"
        )
    }
    event = read_json(source_dir / "event_loot.json")
    source_event_lists = event.get("loot_lists", {})
    rebuilt_event_lists = {}
    for list_id in sorted(event_lists & set(source_event_lists)):
        rebuilt_event_lists[list_id] = [
            entry for raw in source_event_lists[list_id]
            if (entry := filter_entry(dict(raw), items)) is not None
        ]
    event["loot_lists"] = rebuilt_event_lists
    event["target_release"] = "release225_13"
    event["source_release"] = "release261 data catalog"
    event["unmodeled_loot_lists"] = sorted(
        event_lists - set(rebuilt_event_lists)
    )
    write_json(output_dir / "event_loot.json", event)

    # Inventory chests: template IDs, loot references and direct chest items
    # come from the target static database. R261-derived yields are retained
    # only when every item is still a valid R225 template.
    source_chests = {
        str(row.get("container")): dict(row)
        for row in read_json(source_dir / "chest_contents.json").get("containers", ())
        if row.get("container")
    }
    target: dict[str, dict] = {}
    for row in database.execute(
        "SELECT Id, Obsolete, Items FROM _Template_Chest"
    ):
        chest_id, obsolete, raw_items = str(row[0]), bool(row[1]), str(row[2] or "")
        children = [value for value in raw_items.split(";") if value]
        yields = []
        for child in children:
            child_id = item_id(child)
            if child_id not in items:
                continue
            definition = items[child_id]
            yields.append({
                "item": child_id, "amount": None, "mode": "one_of",
                "item_name": definition["name"],
                "item_category": definition["category"],
                "known_template": True,
            })
        record = source_chests.get(chest_id, {})
        record.update({
            "container": chest_id, "name": chest_id,
            "source": "_Template_Chest.Items", "category": "WorldChest",
            "obsolete": obsolete, "required_level": None,
            "loot_list": None, "yields": yields,
        })
        record["resolved"] = bool(yields)
        target[chest_id] = record

    for item, definition in active_items.items():
        if definition["category"] not in CONTAINER_CATEGORIES:
            continue
        record = source_chests.get(item, {})
        record.update({
            "container": item,
            "name": record.get("name") if record.get("name") not in (None, item)
            else definition["name"] or item,
            "source": "_Template_Item.Loot",
            "category": definition["category"],
            "obsolete": False,
            "required_level": int(definition["required_level"] or 1),
            "loot_list": definition["loot"],
        })
        for group in ("yields", "transitive_yields"):
            kept = []
            for raw_entry in record.get(group, ()):
                entry = filter_entry(dict(raw_entry), items)
                if entry is not None:
                    kept.append(entry)
            record[group] = kept
        if isinstance(record.get("ui"), dict):
            ui = dict(record["ui"])
            ui["entries"] = [
                entry for raw_entry in ui.get("entries", ())
                if (entry := filter_entry(dict(raw_entry), items)) is not None
            ]
            record["ui"] = ui
        record.setdefault("yields", [])
        record.setdefault("transitive_yields", [])
        record.setdefault("blocked_by_loot_lists", [])
        record["resolved"] = bool(
            record["yields"]
            or any(entry.get("candidates") for entry in (record.get("ui") or {}).get("entries", ()))
        )
        target[item] = record

    all_loot_refs = {
        definition["loot"] for definition in active_items.values()
        if definition["category"] in CONTAINER_CATEGORIES and definition["loot"]
    }
    unresolved = sorted(all_loot_refs)
    by_source: dict[str, dict[str, int]] = {}
    for record in target.values():
        source = str(record.get("source") or "none")
        stats = by_source.setdefault(source, {"containers": 0, "resolved": 0, "edges": 0})
        stats["containers"] += 1
        stats["resolved"] += int(bool(record.get("resolved")))
        stats["edges"] += len(record.get("yields", ()))
    containers = list(target.values())
    chest_doc = {
        "target_release": "release225_13",
        "source_release": "release261 data catalog",
        "containers": containers,
        "summary": {
            "total_containers": len(containers),
            "resolved_containers": sum(bool(record.get("resolved")) for record in containers),
            "total_edges": sum(len(record.get("yields", ())) for record in containers),
            "transitive_edges": sum(len(record.get("transitive_yields", ())) for record in containers),
            "containers_with_nesting": sum(bool(record.get("transitive_yields")) for record in containers),
            "distinct_server_side_loot_lists": len(all_loot_refs),
            "by_source": by_source,
        },
        "unresolved_loot_lists": unresolved,
    }
    write_json(output_dir / "chest_contents.json", chest_doc)

    description_source = read_json(source_dir / "chest_contents_descriptions.json")
    descriptions = []
    for raw in description_source.get("containers", ()):
        container = str(raw.get("container") or "")
        if container not in active_items:
            continue
        record = dict(raw)
        record["category"] = active_items[container]["category"]
        record["required_level"] = int(active_items[container]["required_level"] or 1)
        if isinstance(record.get("ui"), dict):
            ui = dict(record["ui"])
            ui["entries"] = [
                entry for raw_entry in ui.get("entries", ())
                if (entry := filter_entry(dict(raw_entry), items)) is not None
            ]
            record["ui"] = ui
        descriptions.append(record)
    write_json(output_dir / "chest_contents_descriptions.json", {
        "target_release": "release225_13",
        "source_release": "release261 data catalog",
        "containers": descriptions,
        "unmapped_description_candidates": sum(
            1 for record in descriptions
            for entry in (record.get("ui") or {}).get("entries", ())
            if entry.get("match") == "none"
        ),
    })
    database.close()
    return {
        "prop_lists": len(prop_lists), "prop_aliases": len(prop_aliases),
        "unmodeled_prop_lists": len(prop["unmodeled_loot_lists"]),
        "event_lists": len(rebuilt_event_lists),
        "unmodeled_event_lists": len(event["unmodeled_loot_lists"]),
        "chest_containers": len(containers),
        "descriptions": len(descriptions),
    }


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--source-dir", type=Path, required=True)
    parser.add_argument("--database", type=Path, default=ROOT / "data/db/static.db4")
    parser.add_argument("--output-dir", type=Path, default=ROOT / "data/catalogs")
    args = parser.parse_args()
    result = rebuild(args.source_dir, args.database, args.output_dir)
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    main()
