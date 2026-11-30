# NewPlayer keyed wallet (`+0x1d0`)

## Why this exists

The R225 currency badge reads two separate sets of balances:

* fixed legacy fields (Andermant, gold, Badge of Honor, Draken, Glyph of
  Power) delivered by `CurrencyChangedCommand` (`0x0080`) and embedded in
  `NewPlayerCommand` (`0x001d`);
* a keyed wallet (`resource_id -> uint64`) that used to be delivered by one
  `GameCurrencyChangedCommand` (`0x0136`) per resource.

`GameCurrencyChangedCommand` has no silent flag. Every copy that reaches the
client plays the pouch's "currency gained" feedback, including copies sent
purely to restore balances while a map is loading. Moving the commands around
inside the initialization stream did not help; suppressing them made the badge
render zeroes. The wallet therefore has to be delivered by `NewPlayer` itself.

## Reverse-engineering evidence

Artifact: `%LOCALAPPDATA%\Temp\DSOClient\dlcache\dro_client64.exe`,
PE image base `0x140000000` (the same R225 build used for the other findings
in `rea_release225_13_findings.md`).

| Address | Role |
| --- | --- |
| `0x140857638` | `NewPlayerCommand::Decode`; calls the wallet helper for `+0x1d0`, then `0x140928fd0` for the player-state structure |
| `0x14083edf0` | wallet vector helper: reads a `uint32` count via `0x140bb9ea4`, rejects counts above `0xf4240`, reserves `count` 16-byte elements, reads each with `0x14095f3f8`, inserts with `0x14083747c` |
| `0x14095f3f8` | record reader: `std::string` at offset 0 (`0x140bba140`) and `uint64` at offset 8 (`0x140bba23c`, bit width `0x40`) |
| `0x140bba084` | string reader: `uint16` byte length followed by that many bytes, matching `BitWriter.write_string` |

Conclusion: `NewPlayer +0x1d0` is a counted
`vector<pair<string, uint64>>` -- exactly the keyed currency wallet.

Wire layout at that offset:

```
uint32 count
repeat count:
    uint16 string_length
    bytes  resource_id (UTF-8)
    uint64 balance
```

## Server implementation

* `protocol/gameplay_commands.py` -- `encode_new_player(..., game_currencies=...)`
  normalizes the supplied wallet through `normalize_game_currency_balances`
  and writes the records at `+0x1d0` instead of an empty vector.
* `protocol/new_player_codec.py` -- `NewPlayerWire.release225_wallet` holds the
  decoded records; the typed reader and writer support non-empty vectors.
* `services/player_init_state.py` -- passes the normalized session wallet into
  `encode_new_player` as `game_currencies`.
* `services/map_transition.py` -- puts a copy of the live wallet on the one-shot
  route (`route_game_currencies`) so a handoff cannot reload a stale document
  from the asynchronous player writer (which previously showed only Glyph of
  Power and zeroes for every keyed currency).
* `services/player_init_state.py` -- `_apply_route_wallet` merges that copy into
  the persisted state before the initialization packet is built.
* `services/player_init_world.py` -- publishes no `GameCurrencyChanged` during
  map entry. The fixed `CurrencyChanged` keeps `notify=True`: it rebuilds the
  pouch from the wallet already present in `NewPlayer` and is not a gain event.

Live gains (loot, purchases, CMS grants) still use `GameCurrencyChanged`, as in
retail; those are genuine increases and may play the feedback sound.

## Verification

* `tests/test_currency_snapshot_delta.py`: 20 tests, including a `NewPlayer`
  wallet encode/decode round-trip and a static check that map entry never calls
  the diagnostic `GameCurrencyChanged` snapshot builder.
* `tests/test_rel225_ingredient_bag.py`, `test_rel225_packet_boundaries.py`,
  `test_rel225_quickslots_7slots.py`, `test_init_command_filter.py`: 21 tests.
* `tools/check_rel225_bootstrap.py --map pw000_hub`: `BOOTSTRAP OK`.

An in-game restart is still required to confirm the client rebuilds the badge
from `NewPlayer +0x1d0` with no gain sound on login and after a map change.
