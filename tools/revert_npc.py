with open('protocol/gameplay_protocol.py', 'r', encoding='utf-8') as f:
    text = f.read()

# 1. Revert NewNPC
old_npc = '''def _write_new_npc_body(writer: BitWriter, value: NewNPC) -> None:
    writer.write_string(value.template_id)
    _write_blob16(writer, value.instance_guid)
    _write_actor_placement(writer, value.placement)
    writer.write_float(value.rotation)
    for component in value.position:
        writer.write_float(component)
    writer.write_bool(value.enabled)
    if not is_release225():
        writer.write_uint32_le(value.actor_id)


def _read_new_npc_body(reader: BitReader) -> NewNPC:
    template_id = reader.read_string()
    instance_guid = _read_blob16(reader)
    placement = _read_actor_placement(reader)
    rotation = reader.read_float()
    position = tuple(reader.read_float() for _ in range(3))
    enabled = reader.read_bool()
    actor_id = placement.actor_id if is_release225() else reader.read_uint32_le()
    return NewNPC(
        template_id,
        instance_guid,
        placement,
        rotation,
        position,
        enabled,
        actor_id,
    )'''

new_npc = '''def _write_new_npc_body(writer: BitWriter, value: NewNPC) -> None:
    writer.write_string(value.template_id)
    _write_blob16(writer, value.instance_guid)
    _write_actor_placement(writer, value.placement)
    writer.write_float(value.rotation)
    for component in value.position:
        writer.write_float(component)
    writer.write_bool(value.enabled)
    writer.write_uint32_le(value.actor_id)


def _read_new_npc_body(reader: BitReader) -> NewNPC:
    template_id = reader.read_string()
    instance_guid = _read_blob16(reader)
    placement = _read_actor_placement(reader)
    rotation = reader.read_float()
    position = tuple(reader.read_float() for _ in range(3))
    enabled = reader.read_bool()
    actor_id = reader.read_uint32_le()
    return NewNPC(
        template_id,
        instance_guid,
        placement,
        rotation,
        position,
        enabled,
        actor_id,
    )'''

assert old_npc in text, "old_npc not found"
text = text.replace(old_npc, new_npc)

# 2. Revert vicinity stats
old_vicinity = '''        elif isinstance(command, ActorStatsServerCommand):
            writer.write_bytes(ACTOR_STATS_UPDATE_COMMAND.to_bytes(2, "little"))
            _write_actor_stats_body(writer, command.value)
        else:
            raise TypeError(f"unsupported vicinity command {type(command)!r}")
        writer.write_uint32_le(command.actor_id)'''

new_vicinity = '''        elif isinstance(command, ActorStatsServerCommand):
            writer.write_bytes(ACTOR_STATS_UPDATE_COMMAND.to_bytes(2, "little"))
            _write_actor_stats_body(writer, command.value)
            if not is_release225():
                writer.write_uint32_le(command.actor_id)
        else:
            raise TypeError(f"unsupported vicinity command {type(command)!r}")
        if not is_release225() or not isinstance(command, ActorStatsServerCommand):
            writer.write_uint32_le(command.actor_id)'''

assert old_vicinity in text, "old_vicinity not found"
text = text.replace(old_vicinity, new_vicinity)

# 3. Revert decode vicinity stats
old_dec_vic = '''        elif command_id == ACTOR_STATS_UPDATE_COMMAND:
            command = ActorStatsServerCommand(
                _read_actor_stats_body(reader),
                reader.read_uint32_le(),
            )'''

new_dec_vic = '''        elif command_id == ACTOR_STATS_UPDATE_COMMAND:
            command = ActorStatsServerCommand(
                _read_actor_stats_body(reader),
                0 if is_release225() else reader.read_uint32_le(),
            )'''

assert old_dec_vic in text, "old_dec_vic not found"
text = text.replace(old_dec_vic, new_dec_vic)

# 4. Revert actor stats batch
old_stat_b = '''    _write_actor_stats_body(writer, value)
    writer.write_uint32_le(actor_id)
    writer.write_uint8(0xFF)'''

new_stat_b = '''    _write_actor_stats_body(writer, value)
    if not is_release225():
        writer.write_uint32_le(actor_id)
    writer.write_uint8(0xFF)'''

assert old_stat_b in text, "old_stat_b not found"
text = text.replace(old_stat_b, new_stat_b)

old_stat_dec = '''    value = _read_actor_stats_body(reader)
    actor_id = reader.read_uint32_le()
    _finish_single_batch(reader)'''

new_stat_dec = '''    value = _read_actor_stats_body(reader)
    actor_id = 0 if is_release225() else reader.read_uint32_le()
    _finish_single_batch(reader)'''

assert old_stat_dec in text, "old_stat_dec not found"
text = text.replace(old_stat_dec, new_stat_dec)

with open('protocol/gameplay_protocol.py', 'w', encoding='utf-8') as f:
    f.write(text)
print('Reverted NPC and ActorStats changes successfully!')
