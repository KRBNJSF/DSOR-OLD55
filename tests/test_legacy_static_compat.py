import sqlite3
from pathlib import Path
from dso_server.persistence.static_schema_compat import prepare_legacy_map_views
from dso_server.gameplay.map_difficulty_state import resolve_map_access
from dso_server.protocol.skill_book_protocol import _skills


def test_legacy_map_views_are_temporary_and_preserve_variants(tmp_path):
    path = tmp_path / 'legacy.db'
    with sqlite3.connect(path) as db:
        db.execute('CREATE TABLE _Template_MapConfig (Id TEXT, MapTemplate TEXT, AccessGroup TEXT, Difficulty INTEGER, MapStatusEffect TEXT, UnlockingQuest TEXT, RequiredLevel INTEGER, KeyId TEXT, TeleportKeyId TEXT, UnlockKeyId TEXT, EventId TEXT, MapAccess TEXT, OfferId TEXT, RecommendedLevel INTEGER, LevelRangeMin INTEGER, LevelRangeMax INTEGER)')
        db.execute("INSERT INTO _Template_MapConfig (Id,MapTemplate,AccessGroup,Difficulty) VALUES ('city','city','',0),('dungeon_01','dungeon','dungeon',1),('dungeon_02','dungeon','dungeon',2)")
    with sqlite3.connect(path.as_uri() + '?mode=ro', uri=True) as db:
        prepare_legacy_map_views(db)
        assert db.execute('SELECT COUNT(*) FROM _Template_MapAccessGroup').fetchone()[0] == 3
        assert db.execute('SELECT COUNT(*) FROM _Template_MapTemplate').fetchone()[0] == 2
        assert db.execute("SELECT AccessGroup FROM _Template_MapAccessGroup WHERE Id='city'").fetchone()[0] == 'city'
        assert db.execute("SELECT COUNT(*) FROM main.sqlite_master WHERE name='_Template_MapTemplate'").fetchone()[0] == 0
    with sqlite3.connect(path) as db:
        assert db.execute("SELECT COUNT(*) FROM sqlite_master WHERE type='view'").fetchone()[0] == 0


def test_modern_map_schema_is_unchanged():
    with sqlite3.connect(':memory:') as db:
        db.execute('CREATE TABLE _Template_MapTemplate (MapTemplate TEXT)')
        prepare_legacy_map_views(db)
        assert db.execute('SELECT COUNT(*) FROM sqlite_temp_master').fetchone()[0] == 0


def test_legacy_route_keeps_authored_map_and_level_bounds(tmp_path):
    path = tmp_path / 'legacy.db'
    with sqlite3.connect(path) as db:
        db.execute('CREATE TABLE _Template_MapConfig (Id TEXT,MapTemplate TEXT,AccessGroup TEXT,Difficulty INTEGER,MonsterScaleLevel INTEGER,LevelRangeMin INTEGER,LevelRangeMax INTEGER)')
        db.execute("INSERT INTO _Template_MapConfig VALUES ('crypt_02','crypt','crypt',2,1,40,55)")
        db.execute('CREATE TABLE _Template_DifficultyFactors (Id TEXT)')
        db.execute("INSERT INTO _Template_DifficultyFactors VALUES ('2')")
    result = resolve_map_access(path, 'crypt_02', player_level=60)
    assert result.physical_map_id == 'crypt'
    assert result.map_difficulty == 2
    assert result.monster_level == 55


def test_legacy_secret_lair_uses_authored_monster_level_context(tmp_path):
    path = tmp_path / 'legacy.db'
    with sqlite3.connect(path) as db:
        db.execute('''CREATE TABLE _Template_MapConfig
            (Id TEXT,MapTemplate TEXT,AccessGroup TEXT,Difficulty INTEGER,
             MapType TEXT,MonsterScaleLevel INTEGER,LevelRangeMin INTEGER,
             LevelRangeMax INTEGER,Region TEXT,ItemDropLevelContext TEXT)''')
        db.executemany(
            'INSERT INTO _Template_MapConfig VALUES (?,?,?,?,?,?,?,?,?,?)',
            [
                ('i0002_andermagic_big_dun_event_balor_diff_05',
                 'i0002_andermagic_big_dun', 'i0002_andermagic_big_dun', 5,
                 'Standard', 1, 1, 1, 'SecretLairAndermagic', 'Player'),
                ('i0001_andermagic_small_dun_balor_diff_00',
                 'i0001_andermagic_small_dun', 'i0001_andermagic_small_dun', 0,
                 'Standard', 50, 1, 1, 'SecretLairAndermagic', 'Monster'),
            ],
        )
        db.execute('CREATE TABLE _Template_DifficultyFactors (Id TEXT)')
        db.executemany(
            'INSERT INTO _Template_DifficultyFactors VALUES (?)',
            [('0',), ('5',)],
        )

    scaled = resolve_map_access(
        path, 'i0002_andermagic_big_dun_event_balor_diff_05',
        player_level=55,
    )
    fixed = resolve_map_access(
        path, 'i0001_andermagic_small_dun_balor_diff_00',
        player_level=55,
    )
    assert scaled.map_difficulty == 5
    assert scaled.monster_level == 55
    assert scaled.monster_scaling_difficulty == 5
    assert fixed.monster_level == 50


def test_legacy_skill_groups_match_complete_tokens(tmp_path):
    path = tmp_path / 'legacy.db'
    with sqlite3.connect(path) as db:
        db.execute('CREATE TABLE _Template_Skill (Id TEXT,UnlockLevel INTEGER,Hidden INTEGER,IsLive INTEGER,Groups TEXT)')
        db.executemany('INSERT INTO _Template_Skill VALUES (?,1,0,1,?)', [('mage_magicmissile_default','player_skills;mage_skills;'),('wrong','other_mage_skills;')])
    rows = _skills(str(path), 1, 1)
    assert [row[1] for row in rows] == ['mage_magicmissile_default']
