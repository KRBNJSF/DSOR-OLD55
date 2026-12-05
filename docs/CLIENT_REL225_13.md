# release225_13 compatibility audit

Analyzed local dro_client64.exe without executing or modifying it.

- Embedded revision: `release225_13`.
- SHA-256: `ebfbf384da3c22a7a177997cc54ca55bd6e4c4b28a3775448ad04610d8482b1f`.
- 317 recovered network command names, with distinct IDs.
- 268 common command IDs differ from the R261_1024 table.

The server uses the recovered `command_ids_rel225_13.json` table by default.

The server already resolves commands by name; absent commands resolve to 65535

rather than reusing an unrelated opcode. This is not a complete compatibility

implementation: callers still need feature gating for commands absent in this

build, and packet field layouts need independent verification.

`TargetSkillCommand::Decode` at 0x140960bfc calls the base decoder and reads

one uint32 at object +0x2c, with no extra inheritance marker. `HitCommand::Decode`

at 0x1408565e0 reads boolean fields +0x48 and +0x49 and then +0x4c; it has

no R261 boolean +0x4a. This supports disabling the existing skill/hit marker

option for this executable. It does not validate every combat field.

The analysis tool requires pefile and capstone and runs from the project root:

```
python tools/recover_client_commands.py PATH_TO_EXE
```

The tool follows name-string RIP references, RTTI creator functions and

constructor vtable references, then reads vtable slot 3 constant ID accessors.

The nearest constructor candidate is selected to avoid selecting inherited

base command vtables. Raw encode/decode disassembly is saved in

`client_rel225_13_serializers.json`; these are function bodies, not recursively

expanded field schemas. `client_rel225_13_audit.json` records unresolved

creator candidates. Remote::SequencerCommand and Db::Sqlite3Command are not

network command classes. Non-instantiable classes and classes whose ID

accessors use other instruction forms may not be recovered.

The R225 command profile is fixed; startup and typed character bootstrap have been verified against the installed static database. Other live gameplay paths still need broader client validation. Matching release225 assets are also needed.

## R225 enchantment rolls and tooltip quality

`GameItem::SetupModifiers` at `0x1407400e8` reads concrete rolls using their
original tier, rarity and level. `ComputeBaseBoundaries` at `0x14094881c`
multiplies the authored amount by the tier range even for a single numeric
base modifier. Base modifiers draw from the item seed, and glyph upgrades
apply the `ItemUpgradeProgressionVarA` through `D` ratio at `0x14093bcc0`.

The tooltip looks up the receiving item's slots and rarity plus the stat
and its scopes through `0x1407c2fd4`. The client loads
`_Template_EnchantmentQualityLookup` at `0x14079b19c`
(REA evidence `ev_7ba459c67a4522fd84e5020cbda45d39b4288878e20503b91df3a17926f7a7d1`).
The formatter at `0x140514ce0` scales the bounds and rounds the quality
percentage. `Modifier::FromString` loads the authored text color from a
suffix such as `&EmperorGold` or `&RarityUnique`. A slider at its maximum
can still fall below the tooltip's quality ceiling.

An online CMS save on a copied level 60 Herald weapon changed all four
lines from `69.059% (72%)` to `92.079% (100%)` in the Windows client.
The stronger template carries Rare origin and uses the client's
`RarityUnique` number tint. The replacement inventory delta, compact
`ItemUpdateCommand` and final allocation packet preserve glyph upgrades,
equipment placement and the base seed. Resending the full item list during
an edit was observed to drop displayed upgrade levels until re-entry.

The copied-character fixture also ran the native Pristine Core workbench
recipe with a two-handed Legendary donor. After the combine, the target still
had all four `golden_rare` enchantments at tier 10, origin level 55 and raw
roll `1.0`, while the donor was consumed. The fixture used a separate player
database; the workspace `data/db/static.db4` remained at SHA-256
`D5848EC9365179895AC836BE0757CF148EE81AEB024B89403F109E35B597E867`.

Randomly rolled loot enchantments now sample the native tooltip-quality range
and map each result to a compatible same-effect enchantment template. Monster
ground drops and chest rewards share this path; item difficulty tier and
guaranteed Unique/set lines are preserved. The visible tint continues to use
the colors authored by R225 (`EmperorGold` and `RarityUnique`).

## R225 command-table exclusions

The selected R225 command table contains 317 unique entries and no command
with ID `0x0170` or `0x0174`. The gameplay and direct-login routers had
hard-coded these IDs for the later Fractured Planes feature, bypassing the
selected table. Both branches are now disabled for R225 so those messages
cannot be interpreted as unsupported event requests by this client build.

The R225 command table has no Season Pass commands. Season Pass gameplay, routes and the administration CMS page/API were removed from this R225-only server.

The R225 table also has no `UnlockSkillTalentPreselection` request or info
command. R261-persisted purchases are kept in storage but ignored by R225
selection checks; a saved active preset 4..7 falls back to preset 0 for the
R225 session. The purchase count is not overwritten, so a later R261 session
can restore its saved layouts.

The R225 `ClientPlayerManager` handler at `0x1401c9d4c` distinguishes an
event's active state from its scheduled state: flag 0 is passed to
`EventSystem::SetGameEventActive` (which stores `event+0x11`), while flag 3 is
passed to `EventSystem::SetupGameEvent` and `SetGameEventScheduled` (which
stores `event+0x358`). The events window builds its tab strip in two passes
(`EventProgressWidget::UpdateTabs` at `0x1403b5ad8`): it first appends one tab
per entry whose `+0x11` is set, then continues the same strip with time-sorted
tabs for entries whose `+0x358` is set. Setting both flags on one event
therefore rendered the same event twice, so the catalog projection now sets
flag 3 only for events whose state is `upcoming`; active events carry flag 0
alone and keep their single tab.

The R225 table maps `MoveCommand` to `0x005e` and
`CraftingResultAcceptanceCommand` to `0x005d`. `MoveCommand` has a 15-byte body
after the three-byte client header, so its complete request is 18 bytes. The
gameplay router uses the selected `MoveCommand` ID and sends it through the
movement decoder/worker. The older server message `unimplemented gameplay
command 0x005e` therefore describes a runtime that was not using this routing
version; under R225 this ID must not be handled as a crafting acknowledgement.
Unimplemented gameplay diagnostics now include the selected table's registered
class name(s), when the opcode is known, to make any remaining routing gaps
actionable without decoding the raw payload first.

Standalone serializers for the absent R225 commands `PlayerLogoutInfo`,
`WantedThiefInfoResult`, `GetSelfEndlessTowerData`, and
`UnlockSkillTalentPreselection` now reject the selected build before writing
an opcode. Their gameplay paths are gated as well; this closes direct-codec
paths that bypass the batch encoder's `0xffff` rejection.

R225 registers `SustainedSkillCommand` (`0x004b`) and
`SkillStopCommand` (`0x004c`). The shipped `_Template_Skill` has only three
`SkillType='Sustained'` rows, and none is in a `player_skills` group; the only
class skill is `dwarf_MachineGunTurretSustained`, an autonomous turret attack.
The generic combat codec already serializes sustained server playback for
that summon path. Client `SkillStopCommand` handling at `0x1402e1af8` finds an
active `GameSustainedSkill` and calls `EndSkill`; its packet fields are a
uint32 tick and uint16 skill index, then the server wrapper's actor id. This
is a server-to-client stop notification, so it must not be routed as a player
cast request. REA evidence for the request/response field layouts is at
`0x140960750`/`0x1409608c4` and `0x14092a168`/`0x14092a1dc`.

The remaining sustained-skill gap is the Dwarf turret's server-authoritative
repeat-hit cadence and the exact point when its actor should receive
`SkillStopCommand` before despawn. The existing AI attack interval and
`SustainedSkillServerCommand` playback need to be compared against the authored
turret loop and client handler before changing that lifecycle.

`ServerToClientMsgCommand` is also absent from the R225 table and resolves to
`0xffff`. Its dedicated screen-message encoder now rejects this build instead
of placing that reserved ID on the wire. R225's separate `MessageCommand`
supports native typed messages, but a generic localized string equivalent has
not yet been established.

## R225 InventoryCommand wire layout

The exact client serializer at `0x14085be4c` and decoder at `0x1408567e4`
establish the wire order as `item_id:u32`, `operation:i8`,
`arguments:FixedArray<u32>`, `trailing_1:u32`, `trailing_2:u32`. The client
decoder reads the operation at object offset `+0x24`, the counted array at
`+0x28`, and the two final words at `+0x48/+0x4c`. The R225 gameplay codec now
uses this schema and preserves the entire argument vector and both tail words;
the later-build composite-action layout remains in its own branch.

Static analysis of the command creators in this same executable found item
upgrade at operation `0x14` with an upgrade-count argument, gem removal at
`0x15` with the selected socket index and a second flag, and socket extension
at `0x16`. Gem insertion continues to use operation `0x11` with the destination
item and socket index. The R225 server action constants now match those
operations. R225 socket extension is routed through the existing
database-backed `unlock_gem_socket` mutation; its wire path still needs a
live-client confirmation. Item upgrade operation `0x14` prices Glyphs of Power
from the static database's `_Template_ItemUpgradePriceEnchanter` rows. The
server consumes available Glyphs first and converts only any shortfall from
Andermant at the target level's `PriceFactor`, then publishes the upgraded
item and currency snapshot. The client request carries the upgrade count but
no workbench kind, and it does not matter which NPC opened the panel: the
Enchanter factors are exactly the Smith ones times 1/0.75 (amulet 0.75 vs
0.25, two-handed 3.0 vs 1.0, ring/belt/torso/every armour slot 0.75 vs 0.25),
so the Enchanter table is the *member* price and the Smith table is a
different, legacy scale. Pricing a 55 -> 56 amulet at Smith rates charged
908,784 Glyphs where the panel quoted 2,726,351, and a 55 -> 60 two-handed
staff at Smith rates charged 25,080,868 where the panel quoted 75,242,608.
`smith_hub_a0200` is the only upgrade workbench in the R225 data — the jeweller
sells gems only — so every panel in play is a Smith panel that prices from the
Enchanter table.

Because the whole price comes from one table, every column must come from it
too. The item's price **rarity** is `ItemUpgradePriceEnchanter`, not the
per-workbench column: 26 templates carry `Epic` at the Smith and `Rare` at the
Enchanter, and reading the Smith column charged those at five times the panel
price (2,726,351 instead of 547,315 for a 55 -> 56 set helmet). The seven
Smith-only tutorial templates leave the Enchanter rarity empty and fall back to
their own value. `price_kind` now only selects the eligibility flag; it never
chooses a price table.

Premium and Deluxe members pay 25% less for upgrades and the panel shows a
`-25%` badge with the list price struck through beside the member price
(`75242608 | 100323472 75242608` for the staff). The Enchanter rows already
carry that discount, so a session without a live paid tier is billed the table
total divided by 0.75 — 100,323,472 for the staff above, 25,080,868 for the
55 -> 60 amulet. The Andermant quote is truncated exactly as the client
computes it, so a 2,726,351-glyph conversion at `PriceFactor` 10 costs 272,635
and not 272,636; rounding the quote up rejected every Buy Now whose wallet
held exactly the price the panel had displayed.

A selection charges the panel's own total: the conversion records the Glyphs it
bought plus the balance the player already held, and the next multi-level `0x14`
spends exactly that figure (a 55 -> 60 amulet at 18,810,652 Glyphs settles at
18,810,652). The table walk alone would charge 15,368,696. Two client
behaviours produce the panel figure.

First, any step that lands on the client's maximum item level bills the final
price row a second time, **including a single-level step**: 15,368,695.5 +
3,441,955.5 = 18,810,651 exact for the amulet, and 59 -> 60 alone costs the
level-60 row twice (27,535,644 for the staff). Charging the cap step only on
multi-level upgrades left a player who raised a staff one level at a time at
61,474,782 Glyphs for a 55 -> 60 that the panel priced at 75,242,608.

Second, the client rounds half up by adding 0.5 and truncating, but the sum
lives in a **single-precision float**, so the addition itself is rounded to
float32 first. That single detail reproduces every captured digit, including
the ones no other rounding rule can: the staff's exact 10,905,405 shows as
10,905,406 and its 75,242,604 as 75,242,608, while the amulet's 18,810,651
shows as 18,810,652 and its 8,679,612 stays 8,679,612. Summing first and
rounding afterwards, or rounding each row, matches only part of the set. The
struck list price is that same total divided by 0.75 and rounded the same way,
so 75,242,608 is struck through as 100,323,472.

Stepping one level at a time therefore totals 75,242,606 against the bulk
75,242,608: the client rounds each step and the bulk total independently, so
the two paths can differ by the float32 unit but never by a whole step. A
wallet that cannot cover the doubled total still upgrades at the plain row sum
instead of being refused.

`tests/test_item_upgrade_price_sweep.py` holds the rule in place for the whole
database rather than for the items that were reported: it rebuilds the panel
price from raw SQL — slot to factor column, Enchanter rarity to price column,
row sum, level-cap step, float32 rounding — and compares it with the server for
all 4,223 upgradeable templates at levels 55..59, for members and non-members,
plus a bulk 55 -> 60 and a low-level sample. A single wrong table, column or
slot mapping fails it immediately, which is how the 26 mispriced rarities were
found.

## R225 socket modifier categories

R225's static database stores socketable gems and runes under
`ItemCategory='EquipmentGem'`; `RuneGem` is a separate boolean marker. The
later `EquipmentJewel`/`EquipmentRune` split therefore returned no socket
programs for this database. The socket-effect compiler now loads
`EquipmentGem` rows alongside later categories, so R225 socketed gems and
runes participate in the existing event, cast, and status-effect evaluation.
The static item-stat path already reads each socket's modifier records
separately, so this category change does not add a second static-stat
application. Passive socket `XPGain`, quest-experience, currency-drop and
actor-variable programs now enter the shared server-side modifier evaluator;
socket `DropAmount` remains on its dedicated loot path to avoid double
application. R225's weapon-speed gem modifiers (`SmallWeaponSpeed`,
`LargeWeaponSpeed`, and `AdornmentSpeed`) are also applied to the equipped
weapon category by the player combat-stat calculation.

R225 `QuickSlotsInfo` has 18 entries per bar. The dedicated `MountSlot` is a
separate BottomBar widget, but its selection is carried in entry 10
(`ActionSlot::SlotCode` `0x0a`). Pet and mercenary sticker shortcuts remain at
their own accepted entries. Mounts (`Mount;Crafting` in the client assets) are
retained only at entry 10 and rejected from ordinary quickbar entries. This
index-aware rule is applied to map-entry snapshots, the post-PlayerReady
restore, client quick-slot updates, and persistence merging. Direct inventory
template IDs and sticker-book aliases are resolved through the static data.
The initial NewPlayer armament value follows the R225 client's class-specific
equip initialization path.

The supplied R225 `export_win32/ui/bottombar.bxml` was decoded with the local
Nebula BXML reader. It defines a separate `SlotButton` with id `MountSlot` and
an inner `Mountslot_icon` using `ui/inventory_empty_mount`. The original asset
left the widget's `SlotCategories` empty. The client later reported
`Mount;Crafting` rejected by the BottomBar slot category mask, whose runtime
allowed list was the regular quick-slot categories. The local cached BXML now
sets `MountSlot.SlotCategories` to `Mount;Crafting` and adds `Mount;Crafting` to
the seven numbered quick-slot buttons' existing category list. This covers the
client's regular-slot refresh path while the separate mount widget is rebuilt;
the server still accepts and persists a mount only at entry 10. The original
asset was saved alongside it. The repeatable patch is
`tools/patch_r225_mount_slot_categories.py`. Its output BXML was reparsed and
all eight category attributes verified; a live client restart is still needed
to verify the native UI accepts and retains the mount icon.
The final initialization serializer applies the same database-backed,
index-aware category check as the map-entry and post-PlayerReady paths, so a
sticker alias cannot bypass the mount-only entry rule.

## R225 destroyable props

REA against the exact release225 executable (SHA-256
`ebfbf384da3c22a7a177997cc54ca55bd6e4c4b28a3775448ad04610d8482b1f`)
resolved `NewDestroyableCommand` to `0x0039` and
`DestroyablePropUpdateCommand` to `0x003a`. Their generated decoders are
`0x140857234` and `0x140855a90`. Both carry a string, length-prefixed GUID
blob, rotation, position, and opaque component fields; their final fields
differ. The two range-checked enum8s accept only -1 through 3. The codecs live
in `protocol/destroyable_protocol.py` and are registered in the generic R225
server batch codec.

R225 map data defines `_Instance_DestroyableProp` rows with authored health,
event-set membership, and `_Template_DestroyableProp` loot configuration.
Nine maps in the supplied static data contain 226 such instances. Map
initialization now sends active rows after EventUpdate and event-bound
VariationInfo, matching the client handler's requirement that the scene entity
exist before its GUID is bound. Actor ids are allocated after NPCs, static
StateObjects, and spawn-point props. The row's authored HitPoints value is
sent for both opaque component health words; this field interpretation is
derived from the handler copying those words into the created destroyable,
not independently confirmed by a live trace.

This establishes client-side spawn/registration only. Server-authoritative
damage, death-state updates, loot rolls, and respawn have not yet been wired
to player skill resolution.

Further Ghidra inspection of the same binary resolves the state portion of
`DestroyablePropUpdateCommand`: its enum at body offset `+0xa4` is converted to
the `SwitchActiveState` name `inactive` (0), `active` (1), `cooldown` (2), or
`inactive` (3). The update handler only applies this state when the target
actor has a destroyable component; the client `DestroyablePropProperty`
kill-message handler also switches the prop to `inactive`. Evidence:
`ev_195ac2931acf95b47185262c3b473e823f6a766b2ba1042ea6a9dfb773774229`
(enum-to-name mapping) and
`ev_f859d2072cd0a4d217e86a6dd7ec13cf787fbf9ac634cd04c11f2c3d1532f047`
(kill-message state transition). The Python codec now names these four R225
state values. This does not establish damage units, the other update flags,
or loot/respawn behavior; those remain open before wiring this command into
combat resolution.

## R225 live transmog collection updates

`Commands::ItemCustomizationUpdateCommand` is id `0x013e`. Its exact client
serializer writes a presence bit and, when present, a `TransmogItem` whose
payload is a 16-bit byte length followed by the UTF-8 skin resource id. The
actor id is appended by the server-command wrapper after this body. The client
handler resolves that actor, inserts the transmog resource only if it is not
already in the actor's collection, and refreshes the customization UI. REA
evidence: `ev_98e42af9e78ce679af7b0e2bc2bea311263fa656a5a9c6956c5a01d07d572081`
(encoder), `ev_d4418ac1957eba4d4e262799179a8ce20000e40b9355fb96af7db8cffd0dcffe`
(decoder), `ev_60724c678053993853255b973a8cfa3172700084d19da14c4d13003927877a77`
(handler reference), and
`ev_8ba3621495dc7e7ffc31b4918b5f16d460bf007206eaec1d53b36ffee00a7013`
(handler pseudocode). The R225 command codec now models this actor-scoped
update, and newly collected equipment looks are sent to the player immediately
after the collection state is persisted. This update path does not by itself
prove that every acquisition source (shop, quest, crafting, and event rewards)
triggers the collection hook; those source hooks remain part of the broader
content audit.

## R225 quickbar lock persistence

The R225 command table assigns `LockQuickbarCommand` id `0x0052`; this is
distinct from `QuickbarInfoCommand`, which is `0x0051` in this build. The exact
client serializer carries a 32-bit zero-based quickbar index followed by one
boolean. `UI::BottombarWidget::LockQuickbar` toggles bit `1 << index` in the
player's `LockedQuickbars` mask and sends a `Messaging::LockQuickbar` request
with that index and the resulting lock state. The server validates the index
against the unlocked bar count, updates the persisted mask, and echoes the
authoritative R225 `QuickbarInfoCommand`, so map changes and relogs retain it.
REA evidence: `ev_5eaa00e10c97cb20b8dbdf5886bc35834cdfc1a47b1e397929643e724313d14f`
(encoder), `ev_0d8b1df73558930c64a0c1496cff719964b2f3a941ffd443d8de0049f30e17dd`
(decoder), and `ev_af9b4eda4d508c1768d46ccef4c33f92a4ac96738c57e7f88c542fab513e5513`
(UI toggle and bitmask update).
Raw Capstone disassembly of the same binary resolves the missing mapping:
`HandleQuickSlotsInfo` at `0x14011e04c` iterates indices 0 through 17 and passes
the current index to the BottomBar slot setter. That setter calls
`GetSlotByCode`; when the code is `0x0a`, it also updates the dedicated
`MountSlot` widget. Thus entry 10 is the wire path for mount selection, and the
generic QuickSlotsInfo exchange also persists it across map changes. The
handler additionally treats entry 10 as the mount slot when rebuilding the
sticker shortcut UI.

The `NewPlayerCommand` decoder at `0x140857638` reads the armament value at
record offset `+0xf8` through `0x1409186ac`, which accepts enum values 0 through
5. `ClientPlayerManager::HandleNewPlayerCommand` at `0x1401e706c` copies that
value into `GamePlayer +0x3c0`. Ghidra pseudocode for the exact shipped
`dro_client64.exe` function at `0x14083a638` resolves to
`GamePlayer::OnEquipedItem` (its assertion strings include `gameplayer.cc` and
that exact signature; REA evidence `ev_2ccaec3146be10ead39846d357c4c466518b9fc4a82cd405ecafb9de11dcba38`).
It reads class id from `GamePlayer +0x3c4` and current
armament state from `GamePlayer +0x3c0`. For classes 0, 1 and 3, a Weapon with
one slot sets state 3 only when the initial state is 0; a Weapon using two
slots sets state 5 only from initial state 0; state 4 is accepted for an
already paired loadout. Passing 3 or 5 in NewPlayer logs the same
unexpected-state warning when a later equip callback runs, but leaves the
already-correct state unchanged. R225 therefore sends the resulting state
directly in NewPlayer: 5 for a two-slot weapon (allocated to both hands), 3
for a right-hand-only weapon, 4 for separate right/off-hand items, and 0 when
nothing is equipped. Ranger class 2 keeps 0 and derives its state from the
weapon/quiver records in OnEquipedItem. The initial map InventoryInfo is
merged without running OnEquipedItem, so a NewPlayer state of 0 left a
two-handed weapon posed as one-handed until the inventory was opened; the
NewPlayer state now supplies the correct GetAnimSet pose at spawn.

A two-slot weapon stays allocated to both hands `(5, 6)` on the wire:
OnEquipedItem reads the item's slot count from that allocation, and a
normalized single `(5,)` allocation made the client treat it as a one-hand
weapon and hide its render on an in-session equip. If a stale off-hand
allocation overlaps the two-handed weapon, the conflicting item is moved into
the first free normal inventory slot; if there is no free slot the saved
loadout is left intact.

R225's first initialization batch includes the complete equipment allocation
map: the client calls `ClientInventoryManager::LocateItem` for every supplied
item and asserts if an equipped item has no primary allocation. Only the mount
shortcut at entry 10 is deferred until PlayerReady so its BottomBar widget
exists. Equipment allocations are not replayed after readiness because doing
so can invoke `OnEquipedItem` twice; the spawn pose comes from the NewPlayer
armament state instead.

Raw PE disassembly of `QuickSlotsInfoCommand::Decode` (`0x140858dd8`) shows it
delegating to a counted outer array (`0x14083f73c`), whose entries are counted
inner arrays (`0x140840244`). Each inner entry is a `QuickSlotInfo`
(`0x140871da8`): a type enum (`-1`, `0`, `1`, or `2`) and, unless empty, a
resource string. The widget is selected by entry index rather than by a
separate mount field.

The `HandleQuickSlotsInfoCommand` handler (`0x1401a6b00`) iterates the nested
bar arrays, checks each bar has exactly `0x12` (18) entries, and passes every
entry through `0x14087498c` to store it at its `(bar,index)` position. The
storage helper `0x1408748b4` copies only the entry's type and resource string;
the later UI rebuild maps entry 10 to `MountSlot` as described above.

The reported `Slot in window %s has icon category %s not being set` diagnostic
comes from the generic `UI::Slot` category validator at `0x14067fefc` (REA
evidence `ev_ba601159b6723f68fe5ef791a488f861e6ae3a75cdb4187ee0e16d0c3a5d2afb`).
That function compares the icon category bit with the receiving slot's allowed
category mask, then logs the window name, icon category, and allowed
categories. The message alone does not identify the action-slot index, so it
does not prove whether the mount reached an ordinary slot or the dedicated
MountSlot with a runtime category mask that rejects it. `RefreshQuickslots` at
`0x14011e04c` uses the QuickSlotsInfo array index as the ActionSlot code; for
item/sticker entries it sends the same index through
`SetItemTemplateInActionSlot`, and code 10 maps to the MountSlot widget.
Server-side R225 snapshot validation retains owned mounts only at index 10.
Initialization and client updates now log the exact bar, slot, and resource
when a mount is restored or an unsupported item is discarded, to distinguish
server routing from a client-side MountSlot category rejection on the next
run.

The active flat client database `dlcache/export_win32/db/static.db4` and the
server `data/db/static.db4` currently have SHA-256
`e8c86bb3e2828eefa89e02d82f450786ef371a9bd088d6588c8a72c1ee905bcb7`. The
original side-by-side backup retains SHA-256
`5ea91d7d0fc6fe32491530d82077037079e1bf4e634c2ad2f1f367d8dfc2d056`.

## Validation in this workspace

The three release225 command-table tests passed. The broader character/gameplay

run produced 5 passes, 50 failures and 13 errors; the required

`data/db/static.db4` is absent. The first failure was separately confirmed

as FileNotFoundError for that database. These results do not validate a live

client connection. The audit found 279 server command references, of which

40 refer to classes not present in the recovered table.

## 2026-10-30 implementation update

The local `.env` now selects the R225 command table, disables skill/Hit marker

bits and uses `data/events_rel225_13.json`. The original event schedule is

preserved; its R261-only templates are not loaded in the R225 schedule.

Legacy data support was added for the combat catalog, map routes and temporary
map views, skill groups/quickbars, database-owned starter items, consumables,
stickerbook live flags and state-object chest metadata. R261-only Endless Tower,
recall/hatching, Food Recycling, and Wanted Thief flows have been removed. Init
batches omit unavailable commands and the two unregistered activity opcodes;
the R225 TimedChallengesInfo reader/writer uses exactly three maps. Sentinel
IDs are removed from the shared codec dictionaries.

Validation: 16 focused tests pass. A dry server bootstrap loads the actual tutorial

world, builds 93 commands and consumes the entire encoded batch on decode for

all four character classes. Kingshill also builds and round-trips (249 commands

for the mage). This is internal codec validation, **not** proof that the native

client accepts every field. The 2026-10-30 REA pass on the exact release225_13
binary confirmed the R225 NewPlayer field sequence. The writer emits the
+0x10c word and seven scalar fields through +0x128, then the two uint32
vectors at +0x130/+0x150, the +0x170 string vector and six words at
+0x190..+0x1a4. The level is at +0x110. R225 QuickSlotsInfo
XP initialization uses +0x118/+0x11c as the lower/upper XP bounds, duplicated
at +0x124/+0x120 for the local GamePlayer state. QuickSlotsInfo output is also
serialized as 18 entries per bar by the current bootstrap codec. This supersedes
the earlier 17-slot assumption, which conflicted with the recovered handler
check. ItemInfo and remaining
generated layouts

still require native-client verification. The broader map-unlock suite has

11 failures against legacy content/modern fixtures (17 passes in that run);

this is not a green full-suite result.

The client reports five `ItemManager::Load` errors: `ItemFireResistance`,
`ItemIceResistance`, `ItemLightningResistance`, `ItemDarkMagicResistance` and
`ItemPoisonResistance`. The release225_13 executable has no registered names
for them, while both the server database and the client's active
`dlcache/export_win32/db/static.db4` contain these rows in
`_Template_ItemAttributes`. A current read-only comparison found matching
SHA-256 hashes (`5ea91d7d0fc6fe32491530d82077037079e1bf4e634c2ad2f1f367d8dfc2d056`).
The current `_Template_Item` modifier columns and `_Template_Enchantment.Modifiers`
use the generic `ItemResistance` modifier; they do not reference these five
specialized names.

These messages are raised while the client loads its local database, before a
server connection can affect the result. Server-side changes cannot suppress
them. Hiding them requires changing the client or its `static.db4`. Do not run
`tools/sync_legacy_client_database.py` for this case: its R225 compatibility
guard intentionally rejects a source database containing these five names.

## Incoming resistance calculation

Player resistance against a monster uses the attacking monster's level and
the active map tier's `_Template_DifficultyFactors.DefenseMultiplier`. R225
stores the level threshold in `_Template_StatusEffectLevelModifier`; at level
2 it is `104.8`. A displayed resistance rating of `11` is internally `11.31`,
which gives `9.74%` damage reduction at normal difficulty. Difficulty rows 4,
5 and 6 multiply that threshold by `1.2`, `1.4` and `1.6`, matching the
client tooltip's Infernal values `8.25%`, `7.16%` and `6.32%`. The server now
uses the attacker's level and the selected R225 difficulty factor when
resolving monster hits and monster-owned location auras. Block chance uses
the opponent-level `BlockChanceFactor` curve and is divided by the tier's
`DefenseMultiplier`; the displayed rating 41 (rounded) matches the tooltip's
level 2 value of `8.39%` and Infernal values `6.99%`, `5.99%` and `5.25%`.
The shown critical rating is zero, so its zero chance is consistent; critical
damage `x2.00` also matches the server's `+100%` base multiplier.

## MountSlot action-slot identity

Further local disassembly of the R225 client identifies BottomBar's dedicated
`MountSlot` as `Game::ActionSlot::SlotCode` `0x0a`. The selector at
`0x140344098` returns the widget stored at `BottombarWidget + 0x158` for code
`0x0a`; the reverse lookup at `0x1403441cc` maps that widget pointer back to
`0x0a`. `HandleQuickSlotsInfo` iterates each bar's 18 entries and passes their
zero-based indices as action-slot codes; entry 10 therefore selects the
MountSlot widget. The server now preserves an owned mount at this entry while
rejecting it from all ordinary quickbar slots.

## R/H/U/D potion slots (2026-11-03)

Dropping a potion onto the four bottle widgets does not stay in the
`QuickSlotsInfo` resource string: `UI::BottombarWidget::OnDropIcon`
(`0x14034a3ac`) maps the action-slot code through `0x14087e528`
(11->13, 12->16, 13->18, 14->15, 15->17, 17->14) and sends that id as the
`EquipmentSlotId` of an ordinary inventory equip request. A drop between two
potion widgets is handled locally by `0x1403524ec` and sends nothing. The
widgets themselves paint from the equipment allocation: the kind-1 branch of
`RefreshQuickslots` (`0x14011e04c`) at indices 12-15 clears the generic action
slot and repaints the potion widget from the client's potion model, so the
resource string cannot restore a lost assignment.

The server resolved `ConsumableSlot` to `(37, 38, 39, 40)`, the later client's
allocation table, so every drop was rejected as
`cannot be equipped in requested slot 16/17` and the widget stayed empty after
each map load. `consumable_equipment_slots()` now returns `(15, 16, 17, 18)`
for release225_13 and keeps `(37, 38, 39, 40)` for later builds. The locked
rune-slot filter in the equip handler no longer treats slot 18 as unavailable
on R225, where it is the fourth potion slot.

After login the client replays its remembered potion assignments as equip
requests; with this mapping those are accepted and the four allocations are
persisted in `inventory.equipment_slots`. Live run: all four potion slots were
restored on the first login after the fix and survived relog.

Potion resource effects are applied server-side: `_handle_consumable_item_use`
applies `CurrSkillResource` StartModifiers immediately through
`_apply_player_status_resource`, and `_schedule_consumable_timers` runs a
`consumable-resource-tick` timer for every potion whose tick modifiers contain
`CurrSkillResource`. Mana/regeneration/combined potions and universal lotions
now move the resource orb as soon as they are drunk.

## Character-creation preview loadout (2026-11-26)

The editor renders `_Template_StartEquipment.CharGenItems` and draws each piece
from the slot the client resolves for its item template. In this database
several preview entries carry `ShoulderSlot` in `_Template_Item.SlotType` even
though their identifiers name the torso, hands, feet or the ranger cloak and
quiver, so those pieces all resolved to the shoulder and the body, hands and
feet never rendered: warrior and ranger showed a shoulderpad and a weapon only.
Mage and dwarf kept correct slots and were unaffected.

The client loads item templates from its own `static.db4`, so the fix belongs
on the wire, not in the file: `StaticGameDatabase.character_generation_equipment`
replaces a mismatched preview entry with the same class's authored counterpart
for the slot its identifier describes (`_CHARGEN_DEFAULTS`) and leaves entries
whose slot already agrees untouched. `tests/test_character_roster.py` asserts
every served entry resolves to the slot its name promises and that no two
entries share one slot. The database keeps the legacy contents, so a later
client-data sync cannot reintroduce the collision.

## R225 event command layouts (2026-11-28)

Static inspection of the same release225_13 executable (SHA-256
`ebfbf384da3c22a7a177997cc54ca55bd6e4c4b28a3775448ad04610d8482b1f`) recovered
the event command bodies and found one server mismatch.

- `EventUpdateCommand` (`0x00dc`, id 220): `Encode` `0x140887790` hands off to
  `0x140883068`, which writes a `u32` count and then record writer
  `0x140961578`: `u32` event id, u16-prefixed name, four 1-bit flags, and,
  when flag 1 is clear, two six-word date/time structs plus a `u32`-counted
  u16-string tag list. The server codec already matches this; flag 0 carries
  the active state and flag 3 the scheduled state, and exactly one of them is
  set per event (both set duplicates the events-window tab).
- `EventProgressInfoCommand` (id 223): `Encode` `0x140841260` writes a `u32`
  count; record writer `0x14095bbb4` writes `u32` event id and exactly three
  `u32` values. `Decode` `0x14083e718` reads them through `0x14095bb68` with
  defaults `{0, -1, -1}`. The server previously wrote four values (the later
  build's reward-group field), so the client consumed the fourth word as the
  next record's event id and every following entry shifted. The R225 codec now
  reads and writes three values (`amount`, `level`, `currency level`); other
  builds keep four. `tests/test_event_progress_wire.py` pins the three-value
  body and rejects a four-value record under R225.
- `EventParticipationInfoCommand` (id 222): `u32` count, then `u32` event id
  and a 1-bit flag per entry. Matches the server codec.
- `EventProgressChangedCommand` (id 224): four plain `u32` words. The R225
  branch already sends `(event_id, amount, level, currency level)`; the field
  order is inferred from the progress-info record, not live-captured.
- `NotificationCommand` (id 135): a `u8` type selects the union. Type 1 writes
  a `u16` count of 0x68-byte records through `0x140760318`: `u8` kind, a
  u16-length 16-byte GUID blob, three `u32` values and two u16-prefixed
  strings. This matches `_write_notification_body`. Type 2 is the client
  acknowledgement (subtype plus payload fields). The binary still contains
  `ClientEventNotificationHandler`, `eventId` and `templateId`, and
  `_Template_Notifications` keeps `eventnonpersistent` at row 8 (kind 7), so
  the current popup kind and payload remain valid for this build.

`tools/check_rel225_bootstrap.py` still builds and decodes the complete
246-command initialization batch (363281 bits) with the corrected progress
record.
