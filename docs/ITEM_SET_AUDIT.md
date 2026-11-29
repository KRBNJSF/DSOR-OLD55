# Item-set runtime audit

This audit is pinned to this checkout's `data/db/static.db4` (the Release 225,
level-55 data), not to a newer server database.

## Current catalogue

| Measure | Count |
| --- | ---: |
| Item-set definitions loaded | 312 |
| Set tiers | 721 |
| Modifier instructions | 1,167 |
| `ActorStatusEffect` instructions | 184 |
| `SkillStatusEffect` instructions | 105 |
| Other stat/skill instructions | 878 |
| Unresolved status resources | 0 |
| Unresolved skill scopes | 0 |

All loaded set definitions parse. Every modifier kind in this catalogue has a
runtime path: actor stats and resource regeneration flow through
[`player_combat_stats.py`](../gameplay/player_combat_stats.py); per-skill
damage, resource cost, cooldown, sequence, and status changes flow through
[`local_combat_state.py`](../gameplay/local_combat_state.py); status programs
and their event hooks flow through
[`item_set_procs.py`](../gameplay/item_set_procs.py) and
[`item_set_events.py`](../services/item_set_events.py). Cooldown modifiers
participate in the server's cast reservation, in PvE and PvP.

The four `SkillHitBlocked` rows are routed through the same authoritative
block event as `HitBlocked`. The four `EquippedOffenseLH` Dragon Weapons roots
start at the one-third-health transition and end on
`OFF:EquippedNoOffenseLH`; equipping that set while already below the
threshold also starts its missing root.

The only intentionally inactive event rule is the one row authored with
`ON:Disabled`. The 20 triggerless actor instructions are `modAE` parameter
changes to effects that another rule or item has already installed; they are
not free-standing buffs.

## Fixes from this pass

Three Dragon Weapons bonuses placed two skill scopes before the status
resource, for example:

```text
addVE,mightystab,stab,Burn,C:1.0,...
```

The previous parser treated `stab` as the status resource, so the Ranger,
Warrior, and Dwarf weapon bonuses never reached their skills. The shared parser
now recognizes every scope before the final status id, and uses that format in
skill geometry, proc matching, socket overrides, set cleanup, and minion-set
resource tracking. All six Ranger/Warrior/Dwarf skill-scope combinations now
resolve their authored critical-hit burn.

Dragan's Energy Beam cooldown status creates an `AddAE` aura with
`AuraTargets:Enemies`. That target field selects who gets hit; it does not make
the aura world anchored. The server now keeps the authoritative area attached
to the owner for `AddAE`, while explicit `AddLE` effects remain anchored to the
cast location. This prevents the second laser visual and damage area from
remaining at the pre-teleport position. The movement skill proc was checked
for Mage, Warrior, Ranger, and Dwarf.

PvP skill status effects stay attached to the cast's impact plan. Trigger
conditions such as `HitCritical`, `Kill`, and `KillMarked` are checked when
that impact reaches a valid target, after its actual damage and lethal result
are known. The impact path no longer re-adds a second, independently rolled
copy of the caster's set effects.

## Trigger coverage

| Authored trigger | Runtime event |
| --- | --- |
| `Immediate`, `ImmediateManaged` | Equipment reconciliation and managed aura sync |
| `Kill`, `Hit` | Accepted PvE/PvP combat resolutions |
| `HitBlocked`, `SkillHitBlocked` | Accepted block result; legacy name aliases to `HitBlocked` |
| `LowHealth`, `EquippedOffenseLH` | Transition to at most one-third health |
| `PickUpHealthGlobe`, `PickUpIngredientItem` | Successful pickup after capacity checks |
| `CostSkillResource` | Accepted cast after resource debit |
| `MaxStackSize...` | Accepted stack-cap transition |
| `Disabled` | Intentionally inactive database content |

PvP and PvE use the same wearer-owned modifier sources and accepted-hit
pipeline. A viewer's equipment is not used to shape another character's hit.

## Regression coverage

`tests/test_item_set_skill_rules.py` audits the complete set catalogue and
checks the multi-scope Dragon Weapons rules and all four Dragan movement sets.
`tests/test_item_set_events.py` checks block and low-health events across all
four classes. Existing combat and set-program tests cover hit/kill, caster and
victim effects, persistence, stack caps, and cleanup.
