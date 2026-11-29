"""Bosses keep authored locations while density areas populate their support."""
from collections import Counter
from dataclasses import replace
import sqlite3
import struct
import threading
from types import SimpleNamespace

import pytest

from dso_server.gameplay import event_spawn_areas, local_monster_state as population
from dso_server.gameplay.boss_encounter_policy import (
    _is_concrete_boss,
    is_boss_rank,
    resolve_boss_template_id,
    select_boss_spawn_rows,
)
from dso_server.gameplay.local_map_state import map_database_path
from dso_server.gameplay.map_event_state import (
    GatedSpawnRow,
    MapEventRuntime,
    load_map_event_content,
    load_map_signal_catalog,
)
from dso_server.gameplay.pathengine_navigation import NavigationError
from dso_server.paths import DEFAULT_STATIC_DB_PATH as DATABASE
from dso_server.protocol.gameplay_protocol import NewMonsterServerCommand
from dso_server.services import map_events as map_event_service
from dso_server.services.map_events import (
    _co_located_live_boss_actor_ids,
    _deduplicate_overlapping_boss_spawn_rows,
)


KINGS = "a0702_kingscity_past_dun"
SARGON = "a0702_dun_boss_sargon_shadow"
SUPPORT = "reactivation_normal_minispider_01"
STAGING = "a0005_champion_grimmag_01_spawner"
EVENT_CASES = (
    ("e_chr_challenge_dun_01", "e_chr_2015_boss_krampus_challenge_01"),
    ("e_chr_challenge_dun_02", "e_chr_2015_boss_krampus_challenge_02"),
    ("e_chr_challenge_dun_03", "e_chr_2015_boss_krampus_challenge_03"),
    ("e_b1205_dun_chr_2025_01", "e_chr_boss_big_paws_mom"),
    ("e_dra_03_2025_dun_01", "dra_03_boss_dragan_2025"),
)
PARALLEL_WORLD_BOSSES = (
    ("pw003_grimmag_01_boss", "boss_grimmag"),
    ("pw006_arachna_01_boss", "boss_arachna"),
    ("pw009_heredur_01_boss", "boss_heredur"),
    ("pw012_bearach_01_boss", "boss_bearach"),
    ("pw015_khalys_boss_01", "boss_khalys"),
    ("pw018_herold_01_boss", "boss_herald"),
    ("pw021_sigrismarr_01_boss", "boss_sigrismarr"),
    ("pw024_medusa_01_boss", "boss_medusa"),
)


def actors(encounter):
    assert encounter is not None
    return tuple(c.value for c in encounter.spawn_batch.commands
                 if isinstance(c, NewMonsterServerCommand))


def authored_boss_position(map_id, template):
    with sqlite3.connect(map_database_path(DATABASE, map_id)) as db:
        rows = db.execute("SELECT Transform FROM _Instance_SpawnPoint WHERE NpcId=?",
                          (template,)).fetchall()
    assert len(rows) == 1
    return struct.unpack("<16f", rows[0][0])[12:15]


@pytest.mark.parametrize("difficulty", [0, 3, 8])
def test_kingscity_has_one_anchored_sargon_and_the_authored_support(difficulty):
    encounter = population.load_local_monster_encounter(
        DATABASE, KINGS, scaling_difficulty=difficulty,
        monster_level=100 if difficulty else None,
    )
    monsters = actors(encounter)
    counts = Counter(m.template_id for m in monsters)
    assert counts[SARGON] == 1
    with sqlite3.connect(map_database_path(DATABASE, KINGS)) as db:
        authored_guardians = db.execute(
            "SELECT COUNT(*) FROM _Instance_SpawnPoint WHERE NpcId=? "
            "AND COALESCE(AlliedToPlayer, 0)=0",
            ("reactivation_guardian_minispider_01",),
        ).fetchone()[0]
    assert counts["reactivation_guardian_minispider_01"] == authored_guardians
    boss = next(m for m in monsters if m.template_id == SARGON)
    assert boss.position == pytest.approx(authored_boss_position(KINGS, SARGON))
    for template in (SUPPORT, "reactivation_normal_beast_hound_01",
                     "reactivation_normal_skeleton_warrior_01",
                     "reactivation_normal_skeleton_archer_01"):
        assert counts[template] > 0
    with sqlite3.connect(map_database_path(DATABASE, KINGS)) as db:
        exclusions = [a for a in population._load_spawn_areas(db)
                      if not a.spawn_list_id]
    assert len(exclusions) == 2
    supporting = [m for m in monsters if m.template_id.startswith("reactivation_normal")]
    assert not any(a.contains(m.position) for a in exclusions for m in supporting)


@pytest.mark.parametrize("map_id,template", EVENT_CASES)
@pytest.mark.parametrize("difficulty", [0, 3])
def test_event_dungeons_do_not_repeat_their_fixed_boss(map_id, template, difficulty):
    if not map_database_path(DATABASE, map_id).is_file():
        pytest.skip("this map database is not included in the local content set")
    monsters = actors(population.load_local_monster_encounter(
        DATABASE, map_id, scaling_difficulty=difficulty,
    ))
    bosses = [m for m in monsters if is_boss_rank(m.rank)]
    assert [m.template_id for m in bosses] == [template]
    position = authored_boss_position(map_id, template)
    # Grounding can correct the authored height; the boss stays at the marker.
    assert bosses[0].position[0] == pytest.approx(position[0], abs=2.0)
    assert bosses[0].position[2] == pytest.approx(position[2], abs=2.0)
    assert len(monsters) > 1


@pytest.mark.parametrize("source", ["fallback", "map", "override"])
def test_density_pools_cannot_repeat_bosses_or_boss_staging_actors(monkeypatch, source):
    with sqlite3.connect(map_database_path(DATABASE, KINGS)) as db:
        area = next(a for a in population._load_spawn_areas(db) if a.spawn_list_id)
    candidates = (SARGON, STAGING, SUPPORT)
    monkeypatch.setattr(population, "_SPAWN_LIST_TEMPLATE_OVERRIDES",
                        {KINGS: {area.spawn_list_id: candidates}} if source == "override" else {})
    monkeypatch.setattr(population, "_load_map_monster_templates",
                        lambda *args: candidates if source == "map" else ())
    fallback = candidates if source == "fallback" else ()
    assert population._area_template_pool(DATABASE, KINGS, area, fallback) == (SUPPORT,)
    assert population._area_template_pool(
        DATABASE, KINGS, replace(area, spawn_list_id=""), candidates,
    ) == ()


def test_unreachable_fixed_points_do_not_clone_the_boss_in_replacement_population(monkeypatch):
    with sqlite3.connect(map_database_path(DATABASE, KINGS)) as db:
        positions = {struct.unpack("<16f", row[0])[12:15] for row in db.execute(
            "SELECT Transform FROM _Instance_SpawnPoint")}
    ground = population._grounded_spawn_position

    def reject_authored(navigation, terrain, position, **kwargs):
        if position in positions:
            raise NavigationError("authored point on a disconnected component")
        return ground(navigation, terrain, position, **kwargs)

    monkeypatch.setattr(population, "_grounded_spawn_position", reject_authored)
    encounter = population._load_dynamic_monster_encounter(
        DATABASE, KINGS, include_spawn_areas=False,
    )
    monsters = actors(encounter)
    assert encounter.fixed_monster_count == 0
    assert sum(m.template_id == SARGON for m in monsters) == 1
    assert len(monsters) > 1


@pytest.mark.parametrize("with_support", [False, True])
@pytest.mark.parametrize("spawn_list", ["normal_spawn", ""])
def test_scripted_density_selectors_exclude_bosses_and_spawners(monkeypatch, with_support, spawn_list):
    map_id, boss = EVENT_CASES[0]
    with sqlite3.connect(map_database_path(DATABASE, map_id)) as db:
        area = population._load_spawn_areas(db)[0]
    area = replace(area, event_set_row=1234, spawn_list_id=spawn_list)
    monkeypatch.setattr(event_spawn_areas, "_load_spawn_areas", lambda *a, **kw: (area,))
    selectors = (boss, STAGING) + ((SUPPORT,) if with_support else ())
    rule = SimpleNamespace(server_evaluated=True, events_running={"wave"},
                           maps=(), params=selectors)
    runtime = SimpleNamespace(
        map_id=map_id, event_set_actor_ids={}, scaling_difficulty=0,
        running_events=lambda: {"wave"},
        catalog=SimpleNamespace(rules_by_event_type={"monsterseliminated": (rule,)}),
    )
    encounter = population.load_local_player_only_encounter(DATABASE, map_id)
    rows = event_spawn_areas.event_area_spawn_rows(runtime, encounter, {1234})
    if with_support and spawn_list:
        assert len(rows) > 1
        assert {r.template_id for r in rows} == {SUPPORT}
    else:
        assert rows == ()


def test_story_boss_phase_markers_and_support_are_preserved():
    rows = ((1, b"first", SARGON, 10), (2, b"later", SARGON, 20),
            (3, b"support", SUPPORT, 10))
    assert select_boss_spawn_rows(DATABASE, KINGS, rows) == rows


def test_event_spawn_rows_collapse_co_located_boss_variants_only():
    position = (92.0, 0.0, -4.0)
    rows = (
        SimpleNamespace(
            row_id=1, template_id="boss_khalys", position=position,
        ),
        SimpleNamespace(
            row_id=2, template_id="boss_khalys_illusion_stationary",
            position=(93.0, 0.0, -4.0),
        ),
        SimpleNamespace(
            row_id=3, template_id="boss_khalys_spawner_andermight_wave",
            position=position,
        ),
        SimpleNamespace(
            row_id=4, template_id="pw015_boss_add_anderworld_creature",
            position=position,
        ),
    )
    selected = _deduplicate_overlapping_boss_spawn_rows(DATABASE, rows)
    assert [row.row_id for row in selected] == [1, 3, 4]

    # A live boss variant already standing at the gate owns that location;
    # invisible staging actors never suppress the concrete boss.
    existing = _co_located_live_boss_actor_ids(
        DATABASE,
        (
            (77, "boss_khalys_illusion_stationary", (92.5, 0.0, -4.0)),
            (78, "boss_khalys_spawner_andermight_wave", position),
        ),
        position,
        radius=1.5,
    )
    assert existing == (77,)


def test_event_spawn_registers_a_live_co_located_boss_variant(monkeypatch):
    map_id = "pw015_khalys_boss_01"
    position = (92.0436, 0.0, -4.0128)
    row = GatedSpawnRow(2, 131, "boss_khalys", position)
    runtime = SimpleNamespace(
        map_id=map_id,
        scaling_difficulty=0,
        event_set_actor_ids={},
        lock=threading.RLock(),
        catalog=SimpleNamespace(),
        content=SimpleNamespace(
            a_mighty_threat_candidate_templates=lambda _catalog: (),
            a_mighty_threat_spawn_event_set_rows=lambda _catalog: (),
        ),
        gated_spawn_rows=lambda _event_sets: (row,),
        running_events=lambda: frozenset(),
    )
    boss = SimpleNamespace(
        template_id="boss_khalys_illusion_stationary",
        position=position,
    )
    combat = SimpleNamespace(
        encounter=SimpleNamespace(
            static_database_path=DATABASE,
            map_id=map_id,
        ),
        lock=threading.RLock(),
        alive_actor_ids=(77,),
        monsters={77: boss},
        monster_positions={77: position},
        find_monsters=lambda *_args, **_kwargs: (),
        group_for_actor=lambda _actor_id: None,
        allocate_runtime_actor_ids=lambda count: (
            () if count == 0 else pytest.fail(
                "a co-located live boss should prevent a second allocation"
            )
        ),
    )
    viewer = SimpleNamespace(
        gameplay_presence_ready=False,
        gameplay_combat_state=combat,
        flow_lock=threading.RLock(),
    )
    service = map_event_service.MapEventService()
    service.static_database_path = DATABASE
    monkeypatch.setattr(
        service, "_map_event_combat_state", lambda _sessions: combat,
    )
    monkeypatch.setattr(
        map_event_service, "event_area_spawn_rows", lambda *_a, **_kw: (),
    )

    service._spawn_event_monsters(runtime, (viewer,), {131})

    assert runtime.event_set_actor_ids == {131: {77}}


@pytest.mark.parametrize("difficulty", [0, 3, 8])
@pytest.mark.parametrize("map_id,template", PARALLEL_WORLD_BOSSES)
def test_parallel_world_boss_entry_and_gate_select_exactly_one_boss(
    map_id, template, difficulty,
):
    encounter = population.load_local_monster_encounter(
        DATABASE,
        map_id,
        include_spawn_areas=False,
        scaling_difficulty=difficulty,
        active_event_flags=frozenset({"boss_spawn"}),
    )
    monsters = (
        () if encounter is None else tuple(
            command.value for command in encounter.spawn_batch.commands
            if isinstance(command, NewMonsterServerCommand)
        )
    )
    bosses = [
        actor for actor in monsters
        if is_boss_rank(actor.rank)
    ]
    assert [actor.template_id for actor in bosses] == [template]
    position = authored_boss_position(map_id, template)
    assert bosses[0].position[0] == pytest.approx(position[0], abs=2.0)
    assert bosses[0].position[2] == pytest.approx(position[2], abs=2.0)


@pytest.mark.parametrize(
    "difficulty,expected",
    [
        (0, "e_zah_01_boss_horseman_01"),
        (1, "e_zah_01_boss_horseman_02"),
        (2, "e_zah_01_boss_horseman_03"),
    ],
)
def test_zahir_selects_one_co_located_horseman_tier(difficulty, expected):
    map_id = "e_zah_01_dun_boss_01"
    with sqlite3.connect(map_database_path(DATABASE, map_id)) as db:
        rows = tuple(db.execute(
            "SELECT rowid, Transform, NpcId, COALESCE(EventSetRow, -1) "
            "FROM _Instance_SpawnPoint WHERE NpcId LIKE '%horseman%' "
            "ORDER BY rowid",
        ))
    selected = select_boss_spawn_rows(
        DATABASE, map_id, rows, scaling_difficulty=difficulty,
    )
    assert [row[2] for row in selected] == [expected]
    event_rows = tuple(
        (
            row[0],
            tuple(struct.unpack("<16f", bytes(row[1]))[12:15]),
            row[2],
            row[3],
        )
        for row in rows
    )
    event_selected = select_boss_spawn_rows(
        DATABASE, map_id, event_rows, scaling_difficulty=difficulty,
    )
    assert [row[2] for row in event_selected] == [expected]


@pytest.mark.parametrize(
    "event_set,difficulty,expected",
    [
        (301, 0, "e_sar_dun_miniboss_sargon_01"),
        (301, 3, "e_sar_dun_hard_miniboss_sargon_01"),
        (305, 0, "e_sar_05_miniboss_sargon_01"),
        (305, 3, "e_sar_05_miniboss_sargon_01_hard"),
    ],
)
def test_sargon_event_rows_spawn_one_difficulty_variant(
    event_set, difficulty, expected,
):
    map_id = "e_a0305_dun_sar_01"
    runtime = MapEventRuntime(
        load_map_event_content(DATABASE, map_id),
        load_map_signal_catalog(DATABASE),
        instance_key=(map_id, event_set, difficulty),
        initial_flags=frozenset(),
        scaling_difficulty=difficulty,
    )
    event_rows = runtime.gated_spawn_rows({event_set})
    selected = select_boss_spawn_rows(
        DATABASE,
        map_id,
        tuple(
            (row.row_id, row.position, row.template_id, row.event_set_row)
            for row in event_rows
        ),
        scaling_difficulty=difficulty,
    )
    assert [row[2] for row in selected if "sargon" in row[2]] == [expected]


def test_sargon_phases_wait_for_their_own_map_event():
    map_id = "e_a0305_dun_sar_01"

    def boss_templates(active_flags):
        encounter = population.load_local_monster_encounter(
            DATABASE, map_id, include_spawn_areas=False,
            active_event_flags=frozenset(active_flags),
        )
        return [
            actor.template_id for actor in actors(encounter)
            if is_boss_rank(actor.rank)
        ]

    assert boss_templates(()) == []
    assert boss_templates(("sargon_event_01",)) == [
        "e_sar_dun_miniboss_sargon_01",
    ]
    assert boss_templates(("sargon_event_05",)) == [
        "e_sar_05_miniboss_sargon_01",
    ]


def test_grimmag_phase_one_deduplicates_identical_bosses_at_one_point():
    map_id = "pw002_alliance_fortress_01_dun"
    with sqlite3.connect(map_database_path(DATABASE, map_id)) as db:
        rows = tuple(db.execute(
            "SELECT rowid, Transform, NpcId, COALESCE(EventSetRow, -1) "
            "FROM _Instance_SpawnPoint WHERE NpcId IN (?, ?) "
            "ORDER BY rowid",
            (
                "pw002_01_boss_grimmag_phase_01A",
                "pw002_01_boss_grimmag_phase_01B",
            ),
        ))
    selected = select_boss_spawn_rows(DATABASE, map_id, rows)
    assert [row[2] for row in selected] == [
        "pw002_01_boss_grimmag_phase_01A",
    ]


def test_khalys_approach_boss_selects_one_variant_across_entry_and_event_rows():
    map_id = "a0404_culttower03"
    with sqlite3.connect(map_database_path(DATABASE, map_id)) as db:
        rows = tuple(db.execute(
            "SELECT rowid, Transform, NpcId, COALESCE(EventSetRow, -1) "
            "FROM _Instance_SpawnPoint WHERE rowid BETWEEN 1 AND 11 "
            "ORDER BY rowid"
        ))
    entry_rows = tuple(row for row in rows if int(row[3]) == -1)
    event_rows = tuple(row for row in rows if int(row[3]) == 131)

    for difficulty, expected_template, expected_event_set in (
        (0, "a0404_normal_boss_cultistleader", -1),
        (3, "a0404_normal_boss_cultistleader_scale", 131),
    ):
        selected = (
            select_boss_spawn_rows(
                DATABASE, map_id, entry_rows,
                scaling_difficulty=difficulty,
            )
            + select_boss_spawn_rows(
                DATABASE, map_id, event_rows,
                scaling_difficulty=difficulty,
            )
        )
        assert [(row[2], int(row[3])) for row in selected] == [
            (expected_template, expected_event_set),
        ]


def test_all_map_boss_event_groups_have_no_selected_spawn_overlaps():
    """Exercise each authored boss row at the supported difficulty tiers."""

    overlapping = []
    for map_path in sorted((DATABASE.parent.parent / "maps").glob("*.db4")):
        map_id = map_path.stem
        try:
            with sqlite3.connect(
                f"file:{map_path.as_posix()}?mode=ro", uri=True,
            ) as db:
                rows = tuple(db.execute(
                    "SELECT rowid, Transform, NpcId, "
                    "COALESCE(EventSetRow, -1) "
                    "FROM _Instance_SpawnPoint "
                    "WHERE TRIM(COALESCE(NpcId, ''))<>'' "
                    "AND COALESCE(AlliedToPlayer, 0)=0 ORDER BY rowid"
                ))
        except sqlite3.Error:
            continue

        for difficulty in (0, 3, 8):
            selected = select_boss_spawn_rows(
                DATABASE, map_id, rows, scaling_difficulty=difficulty,
            )
            groups = {}
            for row in selected:
                template_id = str(row[2])
                if not _is_concrete_boss(DATABASE, template_id):
                    continue
                transform = row[1]
                if isinstance(transform, (bytes, bytearray, memoryview)):
                    if len(transform) != 64:
                        continue
                    position = struct.unpack("<16f", bytes(transform))[12:15]
                elif isinstance(transform, (tuple, list)) and len(transform) >= 3:
                    position = transform[:3]
                else:
                    continue
                groups.setdefault(int(row[3]), []).append(
                    (template_id, tuple(float(v) for v in position))
                )

            for event_set, actors_in_group in groups.items():
                for index, (template, point) in enumerate(actors_in_group):
                    for other_template, other_point in actors_in_group[index + 1:]:
                        distance_squared = sum(
                            (point[axis] - other_point[axis]) ** 2
                            for axis in range(3)
                        )
                        if distance_squared <= 0.15 ** 2:
                            overlapping.append((
                                map_id, difficulty, event_set,
                                template, other_template, point,
                            ))

    assert not overlapping, overlapping[:20]


def test_every_authored_boss_event_group_selects_a_spawn_on_some_tier():
    """Ensure no boss-bearing map event group is lost by tier selection."""

    unspawnable = []
    for map_path in sorted((DATABASE.parent.parent / "maps").glob("*.db4")):
        map_id = map_path.stem
        try:
            with sqlite3.connect(
                f"file:{map_path.as_posix()}?mode=ro", uri=True,
            ) as db:
                rows = tuple(db.execute(
                    "SELECT rowid, Transform, NpcId, "
                    "COALESCE(EventSetRow, -1) "
                    "FROM _Instance_SpawnPoint "
                    "WHERE TRIM(COALESCE(NpcId, ''))<>'' "
                    "AND COALESCE(AlliedToPlayer, 0)=0 ORDER BY rowid"
                ))
        except sqlite3.Error:
            continue

        groups = {}
        for row in rows:
            authored_template = str(row[2])
            template_id = resolve_boss_template_id(
                DATABASE, authored_template,
            ) or authored_template
            if _is_concrete_boss(DATABASE, template_id):
                groups.setdefault(int(row[3]), []).append(row)

        for event_set, boss_rows in groups.items():
            selected_bosses = set()
            for difficulty in (0, 3, 8):
                selected = select_boss_spawn_rows(
                    DATABASE, map_id, tuple(boss_rows),
                    scaling_difficulty=difficulty,
                )
                for row in selected:
                    authored_template = str(row[2])
                    template_id = resolve_boss_template_id(
                        DATABASE, authored_template,
                    ) or authored_template
                    if _is_concrete_boss(DATABASE, template_id):
                        selected_bosses.add(template_id)
            if not selected_bosses:
                unspawnable.append((
                    map_id, event_set,
                    tuple(sorted({str(row[2]) for row in boss_rows})),
                ))

    assert not unspawnable, unspawnable[:20]
