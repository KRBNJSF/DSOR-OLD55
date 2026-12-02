"""Defeat the Undefeatable: insignia stacks, page gating and chest contents."""

import json
from pathlib import Path
import random
import sqlite3

import pytest

from dso_server.gameplay import boss_bonus_event
from dso_server.gameplay.event_system import load_event_catalog
from dso_server.gameplay.prop_loot import load_prop_loot_catalog
from dso_server.paths import DEFAULT_STATIC_DB_PATH


TEMPLATE = boss_bonus_event.TEMPLATE_ID
EVENT_ID = 65543
CIRCUS = "e_bos_arena_01"
BOSS_ROOM = "e_bos_02_balor_01"
LAIR = "i0006_ice_big_dun"


@pytest.fixture
def catalog(tmp_path):
    path = Path(tmp_path) / "events.json"
    path.write_text(json.dumps({"events": [{
        "event_id": EVENT_ID,
        "template_id": TEMPLATE,
        "state": "active",
        "participation_default": True,
        "collectible_drop_chance": 1.0,
        "collectible_maps": sorted(boss_bonus_event.PROGRESS_MAPS),
    }]}), encoding="utf-8")
    return load_event_catalog(DEFAULT_STATIC_DB_PATH, path)


@pytest.fixture
def bar(catalog):
    event = next(
        value for value in catalog.events
        if value.template.resource_id == TEMPLATE
    )
    return event.template.progress_bars[0]


def kill(catalog, *, map_id, difficulty, rank="worldboss_event", aliases=()):
    return catalog.collectible_drops(
        map_id=map_id,
        map_aliases=aliases,
        player_level=55,
        monster_rank=rank,
        participation={},
        status_effects=(),
        rng=random.Random(11),
        map_difficulty=difficulty,
    )


def advance(catalog, *, item, amount, progress):
    return catalog.advance(
        {str(EVENT_ID): {"amount": progress, "claimed": []}},
        collectible_id=item,
        amount=amount,
        player_level=55,
        class_name="Mage",
    )


@pytest.mark.parametrize("map_id, difficulty, insignia", [
    (CIRCUS, 0, 5), (CIRCUS, 3, 9), (CIRCUS, 7, 19),
    (BOSS_ROOM, 0, 40), (BOSS_ROOM, 4, 100), (BOSS_ROOM, 7, 160),
    (LAIR, 0, 60), (LAIR, 5, 190), (LAIR, 7, 275),
])
def test_insignia_stacks_follow_the_retail_table(
    catalog, map_id, difficulty, insignia,
):
    drops = kill(catalog, map_id=map_id, difficulty=difficulty)
    assert drops == ((f"e_bos_progress_item_t{difficulty}", insignia),)


def test_the_lair_access_group_resolves_through_its_physical_map(catalog):
    access = f"{LAIR}_event_karabossa_diff_04"
    drops = kill(
        catalog, map_id=access, difficulty=7, aliases=(LAIR, access),
    )
    assert drops == (("e_bos_progress_item_t7", 275),)


def test_adds_never_drop_insignia(catalog):
    assert kill(catalog, map_id=BOSS_ROOM, difficulty=7, rank="guardian_event") == ()
    assert kill(catalog, map_id=BOSS_ROOM, difficulty=7, rank="monster") == ()


def test_progress_is_scoped_to_the_event_maps(catalog):
    for outside in ("a0200_kingscity", "e_anniversary_arena_01", "pw000_hub"):
        assert kill(catalog, map_id=outside, difficulty=7) == ()


def test_page_seven_uses_the_infernal_four_insignia(bar):
    # ``EventCollectibles`` leaves page 7 without an item (``7/;``); its floor
    # is Infernal IV, so it must resolve to page 8's t7.
    assert bar.collectible_for_difficulty(7).item_id == "e_bos_progress_item_t7"
    assert bar.page_floor({"amount": 27300}) == 8
    assert bar.page_floor({"amount": 31200}) == 8
    assert bar.page_floor({"amount": 12000}) == 3


def test_insignia_below_the_page_difficulty_do_not_count(catalog):
    # Page 3 (Fatal, 11715-15600) needs Fatal or above.
    assert advance(
        catalog, item="e_bos_progress_item_t0", amount=600, progress=12000,
    ) is None
    assert advance(
        catalog, item="e_bos_progress_item_t2", amount=1050, progress=12000,
    ) is None
    assert advance(
        catalog, item="e_bos_progress_item_t3", amount=70, progress=12000,
    ).progress["amount"] == 12070


def test_playing_above_the_page_difficulty_counts_and_moves_faster(catalog):
    result = advance(
        catalog, item="e_bos_progress_item_t7", amount=160, progress=12000,
    )
    assert result.progress["amount"] == 12160


def test_a_full_bar_pays_every_page_once(catalog):
    # An Infernal IV boss-room kill is 160 progress; the last page needs
    # 52000, so 325 kills finish the bar.
    progress = 0
    claimed = []
    total_items = 0
    for _ in range(325):
        result = catalog.advance(
            {str(EVENT_ID): {"amount": progress, "claimed": claimed}},
            collectible_id="e_bos_progress_item_t7",
            amount=160,
            player_level=55,
            class_name="Mage",
        )
        assert result is not None
        progress = result.progress["amount"]
        claimed = result.progress["claimed"]
        total_items += len(result.item_rewards)
    assert progress >= 52000
    assert total_items == 114
    # Draken: 3000 over the whole bar.
    assert sum(
        reward.amount for reward in bar_of(catalog).currency_rewards
    ) == 3000


def bar_of(catalog):
    event = next(
        value for value in catalog.events
        if value.template.resource_id == TEMPLATE
    )
    return event.template.progress_bars[0]


@pytest.mark.parametrize("map_id, chest, key, cost", [
    (BOSS_ROOM, "CHEST_e_bos_NORMAL", "e_bos_02_chest_key", 1),
    (BOSS_ROOM, "CHEST_e_bos_GOLDEN", "e_bos_02_chest_key", 10),
    (CIRCUS, "CHEST_lootlist_e_bos_SUPERCHEST", "e_bos_02_super_chest_key", 200),
])
def test_event_chests_are_openable_and_have_contents(map_id, chest, key, cost):
    catalog = load_prop_loot_catalog()
    assert catalog.has(chest)
    entries = catalog.entries(chest)
    assert entries
    drops = roll(entries)
    assert drops and all(amount >= 1 for _item, amount in drops)

    with sqlite3.connect(
        Path(DEFAULT_STATIC_DB_PATH).parent.parent / "maps" / f"{map_id}.db4"
    ) as database:
        rows = database.execute(
            "SELECT DISTINCT KeyId, KeyAmount, LootListId "
            "FROM _Instance_StateObject WHERE LootListId = ?", (chest,),
        ).fetchall()
    assert rows
    for key_id, key_amount, _loot in rows:
        assert key_id.casefold() == key
        assert int(key_amount) == cost


def roll(entries, difficulty=7):
    from dso_server.gameplay.prop_loot import roll_prop_loot

    return roll_prop_loot(
        entries,
        player_level=55,
        rng=random.Random(3),
        event_collectibles={},
        map_difficulty=difficulty,
    )


def test_the_shipped_schedule_scopes_the_event_maps():
    document = json.loads(
        (Path(DEFAULT_STATIC_DB_PATH).parent.parent / "events_rel225_13.json")
        .read_text(encoding="utf-8")
    )
    entry = next(
        value for value in document["events"]
        if value["template_id"] == TEMPLATE
    )
    maps = {str(value).casefold() for value in entry["collectible_maps"]}
    assert boss_bonus_event.SECRET_LAIR_MAPS <= maps
    assert CIRCUS in maps and BOSS_ROOM in maps
    # The table is "per boss": every kill of a boss pays out.
    assert float(entry["collectible_drop_chance"]) >= 1.0


def test_a_normal_boss_room_kill_pays_40_progress_not_600(catalog):
    """The ladder stack is already the intended progress amount per boss."""

    from dso_server.protocol.world_loot_protocol import generate_monster_loot

    drops = kill(catalog, map_id=BOSS_ROOM, difficulty=0)
    assert drops == (("e_bos_progress_item_t0", 40),)
    generation = generate_monster_loot(
        DEFAULT_STATIC_DB_PATH, "g0012_boss_07_balor", class_name="mage",
        player_level=55, position=(0.0, 0.0, 0.0), next_item_id=1,
        rng=random.Random(3), additional_instant_consumables=drops,
    )
    stacks = {
        drop.item.template_id: drop.item.amount for drop in generation.drops
    }
    assert stacks["e_bos_progress_item_t0"] == 40


def test_paged_bars_still_pay_a_final_boss_more_than_a_miniboss():
    """Non-ladder events keep the rank multiplier the catalog now owns."""

    from dso_server.gameplay.event_system import (
        FINAL_BOSS_PROGRESS_MULTIPLIER, MINIBOSS_PROGRESS_MULTIPLIER,
    )

    assert FINAL_BOSS_PROGRESS_MULTIPLIER > MINIBOSS_PROGRESS_MULTIPLIER > 1


def _runtime(map_id, *, difficulty=0, instance="instance-1"):
    from dso_server.gameplay.map_event_state import (
        MapEventRuntime, load_map_event_content, load_map_signal_catalog,
    )

    return MapEventRuntime(
        content=load_map_event_content(DEFAULT_STATIC_DB_PATH, map_id),
        catalog=load_map_signal_catalog(DEFAULT_STATIC_DB_PATH),
        instance_key=(map_id, map_id, difficulty, instance),
        initial_flags=frozenset({TEMPLATE}),
        monster_level=55,
        scaling_difficulty=difficulty,
    )


def test_the_circus_shows_one_statue_per_shrine():
    """Every shrine authors one statue per summonable boss on one pedestal."""

    from dso_server.gameplay.map_event_state import CIRCUS_SHRINE_TEMPLATES

    runtime = _runtime(CIRCUS)
    content = runtime.content
    first = [
        prop for prop in runtime.select_props(content.baseline_props())
        if prop.template_id.casefold() in CIRCUS_SHRINE_TEMPLATES
    ]
    assert len(first) == 1
    # Stable: a second joiner sees and clicks the same boss.
    again = [
        prop for prop in runtime.select_props(content.baseline_props())
        if prop.template_id.casefold() in CIRCUS_SHRINE_TEMPLATES
    ]
    assert [prop.prop_id for prop in first] == [prop.prop_id for prop in again]
    for sets in ({495}, {498}, {501}):
        statues = [
            prop for prop in runtime.select_props(content.props_for_sets(sets))
            if prop.template_id.casefold() in CIRCUS_SHRINE_TEMPLATES
        ]
        assert len(statues) == 1, sets


def test_boss_room_chests_follow_the_retail_spawn_count():
    """2 chests at Normal up to 5 at Infernal IV, never one per authored spot."""

    from dso_server.gameplay.map_event_state import BOSS_REWARD_CHEST_TEMPLATES

    expected = {0: 2, 2: 2, 3: 3, 4: 4, 6: 4, 7: 5}
    for difficulty, count in expected.items():
        runtime = _runtime(BOSS_ROOM, difficulty=difficulty)
        chests = [
            prop for prop in runtime.select_props(
                runtime.content.props_for_sets({129})
            )
            if prop.template_id.casefold() in BOSS_REWARD_CHEST_TEMPLATES
        ]
        assert len(chests) == count, difficulty
        # One chest per spot, and the spots never repeat.
        spots = {
            (round(prop.position[0], 1), round(prop.position[2], 1))
            for prop in chests
        }
        assert len(spots) == count


def test_the_golden_chest_is_rarer_than_the_plain_one():
    from dso_server.gameplay.map_event_state import (
        BOSS_REWARD_GOLDEN_CHANCE,
    )

    assert list(BOSS_REWARD_GOLDEN_CHANCE) == sorted(
        BOSS_REWARD_GOLDEN_CHANCE
    )
    assert BOSS_REWARD_GOLDEN_CHANCE[0] < 0.5
    assert BOSS_REWARD_GOLDEN_CHANCE[-1] < 1.0
