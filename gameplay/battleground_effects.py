"""Equipment and talent effects disabled while a battleground match is active."""

from __future__ import annotations


def in_battleground(session) -> bool:
    """Whether the session is standing in its active match map."""

    match = getattr(session, "gameplay_match", None)
    map_id = str(getattr(session, "gameplay_map", "") or "").casefold()
    match_map = str(getattr(match, "map_id", "") or "").casefold()
    return bool(match is not None and map_id and map_id == match_map)


def suppressed_talent_effect_instances(session) -> frozenset[int]:
    """Wisdom and Group talent status instances are inactive in arena PvP."""

    return frozenset(
        int(instance_id)
        for key, instance_ids in getattr(
            session, "gameplay_talent_effect_instance_ids", {},
        ).items()
        if str(key).partition(":")[0] in {"1", "2"}
        for instance_id in instance_ids
    )


def item_set_program_instances(session) -> frozenset[int]:
    """Currently running status instances produced by item-set programs."""

    return frozenset(
        int(instance_id)
        for instance_id in getattr(session, "gameplay_item_set_programs", {})
    )


def group_talent_status_effect_ids(session) -> frozenset[int]:
    """Effect ids that implement party and Group-tree bonuses."""

    combat = getattr(session, "gameplay_combat_state", None)
    path = getattr(
        getattr(combat, "encounter", None), "static_database_path", None,
    )
    if not path:
        return frozenset()
    from dso_server.gameplay.group_talents import group_talent_effect_ids

    return group_talent_effect_ids(str(path))


def socket_status_effect_ids(session) -> frozenset[int]:
    """Status ids owned by socket procs, auras, or their receiver effects."""

    evaluation = getattr(session, "gameplay_socket_effect_evaluation", None)
    if evaluation is None:
        return frozenset()
    rules = list(getattr(evaluation, "cast_rules", ()))
    rules.extend(
        rule
        for _event, event_rules in getattr(evaluation, "event_rules", ())
        for rule in event_rules
    )
    effect_ids = set()
    for rule in rules:
        definitions = (
            getattr(rule, "definition", None),
            *tuple(getattr(rule, "receiver_definitions", ())),
            *tuple(getattr(rule, "nested_user_definitions", ())),
            *tuple(
                definition
                for aura in getattr(rule, "event_auras", ())
                for definition in (
                    getattr(aura, "definition", None),
                    *tuple(getattr(aura, "receiver_definitions", ())),
                )
            ),
        )
        effect_ids.update(
            int(definition.effect_id)
            for definition in definitions
            if definition is not None
            and getattr(definition, "effect_id", None) is not None
        )
    for aura in getattr(evaluation, "periodic_auras", ()):
        definitions = (
            getattr(aura, "aura_definition", None),
            *tuple(getattr(aura, "receiver_definitions", ())),
            *tuple(getattr(aura, "causer_definitions", ())),
        )
        effect_ids.update(
            int(definition.effect_id)
            for definition in definitions
            if definition is not None
            and getattr(definition, "effect_id", None) is not None
        )
    effect_ids.update(
        int(effect.effect_id)
        for effect in getattr(evaluation, "immediate_effects", ())
        if getattr(effect, "effect_id", None) is not None
    )
    return frozenset(effect_ids)


def battleground_base_stats_inventory(inventory):
    """Clone an inventory for arena init with every socket/rune removed.

    Only the client-facing snapshot is changed. The session inventory keeps
    its real sockets so they are restored automatically when the player
    leaves the battleground.
    """

    if inventory is None:
        return None
    from dso_server.protocol.inventory_codec import clone_inventory_info

    snapshot = clone_inventory_info(inventory)
    for item in snapshot.items:
        item.socketed_templates = []
        item.socketed_runes = []
    return snapshot


__all__ = [
    "group_talent_status_effect_ids",
    "battleground_base_stats_inventory",
    "in_battleground",
    "item_set_program_instances",
    "socket_status_effect_ids",
    "suppressed_talent_effect_instances",
]
