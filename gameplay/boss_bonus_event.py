"""Retail drop rules for Defeat the Undefeatable (``boss_bonus_event_02``).

The client data authors the event's nine progress pages, their reward tables
and the Insignia of Honor items, but how many insignia one boss hands out was
a server-side number. The wiki's *Insignia of Honor Drop List* records it per
difficulty and per drop source (M1/M2/M3 in the article's own terms):

===========  ==  ==  ===  ===  =====  =====  =======  ======
source        N  Pa   E    F   Inf I  Inf II Inf III  Inf IV
===========  ==  ==  ===  ===  =====  =====  =======  ======
M1 circus      5   6    7    9    11     14     16       19
M2 boss room  40  50   60   70   100    120    140      160
M3 lair       60  75   90  105   150    190    230      275
===========  ==  ==  ===  ===  =====  =====  =======  ======

The values are already the progress stack size awarded by a boss kill. The
collectible's ``ProgressbarBase`` must not multiply them again: a Normal
boss-room kill awards 40 progress, not ``40 * 15``.

Sources are recognised from the map the kill happened on:

* ``e_bos_arena_01`` -- the Circus Monstrorum hub, nine shrine bosses;
* ``e_bos_02_*`` and the Parallel World boss rooms -- one boss per run;
* the big elemental Secret Lairs -- the event shrine boss added to them while
  the event runs.
"""

from __future__ import annotations

from dataclasses import dataclass
import re


# Same normalisation ``event_system._map_key`` applies; kept local so that
# ``event_system`` can import this module without a cycle.
_DIFFICULTY_SUFFIX = re.compile(r"_diff_\d+$", re.IGNORECASE)


def _map_key(value: object) -> str:
    return _DIFFICULTY_SUFFIX.sub("", str(value or "").strip()).casefold()


CIRCUS = "circus"
BOSS_ROOM = "boss_room"
SECRET_LAIR = "secret_lair"

# ``_Template_Events.Id`` of the event this module describes.
TEMPLATE_ID = "boss_bonus_event_02"

# Insignia of Honor per boss kill, indexed by map difficulty (Normal .. Infernal
# IV). Higher tiers (Infernal V-VII, difficulties 8-10) keep the Infernal IV
# stack: the shipped event only authors eight difficulties.
STACKS_BY_SOURCE: dict[str, tuple[int, ...]] = {
    CIRCUS: (5, 6, 7, 9, 11, 14, 16, 19),
    BOSS_ROOM: (40, 50, 60, 70, 100, 120, 140, 160),
    SECRET_LAIR: (60, 75, 90, 105, 150, 190, 230, 275),
}

# ``e_bos_01_arena_01_diff_04`` is the access group of the arena template
# ``e_bos_arena_01``; both spellings reach the drop path.
CIRCUS_MAPS = frozenset({"e_bos_arena_01", "e_bos_01_arena_01"})

BOSS_ROOM_PREFIXES = (
    "e_bos_02_",
    "e_bos_grimmag_pw_boss",
    "e_bos_herald_pw_boss",
    "e_bos_khalys_pw_boss",
    "e_bos_mortis_pw_boss",
    "e_bos_sigrismarr_pw_boss",
)

# The big elemental lairs are the only ones the event route opens; the small
# variants have no ``*_event_*`` access row.
SECRET_LAIR_MAPS = frozenset({
    "i0002_andermagic_big_dun",
    "i0004_fire_big_dun",
    "i0006_ice_big_dun",
    "i0008_lightning_big_dun",
    "i0010_physical_big_dun",
    "i0012_poison_big_dun",
})

# Every map the event's bosses can be killed on. The schedule names this list
# as the instance's ``collectible_maps``: the lairs are shared with other
# events and are not reachable from the event's travel items, so static-data
# derivation alone never scopes them to Defeat the Undefeatable.
PROGRESS_MAPS = frozenset({
    *CIRCUS_MAPS,
    "e_bos_02_balor_01",
    "e_bos_02_djinn_01",
    "e_bos_02_dragan_01",
    "e_bos_02_gorga_01",
    "e_bos_02_gwenfara_01",
    "e_bos_02_herald_01",
    "e_bos_02_khalys_01",
    "e_bos_02_sigrismarr_01",
    "e_bos_02_teleportarium_01",
    "e_bos_grimmag_pw_boss",
    "e_bos_herald_pw_boss",
    "e_bos_khalys_pw_boss",
    "e_bos_mortis_pw_boss",
    "e_bos_sigrismarr_pw_boss",
    *SECRET_LAIR_MAPS,
})

PROGRESS_ITEM_PREFIX = "e_bos_progress_item_t"

# Ranks the shipped boss templates use. ``worldboss_event`` and
# ``worldboss_event_specialLoot`` are the arena and boss-room bosses; a plain
# ``boss``/``worldboss`` shows up on Parallel World variants.
_BOSS_RANK_PREFIXES = ("worldboss", "boss")

M2_DEFEAT_KEY = "e_bos_02_chest_key"
M2_FEARLESS_KEY = "e_bos_02_super_chest_key"
M2_GRYPHON_FEATHER = "pet_ingredient_feather_02"
M2_MATERIA_CORES = (
    "crafting_core_pw",
    "pw_crafting_core_augment",
    "pw_crafting_core_soul",
    "pw_crafting_core_pristine",
)
M2_TELLURIAN_CORES = (
    "crafting_core_normal",
    "pw_crafting_core_augment",
    "pw_crafting_core_soul",
    "pw_crafting_core_pristine",
)
# The XIV page gives the overall 1-4 range and says it scales by difficulty,
# but does not publish each tier's exact interval. Scale the roll's cap to 4.
M2_DEFEAT_KEY_MAX_BY_DIFFICULTY = (1, 2, 2, 3, 3, 4, 4, 4)
# Key of the Fearless has no published odds; these rise from Infernal I to IV.
M2_FEARLESS_KEY_CHANCE_BY_DIFFICULTY = (
    0.0, 0.0, 0.0, 0.0, 0.05, 0.10, 0.15, 0.20,
)


@dataclass(frozen=True)
class DropSource:
    """One kill site's contribution to the insignia table."""

    name: str
    stacks: tuple[int, ...]

    def stack_for(self, difficulty: int) -> int:
        index = max(0, min(int(difficulty), len(self.stacks) - 1))
        return max(0, int(self.stacks[index]))


def insignia_source(map_id: object) -> DropSource | None:
    """The drop source a map belongs to, or ``None`` outside the event."""

    key = _map_key(map_id)
    if not key:
        return None
    if key in CIRCUS_MAPS:
        return DropSource(CIRCUS, STACKS_BY_SOURCE[CIRCUS])
    if key in SECRET_LAIR_MAPS:
        return DropSource(SECRET_LAIR, STACKS_BY_SOURCE[SECRET_LAIR])
    if any(key.startswith(prefix) for prefix in BOSS_ROOM_PREFIXES):
        return DropSource(BOSS_ROOM, STACKS_BY_SOURCE[BOSS_ROOM])
    return None


def insignia_stacks(map_id: object, difficulty: int) -> int:
    """Insignia one boss kill on ``map_id`` hands out at ``difficulty``."""

    source = insignia_source(map_id)
    if source is None:
        return 0
    return source.stack_for(difficulty)


def is_boss_rank(rank_kind: object) -> bool:
    """Whether a monster rank counts as a boss for the insignia drop.

    ``_rank_class`` only knows the exact ``boss``/``worldboss`` ranks, while
    the event bosses ship as ``worldboss_event`` and
    ``worldboss_event_specialLoot``; adds in the same rooms are
    ``guardian_event`` and must never pay out a 160-insignia stack.
    """

    rank = str(rank_kind or "").strip().casefold()
    return bool(rank) and rank.startswith(_BOSS_RANK_PREFIXES)


def m2_boss_rewards(
    map_ids: tuple[object, ...], rank: object, difficulty: int, rng,
) -> tuple[tuple[str, int], ...]:
    """Roll the documented M2 boss keys, crafting core, and Gryphon Feather.

    The XIV table names a random difficulty-scaled core family per boss and a
    random Key of the Fearless from Infernal I onward. Dragan and Gwenfara
    always use Draken Cores; Gorga, Destructor, Balor, Mortis, and Djinn use
    Tellurian Cores; the remaining PW bosses use Materia Cores.
    """

    source = next((
        candidate
        for map_id in map_ids
        if (candidate := insignia_source(map_id)) is not None
    ), None)
    if source is None or source.name != BOSS_ROOM or not is_boss_rank(rank):
        return ()

    map_keys = tuple(_map_key(value) for value in map_ids if value)
    tier = max(0, min(7, int(difficulty)))
    rewards = [(
        M2_DEFEAT_KEY,
        rng.randint(1, M2_DEFEAT_KEY_MAX_BY_DIFFICULTY[tier]),
    )]

    if any("dragan" in key or "gwenfara" in key for key in map_keys):
        core_pool = ("pw_crafting_core_draken",)
    elif any(
        any(name in key for name in (
            "gorga", "destructor", "balor", "mortis", "djinn",
        ))
        for key in map_keys
    ):
        core_pool = M2_TELLURIAN_CORES
    else:
        core_pool = M2_MATERIA_CORES
    rewards.append((rng.choice(core_pool), tier + 2))
    rewards.append((M2_GRYPHON_FEATHER, 1))

    fearless_chance = M2_FEARLESS_KEY_CHANCE_BY_DIFFICULTY[tier]
    if fearless_chance and rng.random() < fearless_chance:
        rewards.append((M2_FEARLESS_KEY, 1))
    return tuple(rewards)


__all__ = [
    "BOSS_ROOM",
    "BOSS_ROOM_PREFIXES",
    "CIRCUS",
    "CIRCUS_MAPS",
    "DropSource",
    "PROGRESS_ITEM_PREFIX",
    "PROGRESS_MAPS",
    "SECRET_LAIR",
    "SECRET_LAIR_MAPS",
    "STACKS_BY_SOURCE",
    "insignia_source",
    "insignia_stacks",
    "is_boss_rank",
    "m2_boss_rewards",
]
