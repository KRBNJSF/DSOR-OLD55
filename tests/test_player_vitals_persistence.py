"""A saved inventory must never hold a current health above its maximum.

The combat pool can keep a current above its maximum until the next reconcile
(a buff expires, equipment lowers the maximum). Persisting that pair made the
next initialization report `persisted_current=155402` against a 155401 maximum.
"""
import threading
from types import SimpleNamespace

from dso_server.services.player_persistence import PlayerPersistenceService


def _session(current, maximum):
    combat = SimpleNamespace(
        lock=threading.RLock(),
        player_actor_id=132040,
        player_health={132040: [current, maximum]},
    )
    inventory = SimpleNamespace(health_points=0.0)
    return SimpleNamespace(
        gameplay_inventory=inventory,
        gameplay_combat_state=combat,
        gameplay_character=SimpleNamespace(character_id=200000014),
        gameplay_presence_callback=None,
        gameplay_remote_actor_id=132040,
        flow_lock=threading.RLock(),
    )


def test_saved_health_is_clamped_to_the_pool_maximum():
    session = _session(current=155402, maximum=155401)

    PlayerPersistenceService._sync_inventory_live_health(session)

    assert session.gameplay_inventory.health_points == 155401


def test_saved_health_keeps_a_wounded_value():
    session = _session(current=90000, maximum=155401)

    PlayerPersistenceService._sync_inventory_live_health(session)

    assert session.gameplay_inventory.health_points == 90000
