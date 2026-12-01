"""The world-item serialization lock must never park the movement path.

``_handle_gameplay_move`` reconciles world-item visibility on every MoveCommand.
That reconcile shares one session lock with world-item pickup, whose holder may
be running persistence, a presence callback or a slow send. When the wait was
unbounded the ingress worker parked inside ``with pickup_lock`` for as long as
the holder needed, and every later move, pickup and skill command queued behind
it -- the client simply stopped updating.
"""

from __future__ import annotations

from contextlib import redirect_stdout
import io
import threading
import time
from types import SimpleNamespace

import pytest

from dso_server.services.base import CharacterService
from dso_server.services.character_server import CharacterServer


class _Session:
    def __init__(self) -> None:
        self.addr = ("127.0.0.1", 50000)
        self.flow_lock = threading.RLock()
        self.gameplay_world_loot_pickup_lock = threading.RLock()
        self.gameplay_world_loot = {}
        self.gameplay_announced_world_item_ids = set()
        self.gameplay_monster_encounter = None
        self.gameplay_last_move = None
        self.sent = []

    def reliable_backlog_size(self) -> int:
        return 0

    def send_reliable_ordered(self, payload, *, track=False, label=""):
        self.sent.append(label)


class _HeldElsewhere:
    """Hold the session's world-item lock from a different thread."""

    def __init__(self, session, label: str = "holder-pickup") -> None:
        self._session = session
        self._label = label
        self._acquired = threading.Event()
        self._release = threading.Event()
        self.thread = threading.Thread(
            target=self._run, name="world-item-holder", daemon=True,
        )

    def _run(self) -> None:
        with CharacterService._world_loot_lock_section(
            self._session, label=self._label, wait_seconds=0.2,
        ) as locked:
            assert locked
            self._acquired.set()
            self._release.wait(10.0)

    def __enter__(self):
        self.thread.start()
        assert self._acquired.wait(5.0), "holder never acquired the lock"
        return self

    def __exit__(self, *_exc) -> None:
        self._release.set()
        self.thread.join(5.0)


def _run_with_deadline(target, seconds: float = 5.0):
    """Run ``target`` on a worker thread; a deadlock fails instead of hanging."""

    result = {}

    def _worker():
        try:
            result["value"] = target()
        except BaseException as exc:  # noqa: BLE001 - surfaced below
            result["error"] = exc

    thread = threading.Thread(target=_worker, daemon=True)
    thread.start()
    thread.join(seconds)
    assert not thread.is_alive(), "call deadlocked"
    if "error" in result:
        raise result["error"]
    return result.get("value")


def test_movement_reconcile_skips_a_busy_world_item_lock():
    """A held lock must cost one short wait, never an unbounded stall."""

    session = _Session()
    output = io.StringIO()
    with _HeldElsewhere(session):
        started = time.perf_counter()
        with redirect_stdout(output):
            result = CharacterService._reconcile_world_loot_visibility(
                session, (0.0, 0.0, 0.0),
            )
        elapsed = time.perf_counter() - started

    assert result == ((), ())
    assert elapsed < 1.0, f"movement reconcile waited {elapsed:.2f}s"
    assert session.gameplay_world_loot_lock_skips == 1
    warning = output.getvalue()
    assert "world-item lock busy" in warning
    # The diagnostic has to name the holder; a plain RLock cannot.
    assert "world-item-holder" in warning
    assert "world-item lock holder stack" in warning


def test_free_world_item_lock_still_reconciles():
    session = _Session()
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(
            CharacterServer,
            "_reconcile_world_loot_visibility_serialized",
            lambda s, wire_position=None, *, label="": ((7,), (8,)),
        )
        result = CharacterService._reconcile_world_loot_visibility(
            session, (0.0, 0.0, 0.0),
        )

    assert result == ((7,), (8,))
    assert getattr(session, "gameplay_world_loot_lock_skips", 0) == 0


def test_reentry_from_a_callback_does_not_deadlock():
    """A presence/quest callback inside the section may re-enter the reconcile."""

    session = _Session()
    depth = []

    def serialized(s, wire_position=None, *, label=""):
        if not depth:
            depth.append(label)
            CharacterService._reconcile_world_loot_visibility(s)
        return ((), ())

    def body():
        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(
                CharacterServer,
                "_reconcile_world_loot_visibility_serialized",
                serialized,
            )
            return CharacterService._reconcile_world_loot_visibility(session)

    assert _run_with_deadline(body) == ((), ())
    assert depth == ["world-loot-vicinity"]
    # The outer section still released the lock after the nested call.
    assert session.gameplay_world_loot_pickup_lock.acquire(blocking=False)
    session.gameplay_world_loot_pickup_lock.release()
    assert session.gameplay_world_loot_lock_owner.ident is None


def test_auto_pickup_leaves_the_drop_on_the_ground_when_the_lock_is_busy():
    session = _Session()
    drop = SimpleNamespace(
        item=SimpleNamespace(item_id=41, template_id="", amount=1),
        quest_id="",
        quest_collect_id="",
    )
    session.gameplay_world_loot[41] = drop

    with _HeldElsewhere(session):
        with redirect_stdout(io.StringIO()):
            picked = CharacterService._pickup_world_item(
                session, 41, automatic=True,
            )

    assert picked is False
    assert session.gameplay_world_loot[41] is drop


def test_pickup_persists_only_after_the_world_item_lock_is_released():
    """Persistence must not extend the lock that movement needs."""

    session = _Session()
    drop = SimpleNamespace(
        item=SimpleNamespace(item_id=42, template_id="", amount=1),
        quest_id="",
        quest_collect_id="",
    )
    session.gameplay_world_loot[42] = drop
    saved = []
    published = []
    lock_free_during_save = []

    def request_save(s, reason, *, flush=False):
        lock = s.gameplay_world_loot_pickup_lock
        acquired = lock.acquire(blocking=False)
        lock_free_during_save.append(acquired)
        if acquired:
            lock.release()
        saved.append(reason)
        return True

    session.gameplay_presence_callback = (
        lambda s, event: published.append(event)
    )
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(
            CharacterServer,
            "_pickup_world_item_serialized",
            lambda s, item_id, automatic: (True, True),
        )
        patch.setattr(CharacterServer, "_request_account_save", request_save)
        picked = CharacterService._pickup_world_item(
            session, 42, automatic=False,
        )

    assert picked is True
    assert saved == ["world loot pickup"]
    assert lock_free_during_save == [True]
    assert published[0] == ("world_loot_picked", 42)
