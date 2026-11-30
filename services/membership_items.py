"""Deluxe teaser items: using one extends the Deluxe membership.

The items are ``PaymentItem`` / ``ConsumablePaymentItem`` rows
``deluxe_teaser_<duration>[_consumable][_7d]`` ("Deluxe (1 day)"), whose
description reads "Use this item and enjoy a Deluxe account for a day. (If
you already have a Deluxe account, it will be extended by a day for free.)"
(db.paymentitem.table_deluxe_teaser_one_dayDesc).

CONTRACT: one use consumes one item, sets the membership to Deluxe and moves
its expiry to the later of now and the current Deluxe expiry, plus the
item's duration; the client immediately gets inventory, membership, and
membership-buff updates, and premium bags follow (PremiumBagService).
FAILURE: "le deluxe ... je peux pas utiliser".
UNVERIFIED: an active Premium (tier 1) membership is replaced by Deluxe from
now, not converted; the original's handling of that case is unknown.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timedelta, timezone
import re

from dso_server.gameplay.membership_effects import (
    membership_status_effect,
    membership_status_effect_ids,
)
from dso_server.protocol.gameplay_protocol import (
    StatusEffect,
    encode_status_effect_batch,
)
from dso_server.protocol.gameplay_commands import LOCAL_PLAYER_ACTOR_ID
from dso_server.protocol.inventory_economy_protocol import InventoryMutationBuilder
from dso_server.protocol.membership_protocol import (
    DELUXE_MEMBERSHIP,
    PREMIUM_MEMBERSHIP,
    MEMBERSHIP_UPDATE_COMMAND,
    extend_membership,
    membership_is_active,
    membership_updates,
    membership_update_from_expiry,
    parse_membership_expiry,
)
from dso_server.protocol.player_init_protocol import (
    INVENTORY_INFO_COMMAND, ServerCommand, encode_server_command_batch,
)
from dso_server.protocol.gameplay_protocol import STATUS_EFFECT_COMMAND, StatusEffect
from dso_server.protocol.gameplay_commands import LOCAL_PLAYER_ACTOR_ID
from dso_server.services.base import CharacterService

TEASER = re.compile(r"^deluxe_teaser_(one_day|three_days|one_week|two_weeks|one_month|one_year)(?:_|$)")
DAYS = {"one_day": 1, "three_days": 3, "one_week": 7, "two_weeks": 14, "one_month": 30, "one_year": 365}


def sync_membership_effect(session, database_path) -> tuple:
    """Update the active membership buff after a plan or expiry changes.

    The game client limits each membership buff to one stack, so an existing
    active effect is renewed in place. Any buff from the other tier is removed.
    Call this while holding ``session.flow_lock``.
    """

    effect_ids = membership_status_effect_ids(database_path)
    effects = session.gameplay_persistent_status_effects
    running = [
        effect for effect in effects.values()
        if int(effect.effect_id) in effect_ids
    ]
    wanted = None
    if membership_is_active(
        session.gameplay_membership_type,
        session.gameplay_membership_active,
        session.gameplay_membership_expires_at,
    ):
        wanted = membership_status_effect(
            database_path,
            session.gameplay_membership_type,
            instance_id=session.gameplay_next_status_effect_instance_id,
            actor_id=LOCAL_PLAYER_ACTOR_ID,
            expires_at=session.gameplay_membership_expires_at,
            server_tick=int(session.gameplay_chase_server_tick),
        )

    current = next((
        effect for effect in running
        if wanted is not None and effect.effect_id == wanted.effect_id
    ), None)
    entries = []
    if current is not None:
        renewed = replace(wanted, instance_id=current.instance_id)
        effects[renewed.instance_id] = renewed
        entries.append(replace(
            renewed, update_timing=True, has_details=False, values=(),
        ))
    elif wanted is not None:
        effects[wanted.instance_id] = wanted
        session.gameplay_next_status_effect_instance_id += 1
        entries.append(wanted)

    for effect in running:
        if effect is current:
            continue
        effects.pop(effect.instance_id, None)
        session.gameplay_timed_status_effect_expiries.pop(
            effect.instance_id, None
        )
        entries.append(replace(
            effect,
            has_details=False,
            values=(),
            update_timing=False,
            permanent=False,
            field_38=False,
            field_3c=0xFF,
            shape_values=(),
        ))
    return tuple(entries)


def extend_membership_session(
    session, database_path, tier: int, days: int,
) -> tuple[tuple, tuple]:
    """Add purchased time to a membership plan and refresh its buff.

    Call this while holding ``session.flow_lock``. Returns the updated plan
    tuple and status-effect entries to send to the client.
    """

    plan = extend_membership(
        session.gameplay_membership_type,
        session.gameplay_membership_expires_at,
        session.gameplay_membership_active,
        session.gameplay_membership_premium_expires_at,
        tier,
        days,
    )
    (
        session.gameplay_membership_type,
        session.gameplay_membership_expires_at,
        session.gameplay_membership_active,
        session.gameplay_membership_premium_expires_at,
    ) = plan
    return plan, sync_membership_effect(session, database_path)


def teaser_days(template_id: str) -> int | None:
    match = TEASER.match(str(template_id))
    return DAYS[match.group(1)] if match else None


def extended_expiry(membership_type: int, active: bool, expires_at: str, days: int,
                    now: datetime | None = None) -> str:
    now = now or datetime.now(timezone.utc)
    start = now
    if membership_type == DELUXE_MEMBERSHIP and membership_is_active(membership_type, active, expires_at, now=now):
        start = max(now, parse_membership_expiry(expires_at))
    return (start + timedelta(days=days)).isoformat()


def handle_membership_item_use(server, session, item_id: int) -> bool:
    """Use one Deluxe teaser; False when the item is not one."""
    with session.flow_lock:
        inventory = session.gameplay_inventory
        item = next((i for i in inventory.items if int(i.item_id) == int(item_id)), None) if inventory else None
        days = teaser_days(item.template_id) if item is not None else None
        if days is None:
            return False
        builder = InventoryMutationBuilder(inventory, session.gameplay_next_item_id)
        builder.consume(item_id)
        mutation = builder.finish()
        expires_at = extended_expiry(
            session.gameplay_membership_type, session.gameplay_membership_active,
            session.gameplay_membership_expires_at, days,
        )
        if (
            session.gameplay_membership_type == PREMIUM_MEMBERSHIP
            and membership_is_active(
                session.gameplay_membership_type,
                session.gameplay_membership_active,
                session.gameplay_membership_expires_at,
            )
        ):
            session.gameplay_membership_premium_expires_at = (
                session.gameplay_membership_expires_at
            )
        session.gameplay_inventory = mutation.inventory
        session.gameplay_next_item_id = mutation.next_item_id
        session.gameplay_membership_type = DELUXE_MEMBERSHIP
        session.gameplay_membership_expires_at = expires_at
        session.gameplay_membership_active = True
        membership_effect_ids = membership_status_effect_ids(
            server.static_database_path
        )
        status_changes = []
        for instance_id, entry in tuple(
                session.gameplay_persistent_status_effects.items()):
            if int(entry.effect_id) not in membership_effect_ids:
                continue
            session.gameplay_persistent_status_effects.pop(instance_id, None)
            session.gameplay_timed_status_effect_expiries.pop(instance_id, None)
            status_changes.append(replace(
                entry,
                has_details=False,
                values=(),
                field_25=False,
                field_39=False,
                field_38=False,
                field_3c=0xFF,
                shape_values=(),
            ))
        session.gameplay_membership_status_effect_ids = membership_effect_ids
        effect_instance_id = int(session.gameplay_next_status_effect_instance_id)
        membership_effect = membership_status_effect(
            server.static_database_path,
            DELUXE_MEMBERSHIP,
            instance_id=effect_instance_id,
            actor_id=LOCAL_PLAYER_ACTOR_ID,
            expires_at=expires_at,
            server_tick=int(session.gameplay_chase_server_tick),
        )
        if membership_effect is not None:
            session.gameplay_next_status_effect_instance_id = effect_instance_id + 1
            session.gameplay_persistent_status_effects[effect_instance_id] = membership_effect
            status_changes.append(membership_effect)
        packet, bits = encode_server_command_batch((
            ServerCommand(INVENTORY_INFO_COMMAND, mutation.delta, LOCAL_PLAYER_ACTOR_ID),
            ServerCommand(INVENTORY_INFO_COMMAND, mutation.final, LOCAL_PLAYER_ACTOR_ID),
            ServerCommand(MEMBERSHIP_UPDATE_COMMAND, membership_update_from_expiry(
                expires_at, membership_type=DELUXE_MEMBERSHIP, active=True,
            ), LOCAL_PLAYER_ACTOR_ID),
        ), include_terminator=True)
        template_id = item.template_id
    CharacterService._request_account_save(session, "deluxe teaser used", flush=True)
    CharacterService._send_world_loot_state_batch(session, packet, bits, label="deluxe-teaser-used")
    if status_changes:
        status = StatusEffect(False, tuple(status_changes))
        status_packet, status_bits = encode_status_effect_batch(
            status, actor_id=LOCAL_PLAYER_ACTOR_ID,
        )
        CharacterService._send_world_loot_state_batch(
            session, status_packet, status_bits, label="deluxe-membership-effect",
        )
        if session.gameplay_presence_callback is not None:
            session.gameplay_presence_callback(session, ("status_effects", (status,)))
    CharacterService._refresh_player_combat_vitals(
        session, inventory_changed=False,
    )
    CharacterService._refresh_premium_bags(session)
    print(f"[membership] {template_id}: Deluxe until {expires_at}")
    return True
