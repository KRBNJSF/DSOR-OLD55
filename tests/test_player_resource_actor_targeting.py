"""ActorStatsUpdate for the class resource pools must target the own actor.

R225 resolves actor-scoped commands against the local player's generational
actor id; id 1 is rejected, so rage/mana/concentration/steam never moved.
"""

from pathlib import Path

import pytest

from dso_server.protocol.gameplay_protocol import (
    ActorStatsUpdate,
    decode_actor_stats_update_batch,
    encode_actor_stats_update_batch,
)
from dso_server.services import player_resources as resources_module


ROOT = Path(__file__).resolve().parents[1]
R225_TABLE = ROOT / "docs" / "command_ids_rel225_13.json"


@pytest.fixture
def r225_wire(monkeypatch):
    monkeypatch.setenv("DSO_COMMAND_IDS", str(R225_TABLE))
    assert resources_module.is_release225()


def test_r225_stats_update_targets_the_generational_actor(r225_wire):
    actor_id = 0x203C3
    assert resources_module._player_stats_actor_id(actor_id) == actor_id

    packet, bits = encode_actor_stats_update_batch(
        ActorStatsUpdate(120.0, 42.0), actor_id=actor_id
    )
    value, decoded_actor_id = decode_actor_stats_update_batch(packet, bits)
    assert decoded_actor_id == actor_id
    assert (value.stat_id, value.value) == (120, 42.0)


def test_newer_clients_keep_the_local_player_alias(monkeypatch):
    monkeypatch.setenv("DSO_COMMAND_IDS", "builtin")
    assert resources_module._player_stats_actor_id(0x203C3) == 1


def test_actor_less_publication_falls_back_to_the_alias(r225_wire):
    assert resources_module._player_stats_actor_id(0) == 1
