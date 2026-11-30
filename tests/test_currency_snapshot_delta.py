"""The map-entry wallet: carried by NewPlayer, never by GameCurrencyChanged.

The R225 client reads the keyed wallet from ``NewPlayer +0x1d0`` (a counted
vector of string -> uint64 records). Every ``GameCurrencyChanged`` command, by
contrast, plays the pouch's "currency gained" feedback, so map entry must not
publish one. The fixed legacy fields ride in ``CurrencyChanged`` with
``notify=True``, which rebuilds the pouch from the wallet already in place.
"""

from __future__ import annotations

import ast
import inspect
import threading
from types import SimpleNamespace

from dso_server.persistence.account_state import AccountState
from dso_server.protocol.gameplay_commands import encode_new_player
from dso_server.protocol.new_player_codec import decode_new_player_prefix
from dso_server.protocol.player_init_protocol import (
    CURRENCY_CHANGED_COMMAND,
    CurrencyChanged,
    PLAYER_READY_COMMAND,
    QUICK_SLOTS_INFO_COMMAND,
    ServerCommand,
)
from dso_server.services.player_init_state import (
    PlayerInitializationStateService,
)
from dso_server.services.player_init_world import (
    PlayerInitializationWorldService,
    _apply_live_currency_wallet,
    _currency_pouch_restore_actor,
    _currency_snapshot_notify,
    _insert_wallet_snapshot_into_init,
)


def _session(**state):
    return SimpleNamespace(flow_lock=threading.Lock(), **state)


def _stored_currency():
    # currency_type, amount, three wallet values, glyph balance, notify
    return CurrencyChanged(100, 5000, (11, 22, 33), 250, True)


def _wallet_session():
    return _session(
        gameplay_currency_state=_stored_currency(),
        gameplay_game_currencies={"currency_bone_coins_01": 25},
    )


def _clear_switches(monkeypatch):
    for name in (
        "DSO_CURRENCY_SNAPSHOT",
        "DSO_CURRENCY_SNAPSHOT_NOTIFY",
        "DSO_CURRENCY_WALLET_SITE",
    ):
        monkeypatch.delenv(name, raising=False)


# --- the snapshot exists on every entry ------------------------------------


def test_wallet_snapshot_is_built_for_every_map_entry(monkeypatch):
    _clear_switches(monkeypatch)
    commands = (
        PlayerInitializationWorldService._game_currency_snapshot_commands(
            _wallet_session(), 7
        )
    )
    assert len(commands) == 1
    assert commands[0].value.amount == 25


def test_new_player_carries_the_keyed_wallet():
    """The recovered +0x1d0 record vector is a string -> uint64 wallet."""

    character = SimpleNamespace(
        name="Wallet Test", class_id=0, gender=0, hair_style=0,
        beard_style=0, body_style=0, body_stature=0,
    )
    packet, bits = encode_new_player(
        character, 0,
        game_currencies={
            "gilded_clover": 2_880,
            "currency_bone_coins_01": 343_014,
        },
    )
    decoded, consumed = decode_new_player_prefix(packet, bits)
    assert consumed == bits
    assert dict(decoded.release225_wallet) == {
        "gilded_clover": 2_880,
        "currency_bone_coins_01": 343_014,
    }


def test_map_entry_never_publishes_a_game_currency_changed():
    """Every keyed command sounds; none may be sent during initialization."""

    source = inspect.getsource(PlayerInitializationWorldService)
    tree = ast.parse(source)
    calls = [
        node
        for node in ast.walk(tree)
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "_game_currency_snapshot_commands"
        )
    ]
    assert calls == []


def test_wallet_snapshot_is_not_gated_by_a_placement_switch(monkeypatch):
    """Both call sites (init batch and PlayerReady follow-up) always get it."""

    _clear_switches(monkeypatch)
    monkeypatch.setenv("DSO_CURRENCY_SNAPSHOT", "0")
    assert PlayerInitializationWorldService._game_currency_snapshot_commands(
        _wallet_session(), 7
    )


def test_session_without_a_wallet_sends_nothing(monkeypatch):
    _clear_switches(monkeypatch)
    assert (
        PlayerInitializationWorldService._game_currency_snapshot_commands(
            _session(gameplay_game_currencies={}), 7
        )
        == ()
    )


def test_empty_wallet_is_distinguishable_from_all_zero_balances(monkeypatch):
    """A live badge with 0 Gold must not be mistaken for an empty one.

    Only the *absence* of a wallet may be used as the cold-login signal;
    checking for a non-zero balance looked right until a character held 0 of
    one currency and the badge was treated as fresh again.
    """

    _clear_switches(monkeypatch)
    zeroed = CurrencyChanged(0, 0, (0, 0, 0), 0, False)
    assert _currency_pouch_restore_actor(zeroed, {})
    assert _currency_pouch_restore_actor(None, {"currency_bone_coins_01": 0})
    assert not _currency_pouch_restore_actor(None, {})


def test_wallet_snapshot_keeps_every_supported_currency(monkeypatch):
    _clear_switches(monkeypatch)
    commands = (
        PlayerInitializationWorldService._game_currency_snapshot_commands(
            _session(gameplay_game_currencies={
                "realm_fragment": 1,
                "gilded_clover": 2,
                "materi_fragment": 3,
                "crystal_of_truth": 4,
                "altered_crescerite": 5,
                "bone_coin": 6,
            }),
            7,
        )
    )
    assert [command.value.amount for command in commands] == [1, 2, 3, 4, 5, 6]


# --- the pouch rebuild flag -------------------------------------------------


def test_currency_notification_is_on_by_default(monkeypatch):
    """It rebuilds the pouch from NewPlayer's wallet; it is not a gain event."""

    _clear_switches(monkeypatch)
    assert _currency_snapshot_notify() is True


def test_currency_notification_can_be_disabled_for_capture_comparison(monkeypatch):
    _clear_switches(monkeypatch)
    monkeypatch.setenv("DSO_CURRENCY_SNAPSHOT_NOTIFY", "0")
    assert _currency_snapshot_notify() is False


def test_legacy_snapshot_rebuilds_the_pouch(monkeypatch):
    _clear_switches(monkeypatch)
    command = PlayerInitializationWorldService._legacy_currency_snapshot_command(
        _session(gameplay_currency_state=_stored_currency()), 7
    )
    assert command.value.notify is True
    assert command.command_id == CURRENCY_CHANGED_COMMAND
    assert command.actor_id == 7


def test_legacy_snapshot_can_be_silenced_for_capture_comparison(monkeypatch):
    _clear_switches(monkeypatch)
    monkeypatch.setenv("DSO_CURRENCY_SNAPSHOT_NOTIFY", "0")
    command = PlayerInitializationWorldService._legacy_currency_snapshot_command(
        _session(gameplay_currency_state=_stored_currency()), 7
    )
    assert command.value.notify is False


def test_snapshot_carries_the_glyph_balance_verbatim(monkeypatch):
    """``delta`` is the Glyph of Power balance, not a change amount.

    Zeroing it (an earlier attempt at silencing the pouch) made the client
    render Glyph of Power as 0 after every map entry.
    """

    _clear_switches(monkeypatch)
    command = PlayerInitializationWorldService._legacy_currency_snapshot_command(
        _session(gameplay_currency_state=_stored_currency()), 7
    )
    assert command.value.delta == 250
    assert command.value.glyph_of_power == 250
    # The balances themselves ride along: this is a snapshot, not a no-op.
    assert command.value.amount == 5000
    assert command.value.values == (11, 22, 33)


def test_no_currency_state_sends_nothing(monkeypatch):
    _clear_switches(monkeypatch)
    assert (
        PlayerInitializationWorldService._legacy_currency_snapshot_command(
            _session(gameplay_currency_state=None), 7
        )
        is None
    )


def test_wallet_is_inserted_before_the_legacy_currency_command():
    commands = [
        ServerCommand(0x0001, None, 0),
        ServerCommand(CURRENCY_CHANGED_COMMAND, None, 0),
        ServerCommand(QUICK_SLOTS_INFO_COMMAND, None, 0),
        ServerCommand(PLAYER_READY_COMMAND, None, 0),
    ]
    wallet = (ServerCommand(0x0200, None, 0), ServerCommand(0x0200, None, 0))
    merged = _insert_wallet_snapshot_into_init(commands, wallet)
    # The wallet fills the pouch model first, then CurrencyChanged applies the
    # fixed fields; the reverse order leaves the pouch rendering zeroes.
    assert [command.command_id for command in merged] == [
        0x0001,
        0x0200,
        0x0200,
        CURRENCY_CHANGED_COMMAND,
        QUICK_SLOTS_INFO_COMMAND,
        PLAYER_READY_COMMAND,
    ]
    # The caller's list is left alone; the batch is rebuilt, not mutated.
    assert len(commands) == 4


def test_wallet_falls_back_to_just_before_player_ready():
    commands = [
        ServerCommand(0x0001, None, 0),
        ServerCommand(PLAYER_READY_COMMAND, None, 0),
    ]
    merged = _insert_wallet_snapshot_into_init(
        commands, (ServerCommand(0x0200, None, 0),)
    )
    assert [command.command_id for command in merged] == [
        0x0001,
        0x0200,
        PLAYER_READY_COMMAND,
    ]


def test_live_wallet_replaces_the_values_the_glyphs_and_the_notification(
        monkeypatch):
    _clear_switches(monkeypatch)
    batch = [
        ServerCommand(0x0001, None, 0),
        ServerCommand(CURRENCY_CHANGED_COMMAND, CurrencyChanged(
            100, 5000, (0, 0, 0), 0, True,
        ), 0),
        ServerCommand(PLAYER_READY_COMMAND, None, 0),
    ]
    merged = _apply_live_currency_wallet(batch, _stored_currency())
    wallet = merged[1].value
    # The three fixed values (honor, progression, draken) come from live state...
    assert wallet.values == (11, 22, 33)
    # ...and so does the glyph balance, which the client reads from delta.
    assert wallet.delta == 250
    assert wallet.glyph_of_power == 250
    # ...while the rest of the snapshot is untouched.
    assert wallet.currency_type == 100
    assert wallet.amount == 5000
    # The notified form rebuilds the pouch from NewPlayer's wallet; no keyed
    # command is sent, so there is no gain feedback.
    assert wallet.notify is True
    assert merged[0].command_id == 0x0001
    assert merged[2].command_id == PLAYER_READY_COMMAND
    # The source command is not mutated in place.
    assert batch[1].value.notify is True


def test_missing_live_wallet_leaves_the_batch_untouched():
    batch = [ServerCommand(CURRENCY_CHANGED_COMMAND, _stored_currency(), 0)]
    assert _apply_live_currency_wallet(batch, None) is batch


def test_live_wallet_is_read_from_the_session():
    wallet = PlayerInitializationWorldService._live_currency_wallet(
        _session(gameplay_currency_state=_stored_currency())
    )
    assert wallet is not None
    assert wallet.delta == 250
    assert (
        PlayerInitializationWorldService._live_currency_wallet(
            _session(gameplay_currency_state=None)
        )
        is None
    )
    # A malformed wallet is ignored rather than raising mid-initialization.
    assert (
        PlayerInitializationWorldService._live_currency_wallet(
            _session(gameplay_currency_state=CurrencyChanged(1, 2, (3,), 4, False))
        )
        is None
    )


# --- the wallet survives a map change --------------------------------------


def test_route_wallet_overrides_a_stale_persisted_wallet():
    persisted = _account_state(game_currencies={"currency_bone_coins_01": 0})
    character = SimpleNamespace(
        route_game_currencies={
            "currency_bone_coins_01": 343_014,
            "gilded_clover": 2_880,
        }
    )
    merged = PlayerInitializationStateService._apply_route_wallet(
        persisted, character
    )
    assert merged.game_currencies == {
        "currency_bone_coins_01": 343_014,
        "gilded_clover": 2_880,
    }
    assert merged.character_id == persisted.character_id
    # The store's snapshot is copied, never written through.
    assert persisted.game_currencies == {"currency_bone_coins_01": 0}


def test_route_wallet_is_ignored_on_a_cold_login():
    persisted = _account_state(game_currencies={"gilded_clover": 1})
    character = SimpleNamespace(route_game_currencies=None)
    assert (
        PlayerInitializationStateService._apply_route_wallet(
            persisted, character
        )
        is persisted
    )


def _account_state(**game_currencies):
    from dso_server.protocol.inventory_codec import InventoryInfo
    from dso_server.protocol.player_init_protocol import QuickbarInfo

    return AccountState(
        character_id=42,
        map_id="a0200_kingscity",
        position=(0.0, 0.0, 0.0),
        inventory=InventoryInfo(),
        currency=CurrencyChanged(0, 0, (0, 0, 0), 0, False),
        currency_ic=0,
        next_item_id=1,
        quickbar_info=QuickbarInfo(1, 0),
        timed_offer_purchases={},
        status_effects=(),
        mount_ride=None,
        **game_currencies,
    )
