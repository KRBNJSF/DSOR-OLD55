"""Database-owned R225 map-access selection and monster difficulty state."""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path
import re
import sqlite3
from dso_server.persistence import static_schema_compat as compat
from dso_server.runtime.player_level import PLAYER_LEVEL_CAP
from dso_server.gameplay.parallel_world_rewards import is_parallel_world_map


# Non-Parallel-World R225 selectors stop at difficulty 6. The extracted R225
# MapConfig already authors Parallel World accesses through difficulty 10
# (Infernal VII), and DifficultyFactors contains matching rows 0–10.
RELEASE225_MAX_MAP_DIFFICULTY = 6
RELEASE225_MAX_PARALLEL_WORLD_DIFFICULTY = 10

# Elemental Secret Lairs share one physical scene per element. The scene
# authors every variant behind map-local ``ed_*`` EventSets, but the client
# only activates those sets when the matching global events are published.
# The logical access row (event/PW/scaling route plus boss) is the only
# server-side source for that selection.
SECRET_LAIR_MAP_IDS = frozenset({
    "i0001_andermagic_small_dun", "i0002_andermagic_big_dun",
    "i0003_fire_small_dun", "i0004_fire_big_dun",
    "i0005_ice_small_dun", "i0006_ice_big_dun",
    "i0007_lightning_small_dun", "i0008_lightning_big_dun",
    "i0009_physical_small_dun", "i0010_physical_big_dun",
    "i0011_poison_small_dun", "i0012_poison_big_dun",
})
_SECRET_LAIR_ROUTE_RE = re.compile(r"(?:^|_)(event|pw|scale)_")
# Boss names with an authored ``ed_e_bos_<boss>_spawn`` EventSet. The access
# rows also offer Khalys, but no lair scene authors that spawn flag (i0002
# lists the other nine), so naming it would only add an inert flag.
_SECRET_LAIR_BOSS_FLAGS = frozenset({
    "arachna", "asar", "bearach", "bloodmage", "heredur", "karabossa",
    "magotina", "medusa", "nefertari",
})
# Authored platform/wave event counts in the lair scenes: normal 4x10,
# scaling 6x10, event 8x10 and PW 12x10 (verified against every scene's
# _Instance_EventSets rows). Unknown flags are harmless: the client only
# materializes rows whose EventSet names match its scene.
_SECRET_LAIR_WAVE_COUNTS = {
    "normal_01": (4, 10),
    "scaling": (6, 10),
    "event": (8, 10),
    "pw": (12, 10),
}
# Access-group channel spelling -> authored wave variant.
_SECRET_LAIR_WAVE_VARIANTS = {
    "pw": "pw",
    "event": "event",
    "scale": "scaling",
}


def is_secret_lair_access(access) -> bool:
    """Whether an access selection targets an elemental Secret Lair scene."""

    if access is None:
        return False
    if str(getattr(access, "physical_map_id", "")).casefold() in SECRET_LAIR_MAP_IDS:
        return True
    request = str(getattr(access, "request_map_id", "")).casefold()
    return any(
        request.startswith(f"{map_id}_") for map_id in SECRET_LAIR_MAP_IDS
    )


def secret_lair_obstacle_id(access) -> str | None:
    """Return the authored hidden-barrier ID for a Secret Lair access.

    The elemental scenes drop the ``_dun`` suffix when they name the obstacle
    (``i0006_ice_big_dun`` -> ``i0006_ice_big_obstacle``). Sending the wrong ID
    leaves the client's cached collision state untouched, which is why a
    character could walk through the barrier that the scene visually showed.
    """

    if not is_secret_lair_access(access):
        return None
    map_id = str(getattr(access, "physical_map_id", "")).casefold()
    if not map_id:
        request = str(getattr(access, "request_map_id", "")).casefold()
        map_id = next(
            (known for known in SECRET_LAIR_MAP_IDS if request.startswith(known)),
            "",
        )
    if not map_id:
        return None
    return f"{map_id.removesuffix('_dun')}_obstacle"


def secret_lair_obstacle_state(access) -> int | None:
    """Collision state for the Secret Lair hidden barrier.

    State 2 is the client's open state (the same value used by quest gates);
    state 0 restores the authored closed barrier.
    """

    if not is_secret_lair_access(access):
        return None
    group = str(getattr(access, "access_group_id", "")).casefold()
    return 2 if re.search(r"(?:^|_)pw_", group) else 0


def secret_lair_event_flags(access) -> frozenset[str]:
    """Select the authored ``ed_*`` flags for one Secret Lair run.

    The access row distinguishes the event (Normal..Fatal), PW (Infernal..)
    and scaling (small lair) variants. Activating the whole variant's wave
    flags populates every room the run can reach; the authored hidden barrier
    stays closed unless the PW entry flags are active. A small scene's
    scaling EventSets read both the ``scaling`` and the plain ``_01`` normal
    waves, so a normal route above difficulty 0 enables both families.
    """

    if not is_secret_lair_access(access):
        return frozenset()
    group = str(getattr(access, "access_group_id", "")).casefold()
    physical = str(getattr(access, "physical_map_id", "")).casefold()
    try:
        difficulty = int(getattr(access, "map_difficulty", 0) or 0)
    except (TypeError, ValueError):
        difficulty = 0
    match = _SECRET_LAIR_ROUTE_RE.search(group)
    route = match.group(1) if match else "normal"
    big = "_big_dun" in physical
    flags = set()

    if big:
        if route == "pw":
            flags.update(("ed_big_pw_entry_03", "ed_big_pw_entry_04"))
        else:
            flags.update(("ed_big_event_entry_01", "ed_big_event_entry_02"))
            flags.add("ed_big_event_entry_boss_bonus_event")
        for boss in _SECRET_LAIR_BOSS_FLAGS:
            if re.search(rf"(?:^|_){boss}(?:_|$)", group):
                flags.add(f"ed_e_bos_{boss}_spawn")
    elif route == "scale" or difficulty > 0:
        flags.update(("ed_scaling", "ed_small_scaling_entry_03"))
    else:
        flags.update(("ed_small_normal_entry_01", "ed_small_normal_entry_02"))

    # The access group spells the scaling channel ``_scale_`` while the scenes
    # author their wave EventSets as ``..._scaling``; without this mapping a
    # scaling run enabled the plain 4x10 normal waves and left platforms 5-6
    # empty.
    wave_variant = (
        _SECRET_LAIR_WAVE_VARIANTS.get(route)
        or ("normal_01" if not big else "event")
    )
    platforms, waves = _SECRET_LAIR_WAVE_COUNTS[wave_variant]
    for platform in range(1, platforms + 1):
        for wave in range(1, waves + 1):
            flags.add(
                f"ed_platform_{platform:02d}_wave_{wave:02d}_{wave_variant}"
            )
    # The scaling variant only exists in the small scenes. Their scaling
    # EventSets also consume the plain ``..._01`` normal waves, so a scaling
    # route that reached difficulty 1+ without the ``scale`` channel (authored
    # normal route) has to enable both families or the extra rooms stay
    # locked.
    if not big and route != "scale" and difficulty > 0:
        for platform in range(1, _SECRET_LAIR_WAVE_COUNTS["scaling"][0] + 1):
            for wave in range(1, _SECRET_LAIR_WAVE_COUNTS["scaling"][1] + 1):
                flags.add(f"ed_platform_{platform:02d}_wave_{wave:02d}_scaling")
    return frozenset(flags)


@dataclass(frozen=True)
class MapAccessSelection:
    request_map_id: str
    physical_map_id: str
    access_group_id: str
    map_difficulty: int
    scaling_difficulty: int
    monster_level: int | None

    @property
    def monster_scaling_difficulty(self) -> int:
        """Difficulty-factor row used by authoritative monster stats.

        Access-group travel encodes the selected tier in ``map_difficulty``
        (for example Bloodshed is 8), while slider-based encounters encode it
        in ``scaling_difficulty``.  Both select the same database factor curve;
        ignoring either value silently reduced those monsters to factor 0.
        """

        return max(0, int(self.map_difficulty), int(self.scaling_difficulty))

    @property
    def event_set_flags(self) -> frozenset[str]:
        '''EventSet resource names selected by this logical map route.'''

        return frozenset({
            str(self.access_group_id).casefold(),
            *secret_lair_event_flags(self),
        })


def _open_read_only(path: str | Path) -> sqlite3.Connection:
    path = Path(path)
    return sqlite3.connect(f"file:{path}?mode=ro", uri=True)


def is_concrete_map_access(
    static_database_path: str | Path,
    request_map_id: str,
) -> bool:
    """Return whether the client-supplied ID names an access row directly.

    ``resolve_map_access`` can normalize a concrete heroic difficulty-zero
    row to the first positive difficulty. Callers validating the wire ID must
    distinguish that normalization from a template ID that is not an access.
    """

    with _open_read_only(static_database_path) as database:
        return database.execute(
            "SELECT 1 FROM _Template_MapConfig WHERE Id=? LIMIT 1",
            (str(request_map_id),),
        ).fetchone() is not None


def _physical_map_for_access_group(
    database: sqlite3.Connection,
    access_group_id: str,
) -> str:
    '''Resolve a logical access group to its shared physical map assets.'''

    selected = compat.projection(
        database, compat.MAP_CONFIG_TABLE, ("MapTemplate", "AccessGroup")
    )
    row = database.execute(
        f"SELECT MapTemplate FROM (SELECT {selected} FROM {compat.MAP_CONFIG_TABLE}) "
        "WHERE AccessGroup=? LIMIT 1",
        (str(access_group_id),),
    ).fetchone()
    return str(row[0]) if row is not None else str(access_group_id)


def map_teleport_access_group_override(
    static_database_path: str | Path,
    map_id: str,
) -> str:
    """Return the access group exposed by a map's teleport access window."""

    with _open_read_only(static_database_path) as database:
        table = compat.MAP_CONFIG_TABLE
        selected = compat.projection(
            database,
            table,
            ("TeleportAccessGroupOverride", "MapTemplate", "AccessGroup"),
        )
        row = database.execute(
            f"SELECT COALESCE(TeleportAccessGroupOverride, '') "
            f"FROM (SELECT {selected} FROM {table}) "
            "WHERE MapTemplate=? OR AccessGroup=? "
            "ORDER BY CASE WHEN MapTemplate=? THEN 0 ELSE 1 END LIMIT 1",
            (str(map_id), str(map_id), str(map_id)),
        ).fetchone()
    return str(row[0] or "") if row is not None else ""


def _resolve_map_config_access(
    database: sqlite3.Connection,
    request_map_id: str,
    *,
    player_level: int,
    scaling_difficulty: int,
) -> MapAccessSelection:
    """Resolve an R225 route using only the legacy MapConfig row model."""

    columns = compat.columns(database, compat.MAP_CONFIG_TABLE)
    if not columns:
        raise ValueError("release225_13 requires _Template_MapConfig")
    wanted = (
        "Id", "MapTemplate", "AccessGroup", "Difficulty", "MapType",
        "MonsterScaleLevel", "LevelRangeMin", "LevelRangeMax",
        "Region", "ItemDropLevelContext",
    )
    selected = compat.projection(database, compat.MAP_CONFIG_TABLE, wanted)
    row = database.execute(
        f"SELECT {selected} FROM _Template_MapConfig "
        "WHERE Id=? ORDER BY rowid LIMIT 1",
        (request_map_id,),
    ).fetchone()
    if row is None:
        # A bare map template means its default access. MapConfig varies by
        # difficulty, so choose the lowest supported row rather than an
        # arbitrary access row.
        row = database.execute(
            f"SELECT {selected} FROM _Template_MapConfig "
            "WHERE MapTemplate=? "
            "ORDER BY CASE WHEN CAST(Difficulty AS INTEGER)=0 THEN 0 ELSE 1 END, "
            "CAST(Difficulty AS INTEGER), Id LIMIT 1",
            (request_map_id,),
        ).fetchone()
    if row is None:
        raise ValueError(f"unknown R225 map access {request_map_id!r}")

    (
        access_id, physical_map_id, authored_access_group, raw_difficulty,
        raw_map_type, raw_scale_level, raw_level_min, raw_level_max,
        raw_region, raw_item_drop_level_context,
    ) = row
    difficulty = int(raw_difficulty or 0)
    map_type = str(raw_map_type or "").casefold()
    parallel_world = is_parallel_world_map(
        str(access_id), str(physical_map_id), str(authored_access_group),
    )
    # Elemental lairs are authored as one scene per element whose event,
    # scaling and PW routes all run through difficulty 10. The R225 cap of 6
    # applies to the ordinary standard/heroic routes only, which is why the
    # deeper lair rows used to be rejected before their scene flags could be
    # resolved.
    if str(physical_map_id).casefold() in SECRET_LAIR_MAP_IDS:
        parallel_world = True
    max_difficulty = (
        RELEASE225_MAX_PARALLEL_WORLD_DIFFICULTY
        if parallel_world else RELEASE225_MAX_MAP_DIFFICULTY
    )
    if (
        map_type in {"standard", "heroic"}
        and difficulty > max_difficulty
    ):
        raise ValueError(
            f"R225 supports map difficulties through {max_difficulty} "
            f"for this route; access {access_id!r} "
            f"requests difficulty {difficulty}"
        )

    factor_difficulty = max(difficulty, scaling_difficulty)
    if database.execute(
        "SELECT 1 FROM _Template_DifficultyFactors "
        "WHERE CAST(Id AS INTEGER)=? LIMIT 1",
        (factor_difficulty,),
    ).fetchone() is None:
        raise ValueError(f"unknown R225 difficulty factor {factor_difficulty}")

    level = None
    if int(raw_scale_level or 0):
        region = str(raw_region or "").casefold()
        item_drop_level_context = str(
            raw_item_drop_level_context or ""
        ).casefold()
        is_secret_lair = region.startswith("secretlair")
        if is_secret_lair:
            # Secret-lair MapConfig rows use 1..1 as a placeholder range.
            # Their actual monster level is described by
            # ItemDropLevelContext/MonsterScaleLevel: Player entries scale
            # with this character, while boss-specific base entries use the
            # authored fixed MonsterScaleLevel.
            if item_drop_level_context == "player" or int(raw_scale_level) == 1:
                level = min(
                    PLAYER_LEVEL_CAP, max(1, int(player_level)),
                )
            else:
                level = max(1, int(raw_scale_level))
        else:
            level_min = max(1, int(raw_level_min or 1))
            level_max = int(raw_level_max or player_level)
            level = max(level_min, min(level_max, int(player_level)))

    physical_map_id = str(physical_map_id or access_id)
    access_group_id = str(authored_access_group or physical_map_id)
    return MapAccessSelection(
        str(access_id), physical_map_id, access_group_id, difficulty,
        scaling_difficulty, level,
    )


def resolve_map_access(
    static_database_path: str | Path,
    request_map_id: str,
    *,
    player_level: int,
    scaling_difficulty: int = 0,
) -> MapAccessSelection:
    """Resolve a client travel choice to a physical map and monster level."""

    request_map_id = str(request_map_id).strip()
    if not request_map_id:
        raise ValueError("map access id cannot be empty")
    scaling_difficulty = int(scaling_difficulty)
    if scaling_difficulty < 0:
        raise ValueError("scaling difficulty cannot be negative")
    parallel_world = is_parallel_world_map(request_map_id)
    if (
        scaling_difficulty > RELEASE225_MAX_MAP_DIFFICULTY and (not parallel_world)
    ):
        raise ValueError(
            f"R225 supports scaling difficulties through "
            f"{RELEASE225_MAX_MAP_DIFFICULTY}; received {scaling_difficulty}"
        )
    if (
        parallel_world and scaling_difficulty > RELEASE225_MAX_PARALLEL_WORLD_DIFFICULTY
    ):
        raise ValueError(
            f"R225 Parallel World supports scaling difficulties through "
            f"{RELEASE225_MAX_PARALLEL_WORLD_DIFFICULTY}; "
            f"received {scaling_difficulty}"
        )

    with _open_read_only(static_database_path) as database:
        return _resolve_map_config_access(
            database,
            request_map_id,
            player_level=player_level,
            scaling_difficulty=scaling_difficulty,
        )


@dataclass(frozen=True)
class MapEntryKey:
    """One authored item the player must carry to enter a map access row."""

    template_id: str
    amount: int


def _parse_entry_key_tokens(
    key_id: str,
    teleport_key_id: str,
    *,
    active_event_ids: frozenset[str],
) -> tuple[MapEntryKey, ...]:
    """Merge ``item[:amount[:event]]`` tokens, keeping the largest amount.

    ``TeleportKeyId`` repeats the difficulty keys already listed in ``KeyId``
    next to the travel-item cost; merging by template avoids charging twice.
    A token gated by ``<event>`` is skipped while the corresponding
    ``<event without _key>_no_key`` event is active (R225's key-free Hell
    difficulties).
    """

    merged: dict[str, int] = {}
    for raw in (key_id, teleport_key_id):
        for token in str(raw or "").split(";"):
            fields = [field.strip() for field in token.split(":")]
            template_id = fields[0]
            if not template_id:
                continue
            amount_text = fields[1] if len(fields) > 1 else ""
            amount = int(amount_text) if amount_text.isdecimal() else 1
            if amount <= 0:
                continue
            event_id = fields[2].casefold() if len(fields) > 2 else ""
            if event_id.endswith("_key") and (
                event_id[:-len("_key")] + "_no_key"
            ) in active_event_ids:
                continue
            merged[template_id] = max(merged.get(template_id, 0), amount)
    return tuple(
        MapEntryKey(template_id, merged[template_id])
        for template_id in sorted(merged)
    )


def map_entry_requirements(
    static_database_path: str | Path,
    access: MapAccessSelection | str,
    *,
    include_teleport: bool = False,
    active_event_ids: Iterable[str] = (),
) -> tuple[MapEntryKey, ...]:
    """Return the items an entry into ``access`` consumes.

    ``KeyId`` is the entry cost for the selected MapConfig row.  A bare
    template row (for example ``a0506_boss``) keeps its per-difficulty keys on
    the sibling rows, so the selected scaling difficulty selects that row.
    """

    request_map_id = (
        access.request_map_id
        if isinstance(access, MapAccessSelection)
        else str(access)
    )
    scaling_difficulty = (
        max(0, int(access.scaling_difficulty))
        if isinstance(access, MapAccessSelection)
        else 0
    )
    with _open_read_only(static_database_path) as database:
        present = compat.columns(database, compat.MAP_CONFIG_TABLE)
        if "KeyId" not in present:
            return ()
        wanted = ("Id", "MapTemplate", "Difficulty", "KeyId", "TeleportKeyId")
        selected = compat.projection(database, compat.MAP_CONFIG_TABLE, wanted)
        row = database.execute(
            f"SELECT {selected} FROM {compat.MAP_CONFIG_TABLE} "
            "WHERE Id=? ORDER BY rowid LIMIT 1",
            (request_map_id,),
        ).fetchone()
        if row is None:
            row = database.execute(
                f"SELECT {selected} FROM {compat.MAP_CONFIG_TABLE} "
                "WHERE MapTemplate=? "
                "ORDER BY CASE WHEN CAST(Difficulty AS INTEGER)=0 THEN 0 ELSE 1 END, "
                "CAST(Difficulty AS INTEGER), Id LIMIT 1",
                (request_map_id,),
            ).fetchone()
        if row is None:
            return ()
        _row_id, map_template, raw_difficulty, key_id, teleport_key_id = row
        difficulty = int(raw_difficulty or 0)
        if scaling_difficulty > max(0, difficulty):
            tier = database.execute(
                f"SELECT {selected} FROM {compat.MAP_CONFIG_TABLE} "
                "WHERE MapTemplate=? AND CAST(Difficulty AS INTEGER)=? "
                "ORDER BY rowid LIMIT 1",
                (str(map_template), scaling_difficulty),
            ).fetchone()
            if tier is not None and (
                str(tier[3] or "").strip() or str(tier[4] or "").strip()
            ):
                key_id, teleport_key_id = tier[3], tier[4]
    return _parse_entry_key_tokens(
        str(key_id or ""),
        str(teleport_key_id or "") if include_teleport else "",
        active_event_ids=frozenset(
            str(event_id).casefold() for event_id in active_event_ids
        ),
    )
