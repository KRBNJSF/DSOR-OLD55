"""Regression tests for the map-entry content-loading cost.

The 2026-12-04 logs showed a map entry spending 1.52 s inside
``gameplay_mutation_lock``, which stalled a ``ClientLogEventCommand`` for
2.044 s. Measuring the phases (``tools/probe_map_entry_cost.py``) attributed
it to the cold monster-encounter build, and two of its costs were removable:

* ``MapEventContent.a_mighty_threat_spawn_event_set_rows`` intersected every
  event-set row against every spawn row (3.5 million generator steps on
  h0006_valley_dun).
* every per-template lookup opened its own SQLite connection, so each paid the
  legacy-schema compatibility work: 237 connections and 1002 of the build's
  1676 statements.

The hotspot sampler is covered too: the same log reported 58.7% of the stall
inside ``_send_control``, which was parked in ``connection.recv()`` waiting for
a child process rather than computing.

These tests pin the behaviour of all three without needing the game data.
"""

from __future__ import annotations

import os
import sqlite3
import tempfile
import types
import unittest
from pathlib import Path

from dso_server.gameplay import local_monster_state
from dso_server.gameplay.map_event_state import (
    EventSetDefinition,
    GatedSpawnRow,
    MapEventContent,
)
from dso_server.persistence import static_schema_compat
from dso_server.runtime import hotspot_sampler


class _Event:
    def __init__(self, key, signals):
        self.key = key
        self.start_signals = signals

    def applies_to(self, _map_id):
        return True


class _Rule:
    event_type = "playerkilledmonster"

    def __init__(self, params):
        self.params = params


class _Catalog:
    """Just enough of ``MapSignalCatalog`` to resolve candidate templates."""

    def __init__(self, candidates=()):
        self.events = {
            "event": _Event("scaling_map_fast_travelpoint_start", ("signal",)),
        }
        self._rule = _Rule(tuple(candidates))

    def rule(self, signal):
        return self._rule if signal == "signal" else None


def _spawn(row_id: int, event_set_row: int, template_id: str) -> GatedSpawnRow:
    return GatedSpawnRow(
        row_id=row_id,
        event_set_row=event_set_row,
        template_id=template_id,
        position=(0.0, 0.0, 0.0),
    )


def _content(
    event_rows, spawn_rows, *,
    with_sentinel_prop: bool = True,
    event_suffix: str = "",
):
    props = (
        types.SimpleNamespace(
            instance_id="chest_01", template_id="sentinel_lootchest_01",
        ),
    ) if with_sentinel_prop else ()
    return MapEventContent(
        map_id="test_map",
        event_sets={
            row: EventSetDefinition(
                row, frozenset({f"e{row}{event_suffix}"}), frozenset(),
            )
            for row in event_rows
        },
        referenced_events=frozenset(),
        spawn_rows=tuple(spawn_rows),
        props=props,
        trigger_volumes=(),
    )


def _reference_rows(content: MapEventContent, candidates) -> frozenset[int]:
    """The previous implementation, kept as the behavioural reference."""

    map_clear_sets = set(content.event_sets)
    return frozenset(
        int(row) for row in map_clear_sets
        if any(
            spawn.event_set_row == int(row)
            and spawn.template_id.casefold() in candidates
            for spawn in content.spawn_rows
        )
    )


class AMightyThreatRowSelectionTests(unittest.TestCase):
    """The bucketed lookup must select exactly what the nested scan did."""

    def test_matches_reference_on_random_layouts(self):
        import random

        rng = random.Random(20261204)
        templates = (
            "a0202_sentinel_skeleton_archer_scale",
            "a0203_sentinel_undead_mage_scale",
            "b0000_norselands_dungeons_treasure_monster_01",
            "plain_monster",
            "Plain_Monster",
            "event_only_spawn",
        )
        for trial in range(120):
            event_rows = rng.sample(range(0, 40), rng.randint(1, 25))
            spawn_rows = [
                _spawn(
                    index,
                    rng.choice([*event_rows, -1, 999]),
                    rng.choice(templates),
                )
                for index in range(rng.randint(0, 30))
            ]
            content = _content(event_rows, spawn_rows)
            candidates = frozenset(
                rng.sample(templates, rng.randint(1, len(templates)))
            )
            # The loader compares casefolded template ids on both sides.
            expected = _reference_rows(
                content, frozenset(c.casefold() for c in candidates)
            )
            self.assertEqual(
                content.a_mighty_threat_spawn_event_set_rows(
                    _Catalog(candidates)
                ),
                expected,
                f"trial {trial} diverged",
            )

    def test_matches_reference_without_a_candidate_catalog(self):
        """The no-catalog fallback uses the built-in template constants."""

        content = _content(
            [1, 2, 3],
            [
                _spawn(0, 1, "a0202_sentinel_skeleton_archer_scale"),
                _spawn(1, 2, "plain_monster"),
                _spawn(2, 3, "b0000_norselands_dungeons_treasure_monster_01"),
            ],
            with_sentinel_prop=False,
            event_suffix="_scaling_dungeons_map_leader_spawn",
        )
        catalog = _Catalog(())
        candidates = content.a_mighty_threat_candidate_templates(catalog)
        self.assertFalse(candidates)
        self.assertEqual(
            content.a_mighty_threat_spawn_event_set_rows(catalog),
            frozenset({1, 3}),
        )

    def test_ignores_spawn_rows_outside_the_event_set_table(self):
        content = _content(
            [1, 2],
            [
                _spawn(0, 1, "a0202_sentinel_skeleton_archer_scale"),
                _spawn(1, 999, "a0202_sentinel_skeleton_archer_scale"),
                _spawn(2, -1, "a0203_sentinel_undead_mage_scale"),
            ],
        )
        self.assertEqual(
            content.a_mighty_threat_spawn_event_set_rows(
                _Catalog({"a0202_sentinel_skeleton_archer_scale",
                          "a0203_sentinel_undead_mage_scale"})
            ),
            frozenset({1}),
        )

    def test_template_match_is_case_insensitive(self):
        content = _content(
            [7],
            [_spawn(0, 7, "A0202_SENTINEL_SKELETON_ARCHER_SCALE")],
        )
        self.assertEqual(
            content.a_mighty_threat_spawn_event_set_rows(
                _Catalog({"a0202_sentinel_skeleton_archer_scale"})
            ),
            frozenset({7}),
        )

    def test_no_matching_candidate_rows_yields_nothing(self):
        content = _content([3], [_spawn(0, 3, "plain_monster")])
        self.assertEqual(
            content.a_mighty_threat_spawn_event_set_rows(
                _Catalog({"a0202_sentinel_skeleton_archer_scale"})
            ),
            frozenset(),
        )


def _close_cached_connections() -> None:
    entries = getattr(
        static_schema_compat._READ_ONLY_CONNECTIONS, "entries", None,
    )
    for _, connection in list((entries or {}).values()):
        try:
            connection.close()
        except sqlite3.Error:
            pass
    static_schema_compat._READ_ONLY_CONNECTIONS.__dict__.pop("entries", None)


class ReadOnlyConnectionReuseTests(unittest.TestCase):
    """One connection per thread and file, invalidated when the file changes."""

    def setUp(self):
        _close_cached_connections()
        self._directory = tempfile.TemporaryDirectory()
        # Registered first so the connection cleanup below runs before it:
        # an open handle would block the directory removal on Windows.
        self.addCleanup(self._directory.cleanup)
        self.addCleanup(_close_cached_connections)
        self.database = Path(self._directory.name) / "static.db4"
        self._write(self.database, "first")

    @staticmethod
    def _write(path: Path, value: str, *, append: bool = False) -> None:
        connection = sqlite3.connect(path)
        try:
            if not append:
                connection.execute("CREATE TABLE t (v TEXT)")
            connection.execute("INSERT INTO t VALUES (?)", (value,))
            connection.commit()
        finally:
            connection.close()

    def test_repeated_lookups_share_one_connection(self):
        first = local_monster_state._open_read_only(self.database)
        second = local_monster_state._open_read_only(self.database)
        self.assertIs(first, second)
        self.assertEqual(first.execute("SELECT v FROM t").fetchone()[0], "first")

    def test_replaced_file_invalidates_the_cached_connection(self):
        original = local_monster_state._open_read_only(self.database)
        self.assertEqual(
            original.execute("SELECT v FROM t").fetchone()[0], "first"
        )

        # Rewriting the database in place changes its stat signature, which is
        # what the cache keys on. Replacing the file would be closer to the
        # fixture behaviour but the open handle blocks it on Windows.
        self._write(self.database, "second", append=True)

        reopened = local_monster_state._open_read_only(self.database)
        self.assertIsNot(reopened, original)
        values = [row[0] for row in reopened.execute("SELECT v FROM t")]
        self.assertEqual(values, ["first", "second"])

    def test_missing_file_still_raises(self):
        with self.assertRaises(FileNotFoundError):
            local_monster_state._open_read_only(
                Path(self._directory.name) / "absent.db4"
            )

    def test_shared_helper_is_the_same_connection(self):
        """Boss lookups and monster lookups share one connection per thread."""

        from_helper = static_schema_compat.read_only_connection(self.database)
        from_opener = local_monster_state._open_read_only(self.database)
        self.assertIs(from_helper, from_opener)

    def test_sticker_lookups_reuse_the_shared_connection(self):
        """One character's stickerbook must not open 464 connections.

        ``build.stickers`` was 676 ms of a 1500 ms hub entry because every
        ``release225_quickbar_sticker_allowed`` opened its own connection, and
        a fresh connection makes each of the ~2.25 statements per sticker
        re-read the schema.
        """

        from dso_server.gameplay import stickerbook_state

        first = stickerbook_state._open_read_only(self.database)
        second = stickerbook_state._open_read_only(self.database)
        self.assertIs(first, second)
        self.assertIs(first, static_schema_compat.read_only_connection(
            self.database
        ))

    def test_sticker_connection_still_reads_columns_by_name(self):
        from dso_server.gameplay import stickerbook_state

        row = stickerbook_state._open_read_only(self.database).execute(
            "SELECT v FROM t"
        ).fetchone()
        self.assertEqual(row["v"], "first")


# Line numbers in ``_PROBE_SOURCE`` that each test needs the frame to report.
_PROBE_SOURCE = '''\
def blocking_receive(connection):
    value = connection.recv()
    return value


def blocking_connect(socket_handle, address):
    socket_handle.connect(address)
    return None


def compute(values):
    total = sum(values) + len(values)
    return total
'''
_RECEIVE_LINE = 2
_CONNECT_LINE = 7
_COMPUTE_LINE = 12


class HotspotWaitingClassificationTests(unittest.TestCase):
    """A thread blocked in IPC must not be reported as working."""

    def setUp(self):
        self._directory = tempfile.TemporaryDirectory()
        self.addCleanup(self._directory.cleanup)
        module_path = Path(self._directory.name) / "probe_module.py"
        module_path.write_text(_PROBE_SOURCE, encoding="utf-8")
        namespace: dict = {}
        exec(compile(_PROBE_SOURCE, str(module_path), "exec"), namespace)
        self._functions = namespace
        self._original_package = hotspot_sampler._PACKAGE
        # The sampler only inspects frames inside the server package, so make
        # the probe module look like one for the duration of the test.
        hotspot_sampler._PACKAGE = str(self._directory.name) + os.sep
        self.addCleanup(
            setattr, hotspot_sampler, "_PACKAGE", self._original_package,
        )

    def _frame(self, name: str, lineno: int):
        return types.SimpleNamespace(
            f_code=self._functions[name].__code__,
            f_back=None,
            f_lineno=lineno,
        )

    def test_blocking_receive_is_a_wait(self):
        self.assertIsNone(
            hotspot_sampler._working_frames(
                self._frame("blocking_receive", _RECEIVE_LINE)
            )
        )

    def test_blocking_connect_is_a_wait(self):
        self.assertIsNone(
            hotspot_sampler._working_frames(
                self._frame("blocking_connect", _CONNECT_LINE)
            )
        )

    def test_real_computation_is_still_reported(self):
        self.assertIsNotNone(
            hotspot_sampler._working_frames(
                self._frame("compute", _COMPUTE_LINE)
            )
        )

    def test_stdlib_ipc_frame_is_a_wait(self):
        import multiprocessing.connection as connection_module

        frame = types.SimpleNamespace(
            f_code=connection_module.Connection.recv.__code__,
            f_back=None,
            f_lineno=1,
        )
        self.assertIsNone(hotspot_sampler._working_frames(frame))


class HotspotLockAcquireTests(unittest.TestCase):
    """``with <lock>:`` blocks in the acquire but shows no call marker."""

    def test_with_lock_statement_is_a_wait(self):
        self.assertTrue(
            hotspot_sampler._is_waiting_line("    with s.gameplay_mutation_lock:")
        )
        self.assertTrue(
            hotspot_sampler._is_waiting_line("        with runtime.lock:")
        )

    def test_ordinary_statements_are_not_waits(self):
        for line in (
            "    total = sum(values) + len(values)",
            "    lock = threading.Lock()",
            "    self._lock = RLock()",
            "    with open(path) as handle:",
            "",
        ):
            self.assertFalse(
                hotspot_sampler._is_waiting_line(line), line,
            )


if __name__ == "__main__":
    unittest.main()
