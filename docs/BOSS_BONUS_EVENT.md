# Defeat the Undefeatable (`boss_bonus_event_02`)

The event is fully data driven: `_Template_Events` authors the nine progress
pages, their rewards and the eight Insignia of Honor items, the map databases
author the shrines, boss spawns and chests, and `data/events_rel225_13.json`
selects the runtime instance. This note records the behaviour those sources
describe (taken from the wiki article *Defeat the Undefeatable XIV*, the last
edition with the same nine-page/eight-difficulty shape as the shipped data),
what the server does today, and where it disagreed.

## Phases

1. **Kingshill** — Queen Antonia offers
   `e-bos-02-event-introduction-quest-01-n`: pay 10 Realm Fragments
   (`e_item_teleport_change_01`) and receive one Realm Path to Circus
   Monstrorum (`e_bos_02_circus_teleport_02`). The follow-up quests hand out
   the "hard" paths for 18 fragments each.
2. **Circus Monstrorum** (`e_bos_arena_01`, access groups
   `e_bos_01_arena_01_diff_00` … `_10`) — four shrine stages, one summonable
   boss at a time, in order: (Heredur / Bloodmage) → (Arachna / Magotina /
   Karabossa) → (Bearach / Asar) → (M'Edusa / Nefertari). Clearing the fourth
   opens a timed portal in the centre of the room.
3. **Boss room (M2)** — the portal picks one of eleven realms by player level
   (`e_bos_02_*_01`, plus the Parallel World rooms `e_bos_*_pw_boss`). Each
   room holds one boss and the Undefeatable/Golden chest pair.
4. **Secret Lair (M3)** — after the boss room the player can spend a Secret
   Lairs' Offering on a big elemental lair (`i0002`, `i0004`, `i0006`, `i0008`,
   `i0010`, `i0012`). While the event runs those lairs carry the extra event
   shrine that summons a random circus boss.
5. **Chests** — see *Chests* below.

## Progress

Nine pages, one continuous counter, thresholds are cumulative in the data and
shown page-relative in the client:

| page | threshold range | minimum difficulty |
|---|---|---|
| 0 | 15 – 3900 | Normal |
| 1 | 3915 – 7800 | Painful |
| 2 | 7815 – 11700 | Excruciating |
| 3 | 11715 – 15600 | Fatal |
| 4 | 15615 – 19500 | Infernal I |
| 5 | 19515 – 23400 | Infernal II |
| 6 | 23415 – 27300 | Infernal III |
| 7 | 27315 – 31200 | Infernal IV |
| 8 | 31300 – 52000 | Infernal IV |

`LocaleIdProgressBar` labels page 8 `EWRDifficulty7` as well, which is why the
last two pages share the Infernal IV floor. Every page pays one Draken step
per reward row (5 … 50, 3000 Draken over the whole bar) plus items; the last
item of each page is `buff_progressdrop_boss_bonus_instant` (Insignia of Honor
Rush). Reward keys are remembered per character, so a page cannot pay twice.

### Insignia of Honor

The server awards the table value directly as event progress. The values are
per difficulty and per drop source:

| source | N | Pa | E | F | Inf I | Inf II | Inf III | Inf IV |
|---|---|---|---|---|---|---|---|---|
| M1 circus boss | 5 | 6 | 7 | 9 | 11 | 14 | 16 | 19 |
| M2 boss room | 40 | 50 | 60 | 70 | 100 | 120 | 140 | 160 |
| M3 Secret Lair | 60 | 75 | 90 | 105 | 150 | 190 | 230 | 275 |

The drop item follows the difficulty played (`e_bos_progress_item_t0` …
`_t7`). A Normal M2 boss therefore advances the bar by 40, not 600: the
ladder's `ProgressbarBase` value of 15 does not multiply this table, and the
generic boss-rank multiplier does not apply to ladder drops. Progress counts
only at or above the current page's difficulty; drops earned below it do not
advance the bar. Playing above the page's difficulty therefore finishes it
faster, which is the whole point of the table.

`_Template_Events.EventCollectibles` leaves page 7 without an item
(`7/;`). Page 7 requires Infernal IV, so it resolves to page 8's `t7` rather
than falling back to the Infernal III item.

Insignia are `AutoPickUp=All`, so the collectible is consumed by the event
progress callback instead of being kept in the bag. The client sees the bar
move by the awarded table value. `buff_progressdrop_boss_bonus` (Insignia of
Honor Rush) targets all eleven `e_bos_progress_item_*` ids with a relative
`DropAmount`, so the reward buff scales the same progress award.

## Chests

| chest | key | cost | loot list |
|---|---|---|---|
| The Undefeatable Chest | `e_bos_02_chest_key` | 1 | `CHEST_e_bos_NORMAL` |
| Shiny Golden Chest of Awesomeness | `e_bos_02_chest_key` | 10 | `CHEST_e_bos_GOLDEN` |
| Heroic Chest of the Fearless | `e_bos_02_super_chest_key` | 200 | `CHEST_lootlist_e_bos_SUPERCHEST` |

The key costs come from `_Instance_StateObject.KeyAmount` and match the wiki.
Keys drop from bosses in the boss rooms (and the event's last progress page);
the Key of the Fearless also drops from M2 bosses and is sold in the shop.

After the boss dies the chests appear at the start of the room, near the
entrance. How many of the six authored spots are filled scales with the
difficulty: 2 at Normal–Excruciating, 3 at Fatal, 4 at Infernal I–III and 5 at
Infernal IV. The golden chest is not guaranteed — its chance grows with the
difficulty (the wiki publishes no numbers, so `BOSS_REWARD_GOLDEN_CHANCE` is a
monotonic approximation). Both rolls are stable per map instance.

## What was wrong

1. **Boss progress was over-scaled.** The per-source table already contains
   the final progress amount, but the old path also applied the bar's
   `ProgressbarBase` and generic boss-rank scaling. A Normal M2 boss could
   therefore advance by 600 (or be multiplied again) instead of the intended
   40. The table value is now the final amount for this ladder.
2. **The drop item ignored the difficulty.** A bar's paged collectibles were
   read as "the current page's item", so a kill always dropped the insignia of
   the page being filled. It now drops the insignia of the difficulty played.
3. **No page floor.** `advance()` accepted any collectible the bar listed, so
   the last pages (Infernal IV only) could be filled by farming Normal. It now
   refuses progress below the page's difficulty, matching "playing below the
   required difficulty still yields Insignia, but they do not count".
4. **Adds paid out like bosses.** The event bosses ship with rank
   `worldboss_event` / `worldboss_event_specialLoot`, which `_rank_class` reads
   as a plain monster, so the 35 % roll ran for every add in the room. Ladder
   drops are now boss-rank only.
5. **Secret Lairs were out of scope.** The lair access groups never name the
   event, so static derivation left the six big lairs out of the event's maps
   and the M3 row of the table could never fire. The schedule now names them
   explicitly through `collectible_maps`.
6. **The chests were empty.** None of the three loot lists existed in
   `data/catalogs/prop_loot.json`, so a Heroic Chest of the Fearless consumed
   200 keys and dropped nothing. All three are authored now.
7. **Boss drop chance.** The schedule rolled the collectible at 35 %; the
   table is "per boss", so the event instance now always drops.
8. **The general rank multiplier also touched the ladder.**
   `world_loot_protocol.generate_monster_loot` applied a worldboss multiplier
   after the event catalog had sized the drop. It now leaves ladder amounts
   intact; rank scaling is applied only to paged bars that do not size their
   own stacks.
9. **Every shrine statue was published at once.** Circus Monstrorum authors
   one statue per boss a shrine can summon, all on the same pedestal
   transform, and the client binds each prop to its own scene entity. Both
   first-shrine statues (and all three of the second shrine) were published
   together, so the statues sat inside each other and the shrine read as
   missing. `MapEventRuntime._select_signal_prop_variants` now keeps exactly
   one per pedestal, stable per instance, which is also what makes "only one
   boss spawns per Shrine" true.
10. **The boss-room chests ignored the difficulty.** The rooms author six chest
    spots along the entrance corridor with both chest types stacked on each.
    The generic "one variant per spot" pass filled all six, and the type was a
    flat 50/50, so a Normal run could hand out three golden chests. Retail
    fills 2 spots at Normal–Excruciating, 3 at Fatal, 4 at Infernal I–III and 5
    at Infernal IV, and rolls the golden chest only at a difficulty-scaled
    chance; `_select_boss_reward_chests` now does exactly that.

## Where the rules live

- `gameplay/boss_bonus_event.py` — the stack table, map-source classification
  and the event's map scope.
- `gameplay/event_system.py` — `difficulty_stacks` on
  `EventProgressBarDefinition`, `collectible_for_difficulty`, `drop_stack`,
  `page_floor`, the boss-rank filter and the rank multiplier in
  `collectible_drops`.
- `gameplay/map_event_state.py` — `CIRCUS_SHRINE_TEMPLATES` and
  `_select_signal_prop_variants` (one statue per shrine),
  `BOSS_REWARD_CHEST_TEMPLATES`, `BOSS_REWARD_CHEST_COUNTS`,
  `BOSS_REWARD_GOLDEN_CHANCE` and `_select_boss_reward_chests` (chest count
  and type per difficulty).
- `data/catalogs/prop_loot.json` — the three chest lists.
- `data/events_rel225_13.json` — the instance schedule and its
  `collectible_maps`.
