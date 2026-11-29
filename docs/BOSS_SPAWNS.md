# Boss population and authored spawn locations

The 2026-09-09 investigation reproduced density-generated boss copies on
story and event dungeons, including `a0702_kingscity_past_dun`. The map content
already supplies the boss locations; the extra copies came from server fallback
population generation.

## Cause and correction

`_area_template_pool` used a map's fixed actors when no map-prefixed normal
monster templates existed. This included bosses. `AreaType=Boss` prevented that
on dedicated boss rooms, but the affected examples are `ClosedPVE` dungeons.
Several event template families also differ from their map names, making this
fallback common there.

Density pools now exclude every `Rank_boss*` template and staging actors that
resolve to a concrete boss. The filter applies to map pools, explicit list
mappings, fixed-actor fallbacks, and scripted event selectors. Fixed spawn
points and their event gates remain authoritative. The disconnected-navigation
replacement pass can place each boss template at most once.

An empty `SpawnListId` no longer falls back to fixed actors. Such areas retain
their priority exclusion geometry, including Kingscity's `no_spawn_entrance`
and `no_spawn_boss_area`, but contribute no generated population or quota.

Kingscity's only `a0702` monster template is Sargon. Its `skeleton`, `spider`,
and `beast_hound` lists now use the corresponding `reactivation_normal_*`
templates. This species mapping is inferred from the shipped list and template
names and the map's existing reactivation actors. Original server spawn-list
membership and random weights are not included in the client assets.

## Boss spawn locations

`data/maps/<map>.db4` contains `_Instance_SpawnPoint` rows with `NpcId`,
`Transform`, and `EventSetRow`. `Transform` is a 4-by-4 little-endian float matrix;
elements 12, 13, and 14 give world X, Y, and Z. These are actual actor placements,
not merely minimap symbols. Navigation and collision may correct their height.

Kingscity has exactly one `a0702_dun_boss_sargon_shadow_spawnpoint`, at
**(136, 14, -6)**, with no event gate (`EventSetRow=-1`). It has no rows in
`_Instance_PositionMarker` or `_Instance_MiniMapMarker`. Its nearby
`a0702_reactivation_10_explore` trigger is centered at `(137, 12, -2)`; that is a
quest trigger, not a second boss placement.

| Map | Boss template | Authored world position (X, Y, Z) | EventSetRow |
| --- | --- | --- | --- |
| `a0702_kingscity_past_dun` | `a0702_dun_boss_sargon_shadow` | `(136, 14, -6)` | -1 |
| `e_chr_challenge_dun_01` | `e_chr_2015_boss_krampus_challenge_01` | `(177.289, 6.089, -63.516)` | -1 |
| `e_chr_challenge_dun_02` | `e_chr_2015_boss_krampus_challenge_02` | `(95.384, 7, -72.771)` | -1 |
| `e_chr_challenge_dun_03` | `e_chr_2015_boss_krampus_challenge_03` | `(59.891, 6.753, -73.381)` | -1 |
| `e_b1205_dun_chr_2025_01` | `e_chr_boss_big_paws_mom` | `(28.784, -0.714, 139.153)` | -1 |
| `e_dra_03_2025_dun_01` | `dra_03_boss_dragan_2025` | `(0, -0.988, 7.788)` | -1 |
| `e_easter_dun_01` | `e_easter_01_dun_boss_troll_01` | `(32.630, 0.557, 70.199)` | 1106 |
| `e_fullmoon_varholm_blood_dun` | `e_ful_02_varholm_bloodmoon_00_leader_mage_01` | `(-93.456, -1.822, -11.184)` | 1132 |
| `e_hal_01_castle_dun` | `e_hal_01_boss_gwenfara_phase_01` | `(145, 48, -68)` | 154 |

A nonnegative event-set row means the point belongs to an event-controlled
population. Multiple rows can represent intentional stages or difficulty
variants. For example, Darkwood has Wendigo flee locations and separate final
battle event sets. These must retain their event gating; globally deleting all
but one boss row would break the encounter sequence.

## Scope of the content audit

The local content set contains 316 map databases, 315 of which have a
spawn-point table. A scan of every authored spawn row and event phase found
bosses on 67 maps and 95 unique concrete boss templates; every template loads
at least one runtime attack. No boss with multiple authored skill references
collapses to one or zero runtime attacks. All 74 direct/status summon targets
load as monsters; following their nested summon links reaches 96 additional
summon templates, which also load. Forty-two boss templates author phase-two
transitions. The phase resources block armor and resistance
debuffs in `boss_phase_01`, allow them in `boss_phase_02` while adding 30% to
resistance ratings, then restore the break immunity and add 15% damage in
`boss_phase_03`. The Heredur runtime regression exercises these gates.
Hidden skills remain gated when static data defines an
`UnlockHiddenSkills` source; hidden skills with no such resource can run from
the boss's authored skill list. The shared `boss_bonus_lowhealth` unlock is
applied when a boss crosses one-third health, enabling the classic Heredur,
Bearach, Arachna, and Medusa enrage skills.
All 99 boss-bearing event groups select a boss at at least one of difficulties
0, 3, or 8. After selection, no same-event boss positions overlap at those
tiers. At the default difficulty, 18 maps have active density areas, allow
density population, and lack a normal map-prefixed pool. This is an exposure
list, not a claim that all bosses are active immediately on entry:

- `a0702_kingscity_past_dun`
- `e_b1205_dun_chr_2012_02`, `e_b1205_dun_chr_2024`, `e_b1205_dun_chr_2025_01`
- `e_chr_challenge_dun_01`, `e_chr_challenge_dun_02`, `e_chr_challenge_dun_03`
- `e_dra_03_2025_dun_01`
- `e_dra_03_dun_gloomypastures_01`, `e_dra_03_dun_ironforestnight_01`
- `e_dra_03_dun_jail_01`, `e_dra_03_dun_mystranight_01`
- `e_dra_03_dun_storage_01`, `e_dra_03_dun_wildforestnight_01`
- `e_easter_dun_01`, `e_fullmoon_varholm_blood_dun`
- `e_hal_01_darkwood_dun`, `e_sum_dun_01`

A follow-up scan checked all 934 authored spawn areas across the 316 map
databases. No map-derived pool contained a boss or resolvable boss staging
actor; regression tests also cover fallback pools, explicit overrides, and
scripted event selectors. Other maps' missing retail spawn-list memberships
still use the existing non-boss fallback; this change does not reconstruct all
event support compositions.

## Verification

Default population generation before and after the correction:

| Map | Boss count before | Boss count after |
| --- | ---: | ---: |
| `a0702_kingscity_past_dun` | 124 | 1 |
| `e_chr_challenge_dun_01` | 150 | 1 |
| `e_chr_challenge_dun_02` | 112 | 1 |
| `e_chr_challenge_dun_03` | 179 | 1 |
| `e_b1205_dun_chr_2025_01` | 18 | 1 |
| `e_dra_03_2025_dun_01` | 176 | 1 |

Kingscity's shipped map database contains one authored Sargon point and three
authored `reactivation_guardian_minispider_01` points. The runtime now emits
each of those rows once; an earlier draft of this audit incorrectly described
nine guardian spiders. Under the default configuration the encounter contains
158 actors: one Sargon, three guardian spiders, 144 normal monsters, nine
champions, and one leader. No generated support stands in either named
no-spawn volume.

The focused boss regression checks verify normal/scaling boss counts and anchor
positions, support retention, empty-list exclusion, boss staging actors in
every pool source, event selector filtering, disconnected-navigation
replacement, phase armor-break gating, boss attack loading, and summon
behavior. The content audit loads all 95 map boss templates and every direct
or nested summon template. It also accounts for the known skill and status
references absent from this local database. The latest focused run completed
with 43 passed, 4 skipped, and 152 subtests passed; the adjacent movement and
summon suite added 13 passed and 27 deselected. It also checks Sargon and Zahir
difficulty variants through the event publication row format. The skipped
cases reference map databases absent from this local content set.

The skill-reference comparison now has eight unresolved authored references
across map bosses:

- Six existing static skills still lack a supported runtime action: four
  Teleport skills (`Boss01Skill04`,
  `e_ful_02_varholm_bloodmoon_leader_mage_teleport`,
  `e_new_02_MiniBossBlackWitchTeleport`, and `pw_heredur_random_teleport`),
  Dragan's scene-only `BossDraganNodeActivation`, and Bearach's zero-effect
  `pw_bearach_random_defender`. The Teleport rows do not define a verified
  destination rule, so the runtime does not invent one.
- Two skill IDs are absent from `_Template_Skill`:
  `e_nightmare_Miniboss03BearSummon` and
  `pw_arachna_base_summon_bigegg`. Their behavior cannot be reconstructed from
  this local static database. I cross-checked six other installed client and
  server `static.db4` copies; all six lack both rows and `boss_khalys_cooldown`.
  Other attacks and summon skills for those bosses still load. Arachna's
  `boss_arachna_normal_add_spideregg` and its child mob are valid monster
  templates, but the absent skill row does not establish that actor's cast
  count or arrival behavior.

Three Sargon healing-minion templates are present in the summon graph, but
their only skill is a self-applied ally aura; the local combat runtime does not
simulate that aura's healing for nearby monsters. The music-intensifier starter
is a scene actor with no autonomous attack. These four templates load as
monsters but have no ordinary attack stream.

Radius-targeted Jump attacks and bullet-backed Charge attacks now use explicit
target-point commands, and their impact positions update the server-side
monster position. Khalys's three `ChargeThrough` teleport variants use this
target-point command and retain their authored left/right illusion summons via
`boss_khalys_illusion_left` and `boss_khalys_illusion_right`. Her specific
`boss_khalys_teleport_cooldown` effect exists and applies to `Skill08`. Retired
Arachna tier-three and sewer-worm summon IDs resolve to their current static
definitions. Client playtesting has not been performed, so those movement
command visuals still need an in-game check.

Khalys's Andermight wave waits 6 seconds, then requests eight
`pw015_boss_add_anderworld_creature` mobs: two at each of four authored offsets.
The per-instruction count is two; counting only the four offsets would miss
half of the wave.

`a0404_culttower03` omits `AreaType` from its map template despite being an
approach boss arena. It is now classified with the other approach arenas so
the entry population and `BOSS_spawn` EventSet select one shared difficulty
variant. At difficulty 0 the normal Khalys remains; at higher difficulties
the matching scaling row owns the spawn.

The map data separately references `boss_khalys_cooldown`, which has no
corresponding status-effect row in the local database or extracted client
tables; its intended modifier cannot be verified from the shipped content.
Restart the server to replace previously cached encounter populations.

Boss health, group scaling, server-side armor/resistance mitigation, and the
phase interactions are specified in [BOSS_BALANCE.md](BOSS_BALANCE.md).
