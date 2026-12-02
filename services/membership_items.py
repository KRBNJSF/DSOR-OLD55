"""Premium and Deluxe teaser items that extend account membership plans."""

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
from dso_server.protocol.inventory_economy_protocol import InventoryMutationBuilder
from dso_server.protocol.membership_protocol import (
    DELUXE_MEMBERSHIP,
    PREMIUM_MEMBERSHIP,
    MEMBERSHIP_UPDATE_COMMAND,
    membership_is_active,
    membership_updates,
    parse_membership_expiry,
)
from dso_server.protocol.player_init_protocol import (
    INVENTORY_INFO_COMMAND, ServerCommand, encode_server_command_batch,
)
from dso_server.services.base import CharacterService

TEASER = re.compile(r"^(premium|deluxe)_teaser_(one_day|three_days|one_week|two_weeks|one_month|one_year)(?:_|$)")
DAYS = {"one_day": 1, "three_days": 3, "one_week": 7, "two_weeks": 14, "one_month": 30, "one_year": 365}


def sync_membership_effect(session, database_path, *, actor_id: int) -> tuple:
    """Update the active membership buff after a plan or expiry changes.

    Remove old instances before sending the refreshed buff because the
    client limits each membership effect to one stack.
    Call this while holding ``session.flow_lock``.
    """

    effect_ids = membership_status_effect_ids(database_path)
    effects = session.gameplay_persistent_status_effects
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
            actor_id=actor_id,
            expires_at=session.gameplay_membership_expires_at,
            server_tick=int(session.gameplay_chase_server_tick),
        )

    entries = []
    for instance_id, effect in tuple(effects.items()):
        if int(effect.effect_id) not in effect_ids:
            continue
        effects.pop(instance_id)
        session.gameplay_timed_status_effect_expiries.pop(instance_id, None)
        entries.append(replace(
            effect,
            has_details=False,
            values=(),
            field_25=False,
            field_39=False,
            field_38=False,
            field_3c=0xFF,
            shape_values=(),
        ))
    session.gameplay_membership_status_effect_ids = effect_ids
    if wanted is not None:
        effects[wanted.field_04] = wanted
        session.gameplay_next_status_effect_instance_id += 1
        entries.append(wanted)
    return tuple(entries)


def extend_membership_session(
    session, database_path, tier: int, days: int, *, actor_id: int,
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
    return plan, sync_membership_effect(session, database_path, actor_id=actor_id)


def teaser_days(template_id: str) -> int | None:
    match = TEASER.match(str(template_id))
    return DAYS[match.group(2)] if match else None


def teaser_tier(template_id: str) -> int | None:
    match = TEASER.match(str(template_id))
    if match is None:
        return None
    return PREMIUM_MEMBERSHIP if match.group(1) == "premium" else DELUXE_MEMBERSHIP


def extended_expiry(membership_type: int, active: bool, expires_at: str, days: int,
                    now: datetime | None = None) -> str:
    now = now or datetime.now(timezone.utc)
    start = now
    if membership_type == DELUXE_MEMBERSHIP and membership_is_active(membership_type, active, expires_at, now=now):
        start = max(now, parse_membership_expiry(expires_at))
    return (start + timedelta(days=days)).isoformat()


def handle_membership_item_use(server, session, item_id: int) -> bool:
    """Use one Premium or Deluxe teaser; False when the item is not one."""
    with session.flow_lock:
        inventory = session.gameplay_inventory
        item = next((i for i in inventory.items if int(i.item_id) == int(item_id)), None) if inventory else None
        days = teaser_days(item.template_id) if item is not None else None
        tier = teaser_tier(item.template_id) if item is not None else None
        if days is None or tier is None:
            return False
        builder = InventoryMutationBuilder(inventory, session.gameplay_next_item_id)
        builder.consume(item_id)
        mutation = builder.finish()
        session.gameplay_inventory = mutation.inventory
        session.gameplay_next_item_id = mutation.next_item_id
        actor_id = session.gameplay_remote_actor_id or inventory.actor_id
        membership_plan, status_changes = extend_membership_session(
            session,
            server.static_database_path,
            tier,
            days,
            actor_id=actor_id,
        )
        membership_commands = tuple(
            ServerCommand(MEMBERSHIP_UPDATE_COMMAND, update, actor_id)
            for update in membership_updates(*membership_plan)
        )
        packet, bits = encode_server_command_batch((
            ServerCommand(INVENTORY_INFO_COMMAND, mutation.delta, actor_id),
            ServerCommand(INVENTORY_INFO_COMMAND, mutation.final, actor_id),
            *membership_commands,
        ), include_terminator=True)
        template_id = item.template_id
        active_tier = int(membership_plan[0])
        expires_at = str(membership_plan[1])
    plan_name = "Premium" if tier == PREMIUM_MEMBERSHIP else "Deluxe"
    label = plan_name.casefold()
    CharacterService._request_account_save(session, f"{label} teaser used", flush=True)
    CharacterService._send_world_loot_state_batch(
        session, packet, bits, label=f"{label}-teaser-used",
    )
    if status_changes:
        status = StatusEffect(False, status_changes)
        status_packet, status_bits = encode_status_effect_batch(
            status, actor_id=actor_id,
        )
        CharacterService._send_world_loot_state_batch(
            session, status_packet, status_bits,
            label=f"{label}-membership-effect",
        )
        if session.gameplay_presence_callback is not None:
            session.gameplay_presence_callback(session, ("status_effects", (status,)))
    CharacterService._refresh_player_combat_vitals(
        session, inventory_changed=False,
    )
    CharacterService._refresh_premium_bags(session)
    print(
        f"[membership] {template_id}: {plan_name} item used; "
        f"active tier {active_tier} until {expires_at}"
    )
    return True
