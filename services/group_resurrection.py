"""Quick resurrection of a dead group member with a Spiritstone."""

from __future__ import annotations

from contextlib import nullcontext
from dataclasses import dataclass
from functools import lru_cache
import time

from dso_server.protocol.gameplay_commands import LOCAL_PLAYER_ACTOR_ID
from dso_server.protocol.inventory_economy_protocol import InventoryMutationBuilder
from dso_server.protocol.player_init_protocol import (
    INVENTORY_INFO_COMMAND,
    ServerCommand,
    encode_server_command_batch,
)
from dso_server.protocol.respawn_protocol import (
    RespawnRequest,
    decode_quick_resurrect_group_member,
    decode_resurrect_response,
    encode_death_dialog,
    encode_resurrect_offer,
)
from dso_server.persistence.readonly_db import connect
from dso_server.services.base import CharacterService

RESURRECTION_ITEM_CATEGORY = "ResurrectionItem"
RESURRECTION_OFFER_SECONDS = 60.0


@dataclass(frozen=True)
class GroupResurrectionOffer:
    rescuer_character_id: int
    rescuer_actor_id: int
    target_actor_id: int
    item_template: str
    health_fraction: float
    expires_at: float


@lru_cache(maxsize=4)
def _resurrection_items(database_path: str) -> dict[str, float]:
    """Map resurrection item templates to the fraction of max health restored."""

    rows = connect(database_path).execute(
        "SELECT Id, StatusEffectId, COALESCE(StatusEffectValue0, 0) "
        "FROM _Template_Item WHERE ItemCategory=?",
        (RESURRECTION_ITEM_CATEGORY,),
    ).fetchall()
    return {
        str(template_id): min(1.0, float(value) / 100.0)
        for template_id, effect_id, value in rows
        if str(effect_id or "") == "HealthRestoreInstant" and float(value) > 0
    }


def resurrection_items(database_path) -> dict[str, float]:
    return _resurrection_items(str(database_path))


def _actor_health(session) -> int | None:
    combat = getattr(session, "gameplay_combat_state", None)
    if combat is None:
        return None
    actor_id = CharacterService._respawn_actor_id(session)
    with combat.lock:
        pool = combat.player_health.get(actor_id)
        return None if pool is None else int(pool[0])


def _group_id(server, character_id: int) -> int | None:
    store = getattr(server, "social_store", None)
    if store is None:
        return None
    getter = getattr(store, "group_id_for", None)
    if callable(getter):
        group_id = getter(int(character_id))
        return None if group_id is None else int(group_id)
    group = store.group_for(int(character_id))
    return None if group is None else int(group.group_id)


def find_dead_group_member(server, rescuer, target_actor_id: int):
    """Find this rescuer's dead group member in the same map instance."""

    character = getattr(rescuer, "gameplay_character", None)
    if character is None or getattr(rescuer, "gameplay_match", None) is not None:
        return None
    group_id = _group_id(server, character.character_id)
    if group_id is None:
        return None

    for peer in server._active_gameplay_sessions(
        map_id=str(getattr(rescuer, "gameplay_map", "") or ""),
        instance_of=rescuer,
    ):
        if peer is rescuer or getattr(peer, "gameplay_match", None) is not None:
            continue
        if int(getattr(peer, "gameplay_remote_actor_id", 0) or 0) != int(
            target_actor_id
        ):
            continue
        peer_character = getattr(peer, "gameplay_character", None)
        if peer_character is None:
            return None
        if _group_id(server, peer_character.character_id) != group_id:
            return None
        health = _actor_health(peer)
        return peer if health is not None and health <= 0 else None
    return None


def _available_resurrection_item(session, items, template_id=None):
    inventory = getattr(session, "gameplay_inventory", None)
    return next(
        (
            value
            for value in (inventory.items if inventory is not None else ())
            if (template_id is None or str(value.template_id) == template_id)
            and str(value.template_id) in items
            and int(value.amount) > 0
        ),
        None,
    )


def _clear_offer(target, offer) -> None:
    with target.flow_lock:
        if getattr(target, "gameplay_pending_group_resurrection", None) is offer:
            target.gameplay_pending_group_resurrection = None


def _find_rescuer_for_offer(server, target, character_id: int):
    for peer in server._active_gameplay_sessions(
        map_id=str(getattr(target, "gameplay_map", "") or ""),
        instance_of=target,
    ):
        character = getattr(peer, "gameplay_character", None)
        if (peer is not target and character is not None
                and int(character.character_id) == int(character_id)):
            return peer
    return None


def _reject_offer(target, offer, reason: str) -> bool:
    _clear_offer(target, offer)
    print(f"[resurrect] invitation no longer valid: {reason}")
    target_health = _actor_health(target)
    if target.connected and target_health is not None and target_health <= 0:
        target.send_reliable_ordered(
            encode_death_dialog(), track=True,
            label="group-resurrection-offer-expired",
        )
    return False


def handle_quick_resurrect_group_member(server, rescuer, payload: bytes) -> bool:
    """Offer a group resurrection; the target must accept before revival."""

    try:
        target_actor_id = decode_quick_resurrect_group_member(payload)
    except ValueError as exc:
        print(f"[resurrect] rejected QuickResurrectGroupMember: {exc}")
        return False

    rescuer_health = _actor_health(rescuer)
    if rescuer_health is None or rescuer_health <= 0:
        print("[resurrect] refused: the rescuer is not alive")
        return False
    target = find_dead_group_member(server, rescuer, target_actor_id)
    if target is None:
        print(
            f"[resurrect] refused: actor {target_actor_id} is not a dead "
            "group member in this instance"
        )
        return False

    items = resurrection_items(server.static_database_path)
    inventory_lock = getattr(
        rescuer, "gameplay_inventory_action_lock", None
    ) or nullcontext()
    with inventory_lock:
        with rescuer.flow_lock:
            item = _available_resurrection_item(rescuer, items)
            if item is None:
                print("[resurrect] refused: no resurrection item in the bags")
                return False
            item_template = str(item.template_id)
            health_fraction = items[item_template]
            rescuer_actor_id = int(
                getattr(rescuer, "gameplay_remote_actor_id", 0)
                or CharacterService._remote_actor_id(
                    rescuer.gameplay_character.character_id
                )
            )
            target_remote_actor_id = int(
                getattr(target, "gameplay_remote_actor_id", 0)
                or CharacterService._remote_actor_id(
                    target.gameplay_character.character_id
                )
            )

        offer = GroupResurrectionOffer(
            rescuer_character_id=int(rescuer.gameplay_character.character_id),
            rescuer_actor_id=rescuer_actor_id,
            target_actor_id=target_remote_actor_id,
            item_template=item_template,
            health_fraction=health_fraction,
            expires_at=time.monotonic() + RESURRECTION_OFFER_SECONDS,
        )
        target_health = _actor_health(target)
        if target_health is None or target_health > 0:
            print("[resurrect] invitation cancelled: target is no longer dead")
            return False
        with target.flow_lock:
            if getattr(target, "gameplay_respawn_in_progress", False):
                return False
            target.gameplay_pending_group_resurrection = offer
        try:
            sent_packet = target.send_reliable_ordered(
                encode_resurrect_offer(
                    target_actor_id=target_remote_actor_id,
                    rescuer_actor_id=rescuer_actor_id,
                    state=1,
                    field_24=0,
                ),
                track=True,
                label="group-resurrection-offer",
            )
            if sent_packet is None:
                _clear_offer(target, offer)
                print("[resurrect] invitation was not queued for delivery")
                return False
        except (OSError, ValueError) as exc:
            _clear_offer(target, offer)
            print(f"[resurrect] could not send invitation: {exc}")
            return False
        print(
            f"[resurrect] sent invitation from "
            f"{rescuer.gameplay_character.name!r} actor={rescuer_actor_id} "
            f"to {target.gameplay_character.name!r} "
            f"actor={target_remote_actor_id} for {item_template!r} "
            f"({len(sent_packet)} framed bytes)"
        )
        return True


def handle_group_resurrection_response(
    server, target, payload: bytes, bit_length: int | None = None,
) -> bool:
    """Handle the target's ResurrectCommand consent response (state 2 accepts)."""
    try:
        response = decode_resurrect_response(payload, bit_length)
    except ValueError as exc:
        print(f"[resurrect] rejected consent response: {exc}")
        return False

    with target.flow_lock:
        offer = getattr(target, "gameplay_pending_group_resurrection", None)
        if offer is None:
            print("[resurrect] ignored consent response without an invitation")
            return False
        target_character = target.gameplay_character
        current_target_actor_id = int(
            getattr(target, "gameplay_remote_actor_id", 0)
            or CharacterService._remote_actor_id(
                target_character.character_id
            )
        ) if target_character is not None else 0
        if (response.target_actor_id != offer.target_actor_id
                or response.target_actor_id != current_target_actor_id
                or response.rescuer_actor_id != offer.rescuer_actor_id):
            print(
                "[resurrect] ignored consent response for a different "
                f"invitation: target={response.target_actor_id} "
                f"rescuer={response.rescuer_actor_id}"
            )
            return False
        target.gameplay_pending_group_resurrection = None

    if response.state != 2:
        print(
            f"[resurrect] {target.gameplay_character.name!r} declined "
            f"invitation (state={response.state})"
        )
        return False

    if time.monotonic() >= offer.expires_at:
        return _reject_offer(target, offer, "the invitation expired")
    rescuer = _find_rescuer_for_offer(
        server, target, offer.rescuer_character_id
    )
    if rescuer is None:
        return _reject_offer(target, offer, "the rescuer is unavailable")
    rescuer_health = _actor_health(rescuer)
    if (rescuer is target or not getattr(rescuer, "connected", False)
            or rescuer_health is None or rescuer_health <= 0
            or int(
                getattr(rescuer, "gameplay_remote_actor_id", 0)
                or CharacterService._remote_actor_id(
                    rescuer.gameplay_character.character_id
                )
            ) != offer.rescuer_actor_id):
        return _reject_offer(target, offer, "the rescuer is unavailable")
    if find_dead_group_member(server, rescuer, offer.target_actor_id) is not target:
        return _reject_offer(target, offer, "the group or map instance changed")

    items = resurrection_items(server.static_database_path)
    inventory_lock = getattr(
        rescuer, "gameplay_inventory_action_lock", None
    ) or nullcontext()
    with inventory_lock:
        with rescuer.flow_lock:
            item = _available_resurrection_item(
                rescuer, items, offer.item_template
            )
        if item is None:
            return _reject_offer(
                target, offer, "the resurrection item is no longer available"
            )

        revived = CharacterService._perform_respawn(
            server,
            target,
            RespawnRequest(same_spot=True),
            free=True,
            health_fraction=offer.health_fraction,
        )
        if not revived:
            return _reject_offer(target, offer, "the revival could not complete")

        with rescuer.flow_lock:
            inventory = getattr(rescuer, "gameplay_inventory", None)
            current_item = _available_resurrection_item(
                rescuer, items, offer.item_template
            )
            if inventory is None or current_item is None:
                # The session FIFO and inventory-action lock should make this
                # unreachable; keep an explicit diagnostic if another server
                # mutation bypasses those gates.
                print(
                    "[resurrect] ERROR: revival published but its item "
                    "reservation disappeared"
                )
                return True
            builder = InventoryMutationBuilder(
                inventory, rescuer.gameplay_next_item_id
            )
            builder.consume(current_item.item_id, 1)
            mutation = builder.finish()
            rescuer.gameplay_inventory = mutation.inventory
            rescuer.gameplay_next_item_id = mutation.next_item_id

        packet, bits = encode_server_command_batch(
            (
                ServerCommand(
                    INVENTORY_INFO_COMMAND,
                    mutation.delta,
                    LOCAL_PLAYER_ACTOR_ID,
                ),
                ServerCommand(
                    INVENTORY_INFO_COMMAND,
                    mutation.final,
                    LOCAL_PLAYER_ACTOR_ID,
                ),
            ),
            include_terminator=True,
        )
        CharacterService._send_world_loot_state_batch(
            rescuer, packet, bits, label="resurrection-item-used"
        )
        CharacterService._request_account_save(
            rescuer, "resurrection item used", flush=True
        )
        print(
            f"[resurrect] {rescuer.gameplay_character.name!r} revived "
            f"{target.gameplay_character.name!r} with "
            f"{offer.item_template!r} after acceptance"
        )
        return True


__all__ = [
    "find_dead_group_member",
    "handle_group_resurrection_response",
    "handle_quick_resurrect_group_member",
    "resurrection_items",
]
