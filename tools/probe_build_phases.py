"""Print the real `build` sub-phase split for one map, without a client.

``[Init]`` splits a map entry into world/build/send, and on the hub ``build``
alone was 1335 ms of 2564 ms. ``_build_initialization_commands`` now records
one timing per catalog load and decoration step; this tool prints that split
against a real server, character and session so the numbers can be read
without waiting for a slow login::

    python tools/probe_build_phases.py a0200_kingscity

The character comes from the shared test fixtures, so this is a diagnostic for
attribution, not a benchmark of a production account.
"""

from __future__ import annotations

import runpy
import sys
import unittest

runpy.run_path("run.py")["load_package"]()


def measure(map_id: str, rounds: int = 3) -> list[dict]:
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
    try:
        server = character_server(case, (character_profile(52, "PhaseProbe"),))
        session = _session(50995, 52, "PhaseProbe")
        session.gameplay_character = server.character_selection.active_character
        state = server._resolve_initialization_character(session)
        server._resolve_initialization_inventory(state)
        server._encode_initialization_new_player(state)
        server._resolve_initialization_talents(state)
        server._resolve_initialization_persistent_effects(session, state)
        server._resolve_initialization_vitals(state)
        server._apply_initialization_state(session, state)
        # Point the entry at the map under test; the fixtures build a
        # Kingshill hub by default.
        session.gameplay_map = map_id
        world = PlayerInitializationWorld(
            (), ExitInfo(()), None, None, (), None, frozenset(),
        )
        collected = []
        for _ in range(rounds):
            phases: dict = {}
            server._build_initialization_commands(
                session, state, world, phases=phases,
            )
            collected.append(dict(phases))
        return collected
    finally:
        case.doCleanups()


def _print_split(title: str, split: dict) -> None:
    print(f"  -- {title} --")
    for label, cost in split.items():
        cpu = getattr(cost, "cpu", None)
        extra = f"  cpu={cpu * 1000.0:7.1f} ms" if cpu is not None else ""
        print(f"  {label:16s} {cost * 1000.0:9.1f} ms{extra}")
    print(f"  {'total':16s} {sum(split.values()) * 1000.0:9.1f} ms")


if __name__ == "__main__":
    for name in sys.argv[1:] or ["a0200_kingscity"]:
        print(f"\n== {name} ==")
        rounds = measure(name)
        _print_split("cold (first call in this process)", rounds[0])
        if len(rounds) > 1:
            _print_split("warm (repeat)", rounds[-1])
