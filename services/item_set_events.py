"""Execute item-set events raised by committed gameplay transitions."""

from dataclasses import replace
from functools import lru_cache
from pathlib import Path
from types import SimpleNamespace

from dso_server.runtime import resident_content
from dso_server.gameplay.item_set_procs import collect_trigger_rules
from dso_server.gameplay.local_combat_state import LocalCombatState
from dso_server.gameplay.status_modifier_runtime import (
    load_status_modifier_catalog, parse_modifier_program, resolve_modifier_value,
)
from dso_server.persistence import readonly_db
from dso_server.protocol.item_set_protocol import ItemSetModifier
from dso_server.services.base import CharacterService


# Hit/kill already run in impact resolution. Bridging only the new events
# avoids rolling those procs twice when the same impact also fires jewels.
BRIDGED_EVENTS = frozenset({
    "pickuphealthglobe", "pickupingredientitem", "hitblocked",
    "lowhealth", "costskillresource", "hitcritical", "hitlowhealth",
    "killmarked", "hitstunned", "disabled", "nohealth",
})

@lru_cache(maxsize=256)
def _equipment_actor_rules(path, _mtime, _size, templates):
    database = readonly_db.connect(path)
    result = []
    for template in templates:
        row = database.execute(
            "SELECT UniqueModifier, BaseModifier FROM _Template_Item WHERE Id=?",
            (template,),
        ).fetchone()
        for raw in row or ():
            for instruction in parse_modifier_program(raw):
                if instruction.kind.casefold() == "actorstatuseffect":
                    result.append(ItemSetModifier(
                        kind="ActorStatusEffect", arguments=instruction.arguments,
                        label=instruction.label, raw=instruction.raw,
                    ))
    return tuple(result)


def active_item_set_evaluation(session, evaluation, database_path):
    """Apply live modAE gates/parameters without mutating equipped rules.

    Conditional parents and minion feedback enable otherwise zero-chance
    rules only while their authoring status is alive. Equipped items also own
    ActorStatusEffect rules directly; those must be available to event
    dispatch even when no item-set tier is active.
    """
    if evaluation is None:
        return evaluation
    catalog = load_status_modifier_catalog(database_path)
    upgrades = []
    for entry in CharacterService._active_skill_modifier_sources(session):
        effect = catalog.definitions.get(int(getattr(entry, "effect_id", -1)))
        if effect is None:
            continue
        for instruction in effect.start_modifiers:
            arguments = instruction.arguments
            if (instruction.kind.casefold() != "actorstatuseffect"
                    or len(arguments) < 2
                    or not arguments[0].casefold().startswith("mod")):
                continue
            rewritten = list(arguments[:2])
            for argument in arguments[2:]:
                key, separator, value = argument.partition(":")
                if separator and value.startswith("$"):
                    number = resolve_modifier_value(
                        value, values=getattr(entry, "values", ()),
                        actor_variables=catalog.actor_variables,
                    )
                    if number is not None:
                        value = str(number)
                rewritten.append(f"{key}:{value}" if separator else argument)
            upgrades.append(ItemSetModifier(
                kind="ActorStatusEffect", arguments=tuple(rewritten),
                label=instruction.label, raw=instruction.raw,
            ))
    modified_resources = {
        rule.actor_effect_id.casefold()
        for rule in (*evaluation.actor_effect_rules, *upgrades)
        if rule.actor_operation.casefold().startswith("mod")
    }
    templates = tuple(sorted(getattr(evaluation, "equipped_template_ids", ())))
    equipment_rules = ()
    if templates:
        path = resident_content.resolved(database_path)
        stat = resident_content.stat(path)
        # Item event procs such as the Zeal belt/ring are authored on the
        # equipped template itself. Include those add rules alongside set
        # rules; collect_trigger_rules still applies their authored trigger
        # and chance. A set's active modAE can then upgrade matching C:0 item
        # rules through the same rule collection path.
        equipment_rules = tuple(
            rule for rule in _equipment_actor_rules(
                str(path), stat.st_mtime_ns, stat.st_size, templates,
            ) if (
                rule.actor_operation.casefold().startswith("add")
                and (
                    rule.actor_effect_id.casefold() in modified_resources
                    or rule.trigger == "kill"
                )
            )
        )
    if not upgrades and not equipment_rules:
        return evaluation
    return SimpleNamespace(actor_effect_rules=(
        *evaluation.actor_effect_rules, *equipment_rules, *upgrades,
    ))


def active_wisdom_talent_evaluation(session, database_path):
    """Expose Wisdom talent event rules to the shared combat dispatcher.

    Talent status effects are installed as persistent player effects, but
    their authored ``ActorStatusEffect`` event registrations are not part of
    the equipment set evaluation. Build the small rule view from the active
    Wisdom talent effect instances so their combat triggers can use the same
    resolver as equipped effects.
    """
    lock = getattr(session, "flow_lock", None)
    if lock is None:
        effect_ids = dict(getattr(
            session, "gameplay_talent_effect_instance_ids", {},
        ))
        persistent = dict(getattr(
            session, "gameplay_persistent_status_effects", {},
        ))
    else:
        with lock:
            effect_ids = dict(getattr(
                session, "gameplay_talent_effect_instance_ids", {},
            ))
            persistent = dict(getattr(
                session, "gameplay_persistent_status_effects", {},
            ))
    talent_instances = tuple(
        (str(key), int(instance_id))
        for key, instance_ids in tuple(effect_ids.items())
        if str(key).partition(":")[0] == "1"
        for instance_id in instance_ids
    )
    if not talent_instances:
        return None

    catalog = load_status_modifier_catalog(database_path)
    modifiers = []
    for talent_key, instance_id in talent_instances:
        entry = persistent.get(instance_id)
        if entry is None:
            continue
        definition = catalog.definitions.get(int(entry.effect_id))
        if definition is None:
            continue
        for instruction in definition.start_modifiers:
            if instruction.kind.casefold() != "actorstatuseffect":
                continue
            modifiers.append(ItemSetModifier(
                kind="ActorStatusEffect",
                arguments=tuple(instruction.arguments),
                label=instruction.label,
                raw=instruction.raw,
                # Wisdom event effects can be short-lived carrier statuses
                # whose StartModifiers register further ActorStatusEffect
                # children (Second Chance's 300 s cooldown is one). Route
                # them through the same accepted-program lifecycle used by
                # item-set event roots so those children are actually applied.
                source_set_id=f"wisdom:{talent_key}",
            ))
    if not modifiers:
        return None
    return SimpleNamespace(actor_effect_rules=tuple(modifiers))


def dispatch_item_set_event(session, event, *, server_tick, event_seed=0):
    """Apply one accepted event; callers must not hold session/combat locks."""
    definitions = CharacterService._item_set_trigger_effects(session, event)
    if not definitions:
        return ()
    users = tuple(value for value in definitions
                  if getattr(value, "item_set_target", "user") == "user")
    immediate = tuple(value for value in users if not value.delay_ticks)
    for definition in users:
        if definition.delay_ticks:
            with session.flow_lock:
                key = ("item-set-event-delay", object())
                timer = session.gameplay_deadline_timer(
                    definition.delay_ticks / 25.0, _apply_delayed_item_set_event,
                    args=(session, session.gameplay_chase_generation, key,
                          definition, int(server_tick)),
                )
                session.gameplay_projectile_timers[key] = timer
            timer.start()
    if immediate:
        CharacterService._send_player_skill_status_effects(
            session, immediate, server_tick=int(server_tick),
            label=f"item-set-{str(event).casefold()}",
        )
    locations = tuple(value for value in definitions
                      if getattr(value, "item_set_target", "user") == "location")
    if not locations:
        return definitions
    combat = session.gameplay_combat_state
    character = session.gameplay_character
    if combat is None or character is None:
        return definitions
    database_path = combat.encounter.static_database_path
    database = readonly_db.connect(database_path)
    move = session.gameplay_last_move
    position = (
        combat.encounter.coordinate_frame.wire_to_world(move.relative_position)
        if move is not None else tuple(session.gameplay_spawn_position)
    )
    actor_id = (session.gameplay_remote_actor_id
                or CharacterService._remote_actor_id(character.character_id))
    from dso_server.services.player_damage import player_damage_range
    damage = player_damage_range(
        database_path, session,
        CharacterService._active_skill_modifier_sources(session),
    )
    for ordinal, definition in enumerate(locations):
        encoded = ",".join((definition.resource_id, "C:1.0",
                            f"D:{definition.duration_ticks / 25.0}",
                            *(f"${index}:{value}" for index, value
                              in enumerate(definition.values))))
        receivers = LocalCombatState._load_location_aura_effects(database, encoded)
        CharacterService._schedule_player_location_visuals(
            session, combat, (definition,), position=position,
            yaw=float(getattr(move, "yaw", 0.0)),
            server_tick=int(server_tick) & 0xFFFFFFFF,
            owner_actor_id=int(actor_id),
            cast_id=((int(event_seed) << 8) ^ ordinal ^ definition.effect_id)
                    & 0xFFFFFFFF,
            delay_seconds=definition.delay_ticks / 25.0,
            receiver_status_effects=receivers,
            player_damage_range=damage,
        )
    return definitions


def _apply_delayed_item_set_event(session, generation, key, definition, server_tick):
    with session.flow_lock:
        timer = session.gameplay_projectile_timers.pop(key, None)
        if (timer is None or not session.connected
                or generation != session.gameplay_chase_generation):
            return
        # Equipment can change during DE. A removed set cannot start a new
        # delayed program, while a live modAE gate need not roll a second time.
        if not any(rule.resource_id == definition.resource_id for rule
                   in collect_trigger_rules(session.gameplay_item_set_evaluation)):
            return
    CharacterService._send_player_skill_status_effects(
        session, (replace(definition, delay_ticks=0),),
        server_tick=(int(server_tick) + definition.delay_ticks) & 0xFFFFFFFF,
        label="item-set-delayed-event",
    )


def stop_item_set_condition(session, condition, *, server_tick):
    """Stop parents with the matching authored OFF condition, without a roll."""
    evaluation = getattr(session, "gameplay_item_set_evaluation", None)
    combat = session.gameplay_combat_state
    if evaluation is None or combat is None:
        return
    resources = {
        rule.resource_id for rule in collect_trigger_rules(evaluation)
        if rule.off_trigger == str(condition).casefold()
    }
    if not resources:
        return
    database = readonly_db.connect(combat.encounter.static_database_path)
    ids = {
        definition.effect_id for resource in resources
        for definition in LocalCombatState._load_victim_status_effects(database, resource)
    }
    CharacterService._end_player_runtime_effects(
        session, lambda entry: int(entry.effect_id) in ids,
        label=f"item-set-{str(condition).casefold()}-stop",
    )
