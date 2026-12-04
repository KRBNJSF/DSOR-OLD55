"""Measure whether a background prewarm starves a live map entry.

``[Init]`` reports ``build`` at 1335 ms on the hub, but the phase does at most
32 ms of work (see ``tools/probe_build_phases.py``). The remaining wall time
has to be waiting, and the one thread that is reliably busy during an entry is
``dso-prewarm-<map>``: ``_prewarm_map_encounter`` builds the destination
encounter on a daemon thread while the receive thread builds the 0x85 batch.

This starts that same build on a background thread and measures the entry's
phases underneath it, so the slowdown is either reproduced or ruled out::

    python tools/probe_prewarm_contention.py

Result on a warm static database: entry 31.3 ms alone, 23.5 ms while a
``h0006_valley_dun`` encounter built on another thread. The prewarm did not
reproduce a 1335 ms ``build``, so plain GIL contention at that scale is not
the explanation and the next slow entry has to say where it waited.
"""

from __future__ import annotations

import runpy
import sys
import threading
import time
import unittest

runpy.run_path("run.py")["load_package"]()


def _build_entry_phases(map_id: str) -> dict:
    from dso_server.protocol.player_init_protocol import ExitInfo
    from dso_server.services.player_init_world import (
        PlayerInitializationWorld,
    )
    from dso_server.tests.fixtures.characters import (
        character_profile,
        character_server,
    )
    from dso_server.tests.test_pvp_matchmaking import _session

    case = unittest.TestCase()
    server = character_server(case, (character_profile(52, "Contend"),))
    session = _session(50996, 52, "Contend")
    session.gameplay_character = server.character_selection.active_character
    state = server._resolve_initialization_character(session)
    server._resolve_initialization_inventory(state)
    server._encode_initialization_new_player(state)
    server._resolve_initialization_talents(state)
    server._resolve_initialization_persistent_effects(session, state)
    server._resolve_initialization_vitals(state)
    server._apply_initialization_state(session, state)
    session.gameplay_map = map_id
    world = PlayerInitializationWorld(
        (), ExitInfo(()), None, None, (), None, frozenset(),
    )
    phases: dict = {}
    try:
        server._build_initialization_commands(session, state, world, phases=phases)
        return dict(phases)
    finally:
        case.doCleanups()


def _background_prewarm(map_id: str) -> threading.Thread:
    """The same call ``_prewarm_map_encounter`` makes, on a daemon thread."""

    from dso_server.gameplay.local_monster_state import (
        load_local_monster_encounter,
    )
    from dso_server.paths import DEFAULT_STATIC_DB_PATH

    static = str(DEFAULT_STATIC_DB_PATH)

    def warm() -> None:
        load_local_monster_encounter(
            static,
            map_id,
            monster_level=50,
            scaling_difficulty=0,
            player_position=(0.0, 0.0, 0.0),
            active_event_flags=frozenset(),
            boss_player_count=1,
        )

    thread = threading.Thread(target=warm, name=f"dso-prewarm-{map_id}")
    thread.start()
    return thread


def _report(title: str, phases: dict) -> None:
    total = sum(phases.values())
    starved = sum(
        max(0.0, cost - getattr(cost, "cpu", cost)) for cost in phases.values()
    )
    print(f"  {title}")
    for label, cost in phases.items():
        cpu = getattr(cost, "cpu", None)
        cpu_text = f"cpu={cpu * 1000.0:7.1f} ms" if cpu is not None else ""
        print(f"    {label:14s} {cost * 1000.0:8.1f} ms  {cpu_text}")
    print(f"    {'total':14s} {total * 1000.0:8.1f} ms  "
          f"waiting={starved * 1000.0:.1f} ms")


if __name__ == "__main__":
    entry_map = sys.argv[1] if len(sys.argv) > 1 else "a0200_kingscity"
    prewarm_map = sys.argv[2] if len(sys.argv) > 2 else "h0006_valley_dun"

    print(f"\n== {entry_map}: entry alone (warm caches) ==")
    _report("no background work", _build_entry_phases(entry_map))

    print(f"\n== {entry_map}: entry under a background prewarm of {prewarm_map} ==")
    worker = _background_prewarm(prewarm_map)
    _report("prewarm running", _build_entry_phases(entry_map))
    started = time.perf_counter()
    worker.join()
    print(f"  (prewarm thread ran {1000 * (time.perf_counter() - started):.0f} ms "
          "after the entry finished)")
