"""Parse the shared content catalogs before the first player needs them.

``load_quest_catalog`` and ``load_map_signal_catalog`` each read a large
document once per process and cache the result, but that first read used to
happen on the first map entry -- on the receive thread, while it held
``gameplay_mutation_lock``.  The 2026-12-04 logs show what that costs: a
``h0006_valley_dun`` entry spent 1.52 s initializing, and a
``ClientLogEventCommand`` queued behind it for 2.044 s.

Measured with ``tools/probe_map_entry_cost.py``, a cold process pays 345-395 ms
of catalog parsing on its first map entry; a process whose catalogs are warm
builds the same ``pw000_hub`` encounter in 101 ms instead of 496 ms.  Starting
the parse at process start moves that work into a window where no client has
connected yet, so it never lands on a player's map load.
"""

from __future__ import annotations

import threading
import time

__all__ = ["warm_content_catalogs", "warm_content_catalogs_in_background"]


def warm_content_catalogs(static_database_path) -> None:
    """Build every process-wide content catalog on the calling thread."""

    from dso_server.gameplay.map_event_state import load_map_signal_catalog
    from dso_server.gameplay.quest_content import load_quest_catalog
    from dso_server.paths import DEFAULT_QUESTS_PATH

    started = time.perf_counter()
    steps = (
        ("quest catalog", lambda: load_quest_catalog(DEFAULT_QUESTS_PATH)),
        (
            "map signal catalog",
            lambda: load_map_signal_catalog(static_database_path),
        ),
    )
    for label, load in steps:
        entry = time.perf_counter()
        try:
            load()
        except Exception as exc:
            # A warm-up is an optimization: the first map entry still builds
            # the catalog itself and reports content errors properly.
            print(f"[Warmup] {label} failed: {type(exc).__name__}: {exc}")
            continue
        print(
            f"[Warmup] {label} ready in "
            f"{(time.perf_counter() - entry) * 1000.0:.0f}ms"
        )
    print(
        f"[Warmup] content catalogs warmed in "
        f"{(time.perf_counter() - started) * 1000.0:.0f}ms"
    )


def warm_content_catalogs_in_background(
    static_database_path, *, name: str = "content-warmup",
) -> threading.Thread | None:
    """Start :func:`warm_content_catalogs` on a daemon thread."""

    try:
        thread = threading.Thread(
            target=warm_content_catalogs,
            args=(static_database_path,),
            name=name,
            daemon=True,
        )
        thread.start()
    except RuntimeError:
        return None
    return thread
