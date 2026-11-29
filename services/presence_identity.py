"""Active-session discovery and persistent remote title selection."""

from __future__ import annotations

from dso_server.runtime.context import *
from dso_server.runtime.transport import Session


class PresenceIdentityService:
    """Small identity helpers shared by presence and social services."""

    def _map_session_candidates(self, map_id: str | None):
        """Sessions plausibly on ``map_id`` -- a superset, cheap to obtain.

        Presence events used to scan *every* session on the server even though
        only same-map sessions can matter. At 1000 sessions a scan returned 24
        relevant peers, so ~97% of the work was wasted, and it is paid per move
        packet, making the broadcast path O(N^2).

        Correctness rests on the invalidation token, not on remembering to
        update the index at every call site -- a first attempt wired
        ``gameplay_map`` assignments by hand and broke immediately, because not
        every service that assigns it inherits this mixin. ``Session`` now bumps
        a class-level counter on assignment instead, so the token below catches
        every map change from anywhere, tests included. Session count covers
        connects and disconnects.

        The index is still only a hint: the caller re-checks ``gameplay_map``
        in its predicate, so over-inclusion is harmless.
        """

        sessions = self.sessions
        if map_id is None:
            return tuple(sessions.values())
        token = (len(sessions), Session.map_generation)
        if getattr(self, "_map_index_token", None) != token:
            # Buckets are lists, not sets: callers depend on sessions arriving
            # in `self.sessions` insertion order (presence announcements are
            # asserted in that order), and a set would scramble it.
            index: dict = {}
            for session in tuple(sessions.values()):
                index.setdefault(session.gameplay_map, []).append(session)
            self._sessions_by_map = index
            self._map_index_token = token
        return tuple(self._sessions_by_map.get(map_id, ()))

    @staticmethod
    def _gameplay_instance_key(session: Session) -> tuple:
        physical_map_id = str(session.gameplay_map or '')
        access_group_id = str(
            getattr(
                session,
                'gameplay_map_access_group_id',
                None,
            )
            or getattr(session, 'gameplay_map_access_id', None)
            or physical_map_id
        ).casefold()
        return (
            physical_map_id,
            access_group_id,
            max(int(getattr(session, 'gameplay_map_difficulty', 0)),
                int(getattr(session, 'gameplay_scaling_difficulty', 0))),
            getattr(session, 'gameplay_instance_id', ''),
        )

    def _select_dungeon_instance(self, s, map_access):
        """Private dungeon runs; only a group member can supply an existing run."""
        from uuid import uuid4
        from dso_server.gameplay.boss_encounter_policy import load_map_encounter_policy
        registry = getattr(self, "_pvp_matchmaking", None)
        character = getattr(s, "gameplay_character", None)
        match = (
            registry.match_for_character(int(character.character_id))
            if registry is not None and character is not None
            else None
        )
        if match is not None and str(match.map_id) == str(s.gameplay_map or ""):
            # Battleground maps use ClosedPVE templates, but a match is a
            # single shared world. Assign its stable instance key before the
            # encounter and remote-player presence are assembled; otherwise
            # each arriving duelist gets a private dungeon instance and never
            # sees (or shares combat state with) the other participant.
            s.gameplay_instance_id = f"pvp-match-{int(match.match_id)}"
            return
        policy = load_map_encounter_policy(self.static_database_path, s.gameplay_map)
        if policy.area_type.casefold() not in {'closedpve', 'boss'}:
            s.gameplay_instance_id = ''
            return
        store = getattr(self, 'social_store', None)
        group = store.group_for(s.gameplay_character.character_id) if store else None
        s.gameplay_instance_id = ''
        target = self._gameplay_instance_key(s)[:-1]
        # Serialize selection and include sessions that are still initializing.
        # Two group members can enter together before either is presence-ready;
        # searching only active sessions gave each a different private run.
        with self.gameplay_world_lock:
            newest_peer = None
            newest_created_at = 0.0
            if group:
                for peer in self._map_session_candidates(s.gameplay_map):
                    if (
                        peer is s
                        or not peer.connected
                        or not peer.gameplay_mode
                        or peer.gameplay_presence_departed
                        or peer.gameplay_character is None
                        or self._gameplay_instance_key(peer)[:-1] != target
                    ):
                        continue
                    other = store.group_for(
                        peer.gameplay_character.character_id
                    )
                    peer_instance_id = str(
                        getattr(peer, "gameplay_instance_id", "") or ""
                    )
                    if (
                        other is None
                        or other.group_id != group.group_id
                        or not peer_instance_id
                    ):
                        continue
                    runtime = getattr(
                        peer, "gameplay_map_event_runtime", None
                    )
                    runtime_key = tuple(
                        getattr(runtime, "instance_key", ()) or ()
                    )
                    if runtime_key[:4] != self._gameplay_instance_key(peer):
                        # A reconnecting session can already have its new run
                        # identity while still holding the old runtime until
                        # world attachment. Do not let that stale sealed
                        # runtime split simultaneous party re-entry IDs.
                        runtime = None
                    if (
                        getattr(runtime, "run_completed", False)
                        or getattr(runtime, "reentry_sealed", False)
                    ):
                        # Keep existing players in the run, but send later
                        # arrivals into a fresh instance after its clear or
                        # re-entry gate.
                        continue
                    created_at = float(
                        getattr(runtime, "created_at", 0.0) or 0.0
                    )
                    if (
                        newest_peer is None
                        or created_at > newest_created_at
                    ):
                        newest_peer = peer
                        newest_created_at = created_at
            if newest_peer is not None:
                s.gameplay_instance_id = str(
                    getattr(newest_peer, "gameplay_instance_id", "") or ""
                )
            else:
                s.gameplay_instance_id = uuid4().hex

    def _group_peers_in_instance(self, source, peers=()):
        """Nearby active sessions in the source character's current group."""

        store = getattr(self, "social_store", None)
        character = getattr(source, "gameplay_character", None)
        group = (
            store.group_for(character.character_id)
            if store is not None and character is not None else None
        )
        if group is None:
            return ()
        source_move = getattr(source, "gameplay_last_move", None)
        result = []
        seen_characters = {int(character.character_id)}
        for peer in tuple(peers):
            peer_character = getattr(peer, "gameplay_character", None)
            if (
                peer is source
                or peer_character is None
                or not peer.connected
                or not peer.gameplay_mode
                or peer.gameplay_presence_departed
                or self._gameplay_instance_key(peer)
                != self._gameplay_instance_key(source)
                or int(peer_character.character_id) in seen_characters
            ):
                continue
            other = store.group_for(peer_character.character_id)
            if other is None or other.group_id != group.group_id:
                continue
            peer_move = getattr(peer, "gameplay_last_move", None)
            if source_move is not None and peer_move is not None:
                distance = math.hypot(
                    source_move.relative_position[0]
                    - peer_move.relative_position[0],
                    source_move.relative_position[2]
                    - peer_move.relative_position[2],
                )
                if distance > PLAYER_ACTIVITY_VICINITY_RADIUS:
                    continue
            result.append(peer)
            seen_characters.add(int(peer_character.character_id))
        return tuple(result)

    def _boss_encounter_player_count(self, source) -> int:
        """Count active players sharing the boss's current map instance.

        Private dungeon bosses scale to members of the same group and run.
        Public map bosses scale to players on the same selected map access.
        The count is captured when the shared combat state is first built and
        clamped to the retail five-player party limit.
        """

        from dso_server.gameplay.boss_balance import (
            MAX_BOSS_PARTY_SIZE,
            normalize_boss_player_count,
        )

        character = getattr(source, "gameplay_character", None)
        if character is None:
            return 1
        store = getattr(self, "social_store", None)
        group = (
            store.group_for(int(character.character_id))
            if store is not None else None
        )
        group_id = int(group.group_id) if group is not None else 0
        instance_key = self._gameplay_instance_key(source)
        instance_id = str(
            getattr(source, "gameplay_instance_id", "") or ""
        )
        private_instance = bool(instance_id)
        map_id = str(getattr(source, "gameplay_map", "") or "")
        for peer in self._map_session_candidates(map_id):
            if (
                peer is source
                or not peer.connected
                or not peer.gameplay_mode
                or peer.gameplay_presence_departed
                or self._gameplay_instance_key(peer) != instance_key
                or str(getattr(peer, "gameplay_instance_id", "") or "")
                != instance_id
            ):
                continue
            peer_character = getattr(peer, "gameplay_character", None)
            if peer_character is None:
                continue
            if private_instance:
                peer_group = store.group_for(
                    int(peer_character.character_id)
                ) if store else None
                if (
                    not group_id
                    or peer_group is None
                    or int(peer_group.group_id) != group_id
                ):
                    continue
            combat = getattr(peer, "gameplay_combat_state", None)
            encounter = getattr(combat, "encounter", None)
            if encounter is not None and str(encounter.map_id) == map_id:
                return normalize_boss_player_count(
                    getattr(encounter, "boss_player_count", 1)
                )
        count = 0
        seen = set()
        for peer in (source, *self._map_session_candidates(
            getattr(source, "gameplay_map", None)
        )):
            peer_character = getattr(peer, "gameplay_character", None)
            if peer_character is None:
                continue
            if peer is not source and (
                not peer.connected
                or not peer.gameplay_mode
                or peer.gameplay_presence_departed
            ):
                continue
            character_id = int(peer_character.character_id)
            if character_id in seen:
                continue
            if self._gameplay_instance_key(peer) != instance_key:
                continue
            peer_instance_id = str(
                getattr(peer, "gameplay_instance_id", "") or ""
            )
            if peer_instance_id != instance_id:
                continue
            if private_instance:
                peer_group = store.group_for(character_id) if store else None
                if (
                    not group_id
                    or peer_group is None
                    or int(peer_group.group_id) != group_id
                ):
                    continue
            seen.add(character_id)
            count += 1
            if count >= MAX_BOSS_PARTY_SIZE:
                break
        return normalize_boss_player_count(count)

    def _active_gameplay_sessions(
            self, *, map_id: str | None = None,
            excluding: Session | None = None,
            instance_of: Session | None = None) -> tuple[Session, ...]:
        instance_key = (
            CharacterService._gameplay_instance_key(instance_of)
            if instance_of is not None
            else None
        )
        return tuple(
            session
            for session in self._map_session_candidates(map_id)
            if (
                session is not excluding
                and session.connected
                and session.gameplay_mode
                and session.gameplay_initialization_sent
                and session.gameplay_presence_ready
                and not session.gameplay_presence_departed
                and session.gameplay_character is not None
                and (map_id is None or session.gameplay_map == map_id)
                and (
                    instance_key is None
                    or CharacterService._gameplay_instance_key(session)
                    == instance_key
                )
            )
        )

    @staticmethod
    def _handle_update_show_player_overhead_icons(s: Session, payload: bytes) -> None:
        try:
            request = decode_update_show_player_overhead_icons(
                payload, s.current_message_bit_length
            )
        except ValueError as exc:
            print(f"[{GAMEPLAY_SERVICE_NAME}] rejected UpdateShowPlayerOverheadIcons: {exc}")
            return
        # A settings request can only change its authenticated local player.
        if request.actor_id != LOCAL_PLAYER_ACTOR_ID or s.gameplay_character is None:
            print(f"[{GAMEPLAY_SERVICE_NAME}] rejected UpdateShowPlayerOverheadIcons: invalid local actor")
            return
        with s.flow_lock:
            s.gameplay_client_command_state[UPDATE_SHOW_PLAYER_OVERHEAD_ICONS_COMMAND] = request
        CharacterService._accept_gameplay_state_command(
            s, UPDATE_SHOW_PLAYER_OVERHEAD_ICONS_COMMAND
        )
        CharacterService._send_player_overhead_icons_to(s, s, LOCAL_PLAYER_ACTOR_ID)
        if s.gameplay_presence_callback is not None:
            s.gameplay_presence_callback(s, ("overhead_icons", request.visible))

    @staticmethod
    def _send_player_overhead_icons_to(
        viewer: Session, source: Session, actor_id: int,
    ) -> None:
        with source.flow_lock:
            request = source.gameplay_client_command_state.get(
                UPDATE_SHOW_PLAYER_OVERHEAD_ICONS_COMMAND
            )
            # Preserve the PvP default until the client supplies its setting.
            if request is None and not source.gameplay_pvp_enabled:
                return
            visible = request.visible if request is not None else True
        viewer.send_reliable_ordered(
            encode_update_show_player_overhead_icons(visible, actor_id=actor_id),
            track=True,
            label=f"player-overhead-{actor_id}",
        )

    @staticmethod
    def _handle_set_title(s: Session, payload: bytes) -> None:
        request = decode_set_title_request(
            payload, s.current_message_bit_length
        )
        achievement_title = (
            request.achievement_title if request.title_type == 1 else ""
        )
        with s.flow_lock:
            s.gameplay_client_command_state[SET_TITLE_COMMAND] = request
            s.gameplay_title_type = int(request.title_type)
            s.gameplay_achievement_title = achievement_title
        CharacterService._accept_gameplay_state_command(s, SET_TITLE_COMMAND)
        if s.gameplay_presence_callback is not None:
            # RemotePlayerInfo safely refreshes already registered peers.
            s.gameplay_presence_callback(s, "appearance")
        callback = s.gameplay_persist_callback
        if callback is not None:
            callback(s, "title display changed", True)
        print(
            f"[{GAMEPLAY_SERVICE_NAME}] set title display mode "
            f"{request.title_type} for the active character"
        )
