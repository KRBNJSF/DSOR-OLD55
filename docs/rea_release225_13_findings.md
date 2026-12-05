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

## 2026-12-05: crafting result acceptance and inheritance

The running `release225_13_64b` client has SHA-256
`ebfbf384da3c22a7a177997cc54ca55bd6e4c4b28a3775448ad04610d8482b1f`, matching
the client examined by REA. Its command table maps `CraftingCommand` to `0x005b`,
`CraftingResultCommand` to `0x005c`, and
`CraftingResultAcceptanceCommand` to `0x005d`. REA located the acceptance
decoder at `0x1408555e4`; its pseudocode reads one boolean from the command into
the object at `+0x20` (`ev_440b2a6fb1d394fec2409af503207e8ed517bc88e3d88148c9b374ff7742843e`).
The class-name lookup also identifies `Commands::CraftingResultAcceptanceCommand`
at `0x141009d58` (`ev_f9120674d297f777ea6628a1aab2ee88373dd1726239840e75d3fec28ddb353b`).

The attached R225 server log records `inherit_epic_cloaks_recipe` producing one
result. The supplied client screenshot describes inherited enchantments and
shows a Revert control. In the server implementation, crafting results were
previously committed before this acceptance command was interpreted. Crafting
and two-item enchantment-transfer results are now staged until acceptance; a
revert resynchronizes authoritative inventory and currency, retaining the
inputs. Inherited enchantments now come from distinct eligible donor items, and
the output slot type is selected from the intersection supported by every
input.

The decoder establishes that the acceptance command carries a boolean. The
meaning `true = accept` and `false = revert` is inferred from the command name
and the visible UI; no live client click or corresponding packet was captured.

## 2026-12-05: fix the crafting-result wire body

The supplied server log confirms the crafting request reaches
`inherit_epic_cloaks_recipe`, then reports `prepared ... awaiting result
acceptance`. The matching R225 client log rejects command ID 92
(`CraftingResultCommand`) while decoding it. The opcode is correct: R225 maps
this command to `0x005c`.

REA pseudocode for the exact client SHA above shows that the result decoder at
`0x140855624` reads, in order, a byte at `+0x20`, a value at `+0x30`, a byte
enum at `+0x180`, a counted relation collection at `+0x188`, then 32 bits at
`+0x1a8` (`ev_7b1b9ce968d2687a49b54a37511587a58e046170867ae79a8974f9a92378d497`).
The `+0x30` value uses the same client reader as `NewItemCommand`; decompiling
that reader shows it decodes one `ItemInfo` structure directly, with no item
count prefix (`ev_e5c447853823328eea2e51462b65ac06ecb05f42a5eabc7b80f2bcc4e85e3f9b`).
The server had written a uint32 item count before the item, shifting every field
and causing the client decode failure. The result-type reader accepts byte
values 0, 1, or 2 and rejects 3 (`ev_b66c343b9548b62ddf5bed8b3d4c444aef25202072c42f15e3be4aa74b1edd8d`).
The previous server value `3` was independently invalid. REA also confirms the
relation field is a counted sequence (`ev_1312f16d192cb614432030651e2bf5d26409695e22ff687e2e25e7e0bcd2436d`); the inheritance recipe sends it empty.

The server now encodes one result `ItemInfo` directly and validates the R225
result-type byte. It uses value `0`, the default valid value; REA confirms its
wire validity, but the UI-specific meaning of values 0, 1, and 2 remains
unverified. The client has not yet been rerun against this corrected packet.

## 2026-12-05: send the preview crafting state

The next client run decodes `CraftingResultCommand` but logs
`RecipeBookWidget::RefreshCraftingSlots() - unexpected result state '0'!`.
REA finds that string at `0x140e8f280` and traces it to
`FUN_140484244` (`ev_9a26db23a9abab655b98cf29055312fcab758c60cd979554b9cea7e201173612`).
The function's embedded assertion signature names the state argument as
`Game::CraftingState::Id`. Decompilation shows state `1`
stores the result item and selects the result-preview path; state `2` handles
the later result path; `-1` clears the widget. Other values log the unexpected
state (`ev_a423ea260f4e0ed8974223fe9d87d702b870fb16b555c8319aae17b03e9f675b`).

Both server crafting paths now send state `1` for the result preview, which is
the state that exposes the result and Revert control. This follows the client
state machine; a new client run is still needed to confirm the complete
accept/revert round trip.

## 2026-12-05: prevent crafting-revert storage-slot replay

The latest client log shows `InventoryProperty::OnGetItem` failing to resolve
item ID `16248828`, followed by a `Storage slot is occupied` assertion in
`Game::Inventory::AddItemAtStorageSlot` at `inventory.cc:906`. REA traced the
assertion text to the client inventory method and decompiled it: before adding
an item, it checks `HasItemAtStorageSlot(slotIdx)` and asserts if that slot is
already allocated (`ev_02455f3d291e0607ac3fc2dcfed6a79134a5fc730a26e0e56015b51032c92412`,
`ev_9d558cf2cbd2db0b6556d10dfb2ec63c3360ef5d89e3a499d11a5df5730deea4`).

The previous rollback sent a full pre-craft `InventoryInfo`, including every
unchanged storage map. The client applies storage allocations as slot additions,
so replaying those maps can hit the occupied-slot assertion. A sparse rollback
was briefly introduced, then superseded after the newer report showed the
result still appeared in inventory: the server was sending the completed
mutation in the preview response itself.

At that stage, the flow sent only state-1 `CraftingResultCommand` while a
result was pending. It left inventory and currency unchanged until acceptance.
Revert sent no `InventoryInfo`; it synchronized currency and sent state `-1` to
clear the preview. This removed the storage-map replay from the revert path.
Acceptance sent the staged inventory delta before state `2`. The later correction
below adds the required partial ingredient consumption for inherited-enchantment
crafting.

The attached server log records the preview at 21:09:30.777 and has no later
accept/revert line; the client log records the missing item warning at 21:09:44
and the slot assertion at 21:09:56. Those logs do not prove whether the crash
occurred while applying a server revert response or in the client's local
revert action. A new client run is required to confirm the no-replay revert path
and complete round trip.

## 2026-12-05: keep the result out of inventory until accepted

The newer 22:25:16 server log again ends with `prepared ... awaiting result
acceptance`; it contains no `accepted` or `reverted` line. The user reports
that the crafted equipment still appears in inventory and cannot be reverted.
The source packet explains the premature appearance: both crafting paths sent
`InventoryInfo` with the completed mutation before `CraftingResultCommand`, so
the client received the new item and consumed-input delta while the result was
still pending.

Both paths now send only the state-1 `CraftingResultCommand` for the preview.
The pending mutation, output item allocation, and currency debit remain server
side until `CraftingResultAcceptanceCommand` is accepted. Acceptance then sends
the inventory mutation, currency update, and (for two-item enchantment
transfer) the item updates and finalization snapshot. Revert sends the currency
state and a state `-1` result-clear command without replaying inventory slots.
The new 22:24:52 client log has no post-craft lines, so it
does not establish whether the client sent command `0x005d`; that must be
checked in the next run.

The same `RefreshCraftingSlots` decompilation shows state `2` validates the
result, runs its completion path, and clears the preview state; state `-1`
only clears the preview. The server now sends state `2` after publishing an
accepted inventory mutation and state `-1` after synchronizing currency on
revert, so the client widget leaves the pending preview. The state-2 path looks
up the result item's ID in client
inventory; REA decompiles that lookup as `Game::Inventory::FindItem` and shows
it rejects an invalid ID (`ev_1ff9fc78ce2cc22c80cd83d03e71532ff39da1efc2de782b884020dd478f7a16`).
This confirms the accepted inventory delta must arrive before the state-2
completion command.

REA also decompiled the warning's `InventoryProperty::OnGetItem` implementation
at `0x14013ea28`: it looks up the requested ID in the inventory item's ID map;
when absent, it logs and leaves the `GetItemById` request unanswered
(`ev_50c148c21b42dfc4ae1c9d1465ec447ee820e104710ede66e7f2da89c775143f`). The
log does not identify the caller, so the missing ID cannot yet be attributed
specifically to the craft result or to one of the selected inputs.

For inherited enchantments, `RecipeBookWidget::RefreshCraftingSlots` receives
the result item and an array typed by its embedded signature as
`Game::PassedOnEnchantment`. At `0x140484244`, the function forwards that array
to a helper with the widget-state address `this+0x418`; this function does not
iterate the relation records itself. The same decompilation shows state 1
stores the preview `GameItem`, while state 2 resolves the accepted item from
inventory and completes the result. State 2 then calls `0x140477a24`, which
the embedded assertion identifies as `RecipeBookWidget::AddItemInFreeSlot`.
That method stores the item in an empty workbench slot and delegates slot
population to `0x1404778ac`; it also does not read the relation array itself.
The next data-use candidate is that slot-population helper. REA decompilation
of the R225 serializer
shows a count followed by two 32-bit
values per record (`ev_20ba3cf33584b434a74cd00f6ac16cc3f82c86b940f4ccfb3eeed97eb9f939c`,
`ev_b1508b06c163823fb32ac4415cd1bf02a6e07e5519cfad170af466146e0b52b2`). The
exact meaning and order of those two values are not established by the recovered
client pseudocode; the helper and later reader still need to be traced. The
server's dynamic recipe copies selected source enchantments into the result
`ItemInfo`. R225's `ItemInfo` writer serializes the enchantment count and each
concrete value, kind, tier, origin level, and template ID; the latest server
log also records four concrete result lines. In state 1 the widget stores the
preview `GameItem`. Therefore the server has generated and serialized actual
enchantment values. The remaining question is whether the client needs the
relation records to render those lines as inherited or show their source
provenance. The only screenshot with generic placeholders predates the later
CraftingResult status/state correction, and there is no post-correction tooltip
capture. The undocumented relation values are not guessed. Evidence:
`ev_a423ea260f4e0ed8974223fe9d87d702b870fb16b555c8319aae17b03e9f675b` and
`ev_66e112c9653ba55ca6b211a1646322ec41c9624f24f2b6e4abfdf9b93eb8ddfb`.

## 2026-12-05: use the CraftingResult status and state fields correctly

The newest screenshot shows a generic Legendary Cloak preview with four generic
inherited-enchantment lines and a disabled Revert button. The attached server
log ends after preparing the result and contains no acceptance command.

Further REA decompilation of the R225 command handler at `0x1401c028c`
(`ev_5fa8cdc629733865f0534997b087573bc4c69ac2235c9c24c129ec829ca6143d`)
shows the first byte at command offset `+0x20` gates result processing: only
status `0` reaches the temporary-result creation and the call to
`RecipeBookWidget::RefreshCraftingSlots`. That call receives the state enum
from offset `+0x180`, not the first byte. The previous server packet used
status `1` and state `0`, so the client skipped preview refresh entirely. This
explains both the generic result display and the disabled Revert control.

The enum decoder at `0x14095f330` (`ev_b66c343b9548b62ddf5bed8b3d4c444aef25202072c42f15e3be4aa74b1edd8d`)
accepts signed states `-1`, `0`, `1`, and `2`; wire byte `0xff` becomes `-1`,
while `3` is rejected. Preview now sends status `0`/state `1`; acceptance sends
status `0`/state `2`; revert sends status `0`/state `-1`. The final `Id<GameItem>`
at offset `+0x1a8` is passed through to the widget. Its state-2 path looks that
ID up in inventory, so preview/completion now carry the result item ID there.

The corrected preview state causes the client to build a temporary item from
the transmitted `ItemInfo`, which already contains the generated and inherited
enchantment values. The two-word `PassedOnEnchantment` relation records remain
unpopulated because their source/destination semantics have not been recovered;
the visible client result must be checked after this packet-field correction
before changing that separate metadata.

## 2026-12-05: inheritance-craft revert and acceptance semantics

The latest attached server log records Revert (`0x005d`, accepted=false)
clearing the preview without changing inventory, followed by an Accept command
that failed because `_sync_inventory_live_health()` tried to acquire
`flow_lock` while the acceptance handler already held it. The handler now
releases `flow_lock` before synchronizing the staged inventory, then reacquires
it and validates that the pending result and source snapshot are still current
before committing.

For the four-input inherited-enchantment recipes, Revert now applies a sparse
inventory delta that consumes input IDs in slots 3 and 4 while keeping slots 1
and 2. The full staged mutation remains untouched for Accept: accepting consumes
all four inputs, adds the crafted result, and charges the staged currency cost.
Other recipe reverts do not consume these trailing ingredients. The crafted
result ID remains reserved after Revert so a later item cannot reuse the
preview's ID. A fresh client run is still needed to confirm both outcomes on
the wire.

## 2026-12-06: preserve live health in Revert deltas

`InventoryInfo` serializes health even when its item/storage collections are
sparse. Revert now copies live combat HP into its partial delta before sending
it, preventing an inventory update from restoring stale health. Crafting logs
now include kept/consumed input IDs, result ID, and each result enchantment's
template, kind, tier, value, and auxiliary value. Compilation and
`git diff --check` pass. A new client run is still required to confirm the
Revert/Accept outcomes and whether the client renders concrete enchantment
values in the tooltip.

## 2026-12-06: scale Combine prices and apply membership discounts

The attached client screenshot shows the inherited-cloak Combine quote at
level 55 with a 35% discount: `44g 95s 40c` and `463` Andermant. The previous
server log instead records the undiscounted recipe base `price=(0, 2800, ...)`
for gold, and the same base amount would have been debited on acceptance.

The authoritative `_Template_CraftingRecipes` row for
`inherit_epic_cloaks_recipe` has `PriceVC=2800`, `PriceRC=102`, and marks both
price fields `ToPlayerAndTierLevel`. At level 55,
`_Template_DynamicLevelCosts` provides VC multiplier `247.0` and RC multiplier
`6.989999771118164`. `_Template_Privileges` gives Premium a `0.25` crafting
discount and Deluxe `0.35`. Applying the Deluxe discount and the client's
nonnegative nearest-integer rounding gives `2800 * 247 * 0.65 = 449540` gold
units and `102 * 6.99 * 0.65 = 463.437`, rounded to `463` Andermant. These
values match the screenshot's currency quote.

Recipe decoding now recognizes both scaling modes, obtains the level-specific
dynamic multipliers, and applies the active membership's static-data discount
before charging. A later attached server run confirms the prepared and accepted
records both calculate `membership_discount=35%` and
`price=(0, 449540, ...)`, but the code at that time applied the debit only on
acceptance.

## 2026-12-06: charge the Combine price when the preview starts

The user clarified that pressing Combine must take the quoted currency before
the Accept/Revert decision. The crafted item and input mutation still remain
staged until Accept. The server now commits and sends the discounted wallet
balance in the same response as the preview, then persists that charge. Accept
publishes the staged inventory without charging or restoring an older wallet
snapshot. Revert retains the already-paid Combine price while applying the
recipe's two trailing ingredient consumption. Enchantment-transfer previews
keep their separate staged-cost behavior.

The latest attached runtime log predates this timing change: it records the
prepared line at 00:23:21 and acceptance at 00:23:24, but does not log wallet
values. A fresh run should queue account state with reason
`workbench combine cost charged` when Combine is processed (the save log is
emitted before the `prepared` line), and the accepted line must not result in a
second currency change.

## 2026-12-06: runtime confirmation of Combine, Revert, and Accept

The newest attached run records `workbench combine cost charged` before every
`prepared` preview, with `charged_at_combine=True`. It then records two
successful reverts: each kept the first two input IDs, consumed the third and
fourth, and synchronized currency while clearing the preview. A third Combine
used Andermant (`price=(463, 0, ...)`) and was accepted; the accepted record
consumed all four inputs and published the prepared result ID. This confirms
that acceptance does not defer or duplicate the Combine payment. The user
reports no issue observed in the latest run. The server log also records four
concrete enchantment values for each generated result; it does not itself
capture the tooltip pixels, so client-side rendering confirmation comes from
the user's runtime report.
