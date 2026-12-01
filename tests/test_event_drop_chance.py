"""The CMS collectible drop chance governs every path that drops progress.

The New Moon dungeons author the progress item in their own map-loot table at
100%, and the kill pipeline used to draw it from there regardless of the run
settings. A CMS chance of 35% has to mean 35% of kills.
"""

from __future__ import annotations

import json
from pathlib import Path
import threading
from types import SimpleNamespace

import pytest

from dso_server.gameplay.event_system import load_event_catalog
from dso_server.paths import DEFAULT_STATIC_DB_PATH
from dso_server.runtime.transport import Session
from dso_server.services.character_server import CharacterServer


NEW_MOON_MAP = "e_newmoon_blakborg_city_dun"
PROGRESS_ITEM = "e_new_02_progress_item"


def _catalog(tmp_path: Path, chance: float):
    path = tmp_path / "events.json"
    path.write_text(json.dumps({"events": [{
        "event_id": 65537,
        "template_id": "newmoon_event_02",
        "state": "active",
        "participation_default": True,
        "collectible_drop_chance": chance,
        "collectible_amount": 1,
    }]}), encoding="utf-8")
    return load_event_catalog(DEFAULT_STATIC_DB_PATH, path)


def _kill_loot(catalog, *, map_id: str = NEW_MOON_MAP):
    server = CharacterServer.__new__(CharacterServer)
    server.static_database_path = DEFAULT_STATIC_DB_PATH
    server.gameplay_world_lock = threading.RLock()
    server.gameplay_world_next_item_ids = {}
    session = Session(("127.0.0.1", 50114), None)
    session.gameplay_map = map_id
    session.gameplay_event_catalog = catalog
    return server._generate_world_loot_for_session(
        session,
        encounter=SimpleNamespace(
            static_database_path=DEFAULT_STATIC_DB_PATH, map_id=map_id,
        ),
        monster=SimpleNamespace(template_id="power_test", level=60),
        class_name="mage",
        player_level=60,
        position=(10.0, 0.0, 10.0),
        position_projector=None,
    )


def _drops_progress(catalog, *, map_id: str = NEW_MOON_MAP) -> bool:
    generation = _kill_loot(catalog, map_id=map_id)
    return any(
        drop.item.template_id == PROGRESS_ITEM for drop in generation.drops
    )


@pytest.mark.parametrize("chance", [0.0, 1.0])
def test_extreme_chances_are_honoured_exactly(tmp_path, chance):
    catalog = _catalog(tmp_path, chance)
    results = {_drops_progress(catalog) for _ in range(12)}
    assert results == {chance == 1.0}


def test_configured_chance_replaces_the_authored_map_loot_rate(tmp_path):
    """The authored table says 100%; the run setting has to win."""

    catalog = _catalog(tmp_path, 0.35)
    kills = 200
    hits = sum(_drops_progress(catalog) for _ in range(kills))
    rate = hits / kills
    assert 0.20 <= rate <= 0.50, f"progress dropped on {rate:.0%} of kills"


def test_map_loot_ownership_is_declared_not_rolled(tmp_path):
    """A failed roll must not let the event roll supply the same item again."""

    catalog = _catalog(tmp_path, 0.0)
    assert catalog.map_loot_item_ids(
        map_id=NEW_MOON_MAP,
        map_aliases=(NEW_MOON_MAP,),
        monster_template_id="power_test",
        monster_rank="monster",
        monster_level=60,
    ) == {PROGRESS_ITEM}
    # Zero configured chance: the map table owns the item, so nothing drops it.
    assert not _drops_progress(catalog)


def test_other_difficulties_apply_the_same_run_setting(tmp_path):
    """The white and black Blackborg dungeons author the same item."""

    catalog = _catalog(tmp_path, 0.0)
    for map_id in (
        "e_newmoon_blakborg_white_dun",
        "e_newmoon_blakborg_black_dun",
    ):
        assert not _drops_progress(catalog, map_id=map_id)


def test_only_progress_collectibles_are_chance_gated(tmp_path):
    """The rest of the map table keeps its authored rate."""

    catalog = _catalog(tmp_path, 0.0)
    owned = catalog.map_loot_item_ids(
        map_id=NEW_MOON_MAP,
        map_aliases=(NEW_MOON_MAP,),
        class_name="mage",
        monster_template_id="power_test",
        monster_rank="champion",
        monster_level=60,
    )
    shoulders = {item for item in owned if item != PROGRESS_ITEM}
    assert shoulders, "the champion class drop should still be declared"
    chances = catalog.collectible_drop_chances(
        player_level=60,
        participation={},
        item_ids=owned,
        monster_rank="champion",
    )
    assert set(chances) == {PROGRESS_ITEM}
