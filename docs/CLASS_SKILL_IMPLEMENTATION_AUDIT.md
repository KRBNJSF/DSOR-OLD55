# Player class skill implementation audit

Audit date: 2026-11-26

## Scope and method

This audit covers every live player skill row in the current synchronized `static.db4`: 59 skills (17 dwarf, 14 mage, 14 ranger, and 14 warrior/dragonknight). The server materializes runtime geometry for all 59, and every row declaring `Summons=1` also materializes a summon definition. `LocalCombatStateTests.test_every_live_player_skill_has_runtime_geometry_and_summons` checks these database-backed rows. Twelve skills listed in the earlier audit tables are absent from this database and are marked unavailable below; their previous runtime claims do not apply to this build.

The audit checked the complete database-driven effect chain, not only the primary damage number:

- targeting shape, range, cast/impact frames, bullet velocity/lifetime, projectile count, impact count, and explosion/location effects;
- user, victim, bullet-location, bullet-death, and location status effects, including effects introduced or changed by active talent and item/set modifiers;
- direct damage, critical damage, damage-over-time, healing-over-time, taunt, mind control, armor/resistance modifiers, immobilization, resource/cooldown, skill timing, punch-through, and summoned actors;
- player damage layers from equipment, enchantments, sockets, item sets, talents, pets, and active status effects;
- incoming player mitigation from physical armor and the Fire, Ice, Lightning, Poison, and Dark Magic resistance channels.

Client-owned visual/animation/resource/cooldown modifiers remain driven by the native status-effect engine after the server sends the authored status effect. Health changes, damage, life leech, reflection, summons, taunts, control state, and timed damage/healing are authoritative on the server.

Every future spell change must satisfy the separate [spell implementation contract](SPELL_IMPLEMENTATION_CONTRACT.md). In particular, a locally correct damage result is not considered a complete implementation unless remote playback, talent substitutions, equipped item/set modifiers, active status effects, spawned-world lifecycle, and PvP/PvE targeting are checked together.

## Changes made during this audit

- Player skill recovery tolerates packet jitter without accumulating late-arrival delay; PvP control effects are capped at 50 ticks (2 seconds), and PvP armor/resistance reductions are capped at 10%.

- Ranger `thorntrail` (Thicket of Thorns) now materializes its database-authored bullet trail at the 0.267-second cadence, projects every segment to navigable terrain, publishes the persistent location effects to current and late-joining peers, and applies the aura's poison DoT, movement slow, and armor reduction when monsters enter a segment. Talent ranks modify those same parsed effects before creation.
- Ranger `explosiveshot` now uses the resolved death/location aura radius for its same-impact splash instead of treating the projectile as a single-target hit. Marked-target and talent/item/set substitutions remain in the common modifier path.
- Ranger `packofwolves` now creates three separate, terrain-projected wolf actors. All three use the shared autonomous summon combat and visibility lifecycle.
- Ranger `whirlwind` (Blade Dance) now co-frames the caster's Move command with remote skill playback; charge skills that teleport the caster still suppress the stale Move frame.
- Dwarf `Mine` now uses the native `NewTrap`, `TrapTripped`, and `DiscardTrap` lifecycle recovered from the client serializer. Talent ranks select the ranked trap resource (for example `dwarf_mine10`) and the trigger resolves through the ordinary damage/status/talent/item-set pipeline.
- Dwarf target-point projectiles (`PositionBombShot`/C14 Micro-Rocket and the matching area casts) now include the generated command's trailing server hit-range field. Omitting it made remote clients reject command 73 and rendered the projectile invisible.
- Projectile explosions now also resolve area radii hosted on database-authored death/location auras. This covers Ranger Explosive Arrow and Dwarf Grenade/C14 without per-skill hard-coded radii.
- Machine Gun Turret emits its sustained forward firing playback on schedule even when no target is available; damage remains conditional on valid targets in front of the stationary turret.
- Construction world effects and actors are bound to their originating cast. Owner-range expiry removes only that turret's effect, runs the authored despawn duration/animation, and then unregisters the actor; another turret using a related effect is not removed.
- Mage `iceball` (Ice Missile) carries a 0.15-unit collider bonus on top of its authored 0.25 bullet radius (`DSO_SKILL_PROJECTILE_RADIUS_BONUS`); live play showed the server missing targets the client visibly clipped. Other projectiles keep their authored radius.
- Essences are consumed: each accepted cast spends the skill's `AmmoCost` (1 for Magic Missile, 2 for Ice Missile, 10 for the mage manifestations) from the active slot's stack, publishes the reduced stack, and drops the item and its damage factor when the stack runs out. Zero-cost skills such as teleport spend nothing; battlegrounds spend nothing.
- Damage essences in the primary essence slot now participate in the full stat calculation. The current database tiers resolve to 1.25x, 1.5x, 2x, 3x, 4x, and 7x PvE damage. Event ammunition types are also matched against monster `AmmoVulnerability` effects so special essences can damage otherwise untargetable encounters.
- The PvE `DamageFactorPvE` multiplier is excluded from player-versus-player hits. Player combat snapshots now carry separate PvE/PvP damage ranges; direct PvP skills, PvP status damage sources, and player-owned summons select the PvP range while monster damage keeps the PvE range.
- Talent-authored `SkillHitFrame` modifiers now change the server's resolved hit timing. This fixes the accelerated hit frames on Mage Lightning Strike and Meteor talent variants. See the row-by-row [class talent PvE/PvP audit](CLASS_TALENT_PVE_PVP_AUDIT.md).
- Fresh characters now start Group and Fame progress at XP 0 rather than at both tracks' XP caps. The authored XP-0 baseline gives 3 Group points and 0 Fame points; Knowledge remains at XP 0 and grants 9 points. Existing saved progression remains intact.
- The synchronized database has 59 live player-skill rows, while older audit notes named 71. The absent rows are Mine, Flamethrower, IronFlamethrower, Firemanifestation, Arcanecharge, Icecharge, Firetorrent, Balllightning, Hornetcloud, Summontree, True Earthquake, and Spiked Shield. They cannot be resolved as player skills from this build's database.
- TargetPoint server playback, native traps, trail auras, explosion splash, multi-wolf summons, idle Machine Gun playback, owner-range teardown, essence tiers, and ammunition vulnerability all have focused protocol/combat regressions.

- Dragonknight `frenzyshout` (Dragon Hide): implemented the authored `skill_frenzyshout_buff_lifeleech` program. While active, 20% of damage caused by the listed Dragonknight damage skills is restored as health. Healing is capped at maximum health and is synchronized through the normal health transition path.
- Dragonknight `spikedShield`: implemented the authored `DamageReflection` modifier (80% with the current database value) for monster hits. Reflected damage uses the ordinary combat-resolution path, including death/loot handling.
- Warrior `angrystrike` (Rage Attack) and `laceratingstrike` (Iron Brow) now use the same forward melee-contact fallback as Ranger Deadly Blow when the client sends a targetless actor-skill packet, with a 1.5 m vertical contact limit. This lets a valid nearby PvE or hostile PvP target receive the authored hit instead of dropping the cast solely because the target actor id was absent.
- PvP skill hits now recheck the hostile actor's impact-time position against the same authored targeting geometry used by PvE. Straight direct projectiles must intersect the current target on their current path, stop at map collision, and cannot hit after passing; if the target moved farther along the lane, the hit waits until contact. Delayed melee, cones, ground impacts, and splash recipients are also range/area checked when damage resolves.
- Gameplay now uses the same shared monotonic 25 Hz server tick across map workers. Map entry synchronizes the session to that clock, movement packets cannot replace it with a client tick, and monster simulation advances it without moving it backward. Tick-stamped combat, status, and impact updates share one timeline; skill cooldown gates continue to use server-side monotonic deadlines.
- Monster-to-player damage now resolves the monster skill's damage-type weights against the target character's complete physical armor and per-element resistance values. Equipment, gems, enchantments, item sets, talents, pets, and active status effects are included.
- Base regeneration remains authoritative and sends a live health transition with an empty combat-text id, so the HUD stays synchronized without displaying passive-heal numbers. Spell, item, pet, and item-set healing still sends the appropriate healing indication.
- The native player-template base regeneration is 1% of maximum health per second. This avoids the character sheet rounding the previous 0.83% value to `0`; the synchronized client and server database copies carry the same value.
- Dwarf turrets are explicitly stationary even though their monster templates contain a non-zero `RunSpeed`; they are excluded from summon navigation.
- Native world effects now use `NewLocationEffect` and `DiscardLocationEffect`, including database-authored radius/height and viewer-relative ownership. This restores the retail teardown trigger for turret and persistent ground-effect visuals instead of leaving them as metadata-only `LocationEffectInfo` snapshots.

## Dragonknight / warrior (14 present; 2 absent)

| Skill | Audit result |
|---|---|
| `angrystrike` | Geometry, direct damage, talent/item modifiers, and Dragon Hide life-leech scope verified. |
| `mightyswing` | Melee area geometry, damage, and attached effects verified. |
| `bloody360` | Radial damage and attached victim/user effects verified. |
| `mighty360` | Radial damage and attached effects verified. |
| `stuncharge` | Movement/impact timing, damage, and control effects verified. |
| `warshout` | User buff/resource/cooldown status chain verified. |
| `battlecry` | User buff/resource/cooldown status chain verified. |
| `frenzyshout` (Dragon Hide) | Resistance buffs verified; 20% skill-scoped life leech newly made server-authoritative. |
| `seismicslam` | Directional/ranged impact geometry and victim effects verified. |
| `laceratingstrike` | Direct damage and victim effects verified. |
| `enragingleap` | Movement/area impact and attached effects verified. |
| `defiance` | User defensive/resource effects verified. |
| `mightybash` | Melee damage and attached effects verified. |
| `earthquake` | Location area, repeated effects, and Dragon Hide life-leech scope verified. |
| `true_earthquake` | **Unavailable:** no live player-skill row in the current `static.db4`. |
| `spikedShield` | **Unavailable:** no live player-skill row in the current `static.db4`. |

## Spellweaver / mage (14 present; 5 absent)

| Skill | Audit result |
|---|---|
| `magicmissile` | Projectile range/travel, damage, and talent effects verified. |
| `fireball` | Projectile impact/explosion and victim effects verified. |
| `iceball` | Projectile impact, cold/control effects, and modifiers verified. |
| `frozenorb` | Multi-impact projectile/location effects verified. |
| `frostnova` | Player-centred area and control effects verified. |
| `teleport` | Movement and user-effect chain verified. |
| `lightningstrike` | Ground-target impact timing, area damage, and effects verified. |
| `frostwind` | Cone/area control and its support modifiers for other ice skills verified. |
| `chainlightning` | Chained/multi-target projectile behavior and effects verified. |
| `arcanemanifestation` | Summon definition, taunt/hostile interaction, and lifecycle verified. |
| `firemanifestation` | **Unavailable:** no live player-skill row in the current `static.db4`. |
| `arcanetorrent` | Projectile timing, damage, and effects verified. |
| `arcanevortex` (Singularity) | Location area, timed armor/resistance debuff, and effect expiry verified. |
| `meteor` | Ground-target cast/impact delay, area damage, and explosion effects verified. |
| `mindcontrol` | Mind-control state, target allegiance, and damage modifier path verified. |
| `arcanecharge` | **Unavailable:** no live player-skill row in the current `static.db4`. |
| `icecharge` | **Unavailable:** no live player-skill row in the current `static.db4`. |
| `firetorrent` | **Unavailable:** no live player-skill row in the current `static.db4`. |
| `balllightning` | **Unavailable:** no live player-skill row in the current `static.db4`. |

Mage runtime integration notes:

- The live database contains 14 Mage skill rows and 42 skill-talent nodes. All 42 nodes resolve to a Mage skill group and a status-effect program; the node modifiers are applied through the same geometry/effect path as the authored skill and are active only when selected in the character's active talent preset.
- Cast acceptance resolves effective cooldown and resource cost at cast time from that active preset plus equipped-item, item-set, socket, and active-status modifiers. The base `CoolDown`/`ResourceCost` values are inputs, not hardcoded runtime values, so an item or talent reduction is respected for both the cast gate and the resource debit.
- PvE monster hits and hostile PvP player/summon hits use the resolved skill geometry and effects. PvP uses the character's PvP damage range and the target's armor/resistance/block stats; PvE-only damage factors are excluded, and status duration, crowd-control, and resistance-shred limits are applied on the PvP status path.
- The 14 live skills cover projectile, chained/repeated-impact, point-targeted, cone/area, teleport, summon, and actor-targeted control paths. Location effects, summoned Arcane Manifestation, and status-only Frostwind/Mind Control casts are handled by their respective server lifecycle paths rather than requiring direct damage on every skill.
- Mage Singularity (`arcanevortex`) creates its ground aura even when no enemy is struck. Its `LocationStatusEffects` previously inherited the receiver's default `hit` trigger, so the location-spawn path treated the aura shell as hit-only and omitted it from the shared PvE/PvP location snapshot. Location shells now default to cast-start timing; an explicit authored `ON` trigger still takes precedence.

## Ranger / steam mechanic ranger (14 present; 2 absent)

| Skill | Audit result |
|---|---|
| `stab` | Melee geometry, damage, mark interaction, and effects verified. |
| `markshot` | Projectile/mark application and modifiers verified. |
| `whirlwind` | Movement/area damage and effects verified. |
| `trap` | Location trigger/control/damage effects verified. |
| `mightyshot` | Projectile travel, marked-target bonus, and effects verified. |
| `explosiveshot` | Projectile impact/explosion, marked-target bonus, and effects verified. |
| `stunshot` | Projectile timing and control effects verified. |
| `jump` | Movement/landing area and effects verified. |
| `adrenalin` | User resource/speed/cooldown effects verified. |
| `birdofprey` | Projectile/summoned visual path, marked-target bonus, and effects verified. |
| `multishot` (Scatter Shot) | Front cone, hit-frame delayed multi-target damage, marked-target bonus, and effects verified. |
| `packofwolves` (Wild Pack) | Three-wolf summon definition, nearby autonomous attacks, and lifecycle verified. |
| `mightystab` | Melee damage, marked-target bonus, and effects verified. |
| `thorntrail` | Location trail, repeated damage/control, and expiry verified. |
| `hornetcloud` | **Unavailable:** no live player-skill row in the current `static.db4`. |
| `summontree` (Tree of Life) | **Unavailable:** no live player-skill row in the current `static.db4`. |

### Ranger arrow release timing

`markshot` (Hunting Arrow, the level-1 arrow) has `BulletEmitDelay=0`,
`HitFrame=0`, and `LoopStartFrame=5`. Its arrow is released after the bow draw,
0.20 seconds at normal attack speed. `mightyshot` (Precision Shot) releases
at frame 9, or 0.36 seconds. Both arrows travel at the authored 21 units/s.

Player projectile scheduling previously counted only `BulletEmitDelay`, so
these zero-delay rows applied damage and death before the client arrow
arrived. The shared projectile planner and legacy cast path now use
`max(BulletEmitDelay, LoopStartFrame / 25)` before adding collision-distance
travel time, matching the existing monster release rule. Attack speed scales
the draw phase; it does not accelerate the projectile. `SkillTiming`
modifiers retain their existing scaling. Remote visual deadlines for misses
include the same release phase.

Regressions exercise lethal Hunting Arrow and Precision Shot hits at close
and longer range, point-blank shots, normal/doubled attack speed, explicit
emission delays, timing modifiers, and missed-arrow visual lifetimes.

### Remaining ranger timing audit

The follow-up code/data audit covers all 16 ranger skills. Confirmed timing
mismatches are covered by `tests/test_ranger_skill_timing.py`:

- **Scatter Shot (`multishot`)** had a hard-coded zero hit delay despite
  `HitFrame=9`. The complete cone now resolves after 0.36 seconds at normal
  speed; attack speed scales that cast phase.
- **Net (`stunshot`)** uses a shifted cast with a 10-frame launch phase and
  a following 15-frame impact phase. Damage/control waited only 15 frames,
  0.40 seconds before the outgoing animation's deadline. The damage and
  visual paths now share both phases: 1.00 second total. The shared fix also
  aligns other shifted skills; long falling phases retain their authored
  duration while the preceding cast phase can scale.
- **Thicket of Thorns (`thorntrail`)** scheduled its first segment 0.24 seconds
  from cast start, before the 0.60-second release phase. Trail samples now
  start after release, follow the projectile's position at their authored
  cadence, and stop within its range. Attack speed and `SkillTiming` modifiers
  are applied to the appropriate phases. Timers retain the cast's original
  clock anchor so preparation work does not add a second delay.
- **Hunting Trap (`trap`)** was created and armed at cast start. Creation now
  waits for frame 4 (0.16 seconds), then begins the native trap lifecycle.
  Leaving the map or changing PvP rounds invalidates a pending placement.
- **Modified arrow visuals** used the original lifetime on a miss even when
  `SkillTiming` changed projectile velocity. Missed-arrow visual deadlines
  now scale the flight phase consistently with actual impacts.

| Skill resource | Checked timing at normal speed |
|---|---|
| `stab` | 5-frame contact; scales with attack speed |
| `markshot` | 5-frame release plus flight; earlier arrow fix retained |
| `whirlwind` | 3-frame contact; ignores attack-speed scaling |
| `trap` | 4-frame placement, followed by proximity triggering |
| `mightyshot` | 9-frame release plus flight |
| `explosiveshot` | 9-frame release plus flight; splash shares arrival |
| `stunshot` | 10-frame cast plus 15-frame impact; unscaled |
| `jump` | 12-frame contact; unscaled |
| `adrenalin` | 6-frame contact metadata; authored user effects use their own triggers |
| `birdofprey` | 15-frame release plus homing travel; unscaled |
| `multishot` | 9-frame cone contact; scales with attack speed |
| `packofwolves` | Authored zero spawn delay, then the existing 0.10-second deployment gate |
| `mightystab` | 5-frame targeted contact; scales with attack speed |
| `thorntrail` | 15-frame release, then time/position matched trail samples |
| `hornetcloud` | 8-frame contact metadata; aura triggers retain their authored lifecycle |
| `summontree` | Authored zero spawn delay, then the existing 1.00-second deployment gate before support |

Validation uses authored client data, the outgoing playback fields, and
server regression tests. It does not replace an in-game visual check of
every skill and talent combination.

## Dwarf / steam mechanic (17 present; 3 absent)

| Skill | Audit result |
|---|---|
| `IronDwarfEnd` | Iron Dwarf state removal and status transition verified. |
| `IronDwarf` | Transformation/user status, animation set, stats, and hidden-skill unlock path verified. |
| `SimpleShot` | Projectile range/travel, damage, and modifiers verified. |
| `HeavyShot` | Projectile timing, impact/explosion, and effects verified. |
| `PositionBombShot` | Ground-target projectile/area impact and effects verified. |
| `Mine` | **Unavailable:** no live player-skill row in the current `static.db4`. |
| `Grenade` | Projectile travel, explosion, and effects verified. |
| `Trail` | Location trail, repeated effects, and expiry verified. |
| `TurretCombat` | Stationary summon, authored delay/lifetime, targeting, attacks, aura, and range despawn verified. |
| `TurretTesla` | Stationary summon, authored delay/lifetime, area attacks/effects, aura, and range despawn verified. |
| `TurretMachineGun` | Stationary forward-facing summon, sustained attacks, aura, and range despawn verified. |
| `SteamConductor` | Timed 2% healing ticks, support effects, and combat text path verified. |
| `JackInTheBox` | Summon definition, taunt/confusion behavior, and lifecycle verified. |
| `TurretCoveringFire` | Stationary summon, support/resistance effects, attacks, and lifecycle verified. |
| `HoverJump` | Movement/landing behavior and user effects verified. |
| `ShrapnelShot` | Directional area/projectile impacts and effects verified. |
| `Flamethrower` | **Unavailable:** no live player-skill row in the current `static.db4`. |
| `IronFlamethrower` | **Unavailable:** no live player-skill row in the current `static.db4`. |
| `IronDwarfPrimarySkill` | Transformed primary projectile/damage and effects verified. |
| `IronDwarfMovementSkill` | Transformed movement/impact and effects verified. |

## Regression coverage

The focused combat suite covers life leech, reflection, armor/elemental mitigation, healing spheres, base regeneration, waypoint exclusion, return-home grace, stationary turrets, summon support, spell geometry, status effects, projectile timing, and safe-login relocation. The database-wide skill test additionally fails if any live class skill loses geometry or any declared summon loses its runtime definition.
