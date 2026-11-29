"""Party-size tuning for authored boss encounters.

Solo values remain the static database's authored values. A boss gains 65% of
its solo health and 8% of its solo attack damage for each additional active
player in the instance, up to the five-player party limit. Armor and elemental
resistance are not party-scaled: those stay tied to level, map difficulty, and
the boss's active phase so armor/resistance breaks remain meaningful.
"""

from __future__ import annotations

from dataclasses import dataclass


MAX_BOSS_PARTY_SIZE = 5
HEALTH_PER_ADDITIONAL_PLAYER = 0.65
DAMAGE_PER_ADDITIONAL_PLAYER = 0.08


@dataclass(frozen=True)
class BossPartyScale:
    player_count: int
    health: float
    damage: float


def normalize_boss_player_count(player_count: int) -> int:
    """Clamp the instance's active-player count to the supported party size."""

    return max(1, min(MAX_BOSS_PARTY_SIZE, int(player_count or 1)))


def boss_party_scale(player_count: int) -> BossPartyScale:
    """Return the boss health and outgoing-damage factors for a party size."""

    count = normalize_boss_player_count(player_count)
    extra_players = count - 1
    return BossPartyScale(
        player_count=count,
        health=1.0 + HEALTH_PER_ADDITIONAL_PLAYER * extra_players,
        damage=1.0 + DAMAGE_PER_ADDITIONAL_PLAYER * extra_players,
    )


__all__ = [
    "DAMAGE_PER_ADDITIONAL_PLAYER",
    "HEALTH_PER_ADDITIONAL_PLAYER",
    "MAX_BOSS_PARTY_SIZE",
    "BossPartyScale",
    "boss_party_scale",
    "normalize_boss_player_count",
]
