"""CMS main-story completion covers linked branches and the live quest log."""

from dso_server.gameplay.quest_content import QUEST_STATE_CLOSED
from dso_server.tests.test_admin_cms import cms, login, request
from dso_server.tests.test_admin_live import online

PATH = "/api/characters/42/complete-main-quests"
ACT_PATH = "/api/characters/42/complete-act-main-quests"
UNDO_PATH = "/api/characters/42/undo-main-quests"
WORLD = "a0401-WaytoPrincecamp-01-n"
BRANCH = "a0501-ClearSignal-01-n"
CHAIN = "h0000-history-of-hiraja-02-n"
CHAPTERLESS = "d3100-LordOfTheDeath-01-n"


def test_offline_completion_closes_story_and_linked_branches(cms):
    cookie, csrf = login(cms)
    code, result, _ = request(cms, "POST", PATH, {"reason": "Skip story"}, cookie, csrf)
    assert code == 200, result
    assert result["branch_count"] > 0
    assert result["ce2026_left_open"] == 0
    assert result["newly_completed"] == result["quest_count"]
    saved = cms.store.get(42)
    for quest_id in (WORLD, BRANCH, CHAIN, CHAPTERLESS):
        assert saved.quest_log[quest_id]["state"] == QUEST_STATE_CLOSED

    code, again, _ = request(cms, "POST", PATH, {"reason": "Skip story"}, cookie, csrf)
    assert code == 200, again
    assert again["newly_completed"] == 0


def test_act_only_completion_skips_chapterless_quests(cms):
    cookie, csrf = login(cms)
    code, result, _ = request(cms, "POST", ACT_PATH, {"reason": "Skip acts"}, cookie, csrf)
    assert code == 200, result
    assert result["branch_count"] > 0
    saved = cms.store.get(42)
    assert saved.quest_log[WORLD]["state"] == QUEST_STATE_CLOSED
    assert saved.quest_log[BRANCH]["state"] == QUEST_STATE_CLOSED
    assert CHAPTERLESS not in saved.quest_log


def test_online_completion_updates_live_state_and_undo_replays_it(cms, online):
    server, s = online
    cookie, csrf = login(cms)
    code, result, _ = request(cms, "POST", PATH, {"reason": "Skip story"}, cookie, csrf)
    assert code == 200, result
    assert result["online"] is True
    assert result["newly_completed"] == result["quest_count"]
    for quest_id in (WORLD, BRANCH, CHAIN):
        assert s.gameplay_quest_log[quest_id].state == QUEST_STATE_CLOSED
    saved = cms.store.get(42)
    assert saved.quest_log[CHAIN]["state"] == QUEST_STATE_CLOSED

    code, undone, _ = request(cms, "POST", UNDO_PATH, {"reason": "Replay story"}, cookie, csrf)
    assert code == 200, undone
    assert undone["online"] is True
    assert undone["undone"] == result["quest_count"]
    assert WORLD not in s.gameplay_quest_log
    assert BRANCH not in s.gameplay_quest_log