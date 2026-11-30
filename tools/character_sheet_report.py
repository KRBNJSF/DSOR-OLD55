"""Print one saved character's character sheet exactly as the server derives it.

The client draws the character sheet from its own attribute engine, so a
disagreement shows up as an orb tooltip whose current value is above its
maximum. This tool reproduces the server's half of that comparison for a
saved character without logging in, using the same map-entry pipeline the
server runs:

    _resolve_initialization_persistent_effects -> calculate_player_combat_stats

Run it from the server directory:

    py -3.13-64 tools/character_sheet_report.py --character "m i r t h"
    py -3.13-64 tools/character_sheet_report.py --character-id 200000014 --verbose

Every pool input is printed with ``--verbose`` so a maximum that disagrees
with the client can be attributed to the class base, the equipment, an
absolute buff, or the relative bonus total.
"""
from __future__ import annotations

import argparse
import json
import math
from pathlib import Path
import runpy
import sqlite3
import sys
import types

if __package__ in {None, ""}:
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

runpy.run_path(str(Path(__file__).resolve().parents[1] / "run.py"))[
    "load_package"
]()

from dso_server.paths import (  # noqa: E402
    DEFAULT_PLAYER_DATABASE_PATH,
    DEFAULT_STATIC_DB_PATH,
)
from dso_server.persistence.account_state import _state_from_document  # noqa: E402
from dso_server.protocol.character_selection import CLASS_NAMES  # noqa: E402
from dso_server.protocol.item_set_protocol import ItemSetDatabase  # noqa: E402
from dso_server.protocol.socket_effect_protocol import SocketEffectDatabase  # noqa: E402
from dso_server.protocol.talent_protocol import TalentDatabase  # noqa: E402
from dso_server.runtime.context import LOCAL_PLAYER_ACTOR_ID  # noqa: E402
from dso_server.services.base import CharacterService  # noqa: E402
from dso_server.services.events import EventService  # noqa: E402
from dso_server.services.player_init_state import (  # noqa: E402
    PlayerInitializationState,
    PlayerInitializationStateService,
)
from dso_server.services.social import SocialService  # noqa: E402
from dso_server.services.talents import TalentService  # noqa: E402
from dso_server.gameplay.player_combat_stats import (  # noqa: E402
    calculate_player_combat_stats,
    prime_player_combat_database,
)


class _CharacterComposition(EventService, TalentService, SocialService):
    """The mixins the initialization pipeline resolves through the facade."""


def _load_character(character_id: int | None, name: str | None):
    connection = sqlite3.connect(DEFAULT_PLAYER_DATABASE_PATH)
    connection.row_factory = sqlite3.Row
    if character_id is not None:
        profile = connection.execute(
            "SELECT * FROM character_profiles WHERE character_id=?",
            (int(character_id),),
        ).fetchone()
    else:
        profile = connection.execute(
            "SELECT * FROM character_profiles WHERE name=? COLLATE NOCASE",
            (str(name),),
        ).fetchone()
    if profile is None:
        raise SystemExit(
            f"no saved character matched {character_id or name!r}"
        )
    row = connection.execute(
        "SELECT state_json FROM character_states WHERE character_id=?",
        (int(profile["character_id"]),),
    ).fetchone()
    if row is None:
        raise SystemExit(f"character {profile['name']!r} has no saved state")
    document = json.loads(row["state_json"])
    document.setdefault("map_id", profile["map_id"])
    return profile, document


def _initialization_state(profile, document):
    persisted = _state_from_document(document)
    character = types.SimpleNamespace(
        character_id=int(profile["character_id"]),
        name=profile["name"],
        class_id=int(profile["class_id"]),
        level=int(profile["level"]),
        map_access_id=getattr(persisted, "map_access_id", ""),
        scaling_difficulty=getattr(persisted, "scaling_difficulty", 0),
    )
    service = types.SimpleNamespace(
        static_database_path=DEFAULT_STATIC_DB_PATH,
        talent_database=TalentDatabase(DEFAULT_STATIC_DB_PATH),
        item_set_database=ItemSetDatabase(DEFAULT_STATIC_DB_PATH),
        socket_effect_database=SocketEffectDatabase(DEFAULT_STATIC_DB_PATH),
        social_store=None,
        account_store=None,
        event_notification_memory=None,
    )
    service._event_catalog = types.MethodType(
        EventService._event_catalog, service
    )
    service._talent_effect_key = TalentService._talent_effect_key
    state = PlayerInitializationState(
        character=character,
        template_row_index=0,
        gameplay_map=profile["map_id"],
        persisted_state=persisted,
        map_access=None,
        spawn_position=(0, 0, 0),
        coordinate_frame=None,
        map_exits=(),
        unlocked_travel_maps=(),
        travel_map_unlocks=(),
        player_xp_state={},
        talent_category_points=(0, 0, 0, 0),
        local_actor_id=LOCAL_PLAYER_ACTOR_ID,
        inventory=persisted.inventory,
        talent_categories=persisted.talent_categories,
    )
    session = types.SimpleNamespace(
        gameplay_next_status_effect_instance_id=1000,
        gameplay_mount_ride=None,
        gameplay_map=profile["map_id"],
    )
    return service, session, state


def _pool_sources(state):
    return (
        tuple(state.persistent_status_effects.values())
        + tuple(state.item_set_effects.values())
        + tuple(state.socket_effects.values())
        + tuple(getattr(state.item_set_evaluation, "modifiers", ()) or ())
    )


def report(character_id: int | None, name: str | None, verbose: bool) -> None:
    CharacterService.bind(_CharacterComposition)
    profile, document = _load_character(character_id, name)
    service, session, state = _initialization_state(profile, document)
    PlayerInitializationStateService._resolve_initialization_persistent_effects(
        service, session, state
    )
    class_name = CLASS_NAMES[int(profile["class_id"])]
    level = max(1, int(profile["level"]))
    stats = calculate_player_combat_stats(
        DEFAULT_STATIC_DB_PATH,
        class_name=class_name,
        level=level,
        inventory=state.inventory,
        modifier_sources=_pool_sources(state),
    )
    incoming = dict(stats.incoming_damage_multipliers)
    resistances = dict(stats.resistance_ratings)

    print(
        f"{profile['name']}  Level {level} {class_name.title()}  "
        f"map={profile['map_id']}"
    )
    print(f"  Health Points:      {stats.maximum_health:>10}")
    print(f"  Mana Points:        {stats.maximum_resource:>10}")
    print(f"  Base Damage:        {math.floor(stats.minimum_damage):>10} - "
          f"{math.floor(stats.maximum_damage)}")
    print(f"  Attack Speed:       {stats.attack_speed:>10.3f}")
    print(f"  Armor:              {math.floor(stats.armor_rating):>10} "
          f"({(1 - incoming['physical']) * 100:.2f}%)")
    print(f"  Block Rate:         {stats.block_chance * 100:>9.2f}%")
    print(f"  Critical Hit Rate:  {math.floor(stats.critical_rating):>10} "
          f"({stats.critical_hit_chance * 100:.2f}%)")
    print(f"  Critical Damage:    x{stats.critical_damage_multiplier:>9.2f}")
    for element in ("fire", "poison", "ice", "lightning", "physical"):
        if element in resistances:
            print(
                f"  {element.title():<19} {math.floor(resistances[element]):>10} "
                f"({(1 - incoming[element]) * 100:.2f}%)"
            )
    print(
        f"  Regeneration:       {stats.health_regeneration_fraction * 100:.2f}% "
        f"+ {stats.health_regeneration_absolute:.0f} every "
        f"{stats.health_regeneration_interval:.2f}s"
    )

    if not verbose:
        return
    database = prime_player_combat_database(DEFAULT_STATIC_DB_PATH)
    print("\npool inputs:")
    print(f"  class base health   {database.base_health(class_name, level):>10.3f}")
    print(
        f"  vitality factor     "
        f"{database.progression_factor(level, 'BasePowerFactorRelative'):>10.6f}"
    )
    print(f"  modifier sources    {len(_pool_sources(state)):>10}")
    print(
        f"    persistent        {len(state.persistent_status_effects):>10}\n"
        f"    item sets         {len(state.item_set_effects):>10}\n"
        f"    sockets           {len(state.socket_effects):>10}\n"
        f"    set modifiers     "
        f"{len(getattr(state.item_set_evaluation, 'modifiers', ()) or ()):>10}"
    )
    if state.item_set_evaluation is not None:
        print("\nactive item sets:")
        for tier in getattr(state.item_set_evaluation, "active_tiers", ()):
            print(
                f"  {tier.set_id} "
                f"({tier.equipped_parts}/{tier.total_parts} parts, "
                f"needs {tier.required_parts})"
            )
            for modifier in tier.modifiers:
                print(f"    {modifier.raw}")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--character-id", type=int)
    parser.add_argument("--character", type=str)
    parser.add_argument(
        "--verbose", action="store_true",
        help="print every pool input and the active item-set tiers",
    )
    args = parser.parse_args()
    if args.character_id is None and not args.character:
        parser.error("pass --character-id or --character")
    report(args.character_id, args.character, args.verbose)


if __name__ == "__main__":
    main()
