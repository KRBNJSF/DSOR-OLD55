"""Split the ``[Init] state`` phase of a map entry into its nine calls.

The 2026-12-04 08:17 log reported ``a0200_kingscity`` as 1592 ms with
``state=596ms`` -- the largest single phase, and the only one with no internal
breakdown. ``state`` is everything between the saved character and the world
load, so a slow entry can currently be blamed on it but not attributed inside
it::

    python tools/probe_entry_state_phases.py a0200_kingscity

The character comes from the shared test fixtures, so this is a diagnostic for
attribution, not a benchmark of a production account.
"""

from __future__ import annotations

import runpy
import sys
import time
import unittest

runpy.run_path("run.py")["load_package"]()


def _state_calls(server, session, state, inventory_phases=None):
    """The nine calls ``_resolve_initialization_state`` makes, in order."""

    return (
        ("dungeon", lambda: server._select_dungeon_instance(
            session, state.map_access)),
        ("inventory", lambda: server._resolve_initialization_inventory(
            state, session, inventory_phases)),
        ("new_player.1", lambda: server._encode_initialization_new_player(
            state, session=session)),
        ("talents", lambda: server._resolve_initialization_talents(state)),
        ("effects", lambda: server._resolve_initialization_persistent_effects(
            session, state)),
        ("vitals", lambda: server._resolve_initialization_vitals(state)),
        ("new_player.2", lambda: server._encode_initialization_new_player(
            state, session=session)),
        ("apply", lambda: server._apply_initialization_state(session, state)),
        ("respawn", lambda: server._initialize_respawn_state(
            session, state.persisted_state, map_id=state.gameplay_map)),
    )


def measure(map_id: str, rounds: int = 2) -> list[list[tuple[str, float]]]:
    from dso_server.tests.fixtures.characters import (
        character_profile,
        character_server,
    )
    from dso_server.tests.test_pvp_matchmaking import _session

    case = unittest.TestCase()
    collected: list[list[tuple[str, float]]] = []
    try:
        server = character_server(case, (character_profile(52, "StateProbe"),))
        for _ in range(rounds):
            session = _session(50994, 52, "StateProbe")
            session.gameplay_character = (
                server.character_selection.active_character
            )
            state = server._resolve_initialization_character(session)
            session.gameplay_map = map_id
            timings: list[tuple[str, float]] = []
            inventory_phases: dict[str, float] = {}
            for label, call in _state_calls(
                server, session, state, inventory_phases
            ):
                started = time.perf_counter()
                call()
                timings.append((label, time.perf_counter() - started))
            for label, seconds in inventory_phases.items():
                timings.append((f"  inventory.{label}", seconds))
            collected.append(timings)
        return collected
    finally:
        case.doCleanups()


def _print(title: str, timings: list[tuple[str, float]]) -> None:
    print(f"  -- {title} --")
    for label, seconds in timings:
        print(f"  {label:14s} {seconds * 1000.0:9.1f} ms")
    print(f"  {'total':14s} {sum(s for _, s in timings) * 1000.0:9.1f} ms")


if __name__ == "__main__":
    for name in sys.argv[1:] or ["a0200_kingscity"]:
        print(f"\n== {name} ==")
        rounds = measure(name)
        _print("cold (first call in this process)", rounds[0])
        if len(rounds) > 1:
            _print("warm (repeat)", rounds[-1])
