"""Count the wire cost of one `item-set-kill` dispatch, and whether it grows.

The stress test logs ``[RakNet] split oversized reliable 'item-set-kill'
... 6899 bytes ... sent as 6 datagrams`` once per kill. Ordered delivery means
every later reliable frame waits behind that split. This tool drives the real
send path against an equipped set and prints, per kill, how many commands and
entries go out and how many bytes they cost -- so growth across kills can be
told apart from a single fat batch::

    python tools/probe_item_set_kill_payload.py

A flat row means one kill is inherently large; a rising row means the
character accumulates effect instances that each kill re-announces.
"""

from __future__ import annotations

import runpy

runpy.run_path("run.py")["load_package"]()

import sys  # noqa: E402
import unittest  # noqa: E402
from types import SimpleNamespace  # noqa: E402
from unittest.mock import Mock  # noqa: E402

from dso_server.gameplay.local_combat_state import LocalCombatState  # noqa: E402
from dso_server.gameplay.local_monster_state import (  # noqa: E402
    load_local_player_only_encounter,
)
from dso_server.paths import DEFAULT_STATIC_DB_PATH  # noqa: E402
from dso_server.protocol.gameplay_protocol import (  # noqa: E402
    decode_status_effect_command_batch,
)
from dso_server.protocol.inventory_codec import InventoryInfo  # noqa: E402
from dso_server.protocol.item_set_protocol import ItemSetDatabase  # noqa: E402
from dso_server.services import item_set_events  # noqa: E402
from dso_server.tests.test_pvp_matchmaking import _session  # noqa: E402

SET_ID = "set_warrior_pw_mortis"


def build_session():
    session = _session(53111, 771, "KillProbe")
    session.gameplay_combat_state = LocalCombatState(
        load_local_player_only_encounter(DEFAULT_STATIC_DB_PATH, "a0200_kingscity"),
        player_actor_id=session.gameplay_remote_actor_id, player_health=100000,
    )
    session.gameplay_inventory = InventoryInfo(
        health_points=100000, secondary_resource=1000,
    )
    session.gameplay_chase_server_tick = 500
    session.gameplay_presence_callback = None
    session.gameplay_last_move = None
    session.gameplay_spawn_position = (0.0, 0.0, 0.0)
    session.gameplay_deadline_timer = (
        lambda delay, callback, args=(), kwargs=None: SimpleNamespace(
            start=Mock(), cancel=Mock(), daemon=False, delay=delay,
            callback=callback, args=args, kwargs=kwargs or {},
        )
    )
    session.gameplay_projectile_timers = {}
    session.gameplay_runtime_status_effects = {}
    session.gameplay_persistent_status_effects = {}
    session.gameplay_timed_status_effect_expiries = {}
    sent = []

    def _record(payload, track=True, label="reliable", **kwargs):
        body, bit_length = payload
        try:
            commands = decode_status_effect_command_batch(body, bit_length)
        except ValueError:
            # Non-status traffic shares this callback; keep only its bytes.
            sent.append((label, len(body), None))
            return body
        sent.append((label, len(body), commands))
        return body

    session.send_reliable_ordered = _record
    return session, sent


def equip(session, set_id=SET_ID):
    sets = ItemSetDatabase(DEFAULT_STATIC_DB_PATH)
    definition = next(
        (value for value in sets.definitions if value.set_id == set_id), None,
    )
    if definition is None:
        raise SystemExit(f"unknown set {set_id!r}")
    parts = tuple(part.split("|")[0] for part in definition.parts)
    session.gameplay_item_set_evaluation = sets.evaluate(
        parts, class_name="warrior",
    )
    return session.gameplay_item_set_evaluation


def main():
    kills = int(sys.argv[1]) if len(sys.argv) > 1 else 12
    session, sent = build_session()
    equip(session)
    print(f"{'kill':>4s} {'msgs':>5s} {'bytes':>7s} {'cmds':>5s} {'entries':>8s} "
          f"{'runtime':>8s} {'persistent':>11s}")
    for index in range(1, kills + 1):
        before = len(sent)
        item_set_events.dispatch_item_set_event(
            session, "kill",
            server_tick=500 + index * 25, event_seed=index,
        )
        messages = [
            entry for entry in sent[before:]
            if entry[0].startswith("item-set")
        ]
        total_bytes = sum(size for _label, size, _commands in messages)
        total_commands = sum(
            len(commands.commands) for _l, _s, commands in messages
            if commands is not None
        )
        total_entries = sum(
            len(command.value.entries)
            for _l, _s, commands in messages
            if commands is not None
            for command in commands.commands
        )
        print(
            f"{index:4d} {len(messages):5d} {total_bytes:7d} {total_commands:5d} "
            f"{total_entries:8d} {len(session.gameplay_runtime_status_effects):8d} "
            f"{len(session.gameplay_persistent_status_effects):11d}"
        )


if __name__ == "__main__":
    main()
