"""Player death/respawn commands recovered from the retail serializers.

Respawn Encode 0x1409452f8 writes two bools (+0x20, +0x21), not an
option number. The death UI sets one flag for each paid button and neither
for town (0x1403dbd97, 0x1403dbe80, 0x1403dbf56).
"""

from dso_server.protocol.command_ids import command_id
from dataclasses import dataclass

from dso_server.protocol.character_selection import BitReader, BitWriter

RESPAWN_COMMAND = command_id("Commands::RespawnCommand", 0x0062)
RESURRECT_COMMAND = command_id("Commands::ResurrectCommand", 0x006D)
REVIVE_COMMAND = command_id("Commands::ReviveCommand", 0x006D)
SHOW_DEATH_DIALOG_COMMAND = command_id("Commands::ShowDeathDialogCommand", 0x0081)
QUICK_RESURRECT_GROUP_MEMBER_COMMAND = command_id(
    "Commands::QuickResurrectGroupMemberCommand", 0x0121
)


@dataclass(frozen=True)
class RespawnRequest:
    nearest_exit: bool = False
    same_spot: bool = False


@dataclass(frozen=True)
class ResurrectResponse:
    target_actor_id: int
    rescuer_actor_id: int
    state: int


def decode_respawn(payload: bytes, bit_length: int | None = None) -> RespawnRequest:
    # RakNet supplies 26 bits; direct callers may only have the padded bytes.
    if len(payload) != 4 or bit_length not in (None, 26, 32):
        raise ValueError("RespawnCommand requires exactly two flags")
    expected_header = b"\x8b" + RESPAWN_COMMAND.to_bytes(2, "little")
    if payload[:3] != expected_header or payload[3] & 0x3F:
        raise ValueError("invalid RespawnCommand header or padding")
    reader = BitReader(payload, 26)
    reader.read_bytes(3)
    request = RespawnRequest(reader.read_bool(), reader.read_bool())
    if request.nearest_exit and request.same_spot:
        raise ValueError("respawn destinations are mutually exclusive")
    return request


def decode_quick_resurrect_group_member(payload: bytes) -> int:
    """Decode the R225 group-frame request containing one remote actor ID.

    The release225_13 client encoder at ``0x14085eaf0`` writes the target
    member at ``+0x20`` as exactly 32 bits; its decoder at ``0x140858d34``
    reads the same 32-bit field. R225 registers this command as ``0x0121``.
    """

    if QUICK_RESURRECT_GROUP_MEMBER_COMMAND == 0xFFFF:
        raise ValueError(
            "QuickResurrectGroupMemberCommand is unavailable for this client"
        )
    header = (
        b"\x8b"
        + QUICK_RESURRECT_GROUP_MEMBER_COMMAND.to_bytes(2, "little")
    )
    if len(payload) != 7 or payload[:3] != header:
        raise ValueError(
            "QuickResurrectGroupMemberCommand requires one actor ID"
        )
    actor_id = int.from_bytes(payload[3:7], "little")
    if actor_id <= 0:
        raise ValueError("QuickResurrectGroupMemberCommand has an invalid actor ID")
    return actor_id


def decode_resurrect_response(
    payload: bytes, bit_length: int | None = None,
) -> ResurrectResponse:
    """Decode the R225 response sent by the target's consent dialog.

    The retail client sends target actor, rescuer actor, and a state byte.
    The observed accept response uses state 2 and has no trailing actor
    wrapper (``8b6d00 <target:u32> <rescuer:u32> 02``).
    """
    if RESURRECT_COMMAND == 0xFFFF:
        raise ValueError("ResurrectCommand is unavailable for this client")
    if len(payload) != 12 or bit_length not in (None, 96):
        raise ValueError("ResurrectCommand response requires 96 bits")
    header = b"\x8b" + RESURRECT_COMMAND.to_bytes(2, "little")
    if payload[:3] != header:
        raise ValueError("invalid ResurrectCommand response header")
    reader = BitReader(payload, 96)
    reader.read_bytes(3)
    target_actor_id = reader.read_uint32_le()
    rescuer_actor_id = reader.read_uint32_le()
    state = reader.read_uint8()
    if target_actor_id <= 0 or rescuer_actor_id <= 0:
        raise ValueError("ResurrectCommand response has an invalid actor ID")
    return ResurrectResponse(target_actor_id, rescuer_actor_id, state)


def encode_revive(*, actor_id: int, duration_ticks: int = 0) -> tuple[bytes, int]:
    """Revive Encode 0x14094541c: uint32 duration, then the actor wrapper."""
    if REVIVE_COMMAND == 0xFFFF:
        raise ValueError("ReviveCommand is unavailable for this client")
    writer = BitWriter()
    writer.write_uint8(0x85)
    writer.write_bytes(REVIVE_COMMAND.to_bytes(2, "little"))
    writer.write_uint32_le(duration_ticks)
    writer.write_uint32_le(actor_id)
    writer.write_uint8(0xFF)
    return writer.finish()


def encode_death_dialog() -> tuple[bytes, int]:
    # The command id is release-specific: R225 uses 0x80, while the newer
    # patch5 table uses 0x81. Sending the latter to R225 is decoded as
    # TimedOffersInfoCommand, which causes a client stream-read warning and
    # leaves the death dialog unopened.
    if SHOW_DEATH_DIALOG_COMMAND == 0xFFFF:
        raise ValueError("ShowDeathDialogCommand is unavailable for this client")
    writer = BitWriter()
    writer.write_uint8(0x85)
    writer.write_bytes(SHOW_DEATH_DIALOG_COMMAND.to_bytes(2, "little"))
    writer.write_uint32_le(0)  # generated actor wrapper
    writer.write_uint8(0xFF)
    return writer.finish()


def encode_resurrect_offer(
    *, target_actor_id: int, rescuer_actor_id: int,
    state: int = 1, field_24: int = 0,
) -> tuple[bytes, int]:
    """Encode R225's server-to-client consent prompt for resurrection.

    The recovered serializer writes two u32 fields and one byte, followed by
    the actor context. The target field is the assigned world actor ID. The
    consent packet uses state 1; the second body field is currently sent as
    zero because its meaning is not recovered.
    """
    if RESURRECT_COMMAND == 0xFFFF:
        raise ValueError("ResurrectCommand is unavailable for this client")
    if not 0 <= int(target_actor_id) <= 0xFFFFFFFF:
        raise ValueError("ResurrectCommand target actor ID is out of range")
    if not 0 <= int(field_24) <= 0xFFFFFFFF:
        raise ValueError("ResurrectCommand second field is out of range")
    if not 0 <= int(state) <= 0xFF:
        raise ValueError("ResurrectCommand state is out of range")
    if not 0 <= int(rescuer_actor_id) <= 0xFFFFFFFF:
        raise ValueError("ResurrectCommand actor context is out of range")

    writer = BitWriter()
    writer.write_uint8(0x85)
    writer.write_bytes(RESURRECT_COMMAND.to_bytes(2, "little"))
    writer.write_uint32_le(int(target_actor_id))
    writer.write_uint32_le(int(field_24))
    writer.write_uint8(int(state))
    writer.write_uint32_le(int(rescuer_actor_id))
    writer.write_uint8(0xFF)
    return writer.finish()
