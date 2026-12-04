"""Profile the cold monster-encounter build for one map.

The build is the whole map-entry stall (1.5 s on h0006_valley_dun) and it is
GIL-bound, so it freezes every session in the process. Use this to see which
part of the generation owns the time::

    python tools/profile_monster_encounter.py h0006_valley_dun
"""

from __future__ import annotations

import cProfile
import io
import pstats
import runpy
import sys

runpy.run_path("run.py")["load_package"]()

from dso_server.paths import DEFAULT_STATIC_DB_PATH
from dso_server.gameplay.local_monster_state import load_local_monster_encounter


def main(map_id: str) -> None:
    static = str(DEFAULT_STATIC_DB_PATH)
    profiler = cProfile.Profile()
    profiler.enable()
    encounter = load_local_monster_encounter(
        static,
        map_id,
        monster_level=1,
        scaling_difficulty=0,
        player_position=(0.0, 0.0, 0.0),
        active_event_flags=frozenset(),
        boss_player_count=1,
    )
    profiler.disable()
    if encounter is None:
        print("no encounter for", map_id)
    else:
        print(
            f"{map_id}: {len(encounter.monsters)} monsters, "
            f"{len(encounter.spawn_areas)} spawn areas"
            if hasattr(encounter, "monsters") else f"{map_id}: built"
        )
    stream = io.StringIO()
    pstats.Stats(profiler, stream=stream).sort_stats("tottime").print_stats(24)
    print(stream.getvalue())


if __name__ == "__main__":
    main(sys.argv[1] if len(sys.argv) > 1 else "h0006_valley_dun")
