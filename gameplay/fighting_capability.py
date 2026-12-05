"""R225 character-sheet Fighting Capability score.

The client owns the display slot. The server sends its score through
FightingCapabilityUpdateCommand, using the release's _Template_FightingCapability
weights and the authoritative combat snapshot used for damage and defense.
"""

from __future__ import annotations

from functools import lru_cache
from pathlib import Path
import sqlite3

from dso_server.gameplay.player_combat_stats import (
    PlayerCombatStats,
    calculate_player_combat_stats,
)


@lru_cache(maxsize=4)
def _capability_weights(database_path: str, mtime_ns: int, size: int):
    try:
        with sqlite3.connect(
            f"file:{Path(database_path).as_posix()}?mode=ro", uri=True
        ) as database:
            rows = database.execute(
                "SELECT Id, InitialValue, InitialValuePVP, Unit, UnitPVP, "
                "Score, ScorePVP, RelativeUnit, RelativeScore "
                "FROM _Template_FightingCapability"
            ).fetchall()
    except sqlite3.Error:
        return ()
    return tuple(
        (
            str(row[0]),
            float(row[1] or 0.0),
            float(row[2] or 0.0),
            float(row[3] or 0.0),
            float(row[4] or 0.0),
            float(row[5] or 0.0),
            float(row[6] or 0.0),
            float(row[7] or 0.0),
            float(row[8] or 0.0),
        )
        for row in rows
    )


def _values(stats: PlayerCombatStats, *, pvp: bool = False) -> dict[str, float]:
    resistances = {
        str(name).casefold(): float(value)
        for name, value in stats.resistance_ratings
    }
    # In native dro_client64 ComputeScoreForPlayer (0x14093fcb4), damage is
    # multiplied by attack speed to reflect damage per second (DPS).
    attack_speed = max(0.1, float(stats.attack_speed))
    minimum_damage, maximum_damage = (
        stats.pvp_damage_range if pvp else
        (stats.minimum_damage, stats.maximum_damage)
    )
    return {
        "Armor": float(stats.armor_rating),
        "BlockDamageReduction": float(stats.block_damage_reduction),
        "BlockRating": float(stats.block_rating),
        "CriticalDamage": float(stats.critical_damage_multiplier),
        "CriticalRating": float(stats.critical_rating),
        "DarkMagicResistance": resistances.get("darkmagic", 0.0),
        "FireResistance": resistances.get("fire", 0.0),
        "IceResistance": resistances.get("ice", 0.0),
        "LightningResistance": resistances.get("lightning", 0.0),
        "MaxDamage": float(maximum_damage) * attack_speed,
        "MaxHealthPoints": float(stats.maximum_health),
        "MinDamage": float(minimum_damage) * attack_speed,
        "MovementSpeed": float(stats.movement_speed),
        "PoisonResistance": resistances.get("poison", 0.0),
        "SkillExecutionSpeed": float(stats.attack_speed),
    }


def calculate_fighting_capability(
    database_path: str | Path,
    *,
    class_name: str,
    level: int,
    inventory,
    modifier_sources: tuple[object, ...] = (),
    stats: PlayerCombatStats | None = None,
    pvp: bool = False,
) -> int:
    """Return the R225 character-sheet score as an unsigned 32-bit integer."""

    path = Path(database_path)
    try:
        stat = path.stat()
        weights = _capability_weights(str(path.resolve()), stat.st_mtime_ns, stat.st_size)
    except OSError:
        weights = ()
    if not weights:
        return 0

    if stats is None:
        stats = calculate_player_combat_stats(
            path,
            class_name=class_name,
            level=level,
            inventory=inventory,
            modifier_sources=modifier_sources,
        )

    current_values = _values(stats, pvp=pvp)
    relative_values = dict(stats.fighting_capability_relative_values)

    total = 0.0
    for (
        name, initial, initial_pvp, unit, unit_pvp, score, score_pvp,
        relative_unit, relative_score,
    ) in weights:
        # In R225 dro_client64 ComputeScoreForPlayer (0x14093f964), only actor
        # attributes are evaluated. Rows prefixed with "Item" are item-only
        # attributes used by ComputeScoreForItem (0x14093e7c4) and return
        # InvalidActorAttribute (0) in player scoring, so they are skipped.
        if name.startswith("Item"):
            continue

        if pvp:
            initial, unit, score = initial_pvp, unit_pvp, score_pvp

        value = current_values.get(name, 0.0)
        baseline = initial
        if unit > 0.0:
            total += max(0.0, ((value - baseline) / unit) * score)
        if relative_unit > 0.0 and relative_score:
            total += max(0.0, (
                relative_values.get(name, 0.0) / relative_unit
            ) * relative_score)

    return max(0, min(0xFFFFFFFF, int(round(total))))


__all__ = ["calculate_fighting_capability"]
