"""Server-only, per-instance choices for Dragan event encounters."""

from __future__ import annotations

import hashlib


_CADOC_PARENT_NODES = frozenset({
    "e_dra_03_dun_gloomypastures_01",
    "e_dra_03_dun_ironforestnight_01",
    "e_dra_03_dun_jail_01",
    "e_dra_03_dun_storage_01",
})
_CADOC_SECRET_TARGET_PREFIXES = {
    "grave": "e_dra_03_dun_grave_",
    "wildforest": "e_dra_03_dun_wildforestnight_",
    "mystra": "e_dra_03_dun_mystranight_",
}


def dragan_secret_portal_target_flag(
    map_id: str, instance_key: object,
) -> str | None:
    """Choose one shared secret-dungeon destination for this map instance."""

    normalized_map = str(map_id or "").strip().casefold()
    if normalized_map not in _CADOC_PARENT_NODES:
        return None
    digest = hashlib.sha256(
        f"dragan-secret-portal:{normalized_map}:{instance_key!r}".encode("utf-8")
    ).digest()
    targets = tuple(_CADOC_SECRET_TARGET_PREFIXES)
    target = targets[int.from_bytes(digest[:8], "big") % len(targets)]
    return f"dragan_secret_portal_target_{target}"


def filter_dragan_secret_portal_exits(map_id, exits, active_event_flags):
    """Keep only the selected secret-portal destination among overlapping exits."""

    if str(map_id or "").strip().casefold() not in _CADOC_PARENT_NODES:
        return tuple(exits)
    target = next(
        (
            str(flag).casefold().removeprefix("dragan_secret_portal_target_")
            for flag in active_event_flags
            if str(flag).casefold().startswith("dragan_secret_portal_target_")
        ),
        None,
    )
    prefix = _CADOC_SECRET_TARGET_PREFIXES.get(target)
    if prefix is None:
        return tuple(exits)
    secret_prefixes = tuple(_CADOC_SECRET_TARGET_PREFIXES.values())
    return tuple(
        definition for definition in exits
        if (
            not str(definition.destination_map_id or "").casefold().startswith(
                secret_prefixes
            )
            or str(definition.destination_map_id or "").casefold().startswith(
                prefix
            )
        )
    )
