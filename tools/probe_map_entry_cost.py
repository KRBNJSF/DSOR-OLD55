"""Time the cold static-database loaders that a map entry runs.

Each multiprocess map worker is a fresh process, so the first entry to a map
pays the full cold-cache cost of every loader in
``PlayerInitializationWorldService._load_initialization_world``. Run this to
attribute that cost per map instead of guessing which phase is slow::

    python tools/probe_map_entry_cost.py h0006_valley_dun pw000_hub
"""

from __future__ import annotations

import runpy
import sys
import time

runpy.run_path("run.py")["load_package"]()

from dso_server.paths import DEFAULT_STATIC_DB_PATH
from dso_server.gameplay.local_map_state import (
    load_local_item_spawn_points,
    load_local_map_exits,
    load_local_map_initialization,
)
from dso_server.gameplay.local_monster_state import load_local_monster_encounter
from dso_server.protocol.world_loot_protocol import build_map_item_spawnpoint_drops


def timed(label, call):
    started = time.perf_counter()
    try:
        result = call()
    except Exception as exc:
        print(f"  {label:38s} FAILED  {type(exc).__name__}: {exc}")
        return None
    elapsed = time.perf_counter() - started
    size = ""
    if isinstance(result, tuple) and result and isinstance(result[0], (tuple, list)):
        size = f"  ({len(result[0])} commands)"
    elif isinstance(result, (tuple, list)):
        size = f"  ({len(result)} rows)"
    print(f"  {label:38s} {elapsed * 1000.0:8.1f} ms{size}")
    return result


def probe(map_id: str) -> None:
    print(f"\n== {map_id} ==")
    static = str(DEFAULT_STATIC_DB_PATH)
    flags = frozenset()

    spawn_points = timed(
        "load_local_item_spawn_points",
        lambda: load_local_item_spawn_points(static, map_id, active_event_flags=flags),
    )
    if spawn_points is not None:
        timed(
            "build_map_item_spawnpoint_drops",
            lambda: build_map_item_spawnpoint_drops(static, spawn_points),
        )
    timed(
        "load_local_map_initialization",
        lambda: load_local_map_initialization(
            static,
            map_id,
            active_event_flags=flags,
            include_inactive_event_sets=True,
            selected_map_difficulty=0,
            selected_map_access_id=0,
        ),
    )
    timed(
        "load_local_map_exits(inactive sets)",
        lambda: load_local_map_exits(
            static, map_id, include_inactive_event_sets=True,
        ),
    )
    timed(
        "load_local_map_exits(active flags)",
        lambda: load_local_map_exits(static, map_id, active_event_flags=flags),
    )
    timed(
        "load_local_monster_encounter",
        lambda: load_local_monster_encounter(
            static,
            map_id,
            monster_level=1,
            scaling_difficulty=0,
            player_position=(0.0, 0.0, 0.0),
            active_event_flags=flags,
            boss_player_count=1,
        ),
    )
    # Second pass: the difference is the per-call cost once the caches are warm.
    print("  -- warm repeat --")
    timed(
        "load_local_map_initialization (warm)",
        lambda: load_local_map_initialization(
            static,
            map_id,
            active_event_flags=flags,
            include_inactive_event_sets=True,
            selected_map_difficulty=0,
            selected_map_access_id=0,
        ),
    )
    timed(
        "load_local_monster_encounter (warm)",
        lambda: load_local_monster_encounter(
            static,
            map_id,
            monster_level=1,
            scaling_difficulty=0,
            player_position=(0.0, 0.0, 0.0),
            active_event_flags=flags,
            boss_player_count=1,
        ),
    )
    probe_build_catalogs(map_id, static)


def probe_build_catalogs(map_id: str, static: str) -> None:
    """Time the catalog half of ``_build_initialization_commands``.

    ``[Init]`` splits a map entry into world/build/send, and on the hub the
    ``build`` phase alone is 1335 ms of 2564 ms while a dungeon spends 105 ms
    there. Everything below is a static-database read that the build phase
    performs on every entry; timing them per map shows which one the hub
    actually pays for.
    """

    from dso_server.gameplay.skin_unlocks import load_skin_unlock_customizations
    from dso_server.protocol.reward_protocol import (
        daily_login_offers,
        storage_extension_offers,
    )
    from dso_server.protocol.skill_book_protocol import skill_book_snapshot
    from dso_server.gameplay.stickerbook_state import (
        release225_mount_quickbar_resources,
        release225_quickbar_sticker_allowed,
    )
    from dso_server.services.quests import load_local_npc_definitions

    class_id, level = 0, 50
    print("  -- build-phase catalogs --")
    timed(
        "load_local_npc_definitions",
        lambda: load_local_npc_definitions(
            static, map_id, include_inactive_event_sets=True,
        ),
    )
    timed(
        "load_skin_unlock_customizations",
        lambda: load_skin_unlock_customizations(static, class_name="dragonknight"),
    )
    timed(
        "daily_login_offers",
        lambda: daily_login_offers(
            static, "dragonknight", storage_upgrade=0, bank_storage_upgrade=0,
        ),
    )
    timed(
        "storage_extension_offers",
        lambda: storage_extension_offers(static, 0, 0),
    )
    timed(
        "skill_book_snapshot",
        lambda: skill_book_snapshot(static, class_id, level),
    )
    stickers = tuple(range(1, 41))
    timed(
        "release225_mount_quickbar_resources",
        lambda: release225_mount_quickbar_resources(static, stickers),
    )
    timed(
        "release225_quickbar_sticker_allowed x40",
        lambda: tuple(
            resource_id for resource_id in stickers
            if release225_quickbar_sticker_allowed(static, resource_id)
        ),
    )
    probe_build_assembly(map_id, static)


def probe_build_assembly(map_id: str, static: str) -> None:
    """Time ``build_local_player_init_commands`` itself for one map.

    The catalogs above are all single-digit milliseconds, so if the build
    phase is expensive the cost has to be in the assembly: per-slot quickbar
    validation against the static database, plus the fixed 117-command
    topology. Time it cold and again warm to separate one-off database reads
    from per-entry work.
    """

    from types import SimpleNamespace

    from dso_server.gameplay.local_map_state import load_local_map_initialization
    from dso_server.protocol.player_init_protocol import (
        ExitInfo,
        InventoryInfo,
        build_local_player_init_commands,
    )

    def player():
        # Minimal NewPlayerWire-shaped object; the builder only reads these.
        return SimpleNamespace(
            actor_id=1, appearance=(1, 0, 0, 0, 0, 0, 0), field_fc=0,
            fields_110=(0,) * 8, player_state_scalars=(0,) * 18,
            fields_170=(0,) * 7, field_190=0, fields_198=(), field_1a8=0,
        )

    loaded = load_local_map_initialization(
        static,
        map_id,
        active_event_flags=frozenset(),
        include_inactive_event_sets=True,
        selected_map_difficulty=0,
        selected_map_access_id=0,
    )
    map_commands = loaded[0]
    print("  -- build assembly --")
    for label in ("cold", "warm"):
        timed(
            f"build_local_player_init_commands ({label})",
            lambda: build_local_player_init_commands(
                player(), InventoryInfo(), map_commands,
                exit_info=ExitInfo(()), actor_id=1,
                static_database_path=static,
            ),
        )


if __name__ == "__main__":
    maps = sys.argv[1:] or ["pw000_hub"]
    print(f"static db: {DEFAULT_STATIC_DB_PATH}")
    for name in maps:
        probe(name)
