"""CMS completion of Ammon's Parallel Worlds quest chain."""

from dso_server.gameplay.quest_content import QUEST_STATE_CLOSED
from dso_server.tests.test_admin_cms import cms, login, request
from dso_server.tests.test_admin_live import online

PATH = "/api/characters/42/complete-ammon-pw-quests"
MORTIS = "pw000-kill-mortis-01-n"
UNLOCK = "pw000-unlock-pw001-n"
GATE = "pw001-unlock-pw002-n"


def test_offline_completion_closes_quests_and_records_the_pw_gates(cms):
    cookie, csrf = login(cms)
    code, result, _ = request(
        cms, "POST", PATH, {"reason": "Skip PW content"}, cookie, csrf)
    assert code == 200, result
    assert result["gate_quest_count"] == 16
    assert result["quest_count"] >= 25
    saved = cms.store.get(42)
    for quest_id in (MORTIS, UNLOCK, GATE):
        assert saved.quest_log[quest_id]["state"] == QUEST_STATE_CLOSED
    assert "pw001_01_grimmagstone_01_dun" in saved.unlocked_maps
    assert "pw_grimmag" in {value.casefold() for value in saved.unlocked_maps}

    code, again, _ = request(
        cms, "POST", PATH, {"reason": "Skip PW content"}, cookie, csrf)
    assert code == 200, again
    assert again["newly_completed"] == 0


def test_online_completion_updates_the_live_quest_log(cms, online):
    _, s = online
    cookie, csrf = login(cms)
    code, result, _ = request(
        cms, "POST", PATH, {"reason": "Skip PW content"}, cookie, csrf)
    assert code == 200, result
    assert result["newly_completed"] == result["quest_count"]
    assert result["quest_count"] >= 25
    for quest_id in (MORTIS, UNLOCK, GATE):
        assert s.gameplay_quest_log[quest_id].state == QUEST_STATE_CLOSED
    saved = cms.store.get(42)
    assert saved.quest_log[MORTIS]["state"] == QUEST_STATE_CLOSED
    assert "pw_grimmag" in {value.casefold() for value in saved.unlocked_maps}