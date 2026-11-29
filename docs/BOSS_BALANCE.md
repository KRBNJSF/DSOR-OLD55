# Boss combat balance

## Coverage

The map-content audit resolves **95 concrete boss templates on 67 maps**.
The same stat pipeline handles every rank family in that set, including story,
event, scaling-dungeon, Parallel World, and multi-actor phase bosses. It keeps
each template's authored base stats, rank, level curve, map difficulty, and
phase resources; party tuning is applied after those values are resolved.

Parallel World boss templates in the audited map set:

| Map | Boss template(s) |
| --- | --- |
| `pw002_alliance_fortress_01_dun` | Grimmag phases 01A/B, 02A/B, 03A/B |
| `pw003_grimmag_01_boss` | `boss_grimmag` |
| `pw006_arachna_01_boss` | `boss_arachna` |
| `pw009_heredur_01_boss` | `boss_heredur` |
| `pw012_bearach_01_boss` | `boss_bearach` |
| `pw015_khalys_boss_01` | `boss_khalys` |
| `pw018_herold_01_boss` | `boss_herald` |
| `pw021_sigrismarr_01_boss` | `boss_sigrismarr` |
| `pw024_medusa_01_boss` | `boss_medusa` |
| `pw027_gorga_01_boss` | `boss_gorga` (spawned by the map's Gorga spawner) |
| `pw030_teleportarium_01_boss` | `f4203_boss_destruktor_06_normal` |
| `pw102_mortis_01_boss` | `boss_mortis_phase1` |
| `pw207_sargon_boss` | `boss_sargon_big_template` (retained map asset; `worldboss` rank) |

## Parallel World difficulty range

The checked-in release225 extraction already contains Parallel World
`_Template_MapConfig` accesses at difficulties 1–10 and matching
`_Template_DifficultyFactors` rows 0–10. The extra access tiers are scoped to
Parallel World; other R225 map selectors remain capped at difficulty 6.
Difficulty 10 is Infernal VII. The server-side access, unlock-event, loot
settings, and reward curves now carry these tiers through the Infernal VII
range.

| Tier | Label | Monster HP factor | Monster damage factor | Defense multiplier |
| ---: | --- | ---: | ---: | ---: |
| 6 | Infernal III | 57× | 11× | 1.6× |
| 7 | Infernal IV | 85× | 16.5× | 1.8× |
| 8 | Infernal V | 128× | 24.2× | 2.0× |
| 9 | Infernal VI | 191× | 33× | 2.2× |
| 10 | Infernal VII | 287× | 44× | 2.5× |

These are the extracted difficulty factors applied after each monster's
authored template and level curves. I also inspected the supplied client's
unpacked cache: its `static.db4` contains the same 112 difficulty 7–10 access
rows across 28 Parallel World map templates, with the same tier 7–10 monster
HP, damage, and defense factors. The client's English `gui.window.xml` labels
`difficultyIdLevel10` and `travelItemDifficulty10` as Infernal VII, and the
Parallel World boss achievements include difficulty-10 entries. This confirms
the client content and labels support Infernal VII. Native `dro_client64.exe`
code-path behavior remains unverified: REA's Ghidra analysis terminated at a
locked-buffer checkpoint before it returned native evidence.

## Party-size targets

Bosses use their authored solo stats for one active player. For each additional
player sharing the instance, boss health rises by 65% of its solo value and
boss attack damage rises by 8% of its solo value. Scaling stops at the
five-player party cap. The server applies these factors to every concrete boss
actor, so a multi-part boss or later scripted phase uses the same party scale.

| Players | Health factor | Boss damage factor | Armor/resistance factor from party size |
| ---: | ---: | ---: | ---: |
| 1 | 1.00× | 1.00× | 1.00× |
| 2 | 1.65× | 1.08× | 1.00× |
| 3 | 2.30× | 1.16× | 1.00× |
| 4 | 2.95× | 1.24× | 1.00× |
| 5 | 3.60× | 1.32× | 1.00× |

Keeping defense independent of party size lets more players shorten the fight
without making every individual hit proportionally less effective. Difficulty
still scales defenses through the authored `DefenseMultiplier`; Parallel
World boss ranks also retain their own `ResistanceFactor`.

Private dungeons count connected members of the same group and run. Public
maps count players on the same map access. The selected count is stored on the
shared encounter so map-entry bosses and scripted phase spawns agree.

## Stat resolution

The loader applies the static database's values in this order:

```text
health = template HP × level HP curve × rank HP factor × difficulty HP factor × party health factor
damage = template min/max damage × level damage curve × rank damage factor × difficulty damage factor × party damage factor
defense rating = template armor/resistance × resistance level curve × rank resistance factor × difficulty DefenseMultiplier
```

The same defense ratings are sent to the client and retained by the server for
authoritative boss-hit resolution. For a damage channel, the server uses the
monster's level progression threshold `T` and its effective rating `R`:

```text
damage received = raw damage × T / (T + R)
```

Mixed-damage skills use their authored channel weights. Dark Magic and
Andermagic use the same resistance rating. This closes the old gap where boss
armor and resistance appeared in monster stats but did not reduce authoritative
player damage.

## Phase defenses and breaks

The active status resources remain the source of truth for all three shared
boss phases:

| Phase | Armor/resistance breaks | Defense change | Boss damage |
| --- | --- | --- | --- |
| `boss_phase_01` | Blocks armor and resistance break groups | Authored base ratings | Authored base damage |
| `boss_phase_02` | Allows breaks, except where a boss-specific immunity still applies | Adds 30% to armor/resistance ratings for Physical and all five elements | Authored base damage |
| `boss_phase_03` | Blocks new armor and resistance breaks | Keeps phase two's 30% armor/resistance increase | Adds 15% outgoing damage |

Active relative armor/resistance modifiers adjust the rating before the damage
formula runs. Thus a phase-two resistance buff and an accepted player break
work against the same rating. The shared phase rules are overlaid by each
boss's permanent immunity effects, so a phase allowing breaks does not imply
that every damage channel is breakable. An already-applied timed break runs
until its own duration expires even if a later phase prevents new breaks.
The static `boss_phase_02` resource explicitly stops phase one, adds the 30%
defense modifier, and is applied on damage. `boss_phase_03` is applied at low
health, has no exclusive group and does not stop phase two, so its defense
increase remains active while break immunity and the 15% damage bonus are
added. The low-health unlock also enables the authored Heredur, Bearach,
Arachna, and Medusa enrage skills.

The classic Parallel World bosses have these additional permanent overlays:

| Boss | Persistent immunity affecting defense breaks |
| --- | --- |
| Grimmag | Fire resistance and fire-debuff groups |
| Arachna | Poison resistance and poison-debuff groups |
| Heredur | Ice resistance and ice-debuff groups |
| Bearach | Lightning resistance and lightning-debuff groups |
| Khalys | `BOSS_Immunity` blocks mind control only; it does not add a defense-break immunity |
| Herald | Fire resistance and fire-debuff groups |
| Sigrismarr | Ice resistance and ice-debuff groups |
| Medusa | Poison resistance and poison-debuff groups |
| Mortis phases 1 and 2, plus the Bone Dragon add | `BOSS_Immunity_ALL` blocks armor breaks, resistance breaks, and broad defense-debuff groups |

These overlays come from the extracted `_Template_Monster` permanent status
effects and the corresponding `_Template_StatusEffect` modifier lists. They
remain active alongside `boss_phase_02` and `boss_phase_03`; therefore each
elemental boss can still reject a break against its immune element during
phase two, while other breakable channels remain available. Mortis and its
Bone Dragon add remain immune to all listed defense breaks.

## Tuning rationale

The map data already provides boss-specific solo health, damage, armor,
elemental resistances, rank multipliers, difficulty curves, and phase behavior.
Replacing those with a single flat stat set would erase those differences.
The party curve adds a consistent cooperative target while preserving those
authored differences. The initial curve targets a full five-player group's
roughly 3.6× combined solo health pool, with only a modest increase in each
player's incoming boss damage; armor breaks remain valuable when the phase
allows them.

## Parallel World post-boss trader audit

The eight classic Parallel World boss maps from Grimmag through Medusa each
contain ten difficulty-specific `Materi Trader` NPC templates and a map-local
`spawn_npc` event set. Their `PlayerKilledMonster` signal rows are disabled
and quest/task-gated in the extracted data, so the server starts that existing
event after the matching boss is confirmed dead. It filters the event set to
the NPC variant for the run's selected difficulty. Each trader offers the two
PW set pieces for the player's class that belong to that boss, priced at 500
Materi Fragments per difficulty tier. The NPC shop templates themselves have
empty `Offers` fields, so the offers are built from `_Template_ItemSet` at
request time and use the shop's existing Materi currency mapping. The later
Parallel World Gorga, Destruktor, Mortis, and Sargon arenas have no matching
trader rows and are not covered by this authored-NPC flow.
