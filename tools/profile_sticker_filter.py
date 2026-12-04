"""Attribute the per-entry cost of the R225 quickbar sticker filter.

``[Init] 'h0001_hub' ... [build=769ms, ..., build.stickers=676ms, ...]``: the
first map entry of the process resolves ``release225_quickbar_sticker_allowed``
once per owned stickerbook entry (464 on the reporting character) and pays
~1.45 ms each. The function only needs ``StickerDefinition.kind``, so this
prints where the other work goes before anything is rewritten::

    python tools/profile_sticker_filter.py
"""

from __future__ import annotations

import cProfile
import io
import pstats
import runpy
import time

runpy.run_path("run.py")["load_package"]()

from dso_server.paths import DEFAULT_STATIC_DB_PATH
from dso_server.gameplay.stickerbook_state import (
    _load_sticker_definition_cached,
    _sticker_rows_by_identifier,
    release225_quickbar_sticker_allowed,
)


def main() -> None:
    static = str(DEFAULT_STATIC_DB_PATH)
    from pathlib import Path

    identifiers = tuple(sorted(_sticker_rows_by_identifier(Path(static))))
    print(f"{len(identifiers)} sticker identifiers in the live catalog")

    _load_sticker_definition_cached.cache_clear()

    started = time.perf_counter()
    allowed = [
        resource_id for resource_id in identifiers
        if release225_quickbar_sticker_allowed(static, resource_id)
    ]
    cold = time.perf_counter() - started
    print(f"cold pass : {cold * 1000.0:8.1f} ms for {len(identifiers)} ids "
          f"({cold * 1000.0 / max(1, len(identifiers)):.2f} ms each), "
          f"{len(allowed)} allowed")

    started = time.perf_counter()
    for resource_id in identifiers:
        release225_quickbar_sticker_allowed(static, resource_id)
    warm = time.perf_counter() - started
    print(f"warm pass : {warm * 1000.0:8.1f} ms "
          f"({warm * 1000.0 / max(1, len(identifiers)):.3f} ms each)")

    _load_sticker_definition_cached.cache_clear()
    profiler = cProfile.Profile()
    profiler.enable()
    for resource_id in identifiers:
        release225_quickbar_sticker_allowed(static, resource_id)
    profiler.disable()
    stream = io.StringIO()
    pstats.Stats(profiler, stream=stream).sort_stats(
        "cumulative"
    ).print_stats(22)
    print(stream.getvalue())


if __name__ == "__main__":
    main()
