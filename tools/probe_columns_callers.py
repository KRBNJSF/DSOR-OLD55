"""Who still pays ``PRAGMA table_info`` during a stress-sized fight.

The 2026-12-04 08:55 log left ``columns <- table_exists`` at 13.0% of the
gameplay thread even though the schema memo was in place, which means the
calls came from connections the memo never reached. This counts them by
caller and by whether the connection carried a memo, so the remaining sites
can be named instead of guessed::

    python tools/probe_columns_callers.py [actor_count]

Nothing here is a benchmark: it only reports which caller pays.
"""

from __future__ import annotations

import collections
import math
import runpy
import sys

runpy.run_path("run.py")["load_package"]()

from dso_server.persistence import static_schema_compat as compat


def main(actor_count: int = 250) -> None:
    from dso_server.paths import DEFAULT_STATIC_DB_PATH
    from dso_server.gameplay.local_combat_state import LocalCombatState
    from dso_server.gameplay.local_monster_state import (
        load_local_monster_encounter,
    )

    counts = collections.Counter()
    original_columns = compat.columns

    def counting_columns(connection, table):
        memo = compat._schema_memo(connection)
        cached = memo is not None and table in memo
        frame = sys._getframe(1)
        site = f"{frame.f_code.co_filename.rsplit('/', 2)[-1]}:{frame.f_lineno} " \
               f"{frame.f_code.co_name}"
        if frame.f_code.co_name == "table_exists" and frame.f_back is not None:
            outer = frame.f_back
            site += (
                f" <- {outer.f_code.co_filename.rsplit('/', 2)[-1]}:"
                f"{outer.f_lineno} {outer.f_code.co_name}"
            )
        if cached:
            counts[("hit", site)] += 1
        else:
            counts[("miss", site, "memo" if memo is not None else "no-memo")] += 1
        return original_columns(connection, table)

    compat.columns = counting_columns
    # Some modules bound the name directly; they would otherwise bypass the
    # counter and report a false zero.
    rebound = []
    for module_name in (
        "gameplay.local_monster_state",
        "gameplay.stickerbook_state",
        "protocol.skill_book_protocol",
        "services.battleground",
    ):
        try:
            module = __import__(f"dso_server.{module_name}", fromlist=["columns"])
        except ImportError:
            continue
        if getattr(module, "columns", None) is not None:
            module.columns = counting_columns
            rebound.append(module_name)
    print(f"instrumented: {', '.join(rebound) or 'none'}")

    encounter = load_local_monster_encounter(
        DEFAULT_STATIC_DB_PATH, "b1201_pve", include_spawn_areas=False,
    )
    state = LocalCombatState(encounter, player_actor_id=1, player_health=100000)
    template = next(iter(state.monsters.values()))
    origin = template.position
    for index in range(actor_count):
        actor_id = 90000 + index
        ring = 2.0 + 0.6 * math.sqrt(index)
        angle = index * 2.399963
        state.monsters[actor_id] = template
        state.monster_health[actor_id] = 100000
        state.active_monster_actor_ids.add(actor_id)
        state.monster_positions[actor_id] = (
            origin[0] + ring * math.cos(angle),
            origin[1],
            origin[2] + ring * math.sin(angle),
        )
        state.monster_yaws[actor_id] = 0.0
        state.monster_moving[actor_id] = False
        state.last_monster_attack_at[actor_id] = 999.0

    wire = encounter.coordinate_frame.world_to_wire(origin)
    counts.clear()
    for tick in range(20):
        state.advance_monsters(
            wire, elapsed_seconds=0.04, server_tick=1000 + tick,
            now=1000.0 + tick * 0.04,
        )
        state.maybe_start_monster_attacks(
            wire, server_tick=1000 + tick, now=1000.0 + tick * 0.04,
        )

    total = sum(counts.values())
    print(f"steady tick: {total} columns() calls over 20 ticks "
          f"({total / 20:.1f} per tick), {len(counts)} distinct sites")
    for key, count in counts.most_common(12):
        print(f"  {count:7d}  {key[0]:4s}  {' '.join(key[1:])}")

    # The stress command loads its monsters on the worker thread, one
    # template resolution per actor. That is where a burst of table_info
    # would land, so it is counted separately from the steady tick.
    from dso_server.gameplay.local_monster_state import _load_monster

    template_id = next(iter(state.monsters.values())).template_id
    counts.clear()
    for index in range(50):
        _load_monster(
            DEFAULT_STATIC_DB_PATH, template_id, 80000 + index,
            (origin[0] + index * 0.5, origin[1], origin[2]),
        )
    total = sum(counts.values())
    print(f"\nstress spawn: {total} columns() calls over 50 loads "
          f"({total / 50:.1f} per monster), {len(counts)} distinct sites")
    for key, count in counts.most_common(12):
        print(f"  {count:7d}  {key[0]:4s}  {' '.join(key[1:])}")

    # A sampled share can also be one long burst rather than a per-tick
    # cost, so the encounter build is counted on its own.
    from dso_server.gameplay.local_monster_state import (
        load_local_monster_encounter,
    )

    opens = collections.Counter()
    original_connect = compat.connect_with_legacy_maps

    def counting_connect(database, *args, **kwargs):
        opens[str(database)] += 1
        return original_connect(database, *args, **kwargs)

    compat.connect_with_legacy_maps = counting_connect
    counts.clear()
    started = __import__("time").perf_counter()
    load_local_monster_encounter(
        DEFAULT_STATIC_DB_PATH, "h0006_valley_dun", monster_level=1,
        scaling_difficulty=0, player_position=(0.0, 0.0, 0.0),
        active_event_flags=frozenset(), boss_player_count=1,
    )
    elapsed = (__import__("time").perf_counter() - started) * 1000.0
    total = sum(counts.values())
    print(f"\nencounter build (h0006_valley_dun, {elapsed:.0f} ms): "
          f"{total} columns() calls, {len(counts)} distinct sites")
    for key, count in counts.most_common(12):
        print(f"  {count:7d}  {key[0]:4s}  {' '.join(key[1:])}")
    print(f"  connections opened during the build: {sum(opens.values())}")
    for database, count in opens.most_common(6):
        print(f"    {count:4d}  {database[-60:]}")


if __name__ == "__main__":
    main(int(sys.argv[1]) if len(sys.argv) > 1 else 250)
