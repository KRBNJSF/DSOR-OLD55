"""Mana potions must restore the class resource, instantly and over time.

Retail items restore ``CurrSkillResource`` either in their StartModifiers
(restore lotions) or once per second in their TickModifiers (regeneration and
combined potions). The inventory-use path used to apply only health, so the
resource gauge never moved.
"""

from pathlib import Path
from threading import RLock
from types import SimpleNamespace

from dso_server.protocol.consumable_protocol import load_consumable_catalog
from dso_server.protocol.gameplay_protocol import (
    decode_actor_stats_update_batch,
)
from dso_server.services import character_server  # noqa: F401  (binds facade)
from dso_server.services.consumables import ConsumableService


STATIC_DB = Path(__file__).resolve().parents[1] / "data" / "db" / "static.db4"


class FakeCombat:
    def __init__(self, current, maximum, health):
        self.lock = RLock()
        self.player_resource = {1: [current, maximum]}
        self.player_health = {1: [health]}
        self.last_player_resource_change_at = {}
        self.last_player_resource_regeneration_at = {}


class FakeTimer:
    def __init__(self, delay, callback, args):
        self.delay = delay
        self.callback = callback
        self.args = args
        self.daemon = False
        self.started = False

    def start(self):
        self.started = True

    def cancel(self):
        pass


def make_session(combat, *, generation=7):
    sent = []

    def send_reliable_ordered(packet, *, track, label):
        sent.append((packet, label))

    session = SimpleNamespace(
        flow_lock=RLock(),
        gameplay_combat_state=combat,
        gameplay_inventory=SimpleNamespace(
            secondary_resource=float(combat.player_resource[1][0]),
            health_points=float(combat.player_health[1][0]),
        ),
        gameplay_character=SimpleNamespace(character_id=1),
        gameplay_remote_actor_id=1,
        gameplay_chase_generation=generation,
        gameplay_timed_status_effect_expiries={},
        gameplay_runtime_status_effects={},
        gameplay_persistent_status_effects={},
        gameplay_projectile_timers={},
        connected=True,
        send_reliable_ordered=send_reliable_ordered,
    )
    deadline_timers = []

    def gameplay_deadline_timer(delay, callback, args):
        timer = FakeTimer(delay, callback, args)
        deadline_timers.append(timer)
        return timer

    session.gameplay_deadline_timer = gameplay_deadline_timer
    return session, sent, deadline_timers


def catalog():
    return load_consumable_catalog(STATIC_DB)


def test_restore_potion_applies_start_modifiers_immediately():
    definition = catalog().definition("potion_resource_restore_rarity_03")
    assert definition.periodic_resource is False
    combat = FakeCombat(current=20.0, maximum=100.0, health=500.0)
    session, sent, _timers = make_session(combat)

    ConsumableService._apply_consumable_resource(
        session,
        definition.start_modifiers,
        definition.values,
        label="consumable-resource-immediate",
    )

    assert combat.player_resource[1][0] == 100.0
    assert session.gameplay_inventory.secondary_resource == 100.0
    value, actor_id = decode_actor_stats_update_batch(*sent[0][0])
    assert actor_id == 1
    assert value.stat_id == 500
    assert value.value == 100.0


def test_universal_lotion_fills_the_whole_pool():
    definition = catalog().definition("potion_univ_mana_restore")
    assert definition.periodic_resource is False
    combat = FakeCombat(current=5.0, maximum=80.0, health=500.0)
    session, _sent, _timers = make_session(combat)

    ConsumableService._apply_consumable_resource(
        session,
        definition.start_modifiers,
        definition.values,
        label="consumable-resource-immediate",
    )

    assert combat.player_resource[1][0] == 80.0


def test_regeneration_potion_ticks_the_resource_each_second():
    definition = catalog().definition("potion_resource_regeneration_rarity_03")
    assert definition.periodic_resource is True
    assert definition.duration_ticks == 250
    combat = FakeCombat(current=0.0, maximum=100.0, health=500.0)
    session, sent, _timers = make_session(combat)

    for _ in range(10):
        ConsumableService._apply_consumable_resource(
            session,
            definition.tick_modifiers,
            definition.values,
            label="consumable-resource-tick",
        )

    assert combat.player_resource[1][0] == 100.0
    assert session.gameplay_inventory.secondary_resource == 100.0
    assert len(sent) == 10
    assert {label for _packet, label in sent} == {"consumable-resource-tick"}


def test_regeneration_schedules_one_tick_per_second():
    definition = catalog().definition("potion_resource_regeneration_rarity_03")
    combat = FakeCombat(current=0.0, maximum=100.0, health=500.0)
    session, _sent, timers = make_session(combat)

    ConsumableService._schedule_consumable_timers(
        session, 41, definition, database_path=STATIC_DB
    )

    resource_key = ("consumable-resource-tick", 41)
    assert resource_key in session.gameplay_projectile_timers
    timer = session.gameplay_projectile_timers[resource_key]
    assert timer.delay == definition.tick_interval_seconds
    assert timer.callback == ConsumableService._tick_consumable_resource
    assert timer.args[3] == 41
    assert timer.args[5] == 10
    assert timer.started is True


def test_restore_potion_does_not_schedule_periodic_ticks():
    definition = catalog().definition("potion_resource_restore_rarity_03")
    combat = FakeCombat(current=20.0, maximum=100.0, health=500.0)
    session, _sent, _timers = make_session(combat)

    ConsumableService._schedule_consumable_timers(
        session, 42, definition, database_path=STATIC_DB
    )

    assert ("consumable-resource-tick", 42) not in (
        session.gameplay_projectile_timers
    )
