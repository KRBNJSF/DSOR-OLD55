"""Map-local scripted events: signals, event transitions, props, triggers.

The static data is described in ``docs/GAME_EVENTS.md`` (map-local section)
and ``docs/PROP_AND_TRIGGER_COMMANDS.md``.  One :class:`MapEventRuntime` is
shared by every session on a map instance, keyed like the combat state.
World happenings reach this service either directly (client commands) or
through the presence callback (``("map_signal", ...)`` and
``("monsters_killed", ...)``) from static combat and movement code.
"""

from __future__ import annotations
from dso_server.runtime.player_level import PLAYER_LEVEL_CAP

import math
import random
import re
import sqlite3
from datetime import datetime, timezone
from dso_server.persistence.static_schema_compat import connect_with_legacy_maps
import struct
import time
from dataclasses import replace
from contextlib import closing
from functools import lru_cache
from pathlib import Path

from dso_server.runtime import progression_queue, resident_content
from dso_server.protocol.command_ids import command_id
from dso_server.runtime.context import *
from dso_server.runtime.transport import Session
from dso_server.gameplay.map_unlocks import gate_unlocked_maps
from dso_server.gameplay.local_map_state import (
    LOCAL_NPC_ACTOR_BASE,
    _active_client_map_database_path,
    active_local_map_event_flags,
    _exit_info_entries_for_access,
    filter_parallel_world_exits_for_access,
    load_local_map_exits,
    load_local_npc_definitions,
    local_npc_actor_id,
    local_npc_info,
    map_database_path,
    native_scene_exit_variation_entries,
    native_scene_npc_variation_entries,
    select_local_npc_difficulty_variants,
)
from dso_server.gameplay.boss_encounter_policy import (
    APPROACH_BOSS_MAPS,
    _is_concrete_boss,
    is_boss_rank,
    is_boss_spawn_template,
    load_map_close_signals,
    load_map_encounter_policy,
    resolve_boss_template_id,
    select_boss_spawn_rows,
)
from dso_server.gameplay.event_spawn_areas import event_area_spawn_rows
from dso_server.gameplay.local_combat_state import (
    LocalCombatState,
    ground_world_loot_position,
)
from dso_server.gameplay.local_monster_state import (
    MonsterRespawnProfile,
    _grounded_spawn_position,
    _load_monster,
    _load_runtime_definition,
    _spawn_group,
    load_local_player_only_encounter,
)
from dso_server.gameplay.map_collision_terrain import CollisionTerrainError
from dso_server.gameplay.moon_attire import MOON_ATTIRE_BY_ITEM
from dso_server.gameplay.map_event_state import (
    BOSS_REWARD_CHEST_TEMPLATES,
    CLIENT_REPORTED_SIGNAL_TYPES,
    ELEMENTAL_SECRET_LAIR_MAP_IDS,
    EventTransition,
    GatedSpawnRow,
    FULL_MOON_VARGULF_ALTAR_IDS,
    FULL_MOON_VARGULF_FIGHT_EVENT_KEY,
    FULL_MOON_VARGULF_WAVE_EVENT_KEY,
    NEW_MOON_RECALL_ALTAR_IDS,
    SECRET_LAIR_LEADER_DUPLICATE_RADIUS,
    SECRET_LAIR_SUMMON_TEMPLATES,
    deduplicate_secret_lair_leader_spawn_rows,
    PARALLEL_WORLD_REWARD_CHEST_INSTANCE_IDS,
    deduplicate_parallel_world_gatekeeper_rows,
    WIRE_PROP_OPERATION,
    MapEventRuntime,
    MapLocalEventDefinition,
    PropRuntimeState,
    SignalContext,
    TriggerVolumeDefinition,
    ZERO_GUID,
    is_dtu_boss_arena_map,
    is_ingredient_prop,
    is_secret_lair_leader,
    load_map_event_content,
    load_map_signal_catalog,
    map_key,
    prop_visible_to_player,
    selected_map_difficulty,
    selected_map_level,
)
from dso_server.gameplay.quest_content import (
    QUEST_STATE_ACCEPTED,
    active_tasks,
)
from dso_server.gameplay.pathengine_navigation import NavigationError
from dso_server.protocol.character_selection import CLASS_NAMES
from dso_server.protocol.combat_protocol import (
    CombatBatch,
    Kill,
    KillServerCommand,
    encode_combat_batch,
)
from dso_server.protocol.gameplay_protocol import (
    PROP_INFO_COMMAND,
    STAGING_SIGNAL_COMMAND,
    ActorsEnterVicinity,
    ActorsEnterVicinityBatch,
    ActorPlacement,
    Message,
    MessageArgument,
    NPCBatch,
    NewNPC,
    NewMonsterServerCommand,
    PropInfo,
    PropInfoEntry,
    encode_actors_enter_vicinity_batch,
    encode_npc_batch,
    encode_message_batch,
    encode_screen_message,
)
from dso_server.protocol.player_init_protocol import (
    CLEAR_DUNGEON_INFO_COMMAND,
    EXIT_INFO_COMMAND,
    KICK_OUT_TO_HUB_LIMIT_TIME_LEFT_COMMAND,
    OBSTACLE_UPDATE_COMMAND,
    VARIATION_INFO_COMMAND,
    EventUpdate,
    EventUpdateEntry,
    ClearDungeonInfo,
    ExitInfo,
    ExitInfoEntry,
    KickOutToHubLimitTimeLeft,
    ObstacleState,
    ObstacleUpdate,
    ServerCommand,
    VariationInfo,
    encode_event_update,
    encode_server_command_batch,
)
from dso_server.protocol.pvp_match_protocol import battleground_ruleset
from dso_server.protocol.prop_protocol import (
    PROP_INTERACTION_COMMAND,
    PROP_STATE_ACTIVE,
    PROP_STATE_USED,
    QUEST_TRIGGER_SIGNAL_COMMAND,
    PropUpdate,
    decode_prop_interaction,
    decode_quest_trigger_signal,
    encode_discard_prop_batch,
    encode_prop_update_batch,
)
from dso_server.protocol.commerce_protocol import (
    _new_item,
    load_purchase_item_definition,
)
from dso_server.protocol.world_loot_protocol import (
    WorldLootDrop,
    nearby_ground_loot_positions,
    prime_world_loot_cache,
    separate_from_ground_loot,
)
from dso_server.gameplay.prop_loot import (
    chest_drop_positions,
    load_prop_loot_catalog,
    roll_prop_loot,
)
from dso_server.gameplay.quest_content import load_quest_catalog
from dso_server.paths import DEFAULT_QUESTS_PATH
from dso_server.gameplay.mortis_arena import (
    LEGACY_PHASE_MAP_IDS as LEGACY_MORTIS_PHASE_MAP_IDS,
    LEGACY_PHASE2 as LEGACY_MORTIS_PHASE2,
    select_spawn_rows as select_mortis_spawn_rows,
)
from dso_server.services.mortis_arena import arena as mortis_arena


_MORTIS_MIRROR_ATTACK_TEMPLATES = {
    "warrior": "uniskel_pw212_elysium_hero_03_1_template",
    # The Elysium mage and ranger quest templates have no useful primary
    # attack (the mage's only loaded skill is a zero-damage vortex; the
    # ranger is stationary and inherits a companion-only shot). Use the
    # player-class animations and attack set from active hostile templates.
    "mage": "uniskel_e_anniversary_helios_guardian_mage_01_1_template",
    "ranger": "uniskel_e_anniversary_helios_guardian_ranger_01_1_template",
    "dwarf": "uniskel_dwarf_e_ks_infested_leader_dwarf_1_template",
}


@lru_cache(maxsize=64)
def _mortis_mirror_client_template(
    static_database_path: str, attack_template: str,
) -> str:
    """Use the class template id the client can resolve to a localized name."""

    try:
        database_uri = Path(static_database_path).resolve().as_uri()
        with connect_with_legacy_maps(
            f"{database_uri}?mode=ro", uri=True,
        ) as database:
            row = database.execute(
                "SELECT CharacterSet FROM _Template_Monster "
                "WHERE Id=? LIMIT 1",
                (attack_template,),
            ).fetchone()
            character_template = str(row[0] or "") if row else ""
            if character_template and database.execute(
                "SELECT 1 FROM _Template_Monster WHERE Id=? LIMIT 1",
                (character_template,),
            ).fetchone():
                return character_template
    except (OSError, sqlite3.Error, ValueError) as exc:
        _log(
            f"Mortis mirror client template lookup failed for "
            f"{attack_template!r}: {type(exc).__name__}: {exc}"
        )
    return attack_template


@lru_cache(maxsize=8192)
def _monster_kill_score(static_database_path: str, template_id: str) -> int:
    """Return the static score granted when a monster template is killed."""

    try:
        with connect_with_legacy_maps(f"{static_database_path}?mode=ro", uri=True) as database:
            row = database.execute(
                "SELECT AddScoreForKill FROM _Template_Monster WHERE Id=? LIMIT 1",
                (template_id,),
            ).fetchone()
    except (OSError, sqlite3.Error) as exc:
        _log(
            f"kill-score lookup failed for {template_id!r}: "
            f"{type(exc).__name__}: {exc}"
        )
        return 0
    if row is None:
        _log(f"kill-score template {template_id!r} is missing from static data")
        return 0
    return max(0, int(row[0] or 0))


MAP_ACCESS_UNLOCK_KILLS = 5
MAP_ACCESS_LOCKED_COMMAND = command_id(
    "Commands::MapAccessLockedCommand", 0x013B,
)


@lru_cache(maxsize=512)
def _is_dungeon_instance_map(static_database_path: str, map_id: str) -> bool:
    """Return whether a map is a closed dungeon or boss instance."""

    if battleground_ruleset(map_id) is not None:
        return False
    # R225 stores map routes in _Template_MapConfig and exposes no AreaType;
    # load_map_encounter_policy applies the legacy CloseSignal/name fallback
    # that classifies those same private maps for both instance selection and
    # the MapAccessLocked re-entry signal.
    policy = load_map_encounter_policy(static_database_path, map_id)
    return str(policy.area_type or "").casefold() in {
        "closedpve", "boss",
    }


@lru_cache(maxsize=128)
def _monster_death_despawn_timing(
        static_database_path: str, template_id: str):
    """Return the authored death animation duration for a monster."""

    try:
        with connect_with_legacy_maps(
            f"file:{Path(static_database_path).as_posix()}?mode=ro",
            uri=True,
        ) as database:
            row = database.execute(
                "SELECT DeathDuration FROM _Template_Monster "
                "WHERE Id=? LIMIT 1",
                (str(template_id),),
            ).fetchone()
    except (OSError, sqlite3.Error):
        return None
    if row is None:
        return None
    death_duration = max(0.0, float(row[0] or 0.0))
    if death_duration <= 0.0:
        return None
    return death_duration






# How far a trap/debuff aura may sit from the room it belongs to. Authored
# auras sit on the corridor in front of their room, a few tens of units away
# from the density area that populates it.
HAZARD_ROOM_BIND_RADIUS = 60.0














MAP_EVENT_LOG_PREFIX = f"[{GAMEPLAY_SERVICE_NAME}] map-event"
# The elemental lair scenes author one final chest per difficulty family.
# Big scenes ship only the high variant; small scenes author a low and a med
# chest (the med rows are duplicated across the scene for each route).
_SECRET_LAIR_CLEAR_CHEST_PREFIX = "ed_clover_killall_lootchest_"
_SECRET_LAIR_CLEAR_LOOT_LIST_PREFIX = "chest_lootlist_killall_clover_"
_SECRET_LAIR_CLEAR_CHEST = "ed_clover_killall_lootchest_high"
_SECRET_LAIR_CLEAR_CHEST_FALLBACKS = (
    "ed_clover_killall_lootchest_med",
    "ed_clover_killall_lootchest_med_01",
    "ed_clover_killall_lootchest_low",
    "ed_clover_killall_lootchest_low_01",
)
_SECRET_LAIR_CLEAR_CHEST_FLAG = "ed_killallchest_spawn"
_SECRET_LAIR_CLEAR_CHEST_START_SIGNAL = "ed_killallchest_spawn_start_signal"
# Abandoned Treasure chests (``freeChestTitle``) beside the lair routes.
_ABANDONED_TREASURE_LOOT_LISTS = frozenset({
    "chest_lootlist_free", "chest_lootlist_free_ed",
})
# Chance for one extraordinary (client tooltip name -> internal ``Rare``) item
# in an abandoned treasure chest.
_ABANDONED_TREASURE_EXTRAORDINARY_CHANCE = 0.15


def _secret_lair_kill_all_templates(
        runtime, killed_templates: frozenset[str],
) -> frozenset[str]:
    """Lair templates the authored all-mobs-dead rule requires for this run.

    The global selector names every lair monster template, so on a big event
    run the PW templates of the same map are listed too. They never spawn on
    that route, and requiring them would keep the chest hidden forever.
    Narrow the selector to the route prefixes of the templates actually
    killed here (``event``, ``pw``, ``scaling`` or ``normal``).
    """

    rule = runtime.catalog.rules_by_signal_id.get(
        _SECRET_LAIR_CLEAR_CHEST_START_SIGNAL
    )
    if rule is None:
        return frozenset()
    listed = frozenset(str(value).casefold() for value in rule.params)
    killed = frozenset(str(value).casefold() for value in killed_templates)
    # Lair templates are prefixed with the scene's short id
    # (``i0006_ice_big_dun`` -> ``i0006_event_...``), not the full map id.
    prefix = f"{map_key(runtime.map_id).split('_', 1)[0]}_"
    in_map = frozenset(
        value for value in listed
        if value.startswith(prefix)
    )
    if not in_map:
        return frozenset()
    killed_routes = {
        value.split("_", 2)[1]
        for value in killed
        if value.startswith(prefix) and value.count("_") >= 2
    }
    if not killed_routes:
        return frozenset()
    narrowed = frozenset(
        value for value in in_map
        if value.split("_", 2)[1] in killed_routes
    )
    # A selector row can name a route prefix the scene does not use
    # (``normalld`` typo in i0003). Falling back to the whole map keeps the
    # chest reachable when the prefix set cannot be matched.
    return narrowed or in_map


def _secret_lair_kill_all_complete(
        runtime, sessions, killed_templates: frozenset[str],
) -> bool:
    """Whether every lair monster participating in the run is now dead.

    The scenes reveal their final chest from the global ``MonstersEliminated``
    rule ``ed_killallchest_spawn_start_signal``, whose parameter list names
    every lair monster template (normal, scaling, event and PW variants). The
    rule itself can be rejected for the killing character (level, map
    whitelist), so the chest never appeared even though the accessible rooms
    were cleared. Evaluate the rule's own template contract against the
    combat state instead; the alive set also prevents publishing in the
    short gap between waves.
    """

    listed = _secret_lair_kill_all_templates(runtime, killed_templates)
    if not listed:
        return False
    for session in sessions:
        combat = getattr(session, "gameplay_combat_state", None)
        if combat is None:
            continue
        with combat.lock:
            _present, alive = combat.monster_template_counts()
        if listed & frozenset(str(value).casefold() for value in alive):
            return False
    return True


_SARGON_LAIR_STAGE_MAP = "e_a0305_dun_sar_01"
_SARGON_LAIR_STAGE_FLAGS = tuple(
    f"sargon_event_{stage:02d}" for stage in range(1, 6)
)
_SARGON_LAIR_STAGE_EVENT_SETS = {
    event: 300 + stage
    for stage, event in enumerate(_SARGON_LAIR_STAGE_FLAGS, start=1)
}
# How far a gated spawn transform may be moved to reach walkable ground.
EVENT_SPAWN_SNAP_DISTANCE = 4.0
# Authored rows whose template already stands within this distance are the
# same actor, materialized by the initial population (boss rooms bypass the
# event gate so the boss exists on entry).
EVENT_SPAWN_DUPLICATE_RADIUS = 1.5
_DRAGAN_MYSTRA_KILL_WAVE_TEMPLATES = (
    "e_dra_03_mystra_skeleton_archer_01",
    "e_dra_03_mystra_skeleton_archer_stationary_01",
    "e_dra_03_mystra_skeleton_greek_defensive_01",
    "e_dra_03_mystra_skeleton_greek_defensive_02",
    "e_dra_03_mystra_skeleton_greek_offensive_01",
)
_DRAGAN_MYSTRA_KILL_WAVE_TEMPLATE_SET = frozenset(
    template.casefold()
    for template in _DRAGAN_MYSTRA_KILL_WAVE_TEMPLATES
)
_DRAGAN_MYSTRA_QUEST_KILL_TEMPLATES = frozenset({
    "e_dra_03_mystra_dragon_berserker_01",
    "e_dra_03_mystra_fire_dragon_broodling_01",
    "e_dra_03_mystra_fire_dragon_broodling_02",
    "e_dra_03_mystra_skeleton_archer_01",
    "e_dra_03_mystra_skeleton_archer_stationary_01",
    "e_dra_03_mystra_skeleton_greek_defense_static_01",
    "e_dra_03_mystra_skeleton_greek_defensive_01",
    "e_dra_03_mystra_skeleton_greek_defensive_02",
    "e_dra_03_mystra_statue_champion_01",
    "e_dra_03_mystra_statue_champion_02",
    "e_dra_03_mystra_statue_champion_03",
    "e_dra_03_mystra_jullov_leader_01",
    "e_dra_03_mystra_skeleton_greek_offensive_01",
})
_DRAGAN_MYSTRA_KILL_WAVE_SIZE = 64
# Statue turrets this close to a defeated boss guard its arena: Big Paws'
# two turrets stand 12 m from him, the nearest corridor statues over 60 m.
ARENA_HAZARD_RADIUS = 25.0
_FORCE_ANNOUNCE_EVENT_ACTORS = frozenset({
    "a0001_champion_undead_mage_01",
    "a0005_champion_grimmag_01_q_waytogrimmagstone_03",
    "f4203_boss_06_ram",
    # Stonekeep's Demonic Miller is spawned by a map-local quest wave. Make
    # it targetable for every viewer of the shared instance, even when they
    # are outside the ordinary monster visibility radius at spawn time.
    "pw007_01_leader_undead_mage_heroic",
    # The Dojo's one-second controller is a DB4-authored actor. Publish it
    # immediately so its scripted lifetime and wave incident have an owner.
    "e_dra_03_dojo_wave_spawner_01",
    # Fyeborough's story sentinel is gated by a quest event and can already
    # exist in the encounter before that event releases it. Force its native
    # NewMonster registration when the EventSet opens so the client does not
    # show only the authored spawn effect while omitting the actor model.
    "pw207_sentinel_shadow_father_01_q_way_to_village_02",
})


def _deduplicate_overlapping_boss_spawn_rows(static_database_path, rows):
    """Keep one concrete boss per authored location in an event spawn batch.

    Some maps expose both an entry boss and a gated boss variant, and a few
    extracted EventSets contain repeated rows for that same spot. Variant
    selection handles known difficulty families; this is the final guard for
    co-located boss templates that use different IDs.
    """

    result = []
    boss_positions = []
    for row in rows:
        if not _is_concrete_boss(static_database_path, row.template_id):
            result.append(row)
            continue
        position = tuple(float(value) for value in row.position[:3])
        if any(
            math.hypot(
                position[0] - other[0], position[2] - other[2],
            ) <= EVENT_SPAWN_DUPLICATE_RADIUS
            for other in boss_positions
        ):
            continue
        boss_positions.append(position)
        result.append(row)
    return tuple(result)


def _co_located_live_boss_actor_ids(
        static_database_path, bosses, position, *, radius):
    """Return live concrete bosses already occupying a requested spawn point."""

    target = tuple(float(value) for value in position[:3])
    return tuple(sorted(
        int(actor_id)
        for actor_id, template_id, boss_position in bosses
        if _is_concrete_boss(static_database_path, template_id)
        and math.hypot(
            target[0] - float(boss_position[0]),
            target[2] - float(boss_position[2]),
        ) <= float(radius)
    ))
_TUTORIAL_CULTIST_TEMPLATE = "a0001_champion_undead_mage_01"


@lru_cache(maxsize=8)
def _sargon_lair_event_wire_ids(static_database_path: str) -> dict[str, int]:
    """Resolve the global EventUpdate IDs for Sacred Lair's wave flags."""

    path = resident_content.resolved(static_database_path)
    try:
        with sqlite3.connect(f"file:{path.as_posix()}?mode=ro", uri=True) as db:
            rows = db.execute(
                "SELECT rowid - 1, Id FROM _Template_Events "
                "WHERE lower(Id) IN ({}) AND COALESCE(MapLocal, 0)=0".format(
                    ",".join("?" for _event in _SARGON_LAIR_STAGE_FLAGS)
                ),
                _SARGON_LAIR_STAGE_FLAGS,
            ).fetchall()
    except sqlite3.Error:
        return {}
    return {str(name).casefold(): int(wire_id) for wire_id, name in rows}


def _sargon_lair_stage(active_flags) -> int:
    active = {str(value).casefold() for value in active_flags}
    return max((
        stage for stage, event in enumerate(_SARGON_LAIR_STAGE_FLAGS, start=1)
        if event in active
    ), default=0)


def _sargon_lair_event_update_entries(static_database_path, active_flags):
    active = {str(value).casefold() for value in active_flags}
    wire_ids = _sargon_lair_event_wire_ids(str(static_database_path))
    return tuple(
        EventUpdateEntry(
            event_id=wire_ids[event],
            event_name=event,
            flags=(event in active, False, False, False),
            starts_at=None,
            ends_at=None,
            tags=(),
        )
        for event in _SARGON_LAIR_STAGE_FLAGS
        if event in wire_ids
    )


def _a_mighty_threat_goblin_template(map_id: object) -> str:
    """Fallback treasure-monster template when no map row identifies one."""

    map_key_value = str(map_id or "").casefold()
    if map_key_value.startswith("c"):
        return "c0000_helios_dungeons_treasure_monster_01"
    return "a0000_duria_dungeons_treasure_monster_01"


_PARALLEL_WORLD_EXIT_BOSSES = {
    "pw001_grimmagstone_01_dun": (
        "pw001_01_leader_undeadmage_heroic", "pw001_spawn_exit",
    ),
    "pw002_alliance_fortress_01_dun": (
        "pw002_01_leader_warrior_heroic", "pw002_spawn_exit",
    ),
    "pw004_hagastove_grotto_01_dun": (
        "pw004_01_leader_meanie_summoner_heroic", "pw004_spawn_exit",
    ),
    "pw005_caverns_loxley_01_dun": (
        "pw005_01_leader_troll_heroic", "pw005_spawn_exit",
    ),
    "pw007_stonekeep_01_dun": (
        "pw007_01_leader_undead_mage_heroic", "pw007_spawn_exit",
    ),
    "pw010_wildcave_01_dun": (
        "pw010_01_leader_stag_heroic", "pw010_spawn_exit",
    ),
    "pw011_eternal_grove_01_dun": (
        "pw011_01_leader_boar_heroic_02", "pw011_spawn_exit",
    ),
    "pw013_wizard_garden_01_dun": (
        "pw013_01_leader_jabbax_priest_heroic",
        "pw013_spawn_exit_to_pw014",
    ),
    "pw014_cult_tower_01_dun": (
        "pw014_01_leader_swamp_thing_heroic",
        "pw014_spawn_exit_to_pw015",
    ),
    "pw016_teganswall_01_dun": (
        "pw016_01_leader_tank", "pw016_spawn_exit",
    ),
    "pw017_dragonslair_01_dun": (
        "pw017_01_leader_dragon_brood_warrior_01", "pw017_spawn_exit",
    ),
    "pw019_hailstone_mountains_01_dun": (
        "pw019_01_leader_lightning_minion_01", "pw019_spawn_exit",
    ),
    "pw020_eternal_watch_01_dun": (
        "pw020_01_leader_soulless_norseman_01", "pw020_spawn_exit",
    ),
    "pw022_mount_suvius_01_dun": (
        "pw022_leader_centaur_01", "pw022_spawn_exit",
    ),
    "pw023_atlantis_above_water_01_dun": (
        "pw023_leader_beastman_lobster_01", "pw023_spawn_exit",
    ),
    "pw025_ship_graveyard_01_dun": (
        "", "pw025_spawn_exit",
    ),
    "pw026_heart_of_atlantis_01_dun": (
        "", "pw026_spawn_exit",
    ),
}

# Exit events that stay closed for the current run and must not be restored
# from a previously discovered destination. Kingscrypt is included here even
# though its boss entrance is opened by the authored key-and-lock quest, not
# by killing a map gatekeeper.
_PARALLEL_WORLD_EXIT_EVENT_KEYS = {
    map_id: event_key
    for map_id, (_boss_template, event_key)
    in _PARALLEL_WORLD_EXIT_BOSSES.items()
}
_PARALLEL_WORLD_EXIT_EVENT_KEYS[
    "pw008_kingscrypt_01_dun"
] = "pw008_spawn_exit"

# Several map exit tables contain one scene exit per selected tier. Kingscrypt
# still needs this filtering even though its exit is quest-prop-gated.
_PARALLEL_WORLD_TIERED_EXIT_MAPS = frozenset(_PARALLEL_WORLD_EXIT_EVENT_KEYS)
_PARALLEL_WORLD_BOSS_REWARD_CHESTS = {
    "pw003_grimmag_01_boss": (
        "boss_grimmag", "pw003_spawn_chest",
    ),
    "pw006_arachna_01_boss": (
        "boss_arachna", "pw006_spawn_chest",
    ),
    "pw009_heredur_01_boss": (
        "boss_heredur", "pw009_spawn_chest",
    ),
    "pw012_bearach_01_boss": (
        "boss_bearach", "pw012_spawn_chest",
    ),
    "pw015_khalys_boss_01": (
        "boss_khalys", "pw015_spawn_chest",
    ),
    "pw018_herold_01_boss": (
        "boss_herald", "pw018_spawn_chest",
    ),
    "pw021_sigrismarr_01_boss": (
        "boss_sigrismarr", "pw021_spawn_chest",
    ),
    "pw024_medusa_01_boss": (
        "boss_medusa", "pw024_spawn_chest",
    ),
    "pw027_gorga_01_boss": (
        "boss_gorga", "pw027_spawn_chest",
    ),
}
_PARALLEL_WORLD_MATERI_TRADER_BOSSES = {
    "pw003_grimmag_01_boss": ("boss_grimmag", "pw003_spawn_npc"),
    "pw006_arachna_01_boss": ("boss_arachna", "pw006_spawn_npc"),
    "pw009_heredur_01_boss": ("boss_heredur", "pw009_spawn_npc"),
    "pw012_bearach_01_boss": ("boss_bearach", "pw012_spawn_npc"),
    "pw015_khalys_boss_01": ("boss_khalys", "pw015_spawn_npc"),
    "pw018_herold_01_boss": ("boss_herald", "pw018_spawn_npc"),
    "pw021_sigrismarr_01_boss": ("boss_sigrismarr", "pw021_spawn_npc"),
    "pw024_medusa_01_boss": ("boss_medusa", "pw024_spawn_npc"),
}
_DRAGAN_STATE_OBJECT_MONSTER_MAPS = frozenset({
    # These event maps place the cursed-amphora state object with a bound
    # MonsterId and SpawnPoint, just like the four challenge maps below.
    "e_dra_03_dun_gloomypastures_01",
    "e_dra_03_dun_jail_01",
    "e_dra_03_dun_ironforestnight_01",
    "e_dra_03_dun_storage_01",
    "e_dra_03_dun_lab_01",
    "e_dra_03_dun_dojo_01",
    "e_dra_03_dun_mystranight_01",
    "e_dra_03_dun_wildforestnight_01",
})
_DRAGAN_STATE_OBJECT_PASSIVE_MONSTERS = frozenset({
    # This one-second, no-turn actor carries the delayed Dojo wave sequence in
    # IncidentActorStatusEffects; its death starts the authored wave timers.
    "e_dra_03_dojo_wave_spawner_01",
})
_DRAGAN_REWARD_CHEST_LOOT_LISTS = frozenset(
    f"e_dra_03_rewardchest_{index:02d}"
    for index in range(1, 13)
)
_BLOOD_CHEST_GEM_TEMPLATES = (
    "gem_amethyst_e", "gem_cyanit_e", "gem_diamond_e",
    "gem_onyx_e", "gem_ruby_e",
)
_BLOOD_CHEST_LOOT_LIST = "chest_lootlist_bloodshed"
_DTU_SUPERCHEST_LOOT_LIST = "chest_lootlist_e_bos_superchest"
_DTU_SUPERCHEST_JEWELS = (
    "jewel_unique_damage_GroupHpReg_IncreasedResource_common",
    "jewel_unique_damage_GroupResourceReg_IncreasedHp_common",
)
_DTU_SUPERCHEST_JEWEL_IDS = frozenset(
    value.casefold() for value in _DTU_SUPERCHEST_JEWELS
)
_ANNIVERSARY_ARENA_EQUIPMENT_LOOT_LISTS = frozenset({
    "chest_lootlist_anniversary_main_guardian",
    "chest_lootlist_anniversary_main_champion",
    "chest_lootlist_anniversary_main_leader",
})
_ANNIVERSARY_PROGRESS_REGIONS = (
    "duria", "norselands", "atlantis", "myrdosch", "lortac",
    "qaizah", "helios", "halloween", "dragan", "xmas",
)
_ANNIVERSARY_ARENA_MAP = "e_anniversary_arena_01"
_ANNIVERSARY_ARENA_REGION_ALIASES = {
    "duria": ("duria",),
    "norselands": ("norselands",),
    "atlantis": ("atlantis",),
    "myrdosch": ("myrdosch", "myrdosh"),
    "lortac": ("lortac",),
    "qaizah": ("qaizah",),
    "helios": ("helios",),
    "halloween": ("halloween", "ghostfestival"),
    "dragan": ("dragan",),
    "xmas": ("xmas", "winter", "solstice"),
}
_ANNIVERSARY_ARENA_RAW_MATERIALS = {
    "duria": "ore_duria",
    "norselands": "ore_norselands",
    "atlantis": "ore_atlantis",
    "myrdosch": "ore_myrdosch",
    "lortac": "ore_lortac",
    "qaizah": "ore_qaizah",
    "helios": "ore_atlantis",
    "halloween": "pw_crafting_core_draken",
    "dragan": "pw_crafting_core_draken",
    "xmas": "pw_crafting_core_draken",
}
_ANNIVERSARY_ARENA_GEM_COLORS = (
    "amethyst", "cyanit", "diamond", "onyx", "ruby", "sapphire",
)
_ANNIVERSARY_ARENA_EQUIPMENT_REGIONS = {
    "duria": ("Duria", "Duria_01", "Duria_02"),
    "norselands": ("Norselands",),
    "atlantis": ("Atlantis", "Atlantis_Vulcano"),
    "myrdosch": ("Myrdosch", "Myrdosh"),
    "lortac": (
        "lortac", "lortac_01", "lortac_fire", "lortac_ice",
        "lortac_water",
    ),
    "qaizah": ("qaizah",),
    "helios": (
        "Schattenmeer", "NewmoonMagotina", "NewmoonKarabossa",
        "FullmoonBloodmage",
    ),
    "halloween": ("Halloween", "HalloweenChallenge"),
    "dragan": ("boss_dragan", "event_dragan"),
    "xmas": ("e_chr", "boss_kranparus", "boss_wendigo"),
}


def _anniversary_arena_region_for_session(session, map_id: str) -> str:
    if map_key(map_id) != _ANNIVERSARY_ARENA_MAP:
        return ""
    aliases = " ".join((
        str(map_id or ""),
        str(getattr(session, "gameplay_map_access_id", "") or ""),
        str(getattr(session, "gameplay_map_access_group_id", "") or ""),
    )).casefold()
    normalized = re.sub(r"[^a-z0-9]", "", aliases)
    for region in _ANNIVERSARY_PROGRESS_REGIONS:
        if any(
            re.sub(r"[^a-z0-9]", "", alias) in normalized
            for alias in _ANNIVERSARY_ARENA_REGION_ALIASES[region]
        ):
            return region
    return "random"


def _anniversary_arena_signal_region(signal_id: str) -> str:
    prefix = "e_anniversary_arena_"
    value = str(signal_id or "").casefold()
    if not value.startswith(prefix):
        return ""
    tail = value[len(prefix):]
    for region in ("random", *_ANNIVERSARY_PROGRESS_REGIONS):
        if (
            tail == f"{region}_start_signal"
            or tail.startswith(f"{region}_wave_")
            or tail == f"{region}_reward_start_signal"
        ):
            return region
    return ""


def _anniversary_arena_banner_region(definition) -> str:
    instance_id = str(getattr(definition, "instance_id", "") or "").casefold()
    prefix = "e_anniversary_monsterwave_"
    if not instance_id.startswith(prefix):
        return ""
    region = instance_id[len(prefix):]
    return region if region in {"random", *_ANNIVERSARY_PROGRESS_REGIONS} else ""


def _anniversary_arena_raw_material(region: str, difficulty: int) -> str:
    item_id = _ANNIVERSARY_ARENA_RAW_MATERIALS.get(str(region).casefold(), "")
    if item_id.startswith("ore_"):
        difficulty = max(0, min(7, int(difficulty)))
        tier = 1 if difficulty <= 1 else 2 if difficulty <= 3 else 3
        return f"{item_id}_rarity_{tier:02d}"
    return item_id


def _anniversary_arena_bonus_rewards(
        region: str, difficulty: int, *, main_chest: bool,
) -> list[tuple[str, int]]:
    """Build the region loot bundle; retail publishes no exact chest odds."""

    rng = random.SystemRandom()
    difficulty = max(0, min(7, int(difficulty)))
    material_id = _anniversary_arena_raw_material(region, difficulty)
    rewards = []
    if main_chest:
        # The Legendary chest guarantees its regional material, progress box,
        # and a difficulty-scaled Key of Prowess. Keep essence modest while
        # giving two actual gems instead of an unopened gem bag.
        if material_id:
            rewards.append((material_id, 1 + difficulty // 2))
        rewards.extend((
            ("scaling_dungeon_boss_key_01", 1 + difficulty // 2),
            ("money_gc", rng.randint(500, 1_000) * (difficulty + 1)),
            ("e_anniversary_cot", rng.randint(3, 8)),
            ("e_anniversary_ammunition_magic", 250 + 50 * difficulty),
            ("money_vc", rng.randint(1_500, 3_000) * (difficulty + 1)),
            ("money_vc_gold", 1 + difficulty // 3),
            ("money_vc_silver", 10 + 5 * difficulty),
            ("money_vc_copper", 50 + 25 * difficulty),
        ))
        rewards.extend(
            (f"gem_{color}_c", 1)
            for color in rng.sample(_ANNIVERSARY_ARENA_GEM_COLORS, 2)
        )
    else:
        if material_id and rng.random() < 0.20:
            rewards.append((material_id, rng.randint(1, 2)))
        if rng.random() < 0.20:
            rewards.append(("money_gc", rng.randint(100, 300) * (difficulty + 1)))
        if rng.random() < 0.10:
            rewards.append(("scaling_dungeon_boss_key_01", 1))
        if rng.random() < 0.25:
            rewards.append(("e_anniversary_cot", rng.randint(1, 3)))
        rewards.extend((
            ("e_anniversary_ammunition_magic", rng.randint(50, 100) * (difficulty + 1)),
            ("money_vc", rng.randint(250, 500) * (difficulty + 1)),
            ("money_vc_gold", 1),
            ("money_vc_silver", 2 + 2 * difficulty),
            ("money_vc_copper", 10 + 10 * difficulty),
        ))
        rewards.extend(
            (f"gem_{color}_a", 1)
            for color in rng.sample(_ANNIVERSARY_ARENA_GEM_COLORS, 2)
        )
    return rewards


_CHRISTMAS_CHALLENGE_MAPS = frozenset({
    "e_chr_challenge_dun_01",
    "e_chr_challenge_dun_02",
    "e_chr_challenge_dun_03",
})
_CHRISTMAS_CHALLENGE_FREEZE_EFFECT = "e_chr_challenge_freeze_debuff_effect"


@lru_cache(maxsize=3)
def _christmas_challenge_effect_volumes(database_path: str, map_id: str):
    """DB4 oriented boxes for the Kranparus freeze and cleanse auras."""

    map_path = map_database_path(database_path, map_id)
    if not map_path.is_file():
        return (), ()
    with sqlite3.connect(f"file:{map_path.as_posix()}?mode=ro", uri=True) as database:
        rows = database.execute(
            "SELECT EventSetRow, Transform, StatusEffectId "
            "FROM _Instance_LocationEffect "
            "WHERE StatusEffectId IN (?, ?) AND Transform IS NOT NULL",
            (
                "e_chr_challenge_freeze_debuff_aura",
                "e_chr_challenge_freeze_debuff_clean_aura",
            ),
        ).fetchall()
        safe_rows = database.execute(
            "SELECT EventSetRow, Transform, 'safe', rowid "
            "FROM _Instance_StateObject "
            "WHERE Id='e_chr_save_spot' AND Transform IS NOT NULL "
            "AND TRIM(COALESCE(LocationStatusEffects,''))<>''",
        ).fetchall()

    def decode(rows, default_effect=""):
        result = []
        for event_set, raw_transform, *rest in rows:
            try:
                matrix = tuple(float(value) for value in struct.unpack(
                    "<16f", bytes(raw_transform),
                ))
            except (TypeError, ValueError, struct.error):
                continue
            decoded = (
                int(event_set if event_set is not None else -1),
                matrix,
                default_effect or (str(rest[0]) if rest else ""),
            )
            if len(rest) > 1:
                decoded = (*decoded, int(rest[1]))
            result.append(decoded)
        return tuple(result)

    return decode(rows), decode(safe_rows, "safe")


def _inside_authored_box(position, matrix, *, radius=0.0) -> bool:
    dx = float(position[0]) - matrix[12]
    dy = float(position[1]) - matrix[13]
    dz = float(position[2]) - matrix[14]
    if radius > 0.0:
        return dx * dx + dz * dz <= radius * radius
    delta = (dx, dy, dz)
    for axis in (
        (matrix[0], matrix[1], matrix[2]),
        (matrix[4], matrix[5], matrix[6]),
        (matrix[8], matrix[9], matrix[10]),
    ):
        length_sq = sum(value * value for value in axis)
        if length_sq <= 1e-8:
            return False
        local = sum(delta[index] * axis[index] for index in range(3)) / length_sq
        if abs(local) > 1.0:
            return False
    return True


def _log(message: str) -> None:
    print(f"{MAP_EVENT_LOG_PREFIX} {message}")


@lru_cache(maxsize=4)
def _exit_access_difficulties(database_path: str) -> dict[str, int]:
    path = resident_content.resolved(database_path).as_uri()
    with closing(connect_with_legacy_maps(f"{path}?mode=ro", uri=True)) as database:
        return {
            str(access_id): int(difficulty or 0)
            for access_id, difficulty in database.execute(
                "SELECT Id, Difficulty FROM _Template_MapAccessGroup"
            )
        }


def _prop_info_entry(
    state, *, game_tick: int = 0, operation: str | None = None,
) -> PropInfoEntry:
    """One PropInfo record in the retail shape (docs/PROP_AND_TRIGGER_COMMANDS.md §2).

    ``operation`` is the quest switch id the viewer sees the prop under
    (``""`` for a plain prop); by default the definition's own switch id.
    """

    definition = state.definition
    if operation is None:
        operation = definition.quest_switch_id
    indication = 0xFF
    if operation:
        catalog = load_quest_catalog(DEFAULT_QUESTS_PATH)
        binding = next((b for b in catalog.switches_for_prop(definition.instance_id)
                        if b.switch.switch_id == operation), None)
        quest = catalog.quest(binding.quest_id) if binding else None
        indication = quest.quest_type_id if quest else 6
    return PropInfoEntry(
        prop_id=definition.prop_id,
        template_id=definition.template_id,
        instance_guid=definition.instance_guid,
        field_20=0xFFFFFFFF,
        field_24=int(state.state) & 0xFF,
        field_28=int(game_tick) & 0xFFFFFFFF,
        position=definition.position,
        rotation=definition.rotation,
        # Quest targets carry their switch id and indication 6, as retail's
        # tutorial props did (docs/QUEST_PROTOCOL.md §8).
        field_48=operation or WIRE_PROP_OPERATION,
        field_50="",
        field_58=0,
        field_5c=indication,
        field_60=0xFFFFFFFF,
    )


def _session_game_tick(s: Session) -> int:
    return int(getattr(s, "gameplay_chase_server_tick", 0) or 0) & 0xFFFFFFFF


def _send_prop_info(viewer: Session, states, *, label: str) -> None:
    """Retail creates and refreshes mid-map props with PropInfo, never NewProp.

    Quest-controlled props are filtered per viewer (services/quests.py), and
    map-variation props are limited to the viewer's difficulty tier so
    overlapping authoring variants do not stack in one scene.
    """

    states = tuple(
        state for state in states
        if prop_visible_to_player(state.definition, viewer)
    )
    personalized = tuple(_prop_state_for_viewer(viewer, state) for state in states)
    _send_prop_info_entries(
        viewer, CharacterService._quest_prop_entries(viewer, personalized), label=label,
    )


def _prop_state_for_viewer(viewer: Session, state: PropRuntimeState) -> PropRuntimeState:
    """Return this player's view of an individually used prop."""

    definition = state.definition
    anniversary_claim_key = _anniversary_golden_pinata_claim_key(
        viewer, definition,
    )
    if anniversary_claim_key and getattr(
        viewer, "gameplay_timed_offer_purchases", {},
    ).get(anniversary_claim_key, 0):
        return PropRuntimeState(definition, PROP_STATE_USED)
    if not definition.individual_usage:
        return state
    claim_key = _winter_present_claim_key(viewer, definition)
    if claim_key:
        if getattr(viewer, "gameplay_timed_offer_purchases", {}).get(
            claim_key, 0,
        ):
            return PropRuntimeState(definition, PROP_STATE_USED)
    runtime = getattr(viewer, "gameplay_map_event_runtime", None)
    if runtime is None:
        return state
    key = (
        _individual_prop_player_id(viewer), int(definition.prop_id),
    )
    with runtime.lock:
        used = key in runtime.individual_prop_usage
    return (
        PropRuntimeState(definition, PROP_STATE_USED)
        if used else state
    )


def _individual_prop_player_id(viewer: Session) -> int:
    """Stable per-character key, including across a reconnect to the instance."""

    character_id = getattr(viewer, "selected_character_id", None)
    if character_id is None:
        character = getattr(viewer, "gameplay_character", None)
        character_id = getattr(character, "character_id", None)
    if character_id is None:
        character_id = getattr(viewer, "gameplay_remote_actor_id", 0)
    if character_id:
        return int(character_id)
    return id(viewer)


def _active_winter_event(viewer: Session):
    """Return the currently active Christmas 2012 schedule row, if any."""
    catalog = getattr(viewer, "gameplay_event_catalog", None)
    if catalog is None:
        return None
    now = datetime.now(timezone.utc)
    return next((
        scheduled for scheduled in catalog.events
        if scheduled.template.resource_id.casefold() == "christmas_2012"
        and scheduled.active_at(now)
    ), None)


def _winter_present_claim_key(viewer: Session, definition) -> str:
    """Stable claim key for this character's one present per event run."""

    if str(definition.instance_id).casefold() != "e_chr_big_present_01":
        return ""
    event = _active_winter_event(viewer)
    if event is None:
        return ""
    run_id = (
        event.starts_at.isoformat()
        if event.starts_at is not None
        else f"event-{int(event.event_id)}"
    )
    return f"event-prop:christmas_2012:{run_id}:e_chr_big_present_01"


_ANNIVERSARY_GOLDEN_JACKPOT_REWARD_KEYS = (
    "pauldrons",
    "gold_squire",
    "celestial_dragon",
)
_ANNIVERSARY_GOLDEN_JACKPOT_SHOULDER_ITEMS = frozenset({
    "warrior_unique_shoulders_anniversary",
    "mage_unique_shoulders_anniversary",
    "ranger_unique_shoulders_anniversary",
    "dwarf_unique_shoulders_anniversary",
})


def _anniversary_event_claim_prefix(viewer: Session) -> str:
    """Shared per-character key prefix for the active Anniversary run."""

    catalog = getattr(viewer, "gameplay_event_catalog", None)
    if catalog is None:
        return ""
    now = datetime.now(timezone.utc)
    event = next((
        scheduled for scheduled in catalog.events
        if scheduled.template.resource_id.casefold() == "anniversary_event"
        and scheduled.active_at(now)
    ), None)
    if event is None:
        return ""
    run_id = (
        event.starts_at.isoformat()
        if event.starts_at is not None
        else f"event-{int(event.event_id)}"
    )
    return f"event-prop:anniversary_event:{run_id}:"


def _anniversary_golden_pinata_claim_key(
    viewer: Session, definition,
) -> str:
    """Per-character claim for one hub golden pinata during this run."""

    instance_id = str(getattr(definition, "instance_id", "") or "").casefold()
    template_id = str(getattr(definition, "template_id", "") or "").casefold()
    if not any(
        value.startswith("e_anniversary_golden_pinata")
        for value in (instance_id, template_id)
    ):
        return ""
    prefix = _anniversary_event_claim_prefix(viewer)
    if not prefix:
        return ""
    map_id = map_key(getattr(viewer, "gameplay_map", ""))
    return f"{prefix}{map_id}:{instance_id or template_id}"


def _anniversary_golden_jackpot_reward_key(item_id: str) -> str:
    """Map the three one-time Golden Piñata rewards to stable claim names."""

    template_id = str(item_id or "").casefold()
    if template_id in _ANNIVERSARY_GOLDEN_JACKPOT_SHOULDER_ITEMS:
        return "pauldrons"
    if template_id == "pet_meanie_squire_02_uncommon":
        return "gold_squire"
    if template_id == "costume_anniversary_dragon_blue_01":
        return "celestial_dragon"
    return ""


def _anniversary_golden_jackpot_outcome_key(outcome) -> str:
    """Find a one-time reward in a weighted jackpot outcome, if present."""

    for choice in outcome:
        item_ids = (
            choice.item_id,
            *choice.item_options,
            *(
                item_id
                for options in choice.item_options_by_class.values()
                for item_id in options
            ),
        )
        for item_id in item_ids:
            reward_key = _anniversary_golden_jackpot_reward_key(item_id)
            if reward_key:
                return reward_key
    return ""


def _anniversary_golden_jackpot_claim_key(
    viewer: Session, reward_key: str,
) -> str:
    prefix = _anniversary_event_claim_prefix(viewer)
    if not prefix or reward_key not in _ANNIVERSARY_GOLDEN_JACKPOT_REWARD_KEYS:
        return ""
    return f"{prefix}jackpot:{reward_key}"


def _anniversary_golden_pinata_history(viewer: Session):
    """Return this run's opened-hub count and already-earned jackpot trio."""

    prefix = _anniversary_event_claim_prefix(viewer)
    if not prefix:
        return 0, frozenset()
    with viewer.flow_lock:
        claims = dict(viewer.gameplay_timed_offer_purchases)
    opened_count = 0
    earned = set()
    for key, value in claims.items():
        if not value or not str(key).startswith(prefix):
            continue
        suffix = str(key)[len(prefix):]
        if suffix.startswith("jackpot:"):
            reward_key = suffix[len("jackpot:"):]
            if reward_key in _ANNIVERSARY_GOLDEN_JACKPOT_REWARD_KEYS:
                earned.add(reward_key)
        else:
            opened_count += 1
    return opened_count, frozenset(earned)


def _send_prop_info_entries(viewer: Session, pairs, *, label: str) -> None:
    """Send ``(state, operation)`` pairs as PropInfo records, 16 per command."""

    tick = _session_game_tick(viewer)
    entries = tuple(
        _prop_info_entry(state, game_tick=tick, operation=operation)
        for state, operation in pairs
    )
    for start in range(0, len(entries), 16):
        chunk = entries[start:start + 16]
        vicinity_packet, _ = encode_actors_enter_vicinity_batch(
            ActorsEnterVicinityBatch(
                ActorsEnterVicinity(tuple(entry.prop_id for entry in chunk)),
                actor_id=0,
                commands=(),
            )
        )
        CharacterService._send_world_loot_state_batch(
            viewer, vicinity_packet, len(vicinity_packet) * 8,
            label=f"{label}-actor-vicinity",
        )
        packet, packet_bits = encode_server_command_batch(
            (
                ServerCommand(
                    PROP_INFO_COMMAND,
                    PropInfo(chunk),
                    LOCAL_PLAYER_ACTOR_ID,
                ),
            ),
            include_terminator=True,
        )
        CharacterService._send_world_loot_state_batch(
            viewer, packet, packet_bits, label=label
        )


class MapEventService:
    """Signal evaluation and event-set transitions for one map instance."""





    def _schedule_monster_death_despawn(
            self, s: Session, combat, dispatches, viewers) -> None:
        """Schedule authored corpse cleanup and wilderness mob respawns."""

        runtime = getattr(s, "gameplay_map_event_runtime", None)
        scheduler = getattr(runtime, "scheduler", None)
        if runtime is None or scheduler is None or combat is None:
            return
        visible_viewers = tuple(
            viewer
            for viewer in viewers
            if viewer.gameplay_combat_state is combat
        )
        if not visible_viewers:
            return
        for resolution, _label, _loot in dispatches:
            if not resolution.killed:
                continue
            actor_id = int(resolution.target_actor_id)
            with combat.lock:
                monster = combat.monsters.get(actor_id)
                template_id = str(
                    getattr(monster, "template_id", "") or ""
                )
                respawn_profile = getattr(
                    combat, "monster_respawn_profiles", {},
                ).get(actor_id)
            timing = _monster_death_despawn_timing(
                str(combat.encounter.static_database_path), template_id,
            )
            death_duration = max(0.0, float(timing or 0.0))
            if respawn_profile is not None:
                self._schedule_wilderness_monster_respawn(
                    runtime, combat, actor_id, respawn_profile,
                    delay=max(
                        float(respawn_profile.delay_seconds),
                        death_duration + 0.05,
                    ),
                )
            if death_duration <= 0.0 and respawn_profile is None:
                continue
            interested = tuple(
                viewer
                for viewer in visible_viewers
                if actor_id in viewer.gameplay_spawned_monster_actor_ids
            )
            if not interested and respawn_profile is None:
                continue
            death_timer_delay = max(0.05, death_duration)
            with runtime.lock:
                timers = getattr(
                    runtime, "monster_despawn_timers", None,
                )
                if timers is None:
                    timers = {}
                    runtime.monster_despawn_timers = timers
                if actor_id in timers:
                    continue
                timer = scheduler.timer(
                    death_timer_delay,
                    self._begin_monster_despawn,
                    args=(
                        runtime, combat, actor_id,
                        tuple(float(value) for value in resolution.position),
                        interested,
                    ),
                )
                timers[actor_id] = timer
            timer.start()

    def _schedule_wilderness_monster_respawn(
            self, runtime, combat, actor_id: int,
            profile: MonsterRespawnProfile, *, delay: float) -> None:
        scheduler = getattr(runtime, "scheduler", None)
        if scheduler is None or float(profile.delay_seconds) <= 0.0:
            return
        with runtime.lock:
            timers = runtime.monster_respawn_timers
            if int(actor_id) in timers:
                return
            timer = scheduler.timer(
                max(0.05, float(delay)),
                self._respawn_wilderness_monster,
                args=(runtime, combat, int(actor_id)),
            )
            timers[int(actor_id)] = timer
        timer.start()

    def _respawn_wilderness_monster(
            self, runtime, combat, dead_actor_id: int) -> None:
        """Create a fresh actor in the authored mob's original spawn slot."""

        with runtime.transition_lock:
            if not self._map_event_runtime_is_live(runtime):
                return
            with runtime.lock:
                runtime.monster_respawn_timers.pop(
                    int(dead_actor_id), None,
                )
            with combat.lock:
                profile = getattr(
                    combat, "monster_respawn_profiles", {},
                ).get(int(dead_actor_id))
                if (
                    profile is None
                    or combat.monster_health.get(int(dead_actor_id), 0) > 0
                ):
                    return
                old_group = combat.group_for_actor(int(dead_actor_id))
                old_runtime = combat._runtime_definitions.get(
                    int(dead_actor_id)
                ) or combat.encounter.runtime_for_actor(int(dead_actor_id))
                original = None
                if old_group is not None:
                    original = next((
                        command.value
                        for command in old_group.spawn_batch.commands
                        if isinstance(command, NewMonsterServerCommand)
                        and int(command.value.actor_id) == int(dead_actor_id)
                    ), None)
                if original is None:
                    return
                new_actor_id, = combat.allocate_runtime_actor_ids(1)

            if int(profile.event_set_row) >= 0:
                with runtime.lock:
                    if int(profile.event_set_row) not in runtime.enabled_event_sets:
                        return
            sessions = self._map_event_sessions(runtime)
            server_tick = max((
                int(getattr(viewer, "gameplay_chase_server_tick", 0) or 0)
                for viewer in sessions
            ), default=0) & 0xFFFFFFFF
            monster = replace(
                original,
                actor_id=int(new_actor_id),
                field_c4=server_tick,
            )
            group = _spawn_group(
                combat.encounter.static_database_path,
                (monster,),
                use_monster_spawn_tick=True,
            )
            runtime_definition = replace(
                old_runtime, actor_id=int(new_actor_id),
            )
            ammo = combat.load_ammo_vulnerabilities(
                combat.encounter.static_database_path,
                group.spawn_batch.commands,
            )
            with combat.lock:
                # Event transitions and map teardown can race the content load.
                # Recheck the dead source and profile before registering a new
                # actor so a completed wave cannot leak a replacement mob.
                if (
                    combat.monster_health.get(int(dead_actor_id), 0) > 0
                    or combat.monster_respawn_profiles.get(
                        int(dead_actor_id)
                    ) != profile
                ):
                    return
                added = combat.add_runtime_monsters(
                    group, (runtime_definition,),
                    ammo_vulnerabilities=ammo,
                )
                if not added:
                    return
                combat.monster_respawn_profiles[int(new_actor_id)] = profile
            if int(profile.event_set_row) >= 0:
                with runtime.lock:
                    runtime.event_set_actor_ids.setdefault(
                        int(profile.event_set_row), set(),
                    ).add(int(new_actor_id))
            for viewer in sessions:
                self._announce_runtime_group(viewer, combat, group)
        _log(
            f"respawned wilderness monster {original.template_id!r} "
            f"on {runtime.map_id} as actor {new_actor_id}"
        )

    def _begin_monster_despawn(
            self, runtime, combat, actor_id, position, viewers) -> None:
        """Finish the dead monster lifecycle after its death clip."""

        if not self._map_event_runtime_is_live(runtime):
            return
        with runtime.lock:
            timers = getattr(runtime, "monster_despawn_timers", {})
            timers.pop(int(actor_id), None)
        with combat.lock:
            if combat.monster_health.get(int(actor_id), 0) > 0:
                return
            position = tuple(
                float(value)
                for value in combat.monster_positions.get(
                    int(actor_id), position,
                )
            )
        # DeathDuration already covers the death clip. A second Kill does
        # not select DespawnSequence: its animation_time is another corpse
        # lifetime, which leaves the finished death model visible longer.
        self._finish_monster_despawn(
            runtime, combat, int(actor_id), viewers,
        )

    def _finish_monster_despawn(
            self, runtime, combat, actor_id, viewers) -> None:
        """Remove actors after the authored monster death animation."""

        if not self._map_event_runtime_is_live(runtime):
            return
        packet, packet_bits = encode_discard_monster_batch((int(actor_id),))
        for viewer in viewers:
            if (
                viewer.connected
                and viewer.gameplay_combat_state is combat
                and getattr(viewer, "gameplay_map_event_runtime", None)
                is runtime
            ):
                with CharacterService._monster_publication_lock(viewer):
                    with viewer.flow_lock:
                        # A death timer keeps its original viewer snapshot,
                        # but the actor may have been culled before it fires.
                        published = int(actor_id) in getattr(
                            viewer, "gameplay_new_monster_sent_actor_ids", set()
                        )
                        viewer.gameplay_spawned_monster_actor_ids.discard(
                            int(actor_id)
                        )
                        viewer.gameplay_announced_monster_actor_ids.discard(
                            int(actor_id)
                        )
                        viewer.gameplay_requested_actor_ids.discard(
                            int(actor_id)
                        )
                        viewer.gameplay_delivered_monster_positions.pop(
                            int(actor_id), None
                        )
                        viewer.gameplay_monsters_spawned = bool(
                            viewer.gameplay_spawned_monster_actor_ids
                        )
                        CharacterService._forget_published_monsters(
                            viewer, (int(actor_id),),
                        )
                    if published:
                        CharacterService._send_world_loot_state_batch(
                            viewer, packet, packet_bits,
                            label="monster-death-discard",
                        )










    # ------------------------------------------------------------------
    # Runtime registry
    # ------------------------------------------------------------------

    def _map_event_registry(self) -> dict:
        registry = getattr(self, "gameplay_map_event_runtimes", None)
        if registry is None:
            registry = {}
            self.gameplay_map_event_runtimes = registry
        return registry

    def _attach_map_event_runtime(
            self, s: Session, *, map_id: str, initial_flags,
            monster_level, scaling_difficulty: int,
            fresh_instance: bool,
            boss_player_count: int = 1) -> MapEventRuntime | None:
        """Join the instance's runtime, or start one for a new instance."""

        try:
            content = load_map_event_content(self.static_database_path, map_id)
            catalog = load_map_signal_catalog(self.static_database_path)
        except Exception as exc:
            _log(
                f"content unavailable for {map_id!r}: "
                f"{type(exc).__name__}: {exc}"
            )
            with s.flow_lock:
                s.gameplay_map_event_runtime = None
                s.gameplay_trigger_volumes_inside = set()
                s.gameplay_trigger_volumes_last_position = None
            s.gameplay_quest_props_visible = set()
            s.gameplay_quest_prop_operations = {}
            return None
        key = CharacterService._gameplay_instance_key(s)
        filtered_initial_flags = CharacterService._quest_filter_character_portal_flags(
            self, s, initial_flags, map_id=map_id,
        )
        flags = active_local_map_event_flags(map_id, filtered_initial_flags)
        gate = _PARALLEL_WORLD_EXIT_BOSSES.get(map_key(map_id))
        if gate is not None:
            flags = flags - {gate[1]}

        with self.gameplay_world_lock:
            registry = self._map_event_registry()
            runtime = registry.get(key)
            # A private run's instance identity is allocated before player
            # initialization. Party members can therefore reach this point
            # together, while neither is presence-ready; ``fresh_instance``
            # is true for both even though they share the same run key. Never
            # replace an existing runtime for that identity, or the second
            # member resets the group's kill/re-entry state.
            has_private_instance = bool(
                getattr(s, "gameplay_instance_id", "")
            )
            if runtime is None or (
                fresh_instance and not has_private_instance
            ):
                runtime = MapEventRuntime(
                    content,
                    catalog,
                    instance_key=key,
                    initial_flags=flags,
                    anniversary_arena_region=(
                        _anniversary_arena_region_for_session(s, map_id)
                    ),
                    monster_level=monster_level,
                    scaling_difficulty=int(scaling_difficulty),
                    boss_player_count=max(
                        1, min(5, int(boss_player_count or 1))
                    ),
                )
                runtime.scheduler = s.gameplay_deadline_scheduler
                registry[key] = runtime
        with s.flow_lock:
            s.gameplay_map_event_runtime = runtime
            s.gameplay_trigger_volumes_inside = set()
            s.gameplay_trigger_volumes_last_position = None
            s.gameplay_quest_props_visible = set()
            s.gameplay_quest_prop_operations = {}
        return runtime

    def _map_event_runtime_is_live(self, runtime: MapEventRuntime) -> bool:
        with self.gameplay_world_lock:
            return self._map_event_registry().get(runtime.instance_key) is runtime

    def _map_event_sessions(self, runtime: MapEventRuntime) -> tuple[Session, ...]:
        """Every initialized session that shares ``runtime``."""

        return tuple(
            session
            for session in self._map_session_candidates(runtime.map_id)
            if (
                session.connected
                and session.gameplay_mode
                and session.gameplay_initialization_sent
                and session.gameplay_presence_ready
                and not session.gameplay_presence_departed
                and getattr(session, "gameplay_map_event_runtime", None) is runtime
            )
        )

    @staticmethod
    def _map_event_prop_info(s: Session) -> PropInfo | None:
        """The instance's published props, in the PropInfo shape."""

        runtime = getattr(s, "gameplay_map_event_runtime", None)
        if runtime is None:
            return None
        with runtime.lock:
            states_by_id = {
                state.definition.prop_id: state
                for state in runtime.published_props()
            }
            if map_key(runtime.map_id) == "pw205_helios_dun":
                # Retail gates these reusable stones behind a quest-phase
                # EventSet. They are ordinary map resources and must remain
                # present regardless of quest progress or which event fired.
                # Register all authored stone props into the runtime as well
                # as publishing them, so their actor ids remain interactable.
                for definition in runtime.content.props:
                    if not (
                        str(definition.instance_id).casefold().startswith(
                            "pw200_umbra_stone_"
                        )
                        and str(definition.loot_list_id).casefold()
                        in {"chest_umbra_stone_01", "chest_umbra_stone_02"}
                    ):
                        continue
                    state = runtime.props.get(definition.prop_id)
                    always_visible_definition = replace(
                        definition,
                        event_set_row=-1,
                        instance_guid=ZERO_GUID,
                    )
                    if state is None:
                        state = PropRuntimeState(always_visible_definition)
                    else:
                        state = PropRuntimeState(
                            always_visible_definition, state.state,
                        )
                    # Remove the EventSet link in the runtime copy so later
                    # map-event transitions cannot unpublish these persistent
                    # resources. A zero GUID asks the client to instantiate
                    # each prop at its authored map transform.
                    runtime.props[definition.prop_id] = state
                    states_by_id[definition.prop_id] = state
            states = tuple(states_by_id.values())
        states = tuple(
            state for state in states
            if prop_visible_to_player(state.definition, s)
        )
        states = tuple(_prop_state_for_viewer(s, state) for state in states)
        tick = _session_game_tick(s)
        prop_entries = CharacterService._quest_prop_entries(s, states)
        if map_key(runtime.map_id) in ELEMENTAL_SECRET_LAIR_MAP_IDS:
            chest_definitions = sorted(
                (
                    state.definition for state, _operation in prop_entries
                    if (
                        str(state.definition.key_id).casefold() == "lockpick"
                        or str(
                            state.definition.instance_id
                        ).casefold().startswith("ed_special_choose_a_chest_")
                    )
                ),
                key=lambda definition: definition.row_id,
            )
            summary = ", ".join(
                f"{definition.template_id}@"
                f"({definition.position[0]:.1f},{definition.position[2]:.1f})"
                for definition in chest_definitions
            ) or "none"
            _log(
                f"PropRequest Secret Lair side/lockpick chests on "
                f"{runtime.map_id}: {summary}"
            )
        return PropInfo(tuple(
            _prop_info_entry(state, game_tick=tick, operation=operation)
            for state, operation in prop_entries
        ))

    @staticmethod
    def _running_map_event_entries(
        self, s: Session,
    ) -> tuple[EventUpdateEntry, ...]:
        """EventUpdate entries for the instance's running map-local events."""

        runtime = getattr(s, "gameplay_map_event_runtime", None)
        if runtime is None:
            return ()
        with runtime.lock:
            definitions = runtime.running_definitions()
        visible_flags = CharacterService._quest_filter_character_portal_flags(
            self, s, (definition.key for definition in definitions),
            map_id=runtime.map_id,
        )
        definitions = tuple(
            definition for definition in definitions
            if definition.key.casefold() in visible_flags
        )
        # Retail sends every map-local entry with event id 0; the client
        # matches map-local events by name.
        return tuple(
            EventUpdateEntry(
                event_id=0,
                event_name=definition.event_id,
                flags=(True, True, False, False),
                starts_at=None,
                ends_at=None,
                tags=(),
            )
            for definition in definitions
        )

    @staticmethod
    def _map_event_encounter_fallback(
            static_database_path, map_id: str, *, scaling_difficulty: int = 0,
            boss_player_count: int = 1):
        """A player-only encounter for maps whose monsters all come from events."""

        try:
            content = load_map_event_content(static_database_path, map_id)
        except Exception:
            return None
        if (
            not content.spawn_rows
            and map_key(map_id) != "pw208_lost_woods_flute_dun"
        ):
            return None
        # Artaya's Clearing has a quest demon wave controlled by map events,
        # but the extracted map database contains no gated monster rows. It
        # still needs an empty combat world so quest-controlled fallback
        # spawns can be materialized after PlayerReady.
        return replace(
            load_local_player_only_encounter(static_database_path, map_id),
            scaling_difficulty=max(0, int(scaling_difficulty)),
            boss_player_count=max(1, min(5, int(boss_player_count or 1))),
        )

    # ------------------------------------------------------------------
    # Signal evaluation
    # ------------------------------------------------------------------

    def _fire_map_signal(
            self, s: Session, event_type: str, params, *, signal_ids=None,
    ) -> None:
        """Evaluate every server signal rule of ``event_type`` for ``s``."""

        runtime = getattr(s, "gameplay_map_event_runtime", None)
        if runtime is None:
            return
        self._flush_due_map_event_starts(runtime)
        kind = str(event_type).casefold()
        if kind == "playerenteredmap":
            mortis = mortis_arena(self, runtime)
            if mortis is not None:
                mortis.resume()
        character = s.gameplay_character
        class_name = (
            CLASS_NAMES.get(int(getattr(character, "class_id", -1)), "")
            if character is not None else ""
        )
        player_level = max(1, int(getattr(character, "level", 1) or 1))
        present_templates: frozenset[str] = frozenset()
        alive_templates: frozenset[str] = frozenset()
        dead_fraction = 0.0
        if kind in ("monsterseliminated", "monsterseliminatedpercentage",
                    "playerkilledmonster"):
            combat = s.gameplay_combat_state
            if combat is not None:
                with combat.lock:
                    present, alive = combat.monster_template_counts()
                present_templates = frozenset(present)
                alive_templates = frozenset(alive)
                total = sum(present.values())
                if total:
                    dead_fraction = 1.0 - sum(alive.values()) / total
        quests_accepted, quests_solved, tasks_done = (
            CharacterService._quest_signal_facts(self, s)
        )
        if kind == "playerhittrigger":
            CharacterService._quest_on_triggers(self, s, params)
        with s.flow_lock:
            unlocked_maps = gate_unlocked_maps(
                self.static_database_path, s.gameplay_unlocked_maps,
                admin_all_maps=s.gameplay_admin_all_maps,
            )
        if kind == "playerenteredmap":
            # A map instance can outlive the session that first entered it.
            # Restore any quest-gated exits for this character from the same
            # authored signal conditions used by map initialization.
            self._reveal_durable_exit_events(s, runtime)
            # Ashen Plains' Varnok exit is authored behind a client-only
            # trigger gated by ce2025-main-quest-11. The optional "World of
            # Varnok" chain can independently direct the player to that boss.
            # Make the authored local event authoritative whenever either
            # boss objective is active, including map re-entry and acceptance
            # while already in Ashen Plains.
            if map_key(runtime.map_id) == "ce202504":
                quest_log = getattr(s, "gameplay_quest_log", {}) or {}
                boss_quest_active = any(
                    str(quest_id).casefold() in {
                        "ce2025-main-quest-12",
                        "ce2025-side-quest-16",
                    }
                    and progress.state == QUEST_STATE_ACCEPTED
                    for quest_id, progress in quest_log.items()
                )
                if boss_quest_active:
                    varnok_event = runtime.catalog.event(
                        "ce_2025_varnok_tower_open_client",
                    )
                    if (
                        varnok_event is not None
                        and varnok_event.applies_to(runtime.map_id)
                    ):
                        with runtime.lock:
                            already_active = varnok_event.key in runtime.active_flags()
                        if not already_active:
                            self._start_map_local_event(runtime, varnok_event)
                        _log(
                            "ensured Varnok tower entrance for active boss quest "
                            f"on {runtime.map_id}"
                        )
            # The reusable Telepolos Umbra Stones share an EventSet with the
            # Hero of Light quest phase that hides them. That client-only
            # activation has no authored end signal, so a shared map instance
            # can retain it after the quest is turned in. Clear the stale
            # phase before evaluating the solved-quest deactivation signal.
            if (
                map_key(runtime.map_id) == "pw205_helios_dun"
                and "pw205-the-hero-of-light-02-n" in quests_solved
            ):
                definition = runtime.catalog.event(
                    "pw205_the_hero_of_light_02_activate_umbra_stones"
                )
                if definition is not None:
                    self._stop_map_local_event(runtime, definition)
        with runtime.lock:
            running = runtime.active_flags()
        context = SignalContext(
            map_id=runtime.map_id,
            params=frozenset(str(value).casefold() for value in params),
            running_events=running,
            player_level=player_level,
            class_name=class_name,
            player_count=max(1, len(self._map_event_sessions(runtime))),
            present_templates=present_templates,
            alive_templates=alive_templates,
            dead_fraction=dead_fraction,
            quests_accepted=quests_accepted,
            quests_solved=quests_solved,
            tasks_done=tasks_done,
            unlocked_maps=unlocked_maps,
        )
        if kind == "playerkilledmonster":
            self._reveal_a_mighty_threat_chest_on_kill(
                s, runtime, context.params,
            )
        rules = runtime.catalog.evaluate(kind, context)
        if signal_ids is not None:
            wanted_signals = frozenset(
                str(value).casefold() for value in signal_ids
            )
            rules = tuple(
                rule for rule in rules
                if rule.signal_id.casefold() in wanted_signals
            )
        if map_key(runtime.map_id) == _ANNIVERSARY_ARENA_MAP:
            with runtime.lock:
                selected_region = runtime.anniversary_arena_region or "random"
                run_completed = runtime.run_completed
            filtered_rules = tuple(
                rule for rule in rules
                if (
                    not run_completed
                    or not str(rule.signal_id).casefold().startswith(
                        "e_anniversary_arena_",
                    )
                )
                and (
                    not (signal_region := _anniversary_arena_signal_region(
                        rule.signal_id,
                    )) or signal_region == selected_region
                )
            )
            if len(filtered_rules) != len(rules):
                _log(
                    f"filtered Anniversary arena signals for variant "
                    f"{selected_region!r} on {runtime.map_id}"
                )
            rules = filtered_rules
        if (
            kind == "playerkilledmonster"
            and map_key(runtime.map_id) in _PARALLEL_WORLD_BOSS_REWARD_CHESTS
        ):
            # This global boss rule opens the Circus of Horrors reward chest
            # event for every ``boss_grimmag`` kill. Parallel World arenas
            # already publish their own difficulty-selected ``pw_run_lootchest``;
            # starting the generic event stacks a second chest on top of it.
            duplicate_boss_chest_signal = "e_bos_02_chests_01_start_signal"
            if any(
                rule.signal_id.casefold() == duplicate_boss_chest_signal
                for rule in rules
            ):
                _log(
                    "suppressed generic boss reward chest signal on "
                    f"Parallel World arena {runtime.map_id}"
                )
            rules = tuple(
                rule for rule in rules
                if rule.signal_id.casefold() != duplicate_boss_chest_signal
            )
        if (
            kind == "playerenteredmap"
            and map_key(runtime.map_id) == "g0004_corrupted_jungle_01_pve"
            and (
                map_key("g0008_altar_01_boss") in unlocked_maps
                or "g0004-artifactofdeath-01-n" in quests_solved
            )
        ):
            # This authored signal reopens the key-gated Alliance Hall exit
            # after the player has already used it. That exit overlaps the
            # ordinary boss gate, so keep the latter as the sole portal once
            # the boss room has been discovered.
            rules = tuple(
                rule for rule in rules
                if rule.signal_id.casefold()
                != "g0004_activatebarrier_signal"
            )
        if map_key(runtime.map_id) == "pw214_mortis_boss":
            # The legacy selector names obsolete starter variants and can
            # clear after only the archers die. Count the actual wave actors.
            rules = tuple(rule for rule in rules if rule.signal_id.casefold()
                          != "boss_mortis_mounted_spawn_start_signal")
        # The sixth Hunt for a Legend quest still uses the sandhills authored
        # for quest 05. Its map-entry signal is guarded by quest 05 being
        # accepted, so players who have already turned in that step never
        # activate the EventSet containing the quest 06 sandhill props.
        # Keep that authored phase available while its follow-up quest is
        # active, without changing the quest data or its progression.
        sandhill_signal = (
            "h0004_hunt_for_a_legend_05_activate_sandhills_start_signal"
        )
        if (
            kind == "playerenteredmap"
            and map_key(runtime.map_id) == "h0004_temple_dun"
            and "h0001-hunt-for-a-legend-06-n" in quests_accepted
            and not any(rule.signal_id.casefold() == sandhill_signal for rule in rules)
        ):
            _log(
                "starting the Hunt for a Legend sandhill phase for the active "
                "quest 06 on h0004_temple_dun"
            )
            self._emit_map_signal(s, runtime, sandhill_signal)
        tidal_entry_signal = "k0003_entry_loi_start_signal"
        if (
            kind == "playerenteredmap"
            and map_key(runtime.map_id) == "k0002_greylingforest"
            and "k0001-what-lies-within" in quests_accepted
            and not any(
                rule.signal_id.casefold() == tidal_entry_signal
                for rule in rules
            )
        ):
            # The authored Tidal Wildwood door only listens for the unrelated
            # An Old Curse quest. What Lies Within also sends players there;
            # let its accepted quest start the same entry-door event.
            door_rule = runtime.catalog.rule(tidal_entry_signal)
            if door_rule is not None:
                rules = (*rules, door_rule)
        if not rules:
            if kind in {"playerenteredmap", "playerendquesttask"}:
                self._ensure_pw209_kinza_leader(s, runtime)
                self._ensure_pw207_sunlairs_notes_mob(s, runtime)
                self._ensure_pw209_sultans_enforcer02_mobs(s, runtime)
                self._ensure_pw209_slade_throne_room(s, runtime)
                self._ensure_pw000_senbu_boss(s, runtime)
            return
        for rule in rules:
            if rule.event_type in (
                "monsterseliminatedpercentage",
                "playerkillmonstergetscore",
            ):
                with runtime.lock:
                    if rule.signal_id in runtime.fired_once:
                        continue
                    runtime.fired_once.add(rule.signal_id)
            _log(
                f"{event_type} {sorted(context.params)!r} on "
                f"{runtime.map_id} fired signal {rule.signal_id!r}"
            )
            self._emit_map_signal(s, runtime, rule.signal_id)
        if kind in {"playerenteredmap", "playerendquesttask"}:
            self._ensure_pw209_kinza_leader(s, runtime)
            self._ensure_pw207_sunlairs_notes_mob(s, runtime)
            self._ensure_pw209_sultans_enforcer02_mobs(s, runtime)
            self._ensure_pw209_slade_throne_room(s, runtime)
            self._ensure_pw000_senbu_boss(s, runtime)

    def _reveal_a_mighty_threat_chest_on_kill(
            self, s: Session, runtime: MapEventRuntime,
            killed_templates: frozenset[str],
    ) -> None:
        """Publish the selected Sentinel/Goblin chest when its actor dies.

        Retail's map-local fast-travel event also reveals this prop, but the
        exported event signal is not consistent across all regional Sentinel
        and treasure-monster templates. Publish the authored chest directly
        from the authoritative kill callback as a reliable fallback.
        """

        if not runtime.content.a_mighty_threat_candidate_templates(
            runtime.catalog,
        ):
            return
        with runtime.lock:
            selected = runtime.scaling_dungeon_sentinel_spawn
            if (
                selected is None
                or str(selected[1]).casefold() not in killed_templates
                or runtime.a_mighty_threat_chest_revealed
            ):
                return
            chest_sets = frozenset(
                int(prop.event_set_row)
                for prop in runtime.content.props
                if "sentinel_lootchest_" in (
                    f"{prop.instance_id} {prop.template_id}"
                ).casefold()
                and int(prop.event_set_row) >= 0
            )
            if not chest_sets:
                return
        sessions = self._map_event_sessions(runtime)
        if s not in sessions:
            sessions = (*sessions, s)
        combat = self._map_event_combat_state(sessions)
        death_position = None
        if combat is not None:
            with combat.lock:
                dead_sentinels = tuple(
                    combat.monster_positions.get(int(actor_id), monster.position)
                    for actor_id, monster in combat.monsters.items()
                    if str(monster.template_id).casefold()
                    == str(selected[1]).casefold()
                    and int(combat.monster_health.get(actor_id, 0)) <= 0
                )
            if dead_sentinels:
                death_position = tuple(float(axis) for axis in dead_sentinels[0])
        with runtime.lock:
            if runtime.a_mighty_threat_chest_revealed:
                return
            runtime.a_mighty_threat_chest_revealed = True
            if death_position is not None:
                runtime.a_mighty_threat_position = death_position
        self._publish_event_props(runtime, sessions, chest_sets)
        _log(
            f"A Mighty Threat revealed its chest on {runtime.map_id} after "
            f"{selected[1]!r} died at "
            f"{death_position if death_position is not None else 'authored spawn'}; "
            f"event sets={tuple(sorted(chest_sets))}"
        )

    def _ensure_pw209_kinza_leader(self, s: Session, runtime) -> None:
        """Keep the Kinza route leader visible for its active kill objective."""

        if map_key(runtime.map_id) != "pw207_chamber_dun":
            return
        accepted, _solved, tasks_done = CharacterService._quest_signal_facts(
            self, s,
        )
        quest_id = "pw209-way-to-kinza-01-n"
        clear_task = f"{quest_id}:pw209-way-to-kinza-01-clear-01"
        kill_task = f"{quest_id}:pw209-way-to-kinza-01-kill-01"
        if (
            quest_id not in accepted
            or clear_task not in tasks_done
            or kill_task in tasks_done
        ):
            return
        definition = runtime.catalog.event(
            "pw209_way_to_kinza_01_spawn_leader",
        )
        if definition is None:
            _log(
                "Kinza route leader event is missing on pw207_chamber_dun"
            )
            return
        with runtime.lock:
            active = definition.key in runtime.running
            pending = definition.key in runtime.pending_start_tokens
        if not active and pending:
            return
        if not active:
            _log(
                "reconciling the active Kinza route kill task by starting its "
                "leader event on pw207_chamber_dun"
            )
            self._start_map_local_event(runtime, definition)
            return
        event_sets = tuple(sorted({
            int(value.row)
            for value in runtime.content.event_sets_for(definition.key)
        }))
        if not event_sets:
            _log(
                "Kinza route leader event has no spawn EventSet on "
                "pw207_chamber_dun"
            )
            return
        sessions = self._map_event_sessions(runtime)
        if s not in sessions:
            sessions = (*sessions, s)
        self._spawn_event_monsters(runtime, sessions, event_sets)

    def _ensure_pw207_sunlairs_notes_mob(self, s: Session, runtime) -> None:
        """Replay or restore the one-off demon for Sunlair's Notes page 01."""

        if map_key(runtime.map_id) != "pw207_chamber_dun":
            return
        accepted, _solved, tasks_done = CharacterService._quest_signal_facts(
            self, s,
        )
        quest_id = "pw207-sunlairs-notes-01-n"
        task = f"{quest_id}:pw207-sunlairs-notes-01-collect-01"
        if quest_id not in accepted or task in tasks_done:
            return
        template_id = "pw207_normal_demon_damage_dealer_quest_01"
        map_path = map_database_path(self.static_database_path, runtime.map_id)
        try:
            with closing(connect_with_legacy_maps(
                f"file:{map_path.as_posix()}?mode=ro", uri=True,
            )) as database:
                row = database.execute(
                    """
                    SELECT rowid, Transform
                    FROM _Instance_SpawnPoint
                    WHERE lower(COALESCE(Id, ''))=?
                       OR lower(COALESCE(_ID, ''))=?
                    ORDER BY CASE WHEN COALESCE(EventSetRow, -1)=-1 THEN 0 ELSE 1 END,
                             rowid
                    LIMIT 1
                    """,
                    (template_id, template_id),
                ).fetchone()
        except (OSError, sqlite3.Error) as exc:
            _log(
                f"cannot read Sunlair's Notes spawn point: "
                f"{type(exc).__name__}: {exc}"
            )
            return
        if row is None:
            _log(
                f"Sunlair's Notes spawn point for {template_id!r} is missing"
            )
            return
        try:
            matrix = struct.unpack("<16f", bytes(row[1]))
            position = tuple(float(matrix[index]) for index in (12, 13, 14))
        except (TypeError, ValueError, struct.error) as exc:
            _log(
                f"Sunlair's Notes spawn point has invalid transform: {exc}"
            )
            return
        sessions = self._map_event_sessions(runtime)
        if s not in sessions:
            sessions = (*sessions, s)
        self._spawn_event_monsters(
            runtime,
            sessions,
            (),
            extra_rows=(GatedSpawnRow(
                -1_700_000 - int(row[0]), -1, template_id, position,
            ),),
        )

    def _ensure_pw209_sultans_enforcer02_mobs(
            self, s: Session, runtime: MapEventRuntime,
    ) -> None:
        """Spawn the four missing demons for the active Anbir clear objective."""

        if map_key(runtime.map_id) != "pw209_kinza_dun":
            return
        quest_id = "pw209-the-sultans-enforcers-02-n"
        quest = CharacterService._quest_catalog(self).quest(quest_id)
        progress = next((
            state
            for key, state in (
                getattr(s, "gameplay_quest_log", None) or {}
            ).items()
            if str(key).casefold() == quest_id
        ), None)
        clear_task_active = bool(
            quest is not None
            and progress is not None
            and progress.state == QUEST_STATE_ACCEPTED
            and any(
                task.title.casefold()
                == "pw209-the-sultans-enforcers-02-clear-01"
                and any(
                    event.kind.casefold() == "regioncleared"
                    and event.value.casefold()
                    == "pw209-the-sultans-enforcers-02-n.s_"
                    "pw209-the-sultans-enforcers-02-clear-01clearregion"
                    for event in task.events
                )
                for task in active_tasks(quest, progress)
            )
        )
        if not clear_task_active:
            return

        marker = "pw209_sultans_enforcer_02_mobs_materialized"
        with runtime.lock:
            if marker in runtime.fired_once:
                return
            runtime.fired_once.add(marker)

        templates = (
            "pw209_normal_demon_fat_01_q_sultans_enforcer_02",
            "pw209_normal_demon_skinny_01_q_sultans_enforcer_02",
            "pw209_normal_demon_damage_dealer_01_q_sultans_enforcer_02",
            "pw209_normal_demon_tank_01_q_sultans_enforcer_02",
        )
        # Anbir is authored at (45, 0, -3). These grounded locations surround
        # him and remain clear of his collision capsule.
        positions = (
            (35.0, 0.0, -3.0),
            (45.0, 0.0, -12.0),
            (53.0, 0.0, -3.0),
            (45.0, 0.0, 5.0),
        )
        spawn_rows = []
        for index, (template, position) in enumerate(
            zip(templates, positions, strict=True),
        ):
            if _load_runtime_definition(
                self.static_database_path, template, 0,
            ) is None:
                _log(
                    f"Kinza Enforcer 02 template {template!r} has no "
                    "runtime definition"
                )
                continue
            spawn_rows.append(GatedSpawnRow(
                -2_400_000 - index, -1, template, position,
            ))
        sessions = self._map_event_sessions(runtime)
        if s not in sessions:
            sessions = (*sessions, s)
        combat = self._map_event_combat_state(sessions)
        if combat is None:
            _log("cannot ensure Kinza Enforcer 02 demons: no combat state")
            with runtime.lock:
                runtime.fired_once.discard(marker)
            return
        if spawn_rows:
            self._spawn_event_monsters(
                runtime, sessions, (), extra_rows=tuple(spawn_rows),
            )
        _log(
            f"ensured {len(spawn_rows)} quest demon(s) around Anbir for "
            "pw209-the-sultans-enforcers-02-clear-01"
        )

    def _ensure_pw209_slade_throne_room(
            self, s: Session, runtime: MapEventRuntime,
    ) -> None:
        """Reconcile the open-door and Slade spawns for the final Kinza quest."""

        if map_key(runtime.map_id) != "pw209_kinza_dun":
            return
        quest_id = "pw209-slades-final-chapter-01-n"
        quest = CharacterService._quest_catalog(self).quest(quest_id)
        progress = next((
            state
            for key, state in (
                getattr(s, "gameplay_quest_log", None) or {}
            ).items()
            if str(key).casefold() == quest_id
        ), None)
        slade_task_active = bool(
            quest is not None
            and progress is not None
            and progress.state == QUEST_STATE_ACCEPTED
            and any(
                task.title.casefold()
                == "pw209-slades-final-chapter-01-kill-02"
                for task in active_tasks(quest, progress)
            )
        )
        if not slade_task_active:
            return

        sessions = self._map_event_sessions(runtime)
        if s not in sessions:
            sessions = (*sessions, s)
        for event_id in (
            "pw209_slades_final_chapter_01_open_throne_room",
            "pw209_slades_final_chapter_01_spawn_slade",
        ):
            definition = runtime.catalog.event(event_id)
            if definition is None or not definition.applies_to(runtime.map_id):
                _log(f"Kinza throne-room event {event_id!r} is unavailable")
                continue
            with runtime.lock:
                active = definition.key in runtime.running
                pending = definition.key in runtime.pending_start_tokens
            if not active and not pending:
                _log(
                    f"reconciling {event_id} for the active Slade kill task"
                )
                self._start_map_local_event(runtime, definition)
                with runtime.lock:
                    active = definition.key in runtime.running
            if event_id.endswith("spawn_slade") and active:
                event_sets = tuple(sorted({
                    int(value.row)
                    for value in runtime.content.event_sets_for(definition.key)
                    if int(value.row) in runtime.enabled_event_sets
                }))
                if event_sets:
                    self._spawn_event_monsters(runtime, sessions, event_sets)

    def _ensure_pw000_senbu_boss(
            self, s: Session, runtime: MapEventRuntime,
    ) -> None:
        """Restore Senbu's event spawn while its quest kill task is active."""

        if map_key(runtime.map_id) != "g0017_templecity_md_04":
            return
        quest_id = "pw000-introduction-01-n"
        quest = CharacterService._quest_catalog(self).quest(quest_id)
        progress = next((
            state
            for key, state in (
                getattr(s, "gameplay_quest_log", None) or {}
            ).items()
            if str(key).casefold() == quest_id
        ), None)
        senbu_task_active = bool(
            quest is not None
            and progress is not None
            and progress.state == QUEST_STATE_ACCEPTED
            and any(
                task.title.casefold() == "pw000-introduction-01-kill-02"
                for task in active_tasks(quest, progress)
            )
        )
        if not senbu_task_active:
            return

        event_id = "g0017_spawn_boss"
        definition = runtime.catalog.event(event_id)
        sessions = self._map_event_sessions(runtime)
        if s not in sessions:
            sessions = (*sessions, s)
        if definition is not None and definition.applies_to(runtime.map_id):
            with runtime.lock:
                active = definition.key in runtime.running
                pending = definition.key in runtime.pending_start_tokens
            if not active and not pending:
                _log(
                    "reconciling g0017_spawn_boss for the active Senbu kill task"
                )
                self._start_map_local_event(runtime, definition)
        else:
            _log(f"Panoltiaco Senbu event {event_id!r} is unavailable")

        # The authored spawn can be missed if the event flags were not restored
        # for this instance. Use its map-authored spawn rows directly while the
        # quest target is active; _spawn_event_monsters is idempotent and still
        # associates the live boss with the correct event set.
        event_sets = tuple(
            int(value.row)
            for value in runtime.content.event_sets_for(event_id)
        )
        spawn_rows = runtime.content.spawn_rows_for_sets(event_sets)
        if spawn_rows:
            self._spawn_event_monsters(
                runtime, sessions, (), extra_rows=spawn_rows,
            )
        else:
            _log("Panoltiaco Senbu spawn point is missing from map content")

    def _emit_map_signal(self, s: Session, runtime: MapEventRuntime,
                         signal_id: str) -> None:
        catalog = runtime.catalog
        key = str(signal_id).casefold()
        if (
            map_key(runtime.map_id) == "pw001_grimmagstone_01_dun"
            and key in {
                "pw001_spawn_exit_signal",
                "pw001_spawn_exit_signal_b",
            }
        ):
            # Client-side kill/quest signals can otherwise activate the exit
            # event before Raazghul is defeated. The authoritative boss-kill
            # path starts it directly after validating the killed template.
            _log(f"ignored non-authoritative Grimmagstone exit signal {key!r}")
            return

        signal_keys = [key]
        if (
            map_key(runtime.map_id) == "e_dra_03_dun_dojo_01"
            and key == "close_map_e_dra_03_dun_dojo_01"
        ):
            # The DB4 CLOSE_MAP signal is bound to interacting with the Dojo
            # gong. Keep this challenge instance alive so its timed waves and
            # reward chest remain playable after the 80-kill gate.
            _log("ignored the Dojo gong's CLOSE_MAP signal")
            return
        if (
            map_key(runtime.map_id) == "e_dra_03_dun_mystranight_01"
            and key == "close_map_e_dra_03_dun_mystranight_01"
        ):
            quest_id = "e-dra-03-challenge-mystras-chest-01-n"
            with s.flow_lock:
                progress = next((
                    value for quest_key, value in
                    (getattr(s, "gameplay_quest_log", None) or {}).items()
                    if str(quest_key).casefold() == quest_id
                ), None)
                objective_pending = bool(
                    progress is not None
                    and progress.state == QUEST_STATE_ACCEPTED
                    and not progress.task_finished(0)
                )
            if objective_pending:
                # The stock percentage signal closes Mystra after its local
                # encounter pool clears, even though that pool contains fewer
                # quest-valid actors than the authored 550-kill objective.
                # Keep the map open and add a DB4-positioned quest wave.
                self._ensure_dragon_mystra_kill_wave(
                    s, runtime, force=True,
                )
                _log(
                    "ignored Mystra CLOSE_MAP while its 550-kill task is "
                    "incomplete; ensured a replacement quest wave"
                )
                return
        with runtime.lock:
            runtime.signal_log.append((time.time(), key))
        for event_signal in signal_keys:
            for event_key in catalog.events_by_end_signal.get(event_signal, ()):
                definition = catalog.event(event_key)
                if definition is not None and definition.applies_to(runtime.map_id):
                    self._stop_map_local_event(runtime, definition)
            for event_key in catalog.events_by_start_signal.get(event_signal, ()):
                definition = catalog.event(event_key)
                if definition is not None and definition.applies_to(runtime.map_id):
                    self._schedule_map_local_event_start(runtime, definition)
        CharacterService._quest_on_signal(self, s, signal_id)



    @staticmethod
    def _dragon_dojo_kill_objective_complete(s: Session) -> bool:
        quest_id = "e-dra-03-challenge-dojo-chest-01-n"
        with s.flow_lock:
            progress = next((
                value for key, value in
                (getattr(s, "gameplay_quest_log", None) or {}).items()
                if str(key).casefold() == quest_id
            ), None)
            ready = bool(
                progress is not None
                and progress.state == QUEST_STATE_ACCEPTED
                and progress.task_finished(0)
            )
        return ready

    def _ensure_dragon_dojo_waves_after_task(
            self, s: Session, runtime: MapEventRuntime,
    ) -> None:
        """Start the authored gong sequence after its 80-kill objective."""

        if (
            map_key(runtime.map_id) != "e_dra_03_dun_dojo_01"
            or not self._dragon_dojo_kill_objective_complete(s)
        ):
            return
        with runtime.lock:
            if (
                runtime.dojo_wave_sequence_started
                or runtime.dojo_wave_controller_starting
            ):
                return
        gong = next((
            prop for prop in runtime.content.props
            if str(prop.template_id).casefold() == "e_dra_03_dojo_gong_01"
        ), None)
        if gong is None:
            _log(f"Dojo gong prop is missing on {runtime.map_id}")
            return
        # Reuse the server's StateObject MonsterId/SpawnPoint binding. It
        # creates the one-second controller, whose DB4 incident effects start
        # all 16 waves at their authored delays.
        self._spawn_dragon_event_state_object_monster(s, runtime, gong)

    def _ensure_dragon_mystra_kill_wave(
            self, s: Session, runtime: MapEventRuntime, *, force=False,
    ) -> None:
        """Refill Mystra with DB4-positioned mobs until its 550-kill task ends."""

        if map_key(runtime.map_id) != "e_dra_03_dun_mystranight_01":
            return
        quest_id = "e-dra-03-challenge-mystras-chest-01-n"
        quest = self._quest_catalog().quest(quest_id)
        if quest is None or not quest.tasks:
            _log(f"Mystra 550-kill quest definition is missing: {quest_id!r}")
            return
        task = quest.tasks[0]
        with s.flow_lock:
            progress = next((
                value for key, value in
                (getattr(s, "gameplay_quest_log", None) or {}).items()
                if str(key).casefold() == quest_id
            ), None)
            if (
                progress is None
                or progress.state != QUEST_STATE_ACCEPTED
                or progress.task_finished(task.index)
                or task.is_done(progress.tokens)
            ):
                return
            current = task.counter(progress.tokens)
            remaining = max(0, int(task.target) - int(current))
        if remaining <= 0:
            return

        combat = getattr(s, "gameplay_combat_state", None)
        encounter = getattr(s, "gameplay_monster_encounter", None)
        if combat is None or encounter is None:
            return
        with combat.lock:
            _present, alive = combat.monster_template_counts()
            live_quest_mobs = sum(
                int(alive.get(template, 0))
                for template in _DRAGAN_MYSTRA_QUEST_KILL_TEMPLATES
            )
            live_wave_mobs_before = sum(
                int(alive.get(template, 0))
                for template in _DRAGAN_MYSTRA_KILL_WAVE_TEMPLATE_SET
            )
        if live_quest_mobs and not force:
            return

        # The encounter builder already projected these positions onto the
        # map's DB4 density volumes and collision floor. Reuse those cleared
        # homes, sorted around the player's current position, instead of
        # guessing coordinates or moving mobs onto another map layer.
        candidate_positions = []
        seen_positions = set()
        for command in encounter.spawn_batch.commands:
            if not isinstance(command, NewMonsterServerCommand):
                continue
            monster = command.value
            if str(monster.template_id).casefold() not in (
                _DRAGAN_MYSTRA_KILL_WAVE_TEMPLATE_SET
            ):
                continue
            position = tuple(float(value) for value in monster.position[:3])
            key = tuple(round(value, 2) for value in position)
            if key in seen_positions or not all(math.isfinite(value) for value in position):
                continue
            seen_positions.add(key)
            candidate_positions.append(position)
        if not candidate_positions:
            _log("Mystra has no reusable DB4 positions for its 550-kill waves")
            return

        center = None
        move = getattr(s, "gameplay_last_move", None)
        if move is not None:
            try:
                center = encounter.coordinate_frame.wire_to_world(
                    tuple(float(value) for value in move.relative_position)
                )
            except (AttributeError, TypeError, ValueError):
                center = None
        if center is not None:
            candidate_positions.sort(key=lambda position: math.dist(position, center))

        with runtime.lock:
            if runtime.mystra_kill_wave_starting:
                return
            if runtime.mystra_kill_wave_last_progress == int(current):
                return
            runtime.mystra_kill_wave_starting = True
            wave_index = runtime.mystra_kill_wave_count + 1
        rows = tuple(
            GatedSpawnRow(
                -6_000_000 - wave_index * 1_000 - index,
                -1,
                _DRAGAN_MYSTRA_KILL_WAVE_TEMPLATES[
                    (index + wave_index) % len(
                        _DRAGAN_MYSTRA_KILL_WAVE_TEMPLATES
                    )
                ],
                candidate_positions[index % len(candidate_positions)],
            )
            for index in range(min(
                remaining, _DRAGAN_MYSTRA_KILL_WAVE_SIZE,
            ))
        )
        sessions = self._map_event_sessions(runtime)
        if s not in sessions:
            sessions = (*sessions, s)
        try:
            self._spawn_event_monsters(
                runtime, sessions, (), extra_rows=rows,
            )
            with combat.lock:
                _present_after, alive_after = combat.monster_template_counts()
                spawned = max(
                    0,
                    sum(
                        int(alive_after.get(template, 0))
                        for template in _DRAGAN_MYSTRA_KILL_WAVE_TEMPLATE_SET
                    ) - live_wave_mobs_before,
                )
            if spawned:
                with runtime.lock:
                    runtime.mystra_kill_wave_count = wave_index
                    runtime.mystra_kill_wave_last_progress = int(current)
                _log(
                    f"Mystra DB4 fallback wave {wave_index} spawned "
                    f"{spawned} "
                    f"quest mobs at progress {current}/{task.target}"
                )
            else:
                _log(f"Mystra DB4 fallback wave {wave_index} produced no actors")
        except Exception as exc:
            _log(
                f"Mystra DB4 fallback wave {wave_index} failed: "
                f"{type(exc).__name__}: {exc}"
            )
        finally:
            with runtime.lock:
                runtime.mystra_kill_wave_starting = False

    def _ensure_dragon_wildforest_fire_wave(
            self, s: Session, runtime: MapEventRuntime | None,
            killed_templates: frozenset[str],
    ) -> None:
        """Reliably activate each Fire Brute wave after its minion group dies."""

        if (
            runtime is None
            or map_key(runtime.map_id) != "e_dra_03_dun_wildforestnight_01"
        ):
            return
        combat = getattr(s, "gameplay_combat_state", None)
        if combat is None:
            return
        with combat.lock:
            _present, alive = combat.monster_template_counts()
        for index in range(1, 6):
            source = f"e_dra_03_wildforest_fire_minion_{index:02d}"
            if source not in killed_templates or alive.get(source, 0):
                continue
            event_id = (
                "e_dra_03_wildforestnight_spawn_fire_leader_"
                f"{index:02d}"
            )
            definition = runtime.catalog.event(event_id)
            if definition is None or not definition.applies_to(runtime.map_id):
                _log(
                    f"Wild Forest fire wave event {event_id!r} is missing "
                    f"on {runtime.map_id}"
                )
                continue
            # This is idempotent if the ordinary MonstersEliminated signal
            # already started the same event earlier in this kill callback.
            self._start_map_local_event(runtime, definition)

    def _on_monsters_killed(self, s: Session, monsters) -> None:
        monsters = tuple(monsters)
        from dso_server.services.monster_summons import cleanup_monster_summons
        cleanup_monster_summons(self, s, monsters)
        templates = tuple(dict.fromkeys(
            str(getattr(monster, "template_id", "")).casefold()
            for monster in monsters
            if str(getattr(monster, "template_id", ""))
        ))
        if not templates:
            return
        if (getattr(s, "gameplay_match", None) is not None
                and getattr(s, "gameplay_match_callback", None) is not None):
            # Battleground objectives (Assault the Fortress structures);
            # the authored signals below still drive the map's events.
            s.gameplay_match_callback(s, ("match_monsters_killed", monsters))
        CharacterService._quest_on_monsters_killed(self, s, monsters)
        runtime = getattr(s, "gameplay_map_event_runtime", None)
        if runtime is not None:
            self._ensure_dragon_dojo_waves_after_task(s, runtime)
        CharacterService._achievement_on_monsters_killed(self, s, monsters)
        CharacterService._ranking_on_monsters_killed(self, s, monsters)
        CharacterService._on_map_companion_boss_defeated(self, s, monsters)
        score_rules = ()
        mortis = mortis_arena(self, runtime)
        if mortis is not None:
            mortis.killed(monsters)
        if runtime is not None:
            is_dungeon_map = _is_dungeon_instance_map(
                self.static_database_path, runtime.map_id,
            )
            if is_dungeon_map:
                runtimes = {id(runtime): runtime}
                store = getattr(self, "social_store", None)
                character = getattr(s, "gameplay_character", None)
                group = (
                    store.group_for(int(character.character_id))
                    if store is not None and character is not None else None
                )
                if group is not None:
                    group_id = int(group.group_id)
                    instance_scope = (
                        CharacterService._gameplay_instance_key(s)[:-1]
                    )
                    # The kill callback is raised by the killer's session.
                    # Normally every group member references the same
                    # runtime; also synchronize any same-tier party runtime
                    # left behind by an overlapping map entry.
                    for peer in self._map_session_candidates(
                        runtime.map_id,
                    ):
                        peer_character = getattr(
                            peer, "gameplay_character", None,
                        )
                        if (
                            peer is s
                            or not peer.connected
                            or not peer.gameplay_mode
                            or peer.gameplay_presence_departed
                            or peer_character is None
                            or (
                                CharacterService._gameplay_instance_key(peer)[:-1]
                                != instance_scope
                            )
                        ):
                            continue
                        peer_group = store.group_for(
                            int(peer_character.character_id)
                        )
                        if (
                            peer_group is None
                            or int(peer_group.group_id) != group_id
                        ):
                            continue
                        peer_runtime = getattr(
                            peer, "gameplay_map_event_runtime", None,
                        )
                        if (
                            peer_runtime is not None
                            and _is_dungeon_instance_map(
                                self.static_database_path,
                                peer_runtime.map_id,
                            )
                        ):
                            runtimes[id(peer_runtime)] = peer_runtime

                killed_actor_ids = tuple(dict.fromkeys(
                    int(getattr(monster, "actor_id", 0) or 0)
                    for monster in monsters
                    if int(getattr(monster, "actor_id", 0) or 0) > 0
                ))
                circus_hub = map_key(runtime.map_id) == "e_bos_arena_01"
                killed_boss_actor_ids = tuple(dict.fromkeys(
                    int(getattr(monster, "actor_id", 0) or 0)
                    for monster in monsters
                    if int(getattr(monster, "actor_id", 0) or 0) > 0
                    and is_boss_rank(
                        str(getattr(monster, "rank_id", "") or "")
                    )
                ))
                for dungeon_runtime in runtimes.values():
                    with dungeon_runtime.lock:
                        if circus_hub:
                            new_boss_kills = tuple(
                                actor_id for actor_id in killed_boss_actor_ids
                                if actor_id not in
                                dungeon_runtime.map_access_killed_boss_ids
                            )
                            dungeon_runtime.map_access_killed_boss_ids.update(
                                new_boss_kills
                            )
                            dungeon_runtime.map_access_boss_kill_count += len(
                                new_boss_kills
                            )
                            dungeon_runtime.map_access_kill_count = (
                                dungeon_runtime.map_access_boss_kill_count
                            )
                            unlock_threshold = 4
                        elif killed_actor_ids:
                            new_kills = tuple(
                                actor_id for actor_id in killed_actor_ids
                                if actor_id not in
                                dungeon_runtime.map_access_killed_monster_ids
                            )
                            dungeon_runtime.map_access_killed_monster_ids.update(
                                new_kills
                            )
                            dungeon_runtime.map_access_kill_count += len(
                                new_kills
                            )
                        else:
                            dungeon_runtime.map_access_kill_count += len(
                                monsters
                            )
                        seal_now = (
                            dungeon_runtime.map_access_kill_count
                            >= (
                                unlock_threshold
                                if circus_hub else MAP_ACCESS_UNLOCK_KILLS
                            )
                            and not dungeon_runtime.reentry_sealed
                        )
                        if seal_now:
                            dungeon_runtime.reentry_sealed = True
                        unlock_now = (
                            seal_now
                            and (
                                circus_hub
                                or not dungeon_runtime.map_access_unlock_sent
                            )
                        )
                        if unlock_now:
                            dungeon_runtime.map_access_unlock_sent = True
                        kill_count = dungeon_runtime.map_access_kill_count
                    if seal_now:
                        if unlock_now:
                            self._announce_map_access_locked(
                                dungeon_runtime, seal_reentry=True,
                            )
                        _log(
                            f"map-access unlocked after {kill_count} "
                            f"{'boss' if circus_hub else 'monster'} "
                            f"kills on {dungeon_runtime.map_id}"
                        )
            score_rules = tuple(
                rule
                for rule in runtime.catalog.rules_by_event_type.get(
                    "playerkillmonstergetscore", ()
                )
                if not rule.maps or map_key(runtime.map_id) in rule.maps
            )
            if score_rules:
                static_path = resident_content.resolved(self.static_database_path).as_uri()
                scored_templates = tuple(
                    (
                        str(getattr(monster, "template_id", "")).casefold(),
                        _monster_kill_score(
                            static_path,
                            str(getattr(monster, "template_id", "")).casefold(),
                        ),
                    )
                    for monster in monsters
                    if str(getattr(monster, "template_id", ""))
                )
                score_gained = sum(score for _template, score in scored_templates)
                with runtime.lock:
                    runtime.kill_score += score_gained
                    current_score = runtime.kill_score
                thresholds = tuple(
                    int(value)
                    for rule in score_rules
                    for value in rule.params
                    if str(value).isdigit()
                )
                next_threshold = min(
                    (value for value in thresholds if value > current_score),
                    default=None,
                )
                target_text = (
                    str(next_threshold) if next_threshold is not None
                    else ",".join(map(str, sorted(set(thresholds))))
                )
                _log(
                    f"kill-score progress on {runtime.map_id}: "
                    f"gained={score_gained}, total={current_score}, "
                    f"next={target_text}, monsters={scored_templates!r}"
                )
                if score_gained:
                    self._fire_map_signal(
                        s, "PlayerKillMonsterGetScore", (str(current_score),)
                    )
        self._fire_map_signal(s, "PlayerKilledMonster", templates)
        self._start_dtu_boss_death_event(runtime, monsters)
        self._start_parallel_world_materi_trader(runtime, templates)
        self._unlock_parallel_world_boss_reward_chest(
            runtime, templates,
        )
        self._open_parallel_world_exit_after_boss_kill(
            s, runtime, templates,
        )
        self._fire_map_signal(s, "MonstersEliminated", templates)
        self._ensure_dragon_wildforest_fire_wave(
            s, runtime, frozenset(templates),
        )
        if runtime is not None:
            self._ensure_dragon_mystra_kill_wave(s, runtime)
        self._fire_map_signal(s, "MonstersEliminatedPercentage", ())
        # Process kill/elimination signals before using the all-mobs-dead
        # fallback. A cleared wave can schedule the next wave through those
        # signals; checking first would open the boss gate in the short gap
        # between waves.
        self._track_secret_lair_kill_positions(runtime, monsters)
        self._advance_secret_lair_after_clear(
            s, runtime, frozenset(templates),
        )
        self._advance_sargon_lair_after_clear(runtime)

    def _start_dtu_boss_death_event(
            self, runtime: MapEventRuntime | None, monsters,
    ) -> None:
        """Reveal the Undefeatable reward chests after the final boss phase."""

        if runtime is None or not map_key(runtime.map_id).startswith("e_bos_02_"):
            return
        non_final_gwenfara_phases = {
            "e_bos_02_gwenfara_phase_01",
            "e_bos_02_gwenfara_phase_03",
        }
        final_boss_killed = any(
            is_boss_rank(getattr(monster, "rank_id", ""))
            and str(getattr(monster, "template_id", "")).casefold()
            not in non_final_gwenfara_phases
            for monster in monsters
        )
        if not final_boss_killed:
            return
        definition = runtime.catalog.event("boss_death")
        if definition is None:
            _log(f"BOSS_death event is missing on {runtime.map_id}")
            return
        self._start_map_local_event(runtime, definition)

    def _unlock_parallel_world_boss_reward_chest(
            self, runtime: MapEventRuntime | None, templates: tuple[str, ...],
    ) -> None:
        """Open the boss gate for reward-task holders after the kill.

        The player's active quest switch is checked separately during prop
        interaction. This runtime flag keeps the chest from being consumed
        before its arena boss dies.
        """

        if runtime is None:
            return
        gate = _PARALLEL_WORLD_BOSS_REWARD_CHESTS.get(map_key(runtime.map_id))
        if gate is None or gate[0] not in templates:
            return
        with runtime.lock:
            runtime.boss_reward_chests_unlocked.add(gate[1])
        _log(
            f"boss reward chest unlocked on {runtime.map_id} after "
            f"{gate[0]} was defeated"
        )

    def _start_parallel_world_materi_trader(
            self, runtime: MapEventRuntime | None,
            templates: tuple[str, ...],
    ) -> None:
        """Reveal the selected Materi Trader after its PW boss dies."""

        if runtime is None:
            return
        gate = _PARALLEL_WORLD_MATERI_TRADER_BOSSES.get(
            map_key(runtime.map_id)
        )
        if gate is None or gate[0] not in templates:
            return
        difficulty = int(getattr(runtime, "scaling_difficulty", 0) or 0)
        if not 1 <= difficulty <= 10:
            _log(
                f"no Materi Trader variant for {runtime.map_id} "
                f"difficulty {difficulty}"
            )
            return
        definition = runtime.catalog.event(gate[1])
        if definition is None or not definition.applies_to(runtime.map_id):
            _log(
                f"Materi Trader event {gate[1]!r} is missing for "
                f"{runtime.map_id}"
            )
            return
        self._start_map_local_event(runtime, definition)
        _log(
            f"Materi Trader event {gate[1]} started on {runtime.map_id} "
            f"after {gate[0]} was defeated at difficulty {difficulty}"
        )

    def _ensure_parallel_world_boss_reward_chest_visible(
            self, runtime: MapEventRuntime | None,
    ) -> None:
        """Publish the arena's authored chest props as soon as it loads."""

        if runtime is None:
            return
        gate = _PARALLEL_WORLD_BOSS_REWARD_CHESTS.get(map_key(runtime.map_id))
        if gate is None:
            return
        definition = runtime.catalog.event(gate[1])
        if definition is None or not definition.applies_to(runtime.map_id):
            _log(
                f"reward chest event {gate[1]!r} is missing for "
                f"{runtime.map_id}"
            )
            return
        self._schedule_map_local_event_start(runtime, definition)

    def _publish_parallel_world_boss_reward_chest_props(
            self, s: Session, runtime: MapEventRuntime | None,
    ) -> None:
        """Resend arena chest props after the client has entered the map.

        The chest EventSet is enabled in the initialization snapshot, so the
        event-start transition has no newly enabled props to publish. Some
        clients process that initial PropInfo before the arena scene is ready;
        explicitly replay the props after PlayerEnteredMap to make the chest
        visible in the loaded scene.
        """

        if runtime is None:
            return
        gate = _PARALLEL_WORLD_BOSS_REWARD_CHESTS.get(map_key(runtime.map_id))
        if gate is None:
            return
        with runtime.lock:
            states = tuple(
                state for state in runtime.published_props()
                if state.definition.instance_id.casefold()
                in PARALLEL_WORLD_REWARD_CHEST_INSTANCE_IDS
                and prop_visible_to_player(state.definition, s)
            )
        if not states:
            _log(
                f"no published reward chest props found on {runtime.map_id}"
            )
            return
        placements = "; ".join(
            f"{state.definition.instance_id}->"
            f"{state.definition.template_id}@{tuple(round(axis, 2) for axis in state.definition.position)}"
            for state in states
        )
        _send_prop_info(
            s, states, label="parallel-world-boss-reward-chest"
        )
        _log(
            f"replayed {len(states)} reward chest prop(s) to player "
            f"on {runtime.map_id} after map entry: {placements}"
        )

    def _publish_dtu_arena_event_props(
            self, runtime: MapEventRuntime | None, viewers,
            *, event_sets=(),
    ) -> None:
        """Replay event-created Circus and DTU boss-room props after updates."""

        if runtime is None:
            return
        current_map = map_key(runtime.map_id)
        circus = current_map == "e_bos_arena_01"
        boss_room = is_dtu_boss_arena_map(current_map)
        if not circus and not boss_room:
            return
        wanted_sets = {int(row) for row in event_sets}
        with runtime.lock:
            states = tuple(
                state for state in runtime.published_props()
                if (
                    not wanted_sets
                    or int(state.definition.event_set_row) in wanted_sets
                )
                and (
                    (
                        circus
                        and (
                            state.definition.template_id.casefold().startswith(
                                "e_bos_02_super_chest",
                            )
                            or state.definition.instance_id.casefold().startswith(
                                "e_bos_arena_",
                            )
                        )
                    )
                    or (
                        boss_room
                        and state.definition.template_id.casefold()
                        in BOSS_REWARD_CHEST_TEMPLATES
                    )
                )
            )
        if not states:
            return
        sent = 0
        for viewer in viewers:
            visible = tuple(
                state for state in states
                if boss_room or prop_visible_to_player(state.definition, viewer)
            )
            if visible:
                _send_prop_info(
                    viewer, visible, label="dtu-event-prop-replay",
                )
                sent += len(visible)
        if sent:
            _log(
                f"replayed {sent} DTU event prop(s) on {runtime.map_id} "
                f"after event update"
            )

    def _publish_event_entry_props(
            self, s: Session, runtime: MapEventRuntime | None,
    ) -> None:
        """Replay Circus and Secret Lair props after the scene has loaded."""

        if runtime is None:
            return
        current_map = map_key(runtime.map_id)
        if current_map == "e_bos_arena_01" or is_dtu_boss_arena_map(
            current_map
        ):
            self._publish_dtu_arena_event_props(runtime, (s,))
            return
        with runtime.lock:
            published = runtime.published_props()
        if current_map in ELEMENTAL_SECRET_LAIR_MAP_IDS:
            # Only the selected, overlapping summon statue needs this replay.
            states = tuple(
                state for state in published
                if str(state.definition.template_id).casefold()
                in SECRET_LAIR_SUMMON_TEMPLATES
            )
        else:
            return
        states = tuple(
            state for state in states
            if prop_visible_to_player(state.definition, s)
        )
        if not states:
            return
        _send_prop_info(s, states, label="boss-bonus-entry-props")
        _log(
            f"replayed {len(states)} Circus/Secret Lair prop(s) to player "
            f"on {runtime.map_id} after map entry"
        )

    def _open_parallel_world_exit_after_boss_kill(
            self, s: Session, runtime: MapEventRuntime | None,
            templates: tuple[str, ...],
    ) -> None:
        """Start the next-map exit event after its gatekeeper or map clear."""

        if runtime is None:
            return
        with s.flow_lock:
            if getattr(s, "gameplay_exit_transition_started", False):
                return
        gate = _PARALLEL_WORLD_EXIT_BOSSES.get(map_key(runtime.map_id))
        if gate is None:
            return
        boss_template, event_key = gate
        if boss_template:
            if boss_template not in templates:
                return
        else:
            # The final two Atlantis maps use authored clear events instead
            # of a single leader actor. Their exit event is client-only, so
            # start it server-side once the encounter has no living enemies.
            combat = getattr(s, "gameplay_combat_state", None)
            if combat is None:
                return
            _present, alive = combat.monster_template_counts()
            if alive:
                return
        with runtime.lock:
            if event_key in runtime.parallel_world_gatekeepers_defeated:
                return
            runtime.parallel_world_gatekeepers_defeated.add(event_key)
            already_started = (
                event_key in runtime.running
                or event_key in runtime.pending
                or event_key in runtime.initial_flags
            )
            runtime.initial_flags = runtime.initial_flags - {event_key}
        if already_started:
            # A quest/client signal may have started the event before the
            # boss died, possibly before any ready viewer received its exit.
            # Publish a real inactive edge before rebuilding the portal.
            definition = runtime.catalog.event(event_key)
            if definition is not None:
                self._stop_map_local_event(runtime, definition)
        _log(
            f"Parallel World gatekeeper defeated on {runtime.map_id}: "
            f"starting exit event {event_key!r}"
        )
        if map_key(runtime.map_id) == "pw001_grimmagstone_01_dun":
            runtime.grimmagstone_gatekeeper_defeated = True
        definition = runtime.catalog.event(event_key)
        if definition is not None:
            self._schedule_map_local_event_start(runtime, definition)

    @staticmethod
    def _notify_monsters_killed(s: Session, monsters) -> None:
        """Raise the kill toward the server from static combat code.

        The kill's consequences (quests, achievements, daily challenges,
        rankings, map-event kill signals, companions) run on the progression
        queue, so the hit that killed the monster -- and the loot it drops --
        does not wait for them.
        """

        callback = getattr(s, "gameplay_presence_callback", None)
        if callback is None or not monsters:
            return
        monsters = tuple(monsters)
        if progression_queue.defer(
            CharacterService._raise_monsters_killed, s, monsters,
            label="monster kills", guard=progression_queue.same_map_instance(s),
        ):
            return
        CharacterService._raise_monsters_killed(s, monsters)

    @staticmethod
    def _raise_monsters_killed(s: Session, monsters) -> None:
        callback = getattr(s, "gameplay_presence_callback", None)
        if callback is None:
            return
        try:
            callback(s, ("monsters_killed", tuple(monsters)))
        except Exception as exc:
            _log(f"kill notification failed: {type(exc).__name__}: {exc}")

    def _restore_map_unlocks(self, s: Session, persisted_state) -> None:
        from dso_server.gameplay.map_unlocks import restored_map_unlocks, saved_quest_map_unlocks
        s.gameplay_unlocked_maps = restored_map_unlocks(persisted_state, (
            s.gameplay_map, s.gameplay_map_access_id, s.gameplay_map_access_group_id,
        )) | saved_quest_map_unlocks(self.static_database_path, persisted_state)
        s.gameplay_admin_all_maps = bool(getattr(persisted_state, "admin_all_maps", False))

    def _reveal_durable_exit_events(self, s: Session, runtime) -> None:
        """Start authored exit events this character's access already satisfies."""

        try:
            flags = CharacterService._quest_exit_reveal_flags(
                self, s, runtime.map_id,
            )
        except Exception:
            return
        for flag in flags:
            definition = runtime.catalog.event(flag)
            if definition is None:
                continue
            with runtime.lock:
                already_active = flag in runtime.active_flags()
            if not already_active:
                self._start_map_local_event(runtime, definition)

    def _reconcile_newmoon_city_portals(self, s: Session, runtime) -> None:
        """Remove stale New Moon boss portals after the event ends."""

        if map_key(runtime.map_id) != "e_newmoon_blakborg_city_dun":
            return
        try:
            active_events = CharacterService._event_catalog(self).active_template_ids()
        except Exception as exc:
            _log(f"could not check New Moon portal schedule: {exc}")
            return
        if "newmoon_event_02" in active_events:
            return

        sessions = self._map_event_sessions(runtime)
        if s not in sessions:
            sessions = (*sessions, s)
        portal_event_ids = (
            "e_new_02_witch_a_06_portal",
            "e_new_02_witch_b_06_portal",
        )
        for event_id in portal_event_ids:
            definition = runtime.catalog.event(event_id)
            if definition is None:
                continue
            with runtime.lock:
                active = definition.key in runtime.running
                pending = definition.key in runtime.pending_start_tokens
            if active or pending:
                self._stop_map_local_event(runtime, definition)

        with runtime.lock:
            enabled, disabled = runtime.replace_global_flags(
                {"newmoon_event_02", *portal_event_ids}, frozenset(),
            )
        if disabled:
            self._retire_event_monsters(runtime, sessions, disabled)
            self._unpublish_event_props(runtime, sessions, disabled)
        if enabled:
            self._publish_event_props(runtime, sessions, enabled)
            self._spawn_event_monsters(runtime, sessions, enabled)
            self._spawn_event_npcs(runtime, sessions, enabled)
        if enabled or disabled:
            self._publish_map_exits(
                runtime, sessions, disabled_event_sets=disabled,
            )
            _log(
                f"reconciled expired New Moon flags on {runtime.map_id}: "
                f"enabled={enabled}, disabled={disabled}"
            )

    def _on_map_entered(self, s: Session) -> None:
        with s.flow_lock:
            discoveries = {
                map_key(value) for value in (
                    s.gameplay_map, s.gameplay_map_access_id,
                    s.gameplay_map_access_group_id,
                ) if value
            }
            newly_discovered = discoveries - s.gameplay_unlocked_maps
            s.gameplay_unlocked_maps.update(discoveries)
        if newly_discovered:
            CharacterService._request_account_save(s, "map discovered")
        CharacterService._ranking_on_map_entered(self, s)
        # CMS can fill the saved sticker book while the character is offline.
        # Reconcile reached rewards as soon as the next login finishes, even
        # when this map has no map-event runtime.
        if not progression_queue.defer(
            CharacterService._grant_stickerbook_rewards, self, s,
            label="sticker-book rewards",
            guard=progression_queue.same_character(s),
        ):
            CharacterService._grant_stickerbook_rewards(self, s)
        runtime = getattr(s, "gameplay_map_event_runtime", None)
        if runtime is None:
            return
        self._reconcile_newmoon_city_portals(s, runtime)
        if (
            _is_dungeon_instance_map(self.static_database_path, runtime.map_id)
            and (
                runtime.map_access_unlock_sent
                or runtime.reentry_sealed
                or runtime.run_completed
            )
        ):
            # Re-send the dungeon access state to a character joining an
            # already-opened/cleared run so the client's Enter button updates.
            self._send_map_access_locked_to(s)
        access_group = str(getattr(s, "gameplay_map_access_group_id", "") or "")
        access_id = str(getattr(s, "gameplay_map_access_id", "") or "")
        self._fire_map_signal(
            s, "PlayerEnteredMap", (runtime.map_id, access_group, access_id)
        )
        self._fire_map_signal(
            s, "PlayerEnteredMapId", (access_group, access_id, runtime.map_id)
        )
        # Retail requires generator interactions before its ram mechanism
        # spawns the machine that breaks the boss arena entrance. The server
        # does not implement those custom prop modules, so complete that step
        # when a player enters this arena.
        self._spawn_f4203_ram_on_entry(s, runtime)
        combat = getattr(s, "gameplay_combat_state", None)
        if runtime.map_id.casefold() == "h0008_boss":
            # The Lantern 09 quest must let the player place the lamp before
            # the Djinn encounter starts. Its authored prop signal starts the
            # same event after interaction; only direct arena arrivals need
            # the entry fallback.
            lantern_quest_id = "h0001-hunt-for-the-lantern-09-n"
            lantern_quest = CharacterService._quest_catalog(self).quest(
                lantern_quest_id
            )
            lantern_progress = next((
                progress
                for quest_id, progress in (getattr(s, "gameplay_quest_log", None) or {}).items()
                if str(quest_id).casefold() == lantern_quest_id
            ), None)
            lamp_task_active = bool(
                lantern_quest is not None
                and lantern_progress is not None
                and lantern_progress.state == QUEST_STATE_ACCEPTED
                and any(
                    task.title.casefold()
                    == "h0001-hunt-for-the-lantern-09-interact-02"
                    for task in active_tasks(lantern_quest, lantern_progress)
                )
            )
            if not lamp_task_active:
                djinn_event = runtime.catalog.event("h0008_start_bossfight_01")
                if djinn_event is not None and djinn_event.applies_to(runtime.map_id):
                    self._schedule_map_local_event_start(runtime, djinn_event)
            else:
                _log(
                    "deferred Djinn encounter on entry for the active Lantern 09 "
                    "lamp-placement objective"
                )
        with runtime.lock:
            entrance_started = "boss_spawn" in runtime.running
        if entrance_started:
            self._publish_entrance_bosses(runtime, (s,))
        CharacterService._quest_on_map_entered(self, s)
        self._ensure_bloodmoon_boss_for_active_quest(s, runtime)
        self._ensure_fyeborough_soul_collector(s, runtime)
        self._ensure_artaya_clearing_demons(s, runtime)
        self._ensure_pw209_sultans_enforcer02_mobs(s, runtime)
        self._ensure_pw209_slade_throne_room(s, runtime)
        self._ensure_pw000_senbu_boss(s, runtime)
        # Achievements recount the whole collection, equipment and skins on
        # entry; the player's first inputs on the map must not wait behind it.
        map_keys = (runtime.map_id, access_group, access_id)
        if not progression_queue.defer(
            CharacterService._achievement_on_map_entered, self, s, map_keys,
            label="map-entry achievements",
            guard=progression_queue.same_character(s),
        ):
            CharacterService._achievement_on_map_entered(self, s, map_keys)
        CharacterService._restore_map_companion_handoffs(self, s)
        if s.gameplay_last_move is not None:
            CharacterService._check_map_companions(s, s.gameplay_last_move.relative_position)
        # Publish after map entry signals, boss actor replay, and quest state
        # synchronization so the arena chest appears with its boss in the
        # fully loaded client scene.
        self._ensure_parallel_world_boss_reward_chest_visible(runtime)
        self._publish_parallel_world_boss_reward_chest_props(s, runtime)
        self._publish_event_entry_props(s, runtime)
        self._ensure_sargon_lair_wave(s, runtime)

    def _ensure_bloodmoon_boss_for_active_quest(
            self, s: Session, runtime: MapEventRuntime) -> None:
        """Restore Bloodmoon's boss event when its kill task survives a run reset.

        The quest's preceding clear-region step kills the three werewolf leader
        groups. A new map instance resets those kills and the DB4's boss-start
        signal waits for them again, even though the character can already be
        on the subsequent mage-boss task. In that case, start the authored
        event so normal difficulty does not strand the quest after re-entry.
        """

        if map_key(runtime.map_id) != "e_fullmoon_varholm_blood_dun":
            return
        quest_id = "e-ful-02-bloodmoon-03-n"
        quest = CharacterService._quest_catalog(self).quest(quest_id)
        progress = next((
            value
            for key, value in (
                getattr(s, "gameplay_quest_log", None) or {}
            ).items()
            if str(key).casefold() == quest_id
        ), None)
        boss_task_active = bool(
            quest is not None
            and progress is not None
            and progress.state == QUEST_STATE_ACCEPTED
            and any(
                task.title.casefold()
                == "e-ful-02-bloodmoon-03-kill-03"
                for task in active_tasks(quest, progress)
            )
        )
        if not boss_task_active:
            return

        event = runtime.catalog.event("e_ful_02_bloodmoon_spawn_bloodmage")
        if event is None or not event.applies_to(runtime.map_id):
            _log("Bloodmoon mage encounter event is unavailable for the active quest")
            return
        with runtime.lock:
            already_running = event.key in runtime.running
            start_pending = event.key in runtime.pending_start_tokens
        if not already_running and not start_pending:
            _log(
                "reconciling Bloodmoon mage encounter for active quest task "
                "e-ful-02-bloodmoon-03-kill-03"
            )
            self._start_map_local_event(runtime, event)

        # Starting an event only spawns its EventSet on the false -> true
        # edge. A quest can reach this task after the event flag was restored
        # or while the event is already marked running, leaving the boss row
        # enabled but never materialized in the combat world. Reconcile the
        # authored spawn rows unconditionally; _spawn_event_monsters is
        # idempotent and also re-announces a matching live actor to this
        # player if it was created before their presence became ready.
        spawn_event_sets = tuple(sorted({
            int(event_set.row)
            for event_set in runtime.content.event_sets_for(event.key)
            if event.key in event_set.required
        }))
        if not spawn_event_sets:
            _log(
                "Bloodmoon mage encounter has no authored spawn EventSet "
                f"on {runtime.map_id}"
            )
            return
        spawn_rows = runtime.gated_spawn_rows(spawn_event_sets)
        if not spawn_rows:
            _log(
                "Bloodmoon mage encounter has no eligible authored leader "
                f"spawn rows on {runtime.map_id}"
            )
            return
        sessions = self._map_event_sessions(runtime)
        if s not in sessions:
            sessions = (*sessions, s)
        self._spawn_event_monsters(runtime, sessions, spawn_event_sets)

    def _ensure_sargon_lair_wave(self, s: Session, runtime) -> None:
        """Start or replay the Sargon wave state for this Sacred Lair run."""

        if map_key(runtime.map_id) != _SARGON_LAIR_STAGE_MAP:
            return
        with runtime.lock:
            active_flags = runtime.active_flags()
        stage = _sargon_lair_stage(active_flags)
        if stage == 0:
            self._set_sargon_lair_stage(
                runtime, {_SARGON_LAIR_STAGE_FLAGS[0]},
            )
            return

        self._send_sargon_lair_event_update((s,), active_flags)
        active_stage_set = _SARGON_LAIR_STAGE_EVENT_SETS[
            _SARGON_LAIR_STAGE_FLAGS[stage - 1]
        ]
        self._publish_event_props(
            runtime, (s,), (active_stage_set,), refresh_existing=True,
        )
        self._publish_map_exits(runtime, (s,))

    def _send_sargon_lair_event_update(self, sessions, active_flags) -> None:
        entries = _sargon_lair_event_update_entries(
            self.static_database_path, active_flags,
        )
        if not entries:
            _log("Sargon wave EventUpdate IDs are missing from static.db4")
            return
        packet, packet_bits = encode_event_update(EventUpdate(entries))
        for viewer in sessions:
            CharacterService._send_world_loot_state_batch(
                viewer, packet, packet_bits, label="sargon-lair-event-update",
            )

    def _set_sargon_lair_stage(self, runtime, active_stage_flags) -> None:
        """Apply one Sargon wave transition using its authored EventSets."""

        if map_key(runtime.map_id) != _SARGON_LAIR_STAGE_MAP:
            return
        wanted = frozenset(
            str(value).casefold() for value in active_stage_flags
        )
        next_stage = _sargon_lair_stage(wanted)
        if not next_stage:
            return
        event_key = _SARGON_LAIR_STAGE_FLAGS[next_stage - 1]
        definition = MapLocalEventDefinition(
            event_id=event_key,
            wire_id=0,
            start_signals=(),
            end_signals=(),
            start_delay=0.0,
            duration=0.0,
            maps=frozenset({_SARGON_LAIR_STAGE_MAP}),
            client_only=False,
        )
        with runtime.transition_lock:
            with runtime.lock:
                enabled, disabled = runtime.replace_global_flags(
                    _SARGON_LAIR_STAGE_FLAGS, wanted,
                )
            if not enabled and not disabled:
                return
            transition = EventTransition(
                event=definition,
                active=True,
                enabled_sets=enabled,
                disabled_sets=disabled,
                announce=True,
            )
            self._apply_map_event_transition(runtime, transition)
            if next_stage == 5:
                # Keep event 04 active so its exit remains usable, while the
                # final boss wave replaces the repeated event-04 chest props.
                self._unpublish_event_props(
                    runtime, self._map_event_sessions(runtime),
                    (_SARGON_LAIR_STAGE_EVENT_SETS[
                        _SARGON_LAIR_STAGE_FLAGS[3]
                    ],),
                )

    def _advance_sargon_lair_after_clear(self, runtime) -> None:
        if runtime is None or map_key(runtime.map_id) != _SARGON_LAIR_STAGE_MAP:
            return
        sessions = self._map_event_sessions(runtime)
        combat = self._map_event_combat_state(sessions)
        if combat is None:
            return
        with runtime.transition_lock:
            with runtime.lock:
                current_stage = _sargon_lair_stage(runtime.active_flags())
                run_completed = runtime.run_completed
            if current_stage <= 0 or run_completed:
                return
            with combat.lock:
                _present, alive = combat.monster_template_counts()
            if alive:
                return
            if current_stage == 5:
                with runtime.lock:
                    completed_now = not runtime.run_completed
                    runtime.run_completed = True
                if completed_now:
                    _log(f"Sargon final wave cleared on {runtime.map_id}")
                    self._announce_cleared_dungeon(runtime)
                return
            next_stage = current_stage + 1
            if current_stage == 4:
                # Event 04 also owns the door into the next lair section.
                # Retain it while Event 05 reveals the final Sargon boss.
                wanted = {
                    _SARGON_LAIR_STAGE_FLAGS[3],
                    _SARGON_LAIR_STAGE_FLAGS[4],
                }
            else:
                wanted = {_SARGON_LAIR_STAGE_FLAGS[next_stage - 1]}
            _log(
                f"Sargon wave {current_stage} cleared on {runtime.map_id}; "
                f"starting wave {next_stage}"
            )
            self._set_sargon_lair_stage(runtime, wanted)

    def _track_secret_lair_kill_positions(self, runtime, monsters) -> None:
        """Remember cleared-room locations for the lair's final chest."""

        if runtime is None or map_key(runtime.map_id) not in ELEMENTAL_SECRET_LAIR_MAP_IDS:
            return
        positions = []
        for monster in monsters:
            raw = getattr(monster, "position", None)
            if raw is None:
                continue
            try:
                positions.append((
                    float(raw[0]), float(raw[1]), float(raw[2]),
                ))
            except (TypeError, ValueError, IndexError):
                continue
        if not positions:
            return
        with runtime.lock:
            runtime.secret_lair_clear_positions.extend(positions)
            # Bound memory in long runs with respawning waves.
            del runtime.secret_lair_clear_positions[:-512]

    def _secret_lair_clear_chest_definition(self, runtime, content=None):
        """Authored kill-all chest variant of a lair scene.

        Big scenes ship one high chest; small scenes author a low and a med
        variant because the same scene hosts several routes. Prefer the
        variant the scene holds and keep its authored loot list
        (``CHEST_lootlist_killAll_CLOVER_<tier>``).
        """

        content = content if content is not None else runtime.content
        variants = {
            prop.instance_id.casefold(): prop
            for prop in content.props
            if prop.instance_id.casefold().startswith(
                _SECRET_LAIR_CLEAR_CHEST_PREFIX
            )
        }
        return next((
            variants[name]
            for name in (
                _SECRET_LAIR_CLEAR_CHEST,
                *_SECRET_LAIR_CLEAR_CHEST_FALLBACKS,
            )
            if name in variants
        ), None)

    def _advance_secret_lair_after_clear(
            self, s: Session, runtime,
            killed_templates: frozenset[str] = frozenset(),
    ) -> None:
        """Place the kill-all chest in a room this character cleared.

        The lair scenes author the reward behind ``ed_killAllChest_spawn`` at
        one fixed spot, but the accessible section depends on the selected
        route and difficulty. Instead of leaving the chest in an unreachable
        room, choose one of the recorded kill locations (a room the player
        actually cleared) and publish the authored chest prop there.
        """

        if runtime is None or map_key(runtime.map_id) not in ELEMENTAL_SECRET_LAIR_MAP_IDS:
            return
        sessions = self._map_event_sessions(runtime)
        with runtime.lock:
            if runtime.secret_lair_clear_chest_position is not None:
                return
            if not _secret_lair_kill_all_complete(
                runtime, sessions, killed_templates,
            ):
                return
            positions = tuple(runtime.secret_lair_clear_positions)
            if not positions:
                return
            definition = self._secret_lair_clear_chest_definition(runtime)
            if definition is None:
                _log(
                    f"secret lair {runtime.map_id} has no "
                    f"{_SECRET_LAIR_CLEAR_CHEST_PREFIX!r} prop"
                )
                return
        if not sessions:
            return
        rng = random.Random(f"{runtime.instance_key}:secret-lair-clear-chest")
        # Cluster within one room; a monster's own position is on walkable
        # ground, so it is a safe anchor for the chest itself.
        anchor = rng.choice(positions)
        room = tuple(
            position for position in positions
            if math.hypot(
                position[0] - anchor[0], position[2] - anchor[2],
            ) <= 12.0
        )
        position = rng.choice(room or (anchor,))
        with runtime.lock:
            if runtime.secret_lair_clear_chest_position is not None:
                return
            # The authored event has already revealed its chest at the scene's
            # fixed spot. Hide that actor and publish a relocated copy so the
            # reward is reachable in a room this character actually cleared.
            authored_ids = tuple(
                prop_id for prop_id, state in runtime.props.items()
                if state.definition.instance_id.casefold()
                .startswith(_SECRET_LAIR_CLEAR_CHEST_PREFIX)
            )
            next_prop_id = max(runtime.props, default=0) + 1
            removed = runtime.unpublish_props(authored_ids)
            chest = replace(
                definition,
                prop_id=next_prop_id,
                position=position,
                # The authored scene chest has a GUID tied to its original
                # entity. A relocated chest must be instantiated as a fresh
                # prop, or the client may resolve it against the wrong actor.
                instance_guid=ZERO_GUID,
                event_set_row=-1,
                one_shot=True,
            )
            runtime.secret_lair_clear_chest_position = position
            published = runtime.publish_props((chest,))
        if not published:
            return
        _log(
            f"secret lair clear chest on {runtime.map_id} at "
            f"{position!r} (cleared kills={len(positions)}, "
            f"relocated={len(removed)})"
        )
        if removed:
            packet, packet_bits = encode_discard_prop_batch(
                removed, actor_id=LOCAL_PLAYER_ACTOR_ID,
            )
            for viewer in sessions:
                CharacterService._send_world_loot_state_batch(
                    viewer, packet, packet_bits,
                    label="secret-lair-clear-chest-relocate",
                )
        for viewer in sessions:
            _send_prop_info(
                viewer, published, label="secret-lair-clear-chest",
            )

    def _ensure_fyeborough_soul_collector(
            self, s: Session, runtime: MapEventRuntime,
    ) -> None:
        """Start or replay the Soul Collector for its active story objective.

        The authored spawn is released by two map signals. If the player
        completes the lantern step while already in Fyeborough, or the entry
        signal arrives before the quest state is synchronized, those signals
        can be missed and the quest is left waiting for a monster that was
        never materialized. The accepted kill task is the durable condition
        for restoring this one-shot encounter on map entry or task progress.
        """

        if map_key(runtime.map_id) != "pw207_village_dun":
            return
        quest_id = "pw207-way-to-village-02-n"
        quest = CharacterService._quest_catalog(self).quest(quest_id)
        progress = next((
            state
            for key, state in (
                getattr(s, "gameplay_quest_log", None) or {}
            ).items()
            if str(key).casefold() == quest_id
        ), None)
        kill_task_active = bool(
            quest is not None
            and progress is not None
            and progress.state == QUEST_STATE_ACCEPTED
            and any(
                task.title.casefold()
                == "pw207-way-to-village-02-kill-01"
                and any(
                    event.kind.casefold() == "kill"
                    and event.value.casefold()
                    == "pw207_sentinel_shadow_father_01_q_way_to_village_02"
                    for event in task.events
                )
                for task in active_tasks(quest, progress)
            )
        )
        if not kill_task_active:
            return

        event = runtime.catalog.event(
            "pw207_way_to_village_02_spawn_shadow_father"
        )
        if event is None or not event.applies_to(runtime.map_id):
            _log(
                "cannot ensure Fyeborough Soul Collector: authored map event "
                "is missing or does not apply to pw207_village_dun"
            )
            return
        with runtime.lock:
            running = event.key in runtime.running
            pending = event.key in runtime.pending
        if not running and not pending:
            self._start_map_local_event(runtime, event)
        if running or not pending:
            # A shared map instance can have the encounter active while its
            # actor was created before this player's session became ready.
            # _spawn_event_monsters replays existing matching actors and
            # creates any missing ones without duplicating active spawns.
            with runtime.lock:
                enabled_sets = tuple(sorted(
                    definition.row
                    for definition in runtime.content.event_sets_for(event.key)
                    if definition.row in runtime.enabled_event_sets
                ))
            self._spawn_event_monsters(runtime, (s,), enabled_sets)
        _log(
            "ensured Fyeborough Soul Collector for active "
            "pw207-way-to-village-02 kill objective"
        )

    def _ensure_artaya_clearing_demons(
            self, s: Session, runtime: MapEventRuntime,
    ) -> None:
        """Materialize Lost in the Woods' missing Artaya demon wave.

        The extracted quest refers to four demon templates, and the map has a
        quest event set named ``pw208_lost_woods_03_spawn_demons``. However,
        that event set has no monster or spawn-point rows in the map database,
        so entering Artaya's Clearing can leave the ClearRegion objective with
        no enemies to kill. Use the objective's own four templates and place
        one of each near its authored explore trigger while the task is active.
        """

        if map_key(runtime.map_id) != "pw208_lost_woods_flute_dun":
            return
        quest_id = "pw208-lost-woods-03-n"
        quest = CharacterService._quest_catalog(self).quest(quest_id)
        progress = next((
            state
            for key, state in (
                getattr(s, "gameplay_quest_log", None) or {}
            ).items()
            if str(key).casefold() == quest_id
        ), None)
        templates = (
            "pw208_normal_demon_fat_01",
            "pw208_normal_demon_skinny_01",
            "pw208_normal_demon_damage_dealer_01",
            "pw208_normal_demon_tank_01",
        )
        clear_task_active = bool(
            quest is not None
            and progress is not None
            and progress.state == QUEST_STATE_ACCEPTED
            and any(
                task.title.casefold() == "pw208-lost-woods-03-clear-01"
                and any(
                    event.kind.casefold() == "regioncleared"
                    and event.value.casefold()
                    == "pw208-lost-woods-03-n.s_pw208-lost-woods-03-clear-01clearregion"
                    for event in task.events
                )
                for task in active_tasks(quest, progress)
            )
        )
        if not clear_task_active:
            return

        marker = "pw208_lost_woods_03_quest_demons_materialized"
        with runtime.lock:
            if marker in runtime.fired_once:
                return
            runtime.fired_once.add(marker)

        sessions = self._map_event_sessions(runtime)
        if s not in sessions:
            sessions = (*sessions, s)
        combat = self._map_event_combat_state(sessions)
        if combat is None:
            _log("cannot ensure Artaya demons: no combat state on the instance")
            with runtime.lock:
                runtime.fired_once.discard(marker)
            return

        with combat.lock:
            alive_templates = {
                monster.template_id.casefold()
                for actor_id, monster in combat.monsters.items()
                if combat.monster_health.get(actor_id, 0) > 0
            }
        # The quest's explore trigger sits at (117, 0, 20). Spread the wave
        # around it and away from the four allied beastman anchors at x=127-133.
        positions = (
            (111.0, 0.0, 16.0),
            (117.0, 0.0, 16.0),
            (111.0, 0.0, 24.0),
            (117.0, 0.0, 24.0),
        )
        spawn_rows = []
        for index, (template, position) in enumerate(
            zip(templates, positions, strict=True),
        ):
            if template.casefold() in alive_templates:
                continue
            if _load_runtime_definition(self.static_database_path, template, 0) is None:
                _log(f"Artaya demon template {template!r} has no runtime definition")
                continue
            spawn_rows.append(GatedSpawnRow(
                -2_200_000 - index, -1, template, position,
            ))
        if spawn_rows:
            self._spawn_event_monsters(runtime, sessions, (), extra_rows=tuple(spawn_rows))
        _log(
            f"ensured {len(spawn_rows)} missing demon(s) for active "
            "pw208-lost-woods-03-clear-01 objective in Artaya's Clearing"
        )

    # ------------------------------------------------------------------
    # Client-reported signals
    # ------------------------------------------------------------------

    def _spawn_map_chest_loot(self, s: Session, definition) -> int:
        """Materialize supported map chest rewards as world loot.

        Some release-225 map chest lists were server-only in retail. Their
        reward pools are authored in the local prop-loot catalog, with special
        chest generators handled below where item drops need runtime rolling.
        """

        loot_list_id = str(definition.loot_list_id or definition.chest_id).casefold()
        arena_runtime = getattr(s, "gameplay_map_event_runtime", None)
        arena_region = ""
        if (
            arena_runtime is not None
            and map_key(arena_runtime.map_id) == _ANNIVERSARY_ARENA_MAP
        ):
            with arena_runtime.lock:
                arena_region = arena_runtime.anniversary_arena_region or "random"
            if (
                arena_region in _ANNIVERSARY_PROGRESS_REGIONS
                and loot_list_id.startswith(
                    "chest_lootlist_anniversary_main_",
                )
                and loot_list_id.rsplit("_", 1)[-1]
                in (*_ANNIVERSARY_PROGRESS_REGIONS, "random")
            ):
                # Shared map props can reference the generic/random loot list.
                # Resolve them from the access variant selected for this run.
                loot_list_id = f"chest_lootlist_anniversary_main_{arena_region}"
        equipment_rolls = []
        event_progress_reward = None
        map_difficulty_tier_item_ids = set()
        anniversary_pinata_claim_key = _anniversary_golden_pinata_claim_key(
            s, definition,
        )
        anniversary_golden_jackpot_reward_key = ""
        is_a_mighty_sentinel_chest = (
            "sentinel_lootchest_" in (
                f"{definition.instance_id} {definition.template_id}"
            ).casefold()
        )
        if anniversary_pinata_claim_key:
            try:
                entries = load_prop_loot_catalog().entries(loot_list_id)
            except (OSError, ValueError) as exc:
                _log(
                    f"Anniversary golden pinata loot catalog unavailable: "
                    f"{type(exc).__name__}: {exc}"
                )
                entries = None
            if entries is None:
                _log(
                    f"no local loot table for Anniversary golden pinata "
                    f"{definition.instance_id!r} ({loot_list_id!r})"
                )
                return 0
            jackpot_entries = tuple(
                entry for entry in entries if entry.choice_options
            )
            if len(jackpot_entries) != 1:
                specifications = list(self._roll_map_chest_loot(s, entries))
            else:
                jackpot_entry = jackpot_entries[0]
                opened_count, earned = _anniversary_golden_pinata_history(s)
                missing = tuple(
                    reward_key
                    for reward_key in _ANNIVERSARY_GOLDEN_JACKPOT_REWARD_KEYS
                    if reward_key not in earned
                )
                remaining_pinatas = max(1, 7 - opened_count)
                # The 2019 event has seven hub pinatas. Guarantee the first
                # exclusive item by opening three when none has dropped yet,
                # then reserve enough future openings to finish the trio.
                must_award_special = bool(missing) and (
                    (opened_count >= 2 and not earned)
                    or len(missing) >= remaining_pinatas
                )
                rng = random.SystemRandom()
                if must_award_special:
                    forced_key = rng.choice(missing)
                    forced_outcomes = tuple(
                        (outcome, weight)
                        for outcome, weight in zip(
                            jackpot_entry.choice_options,
                            jackpot_entry.choice_weights,
                        )
                        if _anniversary_golden_jackpot_outcome_key(outcome)
                        == forced_key
                    )
                    if forced_outcomes:
                        forced_outcome, _ = rng.choice(forced_outcomes)
                        jackpot_entry = replace(
                            jackpot_entry,
                            chance=1.0,
                            choice_options=(forced_outcome,),
                            choice_weights=(1.0,),
                        )
                else:
                    available_outcomes = tuple(
                        (outcome, weight)
                        for outcome, weight in zip(
                            jackpot_entry.choice_options,
                            jackpot_entry.choice_weights,
                        )
                        if (
                            _anniversary_golden_jackpot_outcome_key(outcome)
                            not in earned
                        )
                    )
                    if available_outcomes:
                        jackpot_entry = replace(
                            jackpot_entry,
                            choice_options=tuple(
                                outcome for outcome, _ in available_outcomes
                            ),
                            choice_weights=tuple(
                                weight for _, weight in available_outcomes
                            ),
                        )
                base_entries = tuple(
                    entry for entry in entries if not entry.choice_options
                )
                specifications = list(self._roll_map_chest_loot(
                    s, (*base_entries, jackpot_entry),
                ))
                anniversary_golden_jackpot_reward_key = next((
                    reward_key
                    for item_id, _amount in specifications
                    if (reward_key :=
                        _anniversary_golden_jackpot_reward_key(item_id))
                ), "")
        elif (
            loot_list_id.startswith(_SECRET_LAIR_CLEAR_CHEST_PREFIX)
            or loot_list_id.startswith(_SECRET_LAIR_CLEAR_LOOT_LIST_PREFIX)
            or str(definition.instance_id).casefold().startswith(
                _SECRET_LAIR_CLEAR_CHEST_PREFIX
            )
            or str(definition.template_id).casefold().startswith(
                _SECRET_LAIR_CLEAR_CHEST_PREFIX
            )
        ):
            # The authored list guarantees the Clover. Retail also fills the
            # Secret Lair completion chest with map-tier equipment, gems, and
            # coins; those server-owned drops are not present in the DB4 list.
            try:
                entries = load_prop_loot_catalog().entries(loot_list_id)
            except (OSError, ValueError) as exc:
                _log(
                    f"Secret Lair clear-chest loot catalog unavailable: "
                    f"{type(exc).__name__}: {exc}"
                )
                entries = None
            if entries is None:
                _log(
                    f"no local loot table for Secret Lair clear chest "
                    f"{definition.instance_id!r} ({loot_list_id!r})"
                )
                return 0

            from dso_server.protocol.world_loot_protocol import (
                EQUIPMENT_RARITIES,
                _gem_rank_for_map_difficulty,
                _roll_equipment_rarity,
                roll_equipment_reward,
            )

            rng = random.SystemRandom()
            with s.flow_lock:
                character = s.gameplay_character
                difficulty = max(0, int(selected_map_difficulty(s) or 0))
                map_level = selected_map_level(s)
            if character is None:
                return 0
            class_name = CLASS_NAMES[
                int(getattr(character, "class_id", 0))
            ].lower()
            item_level = max(
                1,
                int(map_level or getattr(character, "level", 1) or 1),
            )
            tier = min(8, difficulty)
            static_loot = prime_world_loot_cache(self.static_database_path)
            specifications = list(self._roll_map_chest_loot(s, entries))
            specifications.extend((
                ("money_vc_gold", 1 + tier // 3),
                ("money_vc_silver", 10 + 5 * tier),
            ))
            gem_pool = static_loot.gems_for_rank(
                _gem_rank_for_map_difficulty(difficulty)
            )
            if gem_pool:
                specifications.extend(
                    (rng.choice(gem_pool).template_id, 1)
                    for _ in range(rng.randint(1, 2))
                )
            rarity_tiers = static_loot.rarity_weights_by_difficulty
            equipment_tier = min(
                difficulty,
                max(rarity_tiers, default=0),
            )
            equipment_rolls = [
                roll_equipment_reward(
                    self.static_database_path,
                    class_name=class_name,
                    item_level=item_level,
                    rarity=EQUIPMENT_RARITIES[
                        _roll_equipment_rarity(
                            static_loot, equipment_tier, rng,
                        )
                    ],
                    rng=rng,
                )
                for _ in range(rng.randint(6, 8))
            ]
        elif is_a_mighty_sentinel_chest:
            try:
                difficulty = int(getattr(
                    s, "gameplay_map_difficulty", 0,
                ) or getattr(
                    getattr(s, "gameplay_map_event_runtime", None),
                    "scaling_difficulty", 0,
                ) or 0)
            except (TypeError, ValueError):
                difficulty = 0
            key_count = 1 + max(0, min(9, difficulty)) // 2
            specifications = [("scaling_dungeon_boss_key_01", key_count)]
        elif loot_list_id == _DTU_SUPERCHEST_LOOT_LIST:
            try:
                entries = load_prop_loot_catalog().entries(loot_list_id)
            except (OSError, ValueError) as exc:
                _log(
                    f"prop loot catalog unavailable: {type(exc).__name__}: {exc}"
                )
                entries = None
            if entries is None:
                _log("no local loot table for the Heroic Chest of the Fearless")
                return 0
            specifications = list(self._roll_map_chest_loot(s, entries))
            rng = random.SystemRandom()
            # Retail awards one of these two jewels from every chest. Make the
            # first two per-character picks different, so opening four chests
            # always leaves both jewels with the character instead of relying
            # on two independent random rolls matching.
            jewel_template = random.SystemRandom().choice(
                _DTU_SUPERCHEST_JEWELS,
            )
            character_id = _individual_prop_player_id(s)
            runtime = getattr(s, "gameplay_map_event_runtime", None)
            premium_teaser = False
            if runtime is not None and character_id > 0:
                with runtime.lock:
                    awarded = runtime.boss_chest_jewels_awarded.setdefault(
                        character_id, set(),
                    )
                    missing = tuple(
                        value for value in _DTU_SUPERCHEST_JEWELS
                        if value not in awarded
                    )
                    if missing:
                        jewel_template = missing[0]
                    awarded.add(jewel_template)
                    opened = runtime.boss_chest_open_counts.get(
                        character_id, 0,
                    ) + 1
                    runtime.boss_chest_open_counts[character_id] = opened
                    target_open = runtime.boss_chest_premium_open_at.setdefault(
                        character_id, rng.randint(1, 4),
                    )
                    if (
                        character_id not in runtime.boss_chest_premium_awarded
                        and opened >= target_open
                    ):
                        runtime.boss_chest_premium_awarded.add(character_id)
                        premium_teaser = True
            specifications = [
                (item_id, amount)
                for item_id, amount in specifications
                if str(item_id).casefold() not in _DTU_SUPERCHEST_JEWEL_IDS
            ]
            # Put the guaranteed gem first in the chest's world-drop layout;
            # that keeps it within the automatic pickup radius even when the
            # rest of the chest creates a large Infernal loot pile.
            specifications.insert(0, (jewel_template, 1))
            if premium_teaser:
                specifications.insert(1, ("premium_teaser_one_week", 1))
            from dso_server.protocol.world_loot_protocol import (
                roll_equipment_reward,
            )

            with s.flow_lock:
                character = s.gameplay_character
                class_name = CLASS_NAMES[
                    int(getattr(character, "class_id", 0))
                ].lower()
                item_level = max(
                    1,
                    int(getattr(character, "level", 1) or 1),
                )
            # Three random unique/set pieces plus a changing number of
            # ordinary equipment drops reproduce the chest's large, varied
            # Infernal loot piles instead of returning the same generator item
            # twice on every opening.
            try:
                equipment_rolls = [
                    roll_equipment_reward(
                        self.static_database_path,
                        class_name=class_name,
                        item_level=item_level,
                        rarity="Unique",
                        rng=rng,
                    )
                    for _ in range(3)
                ]
                equipment_rolls.extend(
                    roll_equipment_reward(
                        self.static_database_path,
                        class_name=class_name,
                        item_level=item_level,
                        rarity=rng.choice(("Rare", "Epic")),
                        rng=rng,
                    )
                    for _ in range(rng.randint(2, 4))
                )
            except (OSError, ValueError, sqlite3.Error) as exc:
                # Keep all fixed/random base rewards and guaranteed jewels if
                # this static database lacks an equipment pool for the class.
                equipment_rolls = []
                _log(
                    f"Heroic Fearless chest equipment roll failed: "
                    f"{type(exc).__name__}: {exc}"
                )
        elif (
            str(definition.instance_id).casefold()
            in PARALLEL_WORLD_REWARD_CHEST_INSTANCE_IDS
        ):
            from dso_server.gameplay.parallel_world_rewards import (
                parallel_world_chest_rewards,
            )
            from dso_server.protocol.world_loot_protocol import (
                _difficulty_scaled_stack_amount,
                roll_equipment_reward,
            )

            rng = random.SystemRandom()
            with s.flow_lock:
                character = s.gameplay_character
                difficulty = selected_map_difficulty(s)
                player_level = selected_map_level(s)
            class_id = int(getattr(character, "class_id", 0))
            class_name = CLASS_NAMES[class_id].lower()
            static_loot = prime_world_loot_cache(self.static_database_path)
            specifications = []
            for template_id, amount in parallel_world_chest_rewards(
                difficulty=difficulty,
                player_level=player_level,
                rng=rng,
            ):
                if template_id == "money_vc":
                    amount = _difficulty_scaled_stack_amount(
                        static_loot, template_id, amount, difficulty,
                    )
                specifications.append((template_id, amount))
            equipment_rolls = [
                roll_equipment_reward(
                    self.static_database_path,
                    class_name=class_name,
                    item_level=player_level,
                    rarity="Rare",
                    rng=rng,
                )
                for _ in range(rng.randint(4, 5))
            ]
        elif loot_list_id == "chest_lootlist_clover_pw":
            from dso_server.protocol.world_loot_protocol import (
                _difficulty_scaled_stack_amount,
                _gem_rank_for_map_difficulty,
                roll_equipment_reward,
            )

            rng = random.SystemRandom()
            with s.flow_lock:
                character = s.gameplay_character
                difficulty = selected_map_difficulty(s)
                map_level = selected_map_level(s)
            class_name = CLASS_NAMES[
                int(getattr(character, "class_id", 0))
            ].lower()
            item_level = max(
                1,
                int(map_level or getattr(character, "level", 1) or 1),
            )
            static_loot = prime_world_loot_cache(self.static_database_path)
            base_coins = max(
                1, round(item_level * rng.uniform(2.8, 4.0)),
            )
            specifications = [(
                "money_vc",
                _difficulty_scaled_stack_amount(
                    static_loot, "money_vc", base_coins, difficulty,
                ),
            )]
            gem_pool = static_loot.gems_for_rank(
                _gem_rank_for_map_difficulty(difficulty)
            )
            if gem_pool:
                specifications.append((rng.choice(gem_pool).template_id, 1))
            equipment_rolls = [
                roll_equipment_reward(
                    self.static_database_path,
                    class_name=class_name,
                    item_level=item_level,
                    rarity=rng.choice(("Magic", "Rare")),
                    rng=rng,
                )
                for _ in range(rng.randint(4, 5))
            ]
        elif is_ingredient_prop(definition):
            specifications = self._roll_ingredient_loot(s, definition)
        elif loot_list_id in {"chest_umbra_stone_01", "chest_umbra_stone_02"}:
            specifications = [(
                "ingredient_elemental_essence_crafting_light", 5,
            )]
        elif loot_list_id == "chest_pw199_demon_herb":
            # Canol Alley's eight one-shot herb props feed a recipe that needs
            # ten demon herbs. The client export has the loot-list reference
            # but omits its server-side contents, so award two per prop.
            specifications = [("demon_herb", 2)]
        elif (
            loot_list_id.startswith("chest_lootlist_anniversary_main_")
            and loot_list_id.rsplit("_", 1)[-1]
            in (*_ANNIVERSARY_PROGRESS_REGIONS, "random")
        ):
            # The main chest awards the regional Forfeit Chest. Opening that
            # inventory chest is the one source of the matching progress.
            region = loot_list_id.rsplit("_", 1)[-1]
            rng = random.SystemRandom()
            if arena_region in _ANNIVERSARY_PROGRESS_REGIONS:
                region = arena_region
            elif region == "random":
                chest_names = " ".join(
                    str(getattr(definition, field, "") or "").casefold()
                    for field in (
                        "instance_id", "template_id", "chest_id",
                    )
                )
                region = next((
                    candidate
                    for candidate in _ANNIVERSARY_PROGRESS_REGIONS
                    if f"e_anniversary_monsterwave_{candidate}" in chest_names
                ), "") or rng.choice(_ANNIVERSARY_PROGRESS_REGIONS)
            try:
                entries = load_prop_loot_catalog().entries(loot_list_id)
            except (OSError, ValueError) as exc:
                _log(
                    f"Anniversary arena loot catalog unavailable: "
                    f"{type(exc).__name__}: {exc}"
                )
                entries = None
            if entries is None:
                _log(
                    f"no local loot table for Anniversary arena chest "
                    f"{definition.instance_id!r} ({loot_list_id!r})"
                )
                return 0
            specifications = list(self._roll_map_chest_loot(s, entries))
            regional_chest_id = f"e_anniversary_progress_chest_{region}_00"
            regional_chest_amount = 0
            normalized = []
            for item_id, amount in specifications:
                item_id = str(item_id)
                if item_id.casefold().startswith("e_anniversary_progress_chest_"):
                    match = re.fullmatch(
                        r"e_anniversary_progress_chest_([a-z0-9_]+)_00",
                        item_id.casefold(),
                    )
                    if match and arena_region not in _ANNIVERSARY_PROGRESS_REGIONS:
                        region = match.group(1)
                        regional_chest_id = item_id
                    regional_chest_amount += max(0, int(amount))
                else:
                    normalized.append((item_id, amount))
            specifications = normalized
            if regional_chest_amount <= 0:
                # Regional tables guarantee this chest. Keep that guarantee
                # even when a partial local catalog omits its amount row.
                regional_chest_amount = 1
            specifications.append((regional_chest_id, regional_chest_amount))
            difficulty = max(
                0, min(7, int(selected_map_difficulty(s) or 0)),
            )
            specifications.extend(_anniversary_arena_bonus_rewards(
                region, difficulty, main_chest=True,
            ))
        elif loot_list_id in {
            "chest_e_chr_vending_machine_progress",
            "chest_e_chr_vending_machine_random",
        }:
            # Honey Cookies are the Christmas event's progress collectible,
            # not the separate e_chr_2012_food_03 Pepper Cake consumable.
            # Award the event bar amount directly; the three collectible
            # templates in this release all advance the same bar, so apply
            # only one of the rolled entries.
            entries = load_prop_loot_catalog().entries(loot_list_id)
            if entries is None:
                _log(f"no local loot table for winter event vending machine {loot_list_id!r}")
                return 0
            progress_entries = tuple(entry for entry in entries if entry.event_progress)
            item_entries = tuple(entry for entry in entries if not entry.event_progress)
            if progress_entries:
                progress_rolls = self._roll_map_chest_loot(s, progress_entries)
                if progress_rolls:
                    event_progress_reward = progress_rolls[0]
            specifications = (
                list(self._roll_map_chest_loot(s, item_entries))
                if item_entries else []
            )
            if not specifications and event_progress_reward is None:
                _log(f"winter event vending machine {loot_list_id!r} rolled no reward")
                return 0
        elif loot_list_id == "e_chr_big_present_01":
            # Kingshill's event present grants three actual Legendary items;
            # LootGenItem templates cannot stand in for equipment on the
            # ground, so roll each item for the opening character's class and
            # level, while its fixed rewards come from the prop-loot catalog.
            from dso_server.protocol.world_loot_protocol import (
                roll_equipment_reward,
            )

            entries = load_prop_loot_catalog().entries(loot_list_id)
            if entries is None:
                _log("no local loot table for the Kingshill Winter Solstice present")
                return 0
            specifications = list(self._roll_map_chest_loot(s, entries))
            rng = random.SystemRandom()
            with s.flow_lock:
                character = s.gameplay_character
                class_name = CLASS_NAMES[
                    int(getattr(character, "class_id", 0))
                ].lower()
                player_level = max(
                    1, int(getattr(character, "level", 1) or 1),
                )
            equipment_rolls = [
                roll_equipment_reward(
                    self.static_database_path,
                    class_name=class_name,
                    item_level=player_level,
                    rarity="Epic",
                    rng=rng,
                )
                for _ in range(3)
            ]
        elif loot_list_id in _DRAGAN_REWARD_CHEST_LOOT_LISTS:
            # The twelve Dragan map-quest chests use retail server-side loot
            # tables. Equipment is rolled for the opener and stamped with the
            # exact selected map item tier before its enchantments are built.
            entries = load_prop_loot_catalog().entries(loot_list_id)
            if entries is None:
                _log(f"no local loot table for Dragan relic chest {loot_list_id!r}")
                return 0
            specifications = list(self._roll_map_chest_loot(s, entries))
            with s.flow_lock:
                character = s.gameplay_character
                class_name = CLASS_NAMES[
                    int(getattr(character, "class_id", 0))
                ].lower()
                player_level = max(
                    1, int(getattr(character, "level", 1) or 1),
                )
                map_difficulty = max(
                    0, int(selected_map_difficulty(s) or 0),
                )
            from dso_server.protocol.world_loot_protocol import (
                roll_equipment_reward,
            )

            rng = random.SystemRandom()

            def roll_dragon_equipment(
                    rarity: str, slot_types: tuple[str, ...] = (),
            ):
                return roll_equipment_reward(
                    self.static_database_path,
                    class_name=class_name,
                    item_level=player_level,
                    rarity=rarity,
                    slot_types=slot_types,
                    rng=rng,
                )

            weaponmod_appearance = {
                "warrior": "warrior_weaponmod_03",
                "mage": "mage_weaponmod_03",
                "ranger": "ranger_weaponmod_03",
                "dwarf": "dwarf_weaponmod_03",
            }.get(class_name, "warrior_weaponmod_03")
            if loot_list_id == "e_dra_03_rewardchest_02":
                # The extracted DB4 provides Dragan torso variants T1-T3.
                # Keep that authored family aligned with the selected tier;
                # ordinary equipment below carries the full map tier in its
                # item state, including tiers above the legacy T3 set cap.
                set_tier = max(1, min(3, map_difficulty))
                torso_template = (
                    f"{class_name}_unique_torso_dragan_set_01_T{set_tier}"
                )
                specifications = [
                    (template_id, amount)
                    for template_id, amount in specifications
                    if "_unique_torso_dragan_set_01_t" not in
                    str(template_id).casefold()
                ]
                specifications.append((torso_template, 1))
            elif loot_list_id == "e_dra_03_rewardchest_01":
                ring = roll_equipment_reward(
                    self.static_database_path,
                    class_name=class_name,
                    item_level=player_level,
                    rarity="Epic",
                    slot_types=("RingSlot",),
                    rng=rng,
                )
                equipment_rolls = [
                    replace(ring, appearance="all_ring_04"),
                    *(
                        replace(
                            roll_equipment_reward(
                                self.static_database_path,
                                class_name=class_name,
                                item_level=player_level,
                                rarity="Epic",
                                slot_types=("WeaponModSlot",),
                                rng=rng,
                            ),
                            appearance=weaponmod_appearance,
                        )
                        for _ in range(2)
                    ),
                ]
            elif loot_list_id == "e_dra_03_rewardchest_07":
                equipment_rolls = [
                    replace(
                        roll_dragon_equipment(
                            "Epic", ("WeaponModSlot",),
                        ),
                        appearance=weaponmod_appearance,
                    ),
                    replace(
                        roll_dragon_equipment("Epic", ("AmuletSlot",)),
                        appearance="all_amulet_06",
                    ),
                ]
            elif loot_list_id == "e_dra_03_rewardchest_09":
                equipment_rolls = [
                    roll_dragon_equipment("Rare", ("LeftHandSlot",)),
                ]
            elif loot_list_id == "e_dra_03_rewardchest_12":
                equipment_rolls = [
                    roll_dragon_equipment("Rare")
                    for _ in range(3)
                ]
        elif loot_list_id == _BLOOD_CHEST_LOOT_LIST:
            specifications = [
                ("money_rc", 10),
            ]
            gem_count = random.SystemRandom().randint(4, 5)
            specifications.extend(
                (random.SystemRandom().choice(_BLOOD_CHEST_GEM_TEMPLATES), 1)
                for _ in range(gem_count)
            )
        elif loot_list_id in _ABANDONED_TREASURE_LOOT_LISTS:
            try:
                entries = load_prop_loot_catalog().entries(loot_list_id)
            except (OSError, ValueError) as exc:
                _log(f"prop loot catalog unavailable: {type(exc).__name__}: {exc}")
                entries = None
            if entries is None:
                _log(
                    f"no local loot table for chest {definition.instance_id!r} "
                    f"({loot_list_id!r}); no rewards spawned"
                )
                return 0
            # Abandoned Treasure: coins scale with map difficulty through the
            # catalog's map_difficulty_multiplier. On top of that, retail
            # handed out an extraordinary (Rare) item 15% of the time.
            specifications = list(self._roll_map_chest_loot(s, entries))
            equipment_rolls = self._roll_abandoned_treasure_equipment(s)
        elif loot_list_id in {
            "chest_lootlist_magic", "chest_lootlist_rare",
            "chest_lootlist_epic",
        }:
            # The item database exposes these chests' possible contents but
            # not the retail server's loot-list rows. The archived R163+
            # reward table documents minimum equipment counts of 2 / 3 / 5
            # for the 5 / 25 / 100 lockpick tiers. 2019-2020 player reports
            # describe much weaker legendary-chest quality after R214, so the
            # five-item chest uses one top-tier roll plus lower-tier gear.
            # Exact post-R214 loot composition and side-reward probabilities
            # were never published; this is a conservative local balance.
            from dso_server.protocol.chest_loot_protocol import roll_chest_contents

            tier = {
                "chest_lootlist_magic": (
                    "magic", 1_000, "ammunition_damage_common",
                    (("magic", 2),),
                ),
                "chest_lootlist_rare": (
                    "rare", 10_000, "ammunition_damage_rare",
                    (("rare", 3),),
                ),
                "chest_lootlist_epic": (
                    "epic", 100_000, "ammunition_damage_epic",
                    (("epic", 1), ("rare", 2), ("magic", 2)),
                ),
            }[loot_list_id]
            rarity, jackpot_amount, essence_id, equipment_counts = tier
            rng = random.SystemRandom()
            with s.flow_lock:
                character = s.gameplay_character
            class_name = CLASS_NAMES[int(getattr(character, "class_id", 0))].lower()
            player_level = max(1, int(getattr(character, "level", 1)))
            from dso_server.protocol.world_loot_protocol import roll_equipment_reward

            equipment_rolls = []
            for equipment_rarity, count in equipment_counts:
                for _ in range(count):
                    equipment_rolls.append(roll_equipment_reward(
                        self.static_database_path,
                        class_name=class_name,
                        item_level=player_level,
                        rarity=equipment_rarity.capitalize(),
                        rng=rng,
                    ))
            specifications = [(essence_id, 100)]
            if rng.random() < 0.25:
                gem_bag = roll_chest_contents(
                    self.static_database_path,
                    "lootbox_gems_d",
                    player_level=player_level,
                    class_name=class_name,
                    rng=rng,
                )
                specifications.extend(
                    (reward.definition.template_id, int(reward.amount))
                    for reward in gem_bag.rewards
                )
            if rng.random() < 0.25:
                specifications.append(("money_vc_gold", 1))
            # The regular return is 20% of the 50 RC-per-lockpick baseline
            # (five lockpicks cost 250 RC, so the normal return is 50 RC).
            # A jackpot replaces that regular return.
            andermant_reward = (
                jackpot_amount if rng.random() < 0.01
                else round(0.20 * 50 * max(0, int(definition.key_amount)))
            )
            if andermant_reward:
                specifications.append(("money_rc", andermant_reward))
        elif loot_list_id in _ANNIVERSARY_ARENA_EQUIPMENT_LOOT_LISTS:
            # The 2019 Anniversary page says the smaller arena chests drop
            # regional equipment, but does not publish their server-side
            # item tables or chances. Keep the props functional with two
            # class/level-eligible Rare items per chest; map difficulty still
            # controls the enchantment tier below.
            from dso_server.protocol.world_loot_protocol import (
                roll_equipment_reward,
            )

            rng = random.SystemRandom()
            with s.flow_lock:
                character = s.gameplay_character
                class_name = CLASS_NAMES[
                    int(getattr(character, "class_id", 0))
                ].lower()
                item_level = max(
                    1, int(getattr(character, "level", 1) or 1),
                )
            specifications = []
            if not arena_region:
                arena_region = "random"
            if arena_region == "random":
                arena_region = rng.choice(_ANNIVERSARY_PROGRESS_REGIONS)
            specifications.extend(_anniversary_arena_bonus_rewards(
                arena_region,
                selected_map_difficulty(s),
                main_chest=False,
            ))
            equipment_rolls = [
                roll_equipment_reward(
                    self.static_database_path,
                    class_name=class_name,
                    item_level=item_level,
                    rarity="Rare",
                    rng=rng,
                    drop_region=_ANNIVERSARY_ARENA_EQUIPMENT_REGIONS.get(
                        arena_region, (),
                    ),
                )
                for _ in range(2)
            ]
        else:
            try:
                entries = load_prop_loot_catalog().entries(loot_list_id)
            except (OSError, ValueError) as exc:
                _log(f"prop loot catalog unavailable: {type(exc).__name__}: {exc}")
                entries = None
            if entries is None:
                _log(
                    f"no local loot table for chest {definition.instance_id!r} "
                    f"({loot_list_id!r}); no rewards spawned"
                )
                return 0
            map_difficulty_tier_item_ids = {
                str(item_id).casefold()
                for entry in entries
                if entry.map_difficulty_tier
                for item_id in (
                    entry.item_id,
                    *(
                        item_id
                        for options in entry.item_options_by_class.values()
                        for item_id in options
                    ),
                    *entry.item_options,
                )
                if item_id
            }
            specifications = list(self._roll_map_chest_loot(s, entries))
            if not specifications:
                _log(f"chest {definition.instance_id!r} rolled no rewards")
                return 0
        # Retail drops a chest's loot around the clicking player, not the
        # chest (see gameplay/prop_loot.py).
        with s.flow_lock:
            encounter = s.gameplay_monster_encounter
            last_move = s.gameplay_last_move
            map_id = str(s.gameplay_map or "")
            character = getattr(s, "gameplay_character", None)
            map_difficulty = selected_map_difficulty(s)
            class_name = CLASS_NAMES.get(
                int(getattr(character, "class_id", 0)), ""
            ).casefold()
        player_level = max(1, int(getattr(character, "level", 1)))
        chest_position = tuple(float(value) for value in definition.position)
        origin = chest_position
        geometry = encounter
        if geometry is None and map_id:
            try:
                geometry = load_local_player_only_encounter(
                    self.static_database_path, map_id,
                )
            except (OSError, ValueError):
                pass
        if geometry is not None and last_move is not None:
            origin = geometry.coordinate_frame.wire_to_world(
                last_move.relative_position
            )
        item_rows = prime_world_loot_cache(self.static_database_path).items_by_id
        # A map chest can grant much larger stacks than the item's authored
        # MaxStackSize (for example, 10,000 Winter Solstice cookies). World
        # ItemInfo and pickup both represent one stack, so materialize the
        # reward as legal stacks before placing the drops in the world.
        split_specifications = []
        for template_id, amount in specifications:
            row = item_rows.get(str(template_id), {})
            remaining = max(0, int(amount))
            if str(row.get("ItemCategory") or "").casefold() == "currency":
                # Currency drops credit the wallet by their amount; the DB's
                # MaxStackSize=1 describes inventory slots, not ground drops.
                if remaining > 0:
                    split_specifications.append((template_id, remaining))
                continue
            max_stack = max(1, int(row.get("MaxStackSize") or 1))
            while remaining > 0:
                stack_amount = min(remaining, max_stack)
                split_specifications.append((template_id, stack_amount))
                remaining -= stack_amount
        specifications = split_specifications
        positions = chest_drop_positions(
            origin, len(specifications) + len(equipment_rolls),
        )
        ground_projector = None
        if (
            geometry is not None
            and loot_list_id != "e_chr_big_present_01"
        ):
            ground_projector = lambda position: ground_world_loot_position(
                geometry, origin, position, fallback_position=chest_position,
            )
            positions = tuple(map(ground_projector, positions))
        # A chest opened on top of an old pile used to place its rewards on the
        # same coordinates as the items already lying there. The retail cell
        # layout is kept (0.66 m); only cells that collide with older loot are
        # pushed clear, and the push is re-projected onto the walkable floor.
        with s.flow_lock:
            ground_loot = tuple(s.gameplay_world_loot.values())
        positions = separate_from_ground_loot(
            positions,
            nearby_ground_loot_positions(ground_loot, origin),
            clearance=0.55,
            position_projector=ground_projector,
        )
        try:
            drops = []
            for (template_id, amount), position in zip(
                specifications, positions[:len(specifications)],
            ):
                item_definition = load_purchase_item_definition(
                    self.static_database_path, template_id,
                )
                item = _new_item(item_definition, 0, amount, player_level)
                if (
                    (
                        template_id.casefold() in map_difficulty_tier_item_ids
                        or loot_list_id in _DRAGAN_REWARD_CHEST_LOOT_LISTS
                    )
                    and item_definition.slot_types
                ):
                    from dso_server.protocol.inventory_codec import InventoryInfo
                    from dso_server.protocol.inventory_economy_protocol import (
                        refresh_inventory_economy_values,
                    )
                    from dso_server.protocol.world_loot_protocol import (
                        roll_new_equipment_enchantments,
                    )

                    rng = random.SystemRandom()
                    if loot_list_id in _DRAGAN_REWARD_CHEST_LOOT_LISTS:
                        item.field_38 = max(0, int(map_difficulty))
                    item.field_18 = rng.randrange(1, 0x8000)
                    item.field_3c = bool(
                        item.field_08
                        and item_rows.get(template_id, {}).get("NeedsIdentify")
                    )
                    temporary_inventory = InventoryInfo(items=[item])
                    roll_new_equipment_enchantments(
                        self.static_database_path,
                        temporary_inventory,
                        (int(item.item_id),),
                        class_name=class_name,
                        map_difficulty=map_difficulty,
                        rng=rng,
                    )
                    refresh_inventory_economy_values(
                        self.static_database_path,
                        temporary_inventory,
                        item_ids=(int(item.item_id),),
                        force_melt_value=True,
                    )
                item.field_100 = position
                # The Key of Prowess is authored as AutoPickUp=Privileged in
                # static.db4, which the server's proximity collector does not
                # treat as an unconditional pickup. A Mighty Threat chest keys
                # should go straight into the bag once the chest is opened.
                auto_pick_up = (
                    "None"
                    if loot_list_id == "e_chr_big_present_01"
                    else (
                        "All"
                        if template_id.casefold() in _DTU_SUPERCHEST_JEWEL_IDS
                        or template_id.casefold() == "premium_teaser_one_week"
                        or template_id.casefold() == "scaling_dungeon_boss_key_01"
                        else str(
                            item_rows.get(template_id, {}).get("AutoPickUp")
                            or (
                                "All"
                                if item_definition.item_category == "Currency"
                                else "None"
                            )
                        )
                    )
                )
                drops.append(WorldLootDrop(
                    item,
                    item_definition.item_category,
                    auto_pick_up,
                    force_auto_pickup=(
                        loot_list_id == "e_anniversary_egg"
                        or bool(
                            _anniversary_golden_jackpot_reward_key(
                                template_id,
                            )
                        )
                    ),
                    notify_pickup=(
                        loot_list_id == "e_anniversary_egg"
                        or bool(
                            _anniversary_golden_jackpot_reward_key(
                                template_id,
                            )
                        )
                    ),
                ))
            if equipment_rolls:
                from dso_server.protocol.inventory_codec import InventoryInfo
                from dso_server.protocol.inventory_economy_protocol import (
                    refresh_inventory_economy_values,
                )
                from dso_server.protocol.world_loot_protocol import (
                    _roll_item_tier,
                    roll_new_equipment_enchantments,
                )

                with s.flow_lock:
                    character = s.gameplay_character
                    class_name = CLASS_NAMES[
                        int(getattr(character, "class_id", 0))
                    ].lower()
                    difficulty = selected_map_difficulty(s)
                for roll, position in zip(
                    equipment_rolls, positions[len(specifications):],
                ):
                    item_definition = load_purchase_item_definition(
                        self.static_database_path, roll.template_id,
                    )
                    item = _new_item(
                        item_definition, 0, 1, int(roll.item_level),
                    )
                    item.field_08 = int(roll.rarity)
                    item.item_level = int(roll.item_level)
                    if loot_list_id in {
                        "chest_lootlist_magic", "chest_lootlist_rare",
                        "chest_lootlist_epic",
                    }:
                        item.field_38 = _roll_item_tier(
                            prime_world_loot_cache(self.static_database_path),
                            map_difficulty,
                            rng,
                        )
                    if loot_list_id in _DRAGAN_REWARD_CHEST_LOOT_LISTS:
                        item.field_38 = max(0, int(difficulty))
                    item.field_18 = rng.randrange(1, 0x8000)
                    item.field_3c = bool(
                        roll.rarity > 0
                    and item_rows.get(roll.template_id, {}).get(
                        "NeedsIdentify"
                    )
                    )
                    item.field_80 = str(roll.appearance or "")
                    item.field_100 = position
                    temporary_inventory = InventoryInfo(items=[item])
                    roll_new_equipment_enchantments(
                        self.static_database_path,
                        temporary_inventory,
                        (int(item.item_id),),
                        class_name=class_name,
                        map_difficulty=difficulty,
                        rng=rng,
                    )
                    refresh_inventory_economy_values(
                        self.static_database_path,
                        temporary_inventory,
                        item_ids=(int(item.item_id),),
                        force_melt_value=True,
                    )
                    drops.append(WorldLootDrop(
                        item,
                        item_definition.item_category,
                        (
                            "None"
                            if loot_list_id == "e_chr_big_present_01"
                            else str(
                                item_rows.get(roll.template_id, {}).get("AutoPickUp")
                                or "None"
                            )
                        ),
                        force_auto_pickup=(loot_list_id == "e_anniversary_egg"),
                        notify_pickup=(loot_list_id == "e_anniversary_egg"),
                    ))
        except (OSError, ValueError, sqlite3.Error) as exc:
            _log(
                f"cannot build rewards for chest {definition.instance_id!r}: "
                f"{type(exc).__name__}: {exc}"
            )
            return 0
        instance_key = CharacterService._gameplay_instance_key(s)
        with self.gameplay_world_lock:
            counters = getattr(self, "gameplay_world_next_item_ids", None)
            if counters is None:
                counters = self.gameplay_world_next_item_ids = {}
            with s.flow_lock:
                first = max(
                    int(getattr(s, "gameplay_next_item_id", RUNTIME_ITEM_ID_BASE)),
                    int(counters.get(instance_key, RUNTIME_ITEM_ID_BASE)),
                )
            end = first + len(drops)
            counters[instance_key] = end
            counters[map_id] = max(end, int(counters.get(map_id, RUNTIME_ITEM_ID_BASE)))
            with s.flow_lock:
                for offset, drop in enumerate(drops):
                    item_id = first + offset
                    drop.item.item_id = item_id
                    drop.item.field_18 = item_id & 0xFFFF
                    s.gameplay_world_loot[item_id] = drop
                s.gameplay_next_item_id = max(
                    int(getattr(s, "gameplay_next_item_id", RUNTIME_ITEM_ID_BASE)),
                    end,
                )
        CharacterService._reconcile_world_loot_visibility(
            s, label="map-chest-loot",
        )
        if loot_list_id != "e_chr_big_present_01":
            if last_move is not None:
                CharacterService._pickup_nearby_auto_loot(
                    s, last_move.relative_position,
                )
            elif encounter is not None and origin is not None:
                CharacterService._pickup_nearby_auto_loot(
                    s, encounter.coordinate_frame.world_to_wire(origin),
                )
        if loot_list_id == _DTU_SUPERCHEST_LOOT_LIST:
            # Old drops can push the new jewel or Premium teaser beyond the
            # normal auto-pick radius. Collect these rewards through the same
            # inventory and persistence path as an ordinary pickup.
            with s.flow_lock:
                guaranteed_reward_ids = tuple(
                    item_id
                    for item_id, drop in s.gameplay_world_loot.items()
                    if (
                        str(drop.item.template_id).casefold()
                        in _DTU_SUPERCHEST_JEWEL_IDS
                        or str(drop.item.template_id).casefold()
                        == "premium_teaser_one_week"
                    )
                )
            for item_id in guaranteed_reward_ids:
                CharacterService._pickup_world_item(
                    s, item_id, automatic=True,
                )
        progress_credited = False
        if event_progress_reward is not None:
            collectible_id, amount = event_progress_reward
            progress_credited = CharacterService._advance_event_progress(
                self,
                s,
                collectible_id=collectible_id,
                amount=amount,
            )
            if progress_credited:
                _log(
                    f"credited {amount} christmas_2012 event progress from "
                    f"{definition.instance_id!r}"
                )
            else:
                _log(
                    f"could not credit christmas_2012 event progress from "
                    f"{definition.instance_id!r}"
                )
        if drops and anniversary_golden_jackpot_reward_key:
            reward_claim_key = _anniversary_golden_jackpot_claim_key(
                s, anniversary_golden_jackpot_reward_key,
            )
            if reward_claim_key:
                with s.flow_lock:
                    claims = dict(s.gameplay_timed_offer_purchases)
                    claims[reward_claim_key] = 1
                    s.gameplay_timed_offer_purchases = claims
        if drops:
            _log(
                f"spawned {len(drops)} reward item(s) from "
                f"{definition.instance_id!r} for player session"
            )
        return len(drops) if drops else int(progress_credited)

    def _roll_ingredient_loot(self, s: Session, definition) -> list[tuple[str, int]]:
        """Roll ingredient items (ores/herbs) scaled by map difficulty."""

        template_id = str(getattr(definition, "template_id", "") or "").strip()
        from dso_server.protocol.world_loot_protocol import possible_reward_rates

        access_id = str(getattr(s, "gameplay_map_access_id", "") or "")
        rate = possible_reward_rates(access_id)["ingredient"]
        rng = random.SystemRandom()
        if rng.random() >= rate:
            return []
        difficulty = selected_map_difficulty(s)
        # Map difficulty to ingredient rarity tier (1, 2, or 3):
        # Difficulty <= 1: tier 1 (Normal / Painful) -> rarity_01
        # Difficulty 2..3: tier 2 (Excruciating / Fatal) -> rarity_02
        # Difficulty >= 4: tier 3 (Infernal I..VII / Bloodshed) -> rarity_03
        if difficulty <= 1:
            tier = 1
        elif difficulty <= 3:
            tier = 2
        else:
            tier = 3
        item_id = self._ingredient_item_id_for_prop(template_id, tier)
        if not item_id:
            return []
        amount = rng.randint(1, 2)
        return [(item_id, amount)]

    @staticmethod
    def _ingredient_item_id_for_prop(template_id: str, tier: int) -> str:
        rarity_str = f"rarity_{tier:02d}"
        clean = str(template_id or "").strip()
        if clean.casefold().startswith("ore_"):
            base = re.sub(r"_\d+$", "", clean)
            return f"{base}_{rarity_str}"
        elif clean.casefold().startswith("herb_"):
            return f"{clean}_{rarity_str}"
        return ""

    def _roll_abandoned_treasure_equipment(self, s: Session):
        """The 15% extraordinary item of an Abandoned Treasure chest.

        Retail tooltips call the tier "extraordinary"; the internal rarity is
        ``Rare``. The item level follows the map's monster level, and the
        difficulty tier decides how many rare candidates are rolled (the best
        one is kept): 1 roll up to difficulty 3, 2 rolls at 4-7, 3 rolls at
        8+. Deeper lair routes therefore have a better extraordinary
        without changing the 15% drop chance itself.
        """

        with s.flow_lock:
            character = getattr(s, "gameplay_character", None)
            difficulty = selected_map_difficulty(s)
            monster_level = selected_map_level(s)
        if character is None:
            return []
        rng = random.SystemRandom()
        if rng.random() >= _ABANDONED_TREASURE_EXTRAORDINARY_CHANCE:
            return []
        from dso_server.protocol.world_loot_protocol import roll_equipment_reward

        class_name = CLASS_NAMES[
            int(getattr(character, "class_id", 0))
        ].lower()
        item_level = max(1, int(monster_level or character.level or 1))
        rolls = 1 + min(2, max(0, int(difficulty)) // 4)
        candidates = [
            roll_equipment_reward(
                self.static_database_path,
                class_name=class_name,
                item_level=item_level,
                rarity="Rare",
                rng=rng,
            )
            for _ in range(rolls)
        ]
        best = max(candidates, key=lambda roll: (roll.item_level, -roll.rarity))
        return [best]

    def _roll_map_chest_loot(self, s: Session, entries) -> tuple[tuple[str, int], ...]:
        """Roll a catalog chest list for the clicking player.

        Event progress entries drop the page item this player is collecting
        for each event whose progress applies on the map, the same scope
        monster kills use.
        """

        with s.flow_lock:
            character = s.gameplay_character
            map_id = str(s.gameplay_map or "")
            access_id = str(getattr(s, "gameplay_map_access_id", None) or "")
            event_map_id = str(
                getattr(s, "gameplay_map_access_group_id", None)
                or access_id or map_id
            )
            participation = dict(s.gameplay_event_participation)
            progress = dict(getattr(s, "gameplay_event_progress", None) or {})
            event_catalog = s.gameplay_event_catalog
            map_difficulty = selected_map_difficulty(s)
            class_name = (
                CLASS_NAMES.get(int(character.class_id), "").casefold()
                if character is not None else ""
            )
            attire_effects = ()
            if getattr(s, "gameplay_active_costume", "") in MOON_ATTIRE_BY_ITEM:
                instance_id = s.gameplay_active_costume_effect_instance_id
                entry = s.gameplay_persistent_status_effects.get(instance_id)
                expiry = s.gameplay_timed_status_effect_expiries.get(instance_id, 0)
                if entry is not None and expiry > time.time():
                    attire_effects = (entry,)
        if event_catalog is None:
            event_catalog = CharacterService._event_catalog(self)
        active_event_ids = event_catalog.active_template_ids()
        player_level = max(1, int(getattr(character, "level", 1) or 1))
        collectibles = event_catalog.map_event_collectibles(
            map_id=event_map_id,
            map_aliases=(map_id, access_id),
            player_level=player_level,
            participation=participation,
            progress=progress,
            map_difficulty=map_difficulty,
        )
        drops = roll_prop_loot(
            entries,
            player_level=player_level,
            rng=random.SystemRandom(),
            event_collectibles=collectibles,
            map_difficulty=map_difficulty,
            class_name=class_name,
            map_id=map_id,
            map_aliases=(event_map_id, access_id),
            active_events=active_event_ids,
        )
        if attire_effects:
            return tuple(
                (item_id, event_catalog.modified_drop_amount(item_id, amount, attire_effects))
                for item_id, amount in drops
            )
        return drops

    @staticmethod
    def _prop_keys_missing(s: Session, definition) -> int:
        """How many of the prop's KeyId the player lacks for one use."""

        if not definition.spends_keys:
            return 0
        with s.flow_lock:
            inventory = s.gameplay_inventory
            carried = sum(
                int(item.amount) for item in getattr(inventory, "items", ())
                if item.template_id == definition.key_id
            )
        return max(0, int(definition.key_amount) - carried)

    @staticmethod
    def _spend_prop_keys(s: Session, definition) -> bool:
        """Take KeyAmount x KeyId for one use and publish the bag change.

        Retail kept the key stack's item id and sent the reduced stack
        (e_sar_chest_key 302 -> 301, same id) before the chest's loot.
        """

        with s.flow_lock:
            inventory = s.gameplay_inventory
            if inventory is None:
                return False
            builder = InventoryMutationBuilder(inventory, s.gameplay_next_item_id)
            try:
                builder.consume_template(
                    definition.key_id, int(definition.key_amount),
                    preserve_item_ids=True,
                )
            except ValueError as exc:
                _log(f"cannot spend keys for {definition.instance_id!r}: {exc}")
                return False
            mutation = builder.finish()
            s.gameplay_inventory = mutation.inventory
            s.gameplay_next_item_id = max(
                int(s.gameplay_next_item_id), int(mutation.next_item_id),
            )
        actor_id = CharacterService._inventory_actor_id(s)
        packet, packet_bits = encode_server_command_batch(tuple(
            ServerCommand(INVENTORY_INFO_COMMAND, record, actor_id)
            for record in (mutation.delta, mutation.final)
        ), include_terminator=True)
        CharacterService._send_world_loot_state_batch(
            s, packet, packet_bits, label="prop-key-inventory",
        )
        CharacterService._request_account_save(s, "chest key spent")
        return True

    @staticmethod
    def _publish_prop_state_for_viewer(
        s: Session, definition, state: int, *, label: str,
    ) -> None:
        """Send an individual PropUpdate and refreshed PropInfo."""
        update = PropUpdate(
            prop_id=definition.prop_id,
            state=int(state),
            actor_id=LOCAL_PLAYER_ACTOR_ID,
            counter=_session_game_tick(s),
            state_changed=True,
            operation=WIRE_PROP_OPERATION,
            task_index=0,
            keep_visual_state=False,
        )
        packet, packet_bits = encode_prop_update_batch((update,), actor_id=0)
        s.send_reliable_ordered((packet, packet_bits), track=True, label=label)
        _send_prop_info(
            s, (PropRuntimeState(definition, int(state)),),
            label=f"{label}-info",
        )

    @staticmethod
    def _restore_prop_for_viewer(s: Session, definition, *, label: str) -> None:
        """Put a prop the client already opened back to its active state."""
        CharacterService._publish_prop_state_for_viewer(
            s, definition, PROP_STATE_ACTIVE, label=label,
        )

    @staticmethod
    def _is_repeatable_anniversary_pinata(definition) -> bool:
        """Normal Anniversary pinatas reset after a successful loot roll.

        Hub golden pinatas use the separate ``e_anniversary_golden_pinata``
        templates, so they keep their authored one-shot behavior.
        """

        return any(
            str(getattr(definition, field, "") or "").casefold().startswith(
                "e_anniversary_pinata_"
            )
            for field in ("instance_id", "template_id")
        )

    def _reactivate_repeatable_anniversary_pinata(
        self, s: Session, runtime: MapEventRuntime, definition,
    ) -> None:
        """Clear this player's one-shot claim and reopen the pinata prop."""

        prop_id = int(definition.prop_id)
        with runtime.lock:
            runtime.individual_prop_usage.discard((
                _individual_prop_player_id(s), prop_id,
            ))
            live = runtime.props.get(prop_id)
            if live is not None and not definition.individual_usage:
                live.state = PROP_STATE_ACTIVE
        viewers = (
            (s,) if definition.individual_usage
            else self._map_event_sessions(runtime) or (s,)
        )
        for viewer in viewers:
            self._restore_prop_for_viewer(
                viewer, definition, label="anniversary-pinata-ready",
            )
        _log(
            f"re-armed Anniversary pinata {definition.instance_id!r} "
            f"after loot for character {_individual_prop_player_id(s)}"
        )

    def _handle_staging_signal(self, s: Session, payload: bytes) -> None:
        CharacterService._handle_simple_gameplay_command(s, payload, STAGING_SIGNAL_COMMAND)
        decoded = s.gameplay_client_command_state.get(STAGING_SIGNAL_COMMAND)
        signal_id = str(getattr(decoded, "signal_id", "") or "")
        runtime = getattr(s, "gameplay_map_event_runtime", None)
        if runtime is None or not signal_id:
            return
        # Grimmagstone's scene can report the exit edge as the ritual starts.
        # The authoritative gatekeeper-death handler opens this per-run exit;
        # neither a client report nor its saved-quest variant proves a kill.
        if map_key(runtime.map_id) == "pw001_grimmagstone_01_dun" and signal_id.casefold() in {
            "pw001_spawn_exit_signal", "pw001_spawn_exit_signal_b",
        }:
            _log(f"ignored premature client exit signal {signal_id!r}")
            return
        rule = runtime.catalog.rule(signal_id)
        if rule is None or not rule.enabled:
            return
        if rule.signal_type not in CLIENT_REPORTED_SIGNAL_TYPES:
            _log(
                f"ignored client report of server signal {signal_id!r}"
            )
            return
        _log(f"client reported signal {rule.signal_id!r} on {runtime.map_id}")
        self._emit_map_signal(s, runtime, rule.signal_id)

    def _handle_quest_trigger_signal(self, s: Session, payload: bytes) -> None:
        request = decode_quest_trigger_signal(
            payload, getattr(s, "current_message_bit_length", None)
        )
        with s.flow_lock:
            s.gameplay_client_command_state[QUEST_TRIGGER_SIGNAL_COMMAND] = request
        CharacterService._accept_gameplay_state_command(
            s, QUEST_TRIGGER_SIGNAL_COMMAND
        )
        _log(f"client reported trigger {request.trigger_id!r}")
        self._fire_map_signal(s, "PlayerHitTrigger", (request.trigger_id,))



    @staticmethod
    def _check_trigger_volumes(
            s: Session, wire_position, *, previous_wire_position=None) -> None:
        """Detect trigger-volume entry from the player's own movement."""

        runtime = getattr(s, "gameplay_map_event_runtime", None)
        if runtime is None:
            return
        frame = getattr(s, "gameplay_coordinate_frame", None)
        if frame is None:
            combat = getattr(s, "gameplay_combat_state", None)
            if combat is None:
                return
            frame = combat.encounter.coordinate_frame
        world = frame.wire_to_world(wire_position)
        CharacterService._check_christmas_challenge_freeze(s, world)
        if not runtime.content.trigger_volumes:
            return
        with runtime.lock:
            volumes = runtime.active_trigger_volumes()
        inside = {
            volume.row_id for volume in volumes if volume.contains(world)
        }
        with s.flow_lock:
            previous = set(getattr(s, "gameplay_trigger_volumes_inside", ()))
            previous_position = getattr(
                s, "gameplay_trigger_volumes_last_position", None
            )
            if previous_position is None:
                # The first movement packet can already be beyond a trigger
                # volume (especially after a map transfer). Sweep the path
                # from the authored entry position so that the initial
                # tutorial and other entry triggers cannot be skipped.
                previous_position = getattr(s, "gameplay_spawn_position", None)
            s.gameplay_trigger_volumes_inside = inside
            s.gameplay_trigger_volumes_last_position = world
        entered = inside - previous
        if previous_position is not None:
            entered.update(
                volume.row_id
                for volume in volumes
                if volume.row_id not in previous
                and volume.intersects_segment(previous_position, world)
            )
        if not entered:
            return
        # Both the volume id (server signal rules) and its TriggeredEventId
        # (quest explore tasks) are raised.
        trigger_ids = tuple(dict.fromkeys(
            value
            for volume in volumes if volume.row_id in entered
            for value in (volume.trigger_id, volume.triggered_event_id)
            if value
        ))
        _log(f"player entered trigger volume(s) {trigger_ids!r}")
        callback = getattr(s, "gameplay_presence_callback", None)
        if callback is not None:
            callback(s, ("map_signal", "PlayerHitTrigger", trigger_ids))

    @staticmethod
    def _check_christmas_challenge_freeze(s: Session, world_position) -> None:
        """Apply DB4 freeze volumes and clear their timer in authored safe spots."""

        map_id = map_key(getattr(s, "gameplay_map", ""))
        if map_id not in _CHRISTMAS_CHALLENGE_MAPS:
            return
        runtime = getattr(s, "gameplay_map_event_runtime", None)
        if runtime is None:
            return
        database_path = str(getattr(s, "gameplay_static_database_path", "") or "")
        if not database_path:
            combat = getattr(s, "gameplay_combat_state", None)
            database_path = str(getattr(
                getattr(combat, "encounter", None), "static_database_path", "",
            ) or "")
        if not database_path:
            return
        debuff_volumes, safe_volumes = _christmas_challenge_effect_volumes(
            database_path, map_id,
        )
        with runtime.lock:
            enabled = frozenset(runtime.enabled_event_sets)
            lit_save_spot_rows = frozenset(
                int(state.definition.row_id)
                for state in runtime.props.values()
                if state.state == PROP_STATE_USED
                and state.definition.instance_id.casefold() == "e_chr_save_spot"
            )
        def active(row):
            event_set = int(row[0])
            return event_set < 0 or event_set in enabled

        unsafe = any(
            active(row)
            and "debuff_aura" in str(row[2]).casefold()
            and _inside_authored_box(world_position, row[1])
            for row in debuff_volumes
        )
        safe = any(
            active(row) and len(row) > 3
            and int(row[3]) in lit_save_spot_rows
            and _inside_authored_box(
                world_position, row[1], radius=5.0,
            )
            for row in safe_volumes
        ) or any(
            active(row)
            and "clean_aura" in str(row[2]).casefold()
            and _inside_authored_box(world_position, row[1])
            for row in debuff_volumes
        )
        from dso_server.gameplay.local_combat_state import LocalCombatState
        combat = getattr(s, "gameplay_combat_state", None)
        if combat is None:
            return
        effect_id = next((
            int(effect_id)
            for effect_id, resource_id in getattr(combat, "_status_effect_names", {}).items()
            if str(resource_id).casefold() == _CHRISTMAS_CHALLENGE_FREEZE_EFFECT
        ), None)
        if effect_id is None:
            return
        with s.flow_lock:
            has_debuff = any(
                int(entry.effect_id) == effect_id
                for entry, expiry in s.gameplay_runtime_status_effects.values()
                if expiry is None or float(expiry) > time.perf_counter()
            )
        if safe and has_debuff:
            from dso_server.services.player_resources import PlayerResourceService
            PlayerResourceService._end_player_runtime_effects(
                s,
                lambda entry: int(entry.effect_id) == effect_id,
                label="christmas-challenge-safe-zone-cleanse",
            )
            return
        if not unsafe or safe or has_debuff:
            return
        with closing(sqlite3.connect(
            f"file:{Path(database_path).resolve().as_posix()}?mode=ro", uri=True,
        )) as database:
            definitions = LocalCombatState._load_victim_status_effects(
                database,
                f"{_CHRISTMAS_CHALLENGE_FREEZE_EFFECT},C:1.0,D:20.0",
            )
        if definitions:
            CharacterService._send_player_skill_status_effects(
                s,
                definitions,
                server_tick=_session_game_tick(s),
                label="christmas-challenge-freeze-debuff",
            )

    def _handle_prop_interaction(self, s: Session, payload: bytes) -> None:
        request = decode_prop_interaction(
            payload, getattr(s, "current_message_bit_length", None)
        )
        with s.flow_lock:
            s.gameplay_client_command_state[PROP_INTERACTION_COMMAND] = request
        CharacterService._accept_gameplay_state_command(
            s, PROP_INTERACTION_COMMAND
        )
        runtime = getattr(s, "gameplay_map_event_runtime", None)
        if runtime is None:
            _log(f"PropInteraction {request!r} without a map runtime")
            return
        if (getattr(s, "gameplay_match", None) is not None
                and getattr(s, "gameplay_match_callback", None) is not None):
            # A battleground claims its own props (fortress control points).
            with runtime.lock:
                candidate = runtime.props.get(int(request.prop_id))
            if candidate is not None and s.gameplay_match_callback(
                    s, ("match_prop_interaction", candidate.definition)):
                return
        reward_gate = _PARALLEL_WORLD_BOSS_REWARD_CHESTS.get(
            map_key(runtime.map_id)
        )
        if reward_gate is not None:
            with runtime.lock:
                candidate = runtime.props.get(int(request.prop_id))
                chest_definition = (
                    candidate.definition if candidate is not None else None
                )
                chest_unlocked = reward_gate[1] in runtime.boss_reward_chests_unlocked
            if (
                chest_definition is not None
                and chest_definition.instance_id.casefold()
                in PARALLEL_WORLD_REWARD_CHEST_INSTANCE_IDS
            ):
                # The matching repeatable quest's final reward switch is the
                # per-character authorization. Reject forged/stale clicks
                # before touching IndividualUsage or the loot path.
                if not CharacterService._quest_prop_operation(
                    s, chest_definition,
                ):
                    _log(
                        f"rejected boss reward chest interaction for a player "
                        f"without its active reward task on {runtime.map_id}"
                    )
                    return
                if not chest_unlocked:
                    # Keep the chest visible and restore its closed state after
                    # a premature click, before IndividualUsage can consume it.
                    self._restore_prop_for_viewer(
                        s, chest_definition, label="boss-chest-locked",
                    )
                    _log(
                        f"locked boss reward chest "
                        f"{chest_definition.instance_id!r} until "
                        f"{reward_gate[0]} dies"
                    )
                    return
        with runtime.lock:
            keyed = runtime.props.get(int(request.prop_id))
        if (
            keyed is not None
            and map_key(runtime.map_id) == "e_dra_03_dun_dojo_01"
            and str(keyed.definition.instance_id).casefold()
            == "e_dra_03_dojo_gong_01"
            and not self._dragon_dojo_kill_objective_complete(s)
        ):
            # The DB4 gong is one-shot. Reject an early click before
            # IndividualUsage changes its state or PlayerInteractedProp can
            # fire the map's CLOSE_MAP signal. Keep it active for the required
            # 80 kills, then let the authored wave controller run.
            self._restore_prop_for_viewer(
                s, keyed.definition, label="dragan-dojo-gong-locked",
            )
            _log(
                "rejected the Dojo gong before its 80-monster task completed; "
                "the one-shot prop remains active"
            )
            return
        keyed_first_use = bool(
            keyed is not None
            and keyed.definition.spends_keys
            and keyed.state == PROP_STATE_ACTIVE
            and (
                not keyed.definition.individual_usage
                or (
                    _individual_prop_player_id(s),
                    int(keyed.definition.prop_id),
                ) not in runtime.individual_prop_usage
            )
        )
        with runtime.lock:
            anniversary_region = runtime.anniversary_arena_region or "random"
            anniversary_run_completed = runtime.run_completed
        banner_region = (
            _anniversary_arena_banner_region(keyed.definition)
            if keyed is not None else ""
        )
        if (
            map_key(runtime.map_id) == _ANNIVERSARY_ARENA_MAP
            and banner_region
            and (
                banner_region != anniversary_region
                or anniversary_run_completed
            )
        ):
            with runtime.lock:
                live_banner = runtime.props.get(int(request.prop_id))
                if live_banner is not None:
                    live_banner.state = PROP_STATE_USED
            self._publish_prop_state_for_viewer(
                s, keyed.definition, PROP_STATE_USED,
                label="anniversary-arena-banner-locked",
            )
            _log(
                f"rejected Anniversary arena banner "
                f"{keyed.definition.instance_id!r} for variant "
                f"{anniversary_region!r}, completed={anniversary_run_completed}"
            )
            return
        claim_key = (
            _winter_present_claim_key(s, keyed.definition)
            if keyed is not None else ""
        )
        if (
            keyed is not None
            and keyed.state == PROP_STATE_ACTIVE
            and keyed.definition.instance_id.casefold()
            == "e_chr_big_present_01"
            and not claim_key
        ):
            self._restore_prop_for_viewer(
                s, keyed.definition, label="winter-present-event-inactive",
            )
            _log("rejected Winter Solstice present use while christmas_2012 is inactive")
            return
        if claim_key:
            with s.flow_lock:
                already_claimed = bool(
                    s.gameplay_timed_offer_purchases.get(claim_key, 0)
                )
            if already_claimed:
                with runtime.lock:
                    runtime.individual_prop_usage.add((
                        _individual_prop_player_id(s),
                        int(keyed.definition.prop_id),
                    ))
                self._publish_prop_state_for_viewer(
                    s, keyed.definition, PROP_STATE_USED,
                    label="winter-present-already-claimed",
                )
                _log(
                    f"rejected repeat Winter Solstice present use by "
                    f"character {_individual_prop_player_id(s)}"
                )
                return
        anniversary_claim_key = (
            _anniversary_golden_pinata_claim_key(s, keyed.definition)
            if keyed is not None else ""
        )
        if anniversary_claim_key:
            with s.flow_lock:
                already_claimed = bool(
                    s.gameplay_timed_offer_purchases.get(
                        anniversary_claim_key, 0,
                    )
                )
            if already_claimed:
                with runtime.lock:
                    runtime.individual_prop_usage.add((
                        _individual_prop_player_id(s),
                        int(keyed.definition.prop_id),
                    ))
                self._publish_prop_state_for_viewer(
                    s, keyed.definition, PROP_STATE_USED,
                    label="anniversary-golden-pinata-already-claimed",
                )
                _log(
                    f"rejected repeat Anniversary golden pinata "
                    f"{keyed.definition.instance_id!r} for character "
                    f"{_individual_prop_player_id(s)}"
                )
                return
        if keyed_first_use:
            missing = self._prop_keys_missing(s, keyed.definition)
            if missing:
                # Amphorae cost KeyAmount x KeyId (e_sar_chest_key) per use.
                self._restore_prop_for_viewer(
                    s, keyed.definition, label="prop-key-missing",
                )
                _log(
                    f"prop {keyed.definition.instance_id!r} needs "
                    f"{keyed.definition.key_amount}x {keyed.definition.key_id!r}; "
                    f"player is {missing} short"
                )
                return
        new_moon_recall_row = None
        if keyed_first_use and keyed is not None and (
            str(keyed.definition.instance_id).casefold()
            in NEW_MOON_RECALL_ALTAR_IDS
        ):
            new_moon_recall_row = self._new_moon_recall_spawn_row(
                runtime, keyed.definition,
            )
            if new_moon_recall_row is None:
                with runtime.lock:
                    live = runtime.props.get(int(request.prop_id))
                    if live is not None:
                        live.state = PROP_STATE_ACTIVE
                self._restore_prop_for_viewer(
                    s, keyed.definition, label="new-moon-recall-unavailable",
                )
                return
        with runtime.lock:
            requested_state = runtime.props.get(int(request.prop_id))
        if requested_state is None:
            _log(
                f"PropInteraction for unknown prop {request.prop_id} "
                f"({request.operation!r}) on {runtime.map_id}"
            )
            return
        requested_state, requested_operation = (
            CharacterService._quest_prop_state_for_player(s, requested_state)
        )
        requested_definition = requested_state.definition
        quest_variant = False
        with runtime.lock:
            existing = runtime.props.get(int(request.prop_id))
            if existing is None:
                _log(
                    f"PropInteraction for unknown prop {request.prop_id} "
                    f"({request.operation!r}) on {runtime.map_id}"
                )
                return
            quest_variant = bool(
                requested_definition != existing.definition
                and requested_operation
            )
            definition = requested_definition
            quest_operation = requested_operation
            if quest_operation is None:
                _log(
                    f"PropInteraction on quest prop {definition.instance_id!r} "
                    "that is not live for this player; ignored"
                )
                return
            # Quest progression is per character even when a plain quest
            # prop's template omits IndividualUsage. Keep its shared state
            # available to other eligible players; the quest log consumes
            # this placement only for the clicker's current switch.
            # Loot chests retain their authored instance-wide use rules.
            quest_usage = bool(
                definition is not None and quest_operation
                and (
                    definition.quest_switch_id
                    or definition.one_shot
                    or definition.individual_usage
                )
                and not (definition.loot_list_id or definition.chest_id)
            )
            if quest_variant:
                # This scene variant shares an actor id with another quest
                # phase. Consume it for this character only; mutating the
                # shared runtime winner would hide the other phase's prop.
                quest_usage = True
                result = (PropRuntimeState(definition, PROP_STATE_USED), True)
            elif definition is not None and (definition.individual_usage or quest_usage):
                usage_key = (
                    _individual_prop_player_id(s), int(definition.prop_id),
                )
                if (
                    existing.state == PROP_STATE_ACTIVE
                    and (quest_usage or usage_key not in runtime.individual_prop_usage)
                ):
                    if not quest_usage:
                        runtime.individual_prop_usage.add(usage_key)
                    result = (
                        PropRuntimeState(definition, PROP_STATE_USED), True,
                    )
                else:
                    result = (
                        PropRuntimeState(definition, PROP_STATE_USED), False,
                    )
            else:
                result = runtime.interact(request.prop_id)
            if result is not None and result[1]:
                CharacterService._quest_record_prop_usage(
                    s, definition, quest_operation,
                )
        if result is None:
            _log(
                f"PropInteraction for unknown prop {request.prop_id} "
                f"({request.operation!r}) on {runtime.map_id}"
            )
            return
        state, flipped = result
        definition = state.definition
        if (
            flipped and definition.spends_keys
            and not self._spend_prop_keys(s, definition)
        ):
            # The keys left the bag between the check and the use: undo it.
            with runtime.lock:
                if definition.individual_usage:
                    runtime.individual_prop_usage.discard((
                        _individual_prop_player_id(s), int(definition.prop_id),
                    ))
                else:
                    live = runtime.props.get(int(definition.prop_id))
                    if live is not None:
                        live.state = PROP_STATE_ACTIVE
            self._restore_prop_for_viewer(s, definition, label="prop-key-missing")
            return
        _log(
            f"prop {definition.instance_id!r} (id {definition.prop_id}, "
            f"operation {request.operation!r}) used; state now {state.state}"
            f"{' (changed)' if flipped else ''}"
        )
        if flipped or (
            map_key(runtime.map_id) == "e_dra_03_dun_dojo_01"
            and str(definition.instance_id).casefold()
            == "e_dra_03_dojo_gong_01"
        ):
            # A previous legitimate click may have consumed this one-shot
            # prop even if controller creation failed. Retry from the DB4
            # binding on later clicks; the controller-start guard is idempotent.
            self._spawn_dragon_event_state_object_monster(
                s, runtime, definition,
            )
        if flipped:
            self._spawn_pw022_gorgon_from_bust(s, runtime, definition)
        if flipped:
            self._spawn_secret_lair_boss_from_summon_prop(
                s, runtime, definition,
            )
        if (
            flipped
            and map_key(runtime.map_id) == "e_fullmoon_varholm_dun"
            and str(definition.instance_id).casefold()
            in FULL_MOON_VARGULF_ALTAR_IDS
        ):
            self._queue_fullmoon_vargulf_encounter(runtime)
        if flipped and new_moon_recall_row is not None:
            self._spawn_new_moon_boss_from_recall_altar(
                s, runtime, definition, new_moon_recall_row,
            )
        # Retail's reply to a click (docs/PROP_AND_TRIGGER_COMMANDS.md §6):
        # the clicking player's actor in the body, the new state, the game
        # tick, every flag false, trailing actor 0, then a one-record
        # PropInfo refreshing the same prop.
        remote_actor_id = int(getattr(s, "gameplay_remote_actor_id", 0) or 0)
        viewers = (
            (s,) if definition.individual_usage or quest_usage
            else self._map_event_sessions(runtime) or (s,)
        )
        for viewer in viewers:
            if (
                viewer is not s
                and CharacterService._quest_prop_operation(viewer, definition) is None
            ):
                continue
            update = PropUpdate(
                prop_id=definition.prop_id,
                state=int(state.state),
                actor_id=LOCAL_PLAYER_ACTOR_ID if viewer is s else remote_actor_id,
                counter=_session_game_tick(viewer),
                state_changed=False,
                operation=WIRE_PROP_OPERATION,
                task_index=0,
                keep_visual_state=False,
            )
            packet, packet_bits = encode_prop_update_batch((update,), actor_id=0)
            viewer.send_reliable_ordered(
                (packet, packet_bits), track=True, label="prop-update"
            )
        if flipped and (definition.loot_list_id or definition.chest_id or is_ingredient_prop(definition)):
            spawned = self._spawn_map_chest_loot(s, definition)
            if spawned and anniversary_claim_key:
                with s.flow_lock:
                    claims = dict(s.gameplay_timed_offer_purchases)
                    claims[anniversary_claim_key] = 1
                    s.gameplay_timed_offer_purchases = claims
                CharacterService._request_account_save(
                    s, "Anniversary golden pinata claimed", flush=True,
                )
            if (
                spawned
                and self._is_repeatable_anniversary_pinata(definition)
            ):
                self._reactivate_repeatable_anniversary_pinata(
                    s, runtime, definition,
                )
            claim_key = _winter_present_claim_key(s, definition)
            if spawned and claim_key:
                with s.flow_lock:
                    claims = dict(s.gameplay_timed_offer_purchases)
                    claims[claim_key] = 1
                    s.gameplay_timed_offer_purchases = claims
                CharacterService._request_account_save(
                    s, "Winter Solstice present claimed", flush=True,
                )
        if flipped:
            self._grant_parallel_world_materia_buff(
                s, runtime, definition,
            )
        if state.state == PROP_STATE_ACTIVE or flipped:
            self._grant_prop_ammunition_buff(s, runtime, definition)
            self._grant_pw004_cauldron_immunity(
                s, runtime, definition, quest_operation or request.operation,
            )
            CharacterService._quest_on_prop_interacted(
                self, s, definition.instance_id,
                # A prop can be reused by several quest tasks. Its definition
                # stores only one authored switch ID, while the live switch
                # depends on this player's active quest state. Resolve that
                # switch dynamically so later tasks receive their own event.
                quest_operation or request.operation, definition=definition,
            )
            self._fire_map_signal(
                s, "PlayerInteractedProp",
                (definition.instance_id, definition.template_id),
            )
            CharacterService._achievement_on_prop_interacted(
                self, s, definition.instance_id, definition.template_id,
            )

    def _grant_pw004_cauldron_immunity(
            self, s, runtime, definition, operation) -> None:
        """Apply Hagastove's poison immunity to the player using its cauldron."""

        if (
            map_key(runtime.map_id) != "pw004_hagastove_grotto_01_dun"
            or str(definition.instance_id).casefold() != "pw004_cauldron"
            or str(operation or "").casefold()
            != "pw004-pw005-pw006-n-re_pw004-pw005-pw006-interact-01"
        ):
            return
        effect_text = str(definition.status_effects or "").strip()
        if not effect_text:
            _log("PW004 cauldron has no StatusEffects definition")
            return
        try:
            database_uri = Path(self.static_database_path).resolve().as_uri()
            with closing(connect_with_legacy_maps(
                f"{database_uri}?mode=ro", uri=True,
            )) as database:
                definitions = LocalCombatState._load_victim_status_effects(
                    database, effect_text, default_trigger="immediate",
                )
            if not definitions:
                _log("could not resolve PW004 cauldron immunity effects")
                return
            CharacterService._send_player_skill_status_effects(
                s,
                definitions,
                server_tick=_session_game_tick(s),
                label="pw004-cauldron-immunity",
            )
        except (OSError, sqlite3.Error, TypeError, ValueError, AttributeError) as exc:
            _log(f"could not apply PW004 cauldron immunity: {exc}")

    def _grant_parallel_world_materia_buff(
            self, s, runtime, definition) -> None:
        """Apply the clicked PW materia buff to its current group instance."""

        if str(definition.instance_id).casefold() != (
            "pw_monster_event_materibuff_01"
        ):
            return
        effect_text = str(definition.status_effects or "").strip()
        if not effect_text:
            _log(
                f"materia buff prop on {runtime.map_id} has no StatusEffects"
            )
            return
        try:
            database_uri = Path(self.static_database_path).resolve().as_uri()
            with closing(connect_with_legacy_maps(
                f"{database_uri}?mode=ro", uri=True,
            )) as database:
                definitions = LocalCombatState._load_victim_status_effects(
                    database, effect_text, default_trigger="immediate",
                )
            if not definitions:
                _log(
                    f"could not resolve materia buff effects on {runtime.map_id}"
                )
                return

            # PW maps author this effect at ten minutes; gameplay's materia
            # pickup grants the requested fifteen-minute duration instead.
            duration_ticks = 15 * 60 * SERVER_TICKS_PER_SECOND
            definitions = tuple(
                replace(
                    definition,
                    duration_ticks=duration_ticks,
                    pvp_duration_ticks=duration_ticks,
                )
                for definition in definitions
            )

            character = getattr(s, "gameplay_character", None)
            store = getattr(self, "social_store", None)
            group = (
                store.group_for(int(character.character_id))
                if store is not None and character is not None else None
            )
            group_id = int(group.group_id) if group is not None else None
            viewers = []
            seen_viewers = set()
            for viewer in (s, *self._map_event_sessions(runtime)):
                if id(viewer) in seen_viewers:
                    continue
                seen_viewers.add(id(viewer))
                if viewer is not s:
                    if group_id is None:
                        continue
                    peer_character = getattr(
                        viewer, "gameplay_character", None,
                    )
                    if peer_character is None:
                        continue
                    peer_group = store.group_for(
                        int(peer_character.character_id),
                    )
                    if (
                        peer_group is None
                        or int(peer_group.group_id) != group_id
                    ):
                        continue
                viewers.append(viewer)

            applied = 0
            now = time.perf_counter()
            for viewer in viewers:
                pending = tuple(
                    definition for definition in definitions
                    if CharacterService._running_player_status_effect(
                        viewer, definition.effect_id, now=now,
                    ) is None
                )
                if not pending:
                    continue
                CharacterService._send_player_skill_status_effects(
                    viewer,
                    pending,
                    server_tick=_session_game_tick(viewer),
                    label="pw-materia-buff-prop",
                )
                applied += 1
            _log(
                f"granted fifteen-minute materia buff on {runtime.map_id} "
                f"to {applied} same-group map player(s); "
                "effect_ids="
                + ",".join(str(item.effect_id) for item in definitions)
            )
        except (OSError, sqlite3.Error, TypeError, ValueError, AttributeError) as exc:
            _log(f"could not grant materia buff: {exc}")

    def _grant_prop_ammunition_buff(self, s, runtime, definition) -> None:
        """Mirror authored state-object ammunition buffs into server combat."""

        map_id = map_key(runtime.map_id)
        template_id = str(definition.template_id or "").casefold()
        expected = None
        if map_id == "pw007_stonekeep_01_dun" and template_id == "pw007_mill":
            expected = ("pw007_miller_attack_buff", "AmmoType06")
        elif (
            map_id in {
                "e_newmoon_blakborg_white_dun",
                "e_newmoon_blakborg_black_dun",
            }
            and template_id in {"e_new_02_pot_white_01", "e_new_02_pot_black_01"}
        ):
            expected = ("e_new_01_fairy_buff", "AmmoType04")
        if expected is None:
            return
        expected_effect, expected_ammo = expected
        try:
            database_uri = Path(self.static_database_path).resolve().as_uri()
            with closing(connect_with_legacy_maps(
                f"{database_uri}?mode=ro", uri=True,
            )) as database:
                state = database.execute(
                    "SELECT COALESCE(StatusEffects, '') "
                    "FROM _Template_StateObject WHERE Id=? LIMIT 1",
                    (definition.template_id,),
                ).fetchone()
                if state is None:
                    return
                effect_names = tuple(
                    token.strip().split(",", 1)[0]
                    for token in str(state[0] or "").replace(";", ",").split(",")
                    if token.strip()
                )
                if expected_effect.casefold() not in {
                    name.casefold() for name in effect_names
                }:
                    return
                effect = database.execute(
                    "SELECT rowid - 1, COALESCE(StatusEffectDuration, 0) "
                    "FROM _Template_StatusEffect WHERE Id=? LIMIT 1",
                    (expected_effect,),
                ).fetchone()
            if effect is None:
                return
            effect_id, duration_seconds = int(effect[0]), max(
                0.0, float(effect[1] or 0.0),
            )
            from dso_server.gameplay.status_modifier_runtime import (
                load_status_modifier_catalog,
            )
            modifiers = load_status_modifier_catalog(
                self.static_database_path,
            ).definitions.get(effect_id)
            if modifiers is None or not any(
                str(instruction.kind).casefold() == "ammunitiontype"
                and any(
                    str(argument).casefold() == expected_ammo.casefold()
                    for argument in instruction.arguments
                )
                for instruction in modifiers.start_modifiers
            ):
                _log(
                    f"state-object buff {expected_effect!r} does not carry "
                    f"{expected_ammo}"
                )
                return
            with s.flow_lock:
                active_entries = [
                    entry
                    for entry in s.gameplay_persistent_status_effects.values()
                ]
                active_entries.extend(
                    entry for entry, expires_at
                    in s.gameplay_runtime_status_effects.values()
                    if expires_at is None or float(expires_at) > time.perf_counter()
                )
                if any(int(entry.effect_id) == effect_id for entry in active_entries):
                    return
                duration_ticks = max(
                    1, int(math.ceil(duration_seconds * SERVER_TICKS_PER_SECOND)),
                )
                start_tick = _session_game_tick(s) & 0xFFFFFFFF
                player_actor_id = int(
                    getattr(s, "gameplay_remote_actor_id", 0) or 0
                )
                if not player_actor_id and s.gameplay_character is not None:
                    player_actor_id = CharacterService._remote_actor_id(
                        s.gameplay_character.character_id
                    )
                if not player_actor_id:
                    player_actor_id = LOCAL_PLAYER_ACTOR_ID
                instance_id = int(s.gameplay_next_status_effect_instance_id)
                s.gameplay_next_status_effect_instance_id += 1
                entry = StatusEffectEntry(
                    effect_id=effect_id,
                    field_04=instance_id,
                    field_0c=(start_tick + duration_ticks) & 0xFFFFFFFF,
                    field_14=SERVER_TICKS_PER_SECOND,
                    field_08=start_tick,
                    field_18=0,
                    field_10=duration_ticks,
                    field_1c=PLAYER_LEVEL_CAP,
                    field_20=player_actor_id,
                    field_25=False,
                    field_26=False,
                    field_39=False,
                    has_details=True,
                )
                expires_at = time.perf_counter() + duration_ticks / float(
                    SERVER_TICKS_PER_SECOND
                )
                s.gameplay_runtime_status_effects[instance_id] = (
                    entry, expires_at,
                )
            value = StatusEffect(False, (entry,))
            s.send_reliable_ordered(
                encode_status_effect_batch(value, actor_id=player_actor_id),
                track=True,
                label="state-object-ammunition",
            )
            # Summons retain a snapshot of their owner's modifier sources.
            # Refresh it immediately so an active Shadow Soul gets Fairy Fire.
            combat = getattr(s, "gameplay_combat_state", None)
            if combat is not None:
                owner_actor_id = int(
                    getattr(s, "gameplay_remote_actor_id", 0)
                    or combat.player_actor_id
                )
                with s.flow_lock:
                    modifier_sources = tuple(
                        CharacterService._active_skill_modifier_sources(s)
                    )
                with combat.lock:
                    for actor_id, summon in tuple(combat.player_summons.items()):
                        if int(summon.owner_actor_id) == owner_actor_id:
                            combat.player_summons[actor_id] = replace(
                                summon, modifier_sources=modifier_sources,
                            )
            callback = getattr(s, "gameplay_presence_callback", None)
            if callback is not None:
                callback(s, ("status_effects", (value,)))
            _log(
                f"granted state-object vulnerability ammo to player "
                f"(effect {effect_id}, {duration_ticks} ticks)"
            )
        except (OSError, sqlite3.Error, TypeError, ValueError, AttributeError) as exc:
            _log(f"could not grant state-object ammunition: {exc}")

    def _spawn_dragon_event_state_object_monster(
            self, s, runtime, definition) -> None:
        """Materialize Dragan challenge monsters bound to one-shot props.

        DB4 stores these encounters as ``_Template_StateObject.MonsterId`` /
        ``SpawnPoint`` pairs. The client consumes the prop, but a server that
        only publishes the prop leaves the statue, cursed amphora, and Dojo
        gong without their authored monster or wave-controller actor.
        """

        if (
            map_key(runtime.map_id) not in _DRAGAN_STATE_OBJECT_MONSTER_MAPS
            or not definition.one_shot
        ):
            return
        is_dojo_wave_controller = (
            map_key(runtime.map_id) == "e_dra_03_dun_dojo_01"
            and str(definition.template_id).casefold()
            == "e_dra_03_dojo_gong_01"
        )
        if (
            is_dojo_wave_controller
            and not self._dragon_dojo_kill_objective_complete(s)
        ):
            _log("ignored the Dojo gong before its 80-monster task completed")
            return
        try:
            with closing(connect_with_legacy_maps(
                f"file:{Path(self.static_database_path).resolve().as_posix()}?mode=ro",
                uri=True,
            )) as static_database:
                state_object = static_database.execute(
                    "SELECT COALESCE(MonsterId, ''), COALESCE(SpawnPoint, '') "
                    "FROM _Template_StateObject WHERE Id=? LIMIT 1",
                    (definition.template_id,),
                ).fetchone()
            if state_object is None:
                return
            monster_id, spawn_point = (
                str(value or "").strip() for value in state_object
            )
            if not monster_id or not spawn_point:
                return

            map_path = map_database_path(
                self.static_database_path, runtime.map_id,
            )
            with closing(connect_with_legacy_maps(
                f"file:{map_path.as_posix()}?mode=ro", uri=True,
            )) as map_database:
                anchors = []
                # State-object controllers use their dedicated DB4 anchor
                # table. Some older maps instead bind them to a regular
                # monster spawn point, so retain that lookup as a fallback.
                for table in (
                    "_Instance_StateObjectSpawnPoint",
                    "_Instance_SpawnPoint",
                ):
                    try:
                        found = map_database.execute(
                            f"SELECT rowid, Transform FROM {table} "
                            "WHERE lower(COALESCE(_ID, ''))=? "
                            "OR lower(COALESCE(Id, ''))=? "
                            "OR lower(COALESCE(Name, ''))=? "
                            "ORDER BY rowid",
                            (spawn_point.casefold(),) * 3,
                        ).fetchall()
                    except sqlite3.Error:
                        continue
                    if found:
                        anchors = found
                        break
            candidates = []
            for row_id, transform in anchors:
                if not isinstance(transform, (bytes, bytearray)) or len(transform) != 64:
                    continue
                matrix = struct.unpack("<16f", bytes(transform))
                position = tuple(float(matrix[index]) for index in (12, 13, 14))
                if not all(math.isfinite(value) for value in position):
                    continue
                distance = sum(
                    (position[index] - float(definition.position[index])) ** 2
                    for index in range(3)
                )
                rotation = math.atan2(matrix[8], matrix[0])
                candidates.append((distance, int(row_id), position, rotation))
            if not candidates:
                _log(
                    f"Dragan prop {definition.instance_id!r} references missing "
                    f"spawn point {spawn_point!r} on {runtime.map_id}"
                )
                return
            _distance, anchor_row, position, rotation = min(candidates)
            stationary = (
                monster_id.casefold()
                in _DRAGAN_STATE_OBJECT_PASSIVE_MONSTERS
            )
            if _load_runtime_definition(
                self.static_database_path,
                monster_id,
                0,
                stationary=stationary,
            ) is None:
                _log(
                    f"Dragan prop {definition.instance_id!r} references "
                    f"unsupported monster {monster_id!r}"
                )
                return
            spawn = GatedSpawnRow(
                -4_000_000 - int(definition.row_id),
                int(definition.event_set_row),
                monster_id,
                position,
                rotation,
            )
            sessions = self._map_event_sessions(runtime)
            if s not in sessions:
                sessions = (*sessions, s)
            if is_dojo_wave_controller:
                with runtime.lock:
                    if (
                        runtime.dojo_wave_sequence_started
                        or runtime.dojo_wave_controller_starting
                    ):
                        return
                    runtime.dojo_wave_controller_starting = True
            try:
                self._spawn_event_monsters(
                    runtime, sessions, (), extra_rows=(spawn,),
                )
                if stationary:
                    self._schedule_dragon_dojo_wave_controller(
                        runtime, monster_id, position,
                    )
            finally:
                if is_dojo_wave_controller:
                    with runtime.lock:
                        runtime.dojo_wave_controller_starting = False
            _log(
                f"Dragan prop {definition.instance_id!r} summoned "
                f"{monster_id!r} from spawn row {anchor_row} on {runtime.map_id}"
            )
        except (OSError, sqlite3.Error, TypeError, ValueError, struct.error) as exc:
            _log(
                f"Dragan state-object spawn failed for "
                f"{definition.instance_id!r}: {type(exc).__name__}: {exc}"
            )

    def _schedule_dragon_dojo_wave_controller(
            self, runtime, template_id: str,
            position: tuple[float, float, float],
    ) -> None:
        """Expire the DB4 one-second controller through its authored die effects."""

        if map_key(runtime.map_id) != "e_dra_03_dun_dojo_01":
            return
        with runtime.lock:
            if runtime.dojo_wave_sequence_started:
                return
        sessions = self._map_event_sessions(runtime)
        combat = self._map_event_combat_state(sessions)
        if combat is None:
            _log("Dojo wave controller has no combat state")
            return
        with combat.lock:
            actor_id = min(
                (
                    (math.dist(
                        combat.monster_positions.get(aid, position), position,
                    ), int(aid))
                    for aid, monster in combat.monsters.items()
                    if (
                        str(monster.template_id).casefold()
                        == str(template_id).casefold()
                        and combat.monster_health.get(int(aid), 0) > 0
                    )
                ),
                default=(0.0, 0),
            )[1]
        if not actor_id:
            _log("Dojo wave controller actor was not materialized")
            return
        try:
            with closing(connect_with_legacy_maps(
                f"file:{Path(self.static_database_path).resolve().as_posix()}?mode=ro",
                uri=True,
            )) as database:
                row = database.execute(
                    "SELECT COALESCE(LifeTime, 0) FROM _Template_Monster "
                    "WHERE Id=? LIMIT 1",
                    (str(template_id),),
                ).fetchone()
            lifetime = max(0.05, float(row[0] or 0.0)) if row else 1.0
        except (OSError, sqlite3.Error, TypeError, ValueError) as exc:
            _log(
                f"could not read Dojo controller lifetime: "
                f"{type(exc).__name__}: {exc}"
            )
            lifetime = 1.0
        scheduler = getattr(runtime, "scheduler", None)
        if scheduler is None:
            _log("Dojo wave controller has no map scheduler")
            return
        with runtime.lock:
            if actor_id in runtime.dojo_wave_controller_timers:
                return
            timer = scheduler.timer(
                lifetime,
                self._expire_dragon_dojo_wave_controller,
                args=(runtime, combat, int(actor_id)),
            )
            runtime.dojo_wave_controller_timers[int(actor_id)] = timer
            runtime.dojo_wave_sequence_started = True
        timer.start()
        for viewer in sessions:
            CharacterService._start_monster_chase(viewer)
        _log(
            f"scheduled Dojo wave controller {actor_id} to expire after "
            f"{lifetime:g}s"
        )

    def _expire_dragon_dojo_wave_controller(
            self, runtime, combat, actor_id: int,
    ) -> None:
        """Run the controller's DB4 ``on:die`` Minion effects, then retire it."""

        with runtime.transition_lock:
            if not self._map_event_runtime_is_live(runtime):
                return
            with runtime.lock:
                runtime.dojo_wave_controller_timers.pop(int(actor_id), None)
            now = time.perf_counter()
            with combat.lock:
                monster = combat.monsters.get(int(actor_id))
                previous_health = int(
                    combat.monster_health.get(int(actor_id), 0)
                )
                if monster is None or previous_health <= 0:
                    return
                queued_before = len(combat._delayed_monster_summons)
                position = tuple(
                    combat.monster_positions.get(
                        int(actor_id), monster.position,
                    )
                )
                effects = combat._apply_monster_incident_events(
                    int(actor_id), ("die",),
                    previous_health=previous_health,
                    current_health=0,
                    damage=previous_health,
                    now=now,
                    cast_id=(int(actor_id) << 16) ^ int(now * 1000),
                    source_actor_id=0,
                )
                queued_wave_groups = max(
                    0,
                    len(combat._delayed_monster_summons) - queued_before,
                )
                retired = combat.retire_monsters((int(actor_id),))
            if not retired:
                return
            with runtime.lock:
                for actor_ids in runtime.event_set_actor_ids.values():
                    actor_ids.discard(int(actor_id))
            sessions = self._map_event_sessions(runtime)
            self._finish_monster_despawn(
                runtime, combat, int(actor_id), sessions,
            )
            if not queued_wave_groups:
                with runtime.lock:
                    runtime.dojo_wave_sequence_started = False
                _log(
                    f"Dojo controller {actor_id} had no usable DB4 Minion "
                    "effects; gong can be retried"
                )
            for viewer in sessions:
                CharacterService._start_monster_chase(viewer)
            _log(
                f"Dojo wave controller {actor_id} expired at {position!r}; "
                f"applied {len(effects)} DB4 die effect(s) and queued "
                f"{queued_wave_groups} minion group(s)"
            )

    def _spawn_pw022_gorgon_from_bust(self, s, runtime, definition) -> None:
        """Spawn the guardian linked to a one-shot Mount Suvius bust prop."""

        if map_key(runtime.map_id) != "pw022_mount_suvius_01_dun":
            return
        prop_id = str(definition.instance_id or "").casefold()
        prop_suffix = prop_id.removeprefix("pw022_gorgon_busts_spawn_")
        if (
            not prop_id.startswith("pw022_gorgon_busts_spawn_")
            or len(prop_suffix) != 2
            or not prop_suffix.isdigit()
        ):
            return
        try:
            map_path = map_database_path(self.static_database_path, runtime.map_id)
            with closing(connect_with_legacy_maps(
                f"file:{Path(self.static_database_path).as_posix()}?mode=ro", uri=True
            )) as static_database:
                state_object = static_database.execute(
                    "SELECT COALESCE(MonsterId, ''), COALESCE(SpawnPoint, '') "
                    "FROM _Template_StateObject WHERE Id=? LIMIT 1",
                    (definition.template_id,),
                ).fetchone()
            if state_object is None:
                _log(f"Gorgon bust template {definition.template_id!r} was not found")
                return
            monster_id, spawn_point = (str(value or "").strip() for value in state_object)
            if not monster_id or not spawn_point:
                _log(
                    f"Gorgon bust template {definition.template_id!r} has no "
                    "monster or spawn-point binding"
                )
                return
            with closing(connect_with_legacy_maps(
                f"file:{map_path.as_posix()}?mode=ro", uri=True
            )) as map_database:
                anchor = map_database.execute(
                    "SELECT rowid, Transform FROM _Instance_SpawnPoint "
                    "WHERE lower(COALESCE(_ID, ''))=? "
                    "OR lower(COALESCE(Id, ''))=? "
                    "OR lower(COALESCE(Name, ''))=? "
                    "ORDER BY rowid LIMIT 1",
                    (spawn_point.casefold(),) * 3,
                ).fetchone()
            if anchor is None:
                _log(
                    f"Gorgon bust {definition.instance_id!r} spawn point "
                    f"{spawn_point!r} was not found on {runtime.map_id}"
                )
                return
            try:
                matrix = struct.unpack("<16f", bytes(anchor[1]))
                position = (float(matrix[12]), float(matrix[13]), float(matrix[14]))
            except (TypeError, ValueError, struct.error) as exc:
                _log(
                    f"Gorgon bust {definition.instance_id!r} has an invalid "
                    f"spawn transform: {exc}"
                )
                return
            if _load_runtime_definition(self.static_database_path, monster_id, 0) is None:
                _log(f"Gorgon bust monster template {monster_id!r} is unavailable")
                return
            row = GatedSpawnRow(
                -2_000_000 - int(anchor[0]), -1, monster_id, position,
            )
            sessions = self._map_event_sessions(runtime)
            if s not in sessions:
                sessions = (*sessions, s)
            self._spawn_event_monsters(runtime, sessions, (), extra_rows=(row,))
            _log(
                f"Gorgon bust {definition.instance_id!r} spawned {monster_id!r} "
                f"at {position!r}"
            )
        except (OSError, sqlite3.Error, TypeError, ValueError) as exc:
            _log(
                f"Gorgon bust spawn failed for {definition.instance_id!r}: "
                f"{type(exc).__name__}: {exc}"
            )

    def _spawn_secret_lair_boss_from_summon_prop(
        self, s, runtime, definition,
    ) -> None:
        """Summon the boss a Secret Lair statue names when it is clicked.

        The lairs author one statue per boss, and the statue's StateObject
        template carries the summon: ``MonsterId`` is the boss
        (``e_bos_02_miniboss_heredur_normal`` and friends) and ``SpawnPoint``
        names the blank-``NpcId`` ``_Instance_SpawnPoint`` the boss appears
        on. Nothing in the map data spawns it, so a click used to consume the
        one-shot statue and leave an empty arena.
        """

        if map_key(runtime.map_id) not in ELEMENTAL_SECRET_LAIR_MAP_IDS:
            return
        if str(definition.template_id).casefold() not in (
            SECRET_LAIR_SUMMON_TEMPLATES
        ):
            return
        try:
            with closing(connect_with_legacy_maps(
                f"file:{Path(self.static_database_path).as_posix()}?mode=ro",
                uri=True,
            )) as static_database:
                state_object = static_database.execute(
                    "SELECT COALESCE(MonsterId, ''), COALESCE(SpawnPoint, '') "
                    "FROM _Template_StateObject WHERE Id=? LIMIT 1",
                    (definition.template_id,),
                ).fetchone()
            if state_object is None:
                _log(
                    f"Secret Lair statue template {definition.template_id!r} "
                    "was not found"
                )
                return
            monster_id, spawn_point = (
                str(value or "").strip() for value in state_object
            )
            if not monster_id or not spawn_point:
                _log(
                    f"Secret Lair statue {definition.instance_id!r} has no "
                    "monster or spawn-point binding"
                )
                return
            map_path = map_database_path(
                self.static_database_path, runtime.map_id,
            )
            with closing(connect_with_legacy_maps(
                f"file:{map_path.as_posix()}?mode=ro", uri=True,
            )) as map_database:
                anchor = map_database.execute(
                    "SELECT rowid, Transform FROM _Instance_SpawnPoint "
                    "WHERE lower(COALESCE(_ID, ''))=? "
                    "OR lower(COALESCE(Id, ''))=? "
                    "OR lower(COALESCE(Name, ''))=? "
                    "ORDER BY rowid LIMIT 1",
                    (spawn_point.casefold(),) * 3,
                ).fetchone()
            if anchor is None:
                _log(
                    f"Secret Lair statue {definition.instance_id!r} spawn "
                    f"point {spawn_point!r} was not found on {runtime.map_id}"
                )
                return
            try:
                matrix = struct.unpack("<16f", bytes(anchor[1]))
                position = (
                    float(matrix[12]), float(matrix[13]), float(matrix[14]),
                )
            except (TypeError, ValueError, struct.error) as exc:
                _log(
                    f"Secret Lair statue {definition.instance_id!r} has an "
                    f"invalid spawn transform: {exc}"
                )
                return
            if _load_runtime_definition(
                self.static_database_path, monster_id, 0,
            ) is None:
                _log(
                    f"Secret Lair boss template {monster_id!r} is unavailable"
                )
                return
            row = GatedSpawnRow(
                -3_000_000 - int(anchor[0]), -1, monster_id, position,
            )
            sessions = self._map_event_sessions(runtime)
            if s not in sessions:
                sessions = (*sessions, s)
            self._spawn_event_monsters(runtime, sessions, (), extra_rows=(row,))
            _log(
                f"Secret Lair statue {definition.instance_id!r} summoned "
                f"{monster_id!r} at {position!r} on {runtime.map_id}"
            )
        except (OSError, sqlite3.Error, TypeError, ValueError) as exc:
            _log(
                f"Secret Lair summon failed for "
                f"{definition.instance_id!r}: {type(exc).__name__}: {exc}"
            )

    def _new_moon_recall_spawn_row(self, runtime, definition):
        """Resolve the authored witch spawner and recall altar position."""

        realm = {
            "e_newmoon_blakborg_white_dun": "white",
            "e_newmoon_blakborg_black_dun": "black",
        }.get(map_key(runtime.map_id))
        instance_id = str(definition.instance_id or "").casefold()
        if realm is None or instance_id not in NEW_MOON_RECALL_ALTAR_IDS:
            return None
        try:
            with closing(connect_with_legacy_maps(
                f"file:{Path(self.static_database_path).resolve().as_posix()}?mode=ro",
                uri=True,
            )) as database:
                state_object = database.execute(
                    "SELECT COALESCE(MonsterId, ''), COALESCE(SpawnPoint, '') "
                    "FROM _Template_StateObject WHERE Id=? LIMIT 1",
                    (definition.template_id,),
                ).fetchone()
            if state_object is None:
                raise ValueError(
                    f"state-object template {definition.template_id!r} is missing"
                )
            monster_id, spawn_point = (
                str(value or "").strip() for value in state_object
            )
            expected_spawner = f"e_new_02_miniboss_witch_{realm}_spawner_01"
            if monster_id.casefold() != expected_spawner:
                raise ValueError(f"unexpected {realm} recall spawner {monster_id!r}")
            if not spawn_point:
                raise ValueError("state-object template has no recall spawn point")
            boss_template = (
                resolve_boss_template_id(self.static_database_path, monster_id)
                or monster_id
            )
            map_path = map_database_path(self.static_database_path, runtime.map_id)
            with closing(connect_with_legacy_maps(
                f"file:{map_path.as_posix()}?mode=ro", uri=True,
            )) as database:
                anchor = database.execute(
                    "SELECT rowid, Transform FROM _Instance_SpawnPoint "
                    "WHERE lower(COALESCE(_ID, ''))=? "
                    "OR lower(COALESCE(Id, ''))=? "
                    "OR lower(COALESCE(Name, ''))=? "
                    "ORDER BY rowid LIMIT 1",
                    (spawn_point.casefold(),) * 3,
                ).fetchone()
            if anchor is None:
                raise ValueError(f"spawn point {spawn_point!r} is missing")
            matrix = struct.unpack("<16f", bytes(anchor[1]))
            position = tuple(float(matrix[index]) for index in (12, 13, 14))
            if _load_runtime_definition(self.static_database_path, boss_template, 0) is None:
                raise ValueError(f"boss template {boss_template!r} is unavailable")
            return GatedSpawnRow(
                -2_200_000 - int(definition.row_id), -1,
                boss_template, position,
            )
        except (OSError, sqlite3.Error, TypeError, ValueError, struct.error) as exc:
            _log(
                f"New Moon recall altar {definition.instance_id!r} cannot spawn: "
                f"{type(exc).__name__}: {exc}"
            )
            return None

    def _spawn_new_moon_boss_from_recall_altar(
            self, s, runtime, definition, spawn_row) -> None:
        """Spawn the witch boss bound to the clicked New Moon recall altar."""

        sessions = self._map_event_sessions(runtime)
        if s not in sessions:
            sessions = (*sessions, s)
        self._spawn_event_monsters(runtime, sessions, (), extra_rows=(spawn_row,))
        _log(
            f"New Moon recall altar {definition.instance_id!r} requested "
            f"{spawn_row.template_id!r} at {spawn_row.position!r}"
        )

    def _spawn_f4203_ram_on_entry(self, s, runtime) -> None:
        """Start Crypt of Kings' scripted ram run toward the arena gate."""

        if map_key(runtime.map_id) != "f4203_boss":
            return
        try:
            # The arena door belongs to the boss06_phase_0 EventSet. The
            # scripted ram bypasses the retail generator interaction, so start
            # that authored phase here as well; otherwise the obstacle is not
            # instantiated and clients reject the ram's state update.
            gate_event = runtime.catalog.event("boss06_phase_0")
            if gate_event is None:
                _log("Crypt of Kings boss gate event boss06_phase_0 is missing")
                return
            with runtime.lock:
                gate_event_running = gate_event.key in runtime.running
            if not gate_event_running:
                self._start_map_local_event(runtime, gate_event)

            map_path = map_database_path(self.static_database_path, runtime.map_id)
            with closing(connect_with_legacy_maps(
                f"file:{map_path.as_posix()}?mode=ro", uri=True
            )) as map_database:
                mechanism = map_database.execute(
                    "SELECT COALESCE(MechanismId, '') "
                    "FROM _Instance_StateObject "
                    "WHERE lower(COALESCE(_Level, ''))=? "
                    "AND lower(COALESCE(Id, ''))='boss06_ram_spawn_socket' "
                    "ORDER BY rowid LIMIT 1",
                    (map_key(runtime.map_id),),
                ).fetchone()
                route = map_database.execute(
                    "SELECT rowid, Transform FROM _Instance_Waypoint "
                    "WHERE lower(COALESCE(_Level, ''))=? "
                    "AND lower(COALESCE(PathName, ''))='ram' "
                    "ORDER BY WayPointIndex, rowid",
                    (map_key(runtime.map_id),),
                ).fetchall()
                door = map_database.execute(
                    "SELECT EventSetRow, COALESCE(Name, '') "
                    "FROM _Instance_Obstacle "
                    "WHERE lower(COALESCE(_Level, ''))=? "
                    "AND lower(COALESCE(Id, ''))='state_boss_door_01' "
                    "ORDER BY rowid LIMIT 1",
                    (map_key(runtime.map_id),),
                ).fetchone()
            if mechanism is None or not route or door is None:
                _log(f"Crypt of Kings ram route or boss door is missing on {runtime.map_id}")
                return
            with closing(connect_with_legacy_maps(
                f"file:{Path(self.static_database_path).as_posix()}?mode=ro", uri=True
            )) as static_database:
                monster = static_database.execute(
                    "SELECT COALESCE(MonsterId, '') "
                    "FROM _Template_PropMechanism WHERE Id=? LIMIT 1",
                    (str(mechanism[0] or "").strip(),),
                ).fetchone()
            monster_id = str(monster[0] or "").strip() if monster else ""
            if not monster_id:
                _log(
                    f"Crypt of Kings ram mechanism {mechanism[0]!r} has no monster"
                )
                return
            try:
                start_matrix = struct.unpack("<16f", bytes(route[0][1]))
                goal_matrix = struct.unpack("<16f", bytes(route[-1][1]))
                position = tuple(float(start_matrix[i]) for i in (12, 13, 14))
                goal_position = tuple(float(goal_matrix[i]) for i in (12, 13, 14))
            except (TypeError, ValueError, struct.error) as exc:
                _log(f"Crypt of Kings ram route has invalid transform: {exc}")
                return
            if _load_runtime_definition(self.static_database_path, monster_id, 0) is None:
                _log(f"Crypt of Kings ram monster template {monster_id!r} is unavailable")
                return
            row = GatedSpawnRow(
                -2_100_000 - int(route[0][0]), -1, monster_id, position,
            )
            sessions = self._map_event_sessions(runtime)
            if s not in sessions:
                sessions = (*sessions, s)
            self._spawn_event_monsters(runtime, sessions, (), extra_rows=(row,))

            combat = self._map_event_combat_state(sessions)
            if combat is None:
                _log(f"Crypt of Kings ram has no combat state on {runtime.map_id}")
                return
            with combat.lock:
                ram_actor_ids = tuple(sorted(
                    actor_id for actor_id, actor in combat.monsters.items()
                    if actor.template_id.casefold() == monster_id.casefold()
                    and combat.monster_health.get(actor_id, 0) > 0
                ))
                if not ram_actor_ids:
                    _log(f"Crypt of Kings ram actor {monster_id!r} was not materialized")
                    return
                ram_actor_id = ram_actor_ids[0]
                combat.scripted_monster_targets[ram_actor_id] = goal_position

            with runtime.lock:
                runtime.f4203_ram_actor_id = ram_actor_id
                runtime.f4203_ram_goal = goal_position
                runtime.f4203_ram_door_event_set_row = int(door[0])
                runtime.f4203_ram_door_obstacle_id = (
                    str(door[1] or "").strip() or "door_01"
                )
                should_start_path_check = not (
                    runtime.f4203_ram_path_started
                    or runtime.f4203_ram_gate_opened
                )
                runtime.f4203_ram_path_started = True
                gate_already_open = runtime.f4203_ram_gate_opened
                impact_already_started = runtime.f4203_ram_impact_started
            if gate_already_open:
                self._open_f4203_ram_gate(runtime, sessions)
                return
            if impact_already_started:
                self._publish_f4203_ram_obstacle_state(
                    runtime, sessions, 1, label="f4203-ram-gate-break",
                )
                return
            if should_start_path_check:
                scheduler = getattr(runtime, "scheduler", None)
                if scheduler is None:
                    _log("Crypt of Kings ram route has no map scheduler")
                    return
                timer = scheduler.timer(
                    0.25, self._check_f4203_ram_impact, args=(runtime,),
                )
                timer.start()
            _log(
                f"Crypt of Kings ram started its authored run: "
                f"actor={ram_actor_id}, from={position!r}, to={goal_position!r}"
            )
        except (OSError, sqlite3.Error, TypeError, ValueError) as exc:
            _log(
                f"Crypt of Kings ram spawn failed on {runtime.map_id}: "
                f"{type(exc).__name__}: {exc}"
            )

    def _check_f4203_ram_impact(self, runtime) -> None:
        if not self._map_event_runtime_is_live(runtime):
            return
        with runtime.lock:
            if runtime.f4203_ram_gate_opened:
                return
            actor_id = runtime.f4203_ram_actor_id
            goal = runtime.f4203_ram_goal
        sessions = self._map_event_sessions(runtime)
        combat = self._map_event_combat_state(sessions)
        if actor_id is None or goal is None or combat is None:
            return
        with combat.lock:
            position = combat.monster_positions.get(actor_id)
            alive = combat.monster_health.get(actor_id, 0) > 0
        if not alive or position is None:
            return
        # The authored final waypoint is several metres outside the door's
        # obstacle origin. The ram can also be stopped by the gate collision
        # before reaching that exact point, so treat the approach zone as the
        # impact point instead of waiting for an unreachable 3 m radius.
        if math.hypot(position[0] - goal[0], position[2] - goal[2]) <= 6.0:
            self._start_f4203_ram_impact(runtime, sessions)
            _log(
                f"Crypt of Kings ram struck the boss gate at "
                f"{tuple(round(value, 2) for value in position)!r}"
            )
            return
        scheduler = getattr(runtime, "scheduler", None)
        if scheduler is not None:
            timer = scheduler.timer(
                0.25, self._check_f4203_ram_impact, args=(runtime,),
            )
            timer.start()

    def _start_f4203_ram_impact(self, runtime, sessions) -> None:
        with runtime.lock:
            if runtime.f4203_ram_impact_started or runtime.f4203_ram_gate_opened:
                return
            runtime.f4203_ram_impact_started = True
        # `goinginactive` plays the authored five-second metal-gate collapse
        # animation. Complete to `inactive` afterward so the opening cannot
        # get stranded if a client misses the animation's final transition.
        self._publish_f4203_ram_obstacle_state(
            runtime, sessions, 1, label="f4203-ram-gate-impact",
        )
        scheduler = getattr(runtime, "scheduler", None)
        if scheduler is None:
            self._open_f4203_ram_gate(runtime, sessions)
            return
        timer = scheduler.timer(
            5.0, self._open_f4203_ram_gate, args=(runtime, tuple(sessions)),
        )
        timer.start()

    def _publish_f4203_ram_obstacle_state(
            self, runtime, sessions, state: int, *, label: str) -> None:
        with runtime.lock:
            obstacle_id = runtime.f4203_ram_door_obstacle_id or "door_01"
        packet, packet_bits = encode_server_command_batch((
            ServerCommand(
                OBSTACLE_UPDATE_COMMAND,
                ObstacleUpdate((ObstacleState(obstacle_id, state),)),
                LOCAL_PLAYER_ACTOR_ID,
            ),
        ))
        for viewer in sessions:
            CharacterService._send_world_loot_state_batch(
                viewer, packet, packet_bits, label=label,
            )

    def _open_f4203_ram_gate(self, runtime, sessions) -> None:
        with runtime.lock:
            door_event_set_row = runtime.f4203_ram_door_event_set_row
            runtime.f4203_ram_gate_opened = True
            runtime.initial_flags = frozenset(
                flag for flag in runtime.initial_flags
                if flag != "boss06_phase_0"
            )
            if door_event_set_row is not None:
                runtime.suppress_event_sets((door_event_set_row,))
        update = EventUpdate((EventUpdateEntry(
            event_id=0,
            event_name="boss06_phase_0",
            flags=(False, True, False, False),
            starts_at=None,
            ends_at=None,
            tags=(),
        ),))
        packet, packet_bits = encode_event_update(update)
        for viewer in sessions:
            CharacterService._send_world_loot_state_batch(
                viewer, packet, packet_bits, label="f4203-ram-gate-break"
            )
        self._publish_f4203_ram_obstacle_state(
            runtime, sessions, 2, label="f4203-ram-gate-open",
        )

    # ------------------------------------------------------------------
    # Event transitions
    # ------------------------------------------------------------------

    def _schedule_map_local_event_start(
            self, runtime: MapEventRuntime,
            definition: MapLocalEventDefinition, *, force: bool = False) -> None:
        vargulf_event_keys = {
            FULL_MOON_VARGULF_WAVE_EVENT_KEY,
            FULL_MOON_VARGULF_FIGHT_EVENT_KEY,
        }
        if (
            map_key(runtime.map_id) == "e_fullmoon_varholm_dun"
            and definition.key in vargulf_event_keys
            and not force
        ):
            # Do not launch from the separate interaction signal alone; only
            # the accepted altar path below confirms that its call item was
            # consumed before queuing the encounter.
            return
        wave = definition.wave_label is not None
        delay = max(5.0, definition.start_delay) if wave else definition.start_delay
        if (
            map_key(runtime.map_id) == "e_fullmoon_varholm_dun"
            and definition.key == FULL_MOON_VARGULF_FIGHT_EVENT_KEY
        ):
            # Start the boss's authored fight EventSet two seconds after the
            # successful altar interaction instead of its 35-second delay.
            delay = 2.0
        if delay <= 0.0:
            self._start_map_local_event(runtime, definition)
            return
        scheduler = getattr(runtime, "scheduler", None)
        if scheduler is None:
            self._start_map_local_event(runtime, definition)
            return
        with runtime.lock:
            if definition.key in runtime.running or definition.key in runtime.pending:
                return
            token = object()
            deadline = time.perf_counter() + delay
            handle = scheduler.timer(
                delay,
                self._run_delayed_map_event_start,
                args=(runtime, definition, token),
            )
            handle.absolute_deadline = deadline
            runtime.pending[definition.key] = handle
            runtime.pending_start_deadlines[definition.key] = deadline
            runtime.pending_start_tokens[definition.key] = token
        _log(
            f"{definition.event_id} starts on {runtime.map_id} in "
            f"{delay:.1f}s"
        )
        handle.start()
        if wave:
            for seconds in range(5, 0, -1):
                remaining = deadline - seconds - time.perf_counter()
                if remaining <= 0:
                    self._run_wave_countdown(runtime, definition, token)
                else:
                    countdown = scheduler.timer(
                        remaining, self._run_wave_countdown,
                        args=(runtime, definition, token),
                    )
                    countdown.absolute_deadline = deadline - seconds
                    countdown.start()

    def _queue_fullmoon_vargulf_encounter(
            self, runtime: MapEventRuntime) -> None:
        """Start Vargulf's authored encounter only after its call item is paid."""

        with runtime.lock:
            if runtime.fullmoon_vargulf_encounter_queued:
                return
            runtime.fullmoon_vargulf_encounter_queued = True
        for event_key in (
            FULL_MOON_VARGULF_WAVE_EVENT_KEY,
            FULL_MOON_VARGULF_FIGHT_EVENT_KEY,
        ):
            definition = runtime.catalog.event(event_key)
            if definition is None or not definition.applies_to(runtime.map_id):
                _log(
                    f"cannot queue Vargulf encounter event {event_key!r} "
                    f"on {runtime.map_id}"
                )
                continue
            self._schedule_map_local_event_start(
                runtime, definition, force=True,
            )

    def _run_wave_countdown(self, runtime, definition, token) -> None:
        if not self._map_event_runtime_is_live(runtime):
            return
        with runtime.lock:
            if runtime.pending_start_tokens.get(definition.key) is not token:
                return
            # Read the real deadline so a delayed callback cannot replay old
            # digits or announce a wave that was cancelled and rescheduled.
            seconds = math.ceil(
                runtime.pending_start_deadlines[definition.key] - time.perf_counter()
            )
            if not 1 <= seconds <= 5:
                return
            if runtime.wave_countdown_digits.get(definition.key) == seconds:
                return
            runtime.wave_countdown_digits[definition.key] = seconds
        # The client's native countdown (0x1405e5c7c) displays this integer
        # without changing match state. No zero/"Go" PvP message is sent.
        self._broadcast_wave_message(
            runtime, encode_message_batch(
                Message(5, (MessageArgument(1, seconds),)), actor_id=0,
            ), label="map-wave-countdown",
        )





    def _broadcast_wave_message(self, runtime, packet, *, label) -> None:
        for viewer in self._map_event_sessions(runtime):
            try:
                CharacterService._send_world_loot_state_batch(
                    viewer, *packet, label=label,
                )
            except Exception as exc:
                _log(f"{label} send failed: {type(exc).__name__}: {exc}")

    def _flush_due_map_event_starts(self, runtime: MapEventRuntime) -> None:
        # Reward conditions must see elapsed deadlines even if a scheduler is
        # busy or its original session disconnected. Never restart a timer for
        # a late joiner to an existing dungeon instance.
        now = time.perf_counter()
        with runtime.lock:
            due = tuple((key, runtime.pending_start_tokens.get(key))
                        for key, deadline in runtime.pending_start_deadlines.items()
                        if deadline <= now)
        for key, token in due:
            definition = runtime.catalog.event(key)
            if definition is not None:
                self._start_map_local_event(runtime, definition, pending_token=token)

    def _run_delayed_map_event_start(
            self, runtime: MapEventRuntime,
            definition: MapLocalEventDefinition, token: object) -> None:
        if not self._map_event_runtime_is_live(runtime):
            return
        try:
            self._start_map_local_event(runtime, definition, pending_token=token)
        except Exception as exc:
            _log(
                f"delayed start of {definition.event_id} failed: "
                f"{type(exc).__name__}: {exc}"
            )

    def _run_map_local_event_stop(
            self, runtime: MapEventRuntime,
            definition: MapLocalEventDefinition) -> None:
        if not self._map_event_runtime_is_live(runtime):
            return
        try:
            self._stop_map_local_event(runtime, definition)
        except Exception as exc:
            _log(
                f"timed stop of {definition.event_id} failed: "
                f"{type(exc).__name__}: {exc}"
            )

    def _start_map_local_event(
            self, runtime: MapEventRuntime,
            definition: MapLocalEventDefinition, *, pending_token=None) -> None:
        # Keep flag mutation and its world publication in the same order as
        # global schedule reconciliation. This separate reentrant gate also
        # permits a transition to synchronously trigger another local event.
        with runtime.transition_lock:
            self._start_map_local_event_locked(
                runtime, definition, pending_token=pending_token,
            )

    def _start_map_local_event_locked(
            self, runtime: MapEventRuntime,
            definition: MapLocalEventDefinition, *, pending_token=None) -> None:
        gate = _PARALLEL_WORLD_EXIT_BOSSES.get(map_key(runtime.map_id))
        if (
            gate is not None
            and definition.key == gate[1]
            and definition.key not in runtime.parallel_world_gatekeepers_defeated
        ):
            _log(f"blocked Parallel World exit {definition.key!r} before verified gate clear")
            return
        if (
            map_key(runtime.map_id) == "pw001_grimmagstone_01_dun"
            and definition.key == "pw001_spawn_exit"
            and not runtime.grimmagstone_gatekeeper_defeated
        ):
            _log("blocked Grimmagstone exit activation before gatekeeper death")
            return
        with runtime.lock:
            if (pending_token is not None
                    and runtime.pending_start_tokens.get(definition.key) is not pending_token):
                return
            transition = runtime.begin_event(definition)
        if transition is None:
            return
        _log(
            f"{definition.event_id} started on {runtime.map_id}: "
            f"enabled sets {transition.enabled_sets}, "
            f"disabled sets {transition.disabled_sets}"
        )
        if (
            str(definition.key).casefold() == "boss_spawn"
            and _is_dungeon_instance_map(
                self.static_database_path, runtime.map_id,
            )
        ):
            self._announce_map_access_locked(runtime)
        self._apply_map_event_transition(runtime, transition)
        # if definition.wave_label is not None:
        #     self._broadcast_wave_message(
        #         runtime, encode_screen_message(definition.wave_label),
        #         label="map-wave-start",
        #     )
        scheduler = getattr(runtime, "scheduler", None)
        if definition.duration > 0.0 and scheduler is not None:
            handle = scheduler.timer(
                definition.duration,
                self._run_map_local_event_stop,
                args=(runtime, definition),
            )
            handle.start()

    def _stop_map_local_event(
            self, runtime: MapEventRuntime,
            definition: MapLocalEventDefinition) -> None:
        with runtime.transition_lock:
            self._stop_map_local_event_locked(runtime, definition)

    def _stop_map_local_event_locked(
            self, runtime: MapEventRuntime,
            definition: MapLocalEventDefinition) -> None:
        with runtime.lock:
            transition = runtime.end_event(definition)
        if transition is None:
            return
        _log(
            f"{definition.event_id} stopped on {runtime.map_id}: "
            f"enabled sets {transition.enabled_sets}, "
            f"disabled sets {transition.disabled_sets}"
        )
        self._apply_map_event_transition(runtime, transition)

    def _apply_map_event_transition(self, runtime: MapEventRuntime,
                                    transition) -> None:
        if (
            transition.active
            and transition.event.key.startswith("boss_death")
            and map_key(runtime.map_id) != "e_bos_arena_01"
        ):
            with runtime.lock:
                completed_now = not runtime.run_completed
                runtime.run_completed = True
            if completed_now:
                self._announce_cleared_dungeon(runtime)
            if _is_dungeon_instance_map(
                self.static_database_path, runtime.map_id,
            ):
                self._announce_map_access_locked(
                    runtime, seal_reentry=True,
                )
        sessions = self._map_event_sessions(runtime)
        if (
            transition.active
            and map_key(runtime.map_id) == _ANNIVERSARY_ARENA_MAP
            and transition.event.key in {
                f"e_anniversary_arena_{region}_reward"
                for region in ("random", *_ANNIVERSARY_PROGRESS_REGIONS)
            }
        ):
            # The final reward EventSet is raised only after the five authored
            # waves clear. Seal this arena run and leave its reward chests
            # usable, while making every banner inert for this map instance.
            with runtime.lock:
                completed_now = not runtime.run_completed
                runtime.run_completed = True
                banner_definitions = tuple(
                    state.definition
                    for state in runtime.props.values()
                    if _anniversary_arena_banner_region(state.definition)
                )
                for state in runtime.props.values():
                    if _anniversary_arena_banner_region(state.definition):
                        state.state = PROP_STATE_USED
            for viewer in sessions:
                for definition in banner_definitions:
                    self._publish_prop_state_for_viewer(
                        viewer, definition, PROP_STATE_USED,
                        label="anniversary-arena-completed-banner",
                    )
            if completed_now:
                _log(
                    f"Anniversary arena {runtime.anniversary_arena_region!r} "
                    f"completed on {runtime.map_id}; banner interactions sealed"
                )
        if transition.enabled_sets:
            # Cache newly gated exits without activating them. The event-set
            # controller creates their scene entities on EventUpdate; sending
            # active=True before that edge can hide the closed gate while the
            # portal entity is still absent. The normal refresh below marks
            # them active after the entity has been created.
            self._publish_map_exits(
                runtime, sessions,
                event_sets=transition.enabled_sets,
                active_override=False,
                update_session_state=False,
            )
        if transition.announce:
            self._broadcast_map_event_update(runtime, sessions, transition)
        if transition.disabled_sets:
            self._retire_event_monsters(runtime, sessions, transition.disabled_sets)
            self._unpublish_event_props(runtime, sessions, transition.disabled_sets)
        if transition.enabled_sets:
            self._publish_event_props(runtime, sessions, transition.enabled_sets)
            self._spawn_event_monsters(runtime, sessions, transition.enabled_sets)
            self._spawn_event_npcs(runtime, sessions, transition.enabled_sets)
            self._publish_dtu_arena_event_props(
                runtime, sessions, event_sets=transition.enabled_sets,
            )
        if transition.enabled_sets or transition.disabled_sets:
            self._publish_map_exits(
                runtime, sessions,
                disabled_event_sets=transition.disabled_sets,
            )
        if transition.active and transition.event.key == "boss_spawn":
            self._publish_entrance_bosses(runtime, sessions)
        if transition.active and transition.event.key == "boss_death":
            self._silence_arena_hazards(runtime, sessions)
        mortis = mortis_arena(self, runtime)
        if mortis is not None:
            mortis.transition(transition)

    def _announce_map_access_locked(
            self, runtime, *, seal_reentry: bool = False,
    ) -> None:
        """Refresh the client's dungeon access state after its gate opens."""

        with runtime.lock:
            runtime.map_access_unlock_sent = True
            if seal_reentry:
                runtime.reentry_sealed = True
        sessions = self._map_event_sessions(runtime)
        for session in sessions:
            self._send_map_access_locked_to(session)
        _log(
            f"sent MapAccessLocked command 0x{MAP_ACCESS_LOCKED_COMMAND:04x} "
            f"to {len(sessions)} session(s) on {runtime.map_id}"
        )

    @staticmethod
    def _send_map_access_locked_to(session) -> None:
        # MapAccessLocked's captured empty-command body marks this dungeon
        # instance as complete on the client and enables its Enter control.
        packet = (
            bytes((0x85,))
            + MAP_ACCESS_LOCKED_COMMAND.to_bytes(2, "little")
            + (0).to_bytes(4, "little")
            + b"\xff"
        )
        try:
            session.send_reliable_ordered(
                (packet, len(packet) * 8),
                track=True,
                label="map-access-locked",
            )
        except Exception as exc:
            _log(f"map-access-locked delivery failed: {exc}")

    def _announce_cleared_dungeon(self, runtime) -> None:
        """Tell the client a boss run ended and fire its authored close signal."""

        seconds = max(1, int(time.perf_counter() - runtime.created_at))
        try:
            packet, packet_bits = encode_server_command_batch((
                ServerCommand(
                    CLEAR_DUNGEON_INFO_COMMAND,
                    ClearDungeonInfo(seconds, runtime.map_id),
                    LOCAL_PLAYER_ACTOR_ID,
                ),
            ), include_terminator=True)
        except (KeyError, ValueError) as exc:
            _log(f"could not encode dungeon clear info: {exc}")
            return
        sessions = self._map_event_sessions(runtime)
        for session in sessions:
            try:
                session.send_reliable_ordered(
                    (packet, packet_bits),
                    track=True,
                    label="dungeon-clear-info",
                )
            except Exception as exc:
                _log(f"dungeon clear info delivery failed: {exc}")
        if not sessions:
            return
        for signal_id in load_map_close_signals(
            self.static_database_path, runtime.map_id,
        ):
            if not signal_id.casefold().startswith("close_map"):
                continue
            try:
                self._emit_map_signal(sessions[0], runtime, signal_id)
            except Exception as exc:
                _log(
                    f"close signal {signal_id!r} failed on "
                    f"{runtime.map_id}: {exc}"
                )

    def _silence_arena_hazards(self, runtime, sessions) -> None:
        """Stop the statue turrets guarding a boss once it is defeated.

        The Winter Summit's two turrets flank Big Paws on rows no EventSet
        switches, so BOSS_death (which opens the arena's exits) has nothing to
        retire them with. Silence the statue traps around each defeated boss.
        """
        combat = self._map_event_combat_state(sessions)
        if combat is None:
            return
        with combat.lock:
            arenas = tuple(
                combat.monster_positions[actor_id]
                for actor_id, monster in combat.monsters.items()
                if is_boss_rank(monster.rank_id)
                and combat.monster_health.get(actor_id, 0) <= 0
            )
            silenced = set()
            for position in arenas:
                silenced.update(combat.silence_hazards_near(
                    position, ARENA_HAZARD_RADIUS,
                ))
        if silenced:
            _log(
                f"silenced {len(silenced)} arena turret(s) after the boss "
                f"died on {runtime.map_id}"
            )

    def _publish_entrance_bosses(self, runtime, sessions) -> None:
        """Release baseline encounter actors only after their entrance signal."""
        if runtime.map_id.casefold() not in APPROACH_BOSS_MAPS:
            return
        combat = self._map_event_combat_state(sessions)
        if combat is None:
            return
        with combat.lock:
            boss_ids = tuple(
                actor_id for actor_id, monster in combat.monsters.items()
                if is_boss_rank(monster.rank_id)
                and combat.monster_health.get(actor_id, 0) > 0
            )
        for viewer in sessions:
            if not viewer.gameplay_presence_ready:
                continue
            for actor_id in boss_ids:
                group = combat.group_for_actor(actor_id)
                if group is not None:
                    self._announce_runtime_group(viewer, combat, group, force_actor_ids=boss_ids)

    # ------------------------------------------------------------------
    # Effects
    # ------------------------------------------------------------------

    def _broadcast_map_event_update(self, runtime, sessions, transition) -> None:
        definition = transition.event
        # A map-local EventUpdate must describe the full state of the map's
        # event flags. Sending only currently running events leaves any event
        # that ended earlier latched on the client, which can keep an EventSet
        # (and its trap effects) visible after a later platform interaction.
        with runtime.lock:
            active_flags = set(runtime.active_flags())
            catalog = runtime.catalog
            referenced = set(runtime.content.referenced_events)
            referenced.update(runtime.running)
            referenced.add(definition.key)
        definitions = {}
        target_map = map_key(runtime.map_id)
        # A Mighty Threat's map-clear EventSet contains alternative
        # Sentinel/Goblin positions. The server selects and publishes one
        # actor; activating the same flag in the client makes it instantiate
        # every authored candidate locally. Keep the flag active in the
        # server runtime for quest and prop handling, but suppress it on the
        # client for these maps on every snapshot.
        candidate_spawn_events = (
            runtime.content.a_mighty_threat_spawn_event_keys(catalog)
        )
        suppressed_client_spawn_events = active_flags & set(
            candidate_spawn_events
        )
        for event_key in referenced:
            event = catalog.event(event_key)
            if event is not None and (
                target_map in event.maps
                # Some extracted local events have no explicit map list even
                # though this map's EventSet references them or its runtime
                # starts them (for example boss06_phase_0 and BOSS_death_dtu).
                # Preserve those entries, but never include events explicitly
                # authored for another map: the client rejects that update.
                or not event.maps
            ):
                definitions[event.key] = event
        for viewer in sessions:
            # New Moon realm portals are client-only quest exits. Their map
            # runtime is shared, but a sibling player's accepted quest must
            # not reveal them to this viewer.
            viewer_flags = set(
                CharacterService._quest_filter_character_portal_flags(
                    self, viewer, active_flags, map_id=runtime.map_id,
                )
            )
            client_active_flags = (
                viewer_flags - suppressed_client_spawn_events
            )
            entries = tuple(
                EventUpdateEntry(
                    # Retail encodes every map-local event with id 0; the client
                    # resolves the local controller from the event name. Sending
                    # the catalog id here makes full snapshots disagree with the
                    # targeted portal update and can leave gated exits unsynced.
                    event_id=0,
                    event_name=event.event_id,
                    flags=(event_key in client_active_flags, True, False, False),
                    starts_at=None,
                    ends_at=None,
                    tags=(),
                )
                for event_key, event in sorted(definitions.items())
            )
            if target_map == _SARGON_LAIR_STAGE_MAP:
                # These five stages are authored as global events (MapLocal=0),
                # so they are intentionally absent from MapSignalCatalog. Send
                # their real template IDs and global-event flags alongside the
                # ordinary map-local snapshot.
                entries += _sargon_lair_event_update_entries(
                    self.static_database_path, active_flags,
                )
            update = EventUpdate(tuple(entries))
            packet, packet_bits = encode_event_update(update)
            CharacterService._send_world_loot_state_batch(
                viewer, packet, packet_bits, label="map-event-update"
            )
            _log(
                f"published map-event state update on {runtime.map_id}: "
                f"changed={definition.event_id} active={transition.active}, "
                f"snapshot_events={len(entries)}, active_events="
                f"{tuple(sorted(key for key in definitions if key in client_active_flags))}, "
                f"client_spawn_suppressed={tuple(sorted(suppressed_client_spawn_events))}, "
                f"sessions=1"
            )

    def _publish_event_props(
            self, runtime, sessions, event_sets, *, refresh_existing=False) -> None:
        with runtime.lock:
            definitions = runtime.select_props(runtime.content.props_for_sets(event_sets))
            published = runtime.publish_props(definitions)
            if refresh_existing:
                # Replay authoritative states after a partial global refresh;
                # preserve already-used props rather than resetting them.
                published = tuple(runtime.props[d.prop_id] for d in definitions)
        if not published:
            return
        _log(
            f"revealed {len(published)} prop(s) on {runtime.map_id}: "
            + ", ".join(sorted({
                state.definition.template_id for state in published
            })[:6])
        )
        sentinel_chests = tuple(
            state for state in published
            if "sentinel_lootchest_" in (
                f"{state.definition.instance_id} {state.definition.template_id}"
            ).casefold()
        )
        if sentinel_chests:
            _log(
                f"A Mighty Threat chest placement on {runtime.map_id}: "
                + "; ".join(
                    f"{state.definition.template_id}@{tuple(round(axis, 2) for axis in state.definition.position)}"
                    for state in sentinel_chests
                )
            )
        boss_chests = tuple(
            state for state in published
            if str(state.definition.template_id).casefold()
            in BOSS_REWARD_CHEST_TEMPLATES
        )
        if boss_chests:
            # The player looks for these near the entrance, so name every spot
            # and its prop id: a chest the client never draws can then be told
            # apart from one that was never published.
            _log(
                f"boss reward chests on {runtime.map_id} "
                f"(difficulty {runtime.scaling_difficulty}): "
                + "; ".join(
                    f"{state.definition.instance_id}#{state.definition.prop_id}"
                    f"@{tuple(round(axis, 2) for axis in state.definition.position)}"
                    for state in sorted(
                        boss_chests,
                        key=lambda value: value.definition.position[0],
                    )
                )
            )
        for viewer in sessions:
            _send_prop_info(viewer, published, label="map-event-prop-info")

    def _unpublish_event_props(self, runtime, sessions, event_sets) -> None:
        with runtime.lock:
            prop_ids = tuple(
                prop_id for prop_id, state in runtime.props.items()
                if state.definition.event_set_row in set(event_sets)
            )
            removed = runtime.unpublish_props(prop_ids)
        if not removed:
            return
        _log(f"hid {len(removed)} prop(s) on {runtime.map_id}")
        for viewer in sessions:
            packet, packet_bits = encode_discard_prop_batch(
                removed, actor_id=LOCAL_PLAYER_ACTOR_ID
            )
            CharacterService._send_world_loot_state_batch(
                viewer, packet, packet_bits, label="map-event-discard-prop"
            )

    def _publish_map_exits(
            self, runtime, sessions, *, event_sets=None,
            active_override=None, update_session_state=True,
            disabled_event_sets=()) -> None:
        disabled_rows = frozenset(int(row) for row in disabled_event_sets)
        with runtime.lock:
            flags = runtime.active_flags()
        try:
            definitions = tuple(
                definition
                for definition in load_local_map_exits(
                    self.static_database_path,
                    runtime.map_id,
                    active_event_flags=flags,
                )
                if definition.active and definition.destination_map_id
            )
            definitions = self._select_a_mighty_threat_waypoint_exits(
                runtime, definitions,
            )
            definitions = runtime.select_circus_boss_exits(definitions)
        except Exception as exc:
            _log(f"exit refresh failed: {type(exc).__name__}: {exc}")
            return
        parallel_world_tiered_exit_map = (
            map_key(runtime.map_id) in _PARALLEL_WORLD_TIERED_EXIT_MAPS
        )
        tiers = (
            _exit_access_difficulties(str(self.static_database_path))
            if parallel_world_tiered_exit_map else {}
        )
        available = (
            {
                tiers[d.destination_map_id] for d in definitions
                if d.destination_map_id in tiers
            }
            if parallel_world_tiered_exit_map else set()
        )
        if event_sets is not None:
            wanted_event_sets = {int(value) for value in event_sets}
            definitions = tuple(
                d for d in definitions
                if d.event_set_row in wanted_event_sets
            )
        if not definitions and not disabled_rows:
            return
        for viewer in sessions:
            with viewer.flow_lock:
                if getattr(viewer, "gameplay_exit_transition_started", False):
                    continue
                if disabled_rows and (
                    viewer.gameplay_map != runtime.map_id
                    or getattr(viewer, "gameplay_map_event_runtime", None) is not runtime
                ):
                    continue
                generation = getattr(viewer, "gameplay_chase_generation", None)
                previous_exits = tuple(getattr(viewer, "gameplay_map_exits", ()))
            # The runtime's scaling difficulty is used for monster stats and
            # may combine the selected map difficulty with a scaling slider.
            # Exit labels must follow the actual access group chosen for this
            # session, which is stored separately on the session.
            selected_access_id = str(
                getattr(viewer, "gameplay_map_access_id", "") or ""
            )
            selected_tier = int(tiers.get(
                selected_access_id,
                getattr(
                    viewer, "gameplay_map_difficulty",
                    runtime.scaling_difficulty if parallel_world_tiered_exit_map else 0,
                ),
            ) or 0)
            if available and selected_tier not in available:
                _log(
                    f"no boss exit tier {selected_tier} for selected access "
                    f"{selected_access_id!r} on {runtime.map_id}; "
                    f"available={sorted(available)}"
                )
            exit_entries = []
            active_viewer_definitions = []
            viewer_flags = CharacterService._quest_filter_character_portal_flags(
                self, viewer, flags, map_id=runtime.map_id,
            )
            viewer_base_definitions = definitions
            if viewer_flags != frozenset(
                str(value).casefold() for value in flags
            ):
                try:
                    viewer_base_definitions = tuple(
                        definition
                        for definition in load_local_map_exits(
                            self.static_database_path,
                            runtime.map_id,
                            active_event_flags=viewer_flags,
                        )
                        if definition.active and definition.destination_map_id
                    )
                    viewer_base_definitions = self._select_a_mighty_threat_waypoint_exits(
                        runtime, viewer_base_definitions,
                    )
                    viewer_base_definitions = runtime.select_circus_boss_exits(
                        viewer_base_definitions,
                    )
                    if event_sets is not None:
                        viewer_base_definitions = tuple(
                            definition for definition in viewer_base_definitions
                            if definition.event_set_row in wanted_event_sets
                        )
                except Exception as exc:
                    _log(
                        f"per-player exit refresh failed for {runtime.map_id}: "
                        f"{type(exc).__name__}: {exc}"
                    )
                    viewer_base_definitions = ()
            # Filter before the closed-gate snapshot too. The native client
            # merges ExitInfo into its Name/GUID cache; a nonselected GUID
            # cached even once allows that overlapping variation to spawn.
            scene_path = (
                _active_client_map_database_path(runtime.map_id)
                or map_database_path(self.static_database_path, runtime.map_id)
            )
            viewer_definitions = filter_parallel_world_exits_for_access(
                self.static_database_path,
                runtime.map_id,
                viewer_base_definitions,
                selected_map_access_id=selected_access_id,
                selected_map_difficulty=selected_tier,
                map_db_path=scene_path,
            )
            native_exit_entries = native_scene_exit_variation_entries(
                runtime.map_id,
                viewer_definitions,
                map_db_path=scene_path,
                selected_map_difficulty=selected_tier,
            )
            native_exit_guids = {
                entry.instance_guid for entry in native_exit_entries
            }
            if native_exit_entries and active_override is not False:
                if disabled_rows:
                    with viewer.flow_lock:
                        if (
                            viewer.gameplay_map != runtime.map_id
                            or getattr(viewer, "gameplay_map_event_runtime", None) is not runtime
                            or getattr(viewer, "gameplay_chase_generation", None) != generation
                            or getattr(viewer, "gameplay_exit_transition_started", False)
                        ):
                            continue
                # Some authored exits start as inactive and have no client
                # entity yet. ExitInfo only updates the cache; VariationInfo
                # creates the gate after EventUpdate activates its scene set.
                # The client records each processed GUID and ignores repeat
                # creation requests even if a later event removed the entity.
                # The pre-event closed snapshot must only prime ExitInfo.
                packet, packet_bits = encode_server_command_batch((
                    ServerCommand(
                        VARIATION_INFO_COMMAND,
                        VariationInfo(native_exit_entries),
                        0,
                    ),
                ), include_terminator=True)
                CharacterService._send_world_loot_state_batch(
                    viewer, packet, packet_bits,
                    label="map-event-native-exit-variation-info",
                )
                if map_key(runtime.map_id) == "h0001_hub":
                    _log(
                        f"published native exit creation on {runtime.map_id}: "
                        f"event_sets={tuple(entry.event_set_row for entry in native_exit_entries)}"
                    )
            for definition in viewer_definitions:
                if (
                    active_override is False
                    and (
                        definition.instance_guid in native_exit_guids
                        or int(getattr(definition, "event_set_row", -1)) >= 0
                    )
                ):
                    # This is the pre-EventUpdate snapshot. The client has
                    # not created event-bound or native scene exits yet, so
                    # asking it to update them now only produces an
                    # UpdateExitState "entity not found" warning. The
                    # post-event refresh publishes them after EventUpdate and
                    # VariationInfo create the entity.
                    continue
                is_active = definition.active
                if active_override is not None:
                    entry_active = active_override
                else:
                    entry_active = is_active
                if is_active:
                    active_viewer_definitions.append(definition)
                exit_entries.append((definition, entry_active))
            if parallel_world_tiered_exit_map:
                # Parallel World exits have one selected variation per tier.
                # Keep the staged scene-creation flow for every such map.
                # Boss rooms also have a separate staged exit flow; keep its
                # explicit per-entry active override unchanged.
                exit_info_entries = tuple(
                    ExitInfoEntry(
                        definition.name,
                        definition.destination_map_id,
                        int(entry_active),
                        definition.instance_guid,
                    )
                    for definition, entry_active in exit_entries
                )
            elif active_override is None:
                exit_info_entries = _exit_info_entries_for_access(
                    self.static_database_path,
                    runtime.map_id,
                    definitions,
                    viewer_definitions,
                )
            else:
                exit_info_entries = tuple(
                    ExitInfoEntry(
                        definition.name,
                        definition.destination_map_id,
                        int(entry_active),
                        definition.instance_guid,
                    )
                    for definition, entry_active in exit_entries
                )
            if disabled_rows:
                # ExitInfo merges into the client's cache. Close only exits
                # this viewer actually knew; publishing arbitrary inactive
                # rows would also cache unselected difficulty variations.
                active_guids = {
                    definition.instance_guid for definition in active_viewer_definitions
                }
                exit_info_entries += tuple(
                    ExitInfoEntry(
                        definition.name, definition.destination_map_id, 0,
                        definition.instance_guid,
                    )
                    for definition in previous_exits
                    if definition.event_set_row in disabled_rows
                    and definition.instance_guid not in active_guids
                )
            exit_info = ExitInfo(exit_info_entries)
            packet, packet_bits = encode_server_command_batch(
                (ServerCommand(
                    EXIT_INFO_COMMAND, exit_info, 0,
                ),),
                include_terminator=True,
            )
            with viewer.flow_lock:
                if viewer.gameplay_map != runtime.map_id:
                    continue
                if disabled_rows and (
                    getattr(viewer, "gameplay_map_event_runtime", None) is not runtime
                    or getattr(viewer, "gameplay_chase_generation", None) != generation
                    or getattr(viewer, "gameplay_exit_transition_started", False)
                ):
                    continue
            CharacterService._send_world_loot_state_batch(
                viewer, packet, packet_bits, label="map-event-exit-info"
            )
            if update_session_state:
                with viewer.flow_lock:
                    if (viewer.gameplay_map == runtime.map_id
                            and getattr(viewer, "gameplay_chase_generation", None) == generation
                            and not getattr(viewer, "gameplay_exit_transition_started", False)):
                        viewer.gameplay_map_exits = tuple(active_viewer_definitions)
            if parallel_world_tiered_exit_map:
                _log(
                    f"tiered Parallel World exits for {getattr(viewer, 'addr', '?')}: access="
                    f"{getattr(viewer, 'gameplay_map_access_id', '')!r} "
                    f"difficulty={selected_tier}; wire_guids={len(exit_entries)}; "
                    f"stage={'closed' if active_override is False else 'open'}; active="
                    f"{[d.destination_map_id for d in active_viewer_definitions]}"
                )
        _log(
            f"refreshed exits on {runtime.map_id} for "
            f"{len(sessions)} session(s)"
        )

    @staticmethod
    def _select_a_mighty_threat_waypoint_exits(runtime, definitions):
        """Keep the fast-travel waypoint at the selected Sentinel location.

        Scaling maps author one fast-travel exit at each possible Sentinel
        point. The map event activates their shared EventSet, so forwarding all
        active exits can place the waypoint at an unrelated authored point.
        Keep the exit cluster closest to the single Sentinel selected for this
        map run, while leaving the other exits and difficulty variants alone.
        """

        content = runtime.content
        catalog = runtime.catalog
        if not content.a_mighty_threat_candidate_templates(catalog):
            return tuple(definitions)
        with runtime.lock:
            selected = runtime.scaling_dungeon_sentinel_spawn
            enabled_sets = frozenset(runtime.enabled_event_sets)
        if selected is None:
            return tuple(definitions)
        spawn = next((
            row for row in content.spawn_rows
            if int(row.row_id) == int(selected[0])
        ), None)
        if spawn is None:
            return tuple(definitions)
        with runtime.lock:
            target_position = runtime.a_mighty_threat_position or spawn.position
        fast_travel_sets = frozenset(
            int(row)
            for row, event_set in content.event_sets.items()
            if any(
                "scaling_map_fast_travelpoint_start" in str(event).casefold()
                for event in event_set.events
            )
        )
        fast_travel_sets &= enabled_sets
        candidates = tuple(
            definition for definition in definitions
            if int(definition.event_set_row) in fast_travel_sets
        )
        if not candidates:
            return tuple(definitions)
        nearest = min(
            math.hypot(
                float(definition.position[0]) - float(target_position[0]),
                float(definition.position[2]) - float(target_position[2]),
            )
            for definition in candidates
        )
        selected_candidates = tuple(
            definition for definition in candidates
            if math.hypot(
                float(definition.position[0]) - float(target_position[0]),
                float(definition.position[2]) - float(target_position[2]),
            ) <= nearest + 1.0
        )
        selected_guids = {
            definition.instance_guid for definition in selected_candidates
        }
        result = tuple(
            definition for definition in definitions
            if int(definition.event_set_row) not in fast_travel_sets
            or definition.instance_guid in selected_guids
        )
        _log(
            f"A Mighty Threat selected waypoint on {runtime.map_id} at "
            f"{target_position!r}; kept {len(selected_candidates)} exit "
            f"variant(s) from {len(candidates)} authored candidate(s)"
        )
        return result

    def _map_event_combat_state(self, sessions):
        for session in sessions:
            combat = getattr(session, "gameplay_combat_state", None)
            if combat is not None:
                return combat
        return None

    def _hide_event_npcs(self, runtime, sessions, event_sets) -> None:
        """Disable registered event NPCs while retaining their actor identities."""

        wanted = frozenset(int(row) for row in event_sets)
        if not wanted:
            return
        try:
            definitions = select_local_npc_difficulty_variants(
                (
                    definition
                    for definition in load_local_npc_definitions(
                        self.static_database_path, runtime.map_id,
                        include_inactive_event_sets=True,
                    )
                    if int(getattr(definition, "event_set_row", -1)) in wanted
                ),
                getattr(runtime, "scaling_difficulty", 0),
            )
        except Exception as exc:
            _log(f"event NPC hide failed on {runtime.map_id}: {type(exc).__name__}: {exc}")
            return
        for viewer in sessions:
            with viewer.flow_lock:
                if (
                    viewer.gameplay_map != runtime.map_id
                    or getattr(viewer, "gameplay_map_event_runtime", None) is not runtime
                    or getattr(viewer, "gameplay_exit_transition_started", False)
                ):
                    continue
                generation = getattr(viewer, "gameplay_chase_generation", None)
                announced = frozenset(viewer.gameplay_announced_npc_actor_ids)
            commands = tuple(
                replace(local_npc_info(definition), enabled=False)
                for definition in definitions
                if local_npc_actor_id(definition) in announced
            )
            if not commands:
                continue
            packet, packet_bits = encode_npc_batch(
                NPCBatch(commands), include_actor_vicinity=False,
            )
            with viewer.flow_lock:
                if (
                    viewer.gameplay_map != runtime.map_id
                    or getattr(viewer, "gameplay_map_event_runtime", None) is not runtime
                    or getattr(viewer, "gameplay_chase_generation", None) != generation
                    or getattr(viewer, "gameplay_exit_transition_started", False)
                ):
                    continue
            CharacterService._send_world_loot_state_batch(
                viewer, packet, packet_bits, label="map-event-hide-npc"
            )

    def _spawn_event_npcs(self, runtime, sessions, event_sets) -> None:
        """Create the NPCs of newly enabled event sets.

        Retail created the tutorial's spellweaver with ``NewNPC`` and its
        ``NPCInfo`` when the ``a0001_start_spellweaver`` map-local event
        started (tutorial capture, 16:05:23); the map initialization only
        carries NPCs whose event set is enabled by the global event flags.
        The NPCInfo is decorated per viewer with that player's quest offers.
        """

        wanted = {int(value) for value in event_sets}
        try:
            definitions = select_local_npc_difficulty_variants(
                (
                    definition
                    for definition in load_local_npc_definitions(
                        self.static_database_path, runtime.map_id,
                        include_inactive_event_sets=True,
                    )
                    if int(getattr(definition, "event_set_row", -1)) in wanted
                ),
                getattr(runtime, "scaling_difficulty", 0),
            )
        except Exception as exc:
            _log(f"event NPCs unavailable on {runtime.map_id}: {type(exc).__name__}: {exc}")
            return
        if not definitions:
            return
        _log(
            f"revealed {len(definitions)} NPC(s) on {runtime.map_id}: "
            + ", ".join(sorted({d.template_id for d in definitions})[:6])
        )
        for viewer in sessions:
            with viewer.flow_lock:
                announced = set(viewer.gameplay_announced_npc_actor_ids)
                viewer.gameplay_announced_npc_actor_ids.update(
                    local_npc_actor_id(definition)
                    for definition in definitions
                )
            commands = []
            new_actor_ids = []
            new_definitions = []
            for definition in definitions:
                actor_id = local_npc_actor_id(definition)
                # ActorManager::RegisterActor() rejects a duplicate id and
                # DrasaClientHandler then drops the rest of this batch, which
                # would take the quest offers with it.
                if actor_id not in announced:
                    new_actor_ids.append(actor_id)
                    new_definitions.append(definition)
                    commands.append(NewNPC(
                        template_id=definition.template_id,
                        instance_guid=definition.instance_guid,
                        placement=ActorPlacement(
                            LOCAL_NPC_ACTOR_BASE, actor_id, 1, False, False
                        ),
                        rotation=definition.rotation,
                        position=definition.position,
                        enabled=True,
                        actor_id=actor_id,
                    ))
                commands.append(CharacterService._quest_decorate_npc_info(
                    self, viewer,
                    local_npc_info(definition, actor_id=actor_id),
                    definition.template_id,
                ))
            variation_entries = native_scene_npc_variation_entries(
                new_definitions,
                map_db_path=(
                    _active_client_map_database_path(runtime.map_id)
                    or map_database_path(
                        self.static_database_path, runtime.map_id,
                    )
                ),
                selected_map_difficulty=getattr(
                    viewer,
                    "gameplay_map_difficulty",
                    getattr(runtime, "scaling_difficulty", 0),
                ),
            )
            if variation_entries:
                var_packet, var_bits = encode_server_command_batch(
                    (
                        ServerCommand(
                            VARIATION_INFO_COMMAND,
                            VariationInfo(variation_entries),
                            0,
                        ),
                    ),
                    include_terminator=True,
                )
                CharacterService._send_world_loot_state_batch(
                    viewer,
                    var_packet,
                    var_bits,
                    label="map-event-npc-variation-info",
                )
            # Register dynamic NPC ids in their own reliable-ordered frame.
            # Map-entry actors use this same ordering; keeping registration
            # inside the NewNPC batch can leave late-created actors visible
            # without a client interaction target.
            if new_actor_ids:
                vicinity_packet, vicinity_bits = encode_actors_enter_vicinity_batch(
                    ActorsEnterVicinityBatch(
                        ActorsEnterVicinity(tuple(new_actor_ids)),
                        actor_id=0,
                        commands=(),
                    )
                )
                viewer.send_reliable_ordered(
                    vicinity_packet,
                    track=True,
                    label="map-event-npc-actor-vicinity",
                )
            packet, packet_bits = encode_npc_batch(
                NPCBatch(tuple(commands)), include_actor_vicinity=False,
            )
            CharacterService._send_world_loot_state_batch(
                viewer, packet, packet_bits, label="map-event-new-npc"
            )

    def _quest_spawn_monsters(self, s: Session, specifications) -> None:
        """Materialize quest ``<Spawn>`` entries at their authored map points."""

        runtime = getattr(s, "gameplay_map_event_runtime", None)
        if runtime is None or not specifications:
            return
        try:
            difficulty = int(getattr(
                s, "gameplay_map_difficulty", runtime.scaling_difficulty,
            ))
        except (TypeError, ValueError):
            difficulty = int(runtime.scaling_difficulty)
        selected = []
        seen_specs = set()
        for specification in specifications:
            if specification.difficulty:
                try:
                    if int(specification.difficulty) != difficulty:
                        continue
                except (TypeError, ValueError):
                    continue
            key = (
                str(specification.template_id).casefold(),
                str(specification.location).casefold(),
            )
            if key not in seen_specs:
                seen_specs.add(key)
                selected.append(specification)
        if not selected:
            return

        path = map_database_path(self.static_database_path, runtime.map_id)
        with connect_with_legacy_maps(path) as database:
            locations = {}
            for specification in selected:
                location = str(specification.location).casefold()
                if location in locations:
                    continue
                rows = database.execute(
                    """
                    SELECT rowid, ParentNodeIndex, Transform
                    FROM _Instance_SpawnPoint
                    WHERE lower(COALESCE(Name, ''))=?
                       OR lower(COALESCE(_ID, ''))=?
                    ORDER BY rowid
                    """,
                    (location, location),
                ).fetchall()
                points = []
                for row_id, parent_index, transform in rows:
                    try:
                        matrix = struct.unpack("<16f", bytes(transform))
                    except (TypeError, ValueError, struct.error):
                        continue
                    points.append((
                        int(row_id), int(parent_index or 0),
                        (float(matrix[12]), float(matrix[13]), float(matrix[14])),
                    ))
                if points:
                    # A few PW maps reuse one location name for difficulty
                    # variants that sit in different regions. Use the same
                    # ordered-parent selection as density-area variants.
                    parents = {}
                    for point in points:
                        parents.setdefault(point[1], point)
                    if 0 in parents:
                        locations[location] = parents[0]
                    else:
                        variants = [parents[key] for key in sorted(parents)]
                        index = min(
                            max(0, int(runtime.scaling_difficulty)),
                            len(variants) - 1,
                        )
                        locations[location] = variants[index]

        spawn_rows = []
        for index, specification in enumerate(selected):
            location = str(specification.location).casefold()
            point = locations.get(location)
            if point is None:
                _log(
                    f"quest spawn point {specification.location!r} was not "
                    f"found on {runtime.map_id}"
                )
                continue
            row_id, _parent_index, position = point
            if _load_runtime_definition(
                self.static_database_path, specification.template_id, 0,
            ) is None:
                _log(
                    f"quest spawn template {specification.template_id!r} "
                    "has no runtime definition"
                )
                continue
            spawn_rows.append(GatedSpawnRow(
                -1_000_000 - row_id - index,
                -1,
                str(specification.template_id),
                position,
            ))
        if spawn_rows:
            sessions = self._map_event_sessions(runtime)
            if s not in sessions:
                sessions = (*sessions, s)
            self._spawn_event_monsters(
                runtime, sessions, (), extra_rows=tuple(spawn_rows),
            )

    def _spawn_event_monsters(
            self, runtime, sessions, event_sets, *, extra_rows=(),
    ) -> None:
        event_sets = tuple(int(value) for value in event_sets)
        if map_key(runtime.map_id) == _SARGON_LAIR_STAGE_MAP:
            with runtime.lock:
                active_stage = _sargon_lair_stage(runtime.active_flags())
                run_completed = runtime.run_completed
            active_stage_set = (
                _SARGON_LAIR_STAGE_EVENT_SETS[
                    _SARGON_LAIR_STAGE_FLAGS[active_stage - 1]
                ]
                if active_stage and not run_completed else None
            )
            sargon_stage_sets = frozenset(
                _SARGON_LAIR_STAGE_EVENT_SETS.values()
            )
            event_sets = tuple(
                event_set for event_set in event_sets
                if event_set not in sargon_stage_sets
                or event_set == active_stage_set
            )
        rows = (*runtime.gated_spawn_rows(event_sets), *tuple(extra_rows))
        if (
            map_key(runtime.map_id) == _ANNIVERSARY_ARENA_MAP
            and (runtime.anniversary_arena_region or "random") == "random"
        ):
            # The generic arena's DB4 set stores one Sentinel encounter as
            # many alternative actor/position rows. Select one authored row
            # per run so its template and coordinates stay paired.
            sentinel_rows = tuple(
                row for row in rows
                if str(row.template_id).casefold().startswith(
                    "e_anniversary_random_sentinel_",
                )
            )
            if sentinel_rows:
                with runtime.lock:
                    selected_sentinel = (
                        runtime.anniversary_arena_selected_sentinel
                    )
                    if selected_sentinel is None:
                        selected_row = random.choice(sentinel_rows)
                        selected_sentinel = (
                            int(selected_row.row_id),
                            str(selected_row.template_id),
                        )
                        runtime.anniversary_arena_selected_sentinel = (
                            selected_sentinel
                        )
                selected_row = next((
                    row for row in sentinel_rows
                    if int(row.row_id) == selected_sentinel[0]
                    and str(row.template_id) == selected_sentinel[1]
                ), None)
                if selected_row is not None:
                    rows = tuple(
                        row for row in rows
                        if not str(row.template_id).casefold().startswith(
                            "e_anniversary_random_sentinel_",
                        )
                    ) + (selected_row,)
                    _log(
                        f"Anniversary random arena selected one DB4 Sentinel "
                        f"{selected_row.template_id!r} at row "
                        f"{selected_row.row_id}; suppressed "
                        f"{len(sentinel_rows) - 1} alternatives"
                    )
        rows = select_mortis_spawn_rows(self.static_database_path, runtime, rows)
        # Resolve this map's actor templates from its fast-travelpoint kill
        # rules. Standard scaling maps and Qaizah use different EventSet
        # names, but both signals list the one Sentinel and regional Goblin.
        a_mighty_candidates = runtime.content.a_mighty_threat_candidate_templates(
            runtime.catalog,
        )
        a_mighty_spawn_sets = (
            runtime.content.a_mighty_threat_spawn_event_set_rows(
                runtime.catalog,
            )
        )
        special_rows = tuple(
            row for row in rows
            if int(row.event_set_row) in a_mighty_spawn_sets
            and str(row.template_id).casefold() in a_mighty_candidates
        )
        sentinel_rows = tuple(
            row for row in special_rows
            if "treasure_monster" not in str(row.template_id).casefold()
        )
        if special_rows:
            with runtime.lock:
                selected_sentinel = runtime.scaling_dungeon_sentinel_spawn
                if selected_sentinel is None:
                    goblin_rows = tuple(
                        row for row in special_rows
                        if "treasure_monster" in str(row.template_id).casefold()
                    )
                    goblin_templates = tuple(sorted(
                        template for template in a_mighty_candidates
                        if "treasure_monster" in template
                    ))
                    if sentinel_rows:
                        point = random.choice(sentinel_rows)
                        template_id = point.template_id
                        if goblin_templates and random.random() < 0.15:
                            # The treasure monster replaces the Sentinel at
                            # the chosen Sentinel location. Its separate
                            # authored rows are alternate map positions, not
                            # a second location to use for the replacement.
                            template_id = random.choice(goblin_templates)
                    else:
                        point = random.choice(goblin_rows or special_rows)
                        template_id = point.template_id
                    selected_sentinel = (int(point.row_id), str(template_id))
                    runtime.scaling_dungeon_sentinel_spawn = selected_sentinel
            selected_row_id, selected_template_id = selected_sentinel
            selected_row = next(
                (row for row in special_rows if int(row.row_id) == selected_row_id),
                special_rows[0],
            )
            a_mighty_selected_position = selected_row.position
            # These map-clear EventSets also contain regular rows and broad
            # density areas at every possible Sentinel location. Keep only
            # the selected actor and the small companion pack physically
            # around it; otherwise a single map-clear signal can repopulate
            # the whole map, sometimes hundreds of actors on Qaizah maps.
            companion_rows = []
            companion_keys = set()
            for row in rows:
                if int(row.event_set_row) not in a_mighty_spawn_sets:
                    continue
                if row.template_id.casefold() in a_mighty_candidates:
                    continue
                distance = math.hypot(
                    float(row.position[0]) - float(a_mighty_selected_position[0]),
                    float(row.position[2]) - float(a_mighty_selected_position[2]),
                )
                if distance > 15.0:
                    continue
                key = (
                    int(row.event_set_row), row.template_id.casefold(),
                    tuple(round(float(value), 2) for value in row.position),
                )
                if key in companion_keys:
                    continue
                companion_keys.add(key)
                companion_rows.append(row)
            rows = tuple(
                row for row in rows
                if int(row.event_set_row) not in a_mighty_spawn_sets
            ) + tuple(companion_rows) + (
                replace(selected_row, template_id=selected_template_id),
            )
            _log(
                f"A Mighty Threat on {runtime.map_id} selected one actor "
                f"{selected_template_id!r} at spawn row {selected_row_id}; "
                f"kept {len(companion_rows)} nearby companion row(s) and "
                f"suppressed {len(special_rows) - 1} alternate fixed row(s)"
            )
        authored_rotations = {row.row_id: row.rotation for row in rows}
        # An EventSet keeps one row per difficulty variant of its boss (the
        # Heredur arena's BOSS_spawn set holds ten ``boss_heredur_scaling``
        # rows and the spawner).  The load-time population already picks one
        # phase through the boss policy; the event path must too, or every
        # variant walks in at once.
        selected = select_boss_spawn_rows(
            self.static_database_path,
            runtime.map_id,
            tuple(
                (row.row_id, row.position, row.template_id, row.event_set_row)
                for row in rows
            ),
            scaling_difficulty=runtime.scaling_difficulty,
        )
        rows = tuple(
            GatedSpawnRow(
                int(r[0]), int(r[3]), str(r[2]), tuple(r[1]),
                authored_rotations.get(int(r[0]), 0.0),
            )
            for r in selected
        )
        # Collapse stacked variation rows only after the Mortis pack and boss
        # difficulty selections: those pick specific rows out of the stacks
        # (Mortis phase 2 keeps 1530 rows in EventSet 4216), so collapsing
        # them at load time left the selections nothing to spawn.
        rows = deduplicate_parallel_world_gatekeeper_rows(runtime.map_id, rows)
        rows = deduplicate_secret_lair_leader_spawn_rows(
            runtime.map_id, rows,
        )
        selected_rows = _deduplicate_overlapping_boss_spawn_rows(
            self.static_database_path, rows,
        )
        if len(selected_rows) != len(rows):
            _log(
                f"suppressed {len(rows) - len(selected_rows)} co-located "
                f"boss spawn row(s) on {runtime.map_id}"
            )
        rows = selected_rows
        combat = self._map_event_combat_state(sessions)
        if combat is None:
            _log(
                f"{len(rows)} gated spawn row(s) on {runtime.map_id} but no "
                "combat state on the instance"
            )
            return
        encounter = combat.encounter
        database_path = encounter.static_database_path
        area_rows = event_area_spawn_rows(
            runtime, encounter, event_sets,
            a_mighty_threat_event_sets=a_mighty_spawn_sets,
            a_mighty_threat_position=(
                a_mighty_selected_position if special_rows else None
            ),
            a_mighty_threat_max_adds=5,
        )
        rows += area_rows
        # The authored cultist animset maps Death to cultist_steal_staff.
        # Its idle is start_idle; the staff theft uses its scripted despawn
        # transition, not with an extra Grimmag/China scene carrier.
        if not rows:
            return
        with combat.lock:
            alive_actor_ids = set(combat.alive_actor_ids)
            alive_bosses_by_template: dict[str, list[int]] = {}
            alive_bosses_by_position = []
            alive_secret_lair_leaders = []
            for aid in alive_actor_ids:
                m = combat.monsters.get(aid)
                if m is not None and is_secret_lair_leader(
                    runtime.map_id, m.template_id,
                ):
                    alive_secret_lair_leaders.append((
                        aid,
                        combat.monster_positions.get(aid) or m.position,
                    ))
                if m is not None and is_boss_spawn_template(database_path, m.template_id):
                    alive_bosses_by_template.setdefault(m.template_id.casefold(), []).append(aid)
                if m is not None and _is_concrete_boss(
                    database_path, m.template_id,
                ):
                    alive_bosses_by_position.append((
                        aid,
                        m.template_id,
                        combat.monster_positions.get(aid) or m.position,
                    ))

            existing_by_row = {}
            for row in rows:
                existing = tuple(sorted(
                    set(combat.find_monsters(
                        row.template_id, row.position,
                        radius=EVENT_SPAWN_DUPLICATE_RADIUS,
                    )) & alive_actor_ids
                ))
                if not existing and _is_concrete_boss(
                    database_path, row.template_id,
                ):
                    existing = _co_located_live_boss_actor_ids(
                        database_path,
                        alive_bosses_by_position,
                        row.position,
                        radius=EVENT_SPAWN_DUPLICATE_RADIUS,
                    )
                if not existing and is_boss_spawn_template(database_path, row.template_id):
                    existing = tuple(sorted(alive_bosses_by_template.get(row.template_id.casefold(), ())))
                if not existing and is_secret_lair_leader(
                    runtime.map_id, row.template_id,
                ):
                    existing = tuple(sorted(
                        aid for aid, position in alive_secret_lair_leaders
                        if math.hypot(
                            float(position[0]) - float(row.position[0]),
                            float(position[2]) - float(row.position[2]),
                        ) < SECRET_LAIR_LEADER_DUPLICATE_RADIUS
                    ))
                existing_by_row[row.row_id] = existing

            pending = tuple(
                row for row in rows if not existing_by_row[row.row_id]
            )
            actor_ids = combat.allocate_runtime_actor_ids(len(pending))
        # A map can materialize an event-gated spawn while assembling its
        # initial world.  In that case the duplicate guard correctly avoids a
        # second actor, but the actor still needs ownership by this EventSet so
        # it can be announced, counted for the objective, and retired later.
        # Register only live matching actors; a dead actor at the authored
        # point must not suppress a fresh event spawn.
        if any(existing_by_row.values()):
            with runtime.lock:
                for row in rows:
                    actor_ids_for_row = existing_by_row[row.row_id]
                    if actor_ids_for_row:
                        runtime.event_set_actor_ids.setdefault(
                            int(row.event_set_row), set()
                        ).update(actor_ids_for_row)
        if not pending:
            # A map-local event can start from a trigger while the player's
            # first 0x85 initialization is still being assembled. In that
            # window there are no ready sessions to receive the spawn, but
            # the event transition still needs to materialize its actors in
            # the shared combat state. The initialization path calls this
            # method again once PlayerReady has been queued; replay the
            # already materialized event groups to that viewer then.
            with runtime.lock:
                event_actor_ids = set().union(*(
                    runtime.event_set_actor_ids.get(int(event_set), set())
                    for event_set in event_sets
                )) if event_sets else set()
            groups = []
            seen_groups = set()
            actor_positions = {}
            for actor_id in sorted(event_actor_ids):
                # The map loader can materialize gated bosses as part of the
                # encounter's authored population. Resolve both authored and
                # runtime groups so the duplicate guard can still publish
                # that existing actor when its event starts.
                group = combat.group_for_actor(actor_id)
                if group is None or id(group) in seen_groups:
                    continue
                seen_groups.add(id(group))
                groups.append(group)
                with combat.lock:
                    actor_positions[actor_id] = combat.monster_positions.get(
                        actor_id
                    )
            for viewer in sessions:
                with viewer.flow_lock:
                    ready = viewer.gameplay_presence_ready
                if ready:
                    for group in groups:
                        # Existing in server combat state does not mean the
                        # client received NewMonster. The announcement helper
                        # reserves each sent ID under the viewer's flow lock.
                        self._announce_runtime_group(viewer, combat, group)
            matched_actor_ids = tuple(sorted(set().union(*(
                set(actor_ids_for_row)
                for actor_ids_for_row in existing_by_row.values()
            ))))
            _log(
                f"{len(rows)} gated spawn row(s) on {runtime.map_id} already "
                f"materialized as actor(s) {matched_actor_ids} at "
                f"{actor_positions!r}; replayed actor state to "
                f"{sum(1 for viewer in sessions if viewer.gameplay_presence_ready)} "
                "ready session(s)"
            )
            return
        monsters = []
        definitions = []
        spawned_rows = []
        for row, actor_id in zip(pending, actor_ids, strict=True):
            position = row.position
            scripted_cultist = (
                row.template_id.casefold() == _TUTORIAL_CULTIST_TEMPLATE
            )
            scripted_mortis_mirror = row.template_id.casefold() in {
                "pw212_sentinel_uniskel_mirror_self",
                "pw212_sentinel_uniskel_dwarf_mirror_self",
            }
            # The cinematic's staff, portal and root motion are authored
            # against this exact transform, not a navigable combat position.
            if (
                not scripted_cultist
                and not is_boss_spawn_template(database_path, row.template_id)
            ):
                try:
                    position = _grounded_spawn_position(
                        encounter.navigation,
                        encounter.terrain,
                        position,
                        reference_position=position,
                        max_horizontal_distance=EVENT_SPAWN_SNAP_DISTANCE,
                    )
                except (NavigationError, CollisionTerrainError, ValueError):
                    _log(
                        f"skipped gated monster {row.template_id!r} on "
                        f"{runtime.map_id}: spawn position {row.position!r} "
                        "does not project to walkable ground"
                    )
                    continue
                if (
                    encounter.terrain is not None
                    and not encounter.terrain.heights_at(position)
                ):
                    _log(
                        f"skipped gated monster {row.template_id!r} on "
                        f"{runtime.map_id}: no collision floor at "
                        f"{position!r}"
                    )
                    continue
            mirror_owner = (
                next((
                    viewer for viewer in sessions
                    if getattr(viewer, "gameplay_character", None) is not None
                ), None)
                if scripted_mortis_mirror else None
            )
            mirror_visual_template = None
            scripted_dragon_controller = (
                str(row.template_id).casefold()
                in _DRAGAN_STATE_OBJECT_PASSIVE_MONSTERS
            )
            runtime_definition = _load_runtime_definition(
                database_path,
                row.template_id,
                actor_id,
                stationary=(
                    scripted_mortis_mirror or scripted_dragon_controller
                ),
                activate_static_strategy=is_secret_lair_leader(
                    runtime.map_id, row.template_id,
                ),
            )
            if scripted_mortis_mirror and mirror_owner is not None:
                class_name = CLASS_NAMES.get(
                    int(mirror_owner.gameplay_character.class_id), "warrior",
                ).casefold()
                attack_template = _MORTIS_MIRROR_ATTACK_TEMPLATES.get(
                    class_name,
                    _MORTIS_MIRROR_ATTACK_TEMPLATES["warrior"],
                )
                mirror_combat = _load_runtime_definition(
                    database_path, attack_template, actor_id,
                )
                if mirror_combat is not None:
                    runtime_definition = mirror_combat
                    mirror_visual_template = _mortis_mirror_client_template(
                        str(database_path), attack_template,
                    )
            if runtime_definition is None:
                _log(f"no runtime template for {row.template_id!r}; skipped")
                continue
            if (
                runtime.map_id.casefold() == "f4203_boss"
                and row.template_id.casefold() == "f4203_boss_06_ram"
            ):
                # The ram follows its authored path far beyond the template's
                # ordinary chase leash; its fixed target is the boss gate.
                runtime_definition = replace(
                    runtime_definition,
                    run_speed=max(4.0, float(runtime_definition.run_speed)),
                    escape_range=max(220.0, float(runtime_definition.escape_range)),
                    travel_distance=max(220.0, float(runtime_definition.travel_distance)),
                )
            try:
                monster = _load_monster(
                    database_path,
                    row.template_id,
                    actor_id,
                    position,
                    monster_level=runtime.monster_level,
                    scaling_difficulty=runtime.scaling_difficulty,
                    boss_player_count=runtime.boss_player_count,
                )
            except ValueError as exc:
                _log(f"cannot load {row.template_id!r}: {exc}")
                continue
            if scripted_mortis_mirror and mirror_owner is not None:
                # NewMonster carries an optional name override after its rank
                # string. Use the player's name, while the base class template
                # lets the client resolve a localized title instead of showing
                # an untranslated *_1_template key in the boss bar.
                mirror_name = str(mirror_owner.gameplay_character.name or "")
                if mirror_name:
                    monster = replace(monster, field_f0=mirror_name)
                if mirror_visual_template:
                    # Preserve the authored Mortis id in server combat and
                    # quest state while the client renders the class model and
                    # resolves its localized title.
                    monster = replace(
                        monster, template_id=mirror_visual_template,
                    )
            if "mounted" in row.template_id.casefold():
                monster = replace(monster, field_a0=float(row.rotation))
            if (
                map_key(runtime.map_id) in LEGACY_MORTIS_PHASE_MAP_IDS
                and row.template_id.casefold() == LEGACY_MORTIS_PHASE2
            ):
                monster = replace(monster, field_a0=float(row.rotation))
            if scripted_cultist:
                monster = replace(monster, field_a0=float(row.rotation))
                _log(
                    f"tutorial cultist authored placement: "
                    f"position={monster.position!r}, yaw={row.rotation:.6f}"
                )
            elif _is_concrete_boss(database_path, row.template_id):
                # Keep the authored rotation: it points the entrance clip
                # toward the arena entry and preserves its root-motion path.
                monster = replace(monster, field_a0=float(row.rotation))
            if map_key(runtime.map_id) == "pw214_mortis_boss":
                monster = replace(monster, field_c4=max(
                    (int(getattr(s, "gameplay_chase_server_tick", 0) or 0) for s in sessions),
                    default=0,
                ) & 0xFFFFFFFF)
            monsters.append(monster)
            definitions.append(runtime_definition)
            spawned_rows.append(row)
        if not monsters:
            return
        group = _spawn_group(database_path, tuple(monsters))
        ammo = combat.load_ammo_vulnerabilities(
            database_path, group.spawn_batch.commands
        )
        with combat.lock:
            added = combat.add_runtime_monsters(
                group, definitions, ammo_vulnerabilities=ammo
            )
            # The class-matched template above is client-facing only. Keep
            # kill and quest bookkeeping attached to the authored mirror id.
            for row, monster in zip(spawned_rows, monsters, strict=True):
                if row.template_id.casefold() not in {
                    "pw212_sentinel_uniskel_mirror_self",
                    "pw212_sentinel_uniskel_dwarf_mirror_self",
                }:
                    continue
                registered = combat.monsters.get(int(monster.actor_id))
                if registered is not None:
                    combat.monsters[int(monster.actor_id)] = replace(
                        registered, template_id=str(row.template_id),
                    )
        mortis = mortis_arena(self, runtime)
        if mortis is not None:
            mortis.spawned(combat, monsters)
        with runtime.lock:
            for row, monster in zip(spawned_rows, monsters, strict=True):
                runtime.event_set_actor_ids.setdefault(
                    row.event_set_row, set()
                ).add(int(monster.actor_id))
        _log(
            f"spawned {len(added)} monster(s) on {runtime.map_id}: "
            + ", ".join(sorted({monster.template_id for monster in monsters}))
        )
        for viewer in sessions:
            with viewer.flow_lock:
                ready = viewer.gameplay_presence_ready
            if ready:
                self._announce_runtime_group(viewer, combat, group)
        if mortis is not None:
            mortis.published(combat, monsters)

        scene_actor_ids = tuple(
            monster.actor_id
            for row, monster in zip(spawned_rows, monsters, strict=True)
            if row.template_id.casefold() == _TUTORIAL_CULTIST_TEMPLATE
        )
        if scene_actor_ids:
            scheduler = getattr(runtime, "scheduler", None)
            if scheduler is None:
                _log("cannot start tutorial cultist scene: map scheduler is unavailable")
            else:
                # Publish the authored actor before switching its animation
                # from start_idle to the authored staff-theft sequence.
                handle = scheduler.timer(
                    0.35,
                    self._start_tutorial_cultist_sequence,
                    args=(runtime, combat, tuple(sessions), scene_actor_ids),
                )
                handle.start()
                _log(
                    f"queued tutorial cultist despawn sequence after actor "
                    f"initialization for {scene_actor_ids!r}"
                )

    def _start_tutorial_cultist_sequence(
            self, runtime, combat, sessions, scene_actor_ids) -> None:
        if not self._map_event_runtime_is_live(runtime):
            return
        with combat.lock:
            tick = max(
                (
                    int(getattr(viewer, "gameplay_chase_server_tick", 0) or 0)
                    for viewer in sessions
                ),
                default=0,
            )
            # Native KillCommand +0x78 maps to Messaging::Kill::SetDespawn.
            # Despawn bypasses the client's ordinary Death clip and loads
            # despawn/a0001_cultist_death, whose hijacked Death track plays
            # cultist_steal_staff. No damage types: this is a scripted scene.
            scene_commands = tuple(
                KillServerCommand(
                    Kill(
                        server_tick=tick,
                        hit_tags=(),
                        animation_time=600,
                        field_4c=0,
                        killer_actor_id=0,
                        position=tuple(combat.monster_positions[actor_id]),
                        skill_id=0,
                        projectile_id=0xFFFFFFFF,
                        field_78=True,
                    ),
                    int(actor_id),
                )
                for actor_id in scene_actor_ids
                if actor_id in combat.monster_positions
            )
        if scene_commands:
            packet, packet_bits = encode_combat_batch(
                CombatBatch(scene_commands)
            )
            stun_effects = ()
            database_path = Path(combat.encounter.static_database_path)
            try:
                with connect_with_legacy_maps(
                    f"file:{database_path.as_posix()}?mode=ro", uri=True
                ) as database:
                    stun_effects = combat._load_location_aura_effects(
                        database, "a0001_tutorial_sequence_stun_aura"
                    )
            except Exception as exc:
                _log(
                    "could not load tutorial cultist stun effect: "
                    f"{type(exc).__name__}: {exc}"
                )
            for viewer in sessions:
                with viewer.flow_lock:
                    if viewer.gameplay_combat_state is not combat:
                        continue
                CharacterService._send_world_loot_state_batch(
                    viewer, packet, packet_bits,
                    label="tutorial-cultist-scripted-despawn",
                )
                if stun_effects:
                    CharacterService._send_socket_actor_applications(
                        viewer,
                        ((LOCAL_PLAYER_ACTOR_ID, None, stun_effects),),
                        server_tick=tick,
                        label="tutorial-cultist-sequence-stun",
                    )
            if stun_effects:
                _log(
                    "applied authored tutorial cultist stun to "
                    f"{len(sessions)} session(s) for "
                    f"{max(effect.duration_ticks for effect in stun_effects)} "
                    "ticks"
                )
            else:
                _log("tutorial cultist stun aura resolved to no receiver effects")
        with combat.lock:
            retired_scene_ids = combat.retire_monsters(scene_actor_ids)
        with runtime.lock:
            for actor_ids_for_set in runtime.event_set_actor_ids.values():
                actor_ids_for_set.difference_update(retired_scene_ids)
        _log(
            f"started authored tutorial cultist despawn sequence for "
            f"actor(s) {retired_scene_ids!r}"
        )

    def _announce_runtime_group(
            self, viewer: Session, combat, group, *, force_actor_ids=()) -> None:
        """Offer a freshly spawned group to one viewer, like a MoveCommand does."""

        with viewer.flow_lock:
            if viewer.gameplay_combat_state is not combat:
                return
            encounter = viewer.gameplay_monster_encounter
            move = viewer.gameplay_last_move
            announced = set(viewer.gameplay_announced_monster_actor_ids)
            spawned = set(viewer.gameplay_spawned_monster_actor_ids)
        if encounter is None:
            return
        if move is not None:
            player_world = encounter.coordinate_frame.wire_to_world(
                move.relative_position
            )
        else:
            spawn = getattr(viewer, "gameplay_spawn_position", None)
            if spawn is None:
                return
            player_world = tuple(float(value) for value in spawn)
        # Circus Monstrorum is an event arena, not a generic ``AreaType=Boss``
        # room. Its shrine bosses are often farther than the ordinary monster
        # visibility radius from the player, so the radius-only path would keep
        # the server actor alive but never send its NewMonster to the client.
        force_arena_boss_visibility = (
            map_key(encounter.map_id) == "e_bos_arena_01"
            or load_map_encounter_policy(
                combat.encounter.static_database_path,
                combat.encounter.map_id,
            ).is_boss_room
        )
        pending_entrance = CharacterService._pending_entrance_actor_ids(viewer, combat)
        with combat.lock:
            alive = set(combat.alive_actor_ids) - pending_entrance
            positions = dict(combat.monster_positions)
            scripted_actor_ids = {
                actor_id
                for actor_id in group.actor_id_set & alive
                if (
                    combat.monsters.get(actor_id) is not None
                    and (
                        combat.monsters[actor_id].template_id.casefold()
                        in _FORCE_ANNOUNCE_EVENT_ACTORS
                        or (
                            force_arena_boss_visibility
                            and is_boss_rank(
                                combat.monsters[actor_id].rank_id
                            )
                        )
                    )
                )
            }
        candidates = (group.actor_id_set & alive) - announced
        forced = (
            (candidates | (scripted_actor_ids - spawned)) & scripted_actor_ids
        ) | (
            set(int(value) for value in force_actor_ids)
            & group.actor_id_set
            & alive
            - spawned
        )
        groups = list(CharacterService._monster_groups_within_radius(
            None,
            world_position=player_world,
            actor_ids=candidates - forced,
            positions=positions,
            radius=MONSTER_VISIBILITY_ENTER_RADIUS,
            extra_groups=(group,),
        ))
        # Scripted story actors and arena bosses must appear when their event
        # starts even outside the ordinary monster visibility radius.
        if forced:
            scripted_group = group.runtime_subset(
                forced, positions=positions
            )
            if scripted_group is not None:
                groups.append(scripted_group)
        if not groups:
            return
        with viewer.flow_lock:
            if viewer.gameplay_combat_state is not combat:
                return
            for subset in groups:
                viewer.gameplay_announced_monster_actor_ids.update(subset.actor_ids)
            viewer.gameplay_vicinity_announced = True
            # Scripted story actors must not depend on the client's optional
            # ActorRequest round trip to become visible. Reserve them before
            # announcing vicinity so a simultaneous request cannot enqueue a
            # duplicate NewMonster packet.
            scripted_spawn_ids = forced.difference(
                viewer.gameplay_spawned_monster_actor_ids
            )
            viewer.gameplay_spawned_monster_actor_ids.update(
                scripted_spawn_ids
            )
            viewer.gameplay_requested_actor_ids.update(scripted_spawn_ids)
            if scripted_spawn_ids:
                viewer.gameplay_monsters_spawned = True
        scripted_group = None
        if scripted_spawn_ids:
            scripted_group = next(
                (
                    subset for subset in groups
                    if scripted_spawn_ids.issubset(subset.actor_id_set)
                ),
                None,
            )
        for subset in groups:
            CharacterService._send_monster_vicinity(
                viewer, combat, subset,
                label="map-event-monster-vicinity",
            )
        if scripted_spawn_ids and scripted_group is not None:
            spawn_group = scripted_group.runtime_subset(
                scripted_spawn_ids, positions=positions
            )
            if spawn_group is not None:
                batch = CharacterService._publish_monster_spawn_batch(
                    viewer, combat, spawn_group.spawn_batch,
                    label="map-event-forced-monster-spawn",
                )
            else:
                batch = None
            if batch is not None:
                with combat.lock:
                    combat.activate_monsters(scripted_spawn_ids)
                    # A blocker can die after the alive snapshot above but
                    # before this retry's NewMonster is delivered. Do not let
                    # that late snapshot leave an idle actor over the newer
                    # Kill command; end the ordered stream with a discard.
                    dead_after_spawn = tuple(
                        actor_id
                        for actor_id in scripted_spawn_ids
                        if combat.monster_health.get(actor_id, 0) <= 0
                    )
                    delivered_positions = {
                        actor_id: combat.monster_positions[actor_id]
                        for actor_id in scripted_spawn_ids
                        if actor_id in combat.monster_positions
                        and actor_id not in dead_after_spawn
                    }
                if dead_after_spawn:
                    with CharacterService._monster_publication_lock(viewer):
                        with viewer.flow_lock:
                            if viewer.gameplay_combat_state is combat:
                                published_dead = tuple(
                                    actor_id for actor_id in dead_after_spawn
                                    if actor_id in viewer.gameplay_new_monster_sent_actor_ids
                                )
                                viewer.gameplay_spawned_monster_actor_ids.difference_update(
                                    dead_after_spawn
                                )
                                CharacterService._forget_published_monsters(
                                    viewer, dead_after_spawn
                                )
                                viewer.gameplay_announced_monster_actor_ids.difference_update(
                                    dead_after_spawn
                                )
                                viewer.gameplay_requested_actor_ids.difference_update(
                                    dead_after_spawn
                                )
                                for actor_id in dead_after_spawn:
                                    viewer.gameplay_delivered_monster_positions.pop(
                                        actor_id, None
                                    )
                                viewer.gameplay_monsters_spawned = bool(
                                    viewer.gameplay_spawned_monster_actor_ids
                                )
                                viewer.gameplay_vicinity_announced = bool(
                                    viewer.gameplay_announced_monster_actor_ids
                                )
                            else:
                                published_dead = ()
                        if published_dead:
                            viewer.send_reliable_ordered(
                                encode_discard_monster_batch(published_dead),
                                track=True,
                                label="map-event-monster-spawn-race-discard",
                            )
                    if published_dead:
                        _log(
                            "discarded blocker(s) killed during map-event "
                            f"NewMonster retry: {published_dead!r}"
                        )
                with viewer.flow_lock:
                    if viewer.gameplay_combat_state is combat:
                        viewer.gameplay_delivered_monster_positions.update(
                            delivered_positions
                        )
                # Event-owned bosses and blockers bypass the ordinary
                # ActorRequest path. That path normally starts the map's
                # chase loop after NewMonster is delivered; without the same
                # wake-up here, these actors stay idle until a player casts a
                # skill (whose combat handler happens to restart the worker).
                if delivered_positions:
                    CharacterService._start_monster_chase(viewer)
                _log(
                    f"sent forced NewMonster state "
                    f"{tuple(sorted(scripted_spawn_ids))} to {viewer.addr!r}"
                )
        if forced:
            _log(
                f"force-published actor(s) {tuple(sorted(forced))} "
                f"to {viewer.addr!r}"
            )

    def _retire_event_monsters(self, runtime, sessions, event_sets) -> None:
        combat = self._map_event_combat_state(sessions)
        if combat is None:
            return
        wanted = set(int(value) for value in event_sets)
        rows = runtime.content.spawn_rows_for_sets(wanted)
        with runtime.lock:
            actor_ids = set()
            for event_set in wanted:
                actor_ids.update(runtime.event_set_actor_ids.pop(event_set, ()))
        with combat.lock:
            for row in rows:
                actor_ids.update(combat.find_monsters(
                    row.template_id, row.position,
                    radius=EVENT_SPAWN_DUPLICATE_RADIUS,
                ))
            retired = combat.retire_monsters(tuple(sorted(actor_ids)))
        if not retired:
            return
        _log(f"retired {len(retired)} monster(s) on {runtime.map_id}")
        retired_set = set(retired)
        for viewer in sessions:
            with CharacterService._monster_publication_lock(viewer):
                with viewer.flow_lock:
                    if viewer.gameplay_combat_state is not combat:
                        continue
                    discard = tuple(sorted(
                        retired_set & viewer.gameplay_new_monster_sent_actor_ids
                    ))
                    viewer.gameplay_spawned_monster_actor_ids.difference_update(retired_set)
                    CharacterService._forget_published_monsters(viewer, retired_set)
                    viewer.gameplay_announced_monster_actor_ids.difference_update(retired_set)
                    viewer.gameplay_requested_actor_ids.difference_update(retired_set)
                    for actor_id in retired_set:
                        viewer.gameplay_delivered_monster_positions.pop(actor_id, None)
                if discard:
                    viewer.send_reliable_ordered(
                        encode_discard_monster_batch(discard),
                        track=True,
                        label="map-event-discard-monster",
                    )


__all__ = ["MapEventService"]
