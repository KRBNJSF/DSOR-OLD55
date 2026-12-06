import sqlite3

from dso_server.tools.r225_shop_crafting import prepare_client_catalog


def test_client_shop_variants_follow_source_crafting_eligibility(tmp_path):
    path = tmp_path / "static.db4"
    rows = [("belt_damage_relative", 2865), ("legacy_ring", 0),
            ("old55_shop_belt_damage_relative_adfb7a1daa4d2309", 0),
            ("old55_shop_legacy_ring_0000000000000000", 0)]
    with sqlite3.connect(path) as db:
        db.execute("CREATE TABLE _Template_Enchantment (Id TEXT, ProbabilityWeighting INTEGER)")
        db.executemany("INSERT INTO _Template_Enchantment VALUES (?, ?)", rows)
    assert prepare_client_catalog(path) == (2, 1)
    assert prepare_client_catalog(path) == (2, 0)
    with sqlite3.connect(path) as db:
        assert list(db.execute("SELECT * FROM _Template_Enchantment ORDER BY rowid")) == [
            rows[0], rows[1], (rows[2][0], 1), rows[3],
        ]
