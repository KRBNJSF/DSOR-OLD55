"""CMS-owned monster loot and difficulty settings for the R225 server."""

from __future__ import annotations

from functools import lru_cache
import json
import os
from pathlib import Path
import sqlite3
import tempfile
import threading

from dso_server.paths import DATA_ROOT


DEFAULT_MONSTER_LOOT_CONFIG_PATH = Path(
    os.getenv("DSO_MONSTER_LOOT_CONFIG")
    or DATA_ROOT / "catalogs" / "monster_loot.json"
)
_LOCK = threading.RLock()


# The extracted runtime MapConfig leaves several released maps without a
# Region. Keep their physical-world association here so systems that use map
# regions (including equipment appearance selection) behave consistently.
MAP_REGION_OVERRIDES = {
    # Tutorial and early Duria
    "a0001_start_tutorial_dun": "Duria_01",
    "a0002_start_hub": "Duria_01",
    "a0003_start_garden_dun": "Duria_01",
    "a0004_start_tomb_dun": "Duria_01",
    "a0005_start_fortress_dun": "Duria_01",
    "a0201_basicarena": "Duria_02",
    "a0206_8ffa_dtf": "Duria_02",
    "a0206_8ffa_lms": "Duria_02",
    "a0206_tdm": "Duria_02",
    "a0401_oldchapel": "Duria",
    "b1102_dm": "Norselands",
    "b1103_basicarena": "Norselands",
    "c2103_ctf": "Atlantis",
    "c2104_basicarena": "Atlantis",
    "e_a0200_dun_hal_2012": "Duria_02",
    "e_a0200_dun_tow_02": "Duria_02",
    "e_a0300_citypastures_sar_01": "Duria_01",
    "e_a0302_dun_sar_04": "Duria_02",
    "e_a0306_dun_sar_04": "Duria_02",
    "e_a0401_dun_tow_01": "Duria",
    "e_a0500_dun_sar_05": "Teganswall",
    "e_b1201_pve_sar_02": "Norselands",
    "e_bos_02_dragan_01": "Duria_02",
    "e_bos_02_gwenfara_01": "Duria_02",
    "e_c2101_dun": "Atlantis",
    "e_d3101_dun_ess_01": "Duria_02",
    "e_d3101_dun_ess_02": "Duria_02",
    "e_dra_03_dun_01": "Duria_02",
    "e_dra_03_dun_boss_01": "Duria_02",
    "e_dra_03_dun_dojo_01": "Duria_02",
    "e_dra_03_dun_gloomypastures_01": "Duria_01",
    "e_dra_03_dun_grave_01": "Duria_02",
    "e_dra_03_dun_ironforestnight_01": "Duria_02",
    "e_dra_03_dun_jail_01": "Duria_02",
    "e_dra_03_dun_lab_01": "Duria_02",
    "e_dra_03_dun_mystranight_01": "Duria_02",
    "e_dra_03_dun_storage_01": "Duria_02",
    "e_dra_03_dun_wildforestnight_01": "Duria_02",
    "e_dra_dun_boss": "Duria_02",
    "e_khs_01_dun_01": "Duria_02",
    "e_merchant_cave_01": "Duria_02",
    "e_newmoon_blakborg_black_dun": "Norselands",
    "e_newmoon_blakborg_city_dun": "Norselands",
    "e_newmoon_blakborg_white_dun": "Norselands",
    "e_stego_arena_01": "Duria_02",
    "e_time_01_goblin_land_dun": "Duria_01",
    "e_time_01_hagastove_grotto_01_dun": "Duria_01",
    "e_time_01_main_hub": "Duria_01",
    "e_time_01_main_past_dun": "Duria_01",
    "e_time_01_main_present_dun": "Duria_01",
    "e_time_01_mine_boss": "Duria_01",
    "e_time_01_pilgrimpath_dun": "Duria_01",
    "e_tow_ellonidos_01": "Teganswall",
    "e_tow_ellonidos_challenge_01": "Teganswall",
    "e_tow_hognismine_01": "Norselands",
    "e_tow_jarlshofn_01": "Norselands",
    "e_tow_kingscity_01": "Duria_02",
    "e_tow_prepmap_01": "Teganswall",
    "e_tow_princecamp_01": "Teganswall",
    "e_tow_yaltepetl_01": "qaizah",
    "e_tow_yaltepetl_challenge_01": "qaizah",
    "e_viscanium_submarine_01": "Atlantis",
    "e_z0100_dun": "Norselands",
    "e_z0101_dun": "Norselands",
    "e_z0110_dun": "Duria_01",
    "e_z0120_dun": "Norselands",
    "e_z0121_dun_nightmare_ice": "Norselands",
    "e_zah_01_dun_boss_01": "qaizah",
    "e_zah_01_dun_desert_01": "qaizah",
    "e_zah_01_dun_oasis_01": "qaizah",
    "e_zah_01_dun_temple_01": "qaizah",
    "e_a0305_dun_sar_01": "Duria",
    "e_dra_dun_a0305": "Duria_02",
    "f4103_atf": "Myrdosch",
    "f4104_basicarena": "Myrdosch",
    "g0000_lortac_starter_event_md_01": "lortac",
    "pw200_village_dun": "Parallel_World",
    # Non-world/prototype maps have no better physical association; keep them
    # on the initial Duria style set instead of falling back to every style.
    "a0000_char": "Duria_01",
    "archon_prototype": "Duria_01",
    "home": "Duria_01",
    "preview": "Duria_01",
    "pvp_prototype_01": "Duria_01",
    "pvp_prototype_02": "Duria_01",
    "pvp_prototype_03": "Duria_01",
    "pvp_tdm_01": "Duria_01",
    "test_testmap": "Duria_01",
    "testmap_shrines": "Duria_01",
    "z0401_easter": "Duria_01",
}


DEFAULT_DIFFICULTY_RARITY_WEIGHTS: dict[int, dict[str, float]] = {
    0: {"common": 39.0, "uncommon": 38.0, "magic": 19.0, "rare": 4.0, "epic": 0.0},
    1: {"common": 6.0, "uncommon": 58.0, "magic": 29.0, "rare": 6.0, "epic": 1.0},
    2: {"common": 2.0, "uncommon": 55.0, "magic": 34.0, "rare": 8.0, "epic": 1.0},
    3: {"common": 1.0, "uncommon": 44.0, "magic": 44.0, "rare": 10.0, "epic": 1.0},
    4: {"common": 0.0, "uncommon": 32.0, "magic": 53.0, "rare": 13.0, "epic": 2.0},
    5: {"common": 0.0, "uncommon": 20.0, "magic": 55.0, "rare": 20.0, "epic": 5.0},
    6: {"common": 0.0, "uncommon": 15.0, "magic": 50.0, "rare": 25.0, "epic": 10.0},
    7: {"common": 0.0, "uncommon": 10.0, "magic": 47.0, "rare": 29.0, "epic": 14.0},
    8: {"common": 0.0, "uncommon": 7.0, "magic": 43.0, "rare": 32.0, "epic": 18.0},
    9: {"common": 0.0, "uncommon": 4.0, "magic": 38.0, "rare": 35.0, "epic": 23.0},
    10: {"common": 0.0, "uncommon": 0.0, "magic": 33.0, "rare": 40.0, "epic": 27.0},
}


def _parse_rarity_weights(entry: dict, tier: int) -> dict[str, float]:
    clean = dict(DEFAULT_DIFFICULTY_RARITY_WEIGHTS.get(tier, DEFAULT_DIFFICULTY_RARITY_WEIGHTS[0]))
    raw = entry.get("rarity_weights")
    if isinstance(raw, dict):
        for k in ("common", "uncommon", "magic", "rare", "epic"):
            if k in raw:
                val = float(raw[k])
                if not 0.0 <= val <= 10000.0:
                    raise ValueError(f"rarity weight {k!r} must be between 0 and 10000")
                clean[k] = val
    elif isinstance(raw, (list, tuple)) and len(raw) == 5:
        for k, v in zip(("common", "uncommon", "magic", "rare", "epic"), raw):
            val = float(v)
            if not 0.0 <= val <= 10000.0:
                raise ValueError(f"rarity weight {k!r} must be between 0 and 10000")
            clean[k] = val
    return clean


DEFAULT_GEM_DROPS = {
    "normal_mob_chance": 0.01,
    "max_gem_rank": "e",
    "elite_min_count": 1,
    "elite_max_count": 4,
}


def _parse_gem_drops(raw_gem: object) -> dict:
    clean = dict(DEFAULT_GEM_DROPS)
    if isinstance(raw_gem, dict):
        if "normal_mob_chance" in raw_gem:
            chance = float(raw_gem["normal_mob_chance"])
            if not 0.0 <= chance <= 1.0:
                raise ValueError("normal_mob_chance must be between 0.0 and 1.0")
            clean["normal_mob_chance"] = chance
        if "max_gem_rank" in raw_gem:
            rank = str(raw_gem["max_gem_rank"]).strip().lower()
            if rank and rank in "abcdefghi":
                clean["max_gem_rank"] = rank
        if "elite_min_count" in raw_gem:
            min_c = int(raw_gem["elite_min_count"])
            if not 0 <= min_c <= 20:
                raise ValueError("elite_min_count must be between 0 and 20")
            clean["elite_min_count"] = min_c
        if "elite_max_count" in raw_gem:
            max_c = int(raw_gem["elite_max_count"])
            if not 0 <= max_c <= 20:
                raise ValueError("elite_max_count must be between 0 and 20")
            clean["elite_max_count"] = max_c
    return clean


DEFAULT_BOSS_DROPS_CONFIG = {
    "guaranteed_unique": True,
    "max_uniques_per_kill": 1,
    "default_chance_percent": 15.0,
}
FULL_MOON_VARGULF_TEMPLATE_ID = (
    "e_ful_02_varholm_night_00_miniboss_werewolf_01"
)
FULL_MOON_VARGULF_TEMPLATE_IDS = frozenset({
    FULL_MOON_VARGULF_TEMPLATE_ID,
    "e_ful_02_varholm_night_01_miniboss_werewolf_01",
    "e_ful_02_varholm_night_02_miniboss_werewolf_01",
})
FULL_MOON_VARGULF_CLAW_ITEM_ID = "e_ful_02_vargulf_claw_01"
FULL_MOON_VARGULF_WOLF_SLAYER_CHANCE = 0.10
CHRISTMAS_BIG_PAWS_EXCLUSIVE_SUFFIXES = (
    "_unique_backitem_christmas_bag",
    "_unique_2h_mace_christmas_bear_set",
    "_unique_2h_staff_christmas_bear_set",
    "_unique_2h_bow_christmas_bear_set",
    "_unique_2h_rifle_christmas_bear_set",
    "_unique_backitem_christmas_bear_set",
    "_unique_amulet_christmas_set",
    "_unique_lh_wrench_christmas_set",
    "_unique_lh_book_christmas_set",
    "_unique_lh_offensequiver_christmas_set",
    "_unique_lh_shield_christmas_set",
    "_unique_rh_pistol_christmas_set",
    "_unique_rh_staff_christmas_set",
    "_unique_rh_longbow_christmas_set",
    "_unique_rh_mace_christmas_set",
)
FULL_MOON_BLOOD_MAGE_TEMPLATE_PREFIX = (
    "e_ful_02_varholm_bloodmoon_"
)

RANK_GUARANTEE_KINDS = (
    "monster", "guardian", "leader", "champion", "boss", "worldboss",
)


def _parse_rank_guaranteed_drops(raw: object) -> dict[str, list[dict[str, object]]]:
    """Validate fixed item stacks added to every kill of a given monster rank."""

    if raw is None:
        raw = {}
    if not isinstance(raw, dict):
        raise ValueError("rank_guaranteed_drops must be an object")
    unknown = set(raw) - set(RANK_GUARANTEE_KINDS)
    if unknown:
        raise ValueError(
            "unknown monster ranks: " + ", ".join(sorted(map(str, unknown)))
        )
    result: dict[str, list[dict[str, object]]] = {}
    for rank in RANK_GUARANTEE_KINDS:
        entries = raw.get(rank, [])
        if not isinstance(entries, list):
            raise ValueError(f"guaranteed {rank} loot must be a list")
        if len(entries) > 100:
            raise ValueError(f"guaranteed {rank} loot supports at most 100 items")
        clean = []
        seen = set()
        for entry in entries:
            if not isinstance(entry, dict):
                raise ValueError(f"guaranteed {rank} loot entries must be objects")
            template_id = str(entry.get("template_id", "")).strip()
            amount = entry.get("amount", 1)
            if not template_id or len(template_id) > 200:
                raise ValueError("guaranteed loot items need a valid template ID")
            if type(amount) is not int or not 1 <= amount <= 1_000_000:
                raise ValueError("guaranteed loot amount must be a whole number from 1 to 1000000")
            if template_id in seen:
                raise ValueError(f"duplicate guaranteed item {template_id!r} for {rank}")
            seen.add(template_id)
            clean.append({"template_id": template_id, "amount": amount})
        result[rank] = clean
    return result


def _parse_template_guaranteed_drops(
    raw: object,
) -> dict[str, list[dict[str, object]]]:
    """Validate fixed item stacks added to specific monster templates."""

    if raw is None:
        raw = {}
    if not isinstance(raw, dict):
        raise ValueError("template_guaranteed_drops must be an object")
    result: dict[str, list[dict[str, object]]] = {}
    for raw_template, entries in raw.items():
        template = str(raw_template).strip().casefold()
        if not template or len(template) > 200 or not isinstance(entries, list):
            raise ValueError(
                "template guaranteed drops need a monster template and item list"
            )
        if len(entries) > 100:
            raise ValueError(
                f"template {template!r} supports at most 100 guaranteed items"
            )
        clean = []
        seen = set()
        for entry in entries:
            if not isinstance(entry, dict):
                raise ValueError("template guaranteed loot entries must be objects")
            item_template = str(entry.get("template_id", "")).strip()
            amount = entry.get("amount", 1)
            if not item_template or len(item_template) > 200:
                raise ValueError("guaranteed loot items need a valid template ID")
            if type(amount) is not int or not 1 <= amount <= 1_000_000:
                raise ValueError(
                    "guaranteed loot amount must be a whole number from 1 to 1000000"
                )
            key = item_template.casefold()
            if key in seen:
                raise ValueError(
                    f"duplicate guaranteed item {item_template!r} for {template}"
                )
            seen.add(key)
            clean.append({"template_id": item_template, "amount": amount})
        result[template] = clean
    return result


def _parse_template_chance_drops(
    raw: object,
) -> dict[str, list[dict[str, object]]]:
    """Validate chance-based item stacks for specific monster templates."""

    if raw is None:
        raw = {}
    if not isinstance(raw, dict):
        raise ValueError("template_chance_drops must be an object")
    result: dict[str, list[dict[str, object]]] = {}
    for raw_template, entries in raw.items():
        template = str(raw_template).strip().casefold()
        if not template or len(template) > 200 or not isinstance(entries, list):
            raise ValueError(
                "template chance drops need a monster template and item list"
            )
        if len(entries) > 100:
            raise ValueError(
                f"template {template!r} supports at most 100 chance drops"
            )
        clean = []
        for entry in entries:
            if not isinstance(entry, dict):
                raise ValueError("template chance loot entries must be objects")
            item_template = str(entry.get("template_id", "")).strip()
            raw_options = entry.get("item_options", ())
            if not isinstance(raw_options, (list, tuple)):
                raise ValueError("chance drop item_options must be a list")
            item_options = tuple(
                str(value).strip() for value in raw_options if str(value).strip()
            )
            if bool(item_template) == bool(item_options):
                raise ValueError(
                    "chance drops need exactly one of template_id or item_options"
                )
            if len(item_template) > 200 or any(
                len(value) > 200 for value in item_options
            ):
                raise ValueError("chance drop item templates are too long")
            if len({value.casefold() for value in item_options}) != len(item_options):
                raise ValueError("chance drop item_options must be unique")
            try:
                chance_percent = float(entry.get("chance_percent", 0))
            except (TypeError, ValueError) as exc:
                raise ValueError("chance_percent must be between 0 and 100") from exc
            amount = entry.get("amount", 1)
            if not 0 <= chance_percent <= 100:
                raise ValueError("chance_percent must be between 0 and 100")
            if type(amount) is not int or not 1 <= amount <= 1_000_000:
                raise ValueError(
                    "chance drop amount must be a whole number from 1 to 1000000"
                )
            clean.append({
                **({"template_id": item_template} if item_template else {}),
                **({"item_options": list(item_options)} if item_options else {}),
                "chance_percent": chance_percent,
                "amount": amount,
            })
        result[template] = clean
    return result


def _parse_boss_drops(raw_boss: object) -> dict:
    clean = dict(DEFAULT_BOSS_DROPS_CONFIG)
    if isinstance(raw_boss, dict):
        if "guaranteed_unique" in raw_boss:
            clean["guaranteed_unique"] = bool(raw_boss["guaranteed_unique"])
        if "max_uniques_per_kill" in raw_boss:
            clean["max_uniques_per_kill"] = max(1, min(10, int(raw_boss["max_uniques_per_kill"])))
        if "default_chance_percent" in raw_boss:
            clean["default_chance_percent"] = max(0.0, min(100.0, float(raw_boss["default_chance_percent"])))
    return clean


def _default_config() -> dict:
    return {
        "difficulty": {
            str(tier): {
                "item_find_bonus_percent": 0.0,
                "currency_stack_multiplier": (
                    5.0 + 0.5 * (tier - 6) if tier >= 6 else None
                ),
                "rarity_weights": dict(DEFAULT_DIFFICULTY_RARITY_WEIGHTS.get(tier, DEFAULT_DIFFICULTY_RARITY_WEIGHTS[0])),
            }
            for tier in range(11)
        },
        "boss_drops": dict(DEFAULT_BOSS_DROPS_CONFIG),
        "rank_guaranteed_drops": _parse_rank_guaranteed_drops(None),
        "template_guaranteed_drops": _parse_template_guaranteed_drops(None),
        "template_chance_drops": _parse_template_chance_drops(None),
        "region_drops": {},
        "elite_population": {
            "base": 10,
            "per_difficulty": 2,
            "leaders_per_two_difficulties": 1,
            "leaders_base": 1,
        },
        "gem_drops": dict(DEFAULT_GEM_DROPS),
    }


def read_monster_loot_config(path: str | Path = DEFAULT_MONSTER_LOOT_CONFIG_PATH) -> dict:
    config_path = Path(path)
    try:
        with config_path.open("r", encoding="utf-8") as source:
            raw = json.load(source)
    except FileNotFoundError:
        return _default_config()
    if not isinstance(raw, dict):
        raise ValueError("monster loot configuration must be an object")
    defaults = _default_config()
    difficulty = raw.get("difficulty", {})
    if isinstance(difficulty, dict):
        for key, entry in difficulty.items():
            tier = int(key)
            if not 0 <= tier <= 10 or not isinstance(entry, dict):
                raise ValueError("difficulty entries must use tiers 0 through 10")
            bonus = float(entry.get("item_find_bonus_percent", 0))
            raw_multiplier = entry.get("currency_stack_multiplier")
            multiplier = None if raw_multiplier is None else float(raw_multiplier)
            if not 0 <= bonus <= 10000 or (multiplier is not None and not 0 <= multiplier <= 10000):
                raise ValueError("difficulty drop values must be between 0 and 10000")
            defaults["difficulty"][str(tier)] = {
                "item_find_bonus_percent": bonus,
                "currency_stack_multiplier": multiplier,
                "rarity_weights": _parse_rarity_weights(entry, tier),
            }
    regions = raw.get("region_drops", {})
    if not isinstance(regions, dict):
        raise ValueError("region_drops must be an object")
    defaults["region_drops"] = regions
    defaults["boss_drops"] = _parse_boss_drops(raw.get("boss_drops"))
    defaults["rank_guaranteed_drops"] = _parse_rank_guaranteed_drops(
        raw.get("rank_guaranteed_drops")
    )
    defaults["template_guaranteed_drops"] = _parse_template_guaranteed_drops(
        raw.get("template_guaranteed_drops")
    )
    defaults["template_chance_drops"] = _parse_template_chance_drops(
        raw.get("template_chance_drops")
    )
    population = raw.get("elite_population", {})
    if isinstance(population, dict):
        for name in defaults["elite_population"]:
            if name in population:
                value = int(population[name])
                if not 0 <= value <= 100:
                    raise ValueError("elite population settings must be between 0 and 100")
                defaults["elite_population"][name] = value
    defaults["gem_drops"] = _parse_gem_drops(raw.get("gem_drops"))
    return defaults


def save_monster_loot_config(config: dict, path: str | Path = DEFAULT_MONSTER_LOOT_CONFIG_PATH) -> dict:
    if not isinstance(config, dict):
        raise ValueError("configuration must be an object")
    normalized = read_monster_loot_config_from_value(config)
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    with _LOCK:
        fd, temporary = tempfile.mkstemp(prefix=target.name + ".", suffix=".tmp", dir=target.parent)
        try:
            with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as output:
                json.dump(normalized, output, ensure_ascii=False, indent=2)
                output.write("\n")
            os.replace(temporary, target)
        finally:
            if os.path.exists(temporary):
                os.unlink(temporary)
    return normalized


def read_monster_loot_config_from_value(raw: dict) -> dict:
    """Validate a submitted CMS config using the same rules as disk loads."""
    if not isinstance(raw, dict):
        raise ValueError("configuration must be an object")
    defaults = _default_config()
    for key, entry in raw.get("difficulty", {}).items():
        tier = int(key)
        if not 0 <= tier <= 10 or not isinstance(entry, dict):
            raise ValueError("difficulty entries must use tiers 0 through 10")
        bonus = float(entry.get("item_find_bonus_percent", 0))
        raw_multiplier = entry.get("currency_stack_multiplier")
        multiplier = None if raw_multiplier is None else float(raw_multiplier)
        if not 0 <= bonus <= 10000 or (multiplier is not None and not 0 <= multiplier <= 10000):
            raise ValueError("difficulty drop values must be between 0 and 10000")
        defaults["difficulty"][str(tier)] = {
            "item_find_bonus_percent": bonus,
            "currency_stack_multiplier": multiplier,
            "rarity_weights": _parse_rarity_weights(entry, tier),
        }
    regions = raw.get("region_drops", {})
    if not isinstance(regions, dict):
        raise ValueError("region_drops must be an object")
    clean_regions = {}
    for region, entries in regions.items():
        region = str(region).strip()
        if not region or len(region) > 100 or not isinstance(entries, list):
            raise ValueError("each region must have a name and a list of item drops")
        clean = []
        seen = set()
        for entry in entries:
            if not isinstance(entry, dict):
                raise ValueError("region drops must be objects")
            template = str(entry.get("template_id", "")).strip()
            chance = float(entry.get("chance_percent", 1))
            if not template or len(template) > 200 or not 0 <= chance <= 100:
                raise ValueError("item drops need a template and chance from 0 to 100")
            if template in seen:
                raise ValueError(f"duplicate item {template!r} in region {region!r}")
            seen.add(template)
            clean.append({
                "template_id": template,
                "chance_percent": chance,
                "enabled": bool(entry.get("enabled", True)),
            })
        clean_regions[region] = clean
    defaults["region_drops"] = clean_regions
    defaults["boss_drops"] = _parse_boss_drops(raw.get("boss_drops"))
    defaults["rank_guaranteed_drops"] = _parse_rank_guaranteed_drops(
        raw.get("rank_guaranteed_drops")
    )
    defaults["template_guaranteed_drops"] = _parse_template_guaranteed_drops(
        raw.get("template_guaranteed_drops")
    )
    defaults["template_chance_drops"] = _parse_template_chance_drops(
        raw.get("template_chance_drops")
    )
    population = raw.get("elite_population", {})
    if not isinstance(population, dict):
        raise ValueError("elite_population must be an object")
    for name in defaults["elite_population"]:
        if name in population:
            value = int(population[name])
            if not 0 <= value <= 100:
                raise ValueError("elite population settings must be between 0 and 100")
            defaults["elite_population"][name] = value
    defaults["gem_drops"] = _parse_gem_drops(raw.get("gem_drops"))
    return defaults


def difficulty_loot_settings(difficulty: int, path: str | Path = DEFAULT_MONSTER_LOOT_CONFIG_PATH) -> dict:
    tier = max(0, min(10, int(difficulty)))
    return read_monster_loot_config(path)["difficulty"][str(tier)]


def map_region(static_database_path: str | Path, map_id: str) -> str:
    """Get the authored region for a map access ID or physical map template."""
    db = None
    try:
        db = sqlite3.connect(f"file:{Path(static_database_path).resolve().as_posix()}?mode=ro", uri=True)
        columns = {row[1] for row in db.execute("PRAGMA table_info(_Template_MapConfig)")}
        if not {"Id", "MapTemplate", "Region"}.issubset(columns):
            return ""
        row = db.execute(
            "SELECT Region FROM _Template_MapConfig WHERE Id=? OR MapTemplate=? "
            "ORDER BY CASE WHEN Id=? THEN 0 ELSE 1 END LIMIT 1",
            (str(map_id), str(map_id), str(map_id)),
        ).fetchone()
        if row and row[0]:
            return str(row[0])
        override = MAP_REGION_OVERRIDES.get(str(map_id).strip().casefold())
        if override:
            return override
        # Fallback partial matching if map_id has suffixes/prefixes or variations
        clean_id = str(map_id).strip()
        if clean_id:
            row = db.execute(
                "SELECT Region FROM _Template_MapConfig WHERE Id LIKE ? OR MapTemplate LIKE ? "
                "ORDER BY CASE WHEN Id=? THEN 0 ELSE 1 END LIMIT 1",
                (f"%{clean_id}%", f"%{clean_id}%", clean_id),
            ).fetchone()
            if row and row[0]:
                return str(row[0])
        return ""
    except sqlite3.Error:
        return ""
    finally:
        if db is not None:
            db.close()



PW_REGION_ALIASES = {
    "pw_grimmag": "parallel_world_grimmag",
    "parallel_world_grimmag": "pw_grimmag",
    "grimmag": "parallel_world_grimmag",
    "pw_arachna": "parallel_world_arachna",
    "parallel_world_arachna": "pw_arachna",
    "arachna": "parallel_world_arachna",
    "pw_heredur": "parallel_world_heredur",
    "parallel_world_heredur": "pw_heredur",
    "heredur": "parallel_world_heredur",
    "pw_bearach": "parallel_world_bearach",
    "parallel_world_bearach": "pw_bearach",
    "bearach": "parallel_world_bearach",
    "pw_khalys": "parallel_world_khalys",
    "parallel_world_khalys": "pw_khalys",
    "khalys": "parallel_world_khalys",
    "pw_herald": "parallel_world_herald",
    "parallel_world_herald": "pw_herald",
    "herald": "parallel_world_herald",
    "herold": "parallel_world_herald",
    "pw_sigrismarr": "parallel_world_sigrismarr",
    "parallel_world_sigrismarr": "pw_sigrismarr",
    "sigrismarr": "parallel_world_sigrismarr",
    "pw_medusa": "parallel_world_medusa",
    "parallel_world_medusa": "pw_medusa",
    "medusa": "parallel_world_medusa",
    "pw_mortis": "schattenmeer",
    "parallel_world_mortis": "schattenmeer",
    "mortis": "schattenmeer",
    "schattenmeer": "pw_mortis",
    "parallel_world": "parallel_world_grimmag",
}


@lru_cache(maxsize=8)
def _region_equipment_cached(path: str, modified_ns: int, size: int) -> dict[str, list[dict]]:
    del modified_ns, size
    result: dict[str, list[dict]] = {}
    with sqlite3.connect(f"file:{Path(path).as_posix()}?mode=ro", uri=True) as db:
        db.row_factory = sqlite3.Row
        rows = db.execute(
            "SELECT Id, Name, DefaultRarity, Region, ItemCategory, CharClass, "
            "RequiredLevel, MinDropLevel, MaxDropLevel, SlotType "
            "FROM _Template_Item WHERE DefaultRarity IN ('Unique','Set') "
            "AND SlotType<>'' AND ItemCategory IN ('Absorber','Armor','Book',"
            "'DefenseBackitem','DefenseQuiver','Jewelry',"
            "'OffenseBackitem','OffenseQuiver','OffenseShield','Orb','Shield',"
            "'SmallWeapon','Weapon','WeaponModifier','Wrench') "
            "AND COALESCE(Obsolete,0)=0 AND COALESCE(OnlyActiveDuringEvent,0)=0 "
            "ORDER BY Region, Id"
        ).fetchall()
        by_id = {str(r["Id"]): dict(r) for r in rows}
        region_dict: dict[str, dict[str, dict]] = {}
        for item in by_id.values():
            for region in {token.strip().casefold() for token in str(item["Region"] or "").split(";") if token.strip()}:
                region_dict.setdefault(region, {})[item["Id"]] = item
                alias = PW_REGION_ALIASES.get(region)
                if alias:
                    region_dict.setdefault(alias, {})[item["Id"]] = item

        columns = {row[1] for row in db.execute("PRAGMA table_info(_Template_MapConfig)")}
        if {"Id", "MapTemplate", "Region", "RewardItems"}.issubset(columns):
            map_rows = db.execute(
                "SELECT Id, MapTemplate, Region, RewardItems FROM _Template_MapConfig "
                "WHERE COALESCE(RewardItems,'')<>''"
            ).fetchall()
            for m in map_rows:
                reg = str(m["Region"] or "").strip().casefold()
                map_key = str(m["Id"] or "").strip().casefold()
                tmpl_key = str(m["MapTemplate"] or "").strip().casefold()
                for token in str(m["RewardItems"] or "").split(";"):
                    token = token.strip()
                    if not token:
                        continue
                    base = token.split(":")[0].strip()
                    if "|" in base:
                        for part in base.split(","):
                            _, _, item_id = part.partition("|")
                            item_id = item_id.strip()
                            item = by_id.get(item_id)
                            if item is not None:
                                if reg:
                                    region_dict.setdefault(reg, {})[item_id] = item
                                    alias = PW_REGION_ALIASES.get(reg)
                                    if alias:
                                        region_dict.setdefault(alias, {})[item_id] = item
                                if map_key:
                                    region_dict.setdefault(map_key, {})[item_id] = item
                                if tmpl_key:
                                    region_dict.setdefault(tmpl_key, {})[item_id] = item
                    else:
                        item_id = base
                        item = by_id.get(item_id)
                        if item is not None:
                            if reg:
                                region_dict.setdefault(reg, {})[item_id] = item
                                alias = PW_REGION_ALIASES.get(reg)
                                if alias:
                                    region_dict.setdefault(alias, {})[item_id] = item
                            if map_key:
                                region_dict.setdefault(map_key, {})[item_id] = item
                            if tmpl_key:
                                region_dict.setdefault(tmpl_key, {})[item_id] = item

        for reg_key, items_map in region_dict.items():
            result[reg_key] = sorted(items_map.values(), key=lambda x: str(x["Id"]))
    return result


def region_equipment(static_database_path: str | Path, region: str) -> list[dict]:
    path = Path(static_database_path).resolve()
    stat = path.stat()
    return list(_region_equipment_cached(str(path), stat.st_mtime_ns, stat.st_size).get(str(region).casefold(), ()))


def configured_boss_drops(static_database_path: str | Path, map_id: str,
                          config_path: str | Path = DEFAULT_MONSTER_LOOT_CONFIG_PATH,
                          *, class_name: str = "", item_level: int = 60) -> tuple[tuple[str, float], ...]:
    region = map_region(static_database_path, map_id)
    if not region and not map_id:
        return ()
    config = read_monster_loot_config(config_path)
    config_region_drops = config["region_drops"]
    default_chance = float(config.get("boss_drops", {}).get("default_chance_percent", 15.0))
    entries = None
    if region:
        entries = config_region_drops.get(region, None)
        if entries is None:
            alias = PW_REGION_ALIASES.get(region.casefold())
            if alias:
                entries = config_region_drops.get(alias, None)
    if entries is None and map_id:
        entries = config_region_drops.get(map_id, None)
    use_pool_default = entries is None

    candidates_dict = {}
    if region:
        for it in region_equipment(static_database_path, region):
            candidates_dict[it["Id"]] = it
        alias = PW_REGION_ALIASES.get(region.casefold())
        if alias:
            for it in region_equipment(static_database_path, alias):
                candidates_dict[it["Id"]] = it
    if map_id:
        for it in region_equipment(static_database_path, map_id):
            candidates_dict[it["Id"]] = it
    candidates = list(candidates_dict.values())

    by_id = {str(row["Id"]): row for row in candidates}
    if entries is None:
        entries = [
            {"template_id": row["Id"], "chance_percent": default_chance, "enabled": True}
            for row in candidates
        ]
    class_aliases = {
        "dragonknight": {"dragonknight", "warrior"},
        "warrior": {"dragonknight", "warrior"},
        "spellweaver": {"spellweaver", "mage"},
        "mage": {"spellweaver", "mage"},
        "ranger": {"ranger"},
        "steammechanicus": {"steammechanicus", "dwarf"},
        "dwarf": {"steammechanicus", "dwarf"},
    }.get(str(class_name).casefold(), {str(class_name).casefold()})
    eligible = []
    for entry in entries:
        if not entry.get("enabled", True):
            continue
        # Christmas boss pieces use their dedicated rolls in event_loot.
        # The generic boss pool can force a unique when every roll misses.
        if str(entry.get("template_id", "")).casefold().endswith(
            CHRISTMAS_BIG_PAWS_EXCLUSIVE_SUFFIXES
        ):
            continue
        item = by_id.get(str(entry.get("template_id", "")))
        if item is None:
            continue
        item_class = str(item.get("CharClass") or "").casefold()
        if item_class and item_class not in class_aliases:
            continue
        if int(item.get("MinDropLevel") or 1) > int(item_level):
            continue
        eligible.append(entry)

    # The global default is one chance for the boss's eligible pool. Split
    # that chance across its items so adding more eligible uniques does not
    # make an unchecked "Guaranteed unique" rule effectively guaranteed.
    default_item_chance = None
    if use_pool_default and eligible:
        pool_chance = max(0.0, min(1.0, default_chance / 100.0))
        default_item_chance = 1.0 - (1.0 - pool_chance) ** (1.0 / len(eligible))
    return tuple(
        (
            str(entry["template_id"]),
            default_item_chance if default_item_chance is not None else max(
                0.0,
                min(1.0, float(entry.get("chance_percent", 0)) / 100.0),
            ),
        )
        for entry in eligible
    )


def roll_fullmoon_vargulf_wolf_slayer_drop(
        static_database_path: str | Path, *, class_name: str,
        item_level: int, rng) -> str | None:
    """Roll one level-eligible Wolf Slayer item for a Vargulf kill.

    The ``fullmoonVargulf`` equipment region contains the class-specific
    Full Moon/Wolf Slayer set pieces. Their item level and crafting tier are
    applied later by the normal world-loot serializer from the boss level and
    map difficulty.
    """

    class_aliases = {
        "dragonknight": {"dragonknight", "warrior"},
        "warrior": {"dragonknight", "warrior"},
        "spellweaver": {"spellweaver", "mage"},
        "mage": {"spellweaver", "mage"},
        "ranger": {"ranger"},
        "steammechanicus": {"steammechanicus", "dwarf"},
        "dwarf": {"steammechanicus", "dwarf"},
    }.get(str(class_name).casefold(), {str(class_name).casefold()})
    candidates = tuple(
        str(item["Id"])
        for item in region_equipment(
            static_database_path, "fullmoonVargulf",
        )
        if (
            str(item.get("CharClass") or "").casefold() in class_aliases
            and int(item.get("MinDropLevel") or 1) <= max(1, int(item_level))
        )
    )
    if (
        not candidates
        or rng.random() >= FULL_MOON_VARGULF_WOLF_SLAYER_CHANCE
    ):
        return None
    return str(rng.choice(candidates))


REGION_DISPLAY_NAMES = {
    "Parallel_World_grimmag": "Ara Dünya: Grimmag (pw003 - Grimmagstone)",
    "Parallel_World_arachna": "Ara Dünya: Arachna (pw006 - Caverns of Loxley)",
    "Parallel_World_heredur": "Ara Dünya: Heredur (pw009 - Crypt)",
    "Parallel_World_bearach": "Ara Dünya: Bearach (pw012 - Wild Forest)",
    "Parallel_World_khalys": "Ara Dünya: Khalys (pw015 - Stonekeep)",
    "Parallel_World_herald": "Ara Dünya: Herold (pw018 - Teleportarium)",
    "Parallel_World_sigrismarr": "Ara Dünya: Sigrismarr (pw021 - Iron Forest)",
    "Parallel_World_medusa": "Ara Dünya: Medusa (pw024 - Ocean of Bones)",
    "Schattenmeer": "Ara Dünya: Mortis (pw102 - Schattenmeer)",
    "Parallel_World": "Ara Dünya: Genel (Parallel World)",
    "Duria": "Bölge: Duria (Kingshill)",
    "Duria_01": "Bölge: Duria I",
    "Duria_02": "Bölge: Duria II",
    "Teganswall": "Bölge: Teganswall",
    "Norselands": "Bölge: Norselands (Jarlshofn)",
    "Atlantis": "Bölge: Atlantis (Ashraya)",
    "Myrdosch": "Bölge: Myrdosch (Andrakasch)",
    "lortac": "Bölge: Lor'Tac (Yaltepetl)",
    "lortac_01": "Bölge: Lor'Tac I",
    "qaizah": "Bölge: Qaizah (Hiraja)",
    "balor": "Boss: Balor",
    "destructor": "Boss: Destructor",
    "gorga": "Boss: Gorga",
    "nefertari": "Boss: Nefertari",
    "asar": "Boss: Asar",
    "sharr_kharab": "Boss: Sharr Kharab",
    "Halloween": "Etkinlik: Cadılar Bayramı",
    "fullmoon": "Etkinlik: Dolunay",
}


def cms_region_catalog(static_database_path: str | Path) -> list[dict]:
    """Expose matching region equipment for the CMS drop editor."""
    with sqlite3.connect(f"file:{Path(static_database_path).resolve().as_posix()}?mode=ro", uri=True) as db:
        regions = [str(row[0]) for row in db.execute(
            "SELECT DISTINCT Region FROM _Template_MapConfig WHERE COALESCE(Region,'')<>'' ORDER BY Region"
        )]
    result = []
    for region in regions:
        items = region_equipment(static_database_path, region)
        if not items:
            alias = PW_REGION_ALIASES.get(region.casefold())
            if alias:
                items = region_equipment(static_database_path, alias)
        if items:
            display_name = REGION_DISPLAY_NAMES.get(region, region)
            result.append({
                "region": region,
                "display_name": display_name,
                "items": items,
            })
    def _sort_key(entry):
        reg = entry["region"]
        if "parallel" in reg.lower() or reg == "Schattenmeer":
            return (0, entry["display_name"])
        elif reg in {"balor", "destructor", "gorga", "nefertari", "asar", "sharr_kharab"}:
            return (1, entry["display_name"])
        return (2, entry["display_name"])
    result.sort(key=_sort_key)
    return result
