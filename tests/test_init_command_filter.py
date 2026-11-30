"""The diagnostic filter that prunes the 0x85 batch by name, opcode or index.

The filter exists so a client-side reaction with no server-side counterpart
(a sound on every map entry) can be attributed to a single command. It must be
a no-op unless one of its switches is set, and it must never drop the
structural NewPlayer/PlayerReady pair.
"""

from __future__ import annotations

import pytest

from dso_server.protocol.player_init_protocol import (
    NEW_PLAYER_COMMAND,
    PLAYER_READY_COMMAND,
    QUICK_SLOTS_INFO_COMMAND,
    ServerCommand,
)
from dso_server.services.player_init_world import (
    _filter_initialization_commands,
    _parse_init_skip_spec,
)


def _batch():
    return (
        ServerCommand(NEW_PLAYER_COMMAND, None, 0),
        ServerCommand(0x0001, None, 0),
        ServerCommand(0x0002, None, 0),
        ServerCommand(QUICK_SLOTS_INFO_COMMAND, None, 0),
        ServerCommand(PLAYER_READY_COMMAND, None, 0),
    )


def _ids(commands):
    return [command.command_id for command in commands]


def test_no_switch_returns_the_batch_untouched(monkeypatch):
    monkeypatch.delenv("DSO_INIT_SKIP_COMMANDS", raising=False)
    batch = _batch()
    assert _filter_initialization_commands(batch) == batch


def test_index_range_drops_the_selected_positions(monkeypatch):
    monkeypatch.setenv("DSO_INIT_SKIP_COMMANDS", "#2-#3")
    filtered = _filter_initialization_commands(_batch())
    assert _ids(filtered) == [NEW_PLAYER_COMMAND, 0x0001, PLAYER_READY_COMMAND]


def test_name_prefix_matches_any_command_of_that_family(monkeypatch):
    monkeypatch.setenv("DSO_INIT_SKIP_COMMANDS", "QuickSlots")
    filtered = _filter_initialization_commands(_batch())
    assert QUICK_SLOTS_INFO_COMMAND not in _ids(filtered)
    assert len(filtered) == len(_batch()) - 1


def test_inverted_spec_keeps_only_the_listed_commands(monkeypatch):
    monkeypatch.setenv("DSO_INIT_SKIP_COMMANDS", "!0x0001")
    filtered = _filter_initialization_commands(_batch())
    # NewPlayer and PlayerReady survive because the encoder requires them.
    assert _ids(filtered) == [NEW_PLAYER_COMMAND, 0x0001, PLAYER_READY_COMMAND]


def test_structural_commands_are_never_dropped(monkeypatch):
    monkeypatch.setenv(
        "DSO_INIT_SKIP_COMMANDS", "NewPlayer,PlayerReady,#0-#4"
    )
    filtered = _filter_initialization_commands(_batch())
    assert _ids(filtered) == [NEW_PLAYER_COMMAND, PLAYER_READY_COMMAND]


def test_followup_batch_has_no_structural_exceptions(monkeypatch):
    monkeypatch.setenv("DSO_FOLLOWUP_SKIP_COMMANDS", "!#1")
    filtered = _filter_initialization_commands(
        _batch(),
        spec_env="DSO_FOLLOWUP_SKIP_COMMANDS",
        tag="FollowupSkip",
        structural=(),
    )
    assert _ids(filtered) == [0x0001]


@pytest.mark.parametrize(
    "raw, ids, names, ranges",
    [
        ("#2-#5", set(), set(), ((2, 5),)),
        ("#2-5,#7", set(), set(), ((2, 5), (7, 7))),
        ("0x0050,80", {0x0050, 80}, set(), ()),
        ("QuickSlotsInfoCommand", set(), {"quickslotsinfo"}, ()),
    ],
)
def test_spec_grammar(raw, ids, names, ranges):
    assert _parse_init_skip_spec(raw, "InitSkip") == (ids, names, ranges)
