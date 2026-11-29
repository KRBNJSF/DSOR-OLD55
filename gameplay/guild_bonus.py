"""Guild activity bonus status effect shown in the player's BuffBar."""

from __future__ import annotations

from dso_server.gameplay.status_runtime_catalog import load_status_runtime_catalog
from dso_server.protocol.gameplay_protocol import StatusEffectEntry
from dso_server.runtime.player_level import PLAYER_LEVEL_CAP


GUILD_ACTIVITY_EFFECT_RESOURCE = "guild_activity_incentive"
MAX_GUILD_ACTIVITY_MEMBERS = 50
BONUS_PER_ACTIVE_MEMBER = 0.001


def guild_activity_status_effect_id(database_path) -> int | None:
    """Return the native effect id whose IconBrush is ``ifga_guild_bonus``."""

    return load_status_runtime_catalog(database_path).effect_ids.get(
        GUILD_ACTIVITY_EFFECT_RESOURCE
    )


def guild_activity_status_effect(
    database_path,
    active_member_count: int,
    *,
    instance_id: int,
    actor_id: int,
    causer_level: int,
) -> StatusEffectEntry | None:
    """Build the native XP/honor/currency buff and its guild icon.

    The authored effect reads three details: XPGain, Guild-scoped HonorGain,
    and VirtualCurrencyDropAmount. DSO grants 0.1% per active member up to
    the 50-member cap.
    """

    count = min(
        MAX_GUILD_ACTIVITY_MEMBERS,
        max(0, int(active_member_count)),
    )
    effect_id = guild_activity_status_effect_id(database_path)
    if count <= 0 or effect_id is None:
        return None
    bonus = count * BONUS_PER_ACTIVE_MEMBER
    return StatusEffectEntry(
        effect_id=int(effect_id),
        field_04=int(instance_id),
        field_0c=0,
        field_14=0,
        field_08=0,
        field_18=0,
        field_10=0,
        field_1c=min(PLAYER_LEVEL_CAP, max(1, int(causer_level))),
        field_20=int(actor_id),
        field_25=False,
        field_26=False,
        field_39=True,
        has_details=True,
        values=(bonus, bonus, bonus),
    )


__all__ = [
    "BONUS_PER_ACTIVE_MEMBER",
    "GUILD_ACTIVITY_EFFECT_RESOURCE",
    "MAX_GUILD_ACTIVITY_MEMBERS",
    "guild_activity_status_effect",
    "guild_activity_status_effect_id",
]
