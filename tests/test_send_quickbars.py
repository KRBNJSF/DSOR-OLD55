from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from dso_server.protocol.gameplay_protocol import SEND_QUICKBARS_COMMAND
from dso_server.protocol.player_init_protocol import (
    QUICK_SLOTS_INFO_COMMAND, QUICKBAR_INFO_COMMAND, QuickSlotInfo,
    QuickSlotsInfo, QuickbarInfo, decode_server_command_batch,
)
from dso_server.runtime.transport import Session
from dso_server.services.character_server import CharacterServer
from dso_server.services.login_game import LoginGameServer


@pytest.mark.parametrize('service_class', [CharacterServer, LoginGameServer])
def test_request_returns_saved_contents_and_locks_on_both_routes(service_class):
    service = service_class.__new__(service_class)
    s = Session(('127.0.0.1', 51231), Mock())
    s.gameplay_mode = True
    s.gameplay_character = SimpleNamespace(character_id=123)
    s.gameplay_remote_actor_id = 66497
    slots = (QuickSlotInfo(0, 'mage_magicmissile_default'),) + tuple(
        QuickSlotInfo(0xFFFFFFFF, None) for _ in range(17)
    )
    s.gameplay_quick_slots = QuickSlotsInfo((slots, slots))
    s.gameplay_quickbar_info = QuickbarInfo(2, 2)
    s.send_reliable_ordered = Mock()
    s.send_reliable_ordered_split = Mock()
    packet = b'\x8b' + SEND_QUICKBARS_COMMAND.to_bytes(2, 'little')
    service._dispatch_char_op_now(s, packet)
    s.send_reliable_ordered.assert_called_once()
    payload, bits = s.send_reliable_ordered.call_args.args[0]
    commands = decode_server_command_batch(payload, bits)
    assert [c.command_id for c in commands] == [QUICK_SLOTS_INFO_COMMAND, QUICKBAR_INFO_COMMAND]
    assert commands[0].value == s.gameplay_quick_slots
    assert commands[1].value == s.gameplay_quickbar_info
    assert all(c.actor_id == 66497 for c in commands)
    assert s.gameplay_client_command_counts[SEND_QUICKBARS_COMMAND] == 1


@pytest.mark.parametrize('suffix', [b'\0', b'\1\0\0\0'])
def test_request_rejects_payload_instead_of_changing_state(suffix):
    service = CharacterServer.__new__(CharacterServer)
    s = Session(('127.0.0.1', 51232), Mock())
    s.send_reliable_ordered = Mock()
    service._handle_send_quickbars(s, b'\x8b' + SEND_QUICKBARS_COMMAND.to_bytes(2, 'little') + suffix)
    s.send_reliable_ordered.assert_not_called()
    assert s.gameplay_client_command_counts.get(SEND_QUICKBARS_COMMAND, 0) == 0


def test_request_before_initialization_does_not_send_an_empty_snapshot():
    service = CharacterServer.__new__(CharacterServer)
    s = Session(('127.0.0.1', 51233), Mock())
    s.send_reliable_ordered = Mock()
    service._handle_send_quickbars(s, b'\x8b' + SEND_QUICKBARS_COMMAND.to_bytes(2, 'little'))
    s.send_reliable_ordered.assert_not_called()
