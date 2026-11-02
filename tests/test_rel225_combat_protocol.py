import importlib
import os
from pathlib import Path

TABLE = Path(__file__).resolve().parents[1] / "docs" / "command_ids_rel225_13.json"


def test_rel225_hit_wire_layout(monkeypatch):
    monkeypatch.setenv("DSO_COMMAND_IDS", str(TABLE))
    monkeypatch.setenv("DSO_SKILL_HIT_MARKER_BITS", "0")

    from dso_server.protocol import combat_protocol
    importlib.reload(combat_protocol)

    from dso_server.protocol.character_selection import BitReader
    Hit = combat_protocol.Hit
    HitServerCommand = combat_protocol.HitServerCommand
    CombatBatch = combat_protocol.CombatBatch
    encode_combat_batch = combat_protocol.encode_combat_batch
    decode_combat_batch = combat_protocol.decode_combat_batch

    assert combat_protocol.HIT_COMMAND == 106

    hit = Hit(
        server_tick=9999,
        hit_tags=(0,),
        field_48=False,
        field_49=False,
        current_health=12345,
        maximum_health=54321,
        absorbed_damage=0,
        shield_damage=0,
        damage=4500,
        damage_type=0,
        attacker_actor_id=200000003,
        source_actor_id=200000003,
        skill_id=12,
        impact_strength=1.5,
        field_80=False,
        field_81=False,
        combat_text_type="",
    )

    payload, bits = encode_combat_batch(CombatBatch((HitServerCommand(hit, 0x10001),)))
    reader = BitReader(payload, bits)

    # 1. CombatBatch header
    assert reader.read_uint8() == 0x85
    cmd = int.from_bytes(reader.read_bytes(2), "little")
    assert cmd == 106

    # 2. server_tick
    assert reader.read_uint32_le() == 9999

    # 3. hit_tags
    num_tags = reader.read_uint32_le()
    assert num_tags == 1
    assert tuple(reader.read_uint8() for _ in range(num_tags)) == (0,)

    # 4. field_48 (blocked), field_49 (critical)
    assert reader.read_bool() is False
    assert reader.read_bool() is False

    # 5. 7 uint32 integers in R225 HitCommand
    current_health = reader.read_uint32_le()
    maximum_health = reader.read_uint32_le()
    damage = reader.read_uint32_le()
    damage_type = reader.read_uint32_le()
    attacker_actor_id = reader.read_uint32_le()
    source_actor_id = reader.read_uint32_le()
    skill_id = reader.read_uint32_le()

    assert current_health == 12345
    assert maximum_health == 54321
    assert damage == 4500, "Damage MUST be at slot 3 (+0x54) so client renders damage numbers"
    assert damage_type == 0
    assert attacker_actor_id == 200000003, "Attacker actor id MUST be at slot 5 (+0x5c)"
    assert source_actor_id == 200000003
    assert skill_id == 12

    # 6. impact strength
    assert abs(reader.read_float() - 1.5) < 1e-4

    # 7. field_80 (immunity), field_81, combat_text_type
    field_80 = reader.read_bool()
    assert field_80 is False, "field_80 (+0x6c) must NOT be True for normal hits, or client shows 'Bağışık'"
    assert reader.read_bool() is False
    assert reader.read_string() == ""

    # 8. Target actor id and end marker
    assert reader.read_uint32_le() == 0x10001
    assert reader.read_uint8() == 0xFF

    # Decode roundtrip
    batch = decode_combat_batch(payload, bits)
    decoded = batch.commands[0].value
    assert decoded.damage == 4500
    assert decoded.attacker_actor_id == 200000003
    assert decoded.field_80 is False
