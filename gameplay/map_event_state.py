"""Map-local scripted events: signals, event definitions, and gated content.

Retail scripts a dungeon with three tables.  ``_Template_Signal`` in
``static.db4`` turns a world happening (a kill, a prop interaction, a
trigger-volume hit, a map entry) into a named signal when its conditions
hold.  ``_Template_Events`` rows with ``MapLocal=1`` consume those signals
through ``StartSignalId``/``EndSignalId``.  Each map database then gates its
placed spawn points, state objects, exits, and trigger volumes behind
``_Instance_EventSets`` flags such as ``BOSS_death=True;``.  Everything
below is read-only content; the mutable per-map-instance state lives in
:class:`MapEventRuntime`.
"""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field, replace
from functools import lru_cache
import math
from pathlib import Path
import random
import re
import sqlite3
from dso_server.persistence.static_schema_compat import connect_with_legacy_maps, columns
import threading
import time
import uuid
import xml.etree.ElementTree as ET
from types import MappingProxyType
from typing import Iterable, Mapping

from dso_server.runtime import resident_content
from dso_server.runtime.file_revisions import observed_revision, resolved_path
from dso_server.gameplay.prop_loot import has_prop_loot
from dso_server.gameplay.boss_encounter_policy import load_map_encounter_policy
from dso_server.gameplay.quest_content import (
    KHALYS_DESK_DIALOG_ID,
    KHALYS_DESK_MAP_ANCHORS,
)
from dso_server.gameplay.local_map_state import (
    CRAFTING_DUNGEON_LEADER_PRESENT_FLAG,
    CRAFTING_DUNGEON_MAP_ID,
    _active_client_map_database_path,
    LOCAL_PROP_ID_BASE,
    active_client_instance_guid_overrides,
    effective_event_set_declarations,
    local_prop_actor_base,
    map_database_path,
)
from dso_server.protocol.prop_protocol import (
    PROP_STATE_ACTIVE,
    PROP_STATE_USED,
    NewProp,
    ZERO_GUID,
)


# The client addresses props by the **low 16 bits** of the prop id only:
# ``ClientPropManager::RegisterPropEntity`` (0x1402197c5) and the world's
# prop lookup (0x1409ec90e) both ``movzx`` the id's low word before indexing
# their arrays, so two props whose ids differ only above bit 15 overwrite each
# other on the client. ``_Instance_StateObjectSpawnPoint`` rows share rowids
# with scene state objects, so spawn-point props follow the scene rows in one
# sequence. Props also share the world actor-id space with NPCs: the first prop
# starts after the highest authored NPC id, including NPCs gated for later
# events. This matches the working DRASA path, which allocates prop ids after
# the map's NPC ids.
PROP_INDEX_LIMIT = 1000


def prop_index(prop_id: int) -> int:
    """The slot the client selects for a prop id."""

    return int(prop_id) & 0xFFFF


def spawn_prop_id(
    scene_row_limit: int,
    row_id: int,
    *,
    prop_actor_base: int = LOCAL_PROP_ID_BASE,
    spot_index: int | None = None,
) -> int:
    """Prop id for spawn-point ``row_id`` placed after ``scene_row_limit`` rows."""

    base_slot = prop_index(prop_actor_base)
    if spot_index is not None:
        index = int(scene_row_limit) + int(spot_index)
    else:
        index = int(scene_row_limit) + int(row_id) - 1
    slot = base_slot + index
    if slot >= PROP_INDEX_LIMIT:
        available = max(1, PROP_INDEX_LIMIT - base_slot)
        slot = base_slot + (index % available)
    return (int(prop_actor_base) & ~0xFFFF) + slot
# Retail sends an empty operation string in every PropInfo, even for the
# crafting workbench and for eggs the player then clicks: the client keeps
# the template's own operation, and an empty string does not block clicking.
WIRE_PROP_OPERATION = ""

# Bloodshed is difficulty tier 8 in ``_Template_MapAccessGroup`` (the ``_08``
# access groups carry ``mapeffect_bloodshed`` and the ``BloodShedInfo`` text).
# The bloody sludges (``all_guardian_bloodshed_thing_blood_01``) sit in every
# dungeon's spawn-point table without an EventSet: their skills are the
# ``*_BLOODSHED`` variants, the ``bloodshed-challenge-01-n`` quest that clears
# them is activated only on ``*_08`` maps, and ``CLOSE_MAP_BLOODSHED`` fires on
# their kill.  Nothing in the map data gates the rows themselves, so the server
# gates them by tier.
BLOODSHED_DIFFICULTY = 8

# A Mighty Threat actors are authored as several location and treasure-monster
# rows in the map-clear EventSet. The server selects exactly one per map run.
A_MIGHTY_THREAT_MAPS = frozenset({
    "a0402_culttower01", "a0403_culttower02", "a0405_swampcave",
    "a0406_dun", "a0503_dun", "a0504_dun", "a0505_dun",
    "a0600_dragonfortress", "a0601_defiledsanctum",
    "a0602_dragonslair01", "a0603_dragonslair02", "b1202_dun",
    "b1204_dun", "c2102_dun", "c2301_dun", "c2203_dun",
    "c2302_dun", "c2303_dun", "f4102_dun", "f4202_dun",
    "g0001_beach_01_dun", "g0002_jungle_01_dun",
    "g0005_temple_ice_03_dun", "g0006_temple_water_01_dun",
    "g0007_temple_fire_01_dun", "g0010_temple_life_01_dun",
    "g0011_temple_death_01_dun", "h0003_oasis_dun",
    "h0004_temple_dun", "h0006_valley_dun",
    "h0007_treasure_cave_dun", "a0202_kingscrypt01",
    "a0203_kingscrypt02", "a0301_witchhole", "a0303_wildcave",
    "ce202504", "ce202503", "ce202502",
})
A_MIGHTY_THREAT_SENTINELS = frozenset({
    "a0202_sentinel_skeleton_archer_scale",
    "a0203_sentinel_undead_mage_scale",
    "a0301_sentinel_meanie_summoner_scale",
    "a0303_sentinel_beastman_stag_scale",
    "ce202504_sentinel_eye_demon_scale",
    "ce202503_sentinel_mindless_fiends_scale",
    "ce202502_sentinel_shijieshouwei_scale",
})
A_MIGHTY_THREAT_TREASURE_MONSTERS = frozenset({
    "a0000_duria_dungeons_treasure_monster_01",
    "a0000_teganswall_dungeons_treasure_monster_01",
    "b0000_norselands_dungeons_treasure_monster_01",
    "c0000_helios_dungeons_treasure_monster_01",
    "f0000_myrdosh_dungeons_treasure_monster_01",
    "g0000_lortac_dungeons_treasure_monster_01",
    "h0000_qaizah_dungeons_treasure_monster_01",
})
A_MIGHTY_THREAT_TEMPLATES = (
    A_MIGHTY_THREAT_SENTINELS | A_MIGHTY_THREAT_TREASURE_MONSTERS
)

# Spawn-point chest variants are authored on top of each other: one location
# holds a ``normal_*`` free chest (map-level loot, tier 0), one ``scaling_*``
# free chest per scaling tier, and the ``scaling_magic/rare/epic`` chests plus
# their treasure-goblin twins.  ``_Template_MapDifficulty`` carries the per-tier
# chance of each rarity; retail shows one chest per spot.
CHEST_LOCATION_RADIUS = 1.5
_CHEST_TIER_MARKERS = ("_epic_", "_rare_", "_magic_")
# Odds of a stacked amphora spot showing each variant, by keys per use:
# free small, one-key normal, five-key golden (not from retail data).
_CHEST_VARIANT_WEIGHTS = {0: 50, 1: 40, 5: 10}
# Elemental lairs stack 5/25/100-lockpick chests on one transform. Those are
# alternative rewards, not an amphora price ladder, so every tier gets an
# equal share of the stable per-instance roll.
_LOCKPICK_CHEST_KEY_ID = "lockpick"
# Defeat the Undefeatable's boss rooms author six chest spots along the
# entrance corridor and stack both chest types on every one of them. Retail
# filled only some of them, and more at higher difficulties: 2 at Normal to
# Excruciating, 3 at Fatal, 4 at Infernal I-III and 5 at Infernal IV. The
# golden chest is the rarer type ("this Golden Chest will not always spawn")
# and its chance grows with the difficulty; the exact odds are not published,
# so these are a monotonic approximation.
BOSS_REWARD_CHEST_TEMPLATES = frozenset({
    "e_bos_02_reward_chest_01", "e_bos_02_golden_chest_01",
})
DTU_CIRCUS_SUPERCHEST_PREFIX = "e_bos_02_super_chest"
_DTU_BOSS_MAP_ALIASES = {
    "e_bos_herald_pw_boss": "e_bos_02_herald_01",
    "e_bos_sigrismarr_pw_boss": "e_bos_02_sigrismarr_01",
    "e_bos_khalys_pw_boss": "e_bos_02_khalys_01",
}
BOSS_REWARD_CHEST_COUNTS = (2, 2, 2, 3, 4, 4, 4, 5)
BOSS_REWARD_GOLDEN_CHANCE = (0.10, 0.14, 0.18, 0.24, 0.32, 0.42, 0.52, 0.65)
# Circus Monstrorum authors one statue per boss each shrine can summon, all on
# the same pedestal transform: Heredur and Bloodmage on the first shrine,
# Arachna, Magotina and Karabossa on the second, Bearach and Asar on the third,
# M'Edusa and Nefertari on the fourth. Retail shows one of them ("only one boss
# spawns per Shrine"). The client binds every prop to its own scene entity, so
# publishing them all puts two or three statues inside each other and the
# shrine reads as missing on screen.
CIRCUS_SHRINE_TEMPLATES = frozenset({
    "e_bos_arena_heredur", "e_bos_arena_bloodmage",
    "e_bos_arena_spiderwitch", "e_bos_arena_magotina",
    "e_bos_arena_karabossa", "e_bos_arena_bearach", "e_bos_arena_asar",
    "e_bos_arena_medusa", "e_bos_arena_nefertari",
})
# The big elemental Secret Lairs author nine summoning statues -- one per boss
# the run can offer -- and place all of them on one transform. The client
# binds each statue to its own scene entity, so publishing nine puts eight of
# them inside the ninth and the pedestal reads as empty. Retail shows the boss
# the access route selected ("only one boss spawns per Shrine"), which is
# exactly the ``ed_e_bos_<boss>_spawn`` flag the route sets. The statue also
# names its boss in ``_Template_StateObject.MonsterId``/``SpawnPoint``, so the
# click is what actually summons it.
SECRET_LAIR_SUMMON_FLAGS = MappingProxyType({
    "e_bos_secret_lair_heredur": "ed_e_bos_heredur_spawn",
    "e_bos_secret_lair_medusa": "ed_e_bos_medusa_spawn",
    # Arachna's authored spawn flag is named after the statue, not the boss.
    "e_bos_secret_lair_spiderwitch": "ed_e_bos_arachna_spawn",
    "e_bos_secret_lair_bearach": "ed_e_bos_bearach_spawn",
    "e_bos_secret_lair_asar": "ed_e_bos_asar_spawn",
    "e_bos_secret_lair_magotina": "ed_e_bos_magotina_spawn",
    "e_bos_secret_lair_karabossa": "ed_e_bos_karabossa_spawn",
    "e_bos_secret_lair_bloodmage": "ed_e_bos_bloodmage_spawn",
    "e_bos_secret_lair_nefertari": "ed_e_bos_nefertari_spawn",
})
SECRET_LAIR_SUMMON_TEMPLATES = frozenset(SECRET_LAIR_SUMMON_FLAGS)
SECRET_LAIR_SUMMON_FLAG_NAMES = frozenset(SECRET_LAIR_SUMMON_FLAGS.values())
# Dungeons may repeat each herb and ore location across difficulty rows, but
# a run should expose only a changing subset of the distinct client props.
# Keep the selected count within this range so every run has useful resources
# without lighting up every location at once.
DUNGEON_RESOURCE_MIN_FRACTION = 0.20
DUNGEON_RESOURCE_MAX_FRACTION = 0.40
NEW_MOON_RECALL_ALTAR_IDS = frozenset(
    f"e_new_02_{realm}_recall_altar_{index:02d}"
    for realm in ("karabossa", "magotina")
    for index in range(1, 4)
)
FULL_MOON_VARGULF_ALTAR_IDS = frozenset({"e_ful_02_werewolf_altar"})
FULL_MOON_VARGULF_TEMPLATE_ID = (
    "e_ful_02_varholm_night_00_miniboss_werewolf_01"
)
FULL_MOON_VARGULF_SPAWNPOINT_ID = (
    "e_ful_02_varholm_night_00_miniboss_werewolf_01_spawnpoint"
)
FULL_MOON_VARGULF_FIGHT_EVENT_KEY = "e_ful_02_vargulf_fight_01"
FULL_MOON_VARGULF_WAVE_EVENT_KEY = "e_ful_02_vargulf_fight"
BLOODMOON_MAP_ID = "e_fullmoon_varholm_blood_dun"
BLOODMOON_LEADER_TEMPLATES = frozenset({
    "e_ful_02_varholm_bloodmoon_leader_werewolf_melee_01",  # Simurr
    "e_ful_02_varholm_bloodmoon_leader_werewolf_melee_02",  # Floshamm
    "e_ful_02_varholm_bloodmoon_leader_werewolf_ranged_01",  # Fezirw
})
NEW_MOON_CAULDRON_TEMPLATE_IDS = frozenset({
    "e_new_02_pot_white_01",
    "e_new_02_pot_black_01",
})

# Authored per-difficulty reward chests in the parallel-world boss arenas.
PARALLEL_WORLD_REWARD_CHEST_INSTANCE_IDS = frozenset({
    "pw_run_lootchest", "pw_run_lootchest_gold",
})

SERVER_SIGNAL_TYPES = frozenset({"serversignal", "mapsignal"})
CLIENT_REPORTED_SIGNAL_TYPES = frozenset({"clienttoserversignal", "clientsignal"})
_DRAGAN_GRAVE_BOSS_DEATH_SIGNAL = (
    "e_dra_03_grave_set_trader_spawn_start_signal"
)

_DIFFICULTY_SUFFIX = re.compile(r"_diff_\d+$", re.IGNORECASE)


def _tokens(value: object) -> tuple[str, ...]:
    return tuple(
        token.strip()
        for token in str(value or "").replace(",", ";").split(";")
        if token.strip()
    )


def _folded_tokens(value: object) -> tuple[str, ...]:
    return tuple(token.casefold() for token in _tokens(value))


def bloodshed_only_template(template_id: object) -> bool:
    """Whether a spawn row belongs to the Bloodshed tier alone."""

    return "bloodshed" in str(template_id or "").casefold()


def map_key(value: object) -> str:
    """Normalize a map or access-group id the way signal rows name maps."""

    return _DIFFICULTY_SUFFIX.sub("", str(value or "").strip()).casefold()


def is_dtu_boss_arena_map(map_id: object) -> bool:
    """Whether a map id names a Defeat the Undefeatable boss arena."""

    name = map_key(map_id)
    name = _DTU_BOSS_MAP_ALIASES.get(name, name)
    return name.startswith("e_bos_02_") or name == "e_bos_grimmag_pw_boss"


def _is_dtu_difficulty_chest(map_id: object, definition) -> bool:
    name = map_key(map_id)
    name = _DTU_BOSS_MAP_ALIASES.get(name, name)
    template = str(definition.template_id or "").casefold()
    instance = str(definition.instance_id or "").casefold()
    if name == "e_bos_arena_01":
        return template.startswith(DTU_CIRCUS_SUPERCHEST_PREFIX)
    return is_dtu_boss_arena_map(name) and (
        template in BOSS_REWARD_CHEST_TEMPLATES
        or instance in BOSS_REWARD_CHEST_TEMPLATES
    )


def _is_signal_statue(definition) -> bool:
    """Whether a scene prop is a one-shot clickable statue with no loot.

    Those are the authored "pick one of these" variants: Circus Monstrorum's
    shrine pedestals carry one statue per boss that shrine can summon. A prop
    with loot (amphorae) or a quest switch is handled by its own selector, and
    reusable props (workbenches) must never be thinned out.
    """

    return bool(
        definition.kind == "scene"
        and definition.signal_referenced
        and definition.one_shot
        and not definition.workbench
        and not definition.individual_usage
        and not definition.quest_switch_id
        and not (definition.loot_list_id or definition.chest_id)
        and str(definition.template_id).casefold() in CIRCUS_SHRINE_TEMPLATES
    )


def _is_secret_lair_summon(definition) -> bool:
    """Whether a spawn prop is one of a lair's boss-summoning statues."""

    return bool(
        definition.kind == "spawn"
        and str(definition.template_id).casefold() in SECRET_LAIR_SUMMON_TEMPLATES
    )


ELEMENTAL_SECRET_LAIR_MAP_IDS = frozenset({
    "i0001_andermagic_small_dun", "i0002_andermagic_big_dun",
    "i0003_fire_small_dun", "i0004_fire_big_dun",
    "i0005_ice_small_dun", "i0006_ice_big_dun",
    "i0007_lightning_small_dun", "i0008_lightning_big_dun",
    "i0009_physical_small_dun", "i0010_physical_big_dun",
    "i0011_poison_small_dun", "i0012_poison_big_dun",
})
SECRET_LAIR_LEADER_DUPLICATE_RADIUS = 2.5


def is_secret_lair_leader(map_id: object, template_id: object) -> bool:
    """Whether this is one of the elemental Secret Lair Guardian Leaders."""

    return (
        map_key(map_id) in ELEMENTAL_SECRET_LAIR_MAP_IDS
        and "leader_guardian_" in str(template_id or "").casefold()
    )


@dataclass(frozen=True)
class SignalRule:
    """One ``_Template_Signal`` row."""

    signal_id: str
    signal_type: str
    event_type: str
    params: tuple[str, ...]
    maps: frozenset[str]
    min_level: int
    max_level: int
    classes: frozenset[str]
    player_amount: int
    events_running: tuple[str, ...]
    events_not_running: tuple[str, ...]
    requires_quest_state: bool
    enabled: bool
    quest_accepted: tuple[str, ...] = ()
    quest_not_accepted: tuple[str, ...] = ()
    quest_solved: tuple[str, ...] = ()
    quest_not_solved: tuple[str, ...] = ()
    quest_task_done: tuple[str, ...] = ()
    quest_task_not_done: tuple[str, ...] = ()
    maps_unlocked: tuple[str, ...] = ()
    maps_not_unlocked: tuple[str, ...] = ()

    @property
    def server_evaluated(self) -> bool:
        return self.signal_type in SERVER_SIGNAL_TYPES or (
            self.signal_type == "clientsignal"
            and self.event_type in {
                "playerenteredmap",
                # Quest turn-in is committed by the server and emits
                # PlayerClosedQuest. Map scripts use it to reveal follow-up
                # quest NPCs (for example Saving Souls' citizen in
                # a0401_oldchapel); without evaluating this signal, the
                # EventSet remains closed until some unrelated map-entry
                # path happens to reveal the actor.
                "playerclosedquest",
                "playerlevelup",
                # PlayerKilledMonster is also raised from the server's
                # authoritative combat callback. Evaluate ClientSignal rules
                # for that event there so boss-death gates do not depend on
                # the client reporting its own kill back as a staging signal.
                "playerkilledmonster",
                # Resolve prop signals from the server's authoritative prop
                # table instead of trusting a client StagingSignal payload.
                "playerinteractedprop",
            }
        )

    @property
    def fraction(self) -> float:
        try:
            return float(self.params[0]) if self.params else 1.0
        except ValueError:
            return 1.0

    def accepts(
        self,
        *,
        map_id: str,
        running_events: frozenset[str],
        player_level: int,
        class_name: str,
        player_count: int,
        quests_accepted: frozenset[str] = frozenset(),
        quests_solved: frozenset[str] = frozenset(),
        tasks_done: frozenset[str] = frozenset(),
        unlocked_maps: frozenset[str] = frozenset(),
    ) -> bool:
        if not self.enabled:
            return False
        if self.maps and map_key(map_id) not in self.maps:
            return False
        # Quest conditions read the character's log (services/quests.py):
        # "accepted" is any quest in the log that is not closed, "solved" a
        # closed one, and task tokens are ``<quest>:<task title>``.
        if any(q not in quests_accepted for q in self.quest_accepted):
            return False
        if any(q in quests_accepted for q in self.quest_not_accepted):
            return False
        if any(q not in quests_solved for q in self.quest_solved):
            return False
        if any(q in quests_solved for q in self.quest_not_solved):
            return False
        if any(t not in tasks_done for t in self.quest_task_done):
            return False
        if any(t in tasks_done for t in self.quest_task_not_done):
            return False
        if self.maps_unlocked or self.maps_not_unlocked:
            discovered = frozenset(map_key(value) for value in unlocked_maps)
            if any(value not in discovered for value in self.maps_unlocked):
                return False
            if any(value in discovered for value in self.maps_not_unlocked):
                return False
        if self.min_level and player_level < self.min_level:
            return False
        if self.max_level and player_level > self.max_level:
            return False
        if self.classes and class_name.casefold() not in self.classes:
            return False
        if self.player_amount > 0 and player_count < self.player_amount:
            return False
        if any(event not in running_events for event in self.events_running):
            return False
        if any(event in running_events for event in self.events_not_running):
            return False
        return True


@dataclass(frozen=True)
class MapLocalEventDefinition:
    """One ``_Template_Events`` row with ``MapLocal=1``."""

    event_id: str
    wire_id: int
    start_signals: tuple[str, ...]
    end_signals: tuple[str, ...]
    start_delay: float
    duration: float
    maps: frozenset[str]
    client_only: bool

    @property
    def key(self) -> str:
        return self.event_id.casefold()

    @property
    def wave_label(self) -> str | None:
        # Numbered waves also carry difficulty suffixes (_pw, _scaling,
        # _event, _normal_01) and sometimes A/B spawn variants. Presentation
        # events such as wave_countdown_01 and wave_done are not waves.
        match = re.search(r"(?:^|_)(?:monster)?wave_?(\d+)[a-z]?(?=_|$)", self.key)
        if match:
            return f"Wave {int(match.group(1))}"
        if self.key.endswith("_boss_wave"):
            return "Boss wave"
        if re.search(r"_monster_?waves?(?:_single)?$", self.key):
            return "Monster wave"
        return None

    def applies_to(self, map_id: str) -> bool:
        return not self.maps or map_key(map_id) in self.maps


@dataclass(frozen=True)
class SignalContext:
    """What happened, and the state the signal conditions read."""

    map_id: str
    params: frozenset[str]
    running_events: frozenset[str]
    player_level: int = 1
    class_name: str = ""
    player_count: int = 1
    present_templates: frozenset[str] = frozenset()
    alive_templates: frozenset[str] = frozenset()
    dead_fraction: float = 0.0
    quests_accepted: frozenset[str] = frozenset()
    quests_solved: frozenset[str] = frozenset()
    tasks_done: frozenset[str] = frozenset()
    unlocked_maps: frozenset[str] = frozenset()


@dataclass(frozen=True)
class MapSignalCatalog:
    rules_by_event_type: Mapping[str, tuple[SignalRule, ...]]
    rules_by_signal_id: Mapping[str, SignalRule]
    events: Mapping[str, MapLocalEventDefinition]
    events_by_start_signal: Mapping[str, tuple[str, ...]]
    events_by_end_signal: Mapping[str, tuple[str, ...]]

    def rule(self, signal_id: str) -> SignalRule | None:
        return self.rules_by_signal_id.get(str(signal_id).casefold())

    def event(self, event_id: str) -> MapLocalEventDefinition | None:
        return self.events.get(str(event_id).casefold())

    def evaluate(
        self, event_type: str, context: SignalContext,
    ) -> tuple[SignalRule, ...]:
        """Return the server-evaluated rules that fire for ``event_type``."""

        kind = str(event_type).casefold()
        fired = []
        for rule in self.rules_by_event_type.get(kind, ()):
            if not rule.accepts(
                map_id=context.map_id,
                running_events=context.running_events,
                player_level=context.player_level,
                class_name=context.class_name,
                player_count=context.player_count,
                quests_accepted=context.quests_accepted,
                quests_solved=context.quests_solved,
                tasks_done=context.tasks_done,
                unlocked_maps=context.unlocked_maps,
            ):
                continue
            if kind == "monsterseliminated":
                listed = frozenset(rule.params)
                present = listed & context.present_templates
                if (
                    not present
                    or not (listed & context.params)
                    or (listed & context.alive_templates)
                ):
                    continue
            elif kind == "monsterseliminatedpercentage":
                if context.dead_fraction + 1e-9 < rule.fraction:
                    continue
            elif kind == "playerkillmonstergetscore":
                try:
                    current_score = max(
                        int(value) for value in context.params
                    )
                    required_score = min(int(value) for value in rule.params)
                except (TypeError, ValueError):
                    if rule.params and not (frozenset(rule.params) & context.params):
                        continue
                else:
                    if current_score < required_score:
                        continue
            elif rule.params and not (frozenset(rule.params) & context.params):
                continue
            fired.append(rule)
        return tuple(fired)


def _load_signal_catalog(
    database_path: str, mtime_ns: int, size: int,
) -> MapSignalCatalog:
    del mtime_ns, size
    path = Path(database_path)
    rules_by_type: dict[str, list[SignalRule]] = {}
    rules_by_id: dict[str, SignalRule] = {}
    events: dict[str, MapLocalEventDefinition] = {}
    by_start: dict[str, list[str]] = {}
    by_end: dict[str, list[str]] = {}
    with connect_with_legacy_maps(
        f"file:{path.as_posix()}?mode=ro", uri=True
    ) as database:
        database.row_factory = sqlite3.Row
        for row in database.execute("SELECT * FROM _Template_Signal"):
            signal_id = str(row["SignalId"] or "").strip()
            if not signal_id:
                continue
            signal_type = str(row["SignalType"] or "").casefold()
            event_type = str(row["EventType"] or "").casefold()
            params = _folded_tokens(row["EventParam"])
            maps = frozenset(map_key(value) for value in _tokens(row["Map"]))
            enabled = bool(int(row["Enabled"] or 0))
            # This map-local trader event references a disabled DB4 signal
            # even though its event-set pair and boss-death condition are
            # authored. Enable only that exact server-evaluated gate.
            if (
                signal_id.casefold() == _DRAGAN_GRAVE_BOSS_DEATH_SIGNAL
                and signal_type == "clientsignal"
                and event_type == "playerkilledmonster"
                and "e_dra_03_dun_grave_01" in maps
                and "e_dra_03_miniboss_spider" in params
            ):
                enabled = True
            rule = SignalRule(
                signal_id=signal_id,
                signal_type=signal_type,
                event_type=event_type,
                params=params,
                maps=maps,
                min_level=int(row["MinLevel"] or 0),
                max_level=int(row["MaxLevel"] or 0),
                classes=frozenset(_folded_tokens(row["CharClass"])),
                player_amount=int(row["PlayerAmount"] or 0),
                events_running=_folded_tokens(row["EventRunning"]),
                events_not_running=_folded_tokens(row["EventNotRunning"]),
                requires_quest_state=any(
                    _tokens(row[column])
                    for column in ("QuestAccepted", "QuestSolved", "QuestTaskDone")
                ),
                enabled=enabled,
                quest_accepted=_folded_tokens(row["QuestAccepted"]),
                quest_not_accepted=_folded_tokens(row["QuestNotAccepted"]),
                quest_solved=_folded_tokens(row["QuestSolved"]),
                quest_not_solved=_folded_tokens(row["QuestNotSolved"]),
                quest_task_done=_folded_tokens(row["QuestTaskDone"]),
                quest_task_not_done=_folded_tokens(row["QuestTaskNotDone"]),
                maps_unlocked=tuple(map_key(value) for value in _tokens(row["MapUnlocked"])),
                maps_not_unlocked=tuple(map_key(value) for value in _tokens(row["MapNotUnlocked"])),
            )
            rules_by_id[signal_id.casefold()] = rule
            if rule.server_evaluated:
                rules_by_type.setdefault(rule.event_type, []).append(rule)
        for row in database.execute(
            "SELECT rowid - 1 AS wire_id, * FROM _Template_Events "
            "WHERE COALESCE(MapLocal, 0)=1"
        ):
            event_id = str(row["Id"] or "").strip()
            if not event_id:
                continue
            definition = MapLocalEventDefinition(
                event_id=event_id,
                wire_id=int(row["wire_id"]),
                start_signals=_folded_tokens(row["StartSignalId"]),
                end_signals=_folded_tokens(row["EndSignalId"]),
                start_delay=max(0.0, float(row["MapEventStartDelay"] or 0.0)),
                duration=max(0.0, float(row["MapEventDuration"] or 0.0)),
                maps=frozenset(map_key(value) for value in _tokens(row["Map"])),
                client_only=bool(int(row["ClientOnly"] or 0)),
            )
            events[definition.key] = definition
            for signal in definition.start_signals:
                by_start.setdefault(signal, []).append(definition.key)
            for signal in definition.end_signals:
                by_end.setdefault(signal, []).append(definition.key)
    return MapSignalCatalog(
        rules_by_event_type=MappingProxyType({
            key: tuple(values) for key, values in rules_by_type.items()
        }),
        rules_by_signal_id=MappingProxyType(rules_by_id),
        events=MappingProxyType(events),
        events_by_start_signal=MappingProxyType({
            key: tuple(values) for key, values in by_start.items()
        }),
        events_by_end_signal=MappingProxyType({
            key: tuple(values) for key, values in by_end.items()
        }),
    )


_signal_catalog_cache = lru_cache(maxsize=4)(_load_signal_catalog)


def load_map_signal_catalog(static_database_path: str | Path) -> MapSignalCatalog:
    # A hot lookup (every signal, exit and reveal check): reuse the last
    # observed static.db4 revision instead of stat()ing it each call.
    path = resolved_path(str(static_database_path))
    revision = observed_revision(path)
    if revision is None:
        raise FileNotFoundError(path)
    return _signal_catalog_cache(str(path), *revision)


@dataclass(frozen=True)
class EventSetDefinition:
    row: int
    required: frozenset[str]
    forbidden: frozenset[str]

    @property
    def events(self) -> frozenset[str]:
        return self.required | self.forbidden

    def satisfied(self, active: frozenset[str]) -> bool:
        return (not self.required or bool(self.required & active)) and not (self.forbidden & active)


@dataclass(frozen=True)
class GatedSpawnRow:
    row_id: int
    event_set_row: int
    template_id: str
    position: tuple[float, float, float]
    rotation: float = 0.0
    # ``MapVariation`` family and difficulty tier (variationType 1) of the
    # spawn point's parent node; 0/0 when it belongs to no variation.
    variation_group: int = 0
    variation_difficulty: int = 0


def deduplicate_secret_lair_leader_spawn_rows(
    map_id: object, rows: Iterable[GatedSpawnRow],
) -> tuple[GatedSpawnRow, ...]:
    """Keep only one Guardian Leader at each authored location in a lair."""

    rows = tuple(rows)
    if map_key(map_id) not in ELEMENTAL_SECRET_LAIR_MAP_IDS:
        return rows
    leaders: list[tuple[float, float, float]] = []
    result = []
    radius = SECRET_LAIR_LEADER_DUPLICATE_RADIUS
    for row in rows:
        if not is_secret_lair_leader(map_id, row.template_id):
            result.append(row)
            continue
        if any(
            math.hypot(
                float(row.position[0]) - position[0],
                float(row.position[2]) - position[2],
            ) < radius
            for position in leaders
        ):
            continue
        leaders.append(tuple(float(value) for value in row.position))
        result.append(row)
    return tuple(result)


def select_variation_spawn_rows(
    rows: Iterable[GatedSpawnRow], difficulty: int,
) -> tuple[GatedSpawnRow, ...]:
    """Keep, of each MapVariation family, only the instance's tier.

    The Herald's lair authors its boss_start broodlings once per tier (4 on
    tier 0, 6 on 1-3, 8 on 4-10: 78 rows under one EventSet); opening the set
    spawned them all at once. A family without the exact tier takes its
    highest tier below it, else none (``selected_variation_tier``):
    c2304_boss pairs a tier-0 normal family with a tier 1-10 scaling one
    under BOSS_spawn, and falling back to the lowest tier added four
    scaling gorgons to the normal instance's four.
    """

    rows = tuple(rows)
    tiers: dict[int, set[int]] = {}
    for row in rows:
        if row.variation_group:
            tiers.setdefault(row.variation_group, set()).add(
                row.variation_difficulty
            )
    chosen = {
        group: selected_variation_tier(values, difficulty)
        for group, values in tiers.items()
    }
    return tuple(
        row for row in rows
        if not row.variation_group
        or chosen[row.variation_group] == row.variation_difficulty
    )


@dataclass(frozen=True)
class MapPropDefinition:
    prop_id: int
    row_id: int
    kind: str
    instance_id: str
    template_id: str
    instance_guid: bytes
    position: tuple[float, float, float]
    rotation: float
    event_set_row: int
    operation: str
    one_shot: bool
    individual_usage: bool
    loot_list_id: str
    chest_id: str
    signal_referenced: bool
    workbench: bool
    quest_switch_id: str = ""
    # ``MapVariation`` node this scene object belongs to, if any, plus the
    # variation family and the difficulty tier that node selects
    # (variationType 1).
    parent_node_index: int = 0
    variation_group: int = 0
    variation_difficulty: int = 0
    variation_level: int = 0
    # StateObject KeyId/KeyAmount: what one use spends (amphora keys).
    key_id: str = ""
    key_amount: int = 0
    status_effects: str = ""

    @property
    def always_present(self) -> bool:
        return self.event_set_row < 0

    @property
    def spends_keys(self) -> bool:
        """Whether one use costs ``key_amount`` x ``key_id``.

        Charged for catalog-backed loot chests, New Moon recall altars,
        New Moon cauldrons, Full Moon Vargulf call altars, and Kranparus
        save-spot fires. Other keyed StateObjects -- lockpick chests, Balor's
        chests, shrines, and quest altars -- keep their existing behavior.
        """

        return bool(
            self.key_id and self.key_amount > 0
            and (
                has_prop_loot(self.loot_list_id or self.chest_id)
                or self.instance_id.casefold() in NEW_MOON_RECALL_ALTAR_IDS
                or self.instance_id.casefold() in FULL_MOON_VARGULF_ALTAR_IDS
                or self.template_id.casefold() in NEW_MOON_CAULDRON_TEMPLATE_IDS
                or self.instance_id.casefold() == "e_chr_save_spot"
            )
        )

    @property
    def network_prop(self) -> bool:
        """Whether the server publishes this object as a prop at all.

        Scene objects that nothing listens to stay client-side; a dungeon
        holds hundreds of them and retail's own PropInfo carried only the
        interactive ones.
        """

        if (
            self.workbench or self.signal_referenced or self.quest_switch_id
            or self.status_effects.strip()
        ):
            return True
        if self.instance_id.casefold() == "e_chr_save_spot":
            # The authored Kranparus save spots have no InteractOperation,
            # but are one-shot campfires that consume their key/wood item.
            return True
        if _dungeon_resource_category(self):
            return True
        if self.instance_id.casefold() in NEW_MOON_RECALL_ALTAR_IDS:
            return True
        if self.kind == "spawn" and (
            self.template_id.casefold() in NEW_MOON_CAULDRON_TEMPLATE_IDS
        ):
            return True
        if self.always_present:
            # Retail published a scene amphora (PropInfo on approach) and
            # answered its click with loot; chests whose list the server can
            # fill are interactive the same way.
            return has_prop_loot(self.loot_list_id or self.chest_id)
        return bool(self.operation or self.loot_list_id or self.chest_id)

    def new_prop(self, state: int) -> NewProp:
        return NewProp(
            prop_id=self.prop_id,
            template_id=self.template_id,
            instance_guid=self.instance_guid,
            position=self.position,
            rotation=self.rotation,
            state=state,
            operation=WIRE_PROP_OPERATION,
        )


def is_ingredient_prop(
    definition=None,
    *,
    template_id: str = "",
    operation: str = "",
) -> bool:
    """True for ore veins and herb props that can be collected for crafting."""

    template_id = str(getattr(definition, "template_id", "") or template_id or "").casefold()
    operation = str(getattr(definition, "operation", "") or operation or "").casefold()
    return (
        template_id.startswith("ore_")
        or template_id.startswith("herb_")
        or operation in {"ingredient_ore_channeling", "ingredient_herb_channeling"}
    )


def _dungeon_resource_category(definition) -> str:
    """Return the gatherable resource category for an authored map prop."""

    template = str(definition.template_id or "").casefold()
    instance = str(definition.instance_id or "").casefold()
    if (
        definition.kind == "scene"
        and instance == "ingredient_tree_01"
        and template == "ingredient_tree_01"
    ):
        return "herb"
    if (
        definition.kind == "scene"
        and instance == "ingredient_geode_01"
        and template == "ingredient_geode_01"
    ):
        return "ore"
    if definition.kind != "spawn":
        return ""
    if template.startswith("herb_"):
        return "herb"
    if template.startswith("ore_") or template == "ingredient_geode_01":
        return "ore"
    return ""


def selected_map_difficulty(player) -> int:
    """The access-group tier chosen for this player's map instance."""

    difficulty = int(getattr(player, "gameplay_map_difficulty", 0) or 0)
    if difficulty <= 0:
        runtime = getattr(player, "gameplay_map_event_runtime", None)
        difficulty = int(getattr(runtime, "scaling_difficulty", 0) or 0)
    return max(0, difficulty)


def map_variation_difficulty(map_id: str, difficulty: int) -> int:
    """Translate map access difficulty to the authored MapVariation tier."""

    selected = max(0, int(difficulty))
    # Sacred Lair's normal and painful scenes are authored as MapVariation
    # tiers 1 and 2, while MapConfig exposes them as difficulties 0 and 1.
    if map_key(map_id) == "e_a0305_dun_sar_01":
        return selected + 1
    return selected


def selected_map_level(player) -> int:
    """Effective level used by level-based MapVariation nodes."""

    level = int(getattr(player, "gameplay_monster_level", 0) or 0)
    if level <= 0:
        character = getattr(player, "gameplay_character", None)
        level = int(getattr(character, "level", 0) or 0)
    if level <= 0:
        runtime = getattr(player, "gameplay_map_event_runtime", None)
        level = int(getattr(runtime, "monster_level", 0) or 0)
    return max(0, level)


def prop_visible_to_player(
    definition: MapPropDefinition, player,
) -> bool:
    """Whether a ``MapVariation`` prop belongs to the player's difficulty.

    The client merges PropInfo records into one scene.  Overlapping variants
    authored for different difficulty tiers therefore all appear unless the
    server publishes only the variation selected by the map-access group.
    """

    if not int(definition.variation_group or 0):
        return True
    required_level = int(definition.variation_level or 0)
    if required_level > 0:
        level = selected_map_level(player)
        runtime = getattr(player, "gameplay_map_event_runtime", None)
        siblings = {
            int(prop.variation_level)
            for prop in getattr(getattr(runtime, "content", None), "props", ())
            if int(prop.variation_group or 0) == int(definition.variation_group or 0)
            and int(prop.variation_level or 0) > 0
        }
        if level > 0:
            eligible = [value for value in siblings if value <= level]
            selected = max(eligible) if eligible else min(siblings or {required_level})
        else:
            selected = min(siblings or {required_level})
        return required_level == selected

    required = int(definition.variation_difficulty or 0)
    difficulty = selected_map_difficulty(player)
    if difficulty > 0:
        return required == difficulty
    # Sessions without map-access metadata (tests or direct map entry) still
    # see one deterministic variant instead of every overlapping copy.
    runtime = getattr(player, "gameplay_map_event_runtime", None)
    siblings = {
        int(prop.variation_difficulty or 0)
        for prop in getattr(getattr(runtime, "content", None), "props", ())
        if int(prop.variation_group or 0) == int(definition.variation_group or 0)
    }
    return required == min(siblings) if siblings else True


def _map_variations(path: Path) -> dict[int, tuple[int, int]]:
    """``MapVariation`` node index -> (family node, difficulty tier)."""

    try:
        root = ET.fromstring(resident_content.read_bytes(path.with_suffix(".mvr")))
    except (OSError, ET.ParseError):
        return {}
    variations: dict[int, tuple[int, int]] = {}
    for node in root.iter("LevelNode"):
        if str(node.get("variationType", "")).strip() != "1":
            continue
        try:
            index = int(node.get("nodeIndex", ""))
            group = int(node.get("parentNodeIndex", ""))
            value = int(node.get("variationValue", ""))
        except (TypeError, ValueError):
            continue
        variations[index] = (group, value)
    return variations


@lru_cache(maxsize=256)
def map_difficulty_variations(path: Path) -> Mapping[int, tuple[int, int]]:
    """Every level node -> (family, tier) of its nearest difficulty variation.

    Unlike ``_map_variations`` this also covers nodes nested below a
    ``variationType="1"`` node (c2303_dun's miniboss adds hang three levels
    under their tier node). Structural nodes carry no ``nodeIndex``; their
    index is the ``parentNodeIndex`` their own children name.
    """

    try:
        root = ET.fromstring(resident_content.read_bytes(Path(path).with_suffix(".mvr")))
    except (OSError, ET.ParseError):
        return MappingProxyType({})
    result: dict[int, tuple[int, int]] = {}

    def walk(node, inherited) -> None:
        if str(node.get("variationType", "")).strip() == "1":
            try:
                inherited = (
                    int(node.get("parentNodeIndex", "")),
                    int(node.get("variationValue", "")),
                )
            except (TypeError, ValueError):
                pass
        if inherited is not None:
            try:
                result[int(node.get("nodeIndex", ""))] = inherited
            except (TypeError, ValueError):
                pass
        for child in node.findall("LevelNode"):
            if inherited is not None:
                try:
                    result.setdefault(
                        int(child.get("parentNodeIndex", "")), inherited
                    )
                except (TypeError, ValueError):
                    pass
            walk(child, inherited)

    for node in root.findall("LevelNode"):
        walk(node, None)
    return MappingProxyType(result)


def selected_variation_tier(tiers: Iterable[int], difficulty: int) -> int | None:
    """The tier of one variation family an instance of ``difficulty`` shows.

    The exact tier, else the highest tier below it (c2303_dun's density
    family has 0,1,2,3,4,6,8: a tier-5 instance keeps tier 4). A family with
    no tier at or below the difficulty is absent: the mercyless-only
    ``difficulty_extra_spawn`` areas sit on tiers 6-9 on all 126 maps that
    carry them and must not appear on a normal instance.
    """

    difficulty = max(0, int(difficulty))
    return max((t for t in tiers if t <= difficulty), default=None)


def _map_level_variations(path: Path) -> dict[int, tuple[int, int]]:
    """Level-based MapVariation node index -> (family node, level)."""

    try:
        root = ET.fromstring(resident_content.read_bytes(path.with_suffix(".mvr")))
    except (OSError, ET.ParseError):
        return {}
    variations: dict[int, tuple[int, int]] = {}
    for node in root.iter("LevelNode"):
        if str(node.get("variationType", "")).strip() != "3":
            continue
        try:
            index = int(node.get("nodeIndex", ""))
            group = int(node.get("parentNodeIndex", ""))
            value = int(node.get("variationValue", ""))
        except (TypeError, ValueError):
            continue
        variations[index] = (group, value)
    return variations


@dataclass(frozen=True)
class TriggerVolumeDefinition:
    row_id: int
    trigger_id: str
    event_set_row: int
    per_player: bool
    category: str
    matrix: tuple[float, ...]
    triggered_event_id: str = ""

    def contains(self, position: tuple[float, float, float]) -> bool:
        """Test a world position against the unit-cube placeholder volume."""

        m = self.matrix
        relative = (
            float(position[0]) - m[12],
            float(position[1]) - m[13],
            float(position[2]) - m[14],
        )
        # Row-vector convention: rows 0..2 are the scaled basis vectors.
        basis = (
            (m[0], m[1], m[2]),
            (m[4], m[5], m[6]),
            (m[8], m[9], m[10]),
        )
        local = _solve_basis(basis, relative)
        if local is None:
            return False
        return all(abs(value) <= 0.5 + 1e-6 for value in local)

    def intersects_segment(
        self,
        start: tuple[float, float, float],
        end: tuple[float, float, float],
    ) -> bool:
        """Test whether a movement segment crosses this trigger box."""

        origin = _solve_basis(
            (
                (self.matrix[0], self.matrix[1], self.matrix[2]),
                (self.matrix[4], self.matrix[5], self.matrix[6]),
                (self.matrix[8], self.matrix[9], self.matrix[10]),
            ),
            tuple(float(start[i]) - self.matrix[12 + i] for i in range(3)),
        )
        destination = _solve_basis(
            (
                (self.matrix[0], self.matrix[1], self.matrix[2]),
                (self.matrix[4], self.matrix[5], self.matrix[6]),
                (self.matrix[8], self.matrix[9], self.matrix[10]),
            ),
            tuple(float(end[i]) - self.matrix[12 + i] for i in range(3)),
        )
        if origin is None or destination is None:
            return False

        lower, upper = 0.0, 1.0
        for start_axis, end_axis in zip(origin, destination, strict=True):
            delta = end_axis - start_axis
            if abs(delta) <= 1e-12:
                if abs(start_axis) > 0.5 + 1e-6:
                    return False
                continue
            first = (-0.5 - start_axis) / delta
            second = (0.5 - start_axis) / delta
            lower = max(lower, min(first, second))
            upper = min(upper, max(first, second))
            if lower > upper:
                return False
        return upper >= 0.0 and lower <= 1.0


def _solve_basis(basis, vector):
    """Express ``vector`` in the (possibly non-orthogonal) row basis."""

    (a, b, c), (d, e, f), (g, h, i) = basis
    # vector = x*row0 + y*row1 + z*row2  ->  solve the transposed system.
    det = a * (e * i - f * h) - d * (b * i - c * h) + g * (b * f - c * e)
    if abs(det) < 1e-9:
        return None
    x, y, z = vector
    # Cramer's rule on the transposed matrix.
    det_x = x * (e * i - f * h) - d * (y * i - z * h) + g * (y * f - z * e)
    det_y = a * (y * i - z * h) - x * (b * i - c * h) + g * (b * z - c * y)
    det_z = a * (e * z - f * y) - d * (b * z - c * y) + x * (b * f - c * e)
    return (det_x / det, det_y / det, det_z / det)


def _read_transform(value: bytes) -> tuple[tuple[float, ...], tuple[float, float, float], float]:
    import struct

    if not isinstance(value, (bytes, bytearray)) or len(value) != 64:
        raise ValueError("map transform must be 64 bytes")
    matrix = struct.unpack("<16f", bytes(value))
    position = (matrix[12], matrix[13], matrix[14])
    rotation = math.atan2(matrix[8], matrix[0])
    return matrix, position, rotation


def deduplicate_pw002_wave_three_warriors(map_id: str, rows):
    """Collapse the stacked PW002 gatekeeper rows into one authored actor.

    The Alliance Fortress map database contains eleven rows for the same
    leader template in EventSet 3438, all at one transform (eight leader rows
    and three sentinel rows whose NpcId also points at the leader). Those
    duplicated scene nodes materialize as a pile of identical dragon
    warriors. Keep one row at that location; preserve every other map spawn.
    """

    if map_key(map_id) != "pw002_alliance_fortress_01_dun":
        return tuple(rows)
    result = []
    seen = set()
    for row in rows:
        if isinstance(row, GatedSpawnRow):
            row_id = row.row_id
            event_set = row.event_set_row
            template = row.template_id
            position = row.position
        else:
            row_id, transform, template, event_set = row[:4]
            try:
                position = _read_transform(transform)[1]
            except (TypeError, ValueError):
                result.append(row)
                continue
        key = (
            int(event_set), str(template).casefold(),
            tuple(round(float(axis), 5) for axis in position),
        )
        if (
            int(event_set) == 3438
            and str(template).casefold() == "pw002_01_leader_warrior_heroic"
        ):
            if key in seen:
                continue
            seen.add(key)
        result.append(row)
    return tuple(result)


def deduplicate_parallel_world_gatekeeper_rows(map_id: str, rows):
    """Collapse exact stacked variation rows in Parallel World maps.

    Several Parallel World maps store the gatekeeper once per difficulty
    variation, with each row pointing at the same event set and transform.
    All variation rows become eligible together in the local event runtime,
    so retain one actor for each exact template/location while preserving
    rows at distinct locations and all non-Parallel-World content.
    """

    if not map_key(map_id).startswith("pw"):
        return tuple(rows)
    result = []
    seen = set()
    for row in rows:
        if isinstance(row, GatedSpawnRow):
            event_set = row.event_set_row
            template = row.template_id
            position = row.position
        else:
            row_id, transform, template, event_set = row[:4]
            try:
                position = _read_transform(transform)[1]
            except (TypeError, ValueError):
                result.append(row)
                continue
        key = (
            int(event_set), str(template).casefold(),
            tuple(round(float(axis), 5) for axis in position),
        )
        if key in seen:
            continue
        seen.add(key)
        result.append(row)
    return tuple(result)


@dataclass(frozen=True)
class MapEventContent:
    map_id: str
    event_sets: Mapping[int, EventSetDefinition]
    referenced_events: frozenset[str]
    spawn_rows: tuple[GatedSpawnRow, ...]
    props: tuple[MapPropDefinition, ...]
    trigger_volumes: tuple[TriggerVolumeDefinition, ...]
    # difficulty tier -> (uncommon, magic, rare, epic) percentages
    chest_tier_chances: Mapping[int, tuple[int, int, int, int]] = field(
        default_factory=dict
    )
    is_dungeon: bool = False

    def a_mighty_threat_candidate_templates(self, catalog) -> frozenset[str]:
        """Templates that can end the map's Sentinel/Goblin encounter.

        The map-local event names differ between the main scaling dungeons
        and Qaizah maps. Their shared fast-travelpoint event lists the actual
        Sentinel and regional treasure-monster templates in kill signals.
        """

        if not any(
            "sentinel_lootchest_" in (
                f"{prop.instance_id} {prop.template_id}"
            ).casefold()
            for prop in self.props
        ):
            return frozenset()
        templates = set()
        for event in catalog.events.values():
            if (
                not event.applies_to(self.map_id)
                or "scaling_map_fast_travelpoint_start" not in event.key
            ):
                continue
            for signal_id in event.start_signals:
                rule = catalog.rule(signal_id)
                if rule is not None and rule.event_type == "playerkilledmonster":
                    templates.update(
                        str(template).casefold() for template in rule.params
                        if str(template).strip()
                    )
        return frozenset(templates)

    def a_mighty_threat_spawn_event_set_rows(
            self, catalog=None) -> frozenset[int]:
        """EventSets containing a selected Sentinel/Goblin spawn candidate."""

        candidate_templates = (
            self.a_mighty_threat_candidate_templates(catalog)
            if catalog is not None else frozenset()
        )
        if not candidate_templates:
            # Fallback for callers without the signal catalog. Keep the legacy
            # convention narrow and still require a real candidate spawn row.
            map_clear_sets = {
                int(row)
                for row, definition in self.event_sets.items()
                if any(
                    str(event).casefold().endswith(
                        "_scaling_dungeons_map_leader_spawn"
                    )
                    for event in definition.events
                )
            }
            candidate_templates = (
                A_MIGHTY_THREAT_SENTINELS
                | A_MIGHTY_THREAT_TREASURE_MONSTERS
                | frozenset(
                    row.template_id.casefold() for row in self.spawn_rows
                    if "_sentinel_" in row.template_id.casefold()
                    or "_map_leader_" in row.template_id.casefold()
                )
            )
        else:
            map_clear_sets = set(self.event_sets)
        # Each candidate row was tested against every spawn row, so a map with
        # ~1.7k event sets and ~2k spawn rows evaluated 3.5 million generator
        # steps per cold load: 0.35 s of the 1.5 s map-entry stall on
        # h0006_valley_dun. Bucket the spawn rows by their set once and use
        # set membership instead -- same answer in len(spawn_rows) work.
        templates_by_set: dict[int, set[str]] = {}
        for spawn in self.spawn_rows:
            templates_by_set.setdefault(int(spawn.event_set_row), set()).add(
                spawn.template_id.casefold()
            )
        return frozenset(
            row for row, templates in templates_by_set.items()
            if row in map_clear_sets
            and not templates.isdisjoint(candidate_templates)
        )

    def a_mighty_threat_spawn_event_keys(self, catalog) -> frozenset[str]:
        """Client event flags that would locally instantiate candidate rows."""

        rows = self.a_mighty_threat_spawn_event_set_rows(catalog)
        return frozenset(
            str(event).casefold()
            for row in rows
            for event in self.event_sets[row].events
        )

    def server_driven_event_sets(self, catalog) -> frozenset[int]:
        """EventSet rows whose flags a server-evaluated map-local event flips.

        The load-time population must leave these alone: the map-event runtime
        spawns their rows when the event starts, so materializing them at map
        load as well produced two bosses in the Balor arena.
        """

        rows = set()
        for row, definition in self.event_sets.items():
            for key in definition.events:
                event = catalog.event(key)
                if event is None or not event.applies_to(self.map_id):
                    continue
                if any(
                    rule is not None and rule.server_evaluated
                    for rule in (catalog.rule(s) for s in event.start_signals)
                ):
                    rows.add(row)
                    break
        return frozenset(rows)

    def event_sets_for(self, event_key: str) -> tuple[EventSetDefinition, ...]:
        return tuple(
            definition for definition in self.event_sets.values()
            if event_key in definition.events
        )

    def enabled_event_set_rows(self, active: frozenset[str]) -> frozenset[int]:
        return frozenset(
            row for row, definition in self.event_sets.items()
            if definition.satisfied(active)
        )

    def spawn_rows_for_sets(self, rows: Iterable[int]) -> tuple[GatedSpawnRow, ...]:
        wanted = {int(value) for value in rows}
        return tuple(row for row in self.spawn_rows if row.event_set_row in wanted)

    def props_for_sets(self, rows: Iterable[int]) -> tuple[MapPropDefinition, ...]:
        wanted = {int(value) for value in rows}
        return tuple(
            prop for prop in self.props
            if prop.network_prop
            and (
                prop.event_set_row in wanted
                # A lair's nine summoning statues all reference the one set
                # that only the last boss's flag satisfies, so the set gate
                # would hide every other run's statue. ``select_props`` keeps
                # the single statue the route selected.
                or _is_secret_lair_summon(prop)
            )
        )

    def secret_lair_summon_event_set_rows(self) -> frozenset[int]:
        """EventSet rows that carry a lair's boss statue and arena dressing."""

        return frozenset(
            prop.event_set_row for prop in self.props
            if _is_secret_lair_summon(prop) and prop.event_set_row >= 0
        )

    def baseline_props(self) -> tuple[MapPropDefinition, ...]:
        return tuple(
            prop for prop in self.props
            if prop.always_present and prop.network_prop
        )

    def prop(self, prop_id: int) -> MapPropDefinition | None:
        for prop in self.props:
            if prop.prop_id == int(prop_id):
                return prop
        return None


def _load_map_event_content(
    database_path: str, map_id: str, signal_props_key: tuple[str, ...],
) -> MapEventContent:
    signal_props = frozenset(signal_props_key)
    quest_switches = _quest_switch_props()
    path = map_database_path(Path(database_path), map_id)
    variation_path = _active_client_map_database_path(map_id) or path
    level_variations = (
        _map_level_variations(path)
        if map_key(map_id) == "pw017_dragonslair_01_dun" else {}
    )
    with connect_with_legacy_maps(
        f"file:{path.as_posix()}?mode=ro", uri=True
    ) as database:
        client_state_object_guids = active_client_instance_guid_overrides(
            database_path,
            map_id,
            "_Instance_StateObject",
            (
                "_ID", "Id", "Transform", "InteractOperation",
                "OperationId", "State",
            ),
        )
        event_sets: dict[int, EventSetDefinition] = {}
        for row_id, flags in database.execute(
            "SELECT Id, EventFlags FROM _Instance_EventSets"
        ):
            flags = effective_event_set_declarations(map_id, int(row_id), flags)
            required = set()
            forbidden = set()
            for declaration in str(flags or "").split(";"):
                name, separator, value = declaration.partition("=")
                if not separator or not name.strip():
                    continue
                target = (
                    required
                    if value.strip().casefold() == "true"
                    else forbidden
                )
                target.add(name.strip().casefold())
            try:
                key = int(row_id)
            except (TypeError, ValueError):
                continue
            event_sets[key] = EventSetDefinition(
                key, frozenset(required), frozenset(forbidden)
            )
        referenced = frozenset(
            event
            for definition in event_sets.values()
            for event in definition.events
        )

        spawn_rows = []
        spawn_variations = map_difficulty_variations(variation_path)
        for (
            row_id, transform, template_id, event_set_row, parent_node_index,
        ) in database.execute(
            """
            SELECT rowid, Transform, NpcId, COALESCE(EventSetRow, -1),
                   COALESCE(ParentNodeIndex, 0)
            FROM _Instance_SpawnPoint
            WHERE TRIM(COALESCE(NpcId, ''))<>''
              AND COALESCE(AlliedToPlayer, 0)=0
              AND COALESCE(EventSetRow, -1)>=0
            ORDER BY rowid
            """
        ):
            try:
                _matrix, position, rotation = _read_transform(transform)
            except ValueError:
                continue
            variation_group, variation_difficulty = spawn_variations.get(
                int(parent_node_index or 0), (0, 0)
            )
            spawn_rows.append(GatedSpawnRow(
                int(row_id), int(event_set_row), str(template_id).strip(),
                position, rotation,
                variation_group=variation_group,
                variation_difficulty=variation_difficulty,
            ))
        if map_key(map_id) == "e_fullmoon_varholm_dun":
            # The authored Vargulf anchor has an empty NpcId and is gated by
            # the general Full Moon event flag. Keep it out of map-entry
            # population, but associate it with the fight EventSet so the
            # altar-driven spawn remains tracked through the encounter.
            vargulf_fight_set = next((
                row for row, definition in event_sets.items()
                if FULL_MOON_VARGULF_FIGHT_EVENT_KEY in definition.required
            ), None)
            if vargulf_fight_set is not None:
                for row_id, transform, parent_node_index in database.execute(
                    """
                    SELECT rowid, Transform, COALESCE(ParentNodeIndex, 0)
                    FROM _Instance_SpawnPoint
                    WHERE lower(COALESCE(_ID, ''))=?
                      AND TRIM(COALESCE(NpcId, ''))=''
                      AND COALESCE(AlliedToPlayer, 0)=0
                      AND COALESCE(EventSetRow, -1)>=0
                    ORDER BY rowid
                    """,
                    (FULL_MOON_VARGULF_SPAWNPOINT_ID,),
                ):
                    try:
                        _matrix, position, rotation = _read_transform(transform)
                    except ValueError:
                        continue
                    variation_group, variation_difficulty = spawn_variations.get(
                        int(parent_node_index or 0), (0, 0)
                    )
                    spawn_rows.append(GatedSpawnRow(
                        int(row_id), int(vargulf_fight_set),
                        FULL_MOON_VARGULF_TEMPLATE_ID,
                        position, rotation,
                        variation_group=variation_group,
                        variation_difficulty=variation_difficulty,
                    ))
        if map_key(map_id) == "h0004_temple_dun":
            # The Hunt for a Legend sandhill phase stores its Sandsnake
            # leaders as blank-NpcId SpawnPoints. The linked StateObject
            # template names the monster and anchors, but the quest's
            # interaction event intentionally has no drop or Spawn entry;
            # killing these gated actors produces the tablet fragment.
            sandhill_event_sets = tuple(
                row for row, definition in event_sets.items()
                if "h0004_hunt_for_a_legend_05_activate_sandhills"
                in definition.events
            )
            if sandhill_event_sets:
                placeholders = ",".join("?" for _ in sandhill_event_sets)
                for row_id, transform, event_set_row in database.execute(
                    f"""
                    SELECT rowid, Transform, COALESCE(EventSetRow, -1)
                    FROM _Instance_SpawnPoint
                    WHERE lower(COALESCE(_ID, ''))=?
                      AND lower(COALESCE(Rank, ''))='rank_leader'
                      AND TRIM(COALESCE(NpcId, ''))=''
                      AND COALESCE(EventSetRow, -1) IN ({placeholders})
                    ORDER BY rowid
                    """,
                    (
                        "h0004_leader_sandsnake_melee_01_spawnpoint",
                        *sandhill_event_sets,
                    ),
                ):
                    try:
                        _matrix, position, rotation = _read_transform(transform)
                    except ValueError:
                        continue
                    spawn_rows.append(GatedSpawnRow(
                        int(row_id), int(event_set_row),
                        "h0004_leader_sandsnake_melee_01",
                        position, rotation,
                    ))
        spawn_rows = list(deduplicate_pw002_wave_three_warriors(
            map_id, spawn_rows,
        ))

        templates: dict[str, tuple[str, bool, str, str]] = {}
        template_keys: dict[str, tuple[str, int]] = {}
        quest_controlled_templates: set[str] = set()
        chest_tier_chances: dict[int, tuple[int, int, int, int]] = {}
        is_dungeon = False
        try:
            static_path = Path(database_path)
            with connect_with_legacy_maps(
                f"file:{static_path.as_posix()}?mode=ro", uri=True
            ) as static_database:
                try:
                    is_dungeon = (
                        load_map_encounter_policy(
                            database_path, map_id,
                        ).area_type.casefold() == "closedpve"
                    )
                except (OSError, sqlite3.Error, ValueError):
                    is_dungeon = False
                try:
                    for row in static_database.execute(
                        "SELECT Id, COALESCE(Uncommon, 0), COALESCE(Magic, 0), "
                        "COALESCE(Rare, 0), COALESCE(Epic, 0) "
                        "FROM _Template_MapDifficulty"
                    ):
                        chest_tier_chances[int(row[0])] = tuple(
                            int(value or 0) for value in row[1:5]
                        )
                except (sqlite3.Error, ValueError):
                    chest_tier_chances = {}
                for row in static_database.execute(
                    "SELECT Id, COALESCE(InteractOperation, ''), "
                    "COALESCE(OperationId, ''), COALESCE(OneShot, 0), "
                    "COALESCE(LootListId, ''), "
                    + ("COALESCE(ChestId, ''), " if 'ChestId' in columns(static_database, '_Template_StateObject') else "'', ")
                    + 
                    "COALESCE(IndividualUsage, 0), COALESCE(KeyId, ''), "
                    "COALESCE(KeyAmount, 0) "
                    "FROM _Template_StateObject"
                ):
                    templates[str(row[0])] = (
                        str(row[1]).strip() or str(row[2]).strip(),
                        bool(int(row[3] or 0)),
                        str(row[4]).strip(),
                        str(row[5]).strip(),
                        bool(int(row[6] or 0)),
                    )
                    template_keys[str(row[0])] = (
                        str(row[7]).strip(), max(0, int(row[8] or 0)),
                    )
                quest_controlled_templates = {
                    str(row[0]).casefold()
                    for row in static_database.execute(
                        "SELECT Id FROM _Template_StateObject "
                        "WHERE COALESCE(QuestControlled, 0)<>0"
                    )
                }
        except sqlite3.Error:
            templates = {}
            template_keys = {}
            quest_controlled_templates = set()
            is_dungeon = False

        props = []
        prop_actor_base = local_prop_actor_base(database_path, map_id)
        base_slot = prop_index(prop_actor_base)
        scene_row_limit = int(
            database.execute(
                "SELECT COALESCE(MAX(rowid), 0) FROM _Instance_StateObject"
            ).fetchone()[0]
        )
        try:
            spawn_point_rows = database.execute(
                """
                SELECT rowid, _ID, StateObjectId, Transform,
                       COALESCE(EventSetRow, -1)
                FROM _Instance_StateObjectSpawnPoint
                WHERE TRIM(COALESCE(StateObjectId, ''))<>''
                ORDER BY rowid
                """
            ).fetchall()
        except sqlite3.OperationalError:
            spawn_point_rows = []

        spawn_spots: dict[str, int] = {}
        for row in spawn_point_rows:
            transform_key = str(row[3] or "")
            if transform_key not in spawn_spots:
                spawn_spots[transform_key] = len(spawn_spots)

        state_object_columns = columns(database, "_Instance_StateObject")
        status_effects_column = (
            "COALESCE(StatusEffects, '')"
            if "StatusEffects" in state_object_columns else "''"
        )
        scene_rows = database.execute(
            f"""
            SELECT rowid, Guid, _ID, Id, Transform, COALESCE(EventSetRow, -1),
                   COALESCE(InteractOperation, ''), COALESCE(OperationId, ''),
                   COALESCE(OneShot, 0), COALESCE(LootListId, ''),
                   {"COALESCE(ChestId, '')" if 'ChestId' in columns(database, '_Instance_StateObject') else "''"}, COALESCE(State, 'active'),
                   COALESCE(ParentNodeIndex, 0), COALESCE(KeyId, ''),
                   COALESCE(KeyAmount, 0), {status_effects_column}
            FROM _Instance_StateObject
            ORDER BY rowid
            """
        ).fetchall()

        collapse_scene_spots = (
            base_slot + scene_row_limit + len(spawn_spots) >= PROP_INDEX_LIMIT
        )
        scene_spots: dict[str, int] = {}
        if collapse_scene_spots:
            for row in scene_rows:
                transform_key = str(row[4] or "")
                if transform_key not in scene_spots:
                    scene_spots[transform_key] = len(scene_spots)
            effective_scene_limit = len(scene_spots)
        else:
            effective_scene_limit = scene_row_limit

        for row in scene_rows:
            (
                row_id, guid, instance_id, template_id, transform,
                event_set_row, interact_operation, operation_id, one_shot,
                loot_list_id, chest_id, state, parent_node_index,
                key_id, key_amount, status_effects,
            ) = row
            try:
                _matrix, position, rotation = _read_transform(transform)
            except ValueError:
                continue
            instance_id = str(instance_id or template_id or "")
            template_id = str(template_id or instance_id or "")
            authored_operation = (
                str(interact_operation).strip() or str(operation_id).strip()
            )
            workbench = bool(
                str(state).casefold() == "active"
                and (
                    authored_operation.startswith("OpenCraftingWindow")
                    or authored_operation.startswith("OpenFilterCraftingWindow:")
                )
            )
            signal_referenced = instance_id.casefold() in signal_props
            level_variation = level_variations.get(int(parent_node_index or 0))
            # QuestControlled scene entities are absent on the client until
            # their quest task is active. PropInfo with the authored GUID is
            # silently discarded when that scene entity is missing; an empty
            # GUID makes the client instantiate the template at this transform.
            quest_seal = (
                map_key(map_id) == "pw017_dragonslair_01_dun"
                and instance_id.casefold() in {"pw017_seal_01", "pw017_seal_02"}
            )
            khalys_desk = (
                KHALYS_DESK_MAP_ANCHORS.get(map_key(map_id), "").casefold()
                == instance_id.casefold()
            )
            quest_switch_id = (
                KHALYS_DESK_DIALOG_ID if khalys_desk else ""
            ) or quest_switches.get(instance_id.casefold()) or quest_switches.get(
                template_id.casefold(), ""
            )
            quest_controlled = (
                bool(quest_switch_id)
                and template_id.casefold() in quest_controlled_templates
            )
            easter_event_egg = str(loot_list_id).casefold().startswith(
                "chest_e_easter_egg_"
            )
            materia_buff = (
                instance_id.casefold() == "pw_monster_event_materibuff_01"
            )
            secret_lair_chest = (
                map_key(map_id) in ELEMENTAL_SECRET_LAIR_MAP_IDS
                and (
                    instance_id.casefold().startswith(
                        "ed_special_choose_a_chest_"
                    )
                    or str(key_id).casefold() == _LOCKPICK_CHEST_KEY_ID
                )
            )
            if collapse_scene_spots:
                idx = scene_spots.get(str(transform or ""), int(row_id) - 1)
            else:
                idx = int(row_id) - 1
            prop_slot = base_slot + idx
            if prop_slot >= PROP_INDEX_LIMIT:
                available = max(1, PROP_INDEX_LIMIT - base_slot)
                prop_slot = base_slot + (idx % available)
            assigned_prop_id = (int(prop_actor_base) & ~0xFFFF) + prop_slot
            props.append(MapPropDefinition(
                prop_id=assigned_prop_id,
                row_id=int(row_id),
                kind="scene",
                instance_id=instance_id,
                template_id=template_id,
                instance_guid=(
                    # These props may have authored rows without a registered
                    # scene entity on the client. A non-zero GUID makes
                    # PropInfo lookup fail silently; zero asks the client to
                    # instantiate the template at this map position. Secret
                    # Lair chests are server-selected from overlapping
                    # EventSet variants, so instantiate the selected one too.
                    ZERO_GUID
                    if (
                        quest_seal or quest_controlled or easter_event_egg
                        or materia_buff or secret_lair_chest
                    )
                    else client_state_object_guids.get(
                        int(row_id), bytes(guid) if guid else ZERO_GUID
                    )
                ),
                position=position,
                rotation=rotation,
                event_set_row=int(event_set_row),
                operation=authored_operation,
                one_shot=bool(int(one_shot or 0)),
                individual_usage=templates.get(template_id, ("", False, "", "", False))[4],
                loot_list_id=str(loot_list_id).strip(),
                chest_id=str(chest_id).strip(),
                signal_referenced=signal_referenced,
                workbench=workbench,
                quest_switch_id=quest_switch_id,
                parent_node_index=int(parent_node_index or 0),
                variation_group=(level_variation[0] if level_variation else 0),
                variation_level=(level_variation[1] if level_variation else 0),
                key_id=str(key_id).strip(),
                key_amount=max(0, int(key_amount or 0)),
                status_effects=str(status_effects or "").strip(),
            ))
        for row_id, instance_id, template_id, transform, event_set_row in spawn_point_rows:
            try:
                _matrix, position, rotation = _read_transform(transform)
            except ValueError:
                continue
            template_id = str(template_id).strip()
            instance_id = str(instance_id or template_id)
            operation, one_shot, loot_list_id, chest_id, individual_usage = templates.get(
                template_id, ("", False, "", "", False)
            )
            signal_referenced = (
                instance_id.casefold() in signal_props
                or template_id.casefold() in signal_props
            )
            spot_id = spawn_spots.get(str(transform or ""), int(row_id) - 1)
            props.append(MapPropDefinition(
                prop_id=spawn_prop_id(
                    effective_scene_limit,
                    row_id,
                    prop_actor_base=prop_actor_base,
                    spot_index=spot_id,
                ),
                row_id=int(row_id),
                kind="spawn",
                instance_id=instance_id,
                template_id=template_id,
                instance_guid=ZERO_GUID,
                position=position,
                rotation=rotation,
                event_set_row=int(event_set_row),
                operation=operation,
                one_shot=one_shot,
                individual_usage=individual_usage,
                loot_list_id=loot_list_id,
                chest_id=chest_id,
                signal_referenced=signal_referenced,
                workbench=False,
                # Spawn-point _ID is a placement label, while the quest
                # Switch names the StateObjectId template (StateObjectId).
                # Match either so quest-controlled spawn props are published
                # and revealed when their task is active.
                quest_switch_id=(
                    quest_switches.get(instance_id.casefold())
                    or quest_switches.get(template_id.casefold(), "")
                ),
                key_id=template_keys.get(template_id, ("", 0))[0],
                key_amount=template_keys.get(template_id, ("", 0))[1],
            ))

        volumes = []
        for row in database.execute(
            """
            SELECT rowid, _ID, Id, Transform, COALESCE(EventSetRow, -1),
                   COALESCE(PerPlayer, 0), COALESCE(TriggeredEventCategory, ''),
                   COALESCE(TriggeredEventId, '')
            FROM _Instance_TriggerVolume
            ORDER BY rowid
            """
        ):
            (
                row_id, instance_id, template_id, transform, event_set_row,
                per_player, category, triggered_event_id,
            ) = row
            try:
                matrix, _position, _rotation = _read_transform(transform)
            except ValueError:
                continue
            volumes.append(TriggerVolumeDefinition(
                row_id=int(row_id),
                trigger_id=str(instance_id or template_id or ""),
                event_set_row=int(event_set_row),
                per_player=bool(int(per_player or 0)),
                category=str(category),
                matrix=matrix,
                triggered_event_id=str(triggered_event_id or ""),
            ))
    # Authored reward chests in the parallel-world boss arenas are
    # MapVariation nodes for the difficulty tiers.  They share one transform
    # per arena, so publishing every variant makes all difficulties' chests
    # stack.  Tag each with its variation tier; the PropInfo senders keep only
    # the viewer's tier.
    chest_props = [
        prop for prop in props
        if prop.instance_id.casefold() in PARALLEL_WORLD_REWARD_CHEST_INSTANCE_IDS
    ]
    if chest_props:
        variations = map_difficulty_variations(variation_path)
        # ClientPropManager::HandlePropInfoCommand only creates a prop
        # entity when the entry carries a zero GUID; a non-zero GUID goes
        # through LookupPropEntity and the whole entry is dropped when the
        # scene has no entity with that GUID. The authored chest entities
        # are absent for characters who do not have the reward task. Publish
        # fresh prop ids with zero GUIDs so eligible characters can receive
        # the authored quest templates and their localized names.
        base_slot = prop_index(prop_actor_base)
        max_used = max((prop_index(prop.prop_id) for prop in props), default=base_slot)
        next_index = max_used + 1
        if next_index + len(chest_props) > PROP_INDEX_LIMIT:
            available = max(1, PROP_INDEX_LIMIT - base_slot - len(chest_props))
            next_index = base_slot + ((next_index - base_slot) % available)
        replacements = {}
        for offset, prop in enumerate(chest_props):
            replacements[prop.prop_id] = replace(
                prop,
                prop_id=(int(prop_actor_base) & ~0xFFFF) + next_index + offset,
                # Keep the authored templates: their localization keys and
                # quest-controlled interaction match this reward objective.
                template_id=prop.instance_id,
                instance_guid=ZERO_GUID,
                variation_group=variations.get(
                    prop.parent_node_index, (0, 0),
                )[0],
                variation_difficulty=variations.get(
                    prop.parent_node_index, (0, 0),
                )[1],
            )
        props = [
            replacements.get(prop.prop_id, prop) for prop in props
        ]

    # DTU chests and Circus summon altars are event-created map objects. Their
    # authored GUIDs are absent from the client scene, so a normal PropInfo
    # entry is discarded during GUID lookup. Clear those GUIDs so the client
    # instantiates the selected object at its authored transform. The chest
    # definitions also carry their .mvr tier so only the scene variation the
    # selected difficulty actually loaded is published.
    normalized_map_id = map_key(map_id)
    if normalized_map_id == "e_bos_arena_01" or is_dtu_boss_arena_map(
        normalized_map_id
    ):
        variations = map_difficulty_variations(variation_path)
        normalized_props = []
        for prop in props:
            is_circus_summon = (
                normalized_map_id == "e_bos_arena_01"
                and prop.instance_id.casefold().startswith("e_bos_arena_")
            )
            if _is_dtu_difficulty_chest(map_id, prop):
                variation = variations.get(int(prop.parent_node_index))
                prop = replace(
                    prop,
                    instance_guid=ZERO_GUID,
                    **({
                        "variation_group": variation[0],
                        "variation_difficulty": variation[1],
                    } if variation is not None else {}),
                )
            elif is_circus_summon:
                prop = replace(prop, instance_guid=ZERO_GUID)
            normalized_props.append(prop)
        props = normalized_props

    if not is_dungeon and any(
        prop.always_present and _dungeon_resource_category(prop)
        for prop in props
    ):
        # R225's legacy MapConfig has no AreaType, and its route fallback
        # misses scaling dungeons whose names lack ``_dun`` and have no
        # CloseSignal (for example a0402_culttower01). In this client export,
        # baseline gatherable spawn points occur on ClosedPVE maps; use them
        # as the compatibility signal when AreaType is unavailable.
        is_dungeon = True

    return MapEventContent(
        map_id=str(map_id),
        event_sets=MappingProxyType(event_sets),
        referenced_events=referenced,
        spawn_rows=tuple(spawn_rows),
        props=tuple(props),
        trigger_volumes=tuple(volumes),
        chest_tier_chances=MappingProxyType(chest_tier_chances),
        is_dungeon=is_dungeon,
    )


_map_content_cache = lru_cache(maxsize=64)(_load_map_event_content)


@lru_cache(maxsize=1)
def _quest_switch_props() -> Mapping[str, str]:
    """prop instance id -> quest switch id, from data/quests.xml when present."""

    try:
        from dso_server.gameplay.quest_content import load_quest_catalog
        from dso_server.paths import DEFAULT_QUESTS_PATH
        return load_quest_catalog(DEFAULT_QUESTS_PATH).switch_props
    except Exception:
        return MappingProxyType({})


def load_map_event_content(
    static_database_path: str | Path, map_id: str,
) -> MapEventContent:
    catalog = load_map_signal_catalog(static_database_path)
    signal_props = tuple(sorted({
        param
        for rule in catalog.rules_by_signal_id.values()
        if rule.event_type == "playerinteractedprop"
        for param in rule.params
    }))
    return _map_content_cache(
        str(resident_content.resolved(static_database_path)), str(map_id), signal_props
    )


@dataclass
class PropRuntimeState:
    definition: MapPropDefinition
    state: int = PROP_STATE_ACTIVE

    def new_prop(self) -> NewProp:
        return self.definition.new_prop(self.state)


@dataclass(frozen=True)
class EventTransition:
    event: MapLocalEventDefinition
    active: bool
    enabled_sets: tuple[int, ...]
    disabled_sets: tuple[int, ...]
    announce: bool


@dataclass
class MapEventRuntime:
    """Mutable scripted-event state of one map instance.

    Every session on the instance shares one runtime, like the combat state.
    The lock protects only small deterministic mutation; callers build
    packets and send them after releasing it.
    """

    content: MapEventContent
    catalog: MapSignalCatalog
    instance_key: tuple
    initial_flags: frozenset[str]
    grimmagstone_gatekeeper_defeated: bool = False
    parallel_world_gatekeepers_defeated: set[str] = field(default_factory=set)
    monster_level: int | None = None
    scaling_difficulty: int = 0
    boss_player_count: int = 1
    lock: threading.Lock = field(default_factory=threading.Lock)
    # Serialize event transitions through publication without holding the
    # short-lived state lock during packet construction or network delivery.
    transition_lock: threading.RLock = field(default_factory=threading.RLock)
    running: dict[str, float] = field(default_factory=dict)
    pending: dict[str, object] = field(default_factory=dict)
    pending_start_deadlines: dict[str, float] = field(default_factory=dict)
    # A Mighty Threat's sentinel points are authored as a stack of possible
    # locations. Keep the one selected actor for this map run so a replay of
    # the event publication cannot choose a second point (or reroll goblin).
    scaling_dungeon_sentinel_spawn: tuple[int, str] | None = None
    a_mighty_threat_position: tuple[float, float, float] | None = None
    a_mighty_threat_chest_revealed: bool = False
    pending_start_tokens: dict[str, object] = field(default_factory=dict)
    wave_countdown_digits: dict[str, int] = field(default_factory=dict)
    instance_id: str = field(default_factory=lambda: uuid.uuid4().hex)
    # Keep players inside a completed run, but stop new group members from
    # joining it. Their next entry should create a fresh map instance.
    run_completed: bool = False
    # The Anniversary arena map template is shared by the normal arena and
    # every regional arena. Keep the requested variant on the map instance so
    # its entry signals, final chest, and random Sentinel all agree.
    anniversary_arena_region: str = ""
    anniversary_arena_selected_sentinel: tuple[int, str] | None = None
    # Elemental lairs place their kill-all chest in one of the rooms the
    # character already cleared. Record kill positions and the choice so a
    # repeated kill callback cannot publish a second chest.
    secret_lair_clear_positions: list[tuple[float, float, float]] = field(
        default_factory=list
    )
    secret_lair_clear_chest_position: tuple[float, float, float] | None = None
    map_access_kill_count: int = 0
    map_access_killed_monster_ids: set[int] = field(default_factory=set)
    map_access_boss_kill_count: int = 0
    map_access_killed_boss_ids: set[int] = field(default_factory=set)
    map_access_unlock_sent: bool = False
    # Once the dungeon's re-entry gate opens, close this run to new arrivals.
    reentry_sealed: bool = False
    # Circus reveals many boss-room exits behind a single level-entry
    # EventSet. Keep one target for the whole instance so all players see the
    # same randomly selected M2 boss gate on every exit refresh.
    circus_boss_exit_target: str | None = None
    created_at: float = field(default_factory=time.monotonic)
    monster_despawn_timers: dict[int, object] = field(default_factory=dict)
    monster_respawn_timers: dict[int, object] = field(default_factory=dict)
    # The Dojo gong creates a one-second passive controller whose death
    # incident schedules the authored, delayed monster waves.
    dojo_wave_controller_timers: dict[int, object] = field(default_factory=dict)
    dojo_wave_controller_starting: bool = False
    dojo_wave_sequence_started: bool = False
    # Mystra's DB4 encounter can exhaust its quest-valid population before the
    # repeatable quest's 550-kill objective is complete. Refill only after its
    # quest targets clear or its authored map-clear signal fires.
    mystra_kill_wave_count: int = 0
    mystra_kill_wave_starting: bool = False
    mystra_kill_wave_last_progress: int = -1
    completed_quests: set[tuple[int, str]] = field(default_factory=set)
    enabled_event_sets: set[int] = field(default_factory=set)
    # Rows the server turned off remain suppressed for this instance.
    suppressed_event_sets: set[int] = field(default_factory=set)
    props: dict[int, PropRuntimeState] = field(default_factory=dict)
    # StateObject IndividualUsage is scoped to a player and this map instance.
    individual_prop_usage: set[tuple[int, int]] = field(default_factory=set)
    # Parallel-world reward chest EventSets may be active on entry, but the
    # quest filter and boss-kill flag jointly gate each character's use.
    boss_reward_chests_unlocked: set[str] = field(default_factory=set)
    # The Heroic Chest of the Fearless drops one of its two jewels per opening.
    # Track each character's picks so both jewel types are guaranteed within
    # their first four chest openings in this Circus instance.
    boss_chest_jewels_awarded: dict[int, set[str]] = field(default_factory=dict)
    # A weekly Premium teaser appears once at a random one of each character's
    # first four Fearless chest openings in this instance.
    boss_chest_open_counts: dict[int, int] = field(default_factory=dict)
    boss_chest_premium_open_at: dict[int, int] = field(default_factory=dict)
    boss_chest_premium_awarded: set[int] = field(default_factory=set)
    event_set_actor_ids: dict[int, set[int]] = field(default_factory=dict)
    fired_once: set[str] = field(default_factory=set)
    fullmoon_vargulf_encounter_queued: bool = False
    published_exit_events: set[tuple[int, str]] = field(default_factory=set)
    f4203_ram_actor_id: int | None = None
    f4203_ram_goal: tuple[float, float, float] | None = None
    f4203_ram_door_event_set_row: int | None = None
    f4203_ram_door_obstacle_id: str = "door_01"
    f4203_ram_path_started: bool = False
    f4203_ram_impact_started: bool = False
    f4203_ram_gate_opened: bool = False
    kill_score: int = 0
    signal_log: deque = field(default_factory=lambda: deque(maxlen=64))
    generation: int = 0
    _selected_dungeon_resource_prop_ids: frozenset[int] = field(
        default_factory=frozenset, init=False, repr=False,
    )
    # Stacked one-shot statues (Circus Monstrorum's shrines) show exactly one
    # boss per spot; remember the pick so a later EventSet reveal cannot put a
    # second statue on the same pedestal.
    _signal_slot_picks: dict[tuple[int, float, float], int] = field(
        default_factory=dict, init=False, repr=False,
    )
    # A lair's boss statue is picked from the access route's boss flag; keep
    # the pick so a later reveal cannot add a second statue beside it.
    _summon_prop_pick: int = field(default=0, init=False, repr=False)

    def __post_init__(self) -> None:
        self.boss_player_count = max(
            1, min(5, int(self.boss_player_count or 1))
        )
        self.initial_flags = frozenset(
            str(value).casefold() for value in self.initial_flags
        )
        if self.content.is_dungeon:
            self._selected_dungeon_resource_prop_ids = (
                self._select_dungeon_resource_props()
            )
        self.enabled_event_sets = set(
            self.content.enabled_event_set_rows(self.initial_flags)
        )
        bonus_shrine_active = (
            "boss_bonus_event_02" in self.initial_flags
            and "ed_big_event_entry_boss_bonus_event" in self.initial_flags
        )
        if self.initial_flags & SECRET_LAIR_SUMMON_FLAG_NAMES or bonus_shrine_active:
            # The nine statues share one authored EventSet, and that set also
            # carries the boss arena's lighting and waypoints. It only
            # satisfies the last boss's flag, so a Heredur run would leave the
            # arena unlit and without its statues. The access route has
            # picked the boss (or event), so open the shared set for it.
            self.enabled_event_sets |= (
                self.content.secret_lair_summon_event_set_rows()
            )
        for definition in self.select_props(self.content.baseline_props()):
            self.props[definition.prop_id] = PropRuntimeState(definition)
        for definition in self.select_props(
            self.content.props_for_sets(self.enabled_event_sets)
        ):
            self.props.setdefault(definition.prop_id, PropRuntimeState(definition))

    @property
    def map_id(self) -> str:
        return self.content.map_id

    def active_flags(self) -> frozenset[str]:
        return self.initial_flags | frozenset(self.running)

    def select_circus_boss_exits(self, definitions):
        """Keep one random M2 boss destination after Circus's fourth kill.

        The level-specific boss-entry event activates every destination row
        in its EventSet. Those rows stack several boss destinations at the
        same authored portal positions. Preserve all difficulty aliases for
        one selected boss map, while leaving unrelated exits untouched.
        """

        exits = tuple(definitions)
        if map_key(self.map_id) != "e_bos_arena_01":
            return exits
        flags = self.active_flags()
        if not any(
            flag.startswith("e_bos_02_level_")
            and flag.endswith("_boss_entry_01")
            for flag in flags
        ):
            return exits

        def destination_key(definition):
            destination = map_key(definition.destination_map_id)
            return destination if destination.startswith("e_bos_") else ""

        candidates = sorted({
            target for definition in exits
            if (target := destination_key(definition))
        })
        if not candidates:
            return exits
        with self.lock:
            if self.circus_boss_exit_target is None:
                self.circus_boss_exit_target = random.Random(
                    f"{self.instance_id}:circus-m2-boss-gate"
                ).choice(candidates)
            target = self.circus_boss_exit_target
        return tuple(
            definition for definition in exits
            if not destination_key(definition)
            or destination_key(definition) == target
        )

    def running_events(self) -> frozenset[str]:
        return frozenset(self.running)

    def running_definitions(self) -> tuple[MapLocalEventDefinition, ...]:
        return tuple(
            definition
            for key in sorted(self.running)
            for definition in (self.catalog.event(key),)
            if definition is not None
        )

    def published_props(self) -> tuple[PropRuntimeState, ...]:
        return tuple(self.props[key] for key in sorted(self.props))

    def active_trigger_volumes(self) -> tuple[TriggerVolumeDefinition, ...]:
        return tuple(
            volume for volume in self.content.trigger_volumes
            if volume.event_set_row < 0
            or volume.event_set_row in self.enabled_event_sets
        )

    def _transition(
        self, definition: MapLocalEventDefinition, active: bool,
    ) -> EventTransition:
        enabled, disabled = self._update_event_sets((definition.key,))
        return EventTransition(
            event=definition,
            active=active,
            enabled_sets=enabled,
            disabled_sets=disabled,
            # Retail announces every map-local event it starts, including
            # ones no EventSet on the map references (BOSS_death_dtu).
            announce=True,
        )

    def replace_global_flags(
        self, known_flags: Iterable[str], active_flags: Iterable[str],
    ) -> tuple[tuple[int, ...], tuple[int, ...]]:
        """Reconcile scheduled flags without restarting local map events.

        Call under ``lock``. ``known_flags`` includes inactive and removed
        schedule entries, so a flag captured at map entry can be cleared even
        when its deadline has already elapsed. Quest/access flags, running
        events, pending timers and permanently suppressed sets retain ownership.
        """

        before = self.active_flags()
        owned = frozenset(str(flag).casefold() for flag in known_flags)
        active = frozenset(str(flag).casefold() for flag in active_flags)
        self.initial_flags = (self.initial_flags - owned) | active
        changed = before ^ self.active_flags()
        if not changed:
            return (), ()
        self.generation += 1
        return self._update_event_sets(changed)

    def _update_event_sets(
        self, changed_flags: Iterable[str],
    ) -> tuple[tuple[int, ...], tuple[int, ...]]:
        flags = self.active_flags()
        enabled = []
        disabled = []
        affected = {
            event_set.row: event_set
            for flag in changed_flags
            for event_set in self.content.event_sets_for(flag)
        }
        for event_set in affected.values():
            satisfied = event_set.satisfied(flags)
            currently = event_set.row in self.enabled_event_sets
            if satisfied and not currently:
                if event_set.row in self.suppressed_event_sets:
                    continue
                self.enabled_event_sets.add(event_set.row)
                enabled.append(event_set.row)
            elif currently and not satisfied:
                self.enabled_event_sets.discard(event_set.row)
                disabled.append(event_set.row)
        return tuple(sorted(enabled)), tuple(sorted(disabled))

    def begin_event(
        self, definition: MapLocalEventDefinition, *, now: float | None = None,
    ) -> EventTransition | None:
        if definition.key in self.running:
            return None
        self.pending.pop(definition.key, None)
        self.pending_start_deadlines.pop(definition.key, None)
        self.pending_start_tokens.pop(definition.key, None)
        self.wave_countdown_digits.pop(definition.key, None)
        self.running[definition.key] = time.perf_counter() if now is None else now
        self.generation += 1
        return self._transition(definition, True)

    def end_event(
        self, definition: MapLocalEventDefinition,
    ) -> EventTransition | None:
        self.pending.pop(definition.key, None)
        self.pending_start_deadlines.pop(definition.key, None)
        self.pending_start_tokens.pop(definition.key, None)
        self.wave_countdown_digits.pop(definition.key, None)
        if self.running.pop(definition.key, None) is None:
            return None
        self.generation += 1
        return self._transition(definition, False)

    def suppress_event_sets(self, rows: Iterable[int]) -> tuple[int, ...]:
        """Force these EventSet rows off for the rest of the instance.

        Returns the rows that were actually enabled and are now off, so the
        caller can tell whether anything changed. Suppression lasts for this
        map instance.
        """

        removed = []
        for row in rows:
            row = int(row)
            self.suppressed_event_sets.add(row)
            if row in self.enabled_event_sets:
                self.enabled_event_sets.discard(row)
                removed.append(row)
        if removed:
            self.generation += 1
        return tuple(removed)

    def gated_spawn_rows(self, rows: Iterable[int]) -> tuple[GatedSpawnRow, ...]:
        """Gated monster rows for these sets, minus tiers this instance lacks."""

        selected = select_variation_spawn_rows(
            (
                row for row in self.content.spawn_rows_for_sets(rows)
                if not bloodshed_only_template(row.template_id)
                or int(self.scaling_difficulty) >= BLOODSHED_DIFFICULTY
            ),
            map_variation_difficulty(
                self.map_id, self.scaling_difficulty,
            ),
        )
        selected = deduplicate_secret_lair_leader_spawn_rows(
            self.map_id, selected,
        )

        if map_key(self.map_id) == "pw001_grimmagstone_01_dun":
            # Extracted assets may omit the MVR selecting Raazghul's three
            # overlapping tier placements. This is one encounter, not three
            # bosses; preserve its six separately authored archer adds.
            seen_boss = False
            result = []
            for row in selected:
                if row.template_id == "pw001_01_leader_undeadmage_heroic":
                    if seen_boss:
                        continue
                    seen_boss = True
                result.append(row)
            return tuple(result)
        return selected

    def select_props(
        self, definitions: Iterable[MapPropDefinition],
    ) -> tuple[MapPropDefinition, ...]:
        """Reduce overlapping spawn-point props to the one this instance shows.

        Scene objects and non-chest spawn props pass through untouched.
        Spawn-point chests within
        ``CHEST_LOCATION_RADIUS`` of each other in the same EventSet form one
        location; ``normal_*`` templates are kept only on tier 0 and
        ``scaling_*`` ones only above it, then one rarity is rolled from
        ``_Template_MapDifficulty`` (epic, rare, magic, otherwise free), with a
        plain chest preferred over its treasure-goblin twin.  The roll is
        stable per instance and location so every joiner sees the same chest.
        Stacked scene amphorae are reduced by ``_select_chest_variants``.
        Dungeons keep only this instance's shared random herb and ore subset.
        """

        definitions = tuple(definitions)
        dtu_chests = tuple(
            definition for definition in self.content.props
            if definition.variation_group
            and _is_dtu_difficulty_chest(self.map_id, definition)
        )
        if dtu_chests:
            tiers_by_group: dict[int, set[int]] = {}
            for definition in dtu_chests:
                tiers_by_group.setdefault(
                    int(definition.variation_group), set(),
                ).add(int(definition.variation_difficulty))
            chosen_tiers = {
                group: selected_variation_tier(
                    tiers, max(0, int(self.scaling_difficulty)),
                )
                for group, tiers in tiers_by_group.items()
            }
            definitions = tuple(
                definition for definition in definitions
                if not (
                    definition.variation_group
                    and _is_dtu_difficulty_chest(self.map_id, definition)
                )
                or chosen_tiers.get(int(definition.variation_group))
                == int(definition.variation_difficulty)
            )
        if self.content.is_dungeon:
            definitions = tuple(
                definition for definition in definitions
                if not (
                    definition.always_present
                    and _dungeon_resource_category(definition)
                    and definition.prop_id
                    not in self._selected_dungeon_resource_prop_ids
                )
            )
        easter_golden_eggs = tuple(
            definition for definition in definitions
            if str(definition.loot_list_id).casefold()
            == "chest_e_easter_egg_gold"
        )
        if len(easter_golden_eggs) > 1:
            # Spring Festival II has at most one hidden Golden Egg per map
            # instance. The map export stores several possible locations as
            # separate scene props, so pick one stable location for the run.
            chosen_golden_egg = random.Random(
                f"{self.instance_key}:easter-golden-egg:{map_key(self.map_id)}"
            ).choice(sorted(easter_golden_eggs, key=lambda value: value.row_id))
            definitions = tuple(
                definition for definition in definitions
                if str(definition.loot_list_id).casefold()
                != "chest_e_easter_egg_gold"
            ) + (chosen_golden_egg,)
        selected = []
        locations = []
        for definition in self._select_chest_variants(
            self._select_signal_prop_variants(
                self._select_secret_lair_summon_prop(definitions)
            )
        ):
            is_chest_spawn = (
                definition.kind == "spawn"
                and "chest" in (
                    f"{definition.instance_id} {definition.template_id}"
                ).casefold()
            )
            if not is_chest_spawn:
                selected.append(definition)
                continue
            for row, anchor, members in locations:
                if row == definition.event_set_row and all(
                    abs(a - b) <= CHEST_LOCATION_RADIUS
                    for a, b in zip(anchor, definition.position)
                ):
                    members.append(definition)
                    break
            else:
                locations.append(
                    (definition.event_set_row, definition.position, [definition])
                )
        tier = max(0, int(self.scaling_difficulty))
        wanted_prefix = "normal_" if tier == 0 else "scaling_"
        other_prefix = "scaling_" if tier == 0 else "normal_"
        _uncommon, magic, rare, epic = self.content.chest_tier_chances.get(
            tier, (0, 0, 0, 0)
        )
        for row, anchor, members in locations:
            if len(members) == 1:
                selected.append(members[0])
                continue
            candidates = [
                m for m in members
                if not m.template_id.casefold().startswith(other_prefix)
            ] or members
            preferred = [
                m for m in candidates
                if m.template_id.casefold().startswith(wanted_prefix)
            ]
            if preferred:
                candidates = preferred
            roll = random.Random(
                f"{self.instance_key}:{row}:{anchor[0]:.1f}:{anchor[2]:.1f}"
            ).uniform(0.0, 100.0)
            if roll < epic:
                marker = "_epic_"
            elif roll < epic + rare:
                marker = "_rare_"
            elif roll < epic + rare + magic:
                marker = "_magic_"
            else:
                marker = ""
            def in_tier(definition: MapPropDefinition) -> bool:
                key = definition.template_id.casefold()
                if marker:
                    return marker in key
                return not any(mk in key for mk in _CHEST_TIER_MARKERS)

            tiered = [m for m in candidates if in_tier(m)] or candidates
            plain = [m for m in tiered if "goblin" not in m.template_id.casefold()]
            selected.append(min(plain or tiered, key=lambda m: m.row_id))
        selected = self._space_close_bloodshed_chests(selected)
        sentinel_chests = tuple(
            definition for definition in selected
            if "sentinel_lootchest_" in (
                f"{definition.instance_id} {definition.template_id}"
            ).casefold()
        )
        if sentinel_chests:
            selected_spawn = self.scaling_dungeon_sentinel_spawn
            selected_row = next((
                row for row in self.content.spawn_rows
                if selected_spawn is not None
                and int(row.row_id) == int(selected_spawn[0])
            ), None)
            selected_position = (
                self.a_mighty_threat_position
                or (selected_row.position if selected_row is not None else None)
            )
            if selected_row is not None:
                chosen = min(
                    sentinel_chests,
                    key=lambda prop: sum(
                        (float(axis) - float(target)) ** 2
                        for axis, target in zip(
                            prop.position, selected_position or selected_row.position,
                        )
                    ),
                )
            else:
                chosen = random.Random(
                    f"{self.instance_id}:a-mighty-threat-sentinel-chest"
                ).choice(sentinel_chests)
            selected = [
                definition for definition in selected
                if "sentinel_lootchest_" not in (
                    f"{definition.instance_id} {definition.template_id}"
                ).casefold()
            ]
            selected.append(
                replace(chosen, position=selected_position)
                if selected_position is not None else chosen
            )
        if map_key(self.map_id) == "c2102_dun":
            # This map exports several copies of the Pleiades quest vases
            # under different parent nodes at the same transform. Without
            # the optional MVR metadata, each copy becomes a separate actor
            # id, so one visible vase can award the quest item more than once.
            seen_vase_locations = set()
            deduplicated = []
            for definition in selected:
                if (
                    definition.kind == "scene"
                    and definition.template_id.casefold()
                    == "c2100_fallbackofthepleiades_01_ruine_vase_01"
                ):
                    location = (
                        int(definition.event_set_row),
                        *(round(float(axis), 3) for axis in definition.position),
                    )
                    if location in seen_vase_locations:
                        continue
                    seen_vase_locations.add(location)
                deduplicated.append(definition)
            selected = deduplicated
        return tuple(selected)

    def _space_close_bloodshed_chests(
            self, definitions: Iterable[MapPropDefinition],
    ) -> list[MapPropDefinition]:
        """Keep nearby Bloodshed reward chests from rendering on top of each other.

        Some maps author one Bloodshed chest per EventSet, with neighboring
        locations only three metres apart. Since those EventSets activate in
        separate transitions, ordinary per-EventSet chest selection cannot
        see the adjacent chests. Spread only tightly clustered Bloodshed
        chests while preserving their count and the cluster's center.
        """

        anchors: dict[int, list[tuple[float, float, float]]] = {}
        for prop in self.content.props:
            if (
                prop.kind != "spawn"
                or prop.event_set_row < 0
                or "bloodshed_chest" not in (
                    f"{prop.instance_id} {prop.template_id}"
                ).casefold()
            ):
                continue
            anchors.setdefault(int(prop.event_set_row), []).append(
                tuple(float(axis) for axis in prop.position)
            )
        centers = {
            row: tuple(
                sum(position[axis] for position in positions) / len(positions)
                for axis in range(3)
            )
            for row, positions in anchors.items()
        }
        remaining = set(centers)
        adjusted: dict[int, tuple[float, float, float]] = {}
        while remaining:
            seed = remaining.pop()
            cluster = {seed}
            frontier = [seed]
            while frontier:
                current = frontier.pop()
                neighbors = {
                    row for row in remaining
                    if abs(centers[row][1] - centers[current][1]) <= 5.0
                    and math.hypot(
                        centers[row][0] - centers[current][0],
                        centers[row][2] - centers[current][2],
                    ) <= 20.0
                }
                remaining.difference_update(neighbors)
                cluster.update(neighbors)
                frontier.extend(neighbors)
            if len(cluster) < 2:
                continue
            values = [centers[row] for row in cluster]
            x_span = max(pos[0] for pos in values) - min(pos[0] for pos in values)
            z_span = max(pos[2] for pos in values) - min(pos[2] for pos in values)
            axis = 0 if x_span >= z_span else 2
            ordered = sorted(cluster, key=lambda row: (centers[row][axis], row))
            coordinates = [centers[row][axis] for row in ordered]
            if all(
                second - first >= 5.0
                for first, second in zip(coordinates, coordinates[1:])
            ):
                continue
            packed = [coordinates[0]]
            for coordinate in coordinates[1:]:
                packed.append(max(coordinate, packed[-1] + 5.0))
            shift = (
                coordinates[0] + coordinates[-1]
                - packed[0] - packed[-1]
            ) / 2.0
            for row, coordinate in zip(ordered, packed, strict=True):
                position = list(centers[row])
                position[axis] = coordinate + shift
                adjusted[row] = tuple(position)
        return [
            replace(prop, position=adjusted[int(prop.event_set_row)])
            if int(prop.event_set_row) in adjusted
            and "bloodshed_chest" in (
                f"{prop.instance_id} {prop.template_id}"
            ).casefold()
            else prop
            for prop in definitions
        ]

    def _select_dungeon_resource_props(self) -> frozenset[int]:
        """Choose a shared herb and ore subset for this dungeon instance."""

        if (
            map_key(self.map_id) == CRAFTING_DUNGEON_MAP_ID
            and CRAFTING_DUNGEON_LEADER_PRESENT_FLAG.casefold()
            in self.initial_flags
        ):
            # On leader runs the retail resource nodes are absent; they are
            # the alternative encounter for runs where Cerberus does not spawn.
            return frozenset()

        # Some map DBs repeat the same spawn point once per authored
        # difficulty/variation row. Those rows share a prop id, and the
        # runtime publishes them as one client prop. Sample unique published
        # props, or sampling raw rows can accidentally select every location
        # when each location is repeated many times in the DB.
        candidates: dict[str, dict[int, MapPropDefinition]] = {
            "herb": {},
            "ore": {},
        }
        for definition in self.content.props:
            if not definition.always_present:
                continue
            category = _dungeon_resource_category(definition)
            if category:
                candidates[category].setdefault(definition.prop_id, definition)

        selected: set[int] = set()
        for category, by_prop_id in candidates.items():
            values = [by_prop_id[prop_id] for prop_id in sorted(by_prop_id)]
            if not values:
                continue
            minimum = max(
                1, math.ceil(len(values) * DUNGEON_RESOURCE_MIN_FRACTION),
            )
            maximum = min(
                len(values),
                max(
                    minimum,
                    math.ceil(len(values) * DUNGEON_RESOURCE_MAX_FRACTION),
                ),
            )
            roll = random.Random(
                f"{self.instance_id}:{self.map_id}:resources:{category}"
            )
            count = roll.randint(minimum, maximum)
            selected.update(
                definition.prop_id
                for definition in roll.sample(values, count)
            )
        return frozenset(selected)

    def _select_signal_prop_variants(
        self, definitions: Iterable[MapPropDefinition],
    ) -> tuple[MapPropDefinition, ...]:
        """Keep one clickable statue per authored pedestal.

        Circus Monstrorum stacks every boss a shrine can offer on one
        transform -- Heredur and Bloodmage on the first shrine, Arachna,
        Magotina and Karabossa on the second, and so on. Retail shows exactly
        one of them ("only one boss spawns per Shrine"), and the client binds
        each prop to its own scene entity, so publishing all of them puts two
        or three statues inside each other and the shrine reads as missing.
        The pick is stable per instance, so every joiner sees and clicks the
        same boss, and it is remembered across EventSet reveals so a later
        shrine cannot double up on a pedestal it already filled.
        """

        selected = []
        spots: list[tuple[tuple[int, float, float], list]] = []
        for definition in definitions:
            if not _is_signal_statue(definition):
                selected.append(definition)
                continue
            key = (
                int(definition.event_set_row),
                round(float(definition.position[0]), 1),
                round(float(definition.position[2]), 1),
            )
            for spot, members in spots:
                if spot == key:
                    members.append(definition)
                    break
            else:
                spots.append((key, [definition]))
        for key, members in spots:
            members.sort(key=lambda value: value.row_id)
            chosen = self._signal_slot_picks.get(key)
            if chosen is not None:
                selected.extend(
                    value for value in members if value.prop_id == chosen
                )
                continue
            if len(members) == 1:
                self._signal_slot_picks[key] = members[0].prop_id
                selected.append(members[0])
                continue
            pick = random.Random(
                f"{self.instance_key}:statue:{key[0]}:{key[1]:.1f}:{key[2]:.1f}"
            ).choice(members)
            self._signal_slot_picks[key] = pick.prop_id
            selected.append(pick)
        return tuple(selected)

    def _select_secret_lair_summon_prop(
        self, definitions: Iterable[MapPropDefinition],
    ) -> tuple[MapPropDefinition, ...]:
        """Keep the single boss statue this lair run offers.

        A big elemental lair authors nine summoning statues -- Heredur,
        Medusa, Arachna/Spiderwitch, Bearach, Asar, Magotina, Karabossa,
        Bloodmage and Nefertari -- on one transform, and the client binds each
        to its own scene entity, so publishing them all buries the pedestal in
        eight overlapping statues. Retail shows the boss the access route
        selected, which is the ``ed_e_bos_<boss>_spawn`` flag. During Defeat
        the Undefeatable, its extra event shrine instead offers one random
        Circus boss. A plain lair route without either flag shows no statue.
        """

        selected = []
        members = []
        for definition in definitions:
            if _is_secret_lair_summon(definition):
                members.append(definition)
            else:
                selected.append(definition)
        if not members:
            return tuple(selected)
        active = self.active_flags()
        bonus_shrine_active = (
            "boss_bonus_event_02" in active
            and "ed_big_event_entry_boss_bonus_event" in active
        )
        offered = (
            list(members)
            if bonus_shrine_active
            else [
                definition for definition in members
                if SECRET_LAIR_SUMMON_FLAGS[
                    str(definition.template_id).casefold()
                ] in active
            ]
        )
        if not offered:
            return tuple(selected)
        chosen = next(
            (
                definition for definition in offered
                if definition.prop_id == self._summon_prop_pick
            ),
            None,
        )
        if chosen is None:
            if bonus_shrine_active:
                chosen = random.Random(
                    f"{self.instance_key}:boss-bonus-secret-lair"
                ).choice(sorted(offered, key=lambda value: value.row_id))
            else:
                chosen = min(offered, key=lambda value: value.row_id)
            self._summon_prop_pick = chosen.prop_id
        selected.append(chosen)
        return tuple(selected)

    def _select_chest_variants(
        self, definitions: Iterable[MapPropDefinition],
    ) -> tuple[MapPropDefinition, ...]:
        """Keep one scene amphora per authored spot.

        Event maps stack a spot's variants on one transform (normal and
        golden; small, normal and golden; or the 5/25/100-lockpick chests in
        the elemental lairs) and retail showed one of them: on e_dra_03_dun_01
        it published only the normal amphora of a normal/golden pair
        (2026-10-28 capture). The elemental-lair lockpick family takes
        precedence over a co-located free/Clover chest; its variants are
        equally weighted. Regular dungeons select only two or three eligible
        lockpick spots per instance. Other amphorae are weighted by key cost.
        Picks are stable per instance and spot. Cursed amphorae have no loot
        list, so they are never published and never chosen.
        """

        selected = []
        spots = []
        for definition in definitions:
            if definition.kind != "scene" or not has_prop_loot(
                definition.loot_list_id or definition.chest_id
            ):
                selected.append(definition)
                continue
            for row, anchor, members in spots:
                if row == definition.event_set_row and all(
                    abs(a - b) <= CHEST_LOCATION_RADIUS
                    for a, b in zip(anchor, definition.position)
                ):
                    members.append(definition)
                    break
            else:
                spots.append(
                    (definition.event_set_row, definition.position, [definition])
                )
        boss_spots = [
            entry for entry in spots
            if all(
                value.template_id.casefold() in BOSS_REWARD_CHEST_TEMPLATES
                for value in entry[2]
            )
        ]
        boss_spot_keys = {
            (entry[0], entry[1]) for entry in boss_spots
        }
        regular_dungeon = (
            self.content.is_dungeon
            and map_key(self.map_id) not in ELEMENTAL_SECRET_LAIR_MAP_IDS
        )
        lockpick_spot_indexes = [
            index for index, (_row, _anchor, members) in enumerate(spots)
            if any(
                str(value.key_id).casefold() == _LOCKPICK_CHEST_KEY_ID
                for value in members
            )
        ] if regular_dungeon else []
        chosen_lockpick_spot_indexes = set()
        if lockpick_spot_indexes:
            spot_rng = random.Random(
                f"{self.instance_key}:lockpick-chest-spots"
            )
            desired_count = spot_rng.randint(2, 3)
            chosen_lockpick_spot_indexes = set(spot_rng.sample(
                lockpick_spot_indexes,
                min(desired_count, len(lockpick_spot_indexes)),
            ))
        for spot_index, (row, anchor, members) in enumerate(spots):
            if (row, anchor) in boss_spot_keys:
                # Filled as one family below: retail spawns a difficulty-sized
                # subset of the boss room's spots, not one chest per spot.
                continue
            members.sort(key=lambda value: value.row_id)
            lockpick_members = [
                value for value in members
                if str(value.key_id).casefold() == _LOCKPICK_CHEST_KEY_ID
            ]
            if regular_dungeon and lockpick_members:
                if spot_index not in chosen_lockpick_spot_indexes:
                    # These rows share a transform with the free chest; omit
                    # the whole unused spot so the run has only 2–3 chests.
                    continue
                selected.append(random.Random(
                    f"{self.instance_key}:lockpick-chest-tier:"
                    f"{row}:{anchor[0]:.1f}:{anchor[2]:.1f}"
                ).choice(lockpick_members))
                continue
            if len(members) == 1:
                selected.append(members[0])
                continue
            if (
                lockpick_members
                and map_key(self.map_id) in ELEMENTAL_SECRET_LAIR_MAP_IDS
            ):
                # Secret Lair lockpick chests share a transform with the
                # free/Clover chest alternatives. Select from the lockpick
                # family first so a non-lockpick prop cannot hide the whole
                # family; the 5/25/100 variants still resolve to one chest.
                members = lockpick_members
                weights = [1] * len(members)
            else:
                weights = [
                    _CHEST_VARIANT_WEIGHTS.get(
                        min(int(value.key_amount), 5) if value.key_id else 0,
                        _CHEST_VARIANT_WEIGHTS[5],
                    )
                    for value in members
                ]
            selected.append(random.Random(
                f"{self.instance_key}:chest:{row}:{anchor[0]:.1f}:{anchor[2]:.1f}"
            ).choices(members, weights=weights)[0])
        selected.extend(self._select_boss_reward_chests(boss_spots))
        if regular_dungeon:
            # A zero GUID makes PropInfo instantiate each selected lockpick
            # chest instead of relying on the scene's overlapping variants.
            selected = [
                replace(definition, instance_guid=ZERO_GUID)
                if str(definition.key_id).casefold()
                == _LOCKPICK_CHEST_KEY_ID
                else definition
                for definition in selected
            ]
        return tuple(selected)

    def _select_boss_reward_chests(
        self, spots: list[tuple[int, tuple[float, float, float], list]],
    ) -> list[MapPropDefinition]:
        """The Undefeatable boss rooms' post-kill chests.

        Every spot carries both chest types, so the old "one variant per
        spot" pass filled all six and let a Normal instance hand out three
        golden chests. Retail fills a difficulty-sized subset of the spots
        (2 at Normal up to 5 at Infernal IV) and rolls the golden chest only
        at a difficulty-scaled chance. Both rolls are stable per instance, so
        every joiner sees the same chests in the same places.
        """

        if not spots:
            return []
        tier = max(0, int(self.scaling_difficulty))
        count = BOSS_REWARD_CHEST_COUNTS[
            min(tier, len(BOSS_REWARD_CHEST_COUNTS) - 1)
        ]
        golden_chance = BOSS_REWARD_GOLDEN_CHANCE[
            min(tier, len(BOSS_REWARD_GOLDEN_CHANCE) - 1)
        ]
        ordered = sorted(spots, key=lambda entry: (entry[1][0], entry[1][2]))
        chosen = random.Random(
            f"{self.instance_key}:bosschest:spots:{len(ordered)}"
        ).sample(ordered, min(count, len(ordered)))
        result = []
        for _row, anchor, members in chosen:
            members = sorted(members, key=lambda value: value.row_id)
            golden = [
                value for value in members
                if "golden" in value.template_id.casefold()
            ]
            plain = [value for value in members if value not in golden]
            if golden and plain:
                roll = random.Random(
                    f"{self.instance_key}:bosschest:type:"
                    f"{anchor[0]:.1f}:{anchor[2]:.1f}"
                ).random()
                result.append(golden[0] if roll < golden_chance else plain[0])
            else:
                result.append((golden or plain or members)[0])
        return result

    def publish_props(
        self, definitions: Iterable[MapPropDefinition],
    ) -> tuple[PropRuntimeState, ...]:
        published = []
        for definition in definitions:
            if definition.prop_id in self.props:
                continue
            state = PropRuntimeState(definition)
            self.props[definition.prop_id] = state
            published.append(state)
        return tuple(published)

    def unpublish_props(self, prop_ids: Iterable[int]) -> tuple[int, ...]:
        removed = []
        for prop_id in prop_ids:
            if self.props.pop(int(prop_id), None) is not None:
                removed.append(int(prop_id))
        return tuple(removed)

    def interact(self, prop_id: int) -> tuple[PropRuntimeState, bool] | None:
        """Record one interaction; the flag says whether the state flipped."""

        state = self.props.get(int(prop_id))
        if state is None:
            return None
        if state.state != PROP_STATE_ACTIVE:
            return state, False
        if state.definition.one_shot and not state.definition.workbench:
            state.state = PROP_STATE_USED
            return state, True
        return state, False


__all__ = [
    "CLIENT_REPORTED_SIGNAL_TYPES",
    "WIRE_PROP_OPERATION",
    "EventSetDefinition",
    "EventTransition",
    "GatedSpawnRow",
    "MapEventContent",
    "MapEventRuntime",
    "MapLocalEventDefinition",
    "MapPropDefinition",
    "MapSignalCatalog",
    "PropRuntimeState",
    "SERVER_SIGNAL_TYPES",
    "BLOODSHED_DIFFICULTY",
    "CHEST_LOCATION_RADIUS",
    "PROP_INDEX_LIMIT",
    "SECRET_LAIR_SUMMON_FLAGS",
    "SECRET_LAIR_SUMMON_TEMPLATES",
    "bloodshed_only_template",
    "prop_index",
    "spawn_prop_id",
    "SignalContext",
    "SignalRule",
    "TriggerVolumeDefinition",
    "load_map_event_content",
    "load_map_signal_catalog",
    "map_key",
    "is_ingredient_prop",
    "selected_map_difficulty",
]
