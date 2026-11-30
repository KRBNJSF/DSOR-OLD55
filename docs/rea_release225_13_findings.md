# REA findings: release225_13_64b client

## Target and analysis

- Client: `C:\Users\tolga\AppData\Local\Temp\DSOClient\dlcache\dro_client64.exe`
- SHA-256: `ebfbf384da3c22a7a177997cc54ca55bd6e4c4b28a3775448ad04610d8482b1f`
- Format/architecture: PE, x86-64
- Engine: Ghidra 12.1.3
- Inventory: 70,422 procedures, 43,845 strings, 10 segments.
- Overview Evidence: `ev_528637bbdd21d9c8df29aa642e3fe231af026102791a36ad3e071a34236265f4`

The analysis snapshot is saved at `%LOCALAPPDATA%\REA\dso-client-analysis.snapshot.json`. The CLI needed `REA_GHIDRA_STARTUP_TIMEOUT_MS=1200000`; default startup timed out before auto-analysis finished.

## Findings tied to the reported failures

1. The string inventory contains the R225 command names `Commands::NewPlayerCommand`, `Commands::NPCRequestCommand`, `Commands::NPCInfoCommand`, `Commands::PropInteractionCommand`, and `Commands::QuickSlotsInfoCommand`. It also contains the client warning `Received QuickSlotsInfoCommand with invalid count of quickslots`. Evidence: `ev_75eead4dc6c07e006343de493c37cdd5edb1f04a7cf6d071869bc3372e94c79e`.
2. `NewPlayerCommand` log strings reference client function `FUN_1401e706c` (9,495 bytes). Its pseudocode checks the command type, then builds the player and validates player attributes and inventory. The log `Could not decode command (ID: '29', 'Commands::NewPlayerCommand')` occurs earlier in the client decoder, so this handler is downstream and cannot explain a command that failed to decode. Trace Evidence: `ev_833fd1f086001bf829d9a4b7c2499c44637a1bc605f9d0ac5d1854cc4bd3816b`; pseudocode Evidence: `ev_d8f775ec4fcb6f0ccb4961143bd2c8b78624096c0c9e71fe15da2f0f6e208b77`.
3. Correction: the R225 table maps `0x005e` to `MoveCommand`, while `Commands::CraftingResultAcceptanceCommand` is `0x005d` (`docs/command_ids_rel225_13.json`; the unversioned `docs/command_ids.json` is for another build). `services/dispatch.py` routes the dynamically resolved `MOVE_COMMAND` through `_handle_gameplay_move`. The logged `unimplemented gameplay command 0x005e` therefore indicates that the process did not load the R225 command table or ran different source. This conclusion is based on the observed payload ID and local protocol table, not on a REA runtime capture.
4. Current source routes `NPCRequestCommand` (`0x0029`) through `_handle_npc_request` to `_process_npc_interaction` (`services/inventory_interactions.py`), and `decode_simple_gameplay_command` decodes it as a uint32 actor ID (`protocol/gameplay_protocol.py`). The client artifact inventory confirms the corresponding R225 command class exists; it does not by itself prove the server's NPC response is correct at runtime.
5. The client string inventory includes `Received QuickSlotsInfoCommand with invalid count of quickslots` (Evidence `ev_75eead4dc6c07e006343de493c37cdd5edb1f04a7cf6d071869bc3372e94c79e`). The R225 bootstrap already constructs 17 slots, but accepted persisted 18-slot bars and the standalone serializer accepted `slots_per_quickbar=18`. R225 output now truncates only that later-build 18th persisted slot and rejects other non-17 counts; the saved character state itself is left untouched. The client decoder for `QuickSlotsInfoCommand` is at `0x140858dd8` in the same SHA-256-identified artifact.
6. The R225 `NewPlayerCommand::Decode` at `0x140857638` reads one leading uint32 at `+0x10c`, followed by seven uint32 fields from `+0x110` through `+0x128`; `+0x12c` remains at its constructor default. It then reads uint32 vectors at `+0x130` and `+0x150`, a string vector at `+0x170`, six uint32s at `+0x190..+0x1a4`, a uint32 at `+0x1a8`, a uint64 at `+0x1b0`, three uint32s at `+0x1b8..+0x1c0`, a uint64 at `+0x1c8`, and a counted record vector at `+0x1d0`. The previous R225 writer omitted `+0x10c`, `+0x11c`, the `+0x150` vector, and three words in the `+0x190` block, which misaligned the NewPlayer tail and actor context. The R225 reader/writer now follows the recovered sequence and rejects unsupported non-empty `+0x1d0` records. The nested reader at `0x140928fd0` then consumes the player-state structure. Evidence: decoder `ev_c5dd96823dd80b51d1f52d9cd5b7bcf3c5adc6da489769b62ebf20c003031c3f`; helpers `FUN_14083e680`, `FUN_1408403bc`, `FUN_14083edf0`, nested reader Evidence `ev_c48835b86f37ffeaa29c3c3968163eb2ed000da773054a7c25c7fc2d911f4bd3`.
7. `ClientPlayerManager::HandleNewPlayerCommand` copies NewPlayer `+0x110` into `GamePlayer +0x68`; the writer puts the character level there. Its current progression field is `+0x118`; the handler copies `+0x114` into `GamePlayer +0x4e4`, `+0x120` into `+0x4ec`, and `+0x124` into `+0x4e8`. Decoder evidence: `ev_c5dd96823dd80b51d1f52d9cd5b7bcf3c5adc6da489769b62ebf20c003031c3f`; handler evidence: `ev_d8f775ec4fcb6f0ccb4961143bd2c8b78624096c0c9e71fe15da2f0f6e208b77`.

## Limits and next evidence needed

This pass is static analysis of the shipped client. It did not capture a live command exchange or prove end-to-end compatibility. Procedure-name search was not useful for most client functions because the analyzed names are largely generic `FUN_*` labels. `run.py` now prints the selected command table and the R225-sensitive command IDs at startup. The next useful step is to compare that banner with a fresh server log while testing NPC interaction and character entry.

## Follow-up from 2026-10-30 client log

The client reported `DecodeCommand() invalid command ending in multi command 115`; the selected R225 table identifies 115 as `ActorsEnterVicinityCommand`. The server's `encode_actors_enter_vicinity_batch` emitted the actor registration body and actor context but omitted the final `0xff` batch terminator, while its paired decoder explicitly requires that marker. The encoder now writes the terminator. The next client log no longer contains the 115 warning, confirming that framing fix.

That log still reported `CreatePlayer(): Called with invalid id!` and an invalid ending in multi command 29. The decoder actually reads both uint32 vectors (`+0x130`, `+0x150`), the string vector (`+0x170`), and six scalar words at `+0x190..+0x1a4`; an earlier partial reading missed the second vector and three scalar words. The missing fields shifted the NewPlayer tail and actor context. The writer now follows the complete recovered order. Andermant and gold remain in the separate `CurrencyChanged` snapshot.

## Follow-up from the 05:12 client log

The `SetupPlayerAttributes` assertion no longer appears. The new `SetMaxXpLevel(maxLevel > 0)` assertion exposed the NewPlayer XP mapping: `HandleNewPlayerCommand` constructs the client's initial XP event from `+0x114` (current XP), `+0x110` (level), `+0x118` (level XP lower bound) and `+0x11c` (next-level XP upper bound). `CharacterSheetWidget` computes the bar span as `+0x2c - +0x28`, so `+0x118/+0x11c` must be the lower/upper XP bounds. The writer now emits those values there while preserving the duplicated bounds at `+0x120/+0x124` consumed by `GamePlayer`. Evidence: REA handler pseudocode at `FUN_1401e706c` (`dso-client-newplayer-handler.json`) and `CharacterSheetWidget` pseudocode at `FUN_1401204a0`; artifact SHA-256 and decoder evidence are listed above. The client must be rerun to confirm the XP bar initializes.

The 05:24 log advances beyond the XP assertion but reports `invalid command ending in multi command 29`. A full pass over every reader call in `0x140857638` showed the NewPlayer decoder also consumes the second uint32 vector at `+0x150` and three more words at `+0x190..+0x1a4` than the earlier summary captured. The writer and typed codec now emit/read those fields, preserving the travel unlock vector at `+0x130`. This is the latest wire-layout correction; only a fresh client run can confirm that the command ends on the expected batch marker and the local actor registers successfully.

## 2026-11-30: NewPlayer +0x1d0 is the keyed currency wallet

Static disassembly of `dro_client64.exe` (image base `0x140000000`, same
SHA-256-identified R225 artifact as the earlier findings) resolves the record
vector that finding 6 left open:

- `NewPlayerCommand::Decode` (`0x140857638`) calls helper `0x14083edf0` for the
  field at `+0x1d0`, then helper `0x140928fd0` for the player-state structure.
- `0x14083edf0` reads a `uint32` count via `0x140bb9ea4`, rejects counts above
  `0xf4240`, reserves count 16-byte elements in the destination vector, and
  reads each element with `0x14095f3f8` before inserting it via `0x14083747c`.
- `0x14095f3f8` reads a `std::string` at record offset 0 (`0x140bba140`) and a
  `uint64` at offset 8 (`0x140bba23c`, bit width `0x40`). The string reader
  (`0x140bba084`) uses a `uint16` length prefix followed by that many bytes,
  matching `BitWriter.write_string`.

So `+0x1d0` is `vector<pair<string, uint64>>` -- exactly the keyed wallet
previously delivered by one `GameCurrencyChangedCommand` per resource. The
server writer and typed codec now emit/read those records from
`encode_new_player(..., game_currencies=...)`, and map entry no longer sends
any `GameCurrencyChanged`; the client's "currency gained" feedback is
therefore not triggered by restoring balances. Live gains (loot, purchases,
CMS grants) still use `GameCurrencyChanged`, as in retail.

## 2026-11-30: HitCommand topology drives the local player's damage flinch

Static disassembly of the same SHA-256-identified R225 client:

- `Commands::HitCommand` is id 106 (`0x6a`) in `command_ids_rel225_13.json`;
  `HitCommand::Decode` is at `0x1408565e0` (vtable `+0x28` of `0x14100aed0`).
  Its object layout is `+0x20` server tick, `+0x28` tag vector, `+0x48/+0x49`
  block/critical bits, `+0x4c/+0x50` current/maximum health, `+0x54` damage,
  `+0x58` damage type, `+0x5c/+0x60` attacker/source, `+0x64` skill id,
  `+0x68` impact strength, `+0x6c/+0x6d` field_80/field_81, and `+0x70` the
  combat-text string. This matches the server's `protocol.combat_protocol.Hit`
  wire order.
- `HandleHitCommand` starts at `0x1401a0268`. At `0x1401a060a` it compares the
  hit actor with `+0x5c` (attacker). A self-addressed Hit reaches
  `0x1401a0821`, where `+0x6d` (`field_81`) routes it into the player-hit
  branch at `0x1401a0630`. That branch builds the local player's damage
  feedback even when `+0x54` damage is zero and the text is empty. Non-self
  Hits with `field_81` clear fall through the block/critical/text path at
  `0x1401a082b` instead.
- `ActorStatsUpdateCommand::Decode` at `0x14085529c` reads only two floats
  (`+0x20`, `+0x24`), so a Hit remains the only command that can carry a
  maximum-health value to the client.

Consequently the `late-map-vitals-sync` and `player-vitals-max-reconciled`
Hits now use attacker/source 0, zero damage, empty text and `field_81=False`.
The previous self-addressed envelope stays available as
`DSO_VITALS_SILENT_MODE=self` for A/B comparison.

## 2026-11-30: Frozen Sphere mana restore must not send a Hit at all

The remaining flinch happened after Frozen Sphere's final explosion. The
source is status effect `3552`,
`mage_frozen_orb_final_explosion_mana_talent_aura_effect`, whose start
program is `CurrSkillResource:$0,absolute`. The server still restored mana
correctly, and `DSO_PLAYER_FEEDBACK_DAMAGE=0` zeroed the popup's damage field,
but the client still received a `ResourceMage` `HitCommand` addressed to the
local player. Given the `HandleHitCommand` routing above, that command alone
is sufficient to enter the player-hit branch.

The fix is therefore not a different damage or attacker value: the popup Hit
for this one effect is suppressed entirely. The resource delta is still
applied and published with `ActorStatsUpdate`, and the published vitals pair
is recorded so a later pool republish is not mistaken for a change that needs
another Hit. All other resource popups (including Ranger's Mightystab
concentration popup) remain unchanged.

## 2026-11-30: attribute summon damage text to the player on R225

On the same `release225_13_64b` client (SHA-256
`ebfbf384da3c22a7a177997cc54ca55bd6e4c4b28a3775448ad04610d8482b1f`),
`HandleHitCommand` at `0x1401a0268` uses Hit `+0x5c` (attacker) to classify the
normal hit-text path. For a player-created turret, the turret actor is not the
local player's actor, so the R225 client does not treat it as the player's
outgoing damage text. Hit `+0x60` (source) plus positive `+0x68` (impact
strength) instead creates a separate `AddCombatValue` at the source actor;
that produced a value over the dwarf that looked like healing.

For positive summon hits, the wire `Hit` now names the summon owner as both
attacker and source, and keeps `impact_strength=0`. This leaves authoritative
damage applied to the target actor while routing its combat text through the
local-player attacker path and avoids the separate self-value popup. Kill
attribution and turret skill animation commands retain their actual turret
actor IDs.

Evidence: REA pseudocode for `0x1401a0268`,
`ev_18cbe0bfd56ace5c2b2237763d704bee2d10df3bb7dd3a3a2d8f1878863d9b4a`;
the latest attached server log confirms positive turret damage and target HP
reduction but cannot itself confirm client rendering.
