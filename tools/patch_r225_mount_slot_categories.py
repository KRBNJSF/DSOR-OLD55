"""Allow R225 BottomBar quick slots to accept mount icons.

The retail 225 client BXML leaves MountSlot.SlotCategories empty even though
QuickSlotsInfo maps ActionSlot 0x0a to this widget. The native client can route
the same mount icon through one of the ordinary quick-slot widgets during a
refresh; its built-in category mask then rejects Mount;Crafting before the
shortcut can be restored. This patch enables that icon category on the seven
numbered quick-slot buttons as well as on MountSlot. The server still validates
and persists mounts only at ActionSlot 0x0a.
"""

from __future__ import annotations

import argparse
import os
from pathlib import Path
import shutil
import struct
import sys
import tempfile


REPOSITORY_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPOSITORY_ROOT))
from setup_client_assets import _decode_bxml_document  # noqa: E402


DEFAULT_ASSET = Path(
    r"C:\Users\tolga\AppData\Local\Temp\DSOClient\dlcache"
    r"\export_win32\ui\bottombar.bxml"
)
ALLOWED_CATEGORIES = "Mount;Crafting"
QUICKSLOT_CATEGORIES = (
    "ConsumableSlot;Consumable;Switchable;Pet;Skill;TravelItem;TravelMapItem;"
    "Mount;Crafting"
)
QUICKSLOT_IDS = {f"QuickSlot{index}" for index in range(1, 8)}


def patch_mount_slot_categories(path: Path) -> tuple[bool, Path | None]:
    raw = path.read_bytes()
    root = _decode_bxml_document(raw)
    mount_slot = next(
        (
            element
            for element in root.iter()
            if element.tag == "SlotButton" and element.get("id") == "MountSlot"
        ),
        None,
    )
    if mount_slot is None:
        raise ValueError("BXML does not contain SlotButton id='MountSlot'")
    target_categories = {"MountSlot": ALLOWED_CATEGORIES}
    target_categories.update({key: QUICKSLOT_CATEGORIES for key in QUICKSLOT_IDS})
    targets = {
        str(element.get("id")): element
        for element in root.iter()
        if element.tag == "SlotButton"
        and str(element.get("id")) in target_categories
    }
    missing = set(target_categories) - targets.keys()
    if missing:
        raise ValueError(f"BXML is missing quick-slot widgets: {sorted(missing)}")
    updates: dict[str, str] = {}
    for widget_id, expected in target_categories.items():
        current = targets[widget_id].get("SlotCategories")
        if current == expected:
            continue
        if current != "":
            raise ValueError(
                f"{widget_id} has unexpected SlotCategories={current!r}; refusing patch"
            )
        updates[widget_id] = expected
    if not updates:
        return False, None

    attribute_count, node_count, string_count = struct.unpack_from("<III", raw, 4)
    strings_offset = 16 + attribute_count * 8 + node_count * 24
    strings: list[str] = []
    cursor = strings_offset
    for _ in range(string_count):
        end = raw.find(b"\0", cursor)
        if end < 0:
            raise ValueError("BXML contains an unterminated string")
        strings.append(raw[cursor:end].decode("utf-8"))
        cursor = end + 1
    if cursor != len(raw):
        raise ValueError("BXML has unexpected trailing bytes")
    if any(value in strings for value in updates.values()):
        raise ValueError("a target category string exists but is not attached to its widget")

    node_indexes = {
        str(element.get("id")): index
        for index, element in enumerate(root.iter())
        if element.tag == "SlotButton"
        and str(element.get("id")) in updates
    }
    category_attributes: dict[str, int] = {}
    for widget_id, node_index in node_indexes.items():
        node_offset = 16 + attribute_count * 8 + node_index * 24
        _, _, _, _, first_attribute, count_for_node = struct.unpack_from(
            "<6I", raw, node_offset
        )
        if first_attribute == 0xFFFFFFFF:
            raise ValueError(f"{widget_id} has no BXML attribute range")
        for index in range(first_attribute, first_attribute + count_for_node):
            key_index, value_index = struct.unpack_from("<II", raw, 16 + index * 8)
            if strings[key_index] == "SlotCategories":
                if strings[value_index] != "":
                    raise ValueError(
                        f"{widget_id} SlotCategories is not empty in raw BXML"
                    )
                category_attributes[widget_id] = index
                break
        if widget_id not in category_attributes:
            raise ValueError(f"{widget_id} SlotCategories is missing")

    backup = path.with_name(path.name + ".pre-mount-category-whitelist.bak")
    # Keep the first pristine copy. The launcher may need to reapply this
    # patch after the official client refreshes its cached BXML.
    if not backup.exists():
        shutil.copy2(path, backup)

    patched = bytearray(raw)
    new_string_indexes = {}
    for value in dict.fromkeys(updates.values()):
        new_string_indexes[value] = string_count + len(new_string_indexes)
        patched.extend(value.encode("utf-8") + b"\0")
    struct.pack_into("<I", patched, 12, string_count + len(new_string_indexes))
    for widget_id, category_attribute in category_attributes.items():
        struct.pack_into(
            "<I", patched, 16 + category_attribute * 8 + 4,
            new_string_indexes[updates[widget_id]],
        )

    descriptor, temporary_name = tempfile.mkstemp(
        prefix=path.name + ".", suffix=".tmp", dir=path.parent
    )
    os.close(descriptor)
    temporary = Path(temporary_name)
    try:
        temporary.write_bytes(patched)
        verified = _decode_bxml_document(temporary.read_bytes())
        verified_targets = {
            str(element.get("id")): element
            for element in verified.iter()
            if element.tag == "SlotButton"
            and str(element.get("id")) in target_categories
        }
        if any(
            verified_targets[widget_id].get("SlotCategories") != expected
            for widget_id, expected in target_categories.items()
        ):
            raise ValueError("patched BXML did not retain all quick-slot categories")
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)
    return True, backup


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("asset", nargs="?", type=Path, default=DEFAULT_ASSET)
    args = parser.parse_args()
    changed, backup = patch_mount_slot_categories(args.asset)
    if changed:
        print(f"Patched R225 mount icon categories in {args.asset}")
        print(f"Original asset saved to {backup}")
    else:
        print(f"R225 mount icon categories already patched in {args.asset}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
