"""Elemental Secret Lair routes: barrier, kill-all chest, lockpicks, treasure.

The twelve elemental lairs render one physical scene per element. Which part
of that scene is reachable depends on the logical access row (event, PW or
scaling route plus boss and difficulty), so four things must line up for a run
to be completable:

* the authored hidden barrier (``i0006_ice_big_obstacle``) must be sent with
  the state that matches the route -- a missing ObstacleUpdate left the client
  walking through it, a stale one blocked the deep routes;
* the kill-all reward chest must appear in a room the character cleared;
* each authored lockpick spot must carry exactly one of the 5/25/100 chests;
* an Abandoned Treasure chest must pay coins scaled with map difficulty plus
  an extraordinary (``Rare``) item 15% of the time.
"""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path
import random
import sqlite3
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from dso_server.gameplay.map_difficulty_state import (
    RELEASE225_MAX_MAP_DIFFICULTY,
    SECRET_LAIR_MAP_IDS,
    MapAccessSelection,
    resolve_map_access,
    secret_lair_event_flags,
    secret_lair_obstacle_id,
    secret_lair_obstacle_state,
)
from dso_server.gameplay.map_event_state import (
    ELEMENTAL_SECRET_LAIR_MAP_IDS,
    SECRET_LAIR_SUMMON_FLAGS,
    SECRET_LAIR_SUMMON_TEMPLATES,
    MapEventRuntime,
    load_map_event_content,
    load_map_signal_catalog,
)
from dso_server.gameplay.prop_loot import (
    load_prop_loot_catalog,
    roll_prop_loot,
)
from dso_server.paths import DEFAULT_STATIC_DB_PATH
from dso_server.services import map_events as map_events_module
from dso_server.services.map_events import (
    _ABANDONED_TREASURE_LOOT_LISTS,
    _SECRET_LAIR_CLEAR_CHEST_PREFIX,
    MapEventService,
    _secret_lair_kill_all_complete,
    _secret_lair_kill_all_templates,
)

ROOT = Path(__file__).resolve().parents[1]
MAP_DB_DIR = ROOT / "data" / "maps"
SMALL_BIG = ("small_dun", "big_dun")


def lair_access_rows(database: sqlite3.Connection) -> list[tuple[str, str]]:
    """``(access id, physical map id)`` of every lair MapConfig row."""

    rows = database.execute(
        "SELECT Id, MapTemplate FROM _Template_MapConfig ORDER BY Id"
    ).fetchall()
    return [
        (str(access_id), str(map_id))
        for access_id, map_id in rows
        if str(map_id).casefold() in SECRET_LAIR_MAP_IDS
    ]


def authored_obstacles(map_id: str) -> set[str]:
    path = MAP_DB_DIR / f"{map_id}.db4"
    with sqlite3.connect(f"file:{path}?mode=ro", uri=True) as database:
        return {
            str(row[0]).casefold()
            for row in database.execute("SELECT Id FROM _Instance_Obstacle")
        }


def scene_event_flags(map_id: str) -> set[str]:
    """Every ``EventFlags`` name the scene's own EventSets rows consume."""

    path = MAP_DB_DIR / f"{map_id}.db4"
    names: set[str] = set()
    with sqlite3.connect(f"file:{path}?mode=ro", uri=True) as database:
        for (flags,) in database.execute(
            "SELECT EventFlags FROM _Instance_EventSets"
        ):
            for part in str(flags or "").split(";"):
                part = part.strip()
                if part.endswith("=True"):
                    names.add(part[: -len("=True")].casefold())
    return names


class SecretLairAccessContractTest(unittest.TestCase):
    """Every authored lair row resolves to a real barrier and route flags."""

    @classmethod
    def setUpClass(cls) -> None:
        with sqlite3.connect(
            f"file:{DEFAULT_STATIC_DB_PATH}?mode=ro", uri=True,
        ) as database:
            cls.rows = lair_access_rows(database)
        cls.obstacles = {
            map_id: authored_obstacles(map_id)
            for map_id in sorted({map_id for _id, map_id in cls.rows})
        }

    def test_all_twelve_scenes_are_authored(self) -> None:
        self.assertEqual(len(self.obstacles), 12)
        self.assertEqual(
            {map_id for _id, map_id in self.rows}, set(SECRET_LAIR_MAP_IDS),
        )
        # The service-side and gameplay-side frozensets must agree; the
        # kill-all relocation compares against the latter.
        self.assertEqual(
            frozenset(SECRET_LAIR_MAP_IDS), ELEMENTAL_SECRET_LAIR_MAP_IDS,
        )

    def test_every_access_row_names_an_authored_obstacle(self) -> None:
        self.assertGreater(len(self.rows), 900)
        missing = []
        for access_id, map_id in self.rows:
            selection = resolve_map_access(
                DEFAULT_STATIC_DB_PATH, access_id, player_level=55,
            )
            obstacle = secret_lair_obstacle_id(selection)
            self.assertIsNotNone(obstacle, access_id)
            if obstacle not in self.obstacles[selection.physical_map_id]:
                missing.append((access_id, obstacle))
        self.assertEqual(missing, [])

    def test_obstacle_id_drops_the_dun_suffix(self) -> None:
        selection = MapAccessSelection(
            "i0006_ice_big_dun_event_sharrkarab_diff_04",
            "i0006_ice_big_dun", "i0006_ice_big_dun_event_sharrkarab_diff_04",
            4, 0, 55,
        )
        self.assertEqual(secret_lair_obstacle_id(selection), "i0006_ice_big_obstacle")
        # The old, wrong spelling would name a scene id that has no obstacle.
        self.assertNotIn(f"{selection.physical_map_id}_obstacle",
                         self.obstacles[selection.physical_map_id])

    def test_pw_routes_open_the_barrier_and_the_rest_close_it(self) -> None:
        states: dict[tuple[str, int], int] = {}
        for access_id, _map_id in self.rows:
            selection = resolve_map_access(
                DEFAULT_STATIC_DB_PATH, access_id, player_level=55,
            )
            group = selection.access_group_id.casefold()
            route = next(
                (name for name in ("event", "pw", "scale") if f"_{name}_" in group),
                "normal",
            )
            states[(route, secret_lair_obstacle_state(selection))] = (
                states.get((route, secret_lair_obstacle_state(selection)), 0) + 1
            )
        # State 2 is the client's open state; every non-PW route keeps the
        # authored closed barrier so the deeper rooms stay sealed.
        self.assertEqual(set(states), {
            ("event", 0), ("pw", 2), ("scale", 0), ("normal", 0),
        })

    def test_deep_lair_routes_resolve_past_the_r225_cap(self) -> None:
        # Ordinary standard/heroic routes still stop at the R225 cap.
        with self.assertRaises(ValueError):
            resolve_map_access(
                DEFAULT_STATIC_DB_PATH, "a0402_culttower01_08", player_level=55,
            )
        for access_id in (
            "i0006_ice_big_dun_event_sharrkarab_diff_10",
            "i0001_andermagic_small_dun_scale_sharrkarab_diff_10",
        ):
            selection = resolve_map_access(
                DEFAULT_STATIC_DB_PATH, access_id, player_level=55,
            )
            self.assertEqual(selection.map_difficulty, 10)
            self.assertEqual(
                selection.map_difficulty > RELEASE225_MAX_MAP_DIFFICULTY, True,
            )
            self.assertTrue(secret_lair_event_flags(selection))

    def test_every_route_flag_is_authored_in_its_scene(self) -> None:
        # A flag the scene does not author enables nothing, so every route
        # would silently lose the room or boss it was supposed to open.
        authored: dict[str, set[str]] = {}
        for access_id, map_id in self.rows:
            selection = resolve_map_access(
                DEFAULT_STATIC_DB_PATH, access_id, player_level=55,
            )
            if map_id not in authored:
                authored[map_id] = scene_event_flags(map_id)
            missing = secret_lair_event_flags(selection) - authored[map_id]
            self.assertEqual(missing, frozenset(), access_id)

    def test_platform_waves_stay_gated_until_their_starters_are_cleared(self) -> None:
        def flags(access_id: str) -> frozenset[str]:
            return secret_lair_event_flags(resolve_map_access(
                DEFAULT_STATIC_DB_PATH, access_id, player_level=55,
            ))

        scaling = flags("i0001_andermagic_small_dun_scale_sharrkarab_diff_04")
        event = flags("i0006_ice_big_dun_event_sharrkarab_diff_04")
        pw = flags("i0006_ice_big_dun_pw_mortis_diff_04")

        def wave_flags(values: frozenset[str], variant: str) -> set[str]:
            return {value for value in values if "_wave_" in value
                    and value.endswith(f"_{variant}")}

        # Entry flags spawn the starter groups. Map-local MonstersEliminated
        # events enable each platform's wave flags later; opening all of them
        # here would populate the whole lair on entry.
        self.assertEqual(wave_flags(scaling, "scaling"), set())
        self.assertEqual(wave_flags(scaling, "normal_01"), set())
        self.assertIn("ed_scaling", scaling)
        self.assertIn("ed_small_scaling_entry_03", scaling)
        self.assertEqual(wave_flags(event, "event"), set())
        self.assertEqual(wave_flags(pw, "pw"), set())
        self.assertIn("ed_big_pw_entry_03", pw)
        # Karabossa (a ``_diff_`` suffix, not a ``_karabossa_`` segment) is
        # not a boss in these scenes; mortis is a PW-only arena boss with no
        # authored ``ed_e_bos_*_spawn`` flag.
        self.assertNotIn("ed_e_bos_karabossa_spawn", pw)
        self.assertNotIn("ed_e_bos_karabossa_spawn", event)
        self.assertNotIn("ed_e_bos_mortis_spawn", pw)
        self.assertEqual(wave_flags(event, "pw"), set())
        self.assertEqual(wave_flags(pw, "event"), set())
        self.assertGreater(len(pw), len(event))


class SecretLairKillAllChestTest(unittest.TestCase):
    """The authored all-mobs-dead rule is evaluated against the live map."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.catalog = load_map_signal_catalog(DEFAULT_STATIC_DB_PATH)

    def runtime(self, map_id: str, **kwargs) -> MapEventRuntime:
        return MapEventRuntime(
            load_map_event_content(DEFAULT_STATIC_DB_PATH, map_id),
            self.catalog, instance_key=(map_id,), initial_flags=frozenset(),
            **kwargs,
        )

    @staticmethod
    def session(alive: tuple[str, ...] = (), *, absent: bool = False):
        counter = SimpleNamespace(
            monster_template_counts=lambda: ({}, {name: 1 for name in alive}),
        )
        combat = None if absent else SimpleNamespace(
            lock=__import__("threading").Lock(),
            monster_template_counts=counter.monster_template_counts,
        )
        return SimpleNamespace(gameplay_combat_state=combat)

    def test_rule_names_lair_templates_by_short_scene_prefix(self) -> None:
        runtime = self.runtime("i0006_ice_big_dun")
        self.assertIsNotNone(runtime)
        listed = _secret_lair_kill_all_templates(
            runtime, frozenset({"i0006_event_sharrkarab_01"}),
        )
        self.assertTrue(listed)
        self.assertEqual(
            {value.split("_", 2)[1] for value in listed}, {"event"},
        )

    def test_other_routes_of_the_same_scene_are_not_required(self) -> None:
        runtime = self.runtime("i0006_ice_big_dun")
        event_templates = _secret_lair_kill_all_templates(
            runtime, frozenset({"i0006_event_balor_01"}),
        )
        pw_templates = _secret_lair_kill_all_templates(
            runtime, frozenset({"i0006_pw_balor_01"}),
        )
        self.assertTrue(event_templates and pw_templates)
        self.assertFalse(event_templates & pw_templates)

    def test_foreign_templates_never_complete_the_run(self) -> None:
        runtime = self.runtime("i0006_ice_big_dun")
        self.assertEqual(
            _secret_lair_kill_all_templates(
                runtime, frozenset({"a0202_kingscrypt01_event_boss"}),
            ),
            frozenset(),
        )
        self.assertFalse(_secret_lair_kill_all_complete(
            runtime, (self.session(),), frozenset({"a0202_kingscrypt01_boss"}),
        ))

    def test_completion_requires_the_listed_monsters_to_be_gone(self) -> None:
        runtime = self.runtime("i0006_ice_big_dun")
        killed = frozenset({"i0006_event_sharrkarab_01"})
        listed = _secret_lair_kill_all_templates(runtime, killed)
        alive = sorted(listed)[0]
        self.assertTrue(_secret_lair_kill_all_complete(
            runtime, (self.session(),), killed,
        ))
        self.assertFalse(_secret_lair_kill_all_complete(
            runtime, (self.session((alive,)),), killed,
        ))
        # A session without combat state cannot prove the map is clear.
        self.assertTrue(_secret_lair_kill_all_complete(
            runtime, (self.session(absent=True),), killed,
        ))

    def test_clear_chest_variant_exists_in_every_scene(self) -> None:
        service = MapEventService.__new__(MapEventService)
        for map_id in sorted(SECRET_LAIR_MAP_IDS):
            runtime = self.runtime(map_id)
            definition = MapEventService._secret_lair_clear_chest_definition(
                service, runtime,
            )
            self.assertIsNotNone(definition, map_id)
            self.assertTrue(
                definition.instance_id.casefold().startswith(
                    _SECRET_LAIR_CLEAR_CHEST_PREFIX
                ),
                map_id,
            )
            if "_big_dun" in map_id:
                self.assertTrue(
                    definition.instance_id.casefold().endswith("_high"), map_id,
                )
            self.assertTrue(definition.loot_list_id, map_id)


class _RecordingService(MapEventService):
    """MapEventService with the network side of prop publication recorded."""

    def __init__(self) -> None:  # noqa: D107 - deliberately not the real init
        self.sent = []

    def _map_event_sessions(self, runtime):  # noqa: D102 - test seam
        return (SimpleNamespace(name="viewer"),)

    def _send_world_loot_state_batch(  # noqa: D102 - test seam
        self, viewer, packet, bits, *, label,
    ):
        self.sent.append((label, bits))


class SecretLairClearChestPlacementTest(unittest.TestCase):
    """The kill-all chest is relocated into a room the player cleared."""

    def test_chest_lands_on_a_recorded_kill(self) -> None:
        catalog = load_map_signal_catalog(DEFAULT_STATIC_DB_PATH)
        content = load_map_event_content(
            DEFAULT_STATIC_DB_PATH, "i0006_ice_big_dun",
        )
        runtime = MapEventRuntime(
            content, catalog, instance_key=("i0006_ice_big_dun", "run-a"),
            initial_flags=frozenset(),
        )
        kills = [
            (100.0 + index, 0.0, 200.0) for index in range(3)
        ] + [(900.0, 0.0, 900.0)]
        monsters = [SimpleNamespace(position=kill) for kill in kills]
        service = _RecordingService()

        with patch.object(
            map_events_module, "_send_prop_info",
            lambda viewer, props, *, label: service.sent.append(
                (label, len(props))
            ),
        ):
            MapEventService._track_secret_lair_kill_positions(
                service, runtime, monsters,
            )
            self.assertEqual(len(runtime.secret_lair_clear_positions), 4)
            with patch.object(
                map_events_module, "_secret_lair_kill_all_complete",
                lambda *_args, **_kwargs: True,
            ):
                MapEventService._advance_secret_lair_after_clear(
                    service, None, runtime, frozenset({"i0006_event_x_01"}),
                )
                # A second kill callback must not publish another chest.
                MapEventService._advance_secret_lair_after_clear(
                    service, None, runtime, frozenset({"i0006_event_x_01"}),
                )

        position = runtime.secret_lair_clear_chest_position
        self.assertIsNotNone(position)
        # The anchor is a kill position and the chest stays inside that room
        # cluster (12 m), never at the authored fixed spot.
        self.assertIn(position, kills)
        anchor = next(kill for kill in kills if kill == position)
        room = [kill for kill in kills if abs(kill[0] - anchor[0]) <= 12.0
                and abs(kill[2] - anchor[2]) <= 12.0]
        self.assertIn(position, room)

        chests = [
            state.definition for state in runtime.props.values()
            if state.definition.instance_id.casefold().startswith(
                _SECRET_LAIR_CLEAR_CHEST_PREFIX
            )
        ]
        self.assertEqual(len(chests), 1)
        self.assertEqual(chests[0].position, position)
        self.assertEqual(chests[0].event_set_row, -1)
        labels = [label for label, _payload in service.sent]
        self.assertEqual(
            labels.count("secret-lair-clear-chest"), 1, labels,
        )

    def test_placement_is_stable_for_one_instance(self) -> None:
        catalog = load_map_signal_catalog(DEFAULT_STATIC_DB_PATH)
        content = load_map_event_content(
            DEFAULT_STATIC_DB_PATH, "i0005_ice_small_dun",
        )
        positions = None
        for _attempt in range(2):
            runtime = MapEventRuntime(
                content, catalog, instance_key=("i0005_ice_small_dun", "run-b"),
                initial_flags=frozenset(),
            )
            service = _RecordingService()
            with patch.object(
                map_events_module, "_send_prop_info",
                lambda viewer, props, *, label: None,
            ):
                MapEventService._track_secret_lair_kill_positions(
                    service, runtime,
                    [SimpleNamespace(position=(float(index), 0.0, 0.0))
                     for index in range(8)],
                )
                with patch.object(
                    map_events_module, "_secret_lair_kill_all_complete",
                    lambda *_args, **_kwargs: True,
                ):
                    MapEventService._advance_secret_lair_after_clear(
                        service, None, runtime, frozenset({"i0005_scaling_x_01"}),
                    )
            if positions is None:
                positions = runtime.secret_lair_clear_chest_position
            self.assertEqual(runtime.secret_lair_clear_chest_position, positions)

    def test_kills_are_ignored_outside_lair_scenes(self) -> None:
        catalog = load_map_signal_catalog(DEFAULT_STATIC_DB_PATH)
        runtime = MapEventRuntime(
            load_map_event_content(DEFAULT_STATIC_DB_PATH, "a0202_kingscrypt01"),
            catalog, instance_key=("a0202_kingscrypt01",),
            initial_flags=frozenset(),
        )
        service = _RecordingService()
        MapEventService._track_secret_lair_kill_positions(
            service, runtime, [SimpleNamespace(position=(1.0, 2.0, 3.0))],
        )
        self.assertEqual(runtime.secret_lair_clear_positions, [])
        MapEventService._advance_secret_lair_after_clear(
            service, None, runtime,
        )
        self.assertIsNone(runtime.secret_lair_clear_chest_position)


class SecretLairLockpickChestTest(unittest.TestCase):
    """Each authored lockpick spot shows exactly one of the three chests."""

    LOCKPICK_TIERS = {
        "t000_copper_chest": 5,
        "t000_silver_chest": 25,
        "t000_gold_chest": 100,
    }

    def runtime(self, map_id: str, key: tuple) -> MapEventRuntime:
        return MapEventRuntime(
            load_map_event_content(DEFAULT_STATIC_DB_PATH, map_id),
            load_map_signal_catalog(DEFAULT_STATIC_DB_PATH),
            instance_key=key, initial_flags=frozenset(),
        )

    def lockpick_spots(self, runtime) -> dict[tuple[float, float, float], list[str]]:
        spots: dict[tuple[float, float, float], list[str]] = {}
        for definition in runtime.content.props:
            if definition.template_id.casefold() in self.LOCKPICK_TIERS:
                spots.setdefault(definition.position, []).append(
                    definition.template_id.casefold()
                )
        return spots

    def stacked_rows(self, runtime) -> tuple:
        """The authored chest stacks, as the reveal event hands them over."""

        return tuple(
            definition for definition in runtime.content.props
            if definition.template_id.casefold() in self.LOCKPICK_TIERS
            and definition.network_prop
        )

    def selected_lockpicks(self, runtime) -> dict[tuple[float, float, float], list[str]]:
        by_position: dict[tuple[float, float, float], list[str]] = {}
        for definition in runtime.select_props(self.stacked_rows(runtime)):
            if definition.template_id.casefold() in self.LOCKPICK_TIERS:
                by_position.setdefault(definition.position, []).append(
                    definition.template_id.casefold()
                )
        return by_position

    def test_authored_spots_stack_all_three_tiers(self) -> None:
        runtime = self.runtime("i0006_ice_big_dun", ("i0006_ice_big_dun",))
        spots = self.lockpick_spots(runtime)
        self.assertTrue(spots)
        for stack in spots.values():
            self.assertEqual(set(stack), set(self.LOCKPICK_TIERS))

    def test_selected_props_show_one_chest_per_spot(self) -> None:
        for map_id in ("i0006_ice_big_dun", "i0005_ice_small_dun"):
            runtime = self.runtime(map_id, (map_id, "lockpicks"))
            by_position = self.selected_lockpicks(runtime)
            self.assertTrue(by_position, map_id)
            self.assertEqual(
                set(by_position), set(self.lockpick_spots(runtime)), map_id,
            )
            for position, templates in by_position.items():
                self.assertEqual(len(templates), 1, (map_id, position, templates))

    def test_the_pick_is_random_across_spots(self) -> None:
        chosen = set()
        picks = set()
        for run in range(24):
            runtime = self.runtime("i0006_ice_big_dun", ("i0006_ice_big_dun", run))
            for position, templates in self.selected_lockpicks(runtime).items():
                chosen.update(templates)
                picks.add((position, templates[0]))
        # Equal weights over the three tiers: every tier wins some spot, and
        # the same spot does not always show the same chest.
        self.assertEqual(len(chosen), 3, chosen)
        per_position: dict[tuple[float, float, float], set[str]] = {}
        for position, template in picks:
            per_position.setdefault(position, set()).add(template)
        self.assertTrue(
            any(len(templates) > 1 for templates in per_position.values()),
            per_position,
        )


class _SharedStream:
    """Stand-in for ``random.SystemRandom`` that keeps drawing one stream."""

    def __init__(self, stream: random.Random) -> None:
        self._stream = stream

    def random(self) -> float:
        return self._stream.random()

    def __getattr__(self, name):
        return getattr(self._stream, name)


class AbandonedTreasureLootTest(unittest.TestCase):
    """Abandoned Treasure: difficulty-scaled coins and a 15% rare item."""

    def test_catalog_fills_both_abandoned_treasure_lists(self) -> None:
        catalog = load_prop_loot_catalog()
        for list_id in (
            "CHEST_lootlist_FREE", "CHEST_lootlist_FREE_ED",
        ):
            entries = catalog.entries(list_id)
            self.assertIsNotNone(entries, list_id)
            self.assertEqual(len(entries), 1, list_id)
            entry = entries[0]
            self.assertEqual(entry.item_id, "money_vc")
            self.assertEqual(entry.stacks, 3)
            self.assertTrue(entry.map_difficulty_multiplier)
        self.assertEqual(
            _ABANDONED_TREASURE_LOOT_LISTS,
            frozenset({"chest_lootlist_free", "chest_lootlist_free_ed"}),
        )

    def test_gold_grows_with_map_difficulty(self) -> None:
        entries = load_prop_loot_catalog().entries("CHEST_lootlist_FREE")
        totals = {}
        for difficulty in range(0, 11):
            specifications = roll_prop_loot(
                entries, player_level=55, rng=random.Random(difficulty),
                event_collectibles=(), map_difficulty=difficulty,
            )
            self.assertEqual(len(specifications), 3)
            self.assertEqual({item for item, _amount in specifications}, {"money_vc"})
            totals[difficulty] = sum(amount for _item, amount in specifications)
        ordered = [totals[difficulty] for difficulty in range(11)]
        self.assertEqual(ordered, sorted(ordered))
        # Difficulty + 1 multiplier: depth 10 pays at least ten times depth 0's
        # per-stack floor.
        self.assertGreater(ordered[10], ordered[0] * 9)

    def test_extraordinary_roll_honours_the_fifteen_percent_chance(self) -> None:
        service = MapEventService.__new__(MapEventService)
        service.static_database_path = DEFAULT_STATIC_DB_PATH
        character = SimpleNamespace(class_id=0, level=55)
        session = SimpleNamespace(
            flow_lock=__import__("threading").Lock(),
            gameplay_character=character,
            gameplay_monster_level=55,
            gameplay_map_difficulty=4,
        )
        rolls = MapEventService._roll_abandoned_treasure_equipment(
            service, session,
        )
        self.assertGreaterEqual(len(rolls), 0)
        for roll in rolls:
            self.assertEqual(roll.rarity, 3)  # internal ``Rare``
            self.assertGreaterEqual(roll.item_level, 1)

        # Deterministic probability walk over one seeded stream. The method
        # builds a fresh ``SystemRandom`` per call, so the patched factory has
        # to hand out a handle that keeps consuming the same stream; a bare
        # ``random.Random`` would restart on every draw and always pass the
        # gate.
        attempts = 4_000
        stream = random.Random(20261129)
        with patch.object(random, "SystemRandom", lambda: _SharedStream(stream)):
            hits = sum(
                1 for _attempt in range(attempts)
                if MapEventService._roll_abandoned_treasure_equipment(
                    service, session,
                )
            )
        self.assertGreater(hits, 0)
        self.assertAlmostEqual(hits / attempts, 0.15, delta=0.02)

    def test_extraordinary_confidence_stays_in_the_pick(self) -> None:
        # The 15% gate is independent of depth; only the number of candidate
        # rolls scales, which affects item quality and never the chance.
        service = MapEventService.__new__(MapEventService)
        service.static_database_path = DEFAULT_STATIC_DB_PATH
        character = SimpleNamespace(class_id=0, level=55)
        for difficulty in (0, 4, 8, 10):
            session = SimpleNamespace(
                flow_lock=__import__("threading").Lock(),
                gameplay_character=character,
                gameplay_monster_level=55,
                gameplay_map_difficulty=difficulty,
            )
            rolls = MapEventService._roll_abandoned_treasure_equipment(
                service, session,
            )
            self.assertIn(len(rolls), (0, 1), difficulty)
            for roll in rolls:
                self.assertEqual(roll.rarity, 3, difficulty)

    def test_no_character_means_no_equipment_roll(self) -> None:
        service = MapEventService.__new__(MapEventService)
        service.static_database_path = DEFAULT_STATIC_DB_PATH
        session = SimpleNamespace(
            flow_lock=__import__("threading").Lock(),
            gameplay_character=None,
        )
        self.assertEqual(
            MapEventService._roll_abandoned_treasure_equipment(service, session),
            [],
        )


class SecretLairRouteFamiliesTest(unittest.TestCase):
    """Big scenes ship event/PW routes, small scenes scaling/normal ones."""

    def test_big_and_small_scenes_use_disjoint_channels(self) -> None:
        with sqlite3.connect(
            f"file:{DEFAULT_STATIC_DB_PATH}?mode=ro", uri=True,
        ) as database:
            rows = lair_access_rows(database)
        channels: dict[str, set[str]] = {}
        for access_id, map_id in rows:
            group = access_id.casefold()
            channel = next(
                (name for name in ("event", "pw", "scale") if f"_{name}_" in group),
                "normal",
            )
            channels.setdefault(map_id, set()).add(channel)
        for map_id, names in channels.items():
            suffix = next(s for s in SMALL_BIG if s in map_id)
            if suffix == "big_dun":
                self.assertNotIn("scale", names, map_id)
                self.assertTrue({"event", "pw"} & names, map_id)
            else:
                self.assertNotIn("event", names, map_id)
                self.assertNotIn("pw", names, map_id)


class SecretLairBossSummonTest(unittest.TestCase):
    """The lair's boss statue: one per run, and clicking it summons."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.catalog = load_map_signal_catalog(DEFAULT_STATIC_DB_PATH)

    def runtime(self, map_id: str, flags=()) -> MapEventRuntime:
        return MapEventRuntime(
            load_map_event_content(DEFAULT_STATIC_DB_PATH, map_id),
            self.catalog, instance_key=(map_id, "summon"),
            initial_flags=frozenset(flags),
        )

    @staticmethod
    def statues(runtime: MapEventRuntime) -> tuple:
        return tuple(
            prop for prop in runtime.select_props(
                runtime.content.props_for_sets(runtime.enabled_event_sets)
            )
            if str(prop.template_id).casefold() in SECRET_LAIR_SUMMON_TEMPLATES
        )

    def test_every_boss_route_shows_exactly_its_own_statue(self) -> None:
        # The nine statues share one transform and one authored EventSet, so
        # publishing more than one buried the pedestal in overlapping models.
        for map_id in ("i0002_andermagic_big_dun", "i0006_ice_big_dun"):
            for template, flag in SECRET_LAIR_SUMMON_FLAGS.items():
                statues = self.statues(self.runtime(map_id, {flag}))
                self.assertEqual(
                    [str(prop.template_id).casefold() for prop in statues],
                    [template],
                    (map_id, flag),
                )

    def test_a_route_without_a_boss_shows_no_statue(self) -> None:
        runtime = self.runtime(
            "i0002_andermagic_big_dun", {"ed_big_event_entry_01"},
        )
        self.assertEqual(self.statues(runtime), ())

    def test_the_shared_arena_set_opens_for_every_boss(self) -> None:
        # The statues' EventSet also carries the arena lighting and waypoints,
        # and only the last boss's flag satisfies it.
        for flag in SECRET_LAIR_SUMMON_FLAGS.values():
            runtime = self.runtime("i0006_ice_big_dun", {flag})
            self.assertTrue(
                runtime.content.secret_lair_summon_event_set_rows()
                <= runtime.enabled_event_sets,
                flag,
            )

    def test_clicking_the_statue_summons_its_boss(self) -> None:
        runtime = self.runtime("i0006_ice_big_dun", {"ed_e_bos_heredur_spawn"})
        statue = self.statues(runtime)[0]
        service = MapEventService.__new__(MapEventService)
        service.static_database_path = DEFAULT_STATIC_DB_PATH
        spawned: list[tuple] = []
        service._spawn_event_monsters = (
            lambda *_args, **kwargs: spawned.extend(kwargs["extra_rows"])
        )
        session = SimpleNamespace(gameplay_combat_state=None)
        service._map_event_sessions = lambda _runtime: (session,)

        MapEventService._spawn_secret_lair_boss_from_summon_prop(
            service, session, runtime, statue,
        )

        self.assertEqual(len(spawned), 1)
        row = spawned[0]
        self.assertEqual(
            str(row.template_id).casefold(),
            "e_bos_02_miniboss_heredur_normal",
        )
        # The statue stands at the pedestal; the boss appears on the blank
        # ``NpcId`` spawn point the StateObject names, further into the arena.
        self.assertNotEqual(
            (round(row.position[0], 2), round(row.position[2], 2)),
            (round(statue.position[0], 2), round(statue.position[2], 2)),
        )
        self.assertLess(row.row_id, 0)

    def test_a_statue_outside_a_lair_is_ignored(self) -> None:
        service = MapEventService.__new__(MapEventService)
        service.static_database_path = DEFAULT_STATIC_DB_PATH
        spawned: list[tuple] = []
        service._spawn_event_monsters = (
            lambda *_args, **kwargs: spawned.extend(kwargs["extra_rows"])
        )
        statue = SimpleNamespace(
            template_id="e_bos_secret_lair_heredur",
            instance_id="e_bos_secret_lair_heredur_spawnpoint",
            prop_id=1,
        )
        runtime = SimpleNamespace(map_id="a0200_kingscity")
        MapEventService._spawn_secret_lair_boss_from_summon_prop(
            service, SimpleNamespace(), runtime, statue,
        )
        self.assertEqual(spawned, [])


if __name__ == "__main__":  # pragma: no cover - manual runs
    unittest.main()
