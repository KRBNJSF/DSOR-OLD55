# Game events

The runtime event authority is split deliberately:

- `static.db4` remains the canonical definition source for `_Template_Events`,
  `_Template_EventProgressBar`, `_Template_Item`, map targets, rewards, shops,
  status-effect drop modifiers, and map EventSets.
- `dso_server/data/events.json` selects runtime event instances and schedules.
  It is safe to edit this file without modifying the client database.
- `players.sqlite3` stores each character's progress, claimed reward keys, and
  participation state through the existing asynchronous account writer.

## Schedule configuration

Each entry requires a unique positive `event_id` and a database `template_id`.
`starts_at` and `ends_at` are UTC ISO-8601 timestamps. `state: scheduled` uses
those timestamps; `active`, `upcoming`, and `expired` are explicit operator
overrides. Changing an `event_id` starts a new per-character event instance.

Optional controls are:

- `tags`: aliases used by map `_Instance_EventSets.EventFlags` and quest event gates.
- `participation_default`: whether a character participates without opting in.
- `collectible_drop_chance` and `collectible_amount`: base drop controls.
- `collectible_maps` and `collectible_ranks`: additional server restrictions.

`collectible_drop_chance` governs **every** path that can drop the event's
progress collectible, not just the event roll:

- `EventCatalog.collectible_drops` rolls it for kills.
- The map's authored loot table (`data/catalogs/event_loot.json` → `map_loot`)
  also drops progress items — the New Moon dungeons author them at 100% — and
  the kill pipeline applies the configured chance to those entries as well
  (`EventCatalog.collectible_drop_chances` in `services/loot_presence.py`).
  Only the chance is replaced; the table keeps its difficulty-scaled stack.
- A kill takes an item from exactly one of those two paths:
  `EventCatalog.map_loot_item_ids` reports the items the map table *declares*
  for that kill (not the ones it happened to roll), and the event roll skips
  them. Without that, a failed map-table roll let the event roll drop the same
  item again and the configured chance silently doubled.

Map chests (amphorae) still drop the collectible outright: that is authored
chest loot, not a kill roll.

Set `DSO_EVENT_SCHEDULE` to load a different schedule file.

## Runtime behavior

Character selection and map initialization send typed `EventUpdate`,
`EventProgressInfo`, and `EventParticipationInfo` snapshots. Client
`ActiveEvents` refreshes receive the same current snapshots, while
`SetEventParticipation` changes and persists the character's preference.

### Live progress push

A collectible pickup advances progress and then sends, in this order, a
one-entry `EventUpdateCommand` (`0x00dc`), `EventProgressChangedCommand`
(`0x00e0`, four u32 words: event id, amount, item tier, currency tier) only
when the updated currency tier exists in that event bar's authored currency
reward keys, a full `EventProgressInfoCommand` (`0x00df`) snapshot and a full
`EventParticipationInfoCommand` (`0x00de`) snapshot on the transaction
reliable channel. R225 asserts if the live delta asks its `CurrencyReward`
dictionary for a missing tier; events without currency rewards and progress
before the first currency tier are therefore represented by the full snapshot.
For R225 snapshots, an unset item or currency level is sent as page index 0;
the server keeps the unset sentinel internally for reward calculations.

The Dragan IV main bar has item rewards but no currency payout in DB4. R225's
external progress widget still indexes a currency-reward group for that bar,
so its server DB4 row carries a zero-value `1:0` compatibility entry. The
server preserves that zero and never grants Draken for it; it also gives the
client a valid currency-reward group at page 0 for live progress updates.

Every one of those commands carries an actor id that the client resolves
through its own actor manager. The client rejects an id it has not spawned
with `Received <Command> with unknown actor id (<id>)!` and drops the whole
command, so these pushes must name the local player's map actor — the same
value map initialization passes — and not `LOCAL_PLAYER_ACTOR_ID` (`1`), which
inventory-style commands tolerate. Sending `1` here was the reason the Events
window kept the amount it received at map bootstrap until the next map change;
`CharacterService._inventory_actor_id(s)` is the helper that yields the map
actor id. The `ActiveEvents` handler and the CMS event refresh use the same
value, and the `ActiveEvents` request is logged so a window reopen can be told
apart from a live push.

The number before `/` in `EventCollectibles` is the progress represented by a
single drop. Monster drops also apply every active authored
`DropAmount:<value>,relative|absolute,<item>` status modifier, including `$N`
parameters supplied by the concrete status-effect instance. Event collectibles
remain character-bound because they use the existing per-session loot allocator.
Release 225 stores a single event's collectibles and rewards directly on its
`_Template_Events` row; when `_Template_EventProgressBar` is absent, that row is
loaded as the event's progress bar.

### Difficulty-ladder bars (Defeat the Undefeatable)

A bar whose `EventCollectibles` list one item per page is normally read as "the
current page's item drops". `boss_bonus_event_02` authors one item per *page*
but one item per *difficulty*: `e_bos_progress_item_t0` … `_t7` are the
insignia of Normal … Infernal IV, and the page only decides whether the
insignia counts. Such a bar is loaded with `difficulty_stacks` (see
`gameplay/boss_bonus_event.py`), which switches it to the ladder rules:

- the drop is the insignia of the difficulty played, not of the page being
  filled (`collectible_for_difficulty`);
- the stack is the retail table's value for the map's drop source — circus
  boss, boss room or Secret Lair — times `ProgressbarBase`
  (`drop_stack`, `insignia_source`);
- only boss-rank kills pay out; the room's adds share the same map;
- `advance` refuses progress below the page's difficulty
  (`page_floor`), so insignia earned on an easier setting stay in the bag
  without moving the bar.

The lairs are shared with other events and are not reachable from the event's
travel items, so the instance names them in the schedule's `collectible_maps`
instead of relying on static derivation. See
[BOSS_BONUS_EVENT.md](BOSS_BONUS_EVENT.md) for the tables and the chest rules.

The New Moon white and black realm portals are scoped to their respective
`e-new-02-witch-06a-n` and `e-new-02-witch-06b-n` quest states. Their shared
map-event runtime does not reveal a portal to a character who has not reached
that quest, and direct map travel checks the same requirement. Each realm's
R225 `MapConfig.KeyId` also requires one `e_new_01_scroll_fairy_fire_buff_01`;
`e_new_01_teleport_01` only travels from Kingshill to the New Moon city.

New Moon progress items drop from ordinary and elite mobs in the Blackborg
city and both queen realms. Painful through Infernal III use the supplied
normal/elite ranges; Normal, Infernal IV and Bloodshed extend that progression
as authored in `data/catalogs/event_loot.json`. Karabossa and Magotina each
drop `225 * (difficulty + 1)` progress: 225 on Normal and 1,800 on Infernal IV.

### Quest rewards that are event progress

Retail authors some quest rewards as the running event's collectible: the New
Moon proof quests (`e-new-02-witch-proof-01-n-re`, `-02-n-re`) reward five
`e_new_02_progress_item` per class. That reward is progress, not loot, so
`_quest_grant_rewards` routes any authored reward the catalog lists as an
event collectible through `gameplay_event_progress_callback` — the same call
world-loot pickups use — and only delivers what the callback refused. The
callback refuses when no event that owns the collectible is active, so the
item still reaches the bag out of season. Across the shipped `quests.xml`
`e_new_02_progress_item` is the only loot reward that is an event collectible,
which keeps the split inert for every other quest.

Crossing a reward threshold is atomic in character state. Item rewards use the
normal inventory delivery and item-received notifications; class-conditioned
rewards select the current class. `EventRewardCurrency` credits Draken. Claimed
reward keys prevent duplicate delivery across pickup, map transfer, and relog.

Every `TravelItem` is resolved from `_Template_Item.TravelItemTarget`. Operation
`0x13` arms the authored cast; the subsequent `MapTravelCommand` must match that
target before one item is consumed. Required level, `EventId`, `ActiveEvents`,
and `OnlyActiveDuringEvent` are enforced. Event-gated maps and map EventSet exits
are unavailable when none of their required events is active. Admin `!map`
intentionally bypasses the event gate for development.

The event-preview **Start** button sends a named-entry `TravelCommand`. Its
map/entry pair must match an active event's `TeleportTarget` and the event's
player-level window. It arrives at that map entry without requiring a prior
visit; map event and quest gates still apply. Events without a target fall back
to Kingscity's normal spawn. See [MAP_AND_CUSTOMIZATION.md](MAP_AND_CUSTOMIZATION.md)
for the native packet layout and handoff checks.

Event offers automatically use the active template IDs when shops are built.
Upcoming events are advertised but do not enable drops, offers, maps, or travel
items until their start time.

Quest XML `event` requirements also gate NPC offers, direct acceptance, and
signal-started quests. Any one semicolon-separated event ID may satisfy the
requirement. Eligibility reads the current schedule and running map-local
events, so expired map-entry flags cannot keep quests available. Existing
accepted quests retain their progress and turn-in behavior after event expiry;
see [QUEST_PROTOCOL.md](QUEST_PROTOCOL.md#event-quest-availability).

`_Template_Events.EventStatusEffects` names the durable buffs an active event
grants (`xpgain,$0:0.25` on `xp_bonus_event_01` is a 25% XP bonus; a `$N:value`
token sets parameter `N` of the effect named before it). Initialization
resolves them for every active event whose level window includes the
character, adds them to the persistent status set so combat, XP awards and the
client buff bar see them, and excludes them from the saved account state.
They are rebuilt on every map entry. CMS event actions also reconcile event-owned
buffs and push event/progress/participation snapshots to ready online characters.
While the CMS service runs, its schedule watcher refreshes online characters at
scheduled boundaries and detects manual schedule edits within a minute. Without
the CMS, buffs retain the existing refresh on map entry or relog. See [CMS event management](ADMIN_CMS.md#active-game-events)
for activation, deactivation, retained progress and map-instance refresh behavior.

Each active event is also announced once per login session with a
`NotificationCommand` popup on the first map initialization, keyed on the login
session GUID so map transfers stay quiet and a relog announces again. See
[EVENT_NOTIFICATIONS.md](EVENT_NOTIFICATIONS.md) for the client contract and
what still needs confirming on the live client.

## Map-local scripted events

Dungeons script themselves with three tables, all read-only content:

1. `_Template_Signal` is the trigger table: *when `EventType` happens with
   `EventParam`, and the conditions hold, emit `SignalId`*. Kill signals name
   `_Template_Monster` ids, prop signals name `_Instance_StateObject._ID`s,
   trigger signals name `_Instance_TriggerVolume` ids, map-entry signals name
   maps or access groups. `MonstersEliminated` means every listed template
   that exists on the map is dead; `PlayerKilledMonster` fires on any single
   kill; `MonstersEliminatedPercentage` compares the dead fraction of the
   whole hostile population with its parameter.
2. `_Template_Events` rows with `MapLocal=1` consume signals through
   `StartSignalId` / `EndSignalId`, with `MapEventStartDelay` and an
   auto-ending `MapEventDuration` in seconds.
3. Each map database gates its placed rows behind `_Instance_EventSets`
   flags (`BOSS_death=True;`) referenced by every row's `EventSetRow`.

`gameplay/map_event_state.py` loads the catalog and each map's gated content;
`services/map_events.py` owns one `MapEventRuntime` per map instance (keyed
like the combat state, attached to every session as
`gameplay_map_event_runtime`). The runtime evaluates only `ServerSignal` and
`MapSignal` rows; `ClientToServerSignal` and `ClientSignal` rows are accepted
when the client reports them through `StagingSignalCommand` (0x0113).

World happenings reach the evaluator from:

- kills: the two `_award_monster_kill_xp` sites raise
  `("monsters_killed", ...)` through the presence callback;
- movement: `_check_trigger_volumes` tests the player's world position against
  the unit-cube trigger boxes on every `MoveCommand` and reports each entry
  once; `QuestTriggerSignalCommand` (0x0125) is accepted as well;
- map entry: `PlayerEnteredMap` / `PlayerEnteredMapId` after presence;
- props: `PropInteractionCommand` (0x0039) looks the prop up by id, answers
  the way retail does (a `PropUpdateCommand` with the clicker's actor in the
  body, state 3 for a used one-shot prop, the game tick, every flag false,
  trailing actor 0, then a one-record `PropInfo` refresh) and raises
  `PlayerInteractedProp` with the instance id.

Initial map population and runtime transitions use the same event-set rule:
all `=True` flags must be active and every `=False` flag must be absent. This
includes baseline NPCs/props/exits in sets containing only negative flags.
Signals also evaluate quest predicates and `MapUnlocked` / `MapNotUnlocked`.
Map discovery is recorded per character on entry and persists through travel
and relogging; the development setting that exposes every fast-travel map
never advances these signal conditions.

When a map-local event starts or stops, the affected event sets are
recomputed and the instance receives:

- `EventUpdateCommand` with one entry, event id 0 and the map-local flag,
  to every session, for every started or stopped event (retail's exact
  mid-map shape; `NewEvent`/`DiscardEvent` are never sent);
- `NewMonster` actors for the gated `_Instance_SpawnPoint` rows, registered
  on the shared `LocalCombatState` (`add_runtime_monsters`) and announced
  through the normal vicinity path; rows whose template already stands on the
  transform (boss rooms materialize their boss on entry) are skipped;
- `PropInfoCommand` records for gated state objects (scene GUID) and
  state-object spawn points (zero GUID), which is how retail creates props
  mid-map; `DiscardPropCommand` hides them again. Only interactive, chest,
  and signal-referenced objects are published, always with an empty
  operation string, as retail sends even for interactive props;
- a fresh `ExitInfoCommand` and `gameplay_map_exits`, so exits revealed by a
  boss kill become usable.

Late joiners receive the running events in their initialization
`EventUpdate`, the published props through `PropInfo`, and the revealed exits.
Everything logs with the `map-event` prefix.

Not implemented yet: chest loot on interaction (`LootListId`), prop
respawn timers (`RespawnTime` on state-object spawn points), `OncePerAccount`,
and general damage/status location effects (companion Minion volumes are supported).


### Secret Lair boss statues (2026-12-02)

A big elemental Secret Lair (`i0002_andermagic_big_dun` and the other
`_big_dun` scenes) offers nine bosses through nine summoning statues:
Heredur, Medusa, Spiderwitch, Bearach, Asar, Magotina, Karabossa, Bloodmage
and Nefertari. All nine are placed on **one transform** and all nine reference
the **same** `_Instance_EventSet` row, which only the last boss's flag
(`ed_e_bos_nefertari_spawn`) satisfies. Publishing every statue put eight of
them inside the ninth, so the pedestal looked empty; on the other eight boss
routes the set never opened, so it looked missing entirely.

- `SECRET_LAIR_SUMMON_FLAGS` maps each statue template to the
  `ed_e_bos_<boss>_spawn` flag the access route sets (Arachna's flag is named
  after the statue: `e_bos_secret_lair_spiderwitch` →
  `ed_e_bos_arachna_spawn`).
- `MapEventContent.props_for_sets` ignores the unreliable set gate for these
  nine, and `MapEventRuntime._select_secret_lair_summon_prop` publishes
  exactly the one the route selected (none on a farm route, which names no
  boss). The pick is remembered per instance.
- The shared set also carries the arena's lighting and waypoints, so it is
  enabled for whichever boss the route picked.
- The click summons the boss: `_Template_StateObject.MonsterId` names it
  (`e_bos_02_miniboss_<boss>_normal`) and `SpawnPoint` names the blank-`NpcId`
  `_Instance_SpawnPoint` (`e_bos_secret_lair_spawnpoint`, ~10 m into the
  arena). `MapEventService._spawn_secret_lair_boss_from_summon_prop` resolves
  both and spawns through the normal event path, which also applies the
  difficulty selection and the co-located-boss dedupe. Nothing in the map data
  spawned it before, so the one-shot statue was consumed and the arena stayed
  empty.

### Story companions and staging bosses (2026-09-09)

`gameplay/map_companions.py` resolves `_Instance_LocationEffect` volumes through
`AuraEffectId` and `StartModifiers:Minion` to `CompanionStrategy` monsters.
`services/map_companions.py` evaluates those volumes on entry and movement,
respects their EventSets, and claims one companion per owner/template in the
map combat state. Departure cleanup releases the claim; a defeated story
handoff prevents the combat companion from respawning in that map instance.

These actors reuse the summon combat/delivery machinery, with retail category
2, friendly monster faction `0x10001`, relationship 0 and the player owner.
They retain authored level/rank stats, wait for StartupDuration, follow along
navigation routes, and attack nearby hostiles. They do not disappear at the
40-unit construction leash. Named waypoints place them in the boss formation;
behavior auras unlock the authored boss-facing projectile skill. Hidden
cinematic skills are not selected as their initial combat attack.

The ordinary-map population path now resolves concrete bosses behind staging
actors just as the dedicated boss-room path does. It preserves row locations
and EventSets. In the fortress this replaces the invulnerable, untargetable
Grimmag spawner with the real quest boss and its combat skills. This uses the
existing direct boss materialization policy; it does not replay the staging
actor's full intro choreography.

Death handoffs are data driven: `IncidentLocationStatusEffects` with `ON:DIE`
and a targeted companion `Despawn` aura supply the delay, victim template and
radius. A native Hit/Kill retires that companion, using its DeathDuration,
while the ordinary boss-kill signal reveals the NPC and later the exit.
Timers check map incarnation and combat identity. On re-entry, persisted
completed kill tasks restore the earned handoff event without new kill credit
or rewards.

Retail evidence, `capture_20260909_000000_sample_10.log`:

- 16:08:40.350: tomb Vithrandir (`a0004_companion_spellweaver_01`).
- 16:10:29.496: fortress Vithrandir (`a0005_companion_spellweaver_01`).
- 16:11:33.292: real Grimmag, separate from the staging actor.
- 16:12:36.101: Grimmag Hit 0/1112 and Kill, corpse duration 350 ticks.
- 16:12:38.658: Vithrandir Hit 0/452 and Kill, corpse duration 150 ticks.
  His position matches the second `mentor_waypoint`. The authored boss
  death aura has DE=2.5 and radius 11, targeting that companion explicitly.
- 16:12:52.570: the wounded quest NPC appears, matching the 16.5-second
  `a0005_start_fortress_npc_01` event delay.
- Accepting `a0005-WayToGrimford-01-*` enables the Grimford exit.

`tests/test_map_companions.py` exercises both maps, actor wire fields, following,
attacks and formation changes, all four class quest chains through real NPC
requests, re-entry, duplicate notifications and stale callbacks. This does
not implement every escort/protect script: arbitrary hold-ground objectives,
non-companion location effects and full cinematic skill sequencing remain
outside this support. Client animation playback still requires an in-game
validation pass.


## Event-driven spawn areas

Event activation now materializes newly enabled `_Instance_SpawnArea` density
populations as well as fixed `_Instance_SpawnPoint` actors. Positions use the
existing navigation/terrain projection, and runtime actor IDs are associated
with their event set for retirement and duplicate prevention. Areas are selected
within the newly enabled sets so an earlier wave with the same transform cannot
mask the next wave through difficulty-variant deduplication.

Client data contains SpawnListId references without the original server spawn
list table. The event path reconstructs eligible pools from the running wave's
authored `MonstersEliminated` selectors, rank and spawn-list tokens, falling back
to the ordinary map population pool where needed. Exact retail random weighting
is not available in these assets. Invisible countdown markers without combat
skills remain presentation-only; their absence no longer prevents wave monsters
from spawning. The anniversary random sequence is regression-tested through
all five clears and reward activation.

The anniversary arena's final wave can produce a 2,703-byte monster visibility
transaction (69 actors), exceeding the 1,232-byte client payload budget. All
three visibility paths (event spawn, movement discovery, and peer sync) now
use the same MTU-aware reliable sender. Sending this transaction unsplit left
it unacknowledged and blocked subsequent ordered replies, including reward
chests. The regression uses the actual Painful final-wave population, loses
and retransmits a fragment, and verifies delivery of the main reward chest,
one guardian chest, two champion chests, and one leader chest. The full random
wave sequence checks those exact five chests at every authored difficulty
(0 through 9).

Wave events now broadcast the final **5, 4, 3, 2, 1** seconds to initialized
players sharing the map instance, followed by **Wave N** when the event starts
and its monsters are spawned. Wave delays have a five-second minimum; longer
authored delays remain intact. Numbered wave IDs (including difficulty and A/B
suffixes) supply N. Unnumbered monster/boss wave events use **Monster wave** or
**Boss wave**. Countdown marker and wave completion events do not announce waves.

Both spawn timers and countdowns use the same monotonic deadline. Cancelled,
replaced, or already-started events ignore stale callbacks, and delayed
callbacks skip expired digits. Late joiners receive subsequent ticks without
resetting the instance's timer. Countdown digits use `MessageCommand` type 5,
one kind-1 integer, actor 0 (native handler `0x1405e5c7c`). The wave label uses
`ServerToClientMsgCommand` (`0x0170`): int32 type 0, message string, empty
auxiliary string, actor 0. Its decoder is `0x14093e6f4`; `ClientMessageManager`
at `0x1401d9978` routes type 0 to the nonmodal `MessageWidget` queue. Types 1/2
would open dialogs and are not used. Labels are currently server-supplied English.

Density pools exclude bosses and boss staging actors, including when a wave
selector contains them. Fixed spawn points retain their event gates. See
[BOSS_SPAWNS.md](BOSS_SPAWNS.md) for the duplication investigation, authored boss
coordinates, and population regressions.

### Authored elite ranks

Two independent rules used to erase every Guardian, Champion and Leader from an
event map.

`_Instance_SpawnArea.MaxChampionSpawn` names how many of a volume's actors are
the champion variant of its list; only the `f4201_pve` special case honoured it.
Every other champion volume — including the New Moon city's eight night volumes
and eight day volumes — spawned its ordinary pool only.
`_SPAWN_AREA_CHAMPION_TEMPLATES` binds a map's champion volumes to the actor
they should place (`e_new_02_hg_champion_stonegolem_01` for the city), and the
materializer promotes up to `MaxChampionSpawn` positions per volume. The
binding stays explicit: 102 shipped maps carry champion volumes, most of them
for scaling variants whose retail SpawnList membership is not exported, so a
guessed champion would add elite ranks across a hundred dungeons at once.

Separately, the encounter builder demotes authored elite ranks to ordinary
monsters at `scaling_difficulty == 0`, because normal difficulty has no
scaling Guardian/Champion/Leader variants. `*_event` ranks are the exception:
event maps author their population as elite by design, so
`_authored_event_elite` keeps `champion_event`, `guardian_event` and
`leader_event` intact at every difficulty. Without it the promoted champions
were still serialized as `monster` with an empty `rank_id` and `field_e4`, which
is the flag the client reads to draw the rank ring.

The New Moon city's Guardians and Leaders are not part of the permanent
population: they are the proof-wave encounters. `_Instance_SpawnPoint` rows 21-30,
34-39 sit behind `e_new_02_w_a_start_clear_area_01..03`,
`e_new_02_w_a_start_kill_leader`, `e_new_02_w_b_start_leader_roots_01..03` and
`e_new_02_w_b_start_guardian_roots`, and those map-local events start from
`PlayerEnteredMap` / `MonstersEliminated` / `PlayerInteractedProp` rules gated on
`e-new-02-witch-proof-01-n-re` and `-02-n-re`. Those two quests require both
`e-new-02-witch-06a-n` and `e-new-02-witch-06b-n` to be finished, and their giver
`e_new_02_witch_a_01` stands in Kingshill behind `newmoon_event_02`. A character
earlier in the chain therefore sees no Guardian or Leader on the map, and that
is the authored gate rather than a spawn defect.

The White Queen (`e_newmoon_blakborg_white_dun`) and Black Queen
(`e_newmoon_blakborg_black_dun`) realms each author three active density areas
with `champion_event` ranks. The White list is `spawnlist`; the Black list is
`Blakborg_Monster`. The server rebuilds each ordinary list from the authored
New Moon Heroic Grounds Norsegnome, shaman and stone-golem templates. The
separate `MaxChampionSpawn` quotas replace only those slots with
`e_new_02_hg_champion_stonegolem_01`; the remaining density mobs use the
ordinary templates. The empty-list area remains an exclusion volume and does
not invent mobs absent from the DB4.

Each realm DB4 also contains one quest `TriggerVolume` (`new02expl09` for White,
`new02expl12` for Black), three recall-altar StateObjects, and eleven
difficulty variants of its equipment-trader NPC behind the final trader
EventSet. Each has its realm's persistent fairy-fire pot
(`e_new_02_pot_white_01` / `e_new_02_pot_black_01`) as a
`StateObjectSpawnPoint`. Map-local `PlayerKilledMonster` signals reveal the next
altar after each mini-boss. Clicking an altar resolves its `MonsterId` and
`SpawnPoint` and spawns the authored Queen encounter. Enabling the final event
reveals only the NPC variant for that map difficulty. The DB4 has no separate
StageTrigger table for these realms; its quest trigger and map-local signal
rules are the authored path.
