import sqlite3

import pytest

from dso_server.protocol.talent_protocol import TalentDatabase


def test_legacy_single_rank_skill_preserves_cost_and_effect(tmp_path):
    path = tmp_path / 'static.db4'
    with sqlite3.connect(path) as db:
        db.execute('''CREATE TABLE _Template_SkillTalent
            (Id TEXT, CharClass TEXT, StatusEffectId TEXT, UnlockCosts INTEGER,
             SkillTemplateId TEXT, UnlockLevel INTEGER)''')
        db.execute("INSERT INTO _Template_SkillTalent VALUES ('mage_talent', 'mage', 'effect', 3, 'fireball', 10)")
    database = TalentDatabase(path)
    talent = database.definition('mage_talent')
    assert talent.max_rank == 1
    assert talent.unlock_level == 10
    assert talent.point_cost_for_rank(1) == 3
    assert talent.base_status_effect_id == 'effect'
    assert talent.skill_id == 'fireball'
    assert database.status_effect_ids_for_rank(talent, 1) == ('effect',)
    with pytest.raises(ValueError, match='outside'):
        talent.point_cost_for_rank(2)


def test_modern_skill_rank_and_group_are_preserved(tmp_path):
    path = tmp_path / 'static.db4'
    with sqlite3.connect(path) as db:
        db.execute('''CREATE TABLE _Template_SkillTalent
            (Id TEXT, CharClass TEXT, UnlockLevel INTEGER, MaxLevel INTEGER,
             UnlockCosts INTEGER, CostsPerLevel INTEGER, CostsPerLevelMultiplier REAL,
             SkillTemplateId TEXT, BaseStatusEffectId TEXT, StackStatusEffectId TEXT,
             GroupId TEXT, Category TEXT)''')
        db.execute("INSERT INTO _Template_SkillTalent VALUES ('mage_talent','mage',10,5,3,2,0.5,'fireball','base','stack','elemental','trait')")
    talent = TalentDatabase(path).definition('mage_talent')
    assert talent.max_rank == 5
    assert talent.point_cost_for_rank(3) == 3
    assert talent.group_id == 'elemental'
    assert talent.base_status_effect_id == 'base'
    assert talent.stack_status_effect_id == 'stack'
