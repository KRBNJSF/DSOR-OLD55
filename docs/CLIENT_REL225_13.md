# release225_13 compatibility audit

Analyzed local dro_client64.exe without executing or modifying it.

- Embedded revision: `release225_13`.
- SHA-256: `ebfbf384da3c22a7a177997cc54ca55bd6e4c4b28a3775448ad04610d8482b1f`.
- 317 recovered network command names, with distinct IDs.
- 268 common command IDs differ from the R261_1024 table.

The experimental `.env.rel225_13.example` selects the recovered command table.  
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

No live login, character creation, map entry, movement, combat, inventory,  
quest, social or PvP session has been verified. Existing R261 defaults remain  
until that validation is complete. Matching release225 assets are also needed.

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
stickerbook live flags and state-object chest metadata. Endless Tower, 2026  
recall/hatching and Wanted quest hooks are gated where unavailable. Init batches  
omit unavailable commands and the two unregistered activity opcodes; the R225  
TimedChallengesInfo reader/writer uses exactly three maps. Sentinel IDs are  
removed from the shared codec dictionaries.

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
constrained to 17 slots, trimming
a later-build 18th persisted slot in the outgoing view. ItemInfo and remaining
generated layouts  
still require native-client verification. The broader map-unlock suite has  
11 failures against legacy content/modern fixtures (17 passes in that run);  
this is not a green full-suite result.

The client reported five ItemManager::Load errors: ItemFireResistance,  
ItemIceResistance, ItemLightningResistance, ItemDarkMagicResistance and  
ItemPoisonResistance. The running executable has none of these registered  
names; its DB had all five. Its DB also differed from the server DB across many  
content tables. The client DB was backed up as  
`static.db4.before-rel225-sync-20261030-000929-305926` beside the original,  
then atomically replaced with the server DB. Both SHA-256 hashes are now  
`e8c86bb3e2828efa89e02d82f450786ef371a9bd088d6588c8a72c1ee905bcb7`.  
The client must be restarted to observe this change. The tool  
`tools/sync_legacy_client_database.py` performs this operation with a backup,  
source integrity/attribute checks and hash verification.
