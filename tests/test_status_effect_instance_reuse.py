"""A player-owned effect is replaced, not stacked, whatever actor id it carries.

Permanent item-set and talent buffs are stamped with the character's *map*
actor id (``field_20``), while the skill path stamps ``LOCAL_PLAYER_ACTOR_ID``.
The "is this effect already running" lookup only accepted the local sentinel,
so every re-application of a map-actor-id buff created a fresh instance and
left the previous one alive. A stress test then accumulated hundreds of live
copies, and each kill re-announced all of them: the log shows one
``item-set-kill`` message of 6899 bytes split into 6 reliable-ordered
datagrams, which head-of-line blocks every later frame.

The saved state of a live character shows the accumulation directly: one
effect id held ten entries differing only in ``field_04``.
"""

from dataclasses import replace
import sqlite3

import pytest
from unittest.mock import Mock

from dso_server.gameplay.local_combat_state import LocalCombatState
from dso_server.paths import DEFAULT_STATIC_DB_PATH
from dso_server.protocol.gameplay_commands import LOCAL_PLAYER_ACTOR_ID
from dso_server.protocol.gameplay_protocol import (
    StatusEffectEntry, decode_status_effect_command_batch,
)
from dso_server.runtime.transport import Session
from dso_server.services import character_server  # noqa: F401  (binds the facade)
from dso_server.services.base import CharacterService

_MAP_ACTOR_ID = 132049


def _definition(encoded: str):
    with sqlite3.connect(
            DEFAULT_STATIC_DB_PATH.resolve().as_uri() + "?mode=ro", uri=True) as db:
        return LocalCombatState._load_victim_status_effects(db, encoded)[0]


def _permanent(encoded: str):
    """A definition on the native-permanent branch of the send path."""

    return replace(
        _definition(encoded),
        duration_ticks=0,
        item_set_program=True,
        persistent=True,
    )


def _session(*, map_actor_id: int | None = _MAP_ACTOR_ID) -> Session:
    session = Session(("127.0.0.1", 47802), Mock())
    sent: list = []

    def _record(payload, track=True, label="reliable", **kwargs):
        body, bit_length = payload
        try:
            sent.append(decode_status_effect_command_batch(body, bit_length))
        except ValueError:
            sent.append(None)
        return body

    session.send_reliable_ordered = _record
    session.sent_batches = sent
    session.gameplay_remote_actor_id = map_actor_id
    return session


def _seed_running(session: Session, definition, *, instance_id: int) -> StatusEffectEntry:
    """A live instance stamped with the map actor id, as talents write it."""

    entry = StatusEffectEntry(
        effect_id=int(definition.effect_id),
        field_04=int(instance_id),
        field_0c=0,
        field_14=25,
        field_08=0,
        field_18=0,
        field_10=0,
        field_1c=55,
        field_20=int(_MAP_ACTOR_ID),
        field_25=False,
        field_26=False,
        field_39=True,
        has_details=True,
    )
    session.gameplay_runtime_status_effects[int(instance_id)] = (entry, None)
    return entry


def _live_instances(session: Session, effect_id: int) -> list[int]:
    return [
        instance_id
        for instance_id, (entry, _expiry)
        in session.gameplay_runtime_status_effects.items()
        if int(entry.effect_id) == int(effect_id)
    ]


def test_reapplying_a_map_actor_buff_replaces_the_live_instance():
    definition = _permanent("item_e_dragan_block_proc,C:1.0,D:0")
    session = _session()
    _seed_running(session, definition, instance_id=900001)

    CharacterService._send_player_skill_status_effects(
        session, (definition,), server_tick=25, label="item-set-kill",
    )

    assert _live_instances(session, definition.effect_id) == [
        instance_id
        for instance_id in session.gameplay_runtime_status_effects
        if instance_id != 900001
    ], "the seeded instance must be replaced, not duplicated"
    assert 900001 not in session.gameplay_runtime_status_effects


def test_repeated_kills_do_not_grow_the_live_instance_set():
    definition = _permanent("item_e_dragan_block_proc,C:1.0,D:0")
    session = _session()

    for tick in range(1, 11):
        CharacterService._send_player_skill_status_effects(
            session, (definition,), server_tick=tick * 25,
            label="item-set-kill",
        )

    assert len(_live_instances(session, definition.effect_id)) == 1


def test_the_replaced_instance_is_announced_as_a_removal():
    definition = _permanent("item_e_dragan_block_proc,C:1.0,D:0")
    session = _session()
    _seed_running(session, definition, instance_id=900002)

    CharacterService._send_player_skill_status_effects(
        session, (definition,), server_tick=25, label="item-set-kill",
    )

    removed = {
        int(entry.field_04)
        for batch in session.sent_batches if batch is not None
        for command in batch.commands
        for entry in command.value.entries
        if int(entry.field_04) == 900002
    }
    assert 900002 in removed, "the superseded instance must be removed on the wire"


def test_a_local_actor_buff_keeps_being_replaced():
    """The sentinel path must not regress while the map-actor path is fixed."""

    definition = _permanent("item_e_dragan_block_proc,C:1.0,D:0")
    session = _session(map_actor_id=None)
    session.gameplay_remote_actor_id = None

    for tick in range(1, 6):
        CharacterService._send_player_skill_status_effects(
            session, (definition,), server_tick=tick * 25,
            label="item-set-kill",
        )

    assert len(_live_instances(session, definition.effect_id)) == 1


def test_another_players_instance_is_not_claimed_as_ours():
    """A monster or party member may carry the same effect id."""

    definition = _permanent("item_e_dragan_block_proc,C:1.0,D:0")
    session = _session()
    foreign = StatusEffectEntry(
        effect_id=int(definition.effect_id),
        field_04=910001,
        field_0c=0,
        field_14=25,
        field_08=0,
        field_18=0,
        field_10=0,
        field_1c=55,
        field_20=_MAP_ACTOR_ID + 7,
        field_25=False,
        field_26=False,
        field_39=True,
        has_details=True,
    )
    session.gameplay_runtime_status_effects[910001] = (foreign, None)

    CharacterService._send_player_skill_status_effects(
        session, (definition,), server_tick=25, label="item-set-kill",
    )

    assert 910001 in session.gameplay_runtime_status_effects
    assert LOCAL_PLAYER_ACTOR_ID != _MAP_ACTOR_ID


def _stack_entry(instance_id: int, effect_id: int, stack: int) -> StatusEffectEntry:
    return StatusEffectEntry(
        effect_id=int(effect_id),
        field_04=int(instance_id),
        field_0c=100_000 + stack,
        field_14=25,
        field_08=1_000,
        field_18=stack,
        field_10=10_000,
        field_1c=54,
        field_20=LOCAL_PLAYER_ACTOR_ID,
        field_25=False,
        field_26=False,
        field_39=False,
        has_details=True,
    )


def _encode(entries) -> None:
    from dso_server.protocol.gameplay_protocol import (
        StatusEffect, StatusEffectCommandBatch, StatusEffectServerCommand,
        encode_status_effect_command_batch,
    )

    encode_status_effect_command_batch(
        StatusEffectCommandBatch((
            StatusEffectServerCommand(
                StatusEffect(False, tuple(entries)), LOCAL_PLAYER_ACTOR_ID,
            ),
        ))
    )


def test_a_stack_list_body_names_the_effect_it_repeats(capsys):
    """The summary must say which effect a large body is made of.

    A body of a few hundred entries is one effect's stack list, not hundreds
    of effects, and the ``repeated=`` field is what turns an oversized
    reliable log line into an answer without a verbose per-entry trace.
    """

    _encode([_stack_entry(900_000 + index, 4244, index) for index in range(40)])

    line = capsys.readouterr().out
    assert "repeated=4244x40" in line


def test_a_clean_single_effect_body_stays_quiet(capsys):
    _encode([_stack_entry(900_500, 4244, 0)])

    assert capsys.readouterr().out == ""


def _clamped_entry(instance_id: int, effect_id: int) -> StatusEffectEntry:
    """One entry at level 55, which the R225 causer-level cap clamps to 54."""

    return replace(_stack_entry(instance_id, effect_id, 0), field_1c=55)


def _reset_wire_guard():
    from dso_server.protocol import gameplay_protocol

    gameplay_protocol._WIRE_GUARD_PENDING.clear()
    gameplay_protocol._WIRE_GUARD_PENDING.update(
        gameplay_protocol._new_wire_guard_report()
    )
    return gameplay_protocol


def test_ordinary_clamped_bodies_report_once_per_window(capsys, monkeypatch):
    """A max-level character clamps every effect, so a per-body line is spam.

    The 08:09 log printed ten ``[StatusEffectWireGuard]`` lines in one second
    while a level-55 character fought -- one per status body, each with its own
    file append. Only the first body of a window is worth a line; the rest are
    counted into it.
    """

    guard = _reset_wire_guard()
    monkeypatch.setattr(guard, "_WIRE_GUARD_LAST_EMIT", 0.0)

    _encode([_clamped_entry(901_000, 3375)])
    first = capsys.readouterr().out
    assert "clamped=1" in first, first

    for index in range(4):
        _encode([_clamped_entry(901_010 + index, 3375 + index)])
    assert capsys.readouterr().out == "", "bodies inside the window must stay quiet"

    # Close the window: the next body reports everything counted so far.
    monkeypatch.setattr(guard, "_WIRE_GUARD_LAST_EMIT", 0.0)
    _encode([_clamped_entry(901_020, 3375)])
    window = capsys.readouterr().out
    assert "bodies=5" in window, window


def test_a_repeated_stack_list_is_never_delayed(capsys, monkeypatch):
    """The one line worth reading must not wait for the window."""

    guard = _reset_wire_guard()
    monkeypatch.setattr(guard, "_WIRE_GUARD_LAST_EMIT", 0.0)

    _encode([_clamped_entry(902_000, 4244)])
    capsys.readouterr()

    _encode([_stack_entry(902_100 + index, 4244, index) for index in range(40)])

    assert "repeated=4244x40" in capsys.readouterr().out


def _timed(encoded: str):
    """A single-stack timed buff, the shape ``item_lortac_set_01_bonus`` has."""

    return replace(
        _definition(encoded), duration_ticks=125, max_stack_size=1,
        item_set_program=False, persistent=False, reset_run_time=False,
    )


def _seed_persistent(session: Session, definition, *, instance_id: int, now: float):
    """A timed persistent buff, as the login and item-set restores write it."""

    entry = StatusEffectEntry(
        effect_id=int(definition.effect_id),
        field_04=int(instance_id),
        field_0c=1_000,
        field_14=25,
        field_08=0,
        field_18=0,
        field_10=int(definition.duration_ticks),
        field_1c=55,
        field_20=int(_MAP_ACTOR_ID),
        field_25=False,
        field_26=False,
        field_39=False,
        has_details=True,
        values=(1.0,),
    )
    session.gameplay_persistent_status_effects[int(instance_id)] = entry
    session.gameplay_timed_status_effect_expiries[int(instance_id)] = now + 60.0
    return entry


def test_a_persistent_stored_buff_is_replaced_not_duplicated():
    """The replace path used to search only the runtime store.

    ``item_lortac_set_01_bonus`` has ``MaxStackSize`` 1 and a 5 s duration, so
    every application should replace its single occurrence. Because the live
    copy sits in ``gameplay_persistent_status_effects``, the runtime-only
    lookup never saw it: the buff accumulated one copy per application, and
    one kill then re-announced a hundred of them.
    """

    import time

    definition = _timed("item_lortac_set_01_bonus,C:1.0,D:5.0")
    session = _session()
    _seed_persistent(session, definition, instance_id=920001, now=time.time())

    for tick in range(1, 6):
        CharacterService._send_player_skill_status_effects(
            session, (definition,), server_tick=tick * 25,
            label="item-set-kill",
        )

    live = [
        instance_id
        for store in (
            session.gameplay_runtime_status_effects,
            session.gameplay_persistent_status_effects,
        )
        for instance_id, value in store.items()
        if int((value[0] if isinstance(value, tuple) else value).effect_id)
        == int(definition.effect_id)
    ]
    assert len(live) == 1, live
    assert 920001 not in live


def test_a_persistent_stored_buff_is_replaced_whatever_actor_id_it_carries():
    import time

    definition = _timed("item_lortac_set_01_bonus,C:1.0,D:5.0")
    session = _session()
    entry = _seed_persistent(
        session, definition, instance_id=920002, now=time.time(),
    )
    session.gameplay_persistent_status_effects[920002] = replace(
        entry, field_20=LOCAL_PLAYER_ACTOR_ID,
    )

    CharacterService._send_player_skill_status_effects(
        session, (definition,), server_tick=25, label="item-set-kill",
    )

    assert 920002 not in session.gameplay_persistent_status_effects
    assert 920002 not in session.gameplay_timed_status_effect_expiries


def test_the_same_effect_listed_once_per_source_is_applied_once(capsys):
    """One kill must not become one announcement per source that names it.

    The kill event collects definitions from equipped items, set rules and
    talent sources, so the same effect can appear many times. The stress log
    showed a single ``item-set-kill`` body of 100 entries of one effect and
    6899 bytes, which the transport had to split into six datagrams.
    """

    definition = _timed("item_lortac_set_01_bonus,C:1.0,D:5.0")
    session = _session()

    CharacterService._send_player_skill_status_effects(
        session, (definition,) * 100, server_tick=25, label="item-set-kill",
    )

    entries = sum(
        len(command.value.entries)
        for batch in session.sent_batches if batch is not None
        for command in batch.commands
    )
    assert entries == 1, entries
    assert len(_live_instances(session, definition.effect_id)) == 1
    assert "collapsed 99 duplicate definition(s)" in capsys.readouterr().out


def test_distinct_effects_in_one_event_are_all_kept():
    first = _timed("item_lortac_set_01_bonus,C:1.0,D:5.0")
    second = _timed("item_unique_all_gloves_premium_02,C:1.0,D:5.0")
    session = _session()

    CharacterService._send_player_skill_status_effects(
        session, (first, second, first), server_tick=25, label="item-set-kill",
    )

    live = {
        int(entry.effect_id)
        for entry, _expiry in session.gameplay_runtime_status_effects.values()
    }
    assert live == {int(first.effect_id), int(second.effect_id)}


def _capped_stack(encoded: str, *, max_stack_size: int):
    """A capped ``ResetRunTime`` stack, the shape the unique bonuses have."""

    return replace(
        _definition(encoded),
        duration_ticks=1500,
        max_stack_size=int(max_stack_size),
        item_set_program=False,
        persistent=True,
        reset_run_time=True,
        exclusivity_type="Replace",
    )


def _seed_capped_stacks(session: Session, definition, *, count: int, now: float):
    for index in range(count):
        instance_id = 930_000 + index
        session.gameplay_persistent_status_effects[instance_id] = StatusEffectEntry(
            effect_id=int(definition.effect_id),
            field_04=instance_id,
            field_0c=1_500,
            field_14=25,
            field_08=0,
            field_18=index,
            field_10=int(definition.duration_ticks),
            field_1c=55,
            field_20=LOCAL_PLAYER_ACTOR_ID,
            field_25=False,
            field_26=False,
            field_39=False,
            has_details=True,
        )
        session.gameplay_timed_status_effect_expiries[instance_id] = now + 60.0


def _announced_entries(session: Session) -> int:
    return sum(
        len(command.value.entries)
        for batch in session.sent_batches if batch is not None
        for command in batch.commands
    )


def test_a_capped_refresh_is_announced_once_per_interval():
    """A kill burst must not re-announce the whole stack list every kill.

    At ``MaxStackSize`` a ``ResetRunTime`` buff refreshes every live stack on
    every application. A character holding two unique-item bonuses at their
    authored 100 stacks produced one 6899-byte body -- six datagrams -- per
    kill, and ordered delivery stalls every later frame behind that split.
    The refresh still has to happen; only the announcement can wait.
    """

    import time

    definition = _capped_stack(
        "item_unique_all_gloves_premium_02,C:1.0,D:60.0", max_stack_size=4,
    )
    session = _session()
    _seed_capped_stacks(session, definition, count=4, now=time.time())

    CharacterService._send_player_skill_status_effects(
        session, (definition,), server_tick=25, label="item-set-kill",
    )
    first = _announced_entries(session)
    assert first == 4, first

    for tick in range(2, 6):
        CharacterService._send_player_skill_status_effects(
            session, (definition,), server_tick=tick * 25,
            label="item-set-kill",
        )

    assert _announced_entries(session) == first, (
        "the whole stack list was re-announced inside one interval"
    )


def test_a_suppressed_refresh_still_restarts_the_buff():
    """Only the wire announcement waits; the buff itself must not shorten."""

    import time

    definition = _capped_stack(
        "item_unique_all_gloves_premium_02,C:1.0,D:60.0", max_stack_size=2,
    )
    session = _session()
    _seed_capped_stacks(session, definition, count=2, now=time.time())

    CharacterService._send_player_skill_status_effects(
        session, (definition,), server_tick=25, label="item-set-kill",
    )
    before = {
        instance_id: entry.field_08
        for instance_id, entry in session.gameplay_persistent_status_effects.items()
    }
    expiries_before = dict(session.gameplay_timed_status_effect_expiries)

    CharacterService._send_player_skill_status_effects(
        session, (definition,), server_tick=5_000, label="item-set-kill",
    )

    after = {
        instance_id: entry.field_08
        for instance_id, entry in session.gameplay_persistent_status_effects.items()
    }
    assert after != before, "the suppressed refresh must still restart the stacks"
    assert set(after.values()) == {5_000}
    assert session.gameplay_timed_status_effect_expiries != expiries_before


def test_the_announcement_returns_after_the_interval():
    import time

    definition = _capped_stack(
        "item_unique_all_gloves_premium_02,C:1.0,D:60.0", max_stack_size=3,
    )
    session = _session()
    _seed_capped_stacks(session, definition, count=3, now=time.time())

    CharacterService._send_player_skill_status_effects(
        session, (definition,), server_tick=25, label="item-set-kill",
    )
    first = _announced_entries(session)
    assert first == 3, first

    # Still inside the interval: silent.
    CharacterService._send_player_skill_status_effects(
        session, (definition,), server_tick=50, label="item-set-kill",
    )
    assert _announced_entries(session) == first

    # Pretend the previous announcement happened two intervals ago.
    session.gameplay_status_refresh_announced_at[
        int(definition.effect_id)
    ] -= 2.0 * 2.0

    CharacterService._send_player_skill_status_effects(
        session, (definition,), server_tick=75, label="item-set-kill",
    )

    assert _announced_entries(session) == 2 * first


def test_a_save_above_max_stack_size_is_trimmed_on_load():
    """A character saved with surplus copies keeps costing wire time forever.

    The write side no longer produces them, but nothing removed the ones
    already stored. The highest instance ids are the most recent stacks.
    """

    from dso_server.services.player_init_state import trim_status_effect_stacks

    definition = _capped_stack(
        "item_unique_all_gloves_premium_02,C:1.0,D:60.0", max_stack_size=3,
    )
    effect_id = int(definition.effect_id)
    effects = {}
    for index in range(7):
        instance_id = 940_000 + index
        effects[instance_id] = StatusEffectEntry(
            effect_id=effect_id,
            field_04=instance_id,
            field_0c=1_500, field_14=25, field_08=0, field_18=index,
            field_10=1_500, field_1c=55, field_20=LOCAL_PLAYER_ACTOR_ID,
            field_25=False, field_26=False, field_39=False, has_details=True,
        )

    trimmed = trim_status_effect_stacks(
        effects, {effect_id: 3}, label="character-1",
    )

    assert sorted(trimmed) == [940_004, 940_005, 940_006]


def test_a_healthy_save_is_not_touched_by_the_trim():
    from dso_server.services.player_init_state import trim_status_effect_stacks

    definition = _capped_stack(
        "item_unique_all_gloves_premium_02,C:1.0,D:60.0", max_stack_size=100,
    )
    effect_id = int(definition.effect_id)
    effects = {
        950_000 + index: StatusEffectEntry(
            effect_id=effect_id,
            field_04=950_000 + index,
            field_0c=1_500, field_14=25, field_08=0, field_18=index,
            field_10=1_500, field_1c=55, field_20=LOCAL_PLAYER_ACTOR_ID,
            field_25=False, field_26=False, field_39=False, has_details=True,
        )
        for index in range(100)
    }

    assert trim_status_effect_stacks(
        effects, {effect_id: 100}, label="character-1",
    ) == effects
