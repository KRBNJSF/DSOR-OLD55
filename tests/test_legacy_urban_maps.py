"""Restore legacy safe zones without classifying combat maps by their names."""
from contextlib import closing
import sqlite3
from pathlib import Path
from types import SimpleNamespace

import pytest

from dso_server.paths import DEFAULT_STATIC_DB_PATH
from dso_server.persistence.static_game_database import StaticGameDatabase
from dso_server.persistence.static_schema_compat import LEGACY_HUB_MAPS, prepare_legacy_map_views
from dso_server.protocol.character_selection import BitReader
from dso_server.services.login_game import LoginGameServer
from dso_server.services.character_server import CharacterServer


@pytest.fixture(autouse=True)
def legacy_wire_profile(monkeypatch):
    monkeypatch.setenv('DSO_COMMAND_IDS', str(Path(__file__).resolve().parents[1] / 'docs/command_ids_rel225_13.json'))


def load_packet(path, map_id, access_id=None, service_class=LoginGameServer):
    server = service_class.__new__(service_class)
    server.static_database_path = path
    server.static_database = StaticGameDatabase(path)
    server.account_store = None
    character = SimpleNamespace(level=55, map_access_id=access_id or '', scaling_difficulty=0)
    packet, bits = server._gameplay_map_load_spec(map_id, character)
    reader = BitReader(packet, bits)
    assert reader.read_uint8() == 0x86
    assert reader.read_string() == map_id
    access = reader.read_string()
    ruleset = reader.read_uint32_le()
    return access, ruleset


@pytest.mark.parametrize('map_id', sorted(LEGACY_HUB_MAPS))
def test_real_legacy_urban_maps_are_announced_as_safe_zones(map_id):
    if not DEFAULT_STATIC_DB_PATH.is_file():
        pytest.skip('static data not installed')
    assert StaticGameDatabase(DEFAULT_STATIC_DB_PATH).gameplay_map_ruleset(map_id) == 5
    assert load_packet(DEFAULT_STATIC_DB_PATH, map_id)[1] == 3


@pytest.mark.parametrize('map_id', ['a0001_start_tutorial_dun', 'a0700_hidden_village_dun', 'a0702_kingscity_past_dun'])
def test_real_combat_maps_stay_combat_despite_urban_words(map_id):
    if not DEFAULT_STATIC_DB_PATH.is_file():
        pytest.skip('static data not installed')
    assert StaticGameDatabase(DEFAULT_STATIC_DB_PATH).gameplay_map_ruleset(map_id) == 1
    assert load_packet(DEFAULT_STATIC_DB_PATH, map_id)[1] == 1


def test_legacy_projection_agrees_with_ruleset_and_does_not_write_database():
    with closing(sqlite3.connect(DEFAULT_STATIC_DB_PATH.as_uri() + '?mode=ro', uri=True)) as db:
        prepare_legacy_map_views(db)
        assert db.execute("SELECT AreaType FROM _Template_MapTemplate WHERE MapTemplate='a0200_kingscity'").fetchone()[0] == 'Hub'
        assert db.execute("SELECT AreaType FROM _Template_MapTemplate WHERE MapTemplate='a0702_kingscity_past_dun'").fetchone()[0] is None
        assert db.execute("SELECT COUNT(*) FROM main.sqlite_master WHERE name='_Template_MapTemplate'").fetchone()[0] == 0


def test_authored_modern_area_type_has_priority_over_legacy_catalog(tmp_path):
    path = tmp_path / 'static.db4'
    with sqlite3.connect(path) as db:
        db.execute('CREATE TABLE _Template_MapTemplate (MapTemplate TEXT, AreaType TEXT)')
        db.execute("INSERT INTO _Template_MapTemplate VALUES ('a0200_kingscity', 'ClosedPVE'), ('custom_safe_zone', 'Hub')")
    database = StaticGameDatabase(path)
    assert database.gameplay_map_ruleset('a0200_kingscity') == 1
    assert database.gameplay_map_ruleset('custom_safe_zone') == 5


@pytest.mark.parametrize('service_class', [LoginGameServer, CharacterServer])
def test_legacy_urban_alias_preserves_safe_zone_but_combat_variant_keeps_zero(tmp_path, service_class):
    path = tmp_path / 'static.db4'
    with sqlite3.connect(path) as db:
        db.execute('''CREATE TABLE _Template_MapConfig
            (Id TEXT, MapTemplate TEXT, AccessGroup TEXT, Difficulty INTEGER,
             MonsterScaleLevel INTEGER, LevelRangeMin INTEGER, LevelRangeMax INTEGER)''')
        db.execute("INSERT INTO _Template_MapConfig VALUES ('city_access', 'a0200_kingscity', '', 0, 0, 1, 55)")
        db.execute("INSERT INTO _Template_MapConfig VALUES ('combat_access', 'custom_hub_name', '', 1, 0, 1, 55)")
        db.execute('CREATE TABLE _Template_DifficultyFactors (Id TEXT)')
        db.execute("INSERT INTO _Template_DifficultyFactors VALUES ('0'), ('1')")
    assert load_packet(path, 'a0200_kingscity', 'city_access', service_class) == ('city_access', 3)
    assert load_packet(path, 'custom_hub_name', 'combat_access', service_class) == ('combat_access', 0)
    assert StaticGameDatabase(path).gameplay_map_ruleset('custom_hub_name') == 1


@pytest.mark.parametrize('service_class', [LoginGameServer, CharacterServer])
def test_modern_hub_wire_value_is_unchanged(monkeypatch, service_class):
    monkeypatch.setenv('DSO_COMMAND_IDS', str(Path(__file__).resolve().parents[1] / 'docs/command_ids_rel261_1024.json'))
    assert load_packet(DEFAULT_STATIC_DB_PATH, 'a0200_kingscity', service_class=service_class)[1] == 5


@pytest.mark.parametrize('service_class,module', [
    (LoginGameServer, 'dso_server.services.login_game'),
    (CharacterServer, 'dso_server.services.lifecycle'),
])
def test_explicit_arena_ruleset_five_is_not_translated_to_hub(monkeypatch, service_class, module):
    monkeypatch.setattr(module + '.battleground_ruleset', lambda map_id: 5)
    assert load_packet(DEFAULT_STATIC_DB_PATH, 'a0200_kingscity', service_class=service_class)[1] == 5
