# Release 225 implementation ledger

Target: release225_13 x64, SHA-256
`ebfbf384da3c22a7a177997cc54ca55bd6e4c4b28a3775448ad04610d8482b1f`.

## Current pass (2026-11-30)

- Default command table is R225. Combat marker defaults and event schedule
  follow the selected build; explicit environment overrides take precedence.
  The R225 event schedule is now included in installed package data.
- Actor-request queue coalescing uses the resolved command ID rather than a
  literal opcode.
- `tools/audit_rel225_coverage.py` indexes all 317 recovered commands against
  AST `command_id` calls and saved native serializer addresses. At this pass,
  237 commands have source references and 80 have no such site. These counts
  do **not** establish implemented dispatch or feature parity. Wire-layout
  flags are true only for entries with a reviewed evidence path in the audit
  script; native-session flags remain false until exercised in game. See
  `rel225_command_coverage.json`.
- Quick group resurrection uses R225 opcode `0x0121`. The client encoder and
  decoder both read/write the target actor ID as one 32-bit field. The server
  checks group and instance membership, then applies the same-spot respawn
  path for free and consumes one `HealthRestoreInstant` resurrection item
  after the revival is published. A live-client test is still pending.
- Legacy skill talents use `StatusEffectId`, with no `MaxLevel`, `GroupId`,
  `Category`, per-rank price or stack-effect columns. `TalentDatabase` now
  projects that schema into single-rank definitions, preserving the authored
  unlock cost, class, unlock level and effect. Modern columns retain precedence.
  All 257 actual skill/general/trait/focus definitions load and resolve their
  base effect IDs in the supplied static database.
- Native `SelectTalent::Encode` at `0x1409368c0` ends by writing the string at
  object `+0x20` through `0x140760c54`. `Decode` at `0x140936678` reads that
  string through `0x140bba140` and returns; neither transfers a rank word.
  Source: `client_rel225_13_serializers.json` for the identified executable,
  corroborated by local PE/Capstone inspection of the string writer. The R225
  codec now treats a request as one rank and rejects extra trailing words.
  This server accepts only the R225 request layout.
- `_Template_TalentXPLevelSkill` does not exist in the legacy database. The
  fallback mirrors the available authored skill progression curve: one point
  per character level, including level 1. This prevents the server from
  accepting allocations beyond the client's level-based budget.
- Actual legacy wisdom data awards nine starting points (`WisdomLevel0`, XP 0).
  The integration test spends those points, rejects overspending, then permits
  another rank after adding earned wisdom. It also checks skill allocation,
  effect installation and duplicate single-rank rejection.

## Validation boundary

With `DSO_COMMAND_IDS=docs/command_ids_rel225_13.json`, these tests passed:
`test_legacy_talent_service`, `test_legacy_talent_definitions`,
`test_release_profile_defaults`, `test_rel225_command_ids`, and
`test_legacy_static_compat`: **18 passed**.

Kingshill bootstrap internally round-tripped 247 commands for each of the four
classes (IDs 0..3). This checks the server's paired codecs, not native acceptance.
The actual tutorial `a0001_start_tutorial_dun` also internally round-tripped
91 commands for the mage. An earlier attempt with the nonexistent map name
`a0100_tutorial` failed route resolution.

An initial broader sample had 19 passes and 20 failures. Modern fixtures refer
to missing legacy items and level-100 progression, so this is not a green
full-suite result. Native REA batch decompilation of six talent decoders timed
out after 300 seconds; no successful decompilation evidence is claimed for it.

## Requested scope still requiring end-to-end verification

| Area | State / remaining work |
| --- | --- |
| Every network command | Complete per-command direction, inherited schema, routing, validation and native-session evidence; inspect 89 commands without resolution sites. |
| Skill / wisdom trees | Allocation integration tested; verify native UI, category-zero point representation, reset costs, presets, persistence/relogin and original skill award policy. |
| All skills and effects | Existing effect/combat runtime needs a content-wide audit of modifiers, summons, timing, resource costs and damage. |
| Monster spawns / drops | Existing map/AI/loot systems require actual legacy-map population, kill and pickup tests, including event populations. |
| Gems / runes / jewels | Existing legacy-category work needs socket operation, calculation, stacking, equip/unequip and native-client verification for actual legacy items. |
| Crafting / workbenches | Trace each available legacy operation, recipe/cost rules, acceptance/rejection and inventory transactions. |
| Item upgrades | Existing legacy operation mapping needs native request/response and currency/rollback verification. |
| Events | Profile schedule selection is fixed; verify each legacy event's activation, populations, travel, progress and rewards. |
| CMS | Existing build gates need a full audit of legacy content editing and resulting runtime state. |
| Costume / pet / mount | Existing selections need native equip/use/persistence and visual synchronization tests. |
| Server authority | Audit each mutation for ownership, bounds, costs, atomicity, persistence and broadcasts; UI playback alone is insufficient. |

No complete R225 compatibility or original gameplay parity is claimed.

## Talent assertion and missing dispatch follow-up

The supplied 13:17 log successfully allocates `mage_magicmissile_talent1`,
followed by a native `TalentManager::GetTalentInfo(id)` / `id.IsValid()` assertion.
The shared response record codec was still using the later build's
`rank:u16, field_04:u16, resource:string` layout. In R225, helper `0x14096c900`
reads one byte and a string; `0x14096c948` writes that same pair. Extra zero
bytes from the old prefix cause the client to read an empty string. Both the
full snapshot and branch-3 skill refresh now use the recovered legacy layout.
Ranks beyond uint8 and nonzero later-only field_04 are rejected for R225.
Static instructions and artifact hash: `client_rel225_13_talent_records.json`.
The malformed bytes were outgoing serialization, so persisted domain talent
selections do not need to be deleted to apply this correction.

`SendQuickbarsCommand` (R225 `0x012c`, encoder `0x140888ba0`) has no body and
previously fell through gameplay dispatch. It now returns saved QuickSlotsInfo
and QuickbarInfo including the lock mask, through both map and direct-login
routes. Extra request bytes and requests before initialization are rejected.
The direct-login route now also dispatches the existing LockQuickbar handler.

Validation: 27 focused tests passed under the explicit R225 profile; 13
protocol/ingress/quickbar regression tests passed under the captured builtin
profile. Kingshill's 247-command bootstrap still internally round-trips.
Native-client restart and repetition of the reported click remain necessary
to verify that the assertion is gone in execution.

The updated resolution inventory has 229 referenced commands and 88 without
resolution sites. Many remaining entries are server-to-client or backend
commands; they must not all be accepted as gameplay requests. No new runtime
`unimplemented gameplay command 0x...` line was supplied in this follow-up;
the 13:17 excerpt is a successful selection log, followed by the screenshot.

## Skill/wisdom effects missing on the character

Talent selection, removal, preset activation, resets and cooldown messages
targeted the fixed captured actor `0x103c1`. The second character uses a
different actor index, and map re-entry advances the actor generation. These
messages now resolve the current session actor for both the enclosing command
and effect causer. Talent effects also use the actual character level; the old
level-100 default was being clamped to level 1 by the R225 serializer. Restored
talents on map entry now receive the actual level as well.

After publishing a talent change, the service reconciles live maximum health,
resource and regeneration with the recalculated stats. This applies to
allocation, deselection, preset activation and both reset paths.

The new real-content integration test uses character two at generation two
(`0x203c2`), verifies outgoing effect target/causer/level, and exercises:
Magic Missile +0.05 resource fraction, its added user effect, +45% skill damage,
wisdom damage/health/resource increases, preset reconstruction, cache updates,
and removal of wisdom bonuses from live pools on reset. With the other R225
focused checks, **29 tests passed**. An additional modern skill-timing run
had 24 failures and 5 passes because it refers to absent modern skill IDs
such as `magicmissile` rather than `mage_magicmissile_default`; it does not
establish a green full-suite result. Native-client display/playback remains
to be checked after restarting the server and reconnecting.

## Payload / booking / CMS compatibility

- CMS currency choices now come from the selected R225 content. Fixed wallets
  remain available; keyed wallets must have an `ItemCurrency` resource in the
  installed database. Unsupported currencies are rejected before creating a
  booking, including inside a batch. `/api/status` and the status page expose
  the active command-table build.
- CMS item/currency grants, OCP settlement, regular reward payloads, CMS level
  refresh and honor refresh now target the current generational player actor.
  Booking preparation includes actor identity in its stale-state token.
- Booking and reward batches publish only final item IDs, resolve chained
  stack replacements back to objects already known by the client, and present
  each awarded amount using its final item ID. R225 storage grants omit
  unchanged equipment allocations instead of reinitializing equipped items.
- Batch notification IDs have a separate prefix/index namespace, avoiding
  collisions with another booking's first notice. The echoed parent receipt
  and index are checked against the GUID and the session's delivery receipts;
  repeated acknowledgements cannot credit the reward again. Original first
  notification GUIDs retain their format.
- The undefined `offers` access after sending an OCP booking notification was
  removed. OCP confirmation now completes with the real R225 notification
  codec. Gold bounds follow the uint64 payload rather than uint32.
- Later-only raw request IDs `0x0148` and `0x0149` are unavailable under R225;
  their standalone reward decoders also reject unavailable commands.
- CMS level decreases now reconcile live pools as level increases do.

Validation uses the actual legacy potion/equipment templates: HTTP CMS catalog
and booking routes, unsupported-currency rejection, offline configurable
equipment delivery, live same-stack batch delivery, receipt replay, final
payload IDs, actor generation, uint64 gold, and real OCP request/confirmation
encoding. The final focused run passed **42 tests**. The 247-command Kingshill
bootstrap still internally round-trips; the CMS JavaScript syntax check and
`git diff --check` passed. These do not substitute for native-client playback.

The initial broad CMS sample had 79 passes and 15 failures. Most failures
refer to absent R261 item templates or optional custom admin buff data. Its
Windows HTTP connection-abort failure did not reproduce in the focused HTTP
rerun. A complete green full-suite or all-feature CMS parity is not claimed.

## Urban maps announced as wilderness

`StaticGameDatabase.gameplay_map_ruleset` looked up the later `AreaType`
column, absent from R225. Its NULL fallback announced every legacy map with
combat ruleset 1, including cities. The compatibility projection and temporary
map-template view now restore `Hub` for 18 explicitly listed map identities.
Map-load packets use ruleset 5 for them on both CharacterServer and the
direct LoginGameServer path, including logical city access aliases. Authored
modern `AreaType` continues to take priority. Combat difficulty aliases keep
their existing unspecified ruleset 0 behavior.

Seventeen shared map identities were checked against the supplied later
`_Template_MapTemplate.AreaType='Hub'` export at
`C:\Users\tolga\Desktop\DRASA_SERVER\data\db\static.db4` (SHA-256
`f97ca5025d9189772f7b60345db8717b332036f602dd0eb7d28d53fb7ad828f5`).
Installed legacy layouts corroborate the populated town maps' lack of monster
and spawn-area rows. `e_time_01_main_hub` is an explicit reconstruction choice
from its legacy hub layout (six NPCs, no monster/spawn-area rows), not a
recovered native area-type field. Menu/home/preview map identities are retained
from the shared metadata as well. No city/hub/village substring heuristic is
used; `a0700_hidden_village_dun` and `a0702_kingscity_past_dun` remain combat.

Validation: 34 focused tests passed, including the actual urban map-load
bytes, combat maps, both routes' alias behavior, read-only compatibility
views, modern-data precedence, hub return, immediate city logout and talent
regressions. The logout test now resolves SwitchMapCommand from the selected
build instead of assuming the R261 opcode. Kingshill's 247-command bootstrap
still round-trips. Native-client map-title verification requires server restart
and re-entry into the map.

### Correction after the Arena label report

The preceding fix restored city classification but incorrectly reused the
R261 numeric hub value 5 in R225 map-load packets. The user observed Arena.
Direct static analysis of the exact R225 executable now establishes the
native string-to-rule mapping at `0x140741ae0`: `hub=3`, `privatehub=4`,
`teamdeathmatch=5`. The UI label switch at `0x14051ebf0` independently chooses
`MapTypeHub` for 3/4 and `MapTypeArena` for 5. Instructions, resolved strings,
full mapping and binary hash are saved in `client_rel225_13_rulesets.json`.

Both map-load paths now translate the internal server hub category 5 to
R225 wire value **3**. Server safe-zone checks retain their category 5, newer
clients retain their existing wire value, and explicit arena overrides bypass
the area translation. This supersedes the prior map-load value and tests.
Validation: **38 tests passed**, checking actual city/alias packet bytes on
both routes, unchanged newer-client output, explicit arena-5 preservation,
hub return, immediate city logout and talent regressions. Native-client
re-entry is still needed to observe the corrected label in execution.

## NPC follow-up and command boundary errors

The supplied 13:52–13:53 R225 client log reports invalid QuestLogInfo actor
808452115 and invalid endings for 139 and 44, plus missing additional server
data for ActorStatsUpdate 122. Static inspection of the same client establishes:

- Quest record `0x14095d640` reads string, u32, state byte, u16, counted u32
  progress, final u32; there is no later tracking string. The R225 writer and
  reader omit that string so the following actor/context and NPC command stay
  aligned. Timestamp information remains in persisted quest state.
- MonsterUpdate decoder `0x140857084` reads three u32s, not the later pair of
  u64s and three u32s. Standalone and vicinity codecs now share that layout.
- ActorStatsUpdate decoder `0x14085529c` reads two float32 values; the client's
  log confirms it then expects additional server actor context. The R225
  single-command and vicinity batches now carry that actor. The vicinity
  writer also no longer writes the modern actor context twice.

Six independent packet-boundary tests passed, including a two-quest snapshot
immediately followed by NPCInfo, exact actor/monster bytes, and consecutive
actor-stat updates in legacy/modern vicinity batches. With nearby talent/CMS
regressions, 20 tests passed; Kingshill's 247-command bootstrap round-tripped.
The user subsequently reported NPC interactions working. This does not claim
all other warnings in the supplied log (including actor-1 currency and content
warnings) have been resolved or provide a complete new native runtime trace.

## Workbench, item upgrade, and dynamic actor resolution

- **R225 Workbench recipe loading schema fixes:**
  - `_Template_CraftingRecipes` in R225 does not have `PriceUC`, `FactorUC`, or
    `AchievementReference`. Direct key lookups on SQLite `Row` previously threw
    `IndexError` or `OperationalError`, crashing any workbench craft attempt.
  - `_load_recipe_cached` now tests column existence and safely defaults `PriceUC`
    to 0 on legacy databases.
  - `load_enchantment_transfer_factor` safely handles the absent `FactorUC` column,
    defaulting to 1 for R225 core crafting (Pristine, Soul, Draken cores).
  - `_recipe_unlock_achievements_cached` gracefully returns an empty tuple when
    `AchievementReference` is absent.
- **Dynamic session actor ID resolution across inventory operations:**
  - Implemented `_inventory_actor_id(s: Session) -> int` in both
    `InventoryInteractionService` and `InventoryMapService`.
  - Replaced hardcoded `LOCAL_PLAYER_ACTOR_ID` (`0x103c1`) across salvage, glyph
    removal, workbench crafting, enchantment transfer, item movement, stack splits,
    storage swaps, item level upgrades (glyphs), socket unlocks, and gem insertion/removal.
  - Packets (`InventoryInfo`, `CurrencyChanged`, `ItemInfo`, `CraftingResult`) now
    reliably target the active generational player actor (e.g. `0x203c2` for character 2).
- Validation: **64 tests passed**, including the new `test_rel225_workbench_and_inventory.py`
  suite verifying R225 recipe loading, core crafting factor, session actor resolution,
  and mob drop generation across all 4 classes.

## R225 monster loot and drop generation restored

- **Equipment candidate discovery under legacy schema:**
  - `_eligible_equipment_uncached` previously filtered on `IconConfiguration == 'item_equipment_base'`,
    which does not exist in R225 `_Template_Item`, returning 0 eligible equipment items for every monster.
  - In R225, equipment templates are authored as `{class}_basic_*` and `all_basic_*`
    (with class names `warrior`, `mage`, `ranger`, `dwarf` in `CharClass`), rather than
    `{class}_base_*` and `all_base_*` (with class name `Dragonknight`).
  - Added canonical class alias resolution (`Dragonknight -> warrior`, `Spellweaver -> mage`,
    `SteamMechanic -> dwarf`) and supported both `_basic_` and `_base_` prefixes.
  - Guarded against missing `IconConfiguration`: checks it when present (R261), but does not
    reject legacy items when absent.
  - In R225, `_eligible_fixed_rarity_equipment_uncached` now recognizes Unique items across
    all legacy equipment categories (`Armor`, `Weapon`, `SmallWeapon`, `Wrench`, `Absorber`,
    `Shield`, `Book`, `Orb`, `OffenseQuiver`, `DefenseQuiver`, `Jewelry`).
  - `force_drops` now gracefully skips unavailable fixed rarities (`Set` and `Mythic` are not
    distinct `DefaultRarity` strings in R225).
  - Normal mob and boss loot generation verified on live R225 database (e.g. Heredur drops
    health globes, gold, and level 17 weapons, rings, and armor).

## Mounts, pets, costumes, and stickerbook customization

- **Opcode resolution for UseStickerBookItemCommand:**
  - `_handle_use_stickerbook_item` previously recorded state under hardcoded `0x0135` (R261 ID 309).
  - In R225, `UseStickerBookItemCommand` is ID 306 (`0x0132`). The handler now dynamically records
    and accepts `USE_STICKER_BOOK_ITEM_COMMAND`.
- **Dynamic actor targeting for cosmetic status effects and customization:**
  - `_toggle_switchable_sticker` (costumes, pets, decorations), `_handle_add_stickerbook_from_inventory`,
    `_handle_stickerbook_favorite`, `_handle_upgrade_stickerbook_item`, and `_handle_item_customization`
    previously sent status effects and batch commands to `LOCAL_PLAYER_ACTOR_ID` (`0x103c1`).
  - Now all cosmetic toggles, companion summons, and stickerbook transitions resolve the player's
    active generational actor via `CharacterService._mount_actor_id(s)`.
- Validation: **64 tests passed**, with verified mount definition loading from R225 static database
  (`epicmount_black_bear_01` cast effect 3060, ride effect 3059).
