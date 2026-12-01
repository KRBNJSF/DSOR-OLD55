"""Authored event-progress quest rewards advance the event, not the bag."""
from types import SimpleNamespace
import threading

import pytest

from dso_server.gameplay.event_system import load_event_catalog
from dso_server.paths import DEFAULT_STATIC_DB_PATH
from dso_server.protocol.reward_protocol import RewardDefinition
from dso_server.runtime.context import EVENT_SCHEDULE_PATH
from dso_server.services.character_server import CharacterServer
from dso_server.services.quests import QuestService

PROGRESS_ITEM = "e_new_02_progress_item"
ORDINARY_ITEM = "e_new_02_quest_witch_01a_dreamcatcher"


@pytest.fixture(autouse=True)
def bound_event_catalog(monkeypatch):
    # The real accessor resolves through the server composition, which a bare
    # service stub does not have.
    catalog = load_event_catalog(DEFAULT_STATIC_DB_PATH, EVENT_SCHEDULE_PATH)
    monkeypatch.setattr(
        CharacterServer, "_event_catalog", lambda _self: catalog,
    )
    return catalog


def service():
    return SimpleNamespace(static_database_path=DEFAULT_STATIC_DB_PATH)


def session(*, accepts=True):
    calls = []

    def callback(_session, collectible_id, amount):
        calls.append((collectible_id, amount))
        return accepts

    return SimpleNamespace(
        flow_lock=threading.RLock(),
        gameplay_event_progress_callback=callback,
    ), calls


def test_event_progress_reward_is_not_delivered_to_the_inventory():
    s, calls = session()
    rewards = (
        RewardDefinition("quest:q:progress", PROGRESS_ITEM, 5),
        RewardDefinition("quest:q:drop", ORDINARY_ITEM, 1),
    )
    remaining = QuestService._quest_split_event_progress_rewards(
        service(), s, rewards,
    )
    assert calls == [(PROGRESS_ITEM, 5)]
    assert [reward.item_id for reward in remaining] == [ORDINARY_ITEM]


def test_inactive_event_keeps_the_reward_as_an_item():
    # The event catalog knows the collectible but no event is running, so the
    # progress callback refuses it; the reward must still reach the player.
    s, calls = session(accepts=False)
    rewards = (RewardDefinition("quest:q:progress", PROGRESS_ITEM, 5),)
    remaining = QuestService._quest_split_event_progress_rewards(
        service(), s, rewards,
    )
    assert calls == [(PROGRESS_ITEM, 5)]
    assert [reward.item_id for reward in remaining] == [PROGRESS_ITEM]


def test_no_progress_callback_leaves_every_reward_alone():
    s = SimpleNamespace(
        flow_lock=threading.RLock(),
        gameplay_event_progress_callback=None,
    )
    rewards = (RewardDefinition("quest:q:progress", PROGRESS_ITEM, 5),)
    assert QuestService._quest_split_event_progress_rewards(
        service(), s, rewards,
    ) == rewards


def test_ordinary_quest_loot_is_untouched():
    s, calls = session()
    rewards = (RewardDefinition("quest:q:drop", ORDINARY_ITEM, 3),)
    assert QuestService._quest_split_event_progress_rewards(
        service(), s, rewards,
    ) == rewards
    assert calls == []
