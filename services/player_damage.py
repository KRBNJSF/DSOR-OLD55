"""Shared player damage calculations used by combat and location effects."""

from dso_server.gameplay.player_combat_stats import calculate_player_combat_stats
from dso_server.protocol.character_selection import CLASS_NAMES


def player_damage_range(database_path, session, modifier_sources):
    """Return the equipped player's current minimum and maximum damage."""

    with session.flow_lock:
        character = session.gameplay_character
        inventory = session.gameplay_inventory
    stats = calculate_player_combat_stats(
        database_path,
        cache_owner=session,
        class_name=CLASS_NAMES.get(int(character.class_id), "mage"),
        level=max(1, int(character.level)),
        inventory=inventory,
        modifier_sources=tuple(modifier_sources),
    )
    return stats.minimum_damage, stats.maximum_damage
