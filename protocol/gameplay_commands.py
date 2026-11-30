"""Bit-exact serializers for the first local-player gameplay commands.

The command layouts in this module follow the generated client serializers in
``dro_client64.exe``.  Application packet 0x84 supplies the command id, then
the concrete command payload, followed by the common actor id as additional
server data.
"""

from __future__ import annotations

from dso_server.protocol.command_ids import command_id
from collections.abc import Mapping
from typing import Any

from dso_server.protocol.character_selection import BitReader, BitWriter
from dso_server.protocol.currency_protocol import (
    STARTER_GOLD_UNITS,
    normalize_game_currency_balances,
)
from dso_server.protocol.inventory_codec import (
    R225_STARTER_BANK_STORAGE_SLOTS,
    R225_STARTER_BANK_STORAGE_UPGRADE,
    R225_STARTER_STORAGE_SLOTS,
    R225_STARTER_STORAGE_UPGRADE,
)


NEW_PLAYER_COMMAND = command_id("Commands::NewPlayerCommand", 0x001D)
PLAYER_READY_COMMAND = command_id("Commands::PlayerReadyCommand", 0x001F)
QUICK_SLOTS_COMMAND = command_id("Commands::QuickSlotsInfoCommand", 0x0050)
QUICKBAR_INFO_COMMAND = command_id("Commands::QuickbarInfoCommand", 0x0052)
INVENTORY_INFO_COMMAND = command_id("Commands::InventoryInfoCommand", 0x0054)
LOCAL_PLAYER_ACTOR_ID = 1
# ActorPlacement's first value is the actor's faction instance. Retail assigns
# ordinary NPCs 0x10000, hostile map monsters 0x10001, and the local player a
# distinct non-zero player faction (0x10002 in the matching b1201 capture).
# Leaving this substructure at its constructor defaults makes the client treat
# hostile monsters as neutral actors, which produces the white NPC outline.
LOCAL_PLAYER_FACTION_ID = 0x00010002
LOCAL_GOLD_BALANCE = STARTER_GOLD_UNITS
LOCAL_PREMIUM_CURRENCY_BALANCE = 9_999_999

LOCAL_INVENTORY_CAPACITIES = (
    R225_STARTER_STORAGE_UPGRADE, R225_STARTER_BANK_STORAGE_UPGRADE,
    R225_STARTER_STORAGE_SLOTS, R225_STARTER_BANK_STORAGE_SLOTS, 0, 0,
)

CAPTURED_INVENTORY_HEALTH_POINTS = 3459715.25
CAPTURED_INVENTORY_SECONDARY_RESOURCE = 100.0

# First ordinary Entrypoint in export_win32/maps/a0200_kingscity.db4.
KINGS_CITY_SPAWN = (-0.14980199933052063, 1.0, 4.748802185058594)


def decode_command_actor(
    payload: bytes,
    bit_length: int,
    *,
    expected_command: int,
    body_decoder,
) -> int:
    """Decode a reconstructed command and return its trailing actor ID."""
    reader = BitReader(payload, bit_length)
    if reader.read_uint8() != 0x84:
        raise ValueError("not a single-command game packet")
    command_id = int.from_bytes(reader.read_bytes(2), "little")
    if command_id != expected_command:
        raise ValueError(
            f"expected command 0x{expected_command:04x}, got 0x{command_id:04x}"
        )
    body_decoder(reader)
    actor_id = reader.read_uint32_le()
    if reader.remaining:
        raise ValueError(f"command has {reader.remaining} unread bits")
    return actor_id


def decode_inventory_info_actor(payload: bytes, bit_length: int) -> int:
    def body(reader: BitReader) -> None:
        for _ in range(12):
            if reader.read_uint32_le() != 0:
                raise ValueError("barebones InventoryInfo contains a non-empty array")
        for _ in range(6):
            reader.read_uint32_le()
        reader.read_float()
        reader.read_float()
        reader.read_bool()

    return decode_command_actor(
        payload,
        bit_length,
        expected_command=INVENTORY_INFO_COMMAND,
        body_decoder=body,
    )


def decode_quick_slots_actor(payload: bytes, bit_length: int) -> int:
    def body(reader: BitReader) -> None:
        quickbars = reader.read_uint32_le()
        for _ in range(quickbars):
            count = reader.read_uint32_le()
            if count != 17:
                raise ValueError(f"invalid quick-slot count {count}")
            for _ in range(count):
                reader.read_uint32_le()

    return decode_command_actor(
        payload,
        bit_length,
        expected_command=QUICK_SLOTS_COMMAND,
        body_decoder=body,
    )


def decode_quickbar_info_actor(payload: bytes, bit_length: int) -> int:
    def body(reader: BitReader) -> None:
        reader.read_uint32_le()
        reader.read_uint32_le()

    return decode_command_actor(
        payload,
        bit_length,
        expected_command=QUICKBAR_INFO_COMMAND,
        body_decoder=body,
    )


def decode_player_ready_actor(payload: bytes, bit_length: int) -> int:
    return decode_command_actor(
        payload,
        bit_length,
        expected_command=PLAYER_READY_COMMAND,
        body_decoder=lambda reader: None,
    )


def _write_command_header(
    writer: BitWriter, command_id: int
) -> None:
    writer.write_uint8(0x84)
    writer.write_bytes(int(command_id).to_bytes(2, "little"))


def _write_command_actor(writer: BitWriter, actor_id: int) -> None:
    """Append DrasaClientHandler's per-command additional server data.

    The actor id is not part of the generated concrete command serializer.
    DrasaClientHandler reads it only after that serializer succeeds, so it must
    trail the command body even when the body ends on a non-byte boundary.
    """

    writer.write_uint32_le(actor_id)


def _write_zero_block(writer: BitWriter, count: int) -> None:
    for _ in range(count):
        writer.write_uint32_le(0)


def encode_new_player(
    character: Any,
    template_row_index: int,
    *,
    actor_id: int = LOCAL_PLAYER_ACTOR_ID,
    position: tuple[float, float, float] = KINGS_CITY_SPAWN,
    current_xp: int | None = None,
    level_base_xp: int = 0,
    next_level_base_xp: int = 1,
    travel_map_unlocks: tuple[int, int, int, int] = (0, 0, 0, 0),
    gold: int = LOCAL_GOLD_BALANCE,
    premium_currency: int = LOCAL_PREMIUM_CURRENCY_BALANCE,
    badge_of_honor: int = 0,
    legacy_progression_currency: int = 0,
    draken: int = 0,
    glyph_of_power: int = 0,
    game_currencies: Mapping[str, int] | None = None,
    inventory_capacities: tuple[int, int, int, int, int, int] = LOCAL_INVENTORY_CAPACITIES,
    knowledge_xp: int = 0,
    fame_xp: int = 0,
    honor_points: int = 0,
    title_type: int = 0,
    achievement_title: str = "",
    armament_state: int = 0,
    pvp_kills_total: int = 0,
    pvp_kills_today: int = 0,
    pvp_kills_alone_total: int = 0,
    pvp_kills_alone_today: int = 0,
    pvp_kills_group_total: int = 0,
    pvp_kills_group_today: int = 0,
    pvp_kills_battle_total: int = 0,
    pvp_kills_battle_today: int = 0,
    pvp_dishonorable_kills: int = 0,
    honor_points_today: int = 0,
    pvp_solo_matches_played: int = 0,
    pvp_solo_matches_won: int = 0,
    pvp_team_matches_played: int = 0,
    pvp_team_matches_won: int = 0,
) -> tuple[bytes, int]:
    """Serialize ``NewPlayerCommand`` (0x001d) for the selected character.

    Unknown state uses the command constructor's own defaults.  Appearance,
    class, level, name, spawn position and the database-owned player template
    row are populated because the client consumes those while constructing its
    local actor.
    """

    writer = BitWriter()
    _write_command_header(writer, NEW_PLAYER_COMMAND)

    # +0x20..+0x25: six flags, followed by a 32-bit enum at +0x28. The handler
    # copies +0x21 to GamePlayer +0x689. PlayerInputProperty checks that byte
    # before enabling administrator-only input and hub overrides. It copies
    # +0x22 to +0x691 separately; overhead UI tests that byte and uses the
    # client's OverheadAdminColor. Neither flag is an RGBA value.
    initial_flags = [False] * 6
    initial_flags[1] = bool(getattr(character, "admin_privileges", False))
    initial_flags[2] = bool(getattr(character, "admin_name_color", False))
    for flag in initial_flags:
        writer.write_bool(flag)
    writer.write_uint32_le(0)

    _write_zero_block(writer, 8)
    _write_zero_block(writer, 8)

    # +0x6c/+0x6d flags and +0x70 byte enum.
    writer.write_bool(False)
    writer.write_bool(False)
    writer.write_uint8(0)

    # +0x80 position (x/y/z only), +0x90 movement/tick value and player name.
    for component in position:
        writer.write_float(component)
    writer.write_uint32_le(0)
    writer.write_string(str(getattr(character, "name", "Player")))

    # +0xd8 is the player class.  The NewPlayer handler copies it to
    # GamePlayer::classId (+0x3fc), which SetupPlayerAttributes immediately
    # uses to select a class-specific level-scaling table.  +0xd9..+0xdd are
    # gender and the four character-appearance selectors.
    writer.write_uint8(int(getattr(character, "class_id", 0)))
    writer.write_uint8(int(getattr(character, "gender", 0)))
    writer.write_uint8(int(getattr(character, "hair_style", 0)))
    writer.write_uint8(int(getattr(character, "beard_style", 0)))
    writer.write_uint8(int(getattr(character, "body_style", 0)))
    writer.write_uint8(int(getattr(character, "body_stature", 0)))

    writer.write_uint32_le(template_row_index)  # +0xe0
    writer.write_string("")                    # +0xe8
    writer.write_uint64_le(0)                   # +0xf0 / R225 +0xf0,+0xf4
    # R225 places this one-byte enum at +0xf8 and begins ActorPlacement at
    # +0xfc; R261 adds the 32-bit player level before it, shifting the enum to
    # +0xfc. The client copies it to GamePlayer::armamentState (+0x3c0), which
    # GetAnimSet uses to choose the one-hand, paired or two-hand animation set.
    # Send the resulting state directly: the initial InventoryInfo is merged
    # without running OnEquipedItem, so an initial 0 leaves a two-handed
    # weapon posed as one-handed until the inventory is opened.
    valid_armament_states = {0, 3, 4, 5}
    if int(armament_state) not in valid_armament_states:
        raise ValueError(f"invalid player armament state {armament_state}")
    writer.write_uint8(int(armament_state))  # R225 +0xf8; later +0xfc

    # +0x100: ActorPlacement / faction identity. NewPlayer's handler copies
    # these five fields directly to GamePlayer +0xb0. The live b1201 player is
    # faction 0x10002, actor type 0, and marked as a player-owned faction
    # member. Monsters use faction 0x10001 and actor type 2, allowing the
    # client to derive the hostile red outline and attackability relationship.
    writer.write_uint32_le(LOCAL_PLAYER_FACTION_ID)
    writer.write_uint32_le(actor_id)
    writer.write_uint8(0)
    writer.write_bool(True)
    writer.write_bool(False)

    # +0x110 is the character level. The R225 NewPlayer handler copies it to
    # GamePlayer +0x68, where SetupPlayerAttributes uses it with +0xd8.
    # Level zero has no scaling-table row and makes this client build assert in
    # ClientGameWorld::SetupPlayerAttributes.
    player_level = max(1, int(getattr(character, "level", 1)))
    if current_xp is None:
        current_xp = int(getattr(character, "progression_u32", level_base_xp))
    current_xp = int(current_xp)
    level_base_xp = int(level_base_xp)
    next_level_base_xp = int(next_level_base_xp)
    if next_level_base_xp <= level_base_xp:
        raise ValueError(
            "next_level_base_xp must be greater than level_base_xp"
        )
    if not level_base_xp <= current_xp <= next_level_base_xp:
        raise ValueError(
            f"current_xp {current_xp} is outside level XP bounds "
            f"{level_base_xp}..{next_level_base_xp}"
        )

    # R225's decoder consumes a leading word at +0x10c, followed by seven
    # serialized fields through +0x128. R261 starts the eight-word vector at
    # +0x110 and carries both Knowledge and Fame XP at its end. Keeping the
    # branches separate prevents R261 from shifting every later NewPlayer
    # field by one word and silently dropping Knowledge XP.
    writer.write_uint32_le(0)                      # +0x10c
    writer.write_uint32_le(player_level)           # +0x110
    writer.write_uint32_le(current_xp)             # +0x114
    writer.write_uint32_le(level_base_xp)          # +0x118
    writer.write_uint32_le(next_level_base_xp)     # +0x11c
    writer.write_uint32_le(next_level_base_xp)     # +0x120
    writer.write_uint32_le(level_base_xp)          # +0x124
    writer.write_uint32_le(max(0, int(fame_xp)))   # +0x128

    # R225 reads uint32 vectors at +0x130 and +0x150, followed by a string
    # vector at +0x170. Map access words occupy the first vector; the other
    # two collections are currently empty.
    if len(travel_map_unlocks) != 4:
        raise ValueError("travel_map_unlocks requires four uint32 words")
    writer.write_uint32_le(len(travel_map_unlocks))
    for word in travel_map_unlocks:
        writer.write_uint32_le(word)

    writer.write_uint32_le(0)  # empty uint32 vector at +0x150
    writer.write_uint32_le(0)  # empty string vector at +0x170
    # The client creates the initial storage arrays from +0x190..+0x1a4.
    if len(inventory_capacities) != 6:
        raise ValueError("NewPlayer requires six inventory capacity values")
    for capacity in inventory_capacities:
        writer.write_uint32_le(capacity)
    writer.write_uint32_le(0)  # +0x1a8 uint32
    writer.write_uint64_le(0)  # +0x1b0
    _write_zero_block(writer, 3)  # +0x1b8..+0x1c0
    writer.write_uint64_le(0)
    # NewPlayer +0x1d0 is a counted vector of (string, uint64) records -- the
    # client's keyed currency wallet (recovered from the R225 decoder helper
    # at 0x14083edf0: uint32 count, then uint16-length UTF-8 string + uint64
    # per record). Filling it here means the pouch starts with the persisted
    # balances, without a GameCurrencyChanged (and its gain sound) on entry.
    wallet = normalize_game_currency_balances(
        game_currencies, include_defaults=False
    )
    writer.write_uint32_le(len(wallet))
    for wire_id, amount in wallet.items():
        writer.write_string(str(wire_id))
        writer.write_uint64_le(int(amount))

    # Generated player-state structure (R225 +0x1f0, R261 +0x210):
    # 22 scalar fields, one empty
    # dynamic array, four fixed scalar entries, then 2 * 7 scalar entries.
    player_state_scalars = [0] * 22
    # In GamePlayer +0x560 (copied from NewPlayerCommand +0x210):
    #   +0x50: kills_total
    #   +0x54: kills_today
    #   +0x5c: kills_alone_total
    #   +0x60: kills_alone_today
    #   +0x68: kills_group_total
    #   +0x6c: kills_group_today
    #   +0x74: kills_battle_total
    #   +0x78: kills_battle_today
    #   +0x80: dishonorable_kills
    #   +0x84: lifetime honor points
    #   +0x88: today's honor points
    player_state_scalars[4] = max(0, int(pvp_kills_total))
    player_state_scalars[5] = max(0, int(pvp_kills_today))
    player_state_scalars[7] = max(0, int(pvp_kills_alone_total))
    player_state_scalars[8] = max(0, int(pvp_kills_alone_today))
    player_state_scalars[10] = max(0, int(pvp_kills_group_total))
    player_state_scalars[11] = max(0, int(pvp_kills_group_today))
    player_state_scalars[13] = max(0, int(pvp_kills_battle_total))
    player_state_scalars[14] = max(0, int(pvp_kills_battle_today))
    player_state_scalars[16] = max(0, int(pvp_dishonorable_kills))
    player_state_scalars[17] = max(0, int(honor_points))
    player_state_scalars[18] = max(0, int(honor_points_today))
    for value in player_state_scalars:
        writer.write_uint32_le(value)

    # Empty item records array (+0x18 in player state struct)
    writer.write_uint32_le(0)

    writer.write_uint32_le(max(0, int(pvp_solo_matches_played)))
    writer.write_uint32_le(max(0, int(pvp_solo_matches_won)))
    writer.write_uint32_le(max(0, int(pvp_team_matches_played)))
    writer.write_uint32_le(max(0, int(pvp_team_matches_won)))
    _write_zero_block(writer, 14)

    # The generated R225 schema has an empty bulk-record vector between the
    # fourteen player-state table values and the +0x368 scalar. Omitting this
    # count shifts the scalar/title tail by four bytes and makes the client
    # read the final vector count past the end of NewPlayerCommand.
    writer.write_uint32_le(0)  # empty bulk_records vector at +0x348
    writer.write_uint32_le(0)  # R225 +0x368 scalar
    # R261 has a team index at +0x388 before the eight constructor-default
    # fields at +0x38c. R225 has no team field in this layout, so retain its
    # captured eight-word tail and let the compatibility decoder synthesize
    # the no-team value.
    _write_zero_block(writer, 8)
    writer.write_uint8(max(0, min(2, int(title_type))))
    writer.write_string(str(achievement_title or ""))
    _write_zero_block(writer, 8)
    _write_command_actor(writer, actor_id)
    return writer.finish()


def decode_new_player_actor_id(payload: bytes, bit_length: int | None = None) -> int:
    """Return the actor id trailing a serialized ``NewPlayerCommand`` body.

    Walks the same field order as :func:`encode_new_player` over a captured
    payload (0x84 single command or the first sub-command of an 0x85 batch)
    and reads DrasaClientHandler's additional server data that follows the
    command body.  The replayed live batch creates the local player under the
    live server's actor id, and every follow-up command addressed to the local
    player must carry that same id or the client rejects it.
    """

    from dso_server.protocol.new_player_codec import decode_new_player_prefix

    wire, _consumed = decode_new_player_prefix(
        payload,
        len(payload) * 8 if bit_length is None else bit_length,
    )
    return wire.actor_id



def encode_quick_slots(
    quickbar_amount: int = 1,
    *,
    slots_per_quickbar: int = 18,
    actor_id: int = LOCAL_PLAYER_ACTOR_ID,
) -> tuple[bytes, int]:
    """Serialize empty slot contents for every advertised quickbar.

    ``QuickSlotsInfoCommand`` contains an outer array (one entry per
    quickbar), whose entries are fixed-size arrays of 18 quick-slot values.
    The release225 client handler checks each inner array count against 18. An empty slot
    is represented by the signed enum sentinel ``-1`` and has no trailing
    string payload.

    Keeping this outer count equal to ``QuickbarInfoCommand.quickbar_amount``
    is important: UI refreshes index the quickbar slot set after receiving
    both commands.
    """

    quickbar_amount = int(quickbar_amount)
    slots_per_quickbar = int(slots_per_quickbar)
    if quickbar_amount < 0:
        raise ValueError("quickbar_amount cannot be negative")
    if slots_per_quickbar != 18:
        raise ValueError("release225 requires exactly 18 quick slots per quickbar")

    writer = BitWriter()
    _write_command_header(writer, QUICK_SLOTS_COMMAND)
    writer.write_uint32_le(quickbar_amount)
    for _ in range(quickbar_amount):
        writer.write_uint32_le(slots_per_quickbar)
        for _ in range(slots_per_quickbar):
            writer.write_uint32_le(0xFFFFFFFF)
    _write_command_actor(writer, actor_id)
    return writer.finish()


def encode_inventory_info(
    *,
    storage_upgrade: int = LOCAL_INVENTORY_CAPACITIES[0],
    bank_storage_upgrade: int = LOCAL_INVENTORY_CAPACITIES[1],
    storage_size: int = LOCAL_INVENTORY_CAPACITIES[2],
    bank_storage_size: int = LOCAL_INVENTORY_CAPACITIES[3],
    extra_bank_storage_size: int = 0,
    extra_storage_size: int = 0,
    health_points: float = 1000.0,
    secondary_resource: float = 100.0,
    actor_id: int = LOCAL_PLAYER_ACTOR_ID,
    force_ui_rebuild: bool = False,
) -> tuple[bytes, int]:
    """Serialize an empty, valid ``InventoryInfoCommand`` (0x0054).

    The twelve leading values are the element counts for the command's item,
    layout and patching arrays. The defaults match the starter capacities
    carried by :func:`encode_new_player`.

    The field order was recovered from the generated serializer at
    ``dro_client64.exe+0x941d88``.  The command id was independently confirmed
    by ``ClientInventoryManager`` registering its handler under id ``0x54``.
    """

    writer = BitWriter()
    _write_command_header(writer, INVENTORY_INFO_COMMAND)

    # +0x20, +0x30, +0x58, +0x80, +0xa8, +0xd0, +0xf8, +0x118,
    # +0x138, +0x158, +0x180 and +0x1a0: empty generated arrays.
    _write_zero_block(writer, 12)

    # +0x1c0..+0x1d4: player storage capacities.  The corresponding
    # GamePlayer setters identify +0x1c8/+0x1cc/+0x1d0/+0x1d4 as ordinary,
    # bank, extra-bank and extra inventory storage respectively.
    writer.write_uint32_le(storage_upgrade)
    writer.write_uint32_le(bank_storage_upgrade)
    writer.write_uint32_le(storage_size)
    writer.write_uint32_le(bank_storage_size)
    writer.write_uint32_le(extra_bank_storage_size)
    writer.write_uint32_le(extra_storage_size)

    writer.write_float(health_points)       # +0x1d8
    writer.write_float(secondary_resource)   # +0x1dc
    # +0x1e0 is the final serialized boolean in the generated command.  The
    # known-good live InventoryInfo carries false here.
    writer.write_bool(force_ui_rebuild)
    _write_command_actor(writer, actor_id)
    return writer.finish()


def encode_quickbar_info(
    quickbar_amount: int = 1,
    locked_quickbars: int = 0,
    *,
    actor_id: int = LOCAL_PLAYER_ACTOR_ID,
) -> tuple[bytes, int]:
    """Serialize QuickbarInfoCommand using the selected build's command id."""

    writer = BitWriter()
    _write_command_header(writer, QUICKBAR_INFO_COMMAND)
    writer.write_uint32_le(quickbar_amount)
    writer.write_uint32_le(locked_quickbars)
    _write_command_actor(writer, actor_id)
    return writer.finish()


def encode_player_ready(
    *, actor_id: int = LOCAL_PLAYER_ACTOR_ID
) -> tuple[bytes, int]:
    """Serialize fieldless ``PlayerReadyCommand`` and its trailing actor ID.

    The concrete command has no fields. DrasaClientHandler reads the actor ID as
    additional server data after command decoding, and the client rejects this
    packet unless a preceding NewPlayer created the same actor.
    """

    actor_id = int(actor_id)
    if not 0 < actor_id <= 0xFFFFFFFF:
        raise ValueError("PlayerReady actor_id must be a non-zero uint32")

    writer = BitWriter()
    _write_command_header(writer, PLAYER_READY_COMMAND)
    _write_command_actor(writer, actor_id)
    return writer.finish()


def encode_local_player_initialization(
    character: Any,
    template_row_index: int,
    *,
    actor_id: int = LOCAL_PLAYER_ACTOR_ID,
    position: tuple[float, float, float] = KINGS_CITY_SPAWN,
    current_xp: int | None = None,
    level_base_xp: int = 0,
    next_level_base_xp: int = 1,
) -> tuple[tuple[bytes, int], ...]:
    """Return the handler-safe local player initialization order."""

    quickbar_amount = 1

    return (
        encode_new_player(
            character,
            template_row_index,
            actor_id=actor_id,
            position=position,
            current_xp=current_xp,
            level_base_xp=level_base_xp,
            next_level_base_xp=next_level_base_xp,
        ),
        # Inventory must exist before quick-slot references are applied and
        # before PlayerReady makes the local actor interactive.
        encode_inventory_info(actor_id=actor_id),
        encode_quick_slots(quickbar_amount, actor_id=actor_id),
        encode_quickbar_info(quickbar_amount, actor_id=actor_id),
        encode_player_ready(actor_id=actor_id),
    )
