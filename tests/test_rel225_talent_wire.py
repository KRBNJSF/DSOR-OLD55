"""Native R225 record layout, checked independently of the paired codec."""
import pytest

from dso_server.protocol import command_ids
from dso_server.protocol.character_selection import BitReader, BitWriter
from dso_server.protocol.player_init_protocol import (
    TalentCategorySelection, TalentSelectionEntry, TalentSelectionInfo,
    _read_talent_selection_info_body, _write_talent_selection_info_body,
)


@pytest.mark.parametrize('branch', [0, 3])
def test_r225_talent_record_is_uint8_rank_and_string(monkeypatch, branch):
    monkeypatch.setenv('DSO_COMMAND_IDS', str(command_ids.DEFAULT_TABLE))
    entry = TalentSelectionEntry(1, 0, 'mage_magicmissile_talent1')
    categories = (TalentCategorySelection(0, (entry,), ()),) + tuple(
        TalentCategorySelection(0, (), ()) for _ in range(3)
    )
    value = (TalentSelectionInfo(0, categories) if branch == 0 else
             TalentSelectionInfo(3, preselection=0, selections=(entry,)))
    writer = BitWriter()
    _write_talent_selection_info_body(writer, value)
    writer.write_uint32_le(0x12345678)
    packet, bits = writer.finish()
    # Native record writer 0x14096c948 writes one byte then a UTF-8 string
    # with a uint16 byte count. This would fail with the old 2xu16 prefix.
    resource = entry.resource_id.encode('utf-8')
    expected = bytes([branch, 0, 1, 1]) + len(resource).to_bytes(2, 'little') + resource
    if branch == 0:
        expected += b'\0' * 10  # first category's second vector + 3 empty categories
    expected += b'\x78\x56\x34\x12'
    assert packet == expected
    assert bits == len(expected) * 8
    reader = BitReader(packet, bits)
    assert _read_talent_selection_info_body(reader) == value
    assert reader.read_uint32_le() == 0x12345678
    assert reader.remaining == 0


@pytest.mark.parametrize('entry', [TalentSelectionEntry(256, 0, 'id'), TalentSelectionEntry(1, 1, 'id')])
def test_r225_rejects_unrepresentable_talent_records(monkeypatch, entry):
    monkeypatch.setenv('DSO_COMMAND_IDS', str(command_ids.DEFAULT_TABLE))
    with pytest.raises(ValueError, match='release225'):
        _write_talent_selection_info_body(BitWriter(), TalentSelectionInfo(3, preselection=0, selections=(entry,)))


def test_later_profile_preserves_both_uint16_fields(monkeypatch):
    monkeypatch.setenv('DSO_COMMAND_IDS', 'builtin')
    value = TalentSelectionInfo(3, preselection=0, selections=(TalentSelectionEntry(256, 7, 'id'),))
    writer = BitWriter()
    _write_talent_selection_info_body(writer, value)
    packet, bits = writer.finish()
    assert packet == b'\x03\x00\x01\x00\x01\x07\x00\x02\x00id'
    assert _read_talent_selection_info_body(BitReader(packet, bits)) == value
