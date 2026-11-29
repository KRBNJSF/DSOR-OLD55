"""Server-authored crafting-core and Materi Fragment rewards for PW content."""

from __future__ import annotations

import random


CORE_AMOUNT_BY_DIFFICULTY = {
    difficulty: difficulty + 2 for difficulty in range(11)
}

WORLD_BOSS_CORE_TEMPLATES = (
    "crafting_core_normal",       # Tellurian Core
    "pw_crafting_core_augment",   # Augment Core
    "pw_crafting_core_pristine",  # Pristine Core
    "pw_crafting_core_soul",      # Soul Core
)

# (quantity range, chance-percent range). Difficulty 0 (Normal) is omitted:
# the supplied PW fragment table starts at Painful.
_PW_FRAGMENT_DROPS = {
    1: {"normal": ((1, 3), (15, 25)), "elite": ((5, 10), (50, 75)), "boss": (15, 25)},
    2: {"normal": ((2, 5), (15, 25)), "elite": ((8, 15), (50, 75)), "boss": (25, 40)},
    3: {"normal": ((4, 8), (15, 25)), "elite": ((15, 25), (50, 75)), "boss": (40, 65)},
    4: {"normal": ((6, 12), (15, 25)), "elite": ((20, 35), (50, 75)), "boss": (60, 90)},
    5: {"normal": ((8, 16), (15, 25)), "elite": ((30, 50), (50, 75)), "boss": (85, 120)},
    6: {"normal": ((12, 22), (15, 25)), "elite": ((40, 65), (50, 75)), "boss": (110, 160)},
    7: {"normal": ((16, 29), (15, 25)), "elite": ((55, 90), (50, 75)), "boss": (140, 200)},
    8: {"normal": ((20, 37), (15, 25)), "elite": ((70, 115), (50, 75)), "boss": (175, 250)},
    9: {"normal": ((24, 45), (15, 25)), "elite": ((90, 145), (50, 75)), "boss": (215, 300)},
    10: {"normal": ((28, 55), (15, 25)), "elite": ((115, 180), (50, 75)), "boss": (260, 360)},
}

# The PW boss reward chest has no separate quantity table. Its fragment reward
# follows the boss schedule, with a lower Normal baseline than Painful.
_PW_CHEST_FRAGMENT_DROPS = {
    0: (8, 15),
    **{difficulty: values["boss"] for difficulty, values in _PW_FRAGMENT_DROPS.items()},
}

_ELITE_RANKS = frozenset({"guardian", "champion", "leader", "sentinel"})
_BOSS_RANKS = frozenset({"boss", "worldboss"})


def _normalized_rank(rank: object) -> str:
    return str(rank or "normal").removeprefix("Rank_").casefold()


def is_parallel_world_map(*map_ids: object) -> bool:
    """Recognize authored PW physical maps, access IDs, and legacy PW arenas."""
    for value in map_ids:
        map_id = str(value or "").casefold()
        if (
            map_id.startswith("pw")
            or "parallel_world" in map_id
            or "schattenmeer" in map_id
            or "_pw_" in map_id
            or map_id.endswith("_pw")
        ):
            return True
    return False


def is_event_map(*map_ids: object) -> bool:
    """Event maps use the authored e_* namespace, excluding PW boss maps."""
    event_markers = (
        "event_", "newmoon", "fullmoon", "boss_dragan", "boss_gwenfara",
        "boss_wendigo", "boss_bigpaws", "boss_kranparus",
    )
    has_event_name = any(
        str(value or "").casefold().startswith("e_")
        or any(marker in str(value or "").casefold() for marker in event_markers)
        for value in map_ids
    )
    return has_event_name and not is_parallel_world_map(*map_ids)


def guaranteed_boss_core(
    *, map_ids: tuple[object, ...], rank: object, difficulty: int,
    rng: random.Random,
) -> tuple[str, int] | None:
    """Return the exact guaranteed core for this boss, if this is a core map."""
    rank_kind = _normalized_rank(rank)
    if rank_kind not in _BOSS_RANKS:
        return None
    count = CORE_AMOUNT_BY_DIFFICULTY[max(0, min(10, int(difficulty)))]
    if is_parallel_world_map(*map_ids):
        return "crafting_core_pw", count
    if is_event_map(*map_ids):
        return "pw_crafting_core_draken", count
    if rank_kind == "worldboss":
        return rng.choice(WORLD_BOSS_CORE_TEMPLATES), count
    return None


def roll_parallel_world_fragment(
    *, map_ids: tuple[object, ...], rank: object, difficulty: int,
    rng: random.Random,
) -> tuple[str, int] | None:
    """Roll one PW Materi Fragment drop using rank and difficulty policy."""
    if not is_parallel_world_map(*map_ids):
        return None
    tier = max(0, min(10, int(difficulty)))
    table = _PW_FRAGMENT_DROPS.get(tier)
    if table is None:
        return None
    rank_kind = _normalized_rank(rank)
    if rank_kind in _BOSS_RANKS:
        return "materi_fragment_01", rng.randint(*table["boss"])
    category = "elite" if rank_kind in _ELITE_RANKS else "normal"
    amount_range, chance_range = table[category]
    chance = rng.uniform(*chance_range) / 100.0
    if rng.random() >= chance:
        return None
    return "materi_fragment_01", rng.randint(*amount_range)


def parallel_world_chest_rewards(
    *, difficulty: int, player_level: int, rng: random.Random,
) -> tuple[tuple[str, int], ...]:
    """Guaranteed currency, PW fragment and one difficulty-sized core stack."""
    tier = max(0, min(10, int(difficulty)))
    core_count = CORE_AMOUNT_BY_DIFFICULTY[tier]
    core_template = rng.choice(WORLD_BOSS_CORE_TEMPLATES)
    fragment_count = rng.randint(*_PW_CHEST_FRAGMENT_DROPS[tier])
    coin_count = max(1, round(max(1, int(player_level)) * rng.uniform(2.8, 4.0)))
    return (
        ("money_vc", coin_count),
        ("materi_fragment_01", fragment_count),
        (core_template, core_count),
    )
