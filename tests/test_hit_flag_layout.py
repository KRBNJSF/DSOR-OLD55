"""R225 hit flags use the two booleans in the legacy record."""

from dso_server.protocol.character_selection import BitReader
from dso_server.protocol.combat_protocol import (
    CombatBatch,
    Hit,
    HitServerCommand,
    decode_combat_batch,
    encode_combat_batch,
)


def _hit(*, blocked=False, critical=False):
    return Hit(
        server_tick=1234, hit_tags=(3,), field_48=blocked, field_49=critical,
        current_health=50, maximum_health=100, absorbed_damage=0,
        shield_damage=0, damage=50, damage_type=3, attacker_actor_id=1,
        source_actor_id=1, skill_id=0, impact_strength=0.0, field_80=False,
        field_81=False,
    )


def _flags(hit):
    command = HitServerCommand(hit, 0x100A7)
    payload, bits = encode_combat_batch(CombatBatch((command,)))
    reader = BitReader(payload, bits)
    assert reader.read_uint8() == 0x85
    reader.read_bytes(2)
    assert reader.read_uint32_le() == 1234
    assert tuple(reader.read_uint8() for _ in range(reader.read_uint32_le())) == (3,)
    flags = reader.read_bool(), reader.read_bool()
    assert decode_combat_batch(payload, bits).commands == (command,)
    return flags


def test_r225_critical_hit_sets_the_second_hit_flag():
    assert _flags(_hit(critical=True)) == (False, True)


def test_r225_block_sets_the_first_hit_flag():
    assert _flags(_hit(blocked=True)) == (True, False)
