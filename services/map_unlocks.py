"""Persistent map grants shared by quests, travel, chat and the CMS."""

from dso_server.gameplay.map_unlocks import (
    FULL_MOON_BLOODMOON_MAP_PREFIX,
    FULL_MOON_VARGULF_KILL_TASK_ID,
    NEW_MOON_REALM_QUEST_REQUIREMENTS,
    account_unlock_travel_map_ids, map_unlocking_quests, quest_map_unlocks,
    unlocked_travel_map_ids,
)
from dso_server.gameplay.map_event_state import map_key
from dso_server.gameplay.quest_content import QUEST_STATE_CLOSED
from dso_server.services.base import CharacterService


class MapUnlockService:
    def _account_level_unlocked_maps(self, character_id, character_level):
        """Return account-discovered destinations unlocked by a level-50 toon.

        Cardhun is authored with ``AccountUnlock`` in the travel-map table.
        Retail lets any character on that account enter from level 10 after
        one character reaches level 50. Resolve this from the account roster
        without turning the unlock into a fabricated character visit.
        """

        character_id = int(character_id)
        character_level = max(1, int(character_level))
        if character_level < 10:
            return ()

        account_has_level_50 = character_level >= 50
        registry = getattr(self, "account_registry", None)
        store = getattr(self, "account_store", None)
        if not account_has_level_50 and registry is not None and store is not None:
            ownership = registry.wallet_owner(character_id)
            if ownership is not None:
                for owned_id in ownership[1]:
                    profile = store.get_profile(owned_id)
                    level = int(getattr(profile, "level", 1) or 1)
                    if int(owned_id) == character_id:
                        level = max(level, character_level)
                    if level >= 50:
                        account_has_level_50 = True
                        break

        if not account_has_level_50:
            return ()
        return account_unlock_travel_map_ids(self.static_database_path)

    def _unlock_all_maps(self, s):
        with s.flow_lock:
            if (not s.connected or not s.gameplay_mode or s.gameplay_character is None
                    or not s.gameplay_initialization_sent or not s.gameplay_presence_ready
                    or s.gameplay_presence_departed or s.gameplay_exit_transition_started
                    or getattr(s, "retired", False)):
                raise ValueError("the character is not ready; try again after entering the map")
            s.gameplay_admin_all_maps = True
        # Doors are separate from travel access: quest-gated hub and dungeon
        # exits only appear when their authored event runs. Open the ones this
        # grant already satisfies in the loaded instance so no relog is needed.
        runtime = getattr(s, "gameplay_map_event_runtime", None)
        if runtime is not None:
            self._reveal_durable_exit_events(s, runtime)
        CharacterService._persist_gameplay_session(
            self, s, reason="admin unlocked all maps", flush=True)

    def _quest_unlock_maps(self, s, quest_id):
        grants = quest_map_unlocks(self.static_database_path, (quest_id,))
        with s.flow_lock:
            s.gameplay_unlocked_maps.update(grants)
        # The quest turn-in saves these grants with the closed quest and sends
        # its native QuestUpdate, which refreshes the client's quest access UI.

    def _map_quest_accessible(self, s, map_id):
        with s.flow_lock:
            if s.gameplay_admin_all_maps:
                return True
            character = s.gameplay_character
            closed = {q.casefold() for q, p in getattr(s, "gameplay_quest_log", {}).items()
                      if p.state == QUEST_STATE_CLOSED}
        if map_key(map_id).startswith(FULL_MOON_BLOODMOON_MAP_PREFIX):
            _accepted, _solved, tasks_done = self._quest_signal_facts(s)
            if FULL_MOON_VARGULF_KILL_TASK_ID not in tasks_done:
                return False
        # Release 225's New Moon MapConfig rows omit UnlockingQuest even
        # though each city portal is gated by its witch's quest. Enforce that
        # authored progression on direct and alternate map-entry requests too.
        required_new_moon_quest = next((
            quest_id
            for realm, quest_id in NEW_MOON_REALM_QUEST_REQUIREMENTS.items()
            if map_key(map_id).startswith(realm)
        ), None)
        if required_new_moon_quest is not None:
            accepted, _solved, _tasks = self._quest_signal_facts(s)
            if (
                required_new_moon_quest.casefold() not in closed
                and required_new_moon_quest.casefold() not in accepted
            ):
                return False
        if character is not None:
            account_maps = self._account_level_unlocked_maps(
                character.character_id, character.level,
            )
            if map_key(map_id) in {map_key(value) for value in account_maps}:
                return True
        requirements = map_unlocking_quests(self.static_database_path, map_id)
        return not requirements or any(q.casefold() in closed for q in requirements)

    def _travel_map_unlocked(self, s, map_id):
        from dso_server.gameplay.map_difficulty_state import resolve_map_access
        with s.flow_lock:
            character = s.gameplay_character
        if character is None:
            return False
        access = resolve_map_access(self.static_database_path, map_id,
                                    player_level=max(1, character.level))
        with s.flow_lock:
            known, admin_all_maps = tuple(s.gameplay_unlocked_maps), s.gameplay_admin_all_maps
        account_maps = self._account_level_unlocked_maps(
            character.character_id, character.level,
        )
        available = unlocked_travel_map_ids(
            self.static_database_path, (*known, *account_maps),
            admin_all_maps=admin_all_maps,
        )
        return (access.access_group_id in available or access.physical_map_id in available)
