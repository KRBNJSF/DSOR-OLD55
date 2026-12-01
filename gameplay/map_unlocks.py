"""Character map discovery and authored quest requirements for map access."""

from contextlib import closing
from functools import lru_cache
import sqlite3
from dso_server.persistence.static_schema_compat import connect_with_legacy_maps

from dso_server.gameplay.map_event_state import map_key
from dso_server.gameplay.quest_content import QUEST_STATE_CLOSED


NEW_MOON_REALM_QUEST_REQUIREMENTS = {
    "e_newmoon_blakborg_white_dun": "e-new-02-witch-06a-n",
    "e_newmoon_blakborg_black_dun": "e-new-02-witch-06b-n",
}
NEW_MOON_PORTAL_QUEST_REQUIREMENTS = {
    "e_new_02_witch_a_06_portal": "e-new-02-witch-06a-n",
    "e_new_02_witch_b_06_portal": "e-new-02-witch-06b-n",
}
FULL_MOON_BLOODMOON_MAP_PREFIX = "e_fullmoon_varholm_blood_dun"
FULL_MOON_BLOODMOON_PORTAL_EVENT_IDS = frozenset({
    "e_ful_02_bloodmoon_portal",
    "e_ful_02_bloodmoon_portal_sequence",
})
FULL_MOON_VARGULF_KILL_TASK_ID = (
    "e-ful-02-bloodmoon-03-n:e-ful-02-bloodmoon-03-kill-01"
)


@lru_cache(maxsize=4)
def map_unlock_catalog(path):
    with closing(connect_with_legacy_maps(f"file:{path}?mode=ro", uri=True)) as db:
        travel = tuple(str(row[0]) for row in db.execute(
            'SELECT Id FROM _Template_TravelMap WHERE IsLive<>0 AND HasTravelPoint<>0 '
            'ORDER BY MapLookupIndex, rowid'))
        accesses = tuple((str(a), str(g), str(q or "")) for a, g, q in db.execute(
            'SELECT Id, AccessGroup, UnlockingQuest FROM _Template_MapAccessGroup'))
    return travel, accesses


@lru_cache(maxsize=4)
def account_unlock_travel_map_ids(path):
    """Travel destinations authored for account-level discovery.

    R225 marks Cardhun with ``_Template_TravelMap.AccountUnlock``. The flag
    makes that destination discoverable by every character on an account
    after the account-level requirement is met; it is separate from a
    character's saved map visits.
    """

    with closing(connect_with_legacy_maps(f"file:{path}?mode=ro", uri=True)) as db:
        columns = {str(row[1]) for row in db.execute(
            'PRAGMA table_info("_Template_TravelMap")'
        )}
        if "AccountUnlock" not in columns:
            return ()
        return tuple(str(row[0]) for row in db.execute(
            'SELECT Id FROM _Template_TravelMap '
            'WHERE IsLive<>0 AND COALESCE(AccountUnlock, 0)<>0 '
            'ORDER BY MapLookupIndex, rowid'
        ))


@lru_cache(maxsize=4)
def _live_map_access_ids(path):
    """Return live map IDs, including maps that have no travel point.

    A map can still have a one-time ``UnlockKeyId`` even when it is not a
    fast-travel destination. Its discovery bit must reach the client so the
    client remembers that the door has already been opened.
    """

    with closing(connect_with_legacy_maps(f"file:{path}?mode=ro", uri=True)) as db:
        return tuple(str(row[0]) for row in db.execute(
            'SELECT Id FROM _Template_TravelMap WHERE IsLive<>0 '
            'ORDER BY MapLookupIndex, rowid'))


def restored_map_unlocks(saved, current_maps=()):
    # Legacy saves establish only their last location, never the old global
    # testing travel list. Keep real discoveries separate from admin access.
    return {map_key(value) for value in (
        *getattr(saved, "unlocked_maps", ()),
        getattr(saved, "map_id", ""), getattr(saved, "map_access_id", ""),
        *current_maps,
    ) if value}


@lru_cache(maxsize=4)
def all_map_access_ids(path):
    """Every authored access ID and group, the discovery set of all-maps."""

    _travel, accesses = map_unlock_catalog(str(path))
    return frozenset(
        value for access, group, _quest in accesses for value in (access, group)
        if value
    )


def gate_unlocked_maps(path, unlocked_maps, *, admin_all_maps=False):
    """Return the discovery set map gates evaluate for this character.

    Admin all-maps access is an operator grant, not a set of visited maps.
    Expanding it here (rather than persisting every catalog ID as a visit)
    keeps saved discoveries real while still opening quest-gated doors.
    """

    if admin_all_maps:
        return all_map_access_ids(str(path))
    return frozenset(unlocked_maps)


def quest_map_unlocks(path, closed_quests):
    closed = {str(q).casefold() for q in closed_quests}
    return {map_key(value) for access, group, quest in map_unlock_catalog(str(path))[1]
            if quest and quest.casefold() in closed for value in (access, group) if value}


def saved_quest_map_unlocks(path, saved):
    return quest_map_unlocks(path, (
        quest for quest, progress in getattr(saved, "quest_log", {}).items()
        if int(progress.get("state", -1)) == QUEST_STATE_CLOSED
    ))


def unlocked_travel_map_ids(path, unlocked_maps, *, admin_all_maps=False):
    travel, accesses = map_unlock_catalog(str(path))
    if admin_all_maps:
        return travel
    known = {map_key(value) for value in unlocked_maps}
    known.update(map_key(group) for access, group, _ in accesses if map_key(access) in known)
    return tuple(map_id for map_id in travel if map_key(map_id) in known)


def discovered_map_access_ids(path, unlocked_maps, *, admin_all_maps=False):
    """Return discovered map IDs for the client's access bitset.

    ``HasTravelPoint`` controls whether a map can be selected for fast travel;
    it does not control whether the client should remember that its one-time
    door key has already unlocked the map. Keep those two lists separate.
    """

    if admin_all_maps:
        # Admin travel access retains its existing scope. The access bits for
        # ordinary visited maps below include no-travel-point key doors.
        return unlocked_travel_map_ids(
            str(path), (), admin_all_maps=True,
        )
    known = {map_key(value) for value in unlocked_maps}
    accesses = map_unlock_catalog(str(path))[1]
    known.update(
        map_key(group)
        for access, group, _ in accesses
        if map_key(access) in known
    )
    return tuple(
        map_id for map_id in _live_map_access_ids(str(path))
        if map_key(map_id) in known
    )


def map_unlocking_quests(path, map_id):
    key = map_key(map_id)
    rows = map_unlock_catalog(str(path))[1]
    # Prefer the exact access configuration; a group can contain several tiers.
    exact = tuple(quest for access, _, quest in rows if map_key(access) == key)
    return tuple(q for q in (exact or tuple(
        quest for _, group, quest in rows if map_key(group) == key
    )) if q)
