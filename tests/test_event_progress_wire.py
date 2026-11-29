"""R225 EventProgressInfoCommand entries carry id plus three values.

Client evidence: ``EventProgressInfoCommand::Encode`` at ``0x140841260``
writes ``event_id:u32`` then record writer ``0x14095bbb4`` writes three
``u32`` fields; ``Decode`` at ``0x14083e718`` reads them through
``0x14095bb68`` with defaults ``{0, -1, -1}``.  The later client build adds a
fourth (reward group) value.
"""

import unittest

from dso_server.protocol.character_selection import BitReader
from dso_server.protocol.command_ids import is_release225
from dso_server.protocol.player_init_protocol import (
    EVENT_PROGRESS_INFO_COMMAND,
    EventProgressInfo,
    EventProgressInfoEntry,
    ServerCommand,
    decode_server_command_batch,
    encode_server_command_batch,
)


class EventProgressInfoWireTests(unittest.TestCase):
    def encode(self, values):
        value = EventProgressInfo((EventProgressInfoEntry(77, values),))
        return encode_server_command_batch(
            (ServerCommand(EVENT_PROGRESS_INFO_COMMAND, value, 1),),
            include_terminator=False,
        )

    @unittest.skipUnless(is_release225(), "release225_13 entry layout")
    def test_entry_writes_three_values_after_the_event_id(self):
        payload, bits = self.encode((5, 2, 0xFFFFFFFF))
        reader = BitReader(payload, bits)
        self.assertEqual(reader.read_uint8(), 0x85)
        self.assertEqual(
            int.from_bytes(reader.read_bytes(2), "little"),
            EVENT_PROGRESS_INFO_COMMAND,
        )
        self.assertEqual(reader.read_uint32_le(), 1)
        self.assertEqual(reader.read_uint32_le(), 77)
        self.assertEqual(
            [reader.read_uint32_le() for _ in range(3)],
            [5, 2, 0xFFFFFFFF],
        )
        self.assertEqual(reader.read_uint32_le(), 1)
        self.assertEqual(reader.remaining, 0)

    @unittest.skipUnless(is_release225(), "release225_13 entry layout")
    def test_round_trip_keeps_three_values(self):
        payload, bits = self.encode((5, 2, 0xFFFFFFFF))
        decoded = decode_server_command_batch(payload, bits)
        self.assertEqual(
            decoded[0].value.events[0].values, (5, 2, 0xFFFFFFFF)
        )

    @unittest.skipUnless(is_release225(), "release225_13 entry layout")
    def test_later_build_four_value_record_is_rejected(self):
        with self.assertRaises(ValueError):
            self.encode((5, 2, 3, 4))

    @unittest.skipIf(is_release225(), "later builds keep the group value")
    def test_later_build_entry_keeps_four_values(self):
        payload, bits = self.encode((5, 2, 3, 4))
        decoded = decode_server_command_batch(payload, bits)
        self.assertEqual(
            decoded[0].value.events[0].values, (5, 2, 3, 4)
        )


if __name__ == "__main__":
    unittest.main()