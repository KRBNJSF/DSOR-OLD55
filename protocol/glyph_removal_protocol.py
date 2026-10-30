"""R225 GlyphRemovalCommand and server-upgrade provenance rules."""

from __future__ import annotations

from dataclasses import dataclass

from dso_server.protocol.character_selection import BitReader
from dso_server.protocol.command_ids import command_id


GLYPH_REMOVAL_COMMAND = command_id(
    "Commands::GlyphRemovalCommand", 0x0032
)
GLYPH_REMOVAL_MAX_ITEMS = 12


@dataclass(frozen=True)
class GlyphRemovalRequest:
    item_ids: tuple[int, ...]


def decode_glyph_removal_request(payload: bytes) -> GlyphRemovalRequest:
    reader = BitReader(payload)
    if (
        reader.read_uint8() != 0x8B
        or int.from_bytes(reader.read_bytes(2), "little")
        != GLYPH_REMOVAL_COMMAND
    ):
        raise ValueError("expected GlyphRemovalCommand")
    count = reader.read_uint32_le()
    if not 1 <= count <= GLYPH_REMOVAL_MAX_ITEMS:
        raise ValueError("glyph removal requires one to twelve items")
    if reader.remaining != count * 32:
        raise ValueError("glyph removal item count does not match payload")
    item_ids = tuple(reader.read_uint32_le() for _ in range(count))
    if any(item_id == 0 for item_id in item_ids):
        raise ValueError("glyph removal item IDs must be nonzero")
    if len(set(item_ids)) != count:
        raise ValueError("glyph removal item IDs must be unique")
    return GlyphRemovalRequest(item_ids)
