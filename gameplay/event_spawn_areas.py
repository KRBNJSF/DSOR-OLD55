"""Materialize newly enabled density areas using map-script monster selectors."""
from __future__ import annotations

import math
import random
import sqlite3
import struct

from dso_server.gameplay.local_map_state import (
    load_local_npc_definitions,
    map_database_path,
)
from dso_server.gameplay.boss_encounter_policy import density_spawn_templates
from dso_server.gameplay.local_monster_state import (
    _load_spawn_areas, _grounded_spawn_area_candidates,
    _grounded_spawn_position, _area_template_pool,
    _load_runtime_definition, _SPAWN_LIST_TEMPLATE_OVERRIDES,
)
from dso_server.gameplay.map_event_state import GatedSpawnRow, map_key


# Stonekeep's mill script uses five overlapping SpawnAreas for the sequence.
# The final wave's champion area is the authored Demonic Miller encounter,
# but its SpawnListId is only ``special_spawn`` (the spawn-list contents are
# not present in static.db4), so the generic fallback would select a normal
# mob. Match the map event flag instead of a baked row number: EventSetRow
# values differ between the server and client map database exports.
_STONEKEEP_MILLER_TEMPLATE = "pw007_01_leader_undead_mage_heroic"
_ORSHA_MACHINE_BABY_TEMPLATES = (
    "pw212_normal_mechgunner_01_q_orsha",
    "pw212_normal_tank_01_q_orsha",
    "pw212_normal_junk_minion_01_q_orsha",
    "pw212_normal_irondwarf_01_q_orsha",
    "pw212_normal_buzzsaw_01_q_orsha",
)

_EVENT_AREA_TEMPLATE_OVERRIDES = {
    # Blakborg City's three proof waves have fixed guardian/invisible
    # SpawnPoints plus one ClearArea density region each. The ClearRegion in
    # quests.xml also lists those fixed actors, so using its entire template
    # list for the density region would duplicate them. Select only the two
    # authored regular mobs for each area; key by the EventSet flag below so
    # this survives the R225 client/server row-id offset.
    ("e_newmoon_blakborg_city_dun", "e_new_02_w_a_start_clear_area_01"): (
        "e_new_02_quest_proof_norsegnome_01",
        "e_new_02_quest_proof_norsegnome_shaman_01",
    ),
    ("e_newmoon_blakborg_city_dun", "e_new_02_w_a_start_clear_area_02"): (
        "e_new_02_quest_proof_norsegnome_02",
        "e_new_02_quest_proof_norsegnome_shaman_02",
    ),
    ("e_newmoon_blakborg_city_dun", "e_new_02_w_a_start_clear_area_03"): (
        "e_new_02_quest_proof_norsegnome_03",
        "e_new_02_quest_proof_norsegnome_shaman_03",
    ),
    # The PW017 seal's main wave is authored as ``group_seal_01_wave_main``.
    # Without the retail spawn-list registry, the generic name matcher picks
    # the invisible ``pw017_seal_01`` controller (it is also a Rank_monster
    # template), leaving it alive after every visible wave mob is killed and
    # blocking the quest's ClearRegion task. Use that task's actual wave mobs.
    ("pw017_dragonslair_01_dun", 3506): (
        "pw017_01_normal_dragon_berserker_02",
        "pw017_01_normal_dragon_brood_warrior_02",
        "pw017_01_normal_dragon_broodling_02",
        "pw017_01_normal_minion_fire_02",
    ),
    ("pw017_dragonslair_01_dun", 3509): (
        "pw017_01_normal_dragon_berserker_02",
        "pw017_01_normal_dragon_brood_warrior_02",
        "pw017_01_normal_dragon_broodling_02",
        "pw017_01_normal_minion_fire_02",
    ),
    # Orsha's event has five broad, map-wide list_orsha_01 areas, but the
    # retail list membership is absent from the client export. The active
    # quest's ClearRegion names these five Machine Babies; the ordinary map
    # pool can otherwise select unrelated actors such as Target Crystals.
    ("pw212_elysium_dun", 4182): _ORSHA_MACHINE_BABY_TEMPLATES,
    # Hide and Seek (3/3): the only spawn source of event set 4088
    # (pw208_hide_and_seek_03_spawn_enemies, started by the quest's server
    # signal while its clear-01 task is not done) is a list_q_hide_and_seek
    # area whose membership is not exported. The quest's ClearRegion names
    # exactly these three templates; the map pool would spawn none of them.
    ("pw208_lost_woods_dun_04", 4088): (
        "pw208_normal_shadow_corpser_01_q_hide_and_seek_03",
        "pw208_normal_shadow_critter_01_q_hide_and_seek_03",
        "pw208_normal_shadow_caster_01_q_hide_and_seek_03",
    ),
}

_ORSHA_MACHINE_BABY_OFFSETS = (
    (-4.0, -2.0),
    (-2.0, 2.0),
    (2.0, -2.0),
    (4.0, 2.0),
    (0.0, 4.0),
)


def _orsha_machine_baby_position(runtime, encounter, area):
    """Use a grounded point around Orsha instead of the map-wide areas."""

    definitions = load_local_npc_definitions(
        encounter.static_database_path, runtime.map_id,
        include_inactive_event_sets=True,
    )
    orsha = next((
        definition
        for definition in definitions
        if str(definition.template_id).casefold()
        == "pw212_quest_elysium_hero_02"
    ), None)
    if orsha is None:
        return ()

    offset_index = (int(area.row_id) - 1) % len(_ORSHA_MACHINE_BABY_OFFSETS)
    dx, dz = _ORSHA_MACHINE_BABY_OFFSETS[offset_index]
    center = tuple(float(value) for value in orsha.position)
    candidate = (center[0] + dx, center[1], center[2] + dz)
    try:
        position = _grounded_spawn_position(
            encounter.navigation,
            encounter.terrain,
            candidate,
            reference_position=center,
            max_horizontal_distance=6.0,
        )
    except (ValueError, RuntimeError):
        return ()
    return (position,)


def _stonekeep_mill_position(encounter):
    """Read the authored mill prop position for the final scripted leader."""

    try:
        with sqlite3.connect(
            map_database_path(
                encounter.static_database_path,
                "pw007_stonekeep_01_dun",
            )
        ) as db:
            row = db.execute(
                "SELECT Transform FROM _Instance_StateObject "
                "WHERE lower(Id)='pw007_mill' LIMIT 1"
            ).fetchone()
        if row is None:
            return None
        matrix = struct.unpack("<16f", bytes(row[0]))
    except (OSError, sqlite3.Error, TypeError, ValueError, struct.error):
        return None
    return tuple(float(value) for value in matrix[12:15])


def event_area_spawn_rows(
        runtime, encounter, event_sets, *,
        a_mighty_threat_event_sets=(),
        a_mighty_threat_position=None,
        a_mighty_threat_max_adds=5,
):
    a_mighty_sets = frozenset(int(value) for value in a_mighty_threat_event_sets)
    wanted = frozenset(event_set for event_set in event_sets
                       if not runtime.event_set_actor_ids.get(event_set))
    already_populated = frozenset(
        getattr(encounter, "prematerialized_spawn_area_rows", frozenset())
    )
    with sqlite3.connect(map_database_path(encounter.static_database_path, runtime.map_id)) as db:
        areas = tuple(
            area for area in _load_spawn_areas(
                db, enabled_event_sets=wanted,
                scaling_difficulty=runtime.scaling_difficulty,
            )
            if area.event_set_row in wanted
            and area.row_id not in already_populated
        )
    if not areas:
        return ()
    a_mighty_add_area_ids = set()
    if a_mighty_sets and a_mighty_threat_position is not None:
        target_x = float(a_mighty_threat_position[0])
        target_z = float(a_mighty_threat_position[2])
        for event_set in a_mighty_sets:
            candidates = tuple(
                area for area in areas
                if area.event_set_row == event_set
                and "adds" in area.spawn_list_id.casefold()
            )
            if not candidates:
                continue
            nearest = min(
                candidates,
                key=lambda area: math.hypot(
                    area.center[0] - target_x,
                    area.center[2] - target_z,
                ),
            )
            # Some authored add volumes are large; keep the area only when it
            # is plausibly part of this Sentinel encounter.
            if math.hypot(
                nearest.center[0] - target_x,
                nearest.center[2] - target_z,
            ) <= 45.0:
                a_mighty_add_area_ids.add(nearest.row_id)
        areas = tuple(
            area for area in areas
            if area.event_set_row not in a_mighty_sets
            or area.row_id in a_mighty_add_area_ids
        )
    elif a_mighty_sets:
        areas = tuple(
            area for area in areas if area.event_set_row not in a_mighty_sets
        )
    if not areas:
        return ()
    quest_pools = {
        area.row_id: region.templates
        for region in getattr(encounter, "quest_clear_regions", {}).values()
        for area in region.areas
    }
    map_key_value = map_key(runtime.map_id)
    event_sets_by_row = getattr(
        getattr(runtime, "content", None), "event_sets", {},
    )
    overrides = {}
    authored_pools = {}
    for area in areas:
        override = (
            _EVENT_AREA_TEMPLATE_OVERRIDES.get(
                (map_key_value, area.event_set_row, area.row_id),
            )
            or _EVENT_AREA_TEMPLATE_OVERRIDES.get(
                (map_key_value, area.event_set_row),
            )
        )
        if not override:
            definition = event_sets_by_row.get(int(area.event_set_row))
            override = next((
                _EVENT_AREA_TEMPLATE_OVERRIDES.get(
                    (map_key_value, str(event).casefold()),
                )
                for event in sorted(getattr(definition, "events", ()))
                if _EVENT_AREA_TEMPLATE_OVERRIDES.get(
                    (map_key_value, str(event).casefold()),
                )
            ), None)
        authored_pools[area.row_id] = (
            _SPAWN_LIST_TEMPLATE_OVERRIDES.get(
                map_key_value, {},
            ).get(area.spawn_list_id.casefold())
        )
        overrides[area.row_id] = override
    stonekeep_miller_areas = set()
    if map_key(runtime.map_id) == "pw007_stonekeep_01_dun":
        event_sets_by_row = getattr(
            getattr(runtime, "content", None), "event_sets", {},
        )
        for area in areas:
            definition = event_sets_by_row.get(int(area.event_set_row))
            events = getattr(definition, "events", ())
            if any(
                str(event).casefold() == "pw007_mill_wave_05"
                for event in events
            ):
                overrides[area.row_id] = (_STONEKEEP_MILLER_TEMPLATE,)
                stonekeep_miller_areas.add(area.row_id)
    # Reserve the shared mill arena for its boss before placing the regular
    # waves, which use overlapping authored volumes and the same candidate
    # positions.
    areas = tuple(sorted(
        areas,
        key=lambda area: (
            not bool(overrides.get(area.row_id)), area.row_id,
        ),
    ))
    # The shipped client has SpawnListId references but no server spawn-list
    # table. Scripted clear conditions supply authoritative eligible templates
    # for the running wave; only fall back to the ordinary map pool if absent.
    running = runtime.running_events()
    selectors = tuple(dict.fromkeys(
        template for rule in runtime.catalog.rules_by_event_type.get("monsterseliminated", ())
        if rule.server_evaluated and rule.events_running
        and set(rule.events_running) <= running
        and (not rule.maps or map_key(runtime.map_id) in rule.maps)
        for template in rule.params
    ))
    metadata = {}
    with sqlite3.connect(encounter.static_database_path) as db:
        for template in density_spawn_templates(encounter.static_database_path, selectors):
            row = db.execute("SELECT Rank FROM _Template_Monster WHERE Id=?", (template,)).fetchone()
            if row and _load_runtime_definition(encounter.static_database_path, template, 0):
                metadata[template] = str(row[0]).casefold()
    result = []
    occupied = []
    for area in areas:
        if not area.spawn_list_id.strip():
            continue
        override = overrides.get(area.row_id)
        quest_pool = quest_pools.get(area.row_id)
        if metadata:
            # Active MonstersEliminated scripts are the authoritative pool
            # for their current wave. A map's ordinary density-list repair
            # must not replace scripted adds/children with ambient mobs.
            pool = tuple(metadata)
            override = None
        elif override:
            if (
                map_key(runtime.map_id) == "pw212_elysium_dun"
                and int(area.event_set_row) == 4182
            ):
                template = _ORSHA_MACHINE_BABY_TEMPLATES[
                    (int(area.row_id) - 1)
                    % len(_ORSHA_MACHINE_BABY_TEMPLATES)
                ]
                candidates = (template,)
            else:
                candidates = override
            pool = tuple(
                template for template in candidates
                if _load_runtime_definition(
                    encounter.static_database_path, template, 0,
                ) is not None
            )
        elif authored_pools.get(area.row_id):
            pool = tuple(
                template for template in authored_pools[area.row_id]
                if _load_runtime_definition(
                    encounter.static_database_path, template, 0,
                ) is not None
            )
        elif quest_pool:
            pool = tuple(
                template for template in density_spawn_templates(
                    encounter.static_database_path, quest_pool,
                )
                if "invisible" not in template
                and _load_runtime_definition(encounter.static_database_path, template, 0) is not None
            )
        else:
            pool = tuple(metadata) or _area_template_pool(
                encounter.static_database_path, runtime.map_id, area, ()
            )
        name = area.spawn_list_id.casefold()
        # Adds/main populations exclude the bosses/guardians placed as fixed
        # points in the same script. Explicit leader/sentinel areas keep them.
        rank = ("sentinel" if "sentinel" in name and "add" not in name else
                "leader" if "leader" in name and "add" not in name else "monster")
        if not override and not quest_pool:
            ranked = tuple(t for t in pool if rank in metadata.get(t, "rank_monster"))
            pool = ranked or pool
            tokens = set(name.split("_")) - {
                "random", "main", "add", "adds", "group", "wave", "normal",
                "duria", "norselands", "atlantis", "myrdosch", "lortac", "qaizah",
            }
            matched = tuple(t for t in pool if tokens <= set(t.casefold().split("_")))
            pool = matched or pool
        if not pool:
            continue
        if (
            map_key(runtime.map_id) == "pw212_elysium_dun"
            and int(area.event_set_row) == 4182
        ):
            positions = _orsha_machine_baby_position(
                runtime, encounter, area,
            )
        else:
            positions = _grounded_spawn_area_candidates(
                encounter.navigation, encounter.terrain, area,
                area.candidate_positions(),
            )
        if area.row_id in stonekeep_miller_areas and positions:
            mill_position = _stonekeep_mill_position(encounter)
            if mill_position is not None:
                positions = tuple(sorted(
                    positions,
                    key=lambda position: math.hypot(
                        position[0] - mill_position[0],
                        position[2] - mill_position[2],
                    ),
                ))
        if area.row_id in a_mighty_add_area_ids:
            positions = tuple(sorted(
                positions,
                key=lambda position: math.hypot(
                    position[0] - float(a_mighty_threat_position[0]),
                    position[2] - float(a_mighty_threat_position[2]),
                ),
            )[:max(0, int(a_mighty_threat_max_adds))])
        if override:
            positions = positions[:1]
        ordinal = 0
        for position in positions:
            if any((position[0]-p[0])**2 + (position[2]-p[2])**2 < 1.0 for p in occupied):
                continue
            occupied.append(position)
            template = (
                pool[(area.row_id + ordinal) % len(pool)]
                if quest_pool and not override else random.choice(pool)
            )
            # One SpawnArea can emit many actors. Give each position its own
            # row identity: the event spawner keys duplicate detection by
            # row_id, so reusing -area.row_id made one existing monster
            # suppress every other position in that area.
            spawn_row_id = -(
                1_000_000_000 + (int(area.row_id) << 16) + ordinal + 1
            )
            result.append(GatedSpawnRow(
                spawn_row_id, area.event_set_row, template, position,
            ))
            ordinal += 1
    return tuple(result)
