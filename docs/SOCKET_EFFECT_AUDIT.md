# Jewel and rune runtime audit

This audit uses the socket item catalogue bundled with this checkout's
`data/db/static.db4` (Release 225, level-55 data).

## Catalogue results

| Measure | Count |
| --- | ---: |
| Jewel programs (`EquipmentJewel`) | 299 |
| Rune programs (`EquipmentRune`) | 163 |
| Total socket item programs | 462 |
| Root modifier instructions | 677 |
| Root status-event rules | 24 |
| Unsupported root/nested instructions | 0 |
| Unresolved status resources | 0 |

The 299 jewel entries include legacy stat gems and unique event jewels; 275
have modifiers and 24 are empty data entries. All 163 rune entries have
modifiers. The audit traverses status effects attached recursively to item
programs, not only the root rows. Stat modifiers are included in the same
player combat calculation used by PvE and PvP. Status procs, cooldown changes,
resource-cost changes, minions, and drop bonuses use their authoritative
server paths.

## Runtime behavior

- Worn containers contribute their `socketed_templates` and
  `socketed_runes`; bag items do not contribute.
- Item stat gems and runes use the current item/category/slot data, rather than
  later-release item names or trinket slots.
- Skill speed gems, movement runes, direct damage jewels, combined stat
  jewels, health/resistance runes, and currency-drop runes are covered by
  `tests/test_socket_stat_contributions.py` against IDs that exist in this
  database.
- Event effects dispatch after the authoritative hit, block, kill, pickup,
  low-health, or stack-cap event. PvP block and damage paths use the same
  target-side socket effects and immunity checks.
- `Disabled` remains inactive as authored. The database-specific Ghost Smoke
  critical trigger and Blessing of the Stars cooldown corrections remain
  explicit in [`socket_effect_protocol.py`](../protocol/socket_effect_protocol.py).

## Verification contract

[`SocketEffectDatabase`](../protocol/socket_effect_protocol.py) exposes
`unsupported_catalogue_entries()` and `unresolved_effect_resources()`. The
socket delivery tests require both results to be empty for the full 462-item
catalogue and nested status graph. `tests/test_socket_stat_contributions.py`
checks representative stat combinations and container activation; the
catalogue contract covers every item program, operation, and trigger.
