"""Movement, actor discovery, world loot, and vicinity state."""

from __future__ import annotations

from contextlib import contextmanager
import os
import sys
import threading
import time
import traceback
from typing import Final

from dso_server.protocol.consumable_protocol import load_instant_consumable_definition
from dso_server.protocol.world_loot_protocol import (
    COMMON_YARN_ITEM_TEMPLATE,
    REALM_FRAGMENT_ITEM_TEMPLATE,
    inventory_loot_text_type,
)
from dso_server.protocol.currency_protocol import GAME_CURRENCY_BY_WIRE_ID
from dso_server.protocol.gameplay_protocol import MOVE_COMMAND
from dso_server.protocol.membership_protocol import (
    DELUXE_MEMBERSHIP, PREMIUM_MEMBERSHIP, membership_is_active,
)

from dso_server.runtime.context import *
from dso_server.runtime import progression_queue
from dso_server.runtime.transport import Session
from dso_server.gameplay.boss_encounter_policy import (
    APPROACH_BOSS_MAPS, PARALLEL_WORLD_BOSS_ENTRANCE_VISUALS,
    boss_entrance_presentation, is_boss_rank,
    load_map_encounter_policy,
)
from dso_server.gameplay.map_event_state import (
    BLOODMOON_LEADER_TEMPLATES,
    BLOODMOON_MAP_ID,
)
from dso_server.services import movement_validation
from dso_server.gameplay.status_modifier_runtime import (
    evaluate_active_status_modifiers, load_status_modifier_catalog,
    snapshot_player_modifier_sources,
)

_PERSISTENT_SCRIPTED_ACTORS = frozenset({
    "a0001_champion_undead_mage_01",
    "a0005_champion_grimmag_01_q_waytogrimmagstone_03",
})
# World-item registration (NewItem) and pickup (DiscardItem) share the client's
# ItemManager table, so both publish under one session lock. That lock also
# covers the pickup's persistence request, presence callback and socket sends,
# which can take far longer than a movement tick. The movement path therefore
# waits only briefly and retries on the next move: the visibility reconcile is
# idempotent, and waiting here used to park the session's ingress worker for as
# long as the holder needed -- every later move, pickup and skill command
# queued behind it and the client stopped updating entirely.
WORLD_LOOT_LOCK_WAIT_SECONDS: Final = max(
    0.01, float(os.environ.get("DSO_WORLD_LOOT_LOCK_WAIT_SECONDS", "0.2"))
)
WORLD_LOOT_MOVEMENT_LOCK_WAIT_SECONDS: Final = max(
    0.001,
    float(os.environ.get("DSO_WORLD_LOOT_MOVEMENT_LOCK_WAIT_SECONDS", "0.01")),
)
_WORLD_LOOT_LOCK_SKIP_LOG_INTERVAL_SECONDS: Final = 2.0
# Silver Essence and Shining Silver Essence are event ammunition in static.db4
# and are authored with AutoPickUp=None. Let active Premium/Deluxe accounts
# collect these event-only resources when they enter the regular pickup radius.
_PREMIUM_EVENT_ESSENCE_ITEM_TEMPLATES = frozenset({
    "e_ful_01_silver_essence_01",
    "e_ful_02_shining_silver_essence_01",
})
_DTU_SUPERCHEST_AUTO_PICKUP_TEMPLATES = frozenset({
    "jewel_unique_damage_grouphpreg_increasedresource_common",
    "jewel_unique_damage_groupresourcereg_increasedhp_common",
    "premium_teaser_one_week",
})


class _WorldLootLockOwner:
    """Owner bookkeeping for the session's world-item serialization lock.

    ``threading.RLock`` cannot report its owner, so a contended wait used to be
    invisible: the ingress worker parked in ``with pickup_lock`` with nothing in
    the log naming who held it or what it was doing. Recording the owner here
    lets the bounded wait name the holder and dump its stack instead.
    """

    __slots__ = ("depth", "ident", "label", "name", "since")

    def __init__(self) -> None:
        self.ident: int | None = None
        self.name = ""
        self.label = ""
        self.since = 0.0
        self.depth = 0

# Boss entrances may be farther from the map entry than ordinary vicinity.
_MAP_WIDE_VISIBILITY_RADIUS = 100000.0
_FORTRESS_GRIMMAG_MAP = "a0005_start_fortress_dun"
_FORTRESS_GRIMMAG_TEMPLATE = "a0005_champion_grimmag_01_q_waytogrimmagstone_03"
_FORTRESS_GRIMMAG_VISIBILITY_ENTER_RADIUS = MONSTER_VISIBILITY_ENTER_RADIUS
_FORTRESS_GRIMMAG_VISIBILITY_EXIT_RADIUS = 85.0
_SMALL_CRYPT_MAP = "a0008_crypt_dun"
_SMALL_CRYPT_CAPTAIN_TEMPLATE = "a0008_normal_champion_crypt_undead"
_TORSROND_MAP = "b1101_pve"
_TORSROND_CAPTAIN_TEMPLATE = "b1101_s_soulless_norseman_q_soullessflood03"
_WILDFOREST_CRYPT_EXIT_MAP = "a0302_wildforest"
_WILDFOREST_NEFERTARI_GUARD_TEMPLATE = (
    "a0302_normal_s_undead_mage_q_cultpath01"
)
# The Wild Forest entrance is about 138 units from this Crypt Exit guardian.
# Announce it on entry so the authored actor is not missed by the client.
_WILDFOREST_GUARD_VISIBILITY_ENTER_RADIUS = 250.0
_WILDFOREST_GUARD_VISIBILITY_EXIT_RADIUS = 275.0
_WILDHERZ_CAVERNS_MAP = "a0303_wildcave"
_WILDHERZ_YACHAK_TEMPLATE = (
    "a0303_normal_g_beastman_stag_q_goddessreawakening05"
)
_TEGAN_GRAVE_MAP = "a0601_defiledsanctum"
_TEGAN_GRAVE_SMITH_TEMPLATE = (
    "a0601_normal_g_undead_mage_q_tegangravesmith"
)
_TEGAN_GRAVE_SMITH_VISIBILITY_ENTER_RADIUS = 120.0
_TEGAN_GRAVE_SMITH_VISIBILITY_EXIT_RADIUS = 135.0
_MISTY_RIDGE_MAP = "f4101_pve"
_MISTY_RIDGE_GREAT_GNOME_SHAMAN_TEMPLATE = (
    "f4101_normal_s_gnome_shaman_thegreatelevator_02"
)
_PIRILTIDAG_MAP = "f4102_dun"
_PIRILTIDAG_SLAVKOFF_TEMPLATE = (
    "f4102_normal_g_dark_dwarf_q_reconnaissance05"
)
# The authored Slavkoff spawn is about 157 units from the map entry. Send his
# mob payload before vicinity registration so the client does not leave the
# scene actor as an unrendered placeholder if it skips ActorRequest.
_PIRILTIDAG_SLAVKOFF_VISIBILITY_ENTER_RADIUS = 250.0
_PIRILTIDAG_SLAVKOFF_VISIBILITY_EXIT_RADIUS = 275.0
_F4202_DRAGON_FORGE_MAP = "f4202_dun"
_F4202_DRAGON_FORGE_QUEST_MOB_TEMPLATES = frozenset({
    "f4202_normal_g_engineer_q_dragonsforge_02",
    "f4202_normal_g_dragon_brood_warrior_destoryworldsheart_04",
})
# These authored quest targets are far from the f4202 entry. Keep their
# NewMonster payloads available along the route so the client renders them.
_F4202_DRAGON_FORGE_VISIBILITY_ENTER_RADIUS = 250.0
_F4202_DRAGON_FORGE_VISIBILITY_EXIT_RADIUS = 275.0
_TIME_HARP_MAP = "c2302_dun"
_TIME_HARP_QUEST_MOB_TEMPLATES = frozenset({
    "c2302_normal_g_gorgon_q_templeofeternity_03a",
    "c2302_normal_g_gorgon_q_templeofeternity_03a_scale",
    "c2302_normal_g_gorgon_q_templeofeternity_03b",
    "c2302_normal_g_gorgon_q_templeofeternity_03b_scale",
    "c2302_normal_g_lobster_q_templeofeternity_03",
    "c2302_normal_g_lobster_q_templeofeternity_03_scale",
})
_REWRITE_HISTORY_MAP = "c2303_dun"
_REWRITE_HISTORY_QUEST_MOB_TEMPLATES = frozenset({
    "c2303_normal_g_gorgon_q_rewritehistory_03",
    "c2303_normal_g_gorgon_q_rewritehistory_03_scale",
    "c2303_normal_g_lobster_q_rewritehistory_03",
    "c2303_normal_g_lobster_q_rewritehistory_03_scale",
})


@contextmanager
def _rollback_uncommitted_world_pickup_heal(
        combat, actor_id, healed, restored_resource=None):
    '''Undo a speculative globe heal after item/generation validation fails.'''

    committed = [False]
    try:
        yield committed
    finally:
        if (
            not committed[0]
            and combat is not None
            and actor_id is not None
            and healed is not None
        ):
            previous, current, _maximum = healed
            recovered = max(0, int(current) - int(previous))
            if recovered > 0:
                with combat.lock:
                    health = combat.player_health.get(int(actor_id))
                    if health is not None:
                        maximum = max(1, int(health[1]))
                        health[0] = min(
                            maximum,
                            max(0, int(health[0]) - recovered),
                        )
                        if int(actor_id) == int(combat.player_actor_id):
                            combat.player_current_health = int(health[0])
            if restored_resource is not None:
                before, after = restored_resource
                with combat.lock:
                    resource = combat.player_resource.get(int(actor_id))
                    if resource is not None:
                        resource[0] = max(0.0, resource[0] - max(0.0, after - before))


class WorldService:
    """Movement, actor discovery, world loot, and vicinity state."""

    @staticmethod
    def _monster_publication_lock(s):
        lock = getattr(s, "gameplay_monster_publication_lock", None)
        if lock is not None:
            return lock
        # Keep lightweight Session stand-ins usable in offline tooling;
        # production sessions initialize the lock in transport.py.
        with s.flow_lock:
            lock = getattr(s, "gameplay_monster_publication_lock", None)
            if lock is None:
                lock = threading.RLock()
                s.gameplay_monster_publication_lock = lock
        return lock

    @staticmethod
    def _pending_entrance_actor_ids(s, combat):
        runtime = getattr(s, "gameplay_map_event_runtime", None)
        if combat is None or runtime is None or runtime.map_id.casefold() not in APPROACH_BOSS_MAPS:
            return frozenset()
        with runtime.lock:
            if "boss_spawn" in runtime.running:
                return frozenset()
        with combat.lock:
            return frozenset(
                actor_id for actor_id, monster in combat.monsters.items()
                if is_boss_rank(monster.rank_id)
            )

    @staticmethod
    def _monster_visibility_radius(encounter, combat, actor_id, *, exiting=False):
        """Return the visibility boundary for an actor on this map."""

        monster = (
            combat.monsters.get(int(actor_id))
            if combat is not None
            else None
        )
        if (
            encounter is not None
            and encounter.map_id.casefold() == BLOODMOON_MAP_ID
            and monster is not None
            and monster.template_id.casefold() in BLOODMOON_LEADER_TEMPLATES
        ):
            # Keep these quest actors registered while the player follows
            # their minimap markers across the map.
            return _MAP_WIDE_VISIBILITY_RADIUS
        if (
            monster is not None
            and encounter is not None
            and is_boss_rank(monster.rank_id)
            and load_map_encounter_policy(
                encounter.static_database_path, encounter.map_id
            ).is_boss_room
        ):
            # Arena entrances can be farther than the ordinary vicinity
            # radius. Do not discard a freshly published boss mid-entrance.
            return _MAP_WIDE_VISIBILITY_RADIUS
        if (
            encounter is not None
            and encounter.map_id.casefold() == _FORTRESS_GRIMMAG_MAP
            and monster is not None
            and monster.template_id.casefold() == _FORTRESS_GRIMMAG_TEMPLATE
        ):
            return (
                _FORTRESS_GRIMMAG_VISIBILITY_EXIT_RADIUS
                if exiting
                else _FORTRESS_GRIMMAG_VISIBILITY_ENTER_RADIUS
            )
        if (
            encounter is not None
            and encounter.map_id.casefold() == _PIRILTIDAG_MAP
            and monster is not None
            and monster.template_id.casefold()
            == _PIRILTIDAG_SLAVKOFF_TEMPLATE
        ):
            return (
                _PIRILTIDAG_SLAVKOFF_VISIBILITY_EXIT_RADIUS
                if exiting
                else _PIRILTIDAG_SLAVKOFF_VISIBILITY_ENTER_RADIUS
            )
        if (
            encounter is not None
            and encounter.map_id.casefold() == _WILDFOREST_CRYPT_EXIT_MAP
            and monster is not None
            and monster.template_id.casefold()
            == _WILDFOREST_NEFERTARI_GUARD_TEMPLATE
        ):
            return (
                _WILDFOREST_GUARD_VISIBILITY_EXIT_RADIUS
                if exiting
                else _WILDFOREST_GUARD_VISIBILITY_ENTER_RADIUS
            )
        if (
            encounter is not None
            and encounter.map_id.casefold() == _TEGAN_GRAVE_MAP
            and monster is not None
            and monster.template_id.casefold() == _TEGAN_GRAVE_SMITH_TEMPLATE
        ):
            return (
                _TEGAN_GRAVE_SMITH_VISIBILITY_EXIT_RADIUS
                if exiting
                else _TEGAN_GRAVE_SMITH_VISIBILITY_ENTER_RADIUS
            )
        if (
            encounter is not None
            and encounter.map_id.casefold() == _F4202_DRAGON_FORGE_MAP
            and monster is not None
            and monster.template_id.casefold()
            in _F4202_DRAGON_FORGE_QUEST_MOB_TEMPLATES
        ):
            return (
                _F4202_DRAGON_FORGE_VISIBILITY_EXIT_RADIUS
                if exiting
                else _F4202_DRAGON_FORGE_VISIBILITY_ENTER_RADIUS
            )
        if (
            encounter is not None
            and encounter.map_id.casefold() == _REWRITE_HISTORY_MAP
            and monster is not None
            and monster.template_id.casefold()
            in _REWRITE_HISTORY_QUEST_MOB_TEMPLATES
        ):
            # Quest spawns are spread across disconnected map islands. Keep
            # them announced and alive while the player travels between them.
            return _MAP_WIDE_VISIBILITY_RADIUS
        return (
            MONSTER_VISIBILITY_EXIT_RADIUS
            if exiting
            else MONSTER_VISIBILITY_ENTER_RADIUS
        )

    @staticmethod
    def _monster_groups_within_radius(
            encounter, *, world_position, actor_ids, positions,
            radius: float, extra_groups=(), radius_for_actor=None):
        """Build runtime group subsets from individually-near actors.

        Spawn groups remain useful packet batches, but their center and most
        distant member are not visibility boundaries.  Treating them as such
        made one near member reveal a full group or made one distant member
        block every other member.  This helper applies the distance predicate
        per current actor transform, then retains groups only for encoding.
        """

        candidates = {int(actor_id) for actor_id in actor_ids}
        if not candidates:
            return ()
        player_x = float(world_position[0])
        player_z = float(world_position[2])
        groups = []
        authored = encounter.groups if encounter is not None else ()
        for original in (*authored, *extra_groups):
            selected = original.actor_id_set.intersection(candidates)
            if not selected:
                continue
            nearby = {
                actor_id
                for actor_id in selected
                for position in (positions.get(actor_id),)
                if (
                    position is not None
                    and (
                        (float(position[0]) - player_x) ** 2
                        + (float(position[2]) - player_z) ** 2
                    ) <= max(
                        0.0,
                        float(
                            radius_for_actor(actor_id)
                            if radius_for_actor is not None
                            else radius
                        ),
                    ) ** 2 + 1e-9
                )
            }
            if not nearby:
                continue
            runtime = original.runtime_subset(
                nearby, positions=positions
            )
            if runtime is not None:
                groups.append(runtime)
        return tuple(groups)

    @staticmethod
    def _new_monster_batch_for_viewer(s, combat, batch, *, label: str):
        """Strip NewMonster commands this client has already been sent.

        The client asserts outright on a duplicate actor registration, so a
        second NewMonster for a live actor id does not merely waste bandwidth -
        it fails ``GameWorld::NewMonster`` and leaves an actor without an
        effect module, which crashes the client on the next frame. Several
        paths reserve an id and encode a batch outside the session lock, so a
        reservation alone cannot prove the actor was never published. Keep an
        explicit sent ledger and drop repeats here, at the single choke point
        every monster spawn goes through.
        """

        if combat is None:
            return batch
        from dso_server.gameplay.mortis_arena import released_spawn_batch
        batch = released_spawn_batch(combat, batch)
        commands = tuple(batch.commands)
        startup_overrides = {}
        presentation_changed = False
        with s.flow_lock:
            if s.gameplay_combat_state is not combat:
                return batch
            sent = s.gameplay_new_monster_sent_actor_ids
            kept = []
            duplicates = []
            new_monsters = 0
            for command in commands:
                if isinstance(command, NewMonsterServerCommand):
                    new_monsters += 1
                    actor_id = int(command.value.actor_id)
                    if actor_id in sent:
                        duplicates.append(actor_id)
                        continue
                    map_id = combat.encounter.map_id.casefold()
                    if (
                        (
                            map_id in APPROACH_BOSS_MAPS
                            or map_id in PARALLEL_WORLD_BOSS_ENTRANCE_VISUALS
                        )
                        and is_boss_rank(command.value.rank)
                    ):
                        visual, duration = boss_entrance_presentation(
                            combat.encounter.static_database_path,
                            command.value.template_id,
                            map_id=map_id,
                        )
                        move = getattr(s, "gameplay_last_move", None)
                        spawn_tick = int(getattr(s, "gameplay_chase_server_tick", 0) or (
                            move.start_tick if move is not None else 0
                        )) & 0xFFFFFFFF
                        command = NewMonsterServerCommand(replace(
                            command.value, template_id=visual, field_c4=spawn_tick,
                        ))
                        startup_overrides[actor_id] = duration
                        presentation_changed = True
                    team = (
                        combat.monster_team(actor_id)
                        if getattr(combat, "template_teams", None)
                        or getattr(combat, "monster_teams", None) else None
                    )
                    if team is not None:
                        # An arena team's structure: carry its team, and show
                        # it hostile only to the other side (the same faction
                        # remap as enemy minions, presence_visuals.py).
                        hostile = combat.player_teams.get(
                            int(getattr(s, "gameplay_remote_actor_id", 0) or 0)
                        ) != team
                        command = NewMonsterServerCommand(replace(
                            command.value,
                            field_e0=int(team),
                            placement=replace(
                                command.value.placement,
                                field_00=0x00010001 if hostile else 0x00010004,
                                field_08=2 if hostile else 0,
                            ),
                        ))
                        presentation_changed = True
                    sent.add(actor_id)
                kept.append(command)
        published_actor_ids = tuple(
            int(command.value.actor_id) for command in kept
            if isinstance(command, NewMonsterServerCommand)
        )
        if published_actor_ids:
            with combat.lock:
                combat.begin_monster_spawn(
                    published_actor_ids, startup_overrides=startup_overrides,
                )
        if duplicates:
            print(
                f"[{GAMEPLAY_SERVICE_NAME}] suppressed duplicate NewMonster for "
                f"actor(s) {sorted(set(duplicates))} on "
                f"{getattr(getattr(combat, 'encounter', None), 'map_id', '?')} "
                f"({label}); the client already created them"
            )
        if not duplicates and not presentation_changed:
            return batch
        if new_monsters and not any(
            isinstance(command, NewMonsterServerCommand) for command in kept
        ):
            # Every actor in this batch was already published, and the
            # permanent status effects travel with NewMonster. Nothing here
            # would create anything the client does not already have.
            return None
        if not kept:
            return None
        return MonsterSpawnBatch(tuple(kept))

    @staticmethod
    def _publish_monster_spawn_batch(
            viewer, combat, batch, *, label: str):
        """Keep the client registration reservation ordered with its write."""

        with CharacterService._monster_publication_lock(viewer):
            batch = CharacterService._new_monster_batch_for_viewer(
                viewer, combat, batch, label=label,
            )
            if batch is not None:
                WorldService._send_monster_spawn_batch(
                    viewer, batch, label=label,
                )
            return batch

    @staticmethod
    def _send_monster_spawn_batch(
        viewer,
        batch: MonsterSpawnBatch,
        *,
        label: str = "monster-spawn-batch",
        max_chunk_bytes: int = 1000,
    ) -> None:
        """Send a MonsterSpawnBatch without UDP packet fragmentation.

        DSO retail client drops fragmented 0x85 gameplay datagrams. If an
        oversized batch (e.g. multiple monsters with elite/champion status effects)
        exceeds max_chunk_bytes, split it into smaller standalone MonsterSpawnBatch
        sub-batches so each datagram fits comfortably within TAIL_FRAG_SIZE (1232).
        """
        if batch is None or not batch.commands:
            return
        packet, packet_bits = encode_monster_spawn_batch(batch)
        if len(packet) <= max_chunk_bytes:
            viewer.send_reliable_ordered(
                (packet, packet_bits),
                track=True,
                label=label,
            )
            return

        current_commands = []
        for cmd in batch.commands:
            test_commands = list(current_commands)
            test_commands.append(cmd)
            test_pkt, _ = encode_monster_spawn_batch(MonsterSpawnBatch(tuple(test_commands)))
            if len(test_pkt) > max_chunk_bytes and current_commands:
                sub_pkt, sub_bits = encode_monster_spawn_batch(MonsterSpawnBatch(tuple(current_commands)))
                viewer.send_reliable_ordered(
                    (sub_pkt, sub_bits),
                    track=True,
                    label=label,
                )
                current_commands = [cmd]
            else:
                current_commands = test_commands

        if current_commands:
            sub_pkt, sub_bits = encode_monster_spawn_batch(MonsterSpawnBatch(tuple(current_commands)))
            viewer.send_reliable_ordered(
                (sub_pkt, sub_bits),
                track=True,
                label=label,
            )

    @staticmethod
    def _forget_published_monsters(s, actor_ids) -> None:
        """Release actor ids from the sent ledger once the client drops them.

        ``_new_monster_batch_for_viewer`` refuses to publish an actor twice
        because the client asserts on a duplicate registration. That ledger
        must shrink in lockstep with the client's own actor table, otherwise a
        monster that was culled and later re-enters the vicinity would never be
        created again and would stay invisible while still alive and blocking
        every clear gate. Call this on every path that sends a discard, in the
        same critical section that edits ``gameplay_spawned_monster_actor_ids``.
        """

        forgotten = tuple(int(actor_id) for actor_id in actor_ids)
        if not forgotten:
            return
        s.gameplay_new_monster_sent_actor_ids.difference_update(forgotten)

    @staticmethod
    def _monster_vicinity_state(combat, group):
        """Build retail's MonsterUpdate* -> ActorsEnterVicinity snapshot."""

        monsters_by_actor = {
            int(command.value.actor_id): command.value
            for command in group.spawn_batch.commands
            if isinstance(command, NewMonsterServerCommand)
        }
        with combat.lock:
            updates = tuple(
                MonsterUpdateServerCommand(
                    MonsterUpdate(
                        field_20=max(
                            0, int(combat.monster_health.get(actor_id, 0))
                        ),
                        field_28=max(
                            1, int(combat.monsters[actor_id].maximum_health)
                        ),
                        # R225's three-word MonsterUpdate carries the level in
                        # its third word. NewMonster uses field_9c for that
                        # release; field_98 is absent from its R225 wire body
                        # and remains zero on these server-built actors.
                        field_30=int(
                            monsters_by_actor[actor_id].field_9c
                        ),
                        field_34=0,
                        field_38=100,
                    ),
                    actor_id,
                )
                for actor_id in group.actor_ids
                if actor_id in monsters_by_actor
            )
        return MonsterVicinityBatch(
            updates=updates,
            vicinity=group.vicinity.value,
            vicinity_actor_id=group.vicinity.actor_id,
        )

    @staticmethod
    def _send_monster_vicinity(s: Session, combat, group, *, label: str) -> None:
        # Dense event waves exceed one datagram. Keep MonsterUpdate and
        # ActorsEnterVicinity in one ordered transaction, fragmented to the
        # client's MTU, or a lost oversized packet blocks all later replies.
        packet, bits = encode_monster_vicinity_batch(
            CharacterService._monster_vicinity_state(combat, group)
        )
        CharacterService._send_world_loot_state_batch(s, packet, bits, label=label)

    @staticmethod
    def _cull_distant_monster_groups(
            s: Session,
            wire_position: tuple[float, float, float]) -> tuple[int, ...]:
        # A cull must not overtake a NewMonster whose sent-ledger reservation
        # was made but whose ordered socket write has not happened yet.
        with CharacterService._monster_publication_lock(s):
            return CharacterService._cull_distant_monster_groups_locked(
                s, wire_position,
            )

    @staticmethod
    def _cull_distant_monster_groups_locked(
            s: Session,
            wire_position: tuple[float, float, float]) -> tuple[int, ...]:
        """Discard actors beyond the visibility exit hysteresis boundary."""

        chase_timer = None
        with s.flow_lock:
            encounter = s.gameplay_monster_encounter
            combat = s.gameplay_combat_state
            if encounter is None or combat is None:
                return ()
            world_position = encounter.coordinate_frame.wire_to_world(
                wire_position
            )
            spawned = set(s.gameplay_spawned_monster_actor_ids)
            sent = set(s.gameplay_new_monster_sent_actor_ids)
            announced = set(s.gameplay_announced_monster_actor_ids)
            standalone = s.gameplay_presence_callback is None

        # Session visibility and map-world transforms are separate ownership
        # domains. Never wait for the shared map lock while monopolising the
        # session flow lock: projectile resolution takes the map lock first
        # and commits its timer state afterward, which otherwise forms AB/BA.
        with combat.lock:
            current_positions = dict(combat.monster_positions)
            persistent_scripted = {
                actor_id
                for actor_id in announced
                if (
                    combat.monsters.get(actor_id) is not None
                    and (
                        combat.monsters[actor_id].template_id.casefold()
                        in _PERSISTENT_SCRIPTED_ACTORS
                    )
                )
            }
        forgotten = {
            actor_id
            for actor_id in announced
            if actor_id not in persistent_scripted
            for position in (current_positions.get(actor_id),)
            if (
                position is None
                or (
                    (float(position[0]) - float(world_position[0])) ** 2
                    + (float(position[2]) - float(world_position[2])) ** 2
                ) > CharacterService._monster_visibility_radius(
                    encounter, combat, actor_id, exiting=True
                ) ** 2 + 1e-9
            )
        }
        discarded = forgotten.intersection(sent)
        forgotten_unspawned = (forgotten.intersection(spawned)) - sent
        if not forgotten:
            return ()
        discarded_actor_ids = tuple(sorted(discarded))
        # Visibility is per client, but health/transforms are map-world state.
        # Never reset health, statuses, or transforms merely because the last
        # viewer walked out of range.
        with combat.lock:
            if discarded_actor_ids and standalone:
                combat.deactivate_monsters(
                    discarded_actor_ids, reset=False
                )
            map_has_background_work = bool(
                combat.player_summons or combat.has_regenerating_players
            )

        with s.flow_lock:
            # A map transfer may have completed while the detached map
            # snapshot was inspected. Stale culling must not edit the new
            # map's registration sets or cancel its simulation owner.
            if (
                s.gameplay_combat_state is not combat
                or s.gameplay_monster_encounter is not encounter
            ):
                return ()
            s.gameplay_spawned_monster_actor_ids.difference_update(
                discarded | forgotten_unspawned
            )
            CharacterService._forget_published_monsters(s, discarded)
            for actor_id in forgotten:
                s.gameplay_delivered_monster_positions.pop(actor_id, None)
            s.gameplay_announced_monster_actor_ids.difference_update(
                forgotten
            )
            s.gameplay_requested_actor_ids.difference_update(forgotten)
            s.gameplay_monsters_spawned = bool(
                s.gameplay_spawned_monster_actor_ids
            )
            s.gameplay_vicinity_announced = bool(
                s.gameplay_announced_monster_actor_ids
            )
            if (
                not s.gameplay_monsters_spawned
                and not map_has_background_work
            ):
                chase_timer = s.gameplay_chase_timer
                s.gameplay_chase_timer = None
                s.gameplay_chase_last_at = None
        if chase_timer is not None:
            chase_timer.cancel()
        if discarded_actor_ids:
            packet = encode_discard_monster_batch(discarded_actor_ids)
            s.send_reliable_ordered(
                packet,
                track=True,
                label="monster-discard-outside-vicinity",
            )
            print(
                f"[{GAMEPLAY_SERVICE_NAME}] discarded distant monster actors "
                f"{discarded_actor_ids}; active radius="
                f"{MONSTER_VISIBILITY_EXIT_RADIUS:.1f}"
            )
        if (
            s.gameplay_presence_callback is not None
            # Cancelling the simulation owner must always offer the map to a
            # peer. These two conditions are not the same: monsters that were
            # announced but never spawned leave ``discarded_actor_ids`` empty
            # while the branch above still retires the worker, which left the
            # map with no owner and no re-election event.
            and (discarded_actor_ids or chase_timer is not None)
        ):
            s.gameplay_presence_callback(
                s, ("monster_visibility_changed",)
            )
        return discarded_actor_ids

    @staticmethod
    def _handle_gameplay_move(s: Session, payload: bytes) -> None:
        move = decode_move(payload)
        if CharacterService._player_victim_feature_locked(s, "movement"):
            # The local client predicts movement. Silently dropping Move
            # leaves it walking while the server holds its old position. A
            # revive animation can produce many input packets in a row, so
            # correct to the frozen transform once per revive window instead
            # of repeatedly snapping the client back on every packet.
            with s.flow_lock:
                previous_move = s.gameplay_last_move
                frame = s.gameplay_coordinate_frame
                if frame is None and s.gameplay_combat_state is not None:
                    frame = s.gameplay_combat_state.encounter.coordinate_frame
                if previous_move is None and frame is not None and s.gameplay_spawn_position is not None:
                    previous_move = Move.from_values(
                        frame.world_to_wire(s.gameplay_spawn_position),
                        0.0, 0.0, 0.0, move.start_tick, 0,
                    )
                s.gameplay_chase_server_tick = CharacterService._next_session_tick(
                    s.gameplay_chase_server_tick
                )
                revive_lock_until = float(
                    getattr(s, "gameplay_revive_movement_until", 0.0)
                )
                if revive_lock_until > 0.0:
                    correction_needed = (
                        float(getattr(
                            s,
                            "gameplay_revive_movement_correction_until",
                            0.0,
                        )) != revive_lock_until
                    )
                    if correction_needed:
                        s.gameplay_revive_movement_correction_until = (
                            revive_lock_until
                        )
                else:
                    correction_needed = True
                stopped = (
                    replace(previous_move, scalar_byte=0, duration_ticks=0,
                            start_tick=move.start_tick)
                    if previous_move is not None and correction_needed else None
                )
                if stopped is not None:
                    s.gameplay_last_move = stopped
            CharacterService._accept_gameplay_state_command(s, MOVE_COMMAND)
            if stopped is not None:
                s.send_unreliable_sequenced(
                    encode_move(stopped, actor_id=LOCAL_PLAYER_ACTOR_ID)
                )
                if frame is not None:
                    s.send_reliable_ordered(
                        encode_force_transform_batch(ForceTransform(
                            frame.wire_to_world(stopped.relative_position), stopped.yaw,
                        ), actor_id=CharacterService._respawn_actor_id(s)),
                        track=True, label="player-locked-movement-correction",
                    )
            return
        correction = None
        cancel_home_teleport = False
        with s.flow_lock:
            s.gameplay_revive_movement_correction_until = 0.0
            previous_move = s.gameplay_last_move
            previous_move_received_at = float(
                getattr(s, "gameplay_last_move_received_at", 0.0) or 0.0
            )
            refusal = movement_validation.check_move(s, move)
            if refusal is None:
                s.gameplay_last_move = move
                accepted_move_at = server_time() / 1000.0
                s.gameplay_last_move_received_at = accepted_move_at
            else:
                # Retain the last valid server position and periodically send
                # a correction while the client continues to predict locally.
                now = time.perf_counter()
                frame = s.gameplay_coordinate_frame
                if frame is None and s.gameplay_combat_state is not None:
                    frame = s.gameplay_combat_state.encounter.coordinate_frame
                kept = s.gameplay_last_move
                if (
                    kept is None
                    and frame is not None
                    and s.gameplay_spawn_position is not None
                ):
                    kept = Move.from_values(
                        frame.world_to_wire(s.gameplay_spawn_position),
                        0.0, 0.0, 0.0, move.start_tick, 0,
                    )
                    s.gameplay_last_move = kept
                if (
                    kept is not None
                    and frame is not None
                    and now - s.gameplay_move_correction_at
                    >= movement_validation.CORRECTION_INTERVAL
                ):
                    s.gameplay_move_correction_at = now
                    correction = (
                        replace(
                            kept,
                            scalar_byte=0,
                            duration_ticks=0,
                            start_tick=move.start_tick,
                        ),
                        frame,
                    )
            teleport_state = getattr(
                s, "gameplay_home_teleport_state", None
            )
            if teleport_state is not None:
                initial_position = teleport_state.get("initial_position")
                if initial_position is None:
                    teleport_state["initial_position"] = move.relative_position
                else:
                    dx = move.relative_position[0] - initial_position[0]
                    dz = move.relative_position[2] - initial_position[2]
                    distance = math.hypot(dx, dz)
                    elapsed = time.perf_counter() - float(
                        teleport_state.get("start_time", 0.0)
                    )
                    if distance > 0.5 or (
                        move.scalar_byte > 0 and elapsed > 0.15
                    ):
                        cancel_home_teleport = True
            s.gameplay_chase_server_tick = CharacterService._next_session_tick(
                s.gameplay_chase_server_tick
            )
        if cancel_home_teleport:
            CharacterService._cancel_home_teleport(s, "player movement")
        if refusal is not None:
            CharacterService._accept_gameplay_state_command(s, MOVE_COMMAND)
            if correction is not None:
                stopped, frame = correction
                print(
                    f"[{GAMEPLAY_SERVICE_NAME}] refused move: {refusal}; "
                    f"corrected to {stopped.relative_position}"
                )
                s.send_unreliable_sequenced(
                    encode_move(stopped, actor_id=LOCAL_PLAYER_ACTOR_ID)
                )
                s.send_reliable_ordered(
                    encode_force_transform_batch(
                        ForceTransform(
                            frame.wire_to_world(stopped.relative_position),
                            stopped.yaw,
                        ),
                        actor_id=CharacterService._respawn_actor_id(s),
                    ),
                    track=True,
                    label="player-invalid-movement-correction",
                )
                if s.gameplay_presence_callback is not None:
                    s.gameplay_presence_callback(
                        s, ("move_correction", stopped)
                    )
            return
        CharacterService._accept_gameplay_state_command(s, MOVE_COMMAND)
        if not s.gameplay_move_echo_deferred:
            # Once the movement tick covers this session the echo travels in
            # its per-tick batch (services/presence_movement.py).
            update = encode_move(move, actor_id=LOCAL_PLAYER_ACTOR_ID)
            s.send_unreliable_sequenced(update)
        # Resolve player-contact hazards as soon as the validated position is
        # accepted. Vicinity discovery and monster culling can do substantial
        # work on this movement path, so running collision after those steps
        # made a fast crossing appear to damage the player seconds later.
        CharacterService._check_trigger_volumes(
            s,
            move.relative_position,
            previous_wire_position=(
                previous_move.relative_position
                if previous_move is not None
                else None
            ),
        )
        if (getattr(s, "gameplay_match", None) is not None
                and s.gameplay_match_callback is not None):
            # Battleground objectives (CTF flags and bases) react to the
            # accepted position; see services/battleground_objectives.py.
            s.gameplay_match_callback(s, ("match_moved", move.relative_position))
        if s.gameplay_presence_callback is not None:
            s.gameplay_presence_callback(s, 'move')
        if VERBOSE_PACKET_LOGGING:
            print(
                f"[{GAMEPLAY_SERVICE_NAME}] applied MoveCommand: "
                f"relative={move.relative_position}, ticks="
                f"{move.start_tick}+{move.duration_ticks}; sent "
                "authoritative 0x005f update"
            )
        if move.scalar_byte != 0:
            CharacterService._cancel_mount_cast(s, 'movement interrupted cast')
        CharacterService._cull_distant_monster_groups(
            s, move.relative_position
        )
        nearby_groups = ()
        proactive_actor_ids = set()
        with s.flow_lock:
            encounter = s.gameplay_monster_encounter
            combat = s.gameplay_combat_state
            announced_actor_ids = set(
                s.gameplay_announced_monster_actor_ids
            )
            spawned_actor_ids = set(
                s.gameplay_spawned_monster_actor_ids
            )
        if encounter is not None and combat is not None:
            with combat.lock:
                alive_actor_ids = set(combat.alive_actor_ids)
                current_positions = dict(combat.monster_positions)
                proactive_actor_ids = {
                    actor_id
                    for actor_id in alive_actor_ids
                    if (
                        combat.monsters.get(actor_id) is not None
                        and (
                            (
                                encounter.map_id.casefold()
                                == _FORTRESS_GRIMMAG_MAP
                                and combat.monsters[actor_id].template_id.casefold()
                                == _FORTRESS_GRIMMAG_TEMPLATE
                            )
                            or (
                                encounter.map_id.casefold() == _SMALL_CRYPT_MAP
                                and combat.monsters[actor_id].template_id.casefold()
                                == _SMALL_CRYPT_CAPTAIN_TEMPLATE
                            )
                            or (
                                encounter.map_id.casefold() == _TORSROND_MAP
                                and combat.monsters[actor_id].template_id.casefold()
                                == _TORSROND_CAPTAIN_TEMPLATE
                            )
                            or (
                                encounter.map_id.casefold()
                                == _WILDFOREST_CRYPT_EXIT_MAP
                                and combat.monsters[actor_id].template_id.casefold()
                                == _WILDFOREST_NEFERTARI_GUARD_TEMPLATE
                            )
                            or (
                                encounter.map_id.casefold() == _WILDHERZ_CAVERNS_MAP
                                and combat.monsters[actor_id].template_id.casefold()
                                == _WILDHERZ_YACHAK_TEMPLATE
                            )
                            or (
                                encounter.map_id.casefold() == _TEGAN_GRAVE_MAP
                                and combat.monsters[actor_id].template_id.casefold()
                                == _TEGAN_GRAVE_SMITH_TEMPLATE
                            )
                            or (
                                encounter.map_id.casefold() == _MISTY_RIDGE_MAP
                                and combat.monsters[actor_id].template_id.casefold()
                                == _MISTY_RIDGE_GREAT_GNOME_SHAMAN_TEMPLATE
                            )
                            or (
                                encounter.map_id.casefold() == _PIRILTIDAG_MAP
                                and combat.monsters[actor_id].template_id.casefold()
                                == _PIRILTIDAG_SLAVKOFF_TEMPLATE
                            )
                            or (
                                encounter.map_id.casefold()
                                == _F4202_DRAGON_FORGE_MAP
                                and combat.monsters[actor_id].template_id.casefold()
                                in _F4202_DRAGON_FORGE_QUEST_MOB_TEMPLATES
                            )
                            or (
                                encounter.map_id.casefold() == _TIME_HARP_MAP
                                and combat.monsters[actor_id].template_id.casefold()
                                in _TIME_HARP_QUEST_MOB_TEMPLATES
                            )
                            or (
                                encounter.map_id.casefold()
                                == _REWRITE_HISTORY_MAP
                                and combat.monsters[actor_id].template_id.casefold()
                                in _REWRITE_HISTORY_QUEST_MOB_TEMPLATES
                            )
                            or (
                                encounter.map_id.casefold() == BLOODMOON_MAP_ID
                                and combat.monsters[actor_id].template_id.casefold()
                                in BLOODMOON_LEADER_TEMPLATES
                            )
                        )
                    )
                }
            player_world = encounter.coordinate_frame.wire_to_world(
                move.relative_position
            )
            nearby_groups = CharacterService._monster_groups_within_radius(
                encounter,
                world_position=player_world,
                actor_ids=(
                    (alive_actor_ids - announced_actor_ids
                     - CharacterService._pending_entrance_actor_ids(s, combat))
                    | (proactive_actor_ids - spawned_actor_ids)
                ),
                positions=current_positions,
                radius=MONSTER_VISIBILITY_ENTER_RADIUS,
                extra_groups=combat.runtime_groups,
                radius_for_actor=lambda actor_id: (
                    CharacterService._monster_visibility_radius(
                        encounter, combat, actor_id
                    )
                ),
            )
        with s.flow_lock:
            if (
                s.gameplay_combat_state is not combat
                or s.gameplay_monster_encounter is not encounter
            ):
                nearby_groups = ()
                proactive_spawn_ids = set()
            else:
                # These authored quest and champion actors can be missing if
                # the client does not request them after vicinity registration.
                # Publish them before vicinity and reserve their IDs so late
                # ActorRequests cannot create duplicates.
                proactive_spawn_ids = {
                    actor_id
                    for group in nearby_groups
                    for actor_id in group.actor_ids
                    if actor_id in proactive_actor_ids
                    and actor_id not in s.gameplay_new_monster_sent_actor_ids
                }
                for group in nearby_groups:
                    s.gameplay_announced_monster_actor_ids.update(
                        group.actor_ids
                    )
                s.gameplay_requested_actor_ids.update(proactive_spawn_ids)
                s.gameplay_vicinity_announced = bool(
                    s.gameplay_announced_monster_actor_ids
                )
        for group in nearby_groups:
            grimmag_ids = tuple(
                actor_id
                for actor_id in group.actor_ids
                if (
                    combat.monsters.get(actor_id) is not None
                    and combat.monsters[actor_id].template_id.casefold()
                    == _FORTRESS_GRIMMAG_TEMPLATE
                )
            )
            if grimmag_ids:
                print(
                    f"[{GAMEPLAY_SERVICE_NAME}] announced fortress Grimmag "
                    f"actor(s) {grimmag_ids} to {s.addr}"
                )
            spawn_ids_in_group = proactive_spawn_ids.intersection(
                group.actor_id_set
            )
            if spawn_ids_in_group:
                scripted_group = group.runtime_subset(
                    spawn_ids_in_group,
                    positions=current_positions,
                )
                if scripted_group is not None:
                    batch = CharacterService._publish_monster_spawn_batch(
                        s, combat, scripted_group.spawn_batch,
                        label="authored-priority-monster-spawn",
                    )
                else:
                    batch = None
                if batch is not None:
                    with s.flow_lock:
                        s.gameplay_spawned_monster_actor_ids.update(
                            scripted_group.actor_ids
                        )
                        s.gameplay_monsters_spawned = True
                    sent_monster_levels = tuple(
                        (
                            command.value.actor_id,
                            command.value.template_id,
                            command.value.field_9c,
                        )
                        for command in batch.commands
                        if isinstance(command, NewMonsterServerCommand)
                    )
                    delivered_positions = {
                        actor_id: current_positions[actor_id]
                        for actor_id in scripted_group.actor_ids
                        if actor_id in current_positions
                    }
                    print(
                        f"[{GAMEPLAY_SERVICE_NAME}] proactively sent authored "
                        f"priority NewMonster actor(s) "
                        f"{scripted_group.actor_ids} at "
                        f"{tuple(delivered_positions.values())!r} to {s.addr}; "
                        f"template/level={sent_monster_levels!r}"
                    )
            # Register the selected champion before vicinity creates the
            # client's placeholder. Other monsters keep the ordinary
            # vicinity-then-ActorRequest flow.
            CharacterService._send_monster_vicinity(
                s, combat, group,
                label="monster-actors-enter-vicinity",
            )
            if spawn_ids_in_group and scripted_group is not None:
                with combat.lock:
                    combat.activate_monsters(scripted_group.actor_ids)
                with s.flow_lock:
                    if s.gameplay_combat_state is combat:
                        s.gameplay_delivered_monster_positions.update(
                            delivered_positions
                        )
            if VERBOSE_PACKET_LOGGING:
                print(
                    f"[{GAMEPLAY_SERVICE_NAME}] announced nearby monster actors "
                    f"{group.actor_ids} inside "
                    f"{MONSTER_VISIBILITY_ENTER_RADIUS:.1f}-unit enter radius"
                )
        if nearby_groups and s.gameplay_presence_callback is not None:
            s.gameplay_presence_callback(
                s,
                (
                    "monster_groups_announced",
                    tuple(
                        actor_id
                        for group in nearby_groups
                        for actor_id in group.actor_ids
                    ),
                ),
            )
        CharacterService._check_map_companions(s, move.relative_position)
        CharacterService._reconcile_world_loot_visibility(
            s,
            move.relative_position,
            wait_seconds=WORLD_LOOT_MOVEMENT_LOCK_WAIT_SECONDS,
        )
        CharacterService._pickup_nearby_auto_loot(
            s, move.relative_position
        )

    @staticmethod
    def _handle_actor_request(s: Session, payload: bytes) -> None:
        decoded = decode_simple_gameplay_command(payload)
        spawn_batch = None
        spawned_actor_ids = ()
        rejected_for_distance = False
        with s.flow_lock:
            s.gameplay_client_command_state[0x001C] = decoded
            encounter = s.gameplay_monster_encounter
            combat = s.gameplay_combat_state
            last_move = s.gameplay_last_move

        actor_id = int(decoded.value)
        if combat is not None:
            with combat.lock:
                actor_is_alive = combat.monster_health.get(actor_id, 0) > 0
                actor_position = combat.monster_positions.get(actor_id)
                original_group = combat.group_for_actor(actor_id)
        else:
            original_group = (
                encounter.group_for_actor(actor_id)
                if encounter is not None else None
            )
            actor_is_alive = bool(
                original_group is not None
                and actor_id in original_group.actor_ids
            )
            actor_position = None
        if decoded.value in CharacterService._pending_entrance_actor_ids(s, combat):
            return
        requested_group = (
            original_group.runtime_subset(
                {actor_id},
                positions=(
                    {actor_id: actor_position}
                    if actor_position is not None else None
                ),
            )
            if (
                original_group is not None
                and actor_is_alive
            )
            else None
        )
        actor_is_near = False
        player_world = None
        if encounter is not None:
            if last_move is not None:
                player_world = encounter.coordinate_frame.wire_to_world(
                    last_move.relative_position
                )
            elif s.gameplay_spawn_position is not None:
                player_world = tuple(float(v) for v in s.gameplay_spawn_position)
        if (
            requested_group is not None
            and decoded.value in requested_group.actor_ids
            and player_world is not None
        ):
            if actor_position is not None:
                actor_is_near = (
                    (float(actor_position[0]) - float(player_world[0])) ** 2
                    + (float(actor_position[2]) - float(player_world[2])) ** 2
                ) <= CharacterService._monster_visibility_radius(
                    encounter, combat, decoded.value, exiting=True
                ) ** 2 + 1e-9

        activate_actor_ids = ()
        with s.flow_lock:
            if (
                s.gameplay_combat_state is not combat
                or s.gameplay_monster_encounter is not encounter
            ):
                requested_group = None
                rejected_for_distance = True
            elif (
                original_group is not None
                and not actor_is_alive
            ):
                # Dead map-world actors remain dead until the encounter is
                # explicitly reset. A late client ActorRequest must not
                # recreate their visual object.
                s.gameplay_announced_monster_actor_ids.discard(
                    decoded.value
                )
                s.gameplay_requested_actor_ids.discard(decoded.value)
                rejected_for_distance = True
            elif (
                requested_group is not None
                and decoded.value
                in s.gameplay_announced_monster_actor_ids
                and not actor_is_near
            ):
                # Requests are serial and may arrive after the player crossed
                # the enter boundary. Honor the wider exit boundary, but
                # reject only this actor if it has genuinely left.
                s.gameplay_announced_monster_actor_ids.discard(decoded.value)
                s.gameplay_requested_actor_ids.discard(decoded.value)
                s.gameplay_vicinity_announced = bool(
                    s.gameplay_announced_monster_actor_ids
                )
                rejected_for_distance = True
            if (
                requested_group is not None
                and actor_is_near
                and decoded.value in s.gameplay_announced_monster_actor_ids
            ):
                s.gameplay_requested_actor_ids.add(decoded.value)
                if (
                    decoded.value
                    not in s.gameplay_spawned_monster_actor_ids
                ):
                    spawn_batch = requested_group.spawn_batch
                    spawned_actor_ids = requested_group.actor_ids
                    activate_actor_ids = requested_group.actor_ids
                    # Not visible yet: map workers read this set, and must not
                    # send Move/attacks before NewMonster has its ordered
                    # slot (below). A repeated or concurrent ActorRequest is
                    # deduplicated by _new_monster_batch_for_viewer's ledger.
        CharacterService._accept_gameplay_state_command(s, 0x001C)
        if (
            original_group is None
            and s.gameplay_presence_callback is not None
        ):
            s.gameplay_presence_callback(
                s, ("actor_request", decoded.value)
            )
        if rejected_for_distance:
            print(
                f"[{GAMEPLAY_SERVICE_NAME}] ignored late ActorRequest for "
                f"{decoded.value}: actor left "
                f"{MONSTER_VISIBILITY_EXIT_RADIUS:.1f}-unit exit radius"
            )
        if spawn_batch is not None:
            spawn_batch = CharacterService._publish_monster_spawn_batch(
                s, combat, spawn_batch, label="monster-spawn-batch",
            )
        if spawn_batch is not None:
            # Keep the visibility publication here, after NewMonster has an
            # ordered slot, so map workers cannot send Move/attacks ahead of
            # actor creation.
            with s.flow_lock:
                if s.gameplay_combat_state is not combat:
                    return
                s.gameplay_spawned_monster_actor_ids.update(spawned_actor_ids)
                s.gameplay_monsters_spawned = True
            if combat is not None and activate_actor_ids:
                with combat.lock:
                    combat.activate_monsters(activate_actor_ids)
                # An ActorRequest can race a lethal hit: it snapshots an
                # actor while alive, then queues NewMonster after the Kill
                # transaction. The client would recreate the dead actor from
                # that stale snapshot and leave its corpse visible. Recheck
                # after NewMonster is ordered and retire any such actor after
                # it, so the reliable stream always ends in the dead state.
                with combat.lock:
                    dead_after_spawn = tuple(
                        actor_id
                        for actor_id in activate_actor_ids
                        if combat.monster_health.get(actor_id, 0) <= 0
                    )
                if dead_after_spawn:
                    with CharacterService._monster_publication_lock(s):
                        with s.flow_lock:
                            if s.gameplay_combat_state is not combat:
                                dead_after_spawn = ()
                                published_dead = ()
                            else:
                                published_dead = tuple(
                                    actor_id for actor_id in dead_after_spawn
                                    if actor_id in s.gameplay_new_monster_sent_actor_ids
                                )
                                s.gameplay_spawned_monster_actor_ids.difference_update(
                                    dead_after_spawn
                                )
                                CharacterService._forget_published_monsters(
                                    s, dead_after_spawn
                                )
                                s.gameplay_announced_monster_actor_ids.difference_update(
                                    dead_after_spawn
                                )
                                s.gameplay_requested_actor_ids.difference_update(
                                    dead_after_spawn
                                )
                                s.gameplay_delivered_monster_positions = {
                                    actor_id: position
                                    for actor_id, position
                                    in s.gameplay_delivered_monster_positions.items()
                                    if actor_id not in dead_after_spawn
                                }
                                s.gameplay_monsters_spawned = bool(
                                    s.gameplay_spawned_monster_actor_ids
                                )
                                s.gameplay_vicinity_announced = bool(
                                    s.gameplay_announced_monster_actor_ids
                                )
                        if published_dead:
                            s.send_reliable_ordered(
                                encode_discard_monster_batch(published_dead),
                                track=True,
                                label="monster-spawn-race-discard",
                            )
                    if dead_after_spawn:
                        spawned_actor_ids = tuple(
                            actor_id
                            for actor_id in spawned_actor_ids
                            if actor_id not in dead_after_spawn
                        )
                    if published_dead:
                        print(
                            f"[{GAMEPLAY_SERVICE_NAME}] discarded dead actor(s) "
                            f"recreated by a late ActorRequest: {published_dead}"
                        )
            if VERBOSE_PACKET_LOGGING:
                print(
                    f"[{GAMEPLAY_SERVICE_NAME}] fulfilled ActorRequest for "
                    f"{spawned_actor_ids}; sent ordered NewMonster state with "
                    "non-empty permanent effects"
                )
            with s.flow_lock:
                combat = s.gameplay_combat_state
                server_tick = s.gameplay_chase_server_tick
            if combat is not None:
                with combat.lock:
                    delivered_positions = {
                        actor_id: combat.monster_positions[actor_id]
                        for actor_id in spawned_actor_ids
                        if actor_id in combat.monster_positions
                    }
                with s.flow_lock:
                    if s.gameplay_combat_state is combat:
                        s.gameplay_delivered_monster_positions.update(
                            delivered_positions
                        )
            if (
                combat is not None
                and s.gameplay_presence_callback is not None
            ):
                snapshot_movements = tuple(
                    SimpleNamespace(
                        actor_id=actor_id,
                        wire_position=(
                            combat.encounter.coordinate_frame.world_to_wire(
                                combat.monster_positions[actor_id]
                            )
                        ),
                        yaw=combat.monster_yaws[actor_id],
                        moving=combat.monster_moving[actor_id],
                        server_tick=server_tick,
                    )
                    for actor_id in spawned_actor_ids
                )
                CharacterService._send_monster_activity_to(
                    s,
                    combat,
                    snapshot_movements,
                    (),
                    (),
                    (),
                )
            if combat is not None:
                with combat.lock:
                    returning = tuple(actor_id for actor_id in spawned_actor_ids
                                      if actor_id in combat.returning_home_actor_ids)
                    effect_id, duration = combat._return_home_effect() if returning else (0, 0)
                for actor_id in returning:
                    CharacterService._send_monster_return_home_transition(s, SimpleNamespace(
                        actor_id=actor_id, active=True, effect_id=effect_id,
                        instance_id=combat._return_home_instance_id(actor_id),
                        start_tick=server_tick, duration_ticks=duration,
                    ))
            CharacterService._start_monster_chase(s)
        requested_monster = (
            combat.monsters.get(actor_id)
            if combat is not None
            else None
        )
        if (
            requested_monster is not None
            and encounter is not None
            and encounter.map_id.casefold() == _FORTRESS_GRIMMAG_MAP
            and requested_monster.template_id.casefold()
            == _FORTRESS_GRIMMAG_TEMPLATE
        ):
            with s.flow_lock:
                announced = int(decoded.value) in s.gameplay_announced_monster_actor_ids
                spawned = int(decoded.value) in s.gameplay_spawned_monster_actor_ids
            print(
                f"[{GAMEPLAY_SERVICE_NAME}] fortress Grimmag ActorRequest "
                f"actor={decoded.value}, near={actor_is_near}, "
                f"announced={announced}, spawned={spawned}, "
                f"rejected={rejected_for_distance}, "
                f"response={'NewMonster' if spawn_batch is not None else 'none'} "
                f"to {s.addr}"
            )

    @staticmethod
    def _send_world_loot_batch(s: Session, drops) -> None:
        packet, packet_bits = encode_new_item_batch(drops)
        if len(packet) > TAIL_FRAG_SIZE:
            s.send_reliable_ordered_split(
                packet,
                total_bit_length=packet_bits,
                track=True,
                label_prefix='world-loot-spawn-world-loot-spawn',
            )
        else:
            s.send_reliable_ordered(
                (packet, packet_bits),
                track=True,
                label="world-loot-spawn",
            )

    @staticmethod
    def _send_world_loot_state_batch(
            s: Session, packet: bytes, packet_bits: int, *, label: str) -> None:
        if len(packet) > TAIL_FRAG_SIZE:
            s.send_reliable_ordered_split(
                packet,
                total_bit_length=packet_bits,
                track=True,
                label_prefix=f'{label}-{label}',
            )
        else:
            s.send_reliable_ordered(
                (packet, packet_bits),
                track=True,
                label=label,
            )

    @staticmethod
    def _world_loot_pickup_lock(s: Session) -> threading.RLock:
        """Return this session's ItemManager serialization lock."""

        lock = getattr(s, "gameplay_world_loot_pickup_lock", None)
        if lock is not None:
            return lock
        # Keep lightweight Session stand-ins usable in offline tooling;
        # production sessions initialize this lock in transport.py.
        with s.flow_lock:
            lock = getattr(s, "gameplay_world_loot_pickup_lock", None)
            if lock is None:
                lock = threading.RLock()
                s.gameplay_world_loot_pickup_lock = lock
        return lock

    @staticmethod
    @contextmanager
    def _world_loot_lock_section(
            s: Session, *, label: str, wait_seconds: float):
        """Hold the world-item lock for one bounded section.

        Yields ``True`` when this section owns the lock, ``False`` when a
        concurrent holder did not release it in time. A plain ``RLock`` cannot
        be waited on with a bound, so the previous unconditional
        ``with pickup_lock:`` could park a movement handler indefinitely behind
        a holder that was running persistence, a presence callback or a slow
        send. Item registration/pickup publishing is idempotent and repeats on
        the next movement tick, so a skipped section is always safe: only the
        ordered ItemManager writes have to stay serialized.
        """

        lock = CharacterService._world_loot_pickup_lock(s)
        state = getattr(s, "gameplay_world_loot_lock_owner", None)
        if state is None:
            state = _WorldLootLockOwner()
            s.gameplay_world_loot_lock_owner = state
        ident = threading.get_ident()
        if state.ident == ident:
            # A callback this section already runs re-entered the same path.
            state.depth += 1
            try:
                yield True
            finally:
                state.depth -= 1
            return
        if not lock.acquire(timeout=wait_seconds):
            now = time.perf_counter()
            s.gameplay_world_loot_lock_skips = int(
                getattr(s, "gameplay_world_loot_lock_skips", 0)
            ) + 1
            if (
                now - float(
                    getattr(s, "gameplay_world_loot_lock_skip_log_at", 0.0)
                )
                >= _WORLD_LOOT_LOCK_SKIP_LOG_INTERVAL_SECONDS
            ):
                s.gameplay_world_loot_lock_skip_log_at = now
                held_for = (
                    max(0.0, now - state.since)
                    if state.ident is not None else 0.0
                )
                if state.ident is None:
                    holder = "unknown (acquired outside the tracked section)"
                else:
                    holder = (
                        f"{state.name!r} (ident={state.ident}), "
                        f"label={state.label!r}, held_for={held_for:.3f}s, "
                        f"depth={state.depth}"
                    )
                print(
                    f"[{GAMEPLAY_SERVICE_NAME}] WARNING: world-item lock busy "
                    f"for {getattr(s, 'addr', '<unknown>')}; skipped "
                    f"{label!r} after {wait_seconds * 1000.0:.0f}ms "
                    f"(skips={s.gameplay_world_loot_lock_skips}, "
                    f"holder={holder})"
                )
                frame = (
                    sys._current_frames().get(state.ident)
                    if state.ident is not None else None
                )
                if frame is not None:
                    print(
                        f"[{GAMEPLAY_SERVICE_NAME}] world-item lock holder "
                        f"stack:\n" + "".join(traceback.format_stack(frame))
                    )
            yield False
            return
        state.ident = ident
        state.name = threading.current_thread().name
        state.label = label
        state.since = time.perf_counter()
        state.depth = 1
        try:
            yield True
        finally:
            state.ident = None
            state.name = ""
            state.label = ""
            state.since = 0.0
            state.depth = 0
            lock.release()

    @staticmethod
    def _reconcile_world_loot_visibility(
            s: Session,
            wire_position: tuple[float, float, float] | None = None,
            *,
            label: str = "world-loot-vicinity",
            wait_seconds: float = WORLD_LOOT_LOCK_WAIT_SECONDS,
    ) -> tuple[tuple[int, ...], tuple[int, ...]]:
        # Item registration and pickup both mutate the client's ItemManager.
        # Serialize their complete reliable writes so a pickup response cannot
        # overtake the NewItem that makes its DiscardItem valid on the client.
        with CharacterService._world_loot_lock_section(
            s, label=label, wait_seconds=wait_seconds,
        ) as locked:
            if not locked:
                return (), ()
            return CharacterService._reconcile_world_loot_visibility_serialized(
                s, wire_position, label=label,
            )

    @staticmethod
    def _reconcile_world_loot_visibility_serialized(
            s: Session,
            wire_position: tuple[float, float, float] | None = None,
            *,
            label: str = "world-loot-vicinity",
    ) -> tuple[tuple[int, ...], tuple[int, ...]]:
        """Publish the exact world-item subset visible to one client.

        ``gameplay_world_loot`` is authoritative map state.  The announced
        set is client registration state; sending NewItem twice without an
        intervening DiscardItem triggers GameWorld::RegisterItem and
        ItemManager assertions in the installed client.
        """

        # Transport reliability bookkeeping has its own lock. Snapshot it
        # before entering gameplay state so this path cannot contribute a
        # flow -> pending edge to a future lock cycle.
        backlog = s.reliable_backlog_size()
        with s.flow_lock:
            encounter = s.gameplay_monster_encounter
            if wire_position is None and s.gameplay_last_move is not None:
                wire_position = s.gameplay_last_move.relative_position
            if encounter is None or wire_position is None:
                visible_ids = set(s.gameplay_world_loot)
            else:
                player_world = encounter.coordinate_frame.wire_to_world(
                    wire_position
                )
                visible_ids = {
                    int(item_id)
                    for item_id, drop in s.gameplay_world_loot.items()
                    if math.hypot(
                        float(drop.item.field_100[0]) - player_world[0],
                        float(drop.item.field_100[2]) - player_world[2],
                    ) <= WORLD_LOOT_VICINITY_RADIUS
                }
            announced = s.gameplay_announced_world_item_ids
            leaving = tuple(sorted(announced - visible_ids))
            entering_ids = (
                ()
                if backlog >= RELIABLE_BACKLOG_SOFT_LIMIT
                else tuple(sorted(visible_ids - announced))
            )
            entering = tuple(
                s.gameplay_world_loot[item_id]
                for item_id in entering_ids
                if item_id in s.gameplay_world_loot
            )
            # Update before writing to the socket. Concurrent movement and
            # pickup callbacks must observe the intended registration state,
            # not race a second NewItem/DiscardItem onto the ordered stream.
            announced.difference_update(leaving)
            announced.update(
                drop.item.item_id for drop in entering
            )

        if leaving:
            packet, packet_bits = encode_discard_item_batch(leaving)
            CharacterService._send_world_loot_state_batch(
                s,
                packet,
                packet_bits,
                label=f"{label}-discard",
            )
        if entering:
            CharacterService._send_world_loot_batch(s, entering)
        if (leaving or entering) and VERBOSE_PACKET_LOGGING:
            print(
                f"[{GAMEPLAY_SERVICE_NAME}] reconciled world loot for "
                f"{s.addr}: discarded={leaving}, entered="
                f"{tuple(drop.item.item_id for drop in entering)}"
            )
        return leaving, tuple(drop.item.item_id for drop in entering)

    @staticmethod
    def _pickup_world_item(
            s: Session, item_id: int, *, automatic: bool) -> bool:
        '''Serialize one session's world-item claim through final removal.'''

        with s.flow_lock:
            drop = s.gameplay_world_loot.get(int(item_id))
            template_id = str(getattr(getattr(drop, "item", None), "template_id", ""))
            drop_amount = max(1, int(getattr(getattr(drop, "item", None), "amount", 1)))
            event_catalog = s.gameplay_event_catalog
        event_collectible = bool(
            drop is not None
            and event_catalog is not None
            and event_catalog.is_event_collectible(template_id)
        )
        with CharacterService._world_loot_lock_section(
            s, label=f"world-loot-pickup:{int(item_id)}",
            wait_seconds=(
                WORLD_LOOT_MOVEMENT_LOCK_WAIT_SECONDS
                if automatic else WORLD_LOOT_LOCK_WAIT_SECONDS
            ),
        ) as locked:
            if not locked:
                # The drop stays authoritative and on the ground; auto pickup
                # retries on the next move, and a clicked pickup is re-sent by
                # the client. Freezing the ingress worker here is worse.
                return False
            picked, save_pickup = (
                CharacterService._pickup_world_item_serialized(
                    s, item_id, automatic=automatic
                )
            )
        if not picked:
            return False
        event_progressed = False
        if event_collectible:
            # Event progress may save achievement state and publish several
            # packets. Keep that work outside the world-loot serialization
            # lock, which is also needed by movement and other pickups.
            with s.flow_lock:
                progress_callback = s.gameplay_event_progress_callback
            if progress_callback is not None:
                event_progressed = bool(progress_callback(
                    s, template_id, drop_amount,
                ))
        if event_collectible:
            # A credited collectible is consumed by the event callback, which
            # persists its progress. Save it as an inventory pickup only when
            # no active event accepted it.
            save_pickup = not event_progressed
        # Persistence and presence publication are not ItemManager writes.
        # They run after the lock so a slow database commit cannot hold the
        # serialization point the movement path needs.
        if save_pickup:
            CharacterService._request_account_save(s, 'world loot pickup')
        callback = getattr(s, "gameplay_presence_callback", None)
        if callback is not None:
            callback(s, ("world_loot_picked", int(item_id)))
            if template_id:
                # Static code has no server handle; quests listen through the
                # presence callback like kills do (services/presence.py).
                event = ("item_collected", template_id, max(1, int(drop.item.amount)))
                if drop.quest_id:
                    event += (drop.quest_id, drop.quest_collect_id or template_id)
                # Quest/achievement credit runs off the movement path: this is
                # usually an auto-pickup inside the player's MoveCommand.
                if not progression_queue.defer(
                    CharacterService._raise_item_collected, s, event,
                    label="item collected",
                    guard=progression_queue.same_character(s),
                ):
                    CharacterService._raise_item_collected(s, event)
        return True

    @staticmethod
    def _raise_item_collected(s: Session, event) -> None:
        callback = getattr(s, "gameplay_presence_callback", None)
        if callback is None:
            return
        try:
            callback(s, event)
        except Exception as exc:
            print(
                f"[{GAMEPLAY_SERVICE_NAME}] quest collect notification "
                f"failed: {type(exc).__name__}: {exc}"
            )

    @staticmethod
    def _pickup_world_item_serialized(
            s: Session, item_id: int, *, automatic: bool) -> tuple[bool, bool]:
        """Consume one registered world item and publish its destination.

        Returns ``(picked, save_pickup)``. Persistence and presence publication
        deliberately stay with the caller so they run outside the world-item
        lock.
        """

        heal_transition = None
        healed = None
        healed_actor_id = None
        live_health = None
        restored_resource = None
        direct_game_currency_pickup = False
        with s.flow_lock:
            candidate_drop = s.gameplay_world_loot.get(int(item_id))
            candidate_combat = s.gameplay_combat_state
            candidate_inventory = s.gameplay_inventory
            candidate_generation = s.gameplay_chase_generation
            character = s.gameplay_character
            presence_enabled = s.gameplay_presence_callback is not None
            remote_actor_id = s.gameplay_remote_actor_id
            event_catalog = s.gameplay_event_catalog
            modifier_sources = snapshot_player_modifier_sources(s)
        player_combat_id = (
            int(getattr(candidate_combat, "player_actor_id", 0) or 0)
            if candidate_combat is not None else 0
        )
        pickup_actor_id = int(
            remote_actor_id
            or (
                CharacterService._remote_actor_id(character.character_id)
                if character is not None else 0
            )
            or player_combat_id
            or LOCAL_PLAYER_ACTOR_ID
        )
        if candidate_drop is None:
            return False, False
        event_collectible = bool(
            event_catalog is not None
            and event_catalog.is_event_collectible(
                candidate_drop.item.template_id
            )
        )
        instant_database_path = getattr(
            getattr(candidate_combat, 'encounter', None),
            'static_database_path',
            DEFAULT_STATIC_DB_PATH,
        )
        instant_definition = (
            load_instant_consumable_definition(
                instant_database_path,
                candidate_drop.item.template_id,
            )
            if candidate_drop.item_category == 'InstantConsumable'
            else None
        )
        health_globe = bool(
            candidate_drop.item.template_id.startswith('healthglobe_')
            or (
                instant_definition is not None
                and instant_definition.effect_resource_id.casefold()
                == 'healthglobe'
            )
        )
        globe_modifiers = (
            evaluate_active_status_modifiers(
                load_status_modifier_catalog(instant_database_path), modifier_sources,
            ) if health_globe else None
        )

        # Combat owns live health. Mutate it before the inventory transaction;
        # session flow must never wait on the shared map lock.
        if (
            candidate_drop.item_category == 'InstantConsumable'
            and not event_collectible
            and health_globe
            and candidate_combat is not None
        ):
            player_actor_id = candidate_combat.player_actor_id
            if presence_enabled and character is not None:
                player_actor_id = (
                    remote_actor_id
                    or CharacterService._remote_actor_id(character.character_id)
                )
            healed_actor_id = int(player_actor_id)
            with candidate_combat.lock:
                previous, maximum = candidate_combat.player_health.get(
                    int(player_actor_id),
                    (
                        candidate_combat.player_maximum_health,
                        candidate_combat.player_maximum_health,
                    ),
                )
                # A globe is only taken by a wounded character. At full
                # health it stays on the ground; auto pickup runs again on
                # every move in range, so it is collected once health drops.
                if int(previous) <= 0 or int(previous) >= int(maximum):
                    return False, False
                # Healthglobe: CurrHealthPoints:$0 / CurrSkillResource:$1,
                # both relative to the maximum. Plain spheres author
                # StatusEffectValue0 0.2, the _full variant 1.0.
                values = tuple(
                    instant_definition.values
                    if instant_definition is not None else ()
                )
                # The small sphere's minimum follows its authored 20% value;
                # the _full template is handled separately by heal_player.
                # HealthGlobeBonus adds to the sphere's authored restore.
                health_fraction, resource_fraction = (
                    globe_modifiers.health_globe_fractions(
                        max(
                            HEALTH_GLOBE_MINIMUM_RESTORE_FRACTION,
                            float(values[0]) if len(values) > 0 else 0.0,
                        ),
                        float(values[1]) if len(values) > 1 else 0.0,
                    )
                )
                current, maximum = candidate_combat.heal_player(
                    full=candidate_drop.item.template_id.endswith('_full'),
                    actor_id=player_actor_id,
                    fraction=health_fraction,
                )
                # The authored $1 itself is applied with the sphere's status
                # entry (_apply_instant_consumable_effect); add only the
                # HealthGlobeBonus part here so it is never counted twice.
                resource_bonus = resource_fraction - max(
                    0.0, float(values[1]) if len(values) > 1 else 0.0
                )
                resource = candidate_combat.player_resource.get(int(player_actor_id))
                if resource is not None and resource_bonus > 0.0:
                    before, maximum_resource = map(float, resource)
                    # HealthGlobeBonus SkillResource is a fraction of the
                    # recipient's pool (Upgraded Spheres: 1% + 0.5%/rank).
                    after = min(
                        maximum_resource,
                        before + maximum_resource * resource_bonus,
                    )
                    if after > before:
                        resource[0] = after
                        restored_resource = (before, after)
            healed = (int(previous), int(current), int(maximum))
        elif (
            candidate_drop.item.template_id != WISDOM_ITEM_TEMPLATE
            and candidate_drop.item_category not in {
                'Currency', 'InstantConsumable'
            }
            and candidate_combat is not None
            and candidate_inventory is not None
        ):
            player_actor_id = candidate_combat.player_actor_id
            if presence_enabled and character is not None:
                player_actor_id = (
                    remote_actor_id
                    or CharacterService._remote_actor_id(character.character_id)
                )
            with candidate_combat.lock:
                health = candidate_combat.player_health.get(
                    int(player_actor_id)
                )
                if health is not None:
                    live_health = max(0, int(health[0]))

        with (
            _rollback_uncommitted_world_pickup_heal(
                candidate_combat, healed_actor_id, healed, restored_resource,
            ) as heal_commit,
            s.flow_lock,
        ):
            drop = s.gameplay_world_loot.get(int(item_id))
            if (
                drop is not candidate_drop
                or s.gameplay_combat_state is not candidate_combat
                or s.gameplay_chase_generation != candidate_generation
            ):
                return False, False
            inventory = s.gameplay_inventory
            currency = s.gameplay_currency_state
            combat = s.gameplay_combat_state
            wisdom_pickup = (
                drop.item.template_id == WISDOM_ITEM_TEMPLATE
            )
            auto_loot_text_type = None
            if (automatic or drop.notify_pickup) and not health_globe:
                auto_loot_text_type = inventory_loot_text_type(
                    drop.item_category
                )
                if auto_loot_text_type is None:
                    # Unclassified automatic pickups use the generic item
                    # toast. Equipment keeps its own PickupInfo presentation.
                    auto_loot_text_type = 7
            try:
                if wisdom_pickup:
                    points = tuple(s.gameplay_talent_category_points)
                    maximum = max(0, int(s.gameplay_wisdom_maximum_xp))
                    if len(points) != 4 or maximum <= 0:
                        raise ValueError(
                            "wisdom progression state is unavailable"
                        )
                    updated_wisdom = min(
                        maximum,
                        int(points[1]) + max(1, int(drop.item.amount)),
                    )
                    s.gameplay_talent_category_points = (
                        int(points[0]),
                        updated_wisdom,
                        int(points[2]),
                        int(points[3]),
                    )
                    response_packet, response_bits = (
                        encode_wisdom_pickup_response(
                            drop, actor_id=pickup_actor_id
                        )
                    )
                elif (
                    drop.item.template_id == REALM_FRAGMENT_ITEM_TEMPLATE
                    or (
                        drop.item_category == 'ItemCurrency'
                        and drop.item.template_id in GAME_CURRENCY_BY_WIRE_ID
                    )
                ):
                    if currency is None:
                        raise ValueError('player currency state is unavailable')
                    currency_credit = credit_currency_item(
                        instant_database_path,
                        currency,
                        dict(s.gameplay_game_currencies),
                        drop.item,
                    )
                    if (
                        currency_credit is None
                        or currency_credit.game_currency_update is None
                    ):
                        raise ValueError(
                            'realm fragment has no game-currency mapping'
                        )
                    response_packet, response_bits = (
                        encode_world_pickup_response(
                            drop,
                            actor_id=pickup_actor_id,
                            game_currency=currency_credit.game_currency_update,
                        )
                    )
                    s.gameplay_currency_state = currency_credit.currency
                    s.gameplay_game_currencies = dict(
                        currency_credit.game_currencies
                    )
                    direct_game_currency_pickup = True
                elif drop.item_category == 'Currency':
                    if currency is None:
                        raise ValueError('player currency state is unavailable')
                    currency = credit_currency_drop(currency, drop)
                    response_packet, response_bits = (
                        encode_world_pickup_response(
                            drop,
                            actor_id=pickup_actor_id,
                            currency=currency,
                        )
                    )
                    s.gameplay_currency_state = currency
                elif drop.item_category == 'InstantConsumable':
                    if healed is not None:
                        previous, current, maximum = healed
                        recovered = max(0, int(current) - int(previous))
                        if recovered > 0:
                            next_tick = max(
                                int(s.gameplay_chase_server_tick),
                                int(s.gameplay_last_heal_server_tick) + 1,
                            ) & 0xFFFFFFFF
                            s.gameplay_last_heal_server_tick = next_tick
                            heal_transition = (
                                int(current), int(maximum), recovered, next_tick
                            )
                    response_packet, response_bits = (
                        encode_world_pickup_response(
                            drop,
                            actor_id=pickup_actor_id,
                            loot_text_type=auto_loot_text_type,
                            suppress_pickup_info=health_globe,
                        )
                    )
                    if healed is not None and inventory is not None:
                        inventory.health_points = float(current)
                        if restored_resource is not None:
                            inventory.secondary_resource = restored_resource[1]
                else:
                    if inventory is None:
                        raise ValueError('player inventory is unavailable')
                    if live_health is not None:
                        inventory.health_points = live_health
                    item_definition = load_purchase_item_definition(
                        instant_database_path, drop.item.template_id,
                    )
                    mutation = add_world_drop_to_inventory(
                        inventory, drop,
                        max_stack_size=item_definition.max_stack_size,
                        next_item_id=int(s.gameplay_next_item_id),
                        reserved_item_ids=tuple(s.gameplay_world_loot),
                        ingredient_bag=item_definition.ingredient_bag,
                    )
                    response_packet, response_bits = (
                        encode_world_pickup_response(
                            drop,
                            actor_id=pickup_actor_id,
                            inventory=mutation,
                            # A clicked bag pickup stays silent; automatic
                            # pickups announce the item before it is removed.
                            loot_text_type=auto_loot_text_type,
                        )
                    )
                    s.gameplay_inventory = mutation.inventory
                    if mutation.inventory.items:
                        s.gameplay_next_item_id = max(
                            int(s.gameplay_next_item_id),
                            max(int(item.item_id) for item in mutation.inventory.items) + 1,
                        )
                del s.gameplay_world_loot[int(item_id)]
                # The pickup response contains the local DiscardItem. Remove
                # the registration before peer callbacks can reconcile it.
                s.gameplay_announced_world_item_ids.discard(int(item_id))
                heal_commit[0] = True
            except ValueError as exc:
                print(
                    f"[{GAMEPLAY_SERVICE_NAME}] rejected world-loot pickup "
                    f"{item_id}: {exc}"
                )
                return False, False

        # These events belong to the consumed world drop, not the attempted
        # pickup. Raise them only after the authoritative removal commits.
        if health_globe and heal_transition is not None:
            CharacterService._dispatch_socket_event(
                s, "pickuphealthglobe",
                server_tick=int(heal_transition[3]), event_seed=int(item_id),
            )
        elif str(drop.item_category).casefold() == "ingredientitem":
            CharacterService._dispatch_socket_event(
                s, "pickupingredientitem",
                server_tick=int(s.gameplay_chase_server_tick),
                event_seed=int(item_id),
            )
        CharacterService._send_world_loot_state_batch(
            s,
            response_packet,
            response_bits,
            label='world-loot-pickup-response',
        )
        if instant_definition is not None:
            CharacterService._apply_instant_consumable_effect(
                s,
                instant_definition,
                database_path=instant_database_path,
                apply_health=not health_globe,
            )
        if health_globe and healed is not None and candidate_combat is not None:
            # Installing the globe's status effect refreshes live combat
            # maxima. Build both outgoing health packets from that final pool
            # so a pre-effect maximum cannot pull the client HP display back.
            with candidate_combat.lock:
                pool = candidate_combat.player_health.get(healed_actor_id)
                if pool is not None:
                    current, maximum = max(0, int(pool[0])), max(1, int(pool[1]))
                else:
                    current, maximum = healed[1], healed[2]
            previous = int(healed[0])
            healed = (previous, current, maximum)
            recovered = max(0, current - previous)
            with s.flow_lock:
                inventory = s.gameplay_inventory
                if inventory is not None:
                    inventory.health_points = float(current)
                    current_resource = float(inventory.secondary_resource)
                else:
                    current_resource = (
                        float(restored_resource[1])
                        if restored_resource is not None else 0.0
                    )
                if recovered > 0:
                    next_tick = max(
                        int(s.gameplay_chase_server_tick),
                        int(s.gameplay_last_heal_server_tick) + 1,
                    ) & 0xFFFFFFFF
                    s.gameplay_last_heal_server_tick = next_tick
                    heal_transition = (
                        current, maximum, recovered, next_tick
                    )
                else:
                    heal_transition = None
        if health_globe and healed is not None:
            # Publish the direct stats first, then the Hit carrying the final
            # current/max pair. The R225 HUD refreshes its health bar from Hit.
            with s.flow_lock:
                inventory = s.gameplay_inventory
                current = int(healed[1])
                current_resource = float(
                    inventory.secondary_resource
                    if inventory is not None else (
                        restored_resource[1]
                        if restored_resource is not None else 0.0
                    )
                )
            s.send_reliable_ordered(
                encode_actor_stats_update_batch(
                    ActorStatsUpdate(int(current), current_resource),
                    actor_id=(
                        CharacterService._inventory_actor_id(s)
                    ),
                ),
                track=True,
                label=("health-sphere-resource" if restored_resource is not None
                       else "health-sphere-vitals"),
            )
        if heal_transition is not None:
            current, maximum, recovered, server_tick = heal_transition
            CharacterService._send_player_heal_transition(
                s,
                current_health=current,
                maximum_health=maximum,
                recovered=recovered,
                server_tick=server_tick,
                label="health-sphere-heal",
            )
        if wisdom_pickup:
            with s.flow_lock:
                points = tuple(s.gameplay_talent_category_points)
                talent_categories = copy.deepcopy(
                    s.gameplay_talent_categories
                )
            progress_packet, progress_bits = encode_server_command_batch(
                (
                    ServerCommand(
                        TALENT_CATEGORY_POINTS_INFO_COMMAND,
                        # Match the complete category-point snapshot sent on
                        # map initialization. The client does not refresh its
                        # live Knowledge counter from a category-only update.
                        TalentCategoryPointsInfo(0xFF, points),
                        0,
                    ),
                    # The progression value is authoritative immediately,
                    # but the open Wisdom tree caches its own available-point
                    # summary. Repeating the complete selection snapshot in
                    # the same ordered batch makes it recalculate from the
                    # new XP instead of waiting for a map change/relogin.
                    ServerCommand(
                        TALENT_SELECTION_INFO_COMMAND,
                        TalentSelectionInfo(0, tuple(talent_categories)),
                        0,
                    ),
                ),
                include_terminator=True,
            )
            CharacterService._send_world_loot_state_batch(
                s,
                progress_packet,
                progress_bits,
                label="wisdom-progression-update",
            )
        print(
            f"[{GAMEPLAY_SERVICE_NAME}] {'auto-picked' if automatic else 'picked'} "
            f"world item {item_id} ({drop.item.template_id} x{drop.item.amount})"
            + (
                f"; wisdom={points[1]}/{s.gameplay_wisdom_maximum_xp}"
                if wisdom_pickup
                else ""
            )
        )
        save_pickup = bool(
            not automatic or wisdom_pickup or direct_game_currency_pickup
        )
        # Persistence and presence publication are not ItemManager writes and
        # can take seconds on a busy database. The caller runs them after the
        # world-item lock is released so a pickup never holds the serialization
        # point that the movement path needs (see _world_loot_lock_section).
        return True, save_pickup

    @staticmethod
    def _pickup_nearby_auto_loot(
            s: Session, wire_position: tuple[float, float, float]) -> None:
        with s.flow_lock:
            encounter = s.gameplay_monster_encounter
            if encounter is None:
                return
            membership_type = int(
                getattr(s, "gameplay_membership_type", 0) or 0
            )
            event_catalog = s.gameplay_event_catalog
            auto_pickup_quest_items = (
                membership_type in (PREMIUM_MEMBERSHIP, DELUXE_MEMBERSHIP)
                and membership_is_active(
                    membership_type,
                    bool(getattr(s, "gameplay_membership_active", False)),
                    getattr(s, "gameplay_membership_expires_at", ""),
                )
            )
            auto_pickup_yarn = (
                membership_type == DELUXE_MEMBERSHIP
                and membership_is_active(
                    membership_type,
                    bool(getattr(s, "gameplay_membership_active", False)),
                    getattr(s, "gameplay_membership_expires_at", ""),
                )
            )
            player_position = encounter.coordinate_frame.wire_to_world(
                wire_position
            )
            item_ids = tuple(
                item_id
                for item_id, drop in s.gameplay_world_loot.items()
                if (
                    (
                        (
                            drop.force_auto_pickup
                            # Anniversary egg openers are event keys but are
                            # authored with AutoPickUp=None in static data.
                            or str(drop.item.template_id).casefold()
                            == "e_anniversary_egg_opener"
                            or (
                                drop.auto_pick_up == 'All'
                                and drop.item_category in {
                                    'Currency', 'InstantConsumable', 'Key',
                                    'NoAutoUseCurrency', 'IngredientItem',
                                    'ItemCurrency',
                                }
                            )
                        )
                        # Heroic Chest of the Fearless jewels and Premium
                        # teaser use their explicit inventory pickup path.
                        or (
                            drop.auto_pick_up == 'All'
                            and str(drop.item.template_id).casefold()
                            in _DTU_SUPERCHEST_AUTO_PICKUP_TEMPLATES
                        )
                        # Event collectibles can be TrashLoot, which is not in
                        # the ordinary AutoPickUp category set. Accept the
                        # item's authored AutoPickUp=All when the event catalog
                        # recognizes it so progress works for every item type.
                        or (
                            drop.auto_pick_up == 'All'
                            and event_catalog is not None
                            and event_catalog.is_event_collectible(
                                str(drop.item.template_id)
                            )
                        )
                        or drop.item.template_id == REALM_FRAGMENT_ITEM_TEMPLATE
                        # Premium and Deluxe members automatically collect
                        # quest drops when they enter the normal pickup radius.
                        or (auto_pickup_quest_items and bool(drop.quest_id))
                        # Deluxe members automatically collect common Yarn
                        # when it enters the normal pickup radius.
                        or (
                            auto_pickup_yarn
                            and str(drop.item.template_id).casefold()
                            == COMMON_YARN_ITEM_TEMPLATE
                        )
                        # Full Moon's Silver Essence ammunition is authored
                        # with AutoPickUp=None. Treat its two event essence
                        # types as privileged pickups for active memberships.
                        or (
                            auto_pickup_quest_items
                            and str(drop.item.template_id).casefold()
                            in _PREMIUM_EVENT_ESSENCE_ITEM_TEMPLATES
                        )
                    )
                    # Keys reach world loot only as event Loot-list drops
                    # (christmas sugar beets) and amphorae, authored to
                    # auto-pick-up. Retail auto-picked amphora Draken
                    # (NoAutoUseCurrency) and crafting ingredients into the bag too.
                    and math.hypot(
                        drop.item.field_100[0] - player_position[0],
                        drop.item.field_100[2] - player_position[2],
                    ) <= 3.0
                )
            )
        for item_id in item_ids:
            CharacterService._pickup_world_item(
                s, item_id, automatic=True
            )

    @staticmethod
    def _handle_pickup_item(s: Session, payload: bytes) -> None:
        item_id = decode_pickup_item(payload)
        if (getattr(s, "gameplay_match", None) is not None
                and s.gameplay_match_callback is not None
                and s.gameplay_match_callback(s, ("match_pickup", item_id))):
            # A battleground objective item (a CTF flag) is never inventory
            # loot; the battleground resolved the touch.
            CharacterService._accept_gameplay_state_command(
                s, PICKUP_ITEM_COMMAND
            )
            return
        with s.flow_lock:
            drop = s.gameplay_world_loot.get(item_id)
            encounter = s.gameplay_monster_encounter
            last_move = s.gameplay_last_move
            if drop is None:
                distance = None
            elif encounter is None or last_move is None:
                distance = 0.0
            else:
                player_position = encounter.coordinate_frame.wire_to_world(
                    last_move.relative_position
                )
                distance = math.hypot(
                    drop.item.field_100[0] - player_position[0],
                    drop.item.field_100[2] - player_position[2],
                )
        CharacterService._accept_gameplay_state_command(s, PICKUP_ITEM_COMMAND)
        if drop is None:
            print(
                f"[{GAMEPLAY_SERVICE_NAME}] rejected PickupItem {item_id}: "
                "unknown world item"
            )
            return
        if distance is not None and distance > 4.0:
            print(
                f"[{GAMEPLAY_SERVICE_NAME}] rejected PickupItem {item_id}: "
                f"distance {distance:.2f} exceeds pickup range"
            )
            return
        CharacterService._pickup_world_item(s, item_id, automatic=False)
