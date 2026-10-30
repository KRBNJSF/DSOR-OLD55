"""R225 destroyable actor commands recovered from the shipped client.

The native R225 decoders are ``0x140857234`` and ``0x140855a90``.  The
opaque tail fields keep their wire positions and enum constraints until the
client's internal destroyable component names are fully recovered.
"""

from __future__ import annotations

from dataclasses import dataclass

from dso_server.protocol.character_selection import BitReader, BitWriter
from dso_server.protocol.command_ids import command_id


NEW_DESTROYABLE_COMMAND = command_id(
    "Commands::NewDestroyableCommand", 0x0039
)
DESTROYABLE_PROP_UPDATE_COMMAND = command_id(
    "Commands::DestroyablePropUpdateCommand", 0x003A
)

# DestroyablePropUpdate's enum at body offset +0xa4 is passed to
# SwitchActiveState::SetStateName by the R225 client handler. Value 3 is the
# alternate inactive state used by the component's kill-message path.
DESTROYABLE_STATE_INACTIVE = 0
DESTROYABLE_STATE_ACTIVE = 1
DESTROYABLE_STATE_COOLDOWN = 2
DESTROYABLE_STATE_INACTIVE_ALT = 3


@dataclass(frozen=True)
class NewDestroyable:
    template_id: str
    instance_guid: bytes
    rotation: float
    position: tuple[float, float, float]
    field_90_u32_0: int = 0
    field_90_u32_1: int = 0
    field_90_enum8: int = -1
    field_90_bool_0: bool = False
    field_90_bool_1: bool = False
    field_a0_enum8: int = 0
    field_a4_bool: bool = True


@dataclass(frozen=True)
class DestroyablePropUpdate:
    template_id: str = ""
    instance_guid: bytes = bytes(16)
    rotation: float = 0.0
    position: tuple[float, float, float] = (0.0, 0.0, 0.0)
    field_90_u32_0: int = 0
    field_90_u32_1: int = 0
    field_90_enum8: int = -1
    field_90_bool_0: bool = False
    field_90_bool_1: bool = False
    field_a0_bool: bool = False
    field_a4_enum8: int = DESTROYABLE_STATE_INACTIVE_ALT
    field_a8_bool: bool = False

    @property
    def state(self) -> int:
        """R225 SwitchActiveState enum carried at body offset +0xa4."""
        return int(self.field_a4_enum8)


def _write_enum8(writer: BitWriter, value: int) -> None:
    value = int(value)
    if not -1 <= value <= 3:
        raise ValueError(f"R225 destroyable enum value {value} outside -1..3")
    writer.write_uint8(value & 0xFF)


def _read_enum8(reader: BitReader) -> int:
    value = reader.read_uint8()
    value = value - 0x100 if value & 0x80 else value
    if not -1 <= value <= 3:
        raise ValueError(f"R225 destroyable enum value {value} outside -1..3")
    return value


def _write_common(writer: BitWriter, value) -> None:
    writer.write_string(value.template_id)
    guid = bytes(value.instance_guid)
    if len(guid) > 0xFFFF:
        raise ValueError("destroyable instance GUID blob exceeds u16 length")
    writer.write_uint16_le(len(guid))
    writer.write_bytes(guid)
    writer.write_float(float(value.rotation))
    if len(value.position) != 3:
        raise ValueError("destroyable position requires three coordinates")
    for coordinate in value.position:
        writer.write_float(float(coordinate))
    writer.write_uint32_le(int(value.field_90_u32_0))
    writer.write_uint32_le(int(value.field_90_u32_1))
    _write_enum8(writer, value.field_90_enum8)
    writer.write_bool(bool(value.field_90_bool_0))
    writer.write_bool(bool(value.field_90_bool_1))


def _read_common(reader: BitReader) -> tuple:
    template_id = reader.read_string()
    guid_length = reader.read_uint16_le()
    guid = reader.read_bytes(guid_length)
    rotation = reader.read_float()
    position = tuple(reader.read_float() for _ in range(3))
    field_90_u32_0 = reader.read_uint32_le()
    field_90_u32_1 = reader.read_uint32_le()
    field_90_enum8 = _read_enum8(reader)
    field_90_bool_0 = reader.read_bool()
    field_90_bool_1 = reader.read_bool()
    return (
        template_id,
        guid,
        rotation,
        position,
        field_90_u32_0,
        field_90_u32_1,
        field_90_enum8,
        field_90_bool_0,
        field_90_bool_1,
    )


def write_new_destroyable_body(writer: BitWriter, value: NewDestroyable) -> None:
    _write_common(writer, value)
    _write_enum8(writer, value.field_a0_enum8)
    writer.write_bool(value.field_a4_bool)


def read_new_destroyable_body(reader: BitReader) -> NewDestroyable:
    return NewDestroyable(*_read_common(reader), _read_enum8(reader), reader.read_bool())


def write_destroyable_prop_update_body(
    writer: BitWriter, value: DestroyablePropUpdate
) -> None:
    _write_common(writer, value)
    writer.write_bool(value.field_a0_bool)
    _write_enum8(writer, value.field_a4_enum8)
    writer.write_bool(value.field_a8_bool)


def read_destroyable_prop_update_body(
    reader: BitReader,
) -> DestroyablePropUpdate:
    return DestroyablePropUpdate(
        *_read_common(reader),
        reader.read_bool(),
        _read_enum8(reader),
        reader.read_bool(),
    )
