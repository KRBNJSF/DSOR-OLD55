"""Replay one character's *saved* status set through the kill path.

The stress test logs, once per kill::

    [RakNet] split oversized reliable 'item-set-kill' ... 6899 bytes ...
    sent as 6 datagrams

Ordered delivery means every later reliable frame waits behind that split, so
a player killing quickly sees mobs arrive in a burst and skills that look
unresponsive. This tool loads the effect instances a real character actually
carries, applies the same two effects the ``item-set-kill`` dispatch applies
at a realistic kill rate, and prints what that costs on the wire::

    python tools/probe_status_kill_body_from_save.py [character_id] [kills] [interval]

Two runs are printed for the same input: the pre-fix behaviour (every live
stack re-announced on every application) and the current one (a stack is only
re-announced once its countdown has visibly drained).
"""

from __future__ import annotations

import json
import runpy
import sqlite3
import time

runpy.run_path("run.py")["load_package"]()

import sys  # noqa: E402

from types import SimpleNamespace  # noqa: E402
from unittest.mock import Mock  # noqa: E402

from dso_server.gameplay.local_combat_state import (  # noqa: E402
    LocalCombatState,
    VictimStatusEffectDefinition,
)
from dso_server.gameplay.local_monster_state import (  # noqa: E402
    load_local_player_only_encounter,
)
from dso_server.gameplay.status_runtime_catalog import (  # noqa: E402
    load_status_runtime_catalog,
)
from dso_server.paths import DEFAULT_STATIC_DB_PATH  # noqa: E402
from dso_server.protocol.gameplay_protocol import (  # noqa: E402
    StatusEffectEntry,
    decode_status_effect_command_batch,
)
from dso_server.protocol.inventory_codec import InventoryInfo  # noqa: E402
from dso_server.runtime.context import SERVER_TICKS_PER_SECOND  # noqa: E402
from dso_server.services import character_server  # noqa: E402,F401
from dso_server.services import combat_resolution  # noqa: E402
from dso_server.services.combat_resolution import CharacterService  # noqa: E402
from dso_server.tests.test_pvp_matchmaking import _session  # noqa: E402

PLAYER_DB = "data/db/players.sqlite3"
# The two effects the observed `item-set-kill` body carried. Their wire id is
# `_Template_StatusEffect.rowid - 1`, the convention every catalog uses.
KILL_EFFECT_IDS = (3757, 3759)
RELIABLE_DATAGRAM_LIMIT = 1232


def load_saved_effects(character_id: int):
    database = sqlite3.connect(PLAYER_DB)
    row = database.execute(
        "SELECT state_json FROM character_states "
        "WHERE character_id=? ORDER BY saved_at DESC LIMIT 1",
        (character_id,),
    ).fetchone()
    database.close()
    if row is None:
        raise SystemExit(f"no saved state for character {character_id}")
    state = json.loads(row[0])
    catalog = load_status_runtime_catalog(DEFAULT_STATIC_DB_PATH)
    names = {
        int(key): str(value)
        for key, value in (state.get("status_effect_names") or {}).items()
    }
    entries = {}
    for raw in state.get("active_status_effects") or ():
        effect_id = int(raw["effect_id"])
        name = names.get(int(raw["field_04"]))
        if name is not None:
            rebound = catalog.effect_ids.get(name)
            if rebound is None:
                continue
            effect_id = int(rebound)
        entry = StatusEffectEntry(
            effect_id=effect_id,
            field_04=int(raw["field_04"]),
            field_0c=int(raw["field_0c"]),
            field_14=int(raw["field_14"]),
            field_08=int(raw["field_08"]),
            field_18=int(raw["field_18"]),
            field_10=int(raw["field_10"]),
            field_1c=int(raw["field_1c"]),
            field_20=int(raw["field_20"]),
            field_25=bool(raw["field_25"]),
            field_26=bool(raw["field_26"]),
            field_39=bool(raw["field_39"]),
            has_details=bool(raw["has_details"]),
            values=tuple(float(value) for value in raw.get("values") or ()),
            field_38=bool(raw.get("field_38", False)),
            field_3c=int(raw.get("field_3c", 0xFF)),
            shape_values=tuple(
                float(value) for value in raw.get("shape_values") or ()
            ),
        )
        entries[int(entry.field_04)] = entry
    expiries = {}
    now = time.time()
    for key, value in (state.get("timed_status_effect_expiries") or {}).items():
        if int(key) not in entries:
            continue
        expires_at = float(value)
        # A negative entry is a relative countdown, exactly as the map
        # initialization rebases it: the save holds "seconds left", not a
        # wall-clock stamp.
        if expires_at < 0.0:
            expires_at = now + abs(expires_at)
        if expires_at > now:
            expiries[int(key)] = expires_at
    return entries, expiries


def build_session(entries, expiries):
    session = _session(53111, 771, "KillBodyProbe")
    session.gameplay_combat_state = LocalCombatState(
        load_local_player_only_encounter(
            DEFAULT_STATIC_DB_PATH, "a0200_kingscity",
        ),
        player_actor_id=session.gameplay_remote_actor_id,
        player_health=100000,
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
    session.gameplay_persistent_status_effects = dict(entries)
    session.gameplay_timed_status_effect_expiries = dict(expiries)
    sent = []

    def _record(payload, track=True, label="reliable", **kwargs):
        body, bit_length = payload
        try:
            commands = decode_status_effect_command_batch(body, bit_length)
        except ValueError:
            sent.append((label, len(body), None))
            return body
        sent.append((label, len(body), commands))
        return body

    session.send_reliable_ordered = _record
    return session, sent


def kill_definitions():
    """Build the two definitions the way the item-set loader builds them."""

    database = sqlite3.connect(DEFAULT_STATIC_DB_PATH)
    definitions = []
    for effect_id in KILL_EFFECT_IDS:
        row = database.execute(
            "SELECT Id, COALESCE(StatusEffectDuration, 0), "
            "COALESCE(MaxStackSize, 1), COALESCE(ResetRunTime, 0), "
            "COALESCE(Persistent, 0), COALESCE(ExclusivityType, 'Replace') "
            "FROM _Template_StatusEffect WHERE rowid = ?",
            (effect_id + 1,),
        ).fetchone()
        if row is None:
            raise SystemExit(f"effect {effect_id} is not in the database")
        definitions.append(VictimStatusEffectDefinition(
            resource_id=str(row[0]),
            effect_id=int(effect_id),
            chance=1.0,
            duration_ticks=max(
                0, round(float(row[1] or 0.0) * SERVER_TICKS_PER_SECOND)
            ),
            values=(0.0, 0.0, 0.0, 0.0, 0.0),
            trigger="kill",
            max_stack_size=max(1, int(row[2] or 1)),
            reset_run_time=bool(row[3]),
            persistent=bool(row[4]),
            exclusivity_type=str(row[5] or "Replace"),
        ))
    database.close()
    return tuple(definitions)


def run(entries, expiries, kills: int, interval: float, *, title: str):
    session, sent = build_session(entries, expiries)
    definitions = kill_definitions()
    sizes, entry_counts, announced = [], [], 0
    for index in range(1, kills + 1):
        before = len(sent)
        CharacterService._send_player_skill_status_effects(
            session, definitions, server_tick=500 + index * 25,
            label="item-set-kill",
        )
        messages = [
            item for item in sent[before:]
            if item[0].startswith("item-set")
        ]
        size = sum(entry[1] for entry in messages)
        sizes.append(size)
        announced += 1 if size else 0
        entry_counts.append(sum(
            len(command.value.entries)
            for _l, _s, commands in messages
            if commands is not None
            for command in commands.commands
        ))
        if interval:
            time.sleep(interval)
    total = sum(sizes)
    print(f"\n{title}")
    print(f"  live instances        {len(entries):5d}")
    print(f"  kills                 {kills:5d} "
          f"at {1.0 / interval if interval else float('inf'):.0f}/s")
    print(f"  bytes per kill        first={sizes[0]:5d} max={max(sizes):5d}")
    print(f"  entries per kill      first={entry_counts[0]:5d} "
          f"max={max(entry_counts):5d}")
    print(f"  kills that sent data  {announced:5d}")
    print(f"  total                 {total:6d} bytes "
          f"({-(-total // RELIABLE_DATAGRAM_LIMIT)} datagrams)")


def main():
    character_id = int(sys.argv[1]) if len(sys.argv) > 1 else 200000017
    kills = int(sys.argv[2]) if len(sys.argv) > 2 else 60
    interval = float(sys.argv[3]) if len(sys.argv) > 3 else 0.05
    entries, expiries = load_saved_effects(character_id)
    interval_s = combat_resolution.STATUS_REFRESH_ANNOUNCE_INTERVAL_SECONDS
    try:
        # A zero interval re-announces every live stack on every application,
        # which is the behaviour before the interval gate existed.
        combat_resolution.STATUS_REFRESH_ANNOUNCE_INTERVAL_SECONDS = 0.0
        run(entries, expiries, kills, interval,
            title="before: re-announce every live stack per application")
        combat_resolution.STATUS_REFRESH_ANNOUNCE_INTERVAL_SECONDS = interval_s
        run(entries, expiries, kills, interval,
            title=f"after: announce once per interval "
                  f"(every {interval_s:g}s)")
    finally:
        combat_resolution.STATUS_REFRESH_ANNOUNCE_INTERVAL_SECONDS = interval_s


if __name__ == "__main__":
    main()
