"""Period history, idempotent settlement and reward/achievement delivery."""

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
import unittest

import pytest

from dso_server.services import ranking
from dso_server.services.character_server import CharacterServer
from dso_server.tests.fixtures.characters import character_profile, character_server
from dso_server.tests.test_achievement_rewards import amount, initialize
from dso_server.tests.test_ranking_boards import FakeEvent


FIRST, SECOND, THIRD = 200_000_001, 200_000_002, 200_000_003
NOW = datetime.now(timezone.utc).replace(microsecond=0)
OPEN, ENDED = NOW, NOW + timedelta(hours=2)


@pytest.fixture
def world(monkeypatch):
    case = unittest.TestCase()
    try:
        server = character_server(case, [
            character_profile(FIRST, "First", class_id=1),
            character_profile(SECOND, "Second", class_id=2),
            character_profile(THIRD, "Third", class_id=0),
        ])
        monkeypatch.setattr(CharacterServer, "_send_world_loot_state_batch",
                            staticmethod(lambda *args, **kwargs: None))
        monkeypatch.setattr(ranking, "RANKING_SNAPSHOT_SECONDS", 0.0)
        online = []
        server._active_gameplay_sessions = lambda: tuple(online)
        feeds = []
        original = server._achievement_feed

        def feed(s, kind, values, **kwargs):
            feeds.append((int(s.gameplay_character.character_id), kind, tuple(values)))
            return original(s, kind, values, **kwargs)

        server._achievement_feed = feed
        yield SimpleNamespace(server=server, online=online, feeds=feeds)
    finally:
        case.doCleanups()


def schedule(server, *events):
    server._ranking_event_catalog = lambda: SimpleNamespace(events=tuple(events))


def login(world, identity):
    session = initialize(world.server, identity)
    world.online.append(session)
    return session


# ---------------------------------------------------------------------------
# PvP and PvE seasons, honor periods
# ---------------------------------------------------------------------------

def test_pvp_season_rewards_season_honor_places(world):
    server = world.server
    schedule(server, FakeEvent(88, "pvp_seasons_event", NOW - timedelta(days=1), NOW + timedelta(hours=1)))
    first = login(world, FIRST)
    first.gameplay_honor_points = 500                    # Career honor before the season.
    server._ranking_tick(OPEN)
    first.gameplay_honor_points = 540
    second = initialize(server, SECOND)                  # Plays, then logs out.
    second.gameplay_honor_points = 10
    server._persist_gameplay_session(second, reason="client disconnect", flush=True)
    server._ranking_on_pvp_match_settled(first, match_mode=0, honor=40, outcome="won", kills=2, deaths=0)
    server._ranking_tick(ENDED)
    store = server._ranking_store()
    assert [(row.character_id, row.score) for row in store.history("pvp.overall", "event:88")] == [
        (FIRST, 40), (SECOND, 10)]
    assert [(row.character_id, row.stats) for row in store.history("pvp.solo", "event:88")] == [
        (FIRST, (40, 1, 0, 0, 2, 0))]
    assert amount(first, "box_pvp_leaderboard_overall_1st") == 1
    second = {value.character_id: value for value in store.entitlements()}[SECOND]
    assert second.items == (("box_pvp_leaderboard_overall_2nd", 1),)
    assert second.achievement_status == "none" and world.feeds == []


def test_pve_season_settles_solo_and_group_overall_tables(world):
    server = world.server
    schedule(server, FakeEvent(99, "pve_season_event", NOW - timedelta(days=1), NOW + timedelta(hours=1)))
    server._ranking_tick(OPEN)
    store = server._ranking_store()
    for board, identity, value in (("pw.0.0", FIRST, 900), ("pw.0.0", SECOND, 800),
                                   ("pw.3.1", THIRD, 50)):
        store.improve_score(board, "event:99", identity, score=value,
                            stats=(value, 1, 2, 3, 600, 100, 1, 5, 3))
    store.improve_score("pw.0.0", "all", THIRD, score=99999, stats=(99999, 0, 0, 0, 1, 1, 1, 5, 3))
    server._ranking_tick(ENDED)
    rewards = {(value.board, value.character_id): value.items for value in store.entitlements()}
    assert rewards == {
        ("pve.overall.0", FIRST): (("box_leaderboard_overall_1st", 1),),
        ("pve.overall.0", SECOND): (("box_leaderboard_overall_2nd", 1),),
        ("pve.overall.1", THIRD): (("box_leaderboard_overall_group_1st", 1),),
    }
    assert [(row.character_id, row.stats) for row in store.history("pw.0.0", "event:99")] == [
        (FIRST, (900, 1, 2, 3, 600, 100, 1, 5, 3)), (SECOND, (800, 1, 2, 3, 600, 100, 1, 5, 3))]
    assert [(row.character_id, row.score) for row in store.history("pve.overall.0", "event:99")] == [
        (FIRST, 150), (SECOND, 125)]


def test_daily_period_closes_into_history_and_reopens_from_new_totals(world):
    server = world.server
    schedule(server)
    day = datetime(2026, 10, 26, 10, tzinfo=timezone.utc)
    first = login(world, FIRST)
    first.gameplay_honor_points = 100
    server._ranking_tick(day)
    first.gameplay_honor_points = 130
    first.gameplay_pvp_matches_won = 1
    server._ranking_tick(day + timedelta(hours=14, minutes=1))   # 00:01 next day.
    store = server._ranking_store()
    assert [(row.character_id, row.stats) for row in store.history("honor.daily", "day:2026-10-26")] == [
        (FIRST, (30, 1, 0, 0, 0, 0))]
    assert store.settlement("honor.daily", "day:2026-10-26") is not None
    assert store.period("honor.daily", "day:2026-10-27").state == "open"
    assert store.baselines("day:2026-10-27")[FIRST][0] == 130
    assert store.period("honor.weekly", "week:2026-W44").state == "open"
    assert store.entitlements() == ()
