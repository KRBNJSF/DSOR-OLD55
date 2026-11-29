"""Resolve network command IDs for the release225_13 client only.

The server is pinned to the recovered R225 command table. Supporting another
client build here would allow incompatible command layouts to reach protocol
code that is implemented for release225_13.
"""

from __future__ import annotations

import json
from functools import lru_cache
from pathlib import Path

__all__ = [
    "command_id",
    "active_table_path",
    "unresolved",
    "is_release225",
    "UNAVAILABLE_COMMAND_ID",
]

DEFAULT_TABLE = (
    Path(__file__).resolve().parents[1] / "docs" / "command_ids_rel225_13.json"
)

# A command not registered by R225 must never inherit a later build's ID. Three
# later-only command IDs overlap real R225 commands, so forwarding them would
# decode an unrelated payload instead of failing cleanly.
UNAVAILABLE_COMMAND_ID = 0xFFFF

_unresolved: dict[str, int] = {}


def active_table_path() -> Path:
    """Return the sole supported command table, release225_13."""

    return DEFAULT_TABLE


@lru_cache(maxsize=1)
def _table() -> dict[str, int]:
    raw = json.loads(DEFAULT_TABLE.read_text(encoding="utf-8"))
    table = {}
    for name, info in raw.items():
        value = info["id"] if isinstance(info, dict) else info
        table[str(name)] = int(value)
    return table


def _by_short_name() -> dict[str, int]:
    collected: dict[str, list[int]] = {}
    for name, value in _table().items():
        collected.setdefault(name.split("::")[-1], []).append(value)
    return {
        short: values[0]
        for short, values in collected.items()
        if len(set(values)) == 1
    }


@lru_cache(maxsize=1)
def _names_by_id() -> dict[int, tuple[str, ...]]:
    names: dict[int, list[str]] = {}
    for name, value in _table().items():
        names.setdefault(value, []).append(name)
    return {value: tuple(sorted(items)) for value, items in names.items()}


def command_id(class_name: str, default: int) -> int:
    """Return the R225 opcode for ``class_name`` or an unavailable sentinel."""

    table = _table()
    resolved = table.get(class_name)
    if resolved is None:
        resolved = _by_short_name().get(class_name.split("::")[-1])
    if resolved is None:
        _unresolved[class_name] = default
        return UNAVAILABLE_COMMAND_ID
    return resolved


def command_names(value: int) -> tuple[str, ...]:
    """Return R225 command class names for an opcode, if registered."""

    return _names_by_id().get(int(value), ())


def unresolved() -> dict[str, int]:
    """Commands referenced by server code but absent from the R225 table."""

    return dict(_unresolved)


def is_release225() -> bool:
    """The server has one supported client profile: release225_13."""

    return True
