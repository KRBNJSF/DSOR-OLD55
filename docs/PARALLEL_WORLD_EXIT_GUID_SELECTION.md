# Parallel World exit variation selection

Parallel World Q1 progression and difficulty-specific portal labels are now
confirmed working in game.

**Fixed:** the Parallel World boss-arena reward chests were invisible even
though the server state and outgoing packets were correct.
`Game::ClientPropManager::HandlePropInfoCommand` (`0x1402206b8`) only creates a
prop entity when the entry's GUID is empty (`0x1402208e9` tests the GUID,
`0x14021f2c4` is the create-from-template path). A non-empty GUID goes through
`LookupPropEntity` (`0x1402220cc`), and when the scene has no entity with that
GUID the entry is silently dropped at `0x1402209f1`. The authored chest GUIDs
are quest-controlled and do not materialize until a player's reward task is
active, so the initialization snapshot and map-entry replay were ignored for
the intended recipient.

Each of the nine boss arenas in the Q1-Q27 chain (`pw003_grimmag_01_boss`,
`pw006_arachna_01_boss`, `pw009_heredur_01_boss`, `pw012_bearach_01_boss`,
`pw015_khalys_boss_01`, `pw018_herold_01_boss`, `pw021_sigrismarr_01_boss`,
`pw024_medusa_01_boss`, `pw027_gorga_01_boss`) authors its reward chests as
`MapVariation` nodes. The server now rewrites every `pw_run_lootchest` /
`pw_run_lootchest_gold` prop to a fresh prop id with a zero GUID, keeps its
authored quest template, and preserves its transform. The quest templates have
localized names such as "Ara Dünya Hazine Sandığı" in Turkish. Grimmag's chest,
for example, stays at `-10.04, 0.28, 44.88`, about 5 m from the boss; the other
arenas likewise use their own authored positions rather than being moved to
the map entry.

The variant tag comes from the map's `.mvr` `MapVariation` family. Most arenas
author three rows for tiers 5, 7 and 9 (Infernal, Merciless, Bloodshed);
`pw024_medusa_01_boss` authors eleven (0-10). PropInfo sends keep only the row
whose variation matches the player's `gameplay_map_difficulty`, so at most one
chest appears for an eligible viewer instead of every tier stacking.

Each arena's `<map>_spawn_chest` EventSet is enabled in the local baseline, but
quest filtering sends the chest only to a character whose matching final reward
task is active. The prop is replayed after map entry to handle scene-load
timing. Boss death opens a shared runtime gate; the active per-character reward
task is also required before the server accepts interaction or awards loot.

The three tier exits in Grimmagstone and Alliance Fortress share a position.
Filtering only `ExitInfo.field_10`, or filtering only the final update after
`EventUpdate`, does not prevent the other variants from being instantiated.

Native `dro_client64.exe` behavior inspected for this fix:

- `Commands::ExitInfoCommand` handler at `0x1401cad08` inserts or updates entries
  in the existing cache. Entries absent from a later batch are not deleted.
- `ClientGameWorld::GetExitInfo` at `0x1401c54fc` returns the cached entry by Name.
- `EntityEventController::UpdateEntities` at `0x1401fe020`, specifically
  `0x1401fe339` through `0x1401fe40e`, reads an InteractExit's Name, looks up
  ExitInfo, and compares its GUID to the scene variation's GUID. A match forces
  that variant into the entity creation path without reading `field_10`.
  Nonmatching/missing variations continue through the ParentNodeIndex and
  MapVariationManager selection checks.
- `ClientGameWorld::UpdateExitState` at `0x1401dce7c` reads the scene entity's
  authored ExitURL to derive its displayed label; changing another exit's
  enabled state does not rewrite this entity's destination.

Therefore the selected tier's GUID must be the only tier GUID ever cached,
starting with initialization while the gate is still closed, and including
the closed ExitInfo snapshot before the event activation edge. Sending all
three GUIDs once and then sending only the selected tier is too late.

`filter_parallel_world_exits_for_access` removes other variants from every
initialization and event-stage payload. It preserves unrelated exits such as
the return to Cardhun. The regression test merges initialization and subsequent
ExitInfo entries and checks the GUID set at event activation for all three
difficulties on both maps, including late joins.

Windows UDP sockets also use `SO_EXCLUSIVEADDRUSE`. Multiple older run.py
processes had remained alive with overlapping UDP binds due to SO_REUSEADDR,
so different services could be served by different code versions.
