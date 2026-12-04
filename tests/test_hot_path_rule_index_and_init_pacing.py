"""Regression guards for two measured hot-path optimizations.

1. ``collect_trigger_rules`` ran on every hit and every kill and rescanned the
   whole equipped actor-rule list for every ``add`` rule, so it was quadratic
   in that count (6.3 ms per call at 240 modifiers). It is now indexed; the
   merged metadata must stay byte-identical.
2. The ~220 KB initialization batch used to be handed to the socket as one
   burst (``reliable backlog entered backpressure at 189 pending``). It is now
   paced per fragment, which must stay switchable from the environment.
"""

from __future__ import annotations

import os
import random
import unittest
from types import SimpleNamespace
from unittest.mock import Mock

from dso_server.gameplay.item_set_procs import (
    SUPPORTED_TRIGGERS,
    SetTriggerRule,
    collect_trigger_rules,
)
from dso_server.protocol.item_set_protocol import ItemSetModifier
from dso_server.services.player_init_world import (
    _INIT_PACE_DEFAULT_KBPS,
    _INIT_PACE_ENV,
    _initialization_pace_seconds,
)


def _reference_collect(evaluation):
    """The pre-optimization implementation, kept as the oracle."""

    rules: list[SetTriggerRule] = []
    modifiers = tuple(getattr(evaluation, "actor_effect_rules", ()) or ())
    for modifier in modifiers:
        if not modifier.actor_operation.casefold().startswith("add"):
            continue
        metadata = dict(modifier.metadata)
        for upgrade in modifiers:
            if (
                upgrade.actor_operation.casefold().startswith("mod")
                and upgrade.actor_effect_id.casefold()
                == modifier.actor_effect_id.casefold()
                and (
                    not upgrade.source_set_id
                    or not modifier.source_set_id
                    or upgrade.source_set_id == modifier.source_set_id
                )
            ):
                metadata.update(upgrade.metadata)
        trigger = metadata.get("on", "").strip().casefold()
        trigger = {"skillhitblocked": "hitblocked"}.get(trigger, trigger)
        if trigger not in SUPPORTED_TRIGGERS:
            continue
        resource_id = modifier.actor_effect_id
        if not resource_id or resource_id == "empty_effect":
            continue
        try:
            chance = max(0.0, min(1.0, float(metadata.get("c", "1"))))
        except ValueError:
            chance = 0.0
        rules.append(
            SetTriggerRule(
                trigger=trigger,
                resource_id=resource_id,
                chance=chance,
                label=modifier.label,
                operation=modifier.actor_operation,
                options=tuple(
                    f"{key}:{value}" for key, value in metadata.items()
                    if key != "c"
                ),
                source_set_id=modifier.source_set_id,
            )
        )
    return tuple(rules)


class CollectTriggerRulesParityTests(unittest.TestCase):
    _OPERATIONS = ("addUE", "modUE", "addVE", "modVE", "addle", "modLE")
    _TRIGGERS = ("ON:kill", "ON:hit", "ON:HitBlocked", "ON:nohealth", "ON:bogus", "")

    def _random_evaluation(self, rnd):
        rules = []
        for index in range(rnd.randrange(0, 26)):
            rules.append(ItemSetModifier(
                kind="ActorStatusEffect",
                arguments=(
                    rnd.choice(self._OPERATIONS),
                    f"effect_{rnd.randrange(5)}",
                    rnd.choice(self._TRIGGERS),
                    f"C:{rnd.choice(['0.25', '1', '0', '2', 'x'])}",
                    f"D:{rnd.randrange(1, 30)}",
                ),
                label=f"label{index}",
                raw="",
                source_set_id=rnd.choice(["", "s1", "s2"]),
            ))
        return SimpleNamespace(actor_effect_rules=tuple(rules))

    def test_indexed_merge_matches_the_reference_implementation(self):
        rnd = random.Random(20261204)
        for _ in range(400):
            evaluation = self._random_evaluation(rnd)
            self.assertEqual(
                _reference_collect(evaluation),
                collect_trigger_rules(evaluation),
            )

    def test_empty_evaluation_returns_no_rules(self):
        self.assertEqual(collect_trigger_rules(None), ())
        self.assertEqual(
            collect_trigger_rules(SimpleNamespace(actor_effect_rules=())), ()
        )

    def test_upgrade_order_survives_bucketing(self):
        # Two upgrades of the same effect: the later one must still win, and
        # an upgrade from another set must not leak into this rule.
        modifiers = (
            ItemSetModifier("ActorStatusEffect",
                            ("addUE", "effect_x", "ON:kill", "C:0.5"),
                            "base", "", "s1"),
            ItemSetModifier("ActorStatusEffect",
                            ("modUE", "effect_x", "$1:3"),
                            "first", "", "s1"),
            ItemSetModifier("ActorStatusEffect",
                            ("modUE", "effect_x", "$1:9"),
                            "second", "", "s1"),
            ItemSetModifier("ActorStatusEffect",
                            ("modUE", "effect_x", "$1:99"),
                            "other-set", "", "s2"),
        )
        rules = collect_trigger_rules(
            SimpleNamespace(actor_effect_rules=modifiers)
        )
        self.assertEqual(len(rules), 1)
        self.assertEqual(rules[0].chance, 0.5)
        self.assertIn("$1:9", rules[0].options)
        self.assertNotIn("$1:99", rules[0].options)


class InitializationPacingTests(unittest.TestCase):
    """Pacing is an opt-in A/B switch; the default is the single burst.

    A 2026-12-04 measurement showed the paced batch keeps ~185 entries in the
    pending table for the whole pacing window (recovery 0.019 s -> 0.574 s,
    peak 189 -> 314, max_ack 42.7 -> 81.7 ms), so it must stay off unless an
    operator asks for it.
    """

    def setUp(self):
        self._saved = os.environ.pop(_INIT_PACE_ENV, None)

    def tearDown(self):
        os.environ.pop(_INIT_PACE_ENV, None)
        if self._saved is not None:
            os.environ[_INIT_PACE_ENV] = self._saved

    def test_default_is_the_single_burst(self):
        self.assertEqual(_INIT_PACE_DEFAULT_KBPS, 0.0)
        self.assertEqual(_initialization_pace_seconds(), 0.0)

    def test_zero_disables_pacing(self):
        os.environ[_INIT_PACE_ENV] = "0"
        self.assertEqual(_initialization_pace_seconds(), 0.0)

    def test_opt_in_budget_spaces_fragments(self):
        os.environ[_INIT_PACE_ENV] = "384"
        pace = _initialization_pace_seconds()
        self.assertAlmostEqual(pace, 1208 / (384 * 1024.0))
        self.assertGreater(pace, 0.003)

    def test_larger_budget_sends_faster(self):
        os.environ[_INIT_PACE_ENV] = "768"
        fast = _initialization_pace_seconds()
        os.environ[_INIT_PACE_ENV] = "192"
        slow = _initialization_pace_seconds()
        self.assertLess(fast, slow)

    def test_garbage_falls_back_to_the_default(self):
        os.environ[_INIT_PACE_ENV] = "not-a-number"
        self.assertEqual(_initialization_pace_seconds(), 0.0)


class InitializationPacingWiringTests(unittest.TestCase):
    def _dispatch(self, outbound_sender):
        from unittest.mock import patch

        from dso_server.services.player_init_world import (
            PlayerInitializationWorldService,
        )

        session = SimpleNamespace(
            outbound_sender=outbound_sender,
            send_reliable_ordered_split=Mock(),
            send_reliable_ordered=Mock(),
        )
        with patch(
            "dso_server.services.player_init_world."
            "encode_player_init_prefix",
            return_value=(b"batch", 40),
        ):
            PlayerInitializationWorldService._send_initialization_commands(
                Mock(), session, (),
            )
        return session.send_reliable_ordered_split.call_args

    def test_split_is_paced_only_when_an_operator_opts_in(self):
        os.environ[_INIT_PACE_ENV] = "384"
        try:
            call = self._dispatch(object())
        finally:
            os.environ.pop(_INIT_PACE_ENV, None)
        self.assertEqual(
            call.kwargs.get("label_prefix"),
            "local-player-initialization-split",
        )
        self.assertGreater(call.kwargs.get("pace_seconds", 0.0), 0.0)

    def test_split_keeps_its_burst_without_an_outbound_sender(self):
        call = self._dispatch(None)
        self.assertEqual(call.kwargs.get("pace_seconds", 0.0), 0.0)


if __name__ == "__main__":
    unittest.main()


class InitializationCostReportingTests(unittest.TestCase):
    """A slow map entry must say so, and profile itself when it is bad enough."""

    def _report(self, elapsed, phases=None):
        import contextlib
        import io
        from unittest.mock import patch

        from dso_server.services.player_initialization import (
            PlayerInitializationService,
        )

        session = SimpleNamespace(gameplay_map="pw000_hub")
        out = io.StringIO()
        with patch(
            "dso_server.runtime.hotspot_sampler.trigger"
        ) as trigger, contextlib.redirect_stdout(out):
            PlayerInitializationService._report_initialization_cost(
                Mock(), session, elapsed, scheduled=True, phases=phases,
            )
        return out.getvalue(), trigger

    def test_fast_entry_stays_silent(self):
        text, trigger = self._report(0.09)
        self.assertEqual(text, "")
        trigger.assert_not_called()

    def test_slow_entry_is_logged(self):
        text, trigger = self._report(0.40)
        self.assertIn("[Init] 'pw000_hub' initialization took 400ms", text)
        trigger.assert_not_called()

    def test_phase_breakdown_is_reported(self):
        """The 2243 ms hub entry left 1035 ms unaccounted for without this."""

        text, _ = self._report(
            2.243, phases={"world": 1.310, "build": 0.620, "send": 0.048},
        )
        self.assertIn("initialization took 2243ms", text)
        self.assertIn("world=1310ms", text)
        self.assertIn("build=620ms", text)
        self.assertIn("send=48ms", text)

    def test_timed_phase_records_and_returns(self):
        from dso_server.services.player_initialization import (
            PlayerInitializationService,
        )

        phases: dict = {}
        self.assertEqual(
            PlayerInitializationService._timed_phase(
                phases, "probe", lambda: 42,
            ),
            42,
        )
        self.assertIn("probe", phases)

    def test_timed_phase_records_when_the_call_raises(self):
        from dso_server.services.player_initialization import (
            PlayerInitializationService,
        )

        phases: dict = {}
        with self.assertRaises(ValueError):
            PlayerInitializationService._timed_phase(
                phases, "probe", lambda: (_ for _ in ()).throw(ValueError()),
            )
        self.assertIn("probe", phases)

    def test_timed_phase_is_a_passthrough_without_a_marker(self):
        from dso_server.services.player_initialization import (
            PlayerInitializationService,
        )

        self.assertEqual(
            PlayerInitializationService._timed_phase(None, "probe", lambda: 7),
            7,
        )

    def test_very_slow_entry_starts_the_sampler(self):
        text, trigger = self._report(2.40)
        self.assertIn("2400ms", text)
        trigger.assert_called_once()
        self.assertIn("slow player initialization", trigger.call_args.args[0])

    def test_build_sub_phases_are_reported_after_their_parent(self):
        """``build`` was 1335 ms of a 2564 ms hub entry with no split at all."""

        phases: dict = {"world": 0.127, "build": 1.335, "send": 0.058}
        phases["build.decorate"] = 0.900
        phases["build.assemble"] = 0.002
        text, _ = self._report(2.564, phases=phases)
        self.assertLess(
            text.index("build=1335ms"), text.index("build.decorate=900ms"),
        )
        self.assertIn("build.assemble=2ms", text)


class PhaseCostTests(unittest.TestCase):
    """Wall time alone cannot tell a busy phase from a starved one."""

    def test_timed_phase_carries_the_thread_cpu_it_used(self):
        from dso_server.services.player_initialization import (
            PlayerInitializationService,
        )

        phases: dict = {}
        PlayerInitializationService._timed_phase(
            phases, "probe", lambda: sum(range(200000)),
        )
        cost = phases["probe"]
        self.assertIsInstance(cost, float)
        self.assertIsNotNone(getattr(cost, "cpu", None))
        self.assertGreaterEqual(cost, 0.0)
        self.assertGreaterEqual(cost.cpu, 0.0)

    def test_arithmetic_on_a_phase_cost_still_works(self):
        """The report formats ``value * 1000.0``; that must not change."""

        from dso_server.services.player_initialization import _PhaseCost

        cost = _PhaseCost(1.335)
        cost.cpu = 0.095
        self.assertEqual(f"{cost * 1000.0:.0f}ms", "1335ms")

    def test_a_busy_phase_prints_no_cpu(self):
        from dso_server.services.player_initialization import (
            _PhaseCost,
            _format_phase_cost,
        )

        cost = _PhaseCost(0.400)
        cost.cpu = 0.390
        self.assertEqual(_format_phase_cost("build", cost), "build=400ms")

    def test_a_starved_phase_prints_its_cpu(self):
        """1335 ms wall / 95 ms CPU means it waited, it did not work."""

        from dso_server.services.player_initialization import (
            _PhaseCost,
            _format_phase_cost,
        )

        cost = _PhaseCost(1.335)
        cost.cpu = 0.095
        self.assertEqual(
            _format_phase_cost("build", cost), "build=1335ms/cpu=95ms",
        )

    def test_short_phases_never_print_cpu(self):
        """Sub-50 ms noise must not clutter every entry line."""

        from dso_server.services.player_initialization import (
            _PhaseCost,
            _format_phase_cost,
        )

        cost = _PhaseCost(0.010)
        cost.cpu = 0.001
        self.assertEqual(_format_phase_cost("send", cost), "send=10ms")

    def test_a_plain_float_is_still_formatted(self):
        from dso_server.services.player_initialization import (
            _format_phase_cost,
        )

        self.assertEqual(_format_phase_cost("world", 0.127), "world=127ms")


class BuildPhaseSplitTests(unittest.TestCase):
    """`build` was 1335 ms of a hub entry and no log line said which step owned it."""

    def _build(self, phases):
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
        self.addCleanup(case.doCleanups)
        server = character_server(case, (character_profile(52, "PhasePlayer"),))
        session = _session(50995, 52, "PhasePlayer")
        session.gameplay_character = server.character_selection.active_character
        state = server._resolve_initialization_character(session)
        server._resolve_initialization_inventory(state)
        server._encode_initialization_new_player(state)
        server._resolve_initialization_talents(state)
        server._resolve_initialization_persistent_effects(session, state)
        server._resolve_initialization_vitals(state)
        server._apply_initialization_state(session, state)
        world = PlayerInitializationWorld(
            (), ExitInfo(()), None, None, (), None, frozenset(),
        )
        return server._build_initialization_commands(
            session, state, world, phases=phases,
        )

    def test_every_catalog_step_is_timed(self):
        phases: dict = {}
        self._build(phases)
        for label in (
            "decorate", "questlog", "chapter", "challenge", "skins",
            "offers", "skillbook", "quickbar", "stickers", "mounts",
            "achievements", "assemble", "obstacles",
        ):
            self.assertIn(label, phases)

    def test_without_a_marker_the_build_is_unchanged(self):
        """Passing ``phases`` must not change the commands that are built.

        The batch embeds server timestamps, so compare the topology instead of
        the objects: same count, same command ids, same actor binding.
        """

        timed: dict = {}
        marked = self._build(timed)
        plain = self._build(None)
        self.assertEqual(len(marked), len(plain))
        self.assertEqual(
            [command.command_id for command in marked],
            [command.command_id for command in plain],
        )
        self.assertEqual(
            [command.actor_id for command in marked],
            [command.actor_id for command in plain],
        )
