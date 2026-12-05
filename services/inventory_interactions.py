"""NPC, crafting, salvage, quick-slot, and prop inventory interactions."""

from __future__ import annotations

import copy
import time
from dataclasses import dataclass

from dso_server.runtime.context import *
from dso_server.runtime.transport import Session
from dso_server.gameplay.local_map_state import (
    LocalNPCDefinition,
    active_local_map_event_flags,
    load_local_event_set_flags,
    load_local_npc_definitions,
    local_npc_actor_id,
    select_local_npc_difficulty_variants,
)
from dso_server.gameplay.map_event_state import map_key
from dso_server.protocol.gameplay_protocol import (
    PROP_REQUEST_COMMAND,
    ENCOUNTER_COMMAND,
    NPC_REQUEST_COMMAND,
)
from dso_server.protocol.glyph_removal_protocol import (
    GLYPH_REMOVAL_COMMAND,
    decode_glyph_removal_request,
)
from dso_server.protocol.gem_protocol import ITEM_INFO_COMMAND
from dso_server.protocol.membership_protocol import session_membership_is_active
from dso_server.protocol.player_init_protocol import SKILL_BOOK_INFO_COMMAND
from dso_server.protocol.skill_book_protocol import skill_book_snapshot
from dso_server.gameplay.crafting_outputs import resolve_crafting_outputs
from dso_server.gameplay.dynamic_crafting import (
    apply_dynamic_equipment_craft,
    apply_equipment_recipe_mutation,
    apply_unique_item_reroll,
    is_dynamic_crafting_recipe,
)
from dso_server.protocol.inventory_economy_protocol import (
    InventoryMutation,
    crafting_membership_discount,
    refresh_item_economy_values,
    resolve_crafting_ingredients,
)
from dso_server.protocol.inventory_codec import (
    InventoryInfo,
    ItemInfo,
    clone_inventory_info,
)
from dso_server.protocol.player_init_protocol import CurrencyChanged
from dso_server.protocol.world_loot_protocol import (
    _is_equipment_row,
    _tokens,
    prime_world_loot_cache,
)
from dso_server.gameplay.stickerbook_state import (
    release225_mount_quickbar_resources,
)
from dso_server.services.recipe_progression import validate_crafting_recipe_access


# An actor-zero NPCRequest carries no identity: the client uses it for a scene
# NPC it has no network actor for, so the target has to be guessed from the
# player's position. The guess keeps the normal interaction range as its gate;
# the candidate set is the whole scene catalog, not just the registered NPCs,
# because a row an event set gates out is exactly the kind the client cannot
# name.
_ACTOR_ZERO_ACTIVE_RADIUS = 8.0


@dataclass(frozen=True)
class PendingCraftingResult:
    source_inventory: InventoryInfo
    inventory_before: InventoryInfo
    currency_before: CurrencyChanged
    currency_ic_before: int
    mutation: InventoryMutation
    result_item: ItemInfo
    currency_after: CurrencyChanged
    currency_ic_after: int
    recipe_resource_id: str = ""
    result_template_id: str = ""
    craft_input_item_ids: tuple[int, ...] = ()
    craft_count: int = 1
    output_amount: int = 1
    consumable_amount: int = 0
    membership_discount: float = 0.0
    charge_on_prepare: bool = False
    mode: int = 0
    payment_currency: int = 0
    source_slot: int = 0xFF
    price: tuple[int, ...] = ()
    transfer_item_ids: tuple[int, ...] = ()
    transfer_result_ids: tuple[int, ...] = ()
    glyph_cost: int = 0
    equipped: bool = False
    revert_mutation: InventoryMutation | None = None


def _crafting_enchantment_debug(item: ItemInfo) -> tuple[tuple[object, ...], ...]:
    return tuple(
        (
            enchantment.template_id,
            enchantment.kind,
            enchantment.field_08,
            enchantment.value,
            enchantment.field_0c,
        )
        for enchantment in item.enchantments
    )


class InventoryInteractionService:
    @staticmethod
    def _inventory_actor_id(s: Session) -> int:
        actor_id = int(getattr(s, "gameplay_remote_actor_id", 0) or 0)
        if actor_id:
            return actor_id
        character = getattr(s, "gameplay_character", None)
        if character is not None:
            return int(CharacterService._remote_actor_id(character.character_id))
        return LOCAL_PLAYER_ACTOR_ID

    @staticmethod
    def _crafting_inventory_matches_snapshot(
        current: InventoryInfo | None,
        before: InventoryInfo,
    ) -> bool:
        if current is None or current.items != before.items:
            return False
        return all(
            getattr(current, name) == getattr(before, name)
            for name in (
                "equipment_slots",
                "storage_58",
                "storage_80",
                "storage_a8",
                "storage_d0",
                "field_f8",
                "field_118",
                "field_180",
                "field_1a0",
                "storage_upgrade",
                "bank_storage_upgrade",
                "storage_size",
                "bank_storage_size",
                "extra_bank_storage_size",
                "extra_storage_size",
            )
        )

    def _send_crafting_result_reconciliation(
        self,
        s: Session,
        pending: PendingCraftingResult,
        currency: CurrencyChanged | None,
        *,
        label: str,
        apply_revert_mutation: bool = False,
    ) -> None:
        if currency is None:
            currency = (
                pending.currency_after
                if pending.charge_on_prepare
                else pending.currency_before
            )
        actor_id = self._inventory_actor_id(s)
        commands = []
        if apply_revert_mutation and pending.revert_mutation is not None:
            commands.append(
                ServerCommand(
                    INVENTORY_INFO_COMMAND,
                    pending.revert_mutation.delta,
                    actor_id,
                )
            )
        commands.extend((
            ServerCommand(CURRENCY_CHANGED_COMMAND, currency, actor_id),
            ServerCommand(
                CRAFTING_RESULT_COMMAND,
                CraftingResult(
                    status=0,
                    item=pending.result_item,
                    result_type=-1,
                    item_relations=(),
                    field_70=0,
                ),
                0,
            ),
        ))
        packet, packet_bits = encode_server_command_batch(
            tuple(commands),
            include_terminator=True,
        )
        CharacterService._send_world_loot_state_batch(
            s, packet, packet_bits, label=label
        )

    def _finish_accepted_crafting_result(
        self, s: Session, pending: PendingCraftingResult,
    ) -> None:
        if pending.transfer_item_ids:
            if pending.equipped:
                CharacterService._refresh_player_combat_vitals(s)
            CharacterService._request_account_save(
                s, "workbench enchantments transferred", flush=True
            )
            print(
                f"[{GAMEPLAY_SERVICE_NAME}] accepted enchantment transfer "
                f"between items {pending.transfer_item_ids[0]} and "
                f"{pending.transfer_item_ids[1]}; "
                f"result_ids={pending.transfer_result_ids}, "
                f"charged {pending.glyph_cost} Glyphs of Power"
            )
            return

        deferred_achievement_packets = []
        CharacterService._achievement_feed(
            self,
            s,
            "crafting",
            (pending.recipe_resource_id,),
            count=pending.craft_count,
            deferred_packets=deferred_achievement_packets,
        )
        CharacterService._request_account_save(
            s, "workbench recipe crafted", flush=True
        )
        try:
            for reward_packet, reward_bits, reward_label in deferred_achievement_packets:
                CharacterService._send_world_loot_state_batch(
                    s, reward_packet, reward_bits, label=reward_label,
                )
        finally:
            try:
                CharacterService._quest_feed(
                    self,
                    s,
                    "crafting",
                    pending.recipe_resource_id,
                    count=pending.craft_count,
                )
            finally:
                try:
                    self._daily_challenge_feed(
                        s, "ItemsCrafted", count=pending.output_amount
                    )
                finally:
                    if pending.consumable_amount:
                        self._daily_challenge_feed(
                            s,
                            "ConsumablesCrafted",
                            count=pending.consumable_amount,
                        )
        print(
            f"[{GAMEPLAY_SERVICE_NAME}] accepted craft "
            f"{pending.craft_count}x {pending.result_template_id!r} "
            f"from {pending.recipe_resource_id!r}; "
            f"consumed_inputs={pending.craft_input_item_ids}, "
            f"result_item_id={pending.result_item.item_id}, "
            f"result_enchantments={_crafting_enchantment_debug(pending.result_item)}, "
            f"output={pending.output_amount}, mode={pending.mode}, "
            f"payment={pending.payment_currency}, "
            f"membership_discount={pending.membership_discount:.0%}, "
            f"charged_at_combine={pending.charge_on_prepare}, "
            f"source_slot={pending.source_slot}, price={pending.price}"
        )

    def _send_accepted_crafting_mutation(
        self, s: Session, pending: PendingCraftingResult,
    ) -> None:
        """Publish staged inventory and any deferred price after acceptance."""

        actor_id = self._inventory_actor_id(s)
        commands = [
            ServerCommand(
                INVENTORY_INFO_COMMAND, pending.mutation.delta, actor_id,
            ),
        ]
        if pending.transfer_item_ids:
            result_ids = set(pending.transfer_result_ids)
            commands.extend(
                ServerCommand(ITEM_INFO_COMMAND, item, actor_id)
                for item in pending.mutation.changed_items
                if int(item.item_id) in result_ids
            )
        if not pending.charge_on_prepare:
            commands.append(
                ServerCommand(
                    CURRENCY_CHANGED_COMMAND, pending.currency_after, actor_id,
                )
            )
        if pending.transfer_item_ids:
            commands.append(
                ServerCommand(
                    INVENTORY_INFO_COMMAND, pending.mutation.final, actor_id,
                )
            )
        commands.append(
            ServerCommand(
                CRAFTING_RESULT_COMMAND,
                CraftingResult(
                    status=0,
                    item=pending.result_item,
                    result_type=(
                        2 if int(pending.result_item.item_id) else -1
                    ),
                    item_relations=(),
                    # R225's widget resolves this ID from inventory when it
                    # completes state 2. The accepted inventory delta above
                    # has already installed the result under this ID.
                    field_70=int(pending.result_item.item_id),
                ),
                0,
            )
        )
        packet, packet_bits = encode_server_command_batch(
            tuple(commands), include_terminator=True,
        )
        CharacterService._send_world_loot_state_batch(
            s, packet, packet_bits, label="workbench-crafting-accepted",
        )

    def _handle_crafting_result_acceptance(
        self, s: Session, payload: bytes,
    ) -> None:
        try:
            request = decode_crafting_result_acceptance(payload)
        except ValueError as exc:
            print(
                f"[{GAMEPLAY_SERVICE_NAME}] rejected malformed "
                f"CraftingResultAcceptanceCommand: {exc}"
            )
            return
        CharacterService._accept_gameplay_state_command(
            s, CRAFTING_RESULT_ACCEPTANCE_COMMAND
        )
        finish_pending = None
        accept_pending = None
        snapshot_pending = None
        snapshot_currency = None
        stale = False
        apply_revert_mutation = False
        with s.gameplay_mutation_lock:
            with s.flow_lock:
                s.gameplay_client_command_state[
                    CRAFTING_RESULT_ACCEPTANCE_COMMAND
                ] = request
                pending = s.gameplay_pending_crafting_result
                if pending is None:
                    print(
                        f"[{GAMEPLAY_SERVICE_NAME}] received crafting "
                        f"result decision accepted={request.accepted} "
                        "without a pending result"
                    )
                    return
                current_inventory = s.gameplay_inventory
                currency_is_current = pending.charge_on_prepare or (
                    s.gameplay_currency_state == pending.currency_before
                    and int(s.gameplay_currency_ic)
                    == int(pending.currency_ic_before)
                )
                source_is_current = (
                    current_inventory is pending.source_inventory
                    and self._crafting_inventory_matches_snapshot(
                        current_inventory, pending.inventory_before
                    )
                    and currency_is_current
                    and int(s.gameplay_next_item_id)
                    == int(pending.mutation.next_item_id)
                )
                if request.accepted and source_is_current:
                    # _sync_inventory_live_health acquires flow_lock itself;
                    # keep this staged until that lock can be acquired below.
                    accept_pending = pending
                else:
                    s.gameplay_pending_crafting_result = None
                    stale = request.accepted and not source_is_current
                    snapshot_pending = pending
                    snapshot_currency = s.gameplay_currency_state
                    apply_revert_mutation = (
                        not request.accepted
                        and source_is_current
                        and pending.revert_mutation is not None
                    )
                    if apply_revert_mutation:
                        s.gameplay_inventory = pending.revert_mutation.inventory
                        # Keep the preview's reserved high-water mark. Its
                        # result item ID must not be reused by a later craft.
            if accept_pending is not None:
                CharacterService._sync_inventory_live_health(
                    s, accept_pending.mutation.inventory
                )
                with s.flow_lock:
                    current_inventory = s.gameplay_inventory
                    currency_is_current = accept_pending.charge_on_prepare or (
                        s.gameplay_currency_state
                        == accept_pending.currency_before
                        and int(s.gameplay_currency_ic)
                        == int(accept_pending.currency_ic_before)
                    )
                    still_current = (
                        s.gameplay_pending_crafting_result is accept_pending
                        and current_inventory is accept_pending.source_inventory
                        and self._crafting_inventory_matches_snapshot(
                            current_inventory, accept_pending.inventory_before
                        )
                        and currency_is_current
                        and int(s.gameplay_next_item_id)
                        == int(accept_pending.mutation.next_item_id)
                    )
                    s.gameplay_pending_crafting_result = None
                    if still_current:
                        s.gameplay_inventory = accept_pending.mutation.inventory
                        if not accept_pending.charge_on_prepare:
                            s.gameplay_currency_state = (
                                accept_pending.currency_after
                            )
                            s.gameplay_currency_ic = (
                                accept_pending.currency_ic_after
                            )
                        s.gameplay_next_item_id = (
                            accept_pending.mutation.next_item_id
                        )
                        finish_pending = accept_pending
                    else:
                        stale = True
                        snapshot_pending = accept_pending
                        snapshot_currency = s.gameplay_currency_state
            if finish_pending is not None:
                self._send_accepted_crafting_mutation(s, finish_pending)
                self._finish_accepted_crafting_result(s, finish_pending)
                return
            if snapshot_pending is not None:
                if (
                    apply_revert_mutation
                    and snapshot_pending.revert_mutation is not None
                ):
                    # InventoryInfo serializes health even in a sparse delta.
                    # Refresh it outside flow_lock to avoid lock recursion and
                    # prevent a revert from restoring stale client HP.
                    CharacterService._sync_inventory_live_health(
                        s, snapshot_pending.revert_mutation.inventory
                    )
                self._send_crafting_result_reconciliation(
                    s,
                    snapshot_pending,
                    snapshot_currency,
                    label=(
                        "workbench-crafting-stale-result"
                        if stale else "workbench-crafting-reverted"
                    ),
                    apply_revert_mutation=apply_revert_mutation,
                )
                if apply_revert_mutation:
                    CharacterService._request_account_save(
                        s, "workbench reversion consumed trailing ingredients",
                        flush=True,
                    )
                print(
                    f"[{GAMEPLAY_SERVICE_NAME}] "
                    f"{'discarded stale' if stale else 'reverted'} "
                    "workbench result; "
                    + (
                        "kept_inputs="
                        f"{snapshot_pending.craft_input_item_ids[:2]}, "
                        "consumed_inputs="
                        f"{snapshot_pending.revert_mutation.removed_item_ids}; "
                        if apply_revert_mutation
                        and snapshot_pending.revert_mutation is not None
                        else ""
                    )
                    + "preview cleared and currency synchronized"
                )

    def _handle_glyph_removal(self, s: Session, payload: bytes) -> None:
        request = decode_glyph_removal_request(payload)
        CharacterService._accept_gameplay_state_command(
            s, GLYPH_REMOVAL_COMMAND
        )
        with s.gameplay_inventory_action_lock:
            with s.flow_lock:
                inventory = s.gameplay_inventory
                currency = s.gameplay_currency_state
                next_item_id = s.gameplay_next_item_id
                if s.gameplay_exit_transition_started:
                    return
            try:
                if inventory is None or currency is None:
                    raise ValueError("player inventory is not initialized")
                builder = InventoryMutationBuilder(inventory, next_item_id)
                total_cost = 0
                total_refund = 0
                total_levels_reset = 0
                changed_ids = []
                for item_id in request.item_ids:
                    item = builder.item(item_id)
                    baseline = int(getattr(item, "upgrade_base_level", 0))
                    current = int(item.item_level)
                    if baseline <= 0 or current <= baseline:
                        raise ValueError(
                            f"item {item_id} has no refundable server-tracked upgrade"
                        )
                    difference = current - baseline
                    total_cost += baseline + difference // 200
                    total_levels_reset += difference
                    glyphs_spent = max(
                        0, int(getattr(item, "upgrade_glyphs_spent", 0))
                    )
                    if glyphs_spent <= 0:
                        from dso_server.protocol.item_upgrade_protocol import (
                            item_upgrade_glyph_spend_for_item,
                        )

                        shop_id = str(
                            getattr(
                                s, "gameplay_interaction_npc_shop_id", ""
                            ) or ""
                        ).casefold()
                        price_kind = (
                            "Enchanter" if "enchant" in shop_id else "Smith"
                        )
                        glyphs_spent = item_upgrade_glyph_spend_for_item(
                            item,
                            static_database_path=self.static_database_path,
                            price_kind=price_kind,
                            premium_member=session_membership_is_active(s),
                        )
                    total_refund += glyphs_spent
                    item.item_level = baseline
                    item.upgrade_base_level = 0
                    item.upgrade_glyphs_spent = 0
                    refresh_item_economy_values(
                        self.static_database_path,
                        item,
                        force_melt_value=True,
                    )
                    builder.changed_items.append(copy.deepcopy(item))
                    changed_ids.append(int(item_id))
                if int(currency.gold) < total_cost:
                    raise ValueError(
                        f"glyph removal requires {total_cost} gold; "
                        f"balance is {currency.gold}"
                    )
                mutation = builder.finish()
                changed_items = tuple(
                    copy.deepcopy(item) for item in builder.changed_items
                )
                updated_currency = replace(
                    currency,
                    amount=int(currency.gold) - total_cost,
                    delta=int(currency.glyph_of_power) + total_refund,
                    notify=True,
                )
                actor_id = self._inventory_actor_id(s)
                commands = [ServerCommand(
                    INVENTORY_INFO_COMMAND, mutation.delta,
                    actor_id,
                )]
                commands.extend(
                    ServerCommand(
                        ITEM_INFO_COMMAND, item, actor_id
                    )
                    for item in changed_items
                )
                commands.extend((
                    ServerCommand(
                        CURRENCY_CHANGED_COMMAND, updated_currency,
                        actor_id,
                    ),
                    ServerCommand(
                        INVENTORY_INFO_COMMAND, mutation.final,
                        actor_id,
                    ),
                ))
                packet, packet_bits = encode_server_command_batch(
                    tuple(commands), include_terminator=True
                )
            except (OSError, ValueError) as exc:
                print(f"[{GAMEPLAY_SERVICE_NAME}] rejected glyph removal: {exc}")
                return
            with s.flow_lock:
                s.gameplay_inventory = mutation.inventory
                s.gameplay_currency_state = updated_currency
                s.gameplay_next_item_id = mutation.next_item_id
            CharacterService._send_world_loot_state_batch(
                s, packet, packet_bits, label="glyphs-removed"
            )
            CharacterService._refresh_player_combat_vitals(s)
            CharacterService._request_account_save(
                s, "glyph removal", flush=True
            )
            print(
                f"[{GAMEPLAY_SERVICE_NAME}] removed glyph upgrades from "
                f"items {changed_ids}; returned {total_refund} Glyphs of "
                f"Power, reset {total_levels_reset} levels, charged "
                f"{total_cost} gold"
            )

    def _handle_salvage(self, s: Session, payload: bytes) -> None:
        request = decode_salvage_request(payload)
        CharacterService._accept_gameplay_state_command(s, SALVAGE_COMMAND)
        with s.flow_lock:
            s.gameplay_client_command_state[SALVAGE_COMMAND] = request
            inventory = copy.deepcopy(s.gameplay_inventory)
            currency = s.gameplay_currency_state
            next_item_id = s.gameplay_next_item_id
        try:
            if inventory is None or currency is None:
                raise ValueError("player inventory is not initialized")
            if not request.item_ids:
                raise ValueError("salvage request has no items")
            builder = InventoryMutationBuilder(inventory, next_item_id)
            glyphs = 0
            dust_rewards: dict[str, int] = {}
            salvaged = []
            for item_id in request.item_ids:
                item = builder.item(item_id)
                if int(item_id) in builder.inventory.equipment_slots:
                    raise ValueError("equipped items cannot be melted")
                reward = item_melt_reward(self.static_database_path, item)
                glyphs += int(reward.glyphs)
                if reward.dust_template_id:
                    dust_rewards[reward.dust_template_id] = (
                        dust_rewards.get(reward.dust_template_id, 0)
                        + int(reward.dust_amount)
                    )
                salvaged.append((item.template_id, item.item_level))
                builder.consume(item_id)
            for template_id, amount in sorted(dust_rewards.items()):
                builder.add_item(
                    load_purchase_item_definition(
                        self.static_database_path, template_id
                    ),
                    amount,
                    item_level=1,
                )
            mutation = builder.finish()
            updated_currency = credit_fixed_currency(currency, glyph=glyphs)
            actor_id = self._inventory_actor_id(s)
            packet, packet_bits = encode_server_command_batch(
                (
                    ServerCommand(
                        INVENTORY_INFO_COMMAND,
                        mutation.delta,
                        actor_id,
                    ),
                    ServerCommand(
                        CURRENCY_CHANGED_COMMAND,
                        updated_currency,
                        actor_id,
                    ),
                    ServerCommand(
                        INVENTORY_INFO_COMMAND,
                        mutation.final,
                        actor_id,
                    ),
                ),
                include_terminator=True,
            )
        except (OSError, ValueError) as exc:
            print(f"[{GAMEPLAY_SERVICE_NAME}] rejected salvage: {exc}")
            return
        with s.flow_lock:
            s.gameplay_currency_state = updated_currency
            s.gameplay_inventory = mutation.inventory
            s.gameplay_next_item_id = mutation.next_item_id
        CharacterService._send_world_loot_state_batch(
            s, packet, packet_bits, label="items-salvaged"
        )
        CharacterService._request_account_save(
            s, "inventory items salvaged", flush=True
        )
        self._daily_challenge_feed(s, "ItemsSalvaged", count=len(salvaged))
        print(
            f"[{GAMEPLAY_SERVICE_NAME}] melted {salvaged}; "
            f"credited {glyphs} Glyphs of Power and {dust_rewards}"
        )

    @staticmethod
    def _handle_gauntlet_notification(s: Session, payload: bytes) -> None:
        request = decode_gauntlet_notification(payload)
        CharacterService._accept_gameplay_state_command(s, 0x012B)
        response = encode_gauntlet_notification_response(request, actor_id=0)
        s.send_reliable_ordered(
            response,
            track=True,
            label="gauntlet-notification-response",
        )
        print(
            f"[{GAMEPLAY_SERVICE_NAME}] handled GauntletNotificationInfo "
            f"({request.category}, {request.notification}); sent serialized "
            "0x012c response"
        )

    def _handle_quick_slots(self, s: Session, payload: bytes) -> None:
        """Apply one indexed client quickbar and persist the complete set."""

        decoded = decode_simple_gameplay_command(payload)
        bar_index = int(decoded.bar_index)
        if not 0 <= bar_index < 10:
            raise ValueError(
                f"QuickSlots bar index {bar_index} is outside [0, 10)"
            )
        if len(decoded.slots) not in (17, 18):
            raise ValueError(
                f"QuickSlots bar {bar_index} has {len(decoded.slots)} "
                "entries; expected 17 or 18"
            )
        slots = []
        for slot in decoded.slots:
            kind = int(slot.kind)
            resource_id = (
                None if slot.resource_id is None else str(slot.resource_id)
            )
            if kind == 0xFFFFFFFF:
                if resource_id is not None:
                    raise ValueError(
                        "empty QuickSlots entry carries a resource id"
                    )
            elif not resource_id or len(resource_id) > 256:
                raise ValueError(
                    "occupied QuickSlots entry has an invalid resource id"
                )
            slots.append(QuickSlotInfo(kind, resource_id))

        # ActionSlot 0x0a (QuickSlotsInfo entry 10) is the dedicated MountSlot.
        # Validate each resource together with its entry index so that the
        # selected mount is retained there and rejected from ordinary slots.
        with s.flow_lock:
            owned_stickerbook_ids = tuple(
                s.gameplay_stickerbook_entries
            )
        owned_mount_ids = set(release225_mount_quickbar_resources(
            self.static_database_path, owned_stickerbook_ids
        ))

        def slot_allowed(index, slot):
            if not release225_quickbar_slot_allowed(
                self.static_database_path, slot, slot_index=index
            ):
                return False
            if index == 10 and slot.kind != 0xFFFFFFFF:
                return str(slot.resource_id or "") in owned_mount_ids
            return True

        discarded_unsupported = tuple(
            (index, str(slot.resource_id or ""))
            for index, slot in enumerate(slots)
            if slot.kind != 0xFFFFFFFF
            and not slot_allowed(index, slot)
        )
        new_slots = tuple(
            QuickSlotInfo(0xFFFFFFFF, None)
            if not slot_allowed(index, slot)
            else slot
            for index, slot in enumerate(slots)
        )
        quick_slots_echo_correction = None
        quickbar_info_echo_refresh = None
        with s.flow_lock:
            current = s.gameplay_quick_slots
            bars = (
                list(current.quickbars)
                if isinstance(current, QuickSlotsInfo)
                else []
            )
            # Map bootstrap can make the client emit an empty full-bar echo
            # while its BottomBar is rebuilding. Preserve assignments from
            # the source map for each bar's first post-init command; after
            # that one echo, explicit user edits (including clears) apply
            # normally.
            pending_echo_bars = set(getattr(
                s, "gameplay_quick_slots_init_echo_pending_bars", ()
            ))
            if bar_index in pending_echo_bars:
                pending_echo_bars.discard(bar_index)
                s.gameplay_quick_slots_init_echo_pending_bars = (
                    pending_echo_bars
                )
                if bar_index < len(bars):
                    saved_bar = bars[bar_index]
                    merged_slots = list(new_slots)
                    restored = []
                    for index, saved_slot in enumerate(saved_bar):
                        if (
                            index < len(merged_slots)
                            and merged_slots[index].kind == 0xFFFFFFFF
                            and saved_slot.kind != 0xFFFFFFFF
                        ):
                            merged_slots[index] = saved_slot
                            restored.append(index)
                    if restored:
                        new_slots = tuple(merged_slots)
                        print(
                            f"[{GAMEPLAY_SERVICE_NAME}] preserved saved "
                            f"quickbar echo for bar {bar_index}; "
                            f"restored slots {restored}"
                        )
                        if not bool(getattr(
                            s,
                            "gameplay_quick_slots_init_echo_correction_sent",
                            False,
                        )):
                            s.gameplay_quick_slots_init_echo_correction_sent = True
                            quick_slots_echo_correction = copy.deepcopy(
                                s.gameplay_quick_slots
                            )
                            quickbar_info_echo_refresh = copy.deepcopy(
                                s.gameplay_quickbar_info
                            )
            # The client emits an initial empty slot snapshot while rebuilding
            # the BottomBar after a map handoff. Preserve the authoritative
            # MountSlot entry during that short echo window; subsequent user
            # edits can clear it normally.
            if (
                time.monotonic() < float(getattr(s, 'gameplay_quick_slots_init_echo_until', 0.0)) and len(new_slots) > 10 and (new_slots[10].kind == 4294967295)
            ):
                saved_mount = next((
                    bar[10]
                    for bar in bars
                    if len(bar) > 10
                    and bar[10].kind == 2
                    and str(bar[10].resource_id or "") in owned_mount_ids
                ), None)
                if saved_mount is not None:
                    mutable_slots = list(new_slots)
                    mutable_slots[10] = saved_mount
                    new_slots = tuple(mutable_slots)
            slot_count = len(new_slots)
            # In R225, combat skill slots occupy indices 0..9 (LMB, RMB, Tab, 1..7).
            # Common/shared bottombar slots start at index 10 (mount) or 11 (consumables).
            common_slot_start = 10
            empty_bar = tuple(
                new_slots[i] if i >= common_slot_start else QuickSlotInfo(0xFFFFFFFF, None)
                for i in range(slot_count)
            )
            while len(bars) <= bar_index:
                bars.append(empty_bar)
            changed = bars[bar_index] != new_slots
            if changed:
                bars[bar_index] = new_slots
                for idx in range(len(bars)):
                    if idx == bar_index:
                        continue
                    bar_l = list(bars[idx])
                    while len(bar_l) < slot_count:
                        bar_l.append(QuickSlotInfo(0xFFFFFFFF, None))
                    for slot_idx in range(common_slot_start, min(slot_count, len(bar_l))):
                        bar_l[slot_idx] = new_slots[slot_idx]
                    bars[idx] = tuple(bar_l)
                s.gameplay_quick_slots = QuickSlotsInfo(tuple(bars))
            s.gameplay_client_command_state[0x0051] = decoded
            if (
                changed
                and quick_slots_echo_correction is not None
                and isinstance(s.gameplay_quick_slots, QuickSlotsInfo)
            ):
                quick_slots_echo_correction = copy.deepcopy(
                    s.gameplay_quick_slots
                )
        if quick_slots_echo_correction is not None:
            character = s.gameplay_character
            if character is not None:
                skill_book = skill_book_snapshot(
                    self.static_database_path,
                    character.class_id,
                    character.level,
                    quick_slots=quick_slots_echo_correction,
                )
                CharacterService._send_stickerbook_commands(
                    s,
                    (
                        ServerCommand(
                            SKILL_BOOK_INFO_COMMAND,
                            skill_book,
                            self._inventory_actor_id(s),
                        ),
                        ServerCommand(
                            QUICK_SLOTS_INFO_COMMAND,
                            quick_slots_echo_correction,
                            self._inventory_actor_id(s),
                        ),
                        ServerCommand(
                            QUICKBAR_INFO_COMMAND,
                            quickbar_info_echo_refresh,
                            self._inventory_actor_id(s),
                        ),
                    ),
                    label="restore-r225-skillbar-on-first-echo",
                )
                print(
                    f"[{GAMEPLAY_SERVICE_NAME}] restored R225 skillbar on "
                    f"first empty QuickSlots echo for {character.name}"
                )
        if not changed:
            # The client repeats its complete ten-bar snapshot during login
            # and can repeat it while reliable traffic is recovering. An
            # identical bar is an acknowledgement of authoritative state,
            # not a new account mutation.
            return
        CharacterService._accept_gameplay_state_command(s, 0x0051)
        # QuickSlotsCommand can echo a full bar snapshot for every bar during
        # map/bootstrap recovery. AccountStateStore already writes snapshots
        # on its background writer and coalesces them by character; waiting for
        # SQLite here would stall this session's ordered gameplay-input queue.
        CharacterService._request_account_save(s, "quick slots changed")
        print(
            f"[{GAMEPLAY_SERVICE_NAME}] queued {slot_count} quick slots for "
            f"bar {bar_index}"
            + (
                " (discarded unsupported entries: "
                + ", ".join(
                    f"{index}={resource_id}"
                    for index, resource_id in discarded_unsupported
                )
                + ")"
                if discarded_unsupported else ""
            )
        )

    def _handle_prop_request(self, s: Session, payload: bytes) -> None:
        request = decode_simple_gameplay_command(payload)
        CharacterService._accept_gameplay_state_command(s, PROP_REQUEST_COMMAND)
        with s.flow_lock:
            s.gameplay_client_command_state[PROP_REQUEST_COMMAND] = request
            gameplay_map = s.gameplay_map or DEFAULT_GAMEPLAY_MAP
        self._quest_sync_props(s)
        props = CharacterService._map_event_prop_info(s)
        if props is None:
            props = load_local_crafting_props(
                self.static_database_path, gameplay_map
            )
        actor_id = self._inventory_actor_id(s)
        packet, packet_bits = encode_server_command_batch(
            (
                ServerCommand(
                    PROP_INFO_COMMAND,
                    props,
                    actor_id,
                ),
            ),
            include_terminator=True,
        )
        # Event props can make this response larger than the client's MTU.
        # An unsplit reply then blocks every later reliable-ordered command,
        # including SwitchMap, even when the switch datagram itself is ACKed.
        CharacterService._send_world_loot_state_batch(
            s, packet, packet_bits, label="prop-info-response",
        )
        print(
            f"[{GAMEPLAY_SERVICE_NAME}] handled PropRequest for "
            f"{gameplay_map!r}: sent {len(props.entries)} typed prop(s)"
        )
        ui_timer = getattr(s, "gameplay_player_ui_refresh_timer", None)
        if ui_timer is not None:
            with s.flow_lock:
                timer = getattr(s, "gameplay_player_ui_refresh_timer", None)
                s.gameplay_player_ui_refresh_timer = None
            if timer is not None:
                timer.cancel()
                with s.flow_lock:
                    inv = getattr(s, "gameplay_inventory", None)
                if inv is not None:
                    CharacterService._restore_initial_player_ui_after_load(
                        self, s, actor_id, str(gameplay_map),
                        equipment_allocation_snapshot(inv),
                    )

    def _active_npc_definitions(self, s: Session) -> tuple[LocalNPCDefinition, ...]:
        """Use the map instance's event sets for both dialogs and quest refreshes.

        Quest-gated NPCs (e.g. a0002 hub smith_01/spellweaver_01 behind
        a0002_start_hub_02/04) have no map-local event driving them, so the
        shared runtime never enables their set. The quest log is the durable
        record of which gated target the player is meeting, so its open
        encounter/talk steps re-activate their flags per player
        (see _quest_reveal_flags).
        """
        gameplay_map = s.gameplay_map or DEFAULT_GAMEPLAY_MAP
        try:
            reveal = frozenset(
                CharacterService._quest_reveal_flags(self, s, gameplay_map)
            )
        except Exception:
            reveal = frozenset()
        runtime = getattr(s, "gameplay_map_event_runtime", None)
        # _load_initialization_world publishes NPCs using the selected map
        # access group's event flag. Keep that flag in the request-side
        # catalog too, regardless of whether this session has a live shared
        # event runtime; otherwise the client can see the NPC but its
        # NPCRequest/Encounter actor id cannot be resolved after a map hop.
        access_group_flag = frozenset()
        access_group_id = getattr(s, "gameplay_map_access_group_id", None)
        if access_group_id:
            access_group_flag = frozenset(
                (str(access_group_id).casefold(),)
            )
        if runtime is None:
            active = frozenset(
                CharacterService._event_catalog(self).active_event_flags()
            ) | frozenset(reveal) | access_group_flag
            definitions = load_local_npc_definitions(
                self.static_database_path, gameplay_map,
                include_inactive_event_sets=False,
                active_event_flags=active,
            )
            definitions = select_local_npc_difficulty_variants(
                definitions,
                getattr(s, "gameplay_map_difficulty", 0),
            )
            if NPC_TRACE:
                print(
                    f"[NPC-TRACE] _active_npc_definitions(runtime=None) "
                    f"map={gameplay_map!r} flags={sorted(active)} "
                    f"access_group={getattr(s, 'gameplay_map_access_group_id', None)!r} "
                    f"npc_count={len(definitions)}"
                )
            return definitions
        with runtime.lock:
            running = frozenset(runtime.active_flags())
            defended_npcs = {run.npc_actor_id for run in getattr(runtime, "holdgrounds", {}).values()
                             if not run.stopped}
        try:
            scheduled = frozenset(
                CharacterService._event_catalog(self).active_event_flags()
            )
        except Exception:
            scheduled = frozenset()
        # Quest reveal does not override server-driven map-local events;
        # those sets stay gated on the running event so instance phasing is
        # preserved. Client-only events cannot be started by the server
        # runtime, however, so their per-player quest reveal flag must remain
        # eligible when resolving the quest NPC behind that event set.
        try:
            catalog = runtime.catalog
            reveal = frozenset(
                flag for flag in reveal
                if (lambda ev: (
                    ev is None
                    or not ev.applies_to(gameplay_map)
                    or ev.client_only
                ))(
                    catalog.event(str(flag).casefold())
                )
            )
        except Exception:
            pass
        active = active_local_map_event_flags(
            gameplay_map,
            frozenset(running)
            | frozenset(scheduled)
            | frozenset(reveal)
            | access_group_flag,
        )
        definitions = load_local_npc_definitions(
            self.static_database_path, gameplay_map,
            include_inactive_event_sets=False,
            active_event_flags=active,
        )
        selected_difficulty = max(
            int(getattr(s, "gameplay_map_difficulty", 0) or 0),
            int(getattr(runtime, "scaling_difficulty", 0) or 0),
        )
        definitions = select_local_npc_difficulty_variants(
            definitions, selected_difficulty,
        )
        definitions = tuple(definition for definition in definitions
                            if local_npc_actor_id(definition) not in defended_npcs)
        if NPC_TRACE:
            print(
                f"[NPC-TRACE] _active_npc_definitions(runtime=active) "
                f"map={gameplay_map!r} flags={sorted(active)} "
                f"running={sorted(running)} npc_count={len(definitions)}"
            )
        return definitions

    def _resolve_npc_interaction(self, s: Session, actor_id: int) -> LocalNPCDefinition | None:
        definitions = CharacterService._active_npc_definitions(self, s)
        if int(actor_id) != 0:
            result = next((d for d in definitions if int(actor_id) in {
                int(d.actor_id), local_npc_actor_id(d),
            }), None)
            if NPC_TRACE:
                if result is not None:
                    print(
                        f"[NPC-TRACE] _resolve_npc_interaction "
                        f"actor_id={actor_id} found=yes "
                        f"template={result.template_id!r}"
                    )
                else:
                    print(
                        f"[NPC-TRACE] _resolve_npc_interaction "
                        f"actor_id={actor_id} found=NO "
                        f"(searched {len(definitions)} defs)"
                    )
            return result
        # Static-scene NPCs may request their role with actor zero before
        # their dynamic actor is attached. The request carries no identity, so
        # the answer is the nearest authored NPC row to the player.
        with s.flow_lock:
            encounter = s.gameplay_monster_encounter
            last_move = s.gameplay_last_move
            spawn_position = s.gameplay_spawn_position
        player_position = (
            encounter.coordinate_frame.wire_to_world(last_move.relative_position)
            if encounter is not None and last_move is not None else spawn_position
        )
        if player_position is None:
            if NPC_TRACE:
                print("[NPC-TRACE] actor zero has no player position")
            return None

        def distance(candidate):
            return math.hypot(
                candidate.position[0] - player_position[0],
                candidate.position[2] - player_position[2],
            )

        definition = min(definitions, key=distance, default=None)
        # The client names a scene NPC with actor zero exactly when it has no
        # actor of its own for it, so an event set the active catalog drops (the
        # event herald, a questgiver for an unopened map) can never be resolved
        # from that list. Worse, when a registered NPC happens to stand closer
        # the active list answers with the wrong role. Merge the whole scene
        # catalog into the same proximity search: the nearest authored row wins,
        # and because every registered row is already in it, any answer the
        # client could match by actor id stays exactly what it was.
        try:
            map_id = s.gameplay_map or DEFAULT_GAMEPLAY_MAP
            runtime = getattr(s, "gameplay_map_event_runtime", None)
            defended = set()
            if runtime is not None:
                with runtime.lock:
                    defended = {
                        int(run.npc_actor_id)
                        for run in getattr(runtime, "holdgrounds", {}).values()
                        if not run.stopped
                    }
            scene = load_local_npc_definitions(
                self.static_database_path, map_id,
                include_inactive_event_sets=True,
            )
            scene = select_local_npc_difficulty_variants(
                scene,
                max(
                    int(getattr(s, "gameplay_map_difficulty", 0) or 0),
                    int(getattr(runtime, "scaling_difficulty", 0) or 0),
                ),
            )
            scene = tuple(
                candidate for candidate in scene
                if int(local_npc_actor_id(candidate)) not in defended
            )
            scene_nearest = min(scene, key=distance, default=None)
            if scene_nearest is not None and (
                definition is None
                or distance(scene_nearest) < distance(definition)
            ):
                definition = scene_nearest
        except Exception as exc:
            if NPC_TRACE:
                print(
                    f"[NPC-TRACE] actor-zero scene merge failed: "
                    f"{type(exc).__name__}: {exc}"
                )
        if NPC_TRACE:
            # A rejected actor-zero request is otherwise silent: the gate is
            # the only record of how far the click was from every candidate.
            nearest = sorted(
                ((distance(candidate), candidate) for candidate in definitions),
                key=lambda item: item[0],
            )[:3]
            print(
                "[NPC-TRACE] actor zero proximity: player="
                f"{tuple(round(value, 2) for value in player_position)} "
                f"nearest_active="
                f"{[(round(value, 2), item.template_id) for value, item in nearest]} "
                f"gate={_ACTOR_ZERO_ACTIVE_RADIUS:g}"
            )
            if definition is not None:
                print(
                    "[NPC-TRACE] actor zero candidate: "
                    f"{definition.template_id!r} at "
                    f"{distance(definition):.2f}m "
                    f"(registered={definition in definitions})"
                )
        if (
            definition is not None
            and distance(definition) <= _ACTOR_ZERO_ACTIVE_RADIUS
        ):
            return definition

        try:
            map_id = s.gameplay_map or DEFAULT_GAMEPLAY_MAP
            reveal = CharacterService._quest_reveal_flags(self, s, map_id)
            if not reveal:
                return None
            event_sets = load_local_event_set_flags(
                self.static_database_path, map_id,
            )
            targets = load_local_npc_definitions(
                self.static_database_path, map_id,
                include_inactive_event_sets=True,
            )
            quest_targets = tuple(
                candidate for candidate in targets
                if int(getattr(candidate, "event_set_row", -1)) >= 0
                and event_sets.get(
                    int(candidate.event_set_row), frozenset(),
                ) & reveal
            )
            target = min(quest_targets, key=distance, default=None)
            # Dikenli Valley's Normal entry is about 50 m from Wael. The
            # client can request the client-only scene NPC as actor zero
            # before its network actor is registered, so allow that authored
            # quest target to resolve from the entrance as well.
            approach_radius = (
                64.0 if map_key(map_id) == "h0006_valley_dun" else 24.0
            )
            if target is not None and distance(target) <= approach_radius:
                if NPC_TRACE:
                    print(
                        f"[NPC-TRACE] actor zero resolved quest target "
                        f"{target.template_id!r} at {distance(target):.1f}m"
                    )
                return target
        except Exception as exc:
            if NPC_TRACE:
                print(
                    f"[NPC-TRACE] actor-zero quest target lookup failed: "
                    f"{type(exc).__name__}: {exc}"
                )
        return None

    def _process_npc_interaction(self, s: Session, actor_id: int, *, label: str) -> None:
        definition = CharacterService._resolve_npc_interaction(self, s, actor_id)
        if definition is None:
            if NPC_TRACE:
                print(
                    f"[NPC-TRACE] _process_npc_interaction {label} "
                    f"FAILED: actor_id={actor_id} map={s.gameplay_map!r} "
                    f"access_group="
                    f"{getattr(s, 'gameplay_map_access_group_id', None)!r} "
                    f"runtime_attached="
                    f"{getattr(s, 'gameplay_map_event_runtime', None) is not None}"
                )
            print(
                f"[{GAMEPLAY_SERVICE_NAME}] {label} references unknown "
                f"local actor {actor_id}"
            )
            return

        # Actor zero can be a map-load lookup rather than an actual encounter.
        # Return the target NPCInfo while the player approaches, but only feed
        # quest progress once the lookup is inside the normal interaction range.
        in_interaction_range = True
        if int(actor_id) == 0:
            with s.flow_lock:
                encounter = s.gameplay_monster_encounter
                last_move = s.gameplay_last_move
                spawn_position = s.gameplay_spawn_position
            player_position = (
                encounter.coordinate_frame.wire_to_world(
                    last_move.relative_position
                )
                if encounter is not None and last_move is not None
                else spawn_position
            )
            if player_position is not None:
                in_interaction_range = math.hypot(
                    definition.position[0] - player_position[0],
                    definition.position[2] - player_position[2],
                ) <= 8.0
        if in_interaction_range:
            # Resolve the encounter, including any same-NPC hand-in it
            # unlocks, before building the dialog shown to the client.
            CharacterService._quest_on_npc_encounter(
                self, s, definition.template_id,
            )
        npc_info = CharacterService._quest_decorate_npc_info(
            # Actor 0 is a client-side proximity lookup, not the NPC's
            # identity. Once resolved, return NPCInfo under the concrete
            # actor the client knows from NewNPC; an actor-0 response cannot
            # be matched to the clicked NPC and its interaction list is lost.
            self, s, local_npc_info(definition),
            definition.template_id,
        )
        if int(actor_id) != 0:
            # Actor zero is a proximity/map-load lookup, not the player's
            # chosen workstation. Letting it replace this field can make the
            # next item-upgrade request use the wrong Smith/Enchanter table.
            with s.flow_lock:
                s.gameplay_interaction_npc_shop_id = (
                    str(definition.shop_id or "").strip() or None
                )
        response = encode_npc_batch(NPCBatch((npc_info,)))
        s.send_reliable_ordered(
            response,
            track=True,
            label="npc-info-response",
        )
        print(
            f"[{GAMEPLAY_SERVICE_NAME}] handled {label} for "
            f"{definition.template_id!r} actor {npc_info.actor_id}: "
            f"sent typed NPCInfo category {npc_info.category}"
        )
        if NPC_TRACE:
            print(
                f"[NPC-TRACE] NPCInfo {definition.template_id!r}: "
                f"interactions={[(item.source, item.field_08, item.target, item.field_18) for item in npc_info.interactions]!r}; "
                f"barters={[(item.name, item.values, item.field_28, item.enabled) for item in npc_info.string_sets]!r}; "
                f"links={[(item.source, item.target, item.field_10, item.enabled) for item in npc_info.links]!r}"
            )

    def _handle_npc_encounter(self, s: Session, payload: bytes) -> None:
        request = decode_simple_gameplay_command(payload)
        CharacterService._accept_gameplay_state_command(s, ENCOUNTER_COMMAND)
        with s.flow_lock:
            s.gameplay_client_command_state[ENCOUNTER_COMMAND] = request
        self._process_npc_interaction(s, request.value, label="EncounterCommand")

    def _handle_npc_request(self, s: Session, payload: bytes) -> None:
        request = decode_simple_gameplay_command(payload)
        CharacterService._accept_gameplay_state_command(s, NPC_REQUEST_COMMAND)
        with s.flow_lock:
            s.gameplay_client_command_state[NPC_REQUEST_COMMAND] = request
        self._process_npc_interaction(s, request.value, label="NPCRequest")

    def _handle_enchantment_transfer(self, s: Session, request) -> None:
        """Exchange all or one selected enchantment between two workbench items."""

        print(
            f"[{GAMEPLAY_SERVICE_NAME}] received enchantment-transfer request: "
            f"recipe={request.recipe_id!r}, payment={request.payment_currency}, "
            f"items={request.item_ids}, amount={request.amount}, "
            f"mode={request.mode}, selections="
            f"({request.field_10}, {request.field_14})"
        )
        with s.flow_lock:
            source_inventory = s.gameplay_inventory
            inventory = copy.deepcopy(source_inventory)
            currency_before = s.gameplay_currency_state
            currency = copy.deepcopy(currency_before)
            currency_ic_before = int(s.gameplay_currency_ic)
            next_item_id = s.gameplay_next_item_id
        try:
            if inventory is None or currency is None:
                raise ValueError("player inventory is not initialized")
            recipe_key = str(request.recipe_id).strip().casefold()
            if recipe_key[-1:].isdigit():
                recipe_key = recipe_key[:-1]
            normalized_recipe = "".join(
                character for character in recipe_key if character.isalnum()
            )
            is_transfer_recipe = "enchantmenttransfer" in normalized_recipe
            all_transfer = is_transfer_recipe and (
                "all" in normalized_recipe
                or normalized_recipe == "enchantmenttransfer"
                or (
                    int(request.field_10) == 0xFFFFFFFF
                    and int(request.field_14) == 0xFFFFFFFF
                )
            )
            single_transfer = is_transfer_recipe and not all_transfer
            if not (all_transfer or single_transfer):
                raise ValueError(
                    "payment selector 5 has unsupported crafting rule "
                    f"{request.recipe_id!r}"
                )
            if len(request.item_ids) != 2 or int(request.amount) != 1:
                raise ValueError(
                    "enchantment transfer requires exactly two items and one execution"
                )
            first_id, second_id = (int(value) for value in request.item_ids)
            if first_id == second_id:
                raise ValueError("enchantment transfer requires two different items")

            transfer_factor = load_enchantment_transfer_factor(
                self.static_database_path, request.recipe_id
            )
            refresh_inventory_economy_values(
                self.static_database_path,
                inventory,
                item_ids=(first_id, second_id),
                force_melt_value=True,
            )
            builder = InventoryMutationBuilder(inventory, next_item_id)
            first = builder.item(first_id)
            second = builder.item(second_id)
            templates = prime_world_loot_cache(self.static_database_path).items_by_id
            first_template = templates.get(first.template_id)
            second_template = templates.get(second.template_id)
            if not _is_equipment_row(first_template) or not _is_equipment_row(second_template):
                raise ValueError("enchantment transfer requires two equipment items")
            first_slots = frozenset(_tokens(first_template.get("SlotType")))
            second_slots = frozenset(_tokens(second_template.get("SlotType")))
            if not first_slots or first_slots != second_slots:
                raise ValueError("enchantment transfer requires matching equipment slots")
            equipped = any(item_id in inventory.equipment_slots
                           for item_id in (first_id, second_id))
            first_enchantments = copy.deepcopy(first.enchantments)
            second_enchantments = copy.deepcopy(second.enchantments)
            if not first_enchantments or not second_enchantments:
                raise ValueError(
                    "both items need at least one enchantment to transfer"
                )
            glyph_cost = transfer_factor * (
                max(0, int(first.field_34))
                + max(0, int(second.field_34))
            )
            if glyph_cost <= 0:
                raise ValueError("enchantment transfer has no Glyphs of Power cost")
            if int(currency.glyph_of_power) < glyph_cost:
                raise ValueError(
                    f"enchantment transfer requires {glyph_cost} Glyphs of Power; "
                    f"balance is {int(currency.glyph_of_power)}"
                )
            updated_currency = replace(
                currency,
                delta=int(currency.glyph_of_power) - glyph_cost,
                notify=True,
            )
            first_index = int(request.field_10)
            second_index = int(request.field_14)
            if all_transfer:
                # All-transfer exchanges the complete enchantment sets. Item
                # rarities can provide different line counts, so requiring
                # equal lengths incorrectly rejected otherwise valid pairs.
                first.enchantments = second_enchantments
                second.enchantments = first_enchantments
            else:
                if not (
                    0 <= first_index < len(first_enchantments)
                    and 0 <= second_index < len(second_enchantments)
                ):
                    raise ValueError(
                        "selected enchantment position is outside its item"
                    )
                first_enchantments[first_index], second_enchantments[second_index] = (
                    second_enchantments[second_index],
                    first_enchantments[first_index],
                )
                first.enchantments = first_enchantments
                second.enchantments = second_enchantments

            # Give the client fresh item objects so the workbench result and
            # inventory manager cannot keep displaying cached enchantments
            # under the old item IDs. Slot/equipment references are remapped
            # and published through InventoryInfo's replacement map.
            for item in (first, second):
                refresh_item_economy_values(
                    self.static_database_path, item, force_melt_value=True,
                )
                builder.rekey_item(item.item_id, preserve_seed=True)
            mutation = builder.finish()
            # These are replacement allocations with new IDs, so retain the
            # mutation flag that tells the client to apply changed-item and
            # old-to-new reference mappings.
            mutation.delta.field_1e0 = True
            result_items = tuple(copy.deepcopy(item) for item in mutation.changed_items)
            # State 1 is the workbench preview. Leave the replacement items,
            # inventory delta, and Glyph debit staged until acceptance.
            packet, packet_bits = encode_server_command_batch(
                (
                    ServerCommand(
                        CRAFTING_RESULT_COMMAND,
                        CraftingResult(
                            status=0,
                            item=result_items[0],
                            result_type=1,
                            item_relations=(),
                            # Keep the same result identity through preview
                            # and state-2 completion.
                            field_70=int(result_items[0].item_id),
                        ),
                        0,
                    ),
                ),
                include_terminator=True,
            )
        except (OSError, ValueError) as exc:
            print(f"[{GAMEPLAY_SERVICE_NAME}] rejected enchantment transfer: {exc}")
            return
        with s.flow_lock:
            if (
                s.gameplay_inventory is not source_inventory
                or s.gameplay_currency_state != currency_before
                or int(s.gameplay_currency_ic) != currency_ic_before
                or int(s.gameplay_next_item_id) != int(next_item_id)
                or s.gameplay_pending_crafting_result is not None
            ):
                print(
                    f"[{GAMEPLAY_SERVICE_NAME}] rejected enchantment transfer: "
                    "player state changed before result"
                )
                return
            s.gameplay_next_item_id = mutation.next_item_id
            s.gameplay_pending_crafting_result = PendingCraftingResult(
                source_inventory=source_inventory,
                inventory_before=clone_inventory_info(source_inventory),
                currency_before=currency_before,
                currency_ic_before=currency_ic_before,
                mutation=mutation,
                result_item=result_items[0],
                currency_after=updated_currency,
                currency_ic_after=currency_ic_before,
                transfer_item_ids=(first_id, second_id),
                transfer_result_ids=tuple(
                    int(item.item_id) for item in result_items
                ),
                glyph_cost=glyph_cost,
                equipped=equipped,
            )
        CharacterService._send_world_loot_state_batch(
            s, packet, packet_bits, label="workbench-enchantment-transfer"
        )
        print(
            f"[{GAMEPLAY_SERVICE_NAME}] awaiting acceptance for enchantment "
            f"transfer between items {first_id} and {second_id}; "
            f"result_ids={tuple(item.item_id for item in result_items)}, "
            f"cost={glyph_cost} Glyphs of Power"
        )

    def _handle_crafting(self, s: Session, payload: bytes) -> None:
        # Also protect callers outside the queued dispatch path. This RLock
        # is the same mutation gate used by inventory commands and transfers.
        with s.gameplay_mutation_lock:
            self._handle_crafting_locked(s, payload)

    def _handle_crafting_locked(self, s: Session, payload: bytes) -> None:
        request = decode_crafting_request(payload)
        CharacterService._accept_gameplay_state_command(s, CRAFTING_COMMAND)
        with s.flow_lock:
            if s.gameplay_pending_crafting_result is not None:
                print(
                    f"[{GAMEPLAY_SERVICE_NAME}] rejected crafting: "
                    "previous result is awaiting acceptance"
                )
                return
            s.gameplay_client_command_state[CRAFTING_COMMAND] = request
        try:
            validate_crafting_recipe_access(s, request.recipe_id, self.static_database_path)
        except (OSError, ValueError) as exc:
            print(f"[{GAMEPLAY_SERVICE_NAME}] rejected crafting: {exc}")
            return
        normalized_recipe_id = "".join(
            character
            for character in str(request.recipe_id).casefold()
            if character.isalnum()
        )
        if "enchantmenttransfer" in normalized_recipe_id:
            self._handle_enchantment_transfer(s, request)
            return
        with s.flow_lock:
            source_inventory = s.gameplay_inventory
            inventory = copy.deepcopy(source_inventory)
            currency = s.gameplay_currency_state
            ic_balance = s.gameplay_currency_ic
            next_item_id = s.gameplay_next_item_id
            source_character = s.gameplay_character
            character = copy.deepcopy(source_character)
        try:
            if inventory is None or currency is None or character is None:
                raise ValueError("player inventory is not initialized")
            if not 1 <= int(request.amount) <= 1_000_000:
                raise ValueError("craft amount is outside 1..1000000")
            if len(set(request.item_ids)) != len(request.item_ids):
                raise ValueError("crafting repeats an ingredient item ID")
            items_by_id = {
                int(item.item_id): item for item in inventory.items
            }
            try:
                selected_template_ids = tuple(
                    items_by_id[int(item_id)].template_id
                    for item_id in request.item_ids
                )
            except KeyError as exc:
                raise ValueError(
                    f"crafting ingredient item {int(exc.args[0])} "
                    "does not exist"
                ) from exc
            recipe = load_crafting_recipe(
                self.static_database_path,
                request.recipe_id,
                selected_template_ids=selected_template_ids,
            )
            ingredients = resolve_crafting_ingredients(
                recipe, selected_template_ids
            )
            craft_count = crafting_execution_count(recipe, request)
            if int(character.level) < recipe.minimum_level:
                raise ValueError("character level is below recipe unlock")
            if (
                recipe.unlock_resource_id
                and recipe.unlock_resource_id
                not in s.gameplay_recipe_book_resources
            ):
                raise ValueError(
                    "recipe is not present in the character recipe book"
                )
            builder = InventoryMutationBuilder(inventory, next_item_id)
            equipment_before = copy.deepcopy(inventory.equipment_slots)
            consumable_amount = 0
            special_equipment_result_ids = set()
            reroll_glyph_compensation = 0
            is_unique_reroll = (
                recipe.crafting_recipe_type == "ItemUpgrade"
                and recipe.result_template_id.startswith("REROLL_")
            )
            if is_unique_reroll:
                reroll_result_ids, reroll_glyph_compensation = apply_unique_item_reroll(
                    self.static_database_path,
                    recipe,
                    builder,
                    request.item_ids,
                    class_name=CLASS_NAMES[int(character.class_id)],
                )
                result_item_ids = set(reroll_result_ids)
                output_amount = craft_count
            elif (
                equipment_recipe_result_ids := apply_equipment_recipe_mutation(
                    self.static_database_path,
                    recipe,
                    builder,
                    request.item_ids,
                    ingredients,
                    class_name=CLASS_NAMES[int(character.class_id)],
                    map_difficulty=int(s.gameplay_map_difficulty),
                )
            ) is not None:
                if craft_count != 1:
                    raise ValueError(
                        "equipment upgrade and refresh recipes only support one execution"
                    )
                result_item_ids = set(equipment_recipe_result_ids)
                output_amount = 1
            elif is_dynamic_crafting_recipe(recipe):
                result_item_ids = set(
                    apply_dynamic_equipment_craft(
                        self.static_database_path,
                        recipe,
                        builder,
                        request.item_ids,
                        class_name=CLASS_NAMES[int(character.class_id)],
                    )
                )
                output_amount = craft_count
            else:
                outputs = resolve_crafting_outputs(
                    self.static_database_path,
                    recipe,
                    class_name=CLASS_NAMES[int(character.class_id)],
                    item_level=max(1, int(character.level)),
                    selected_template_ids=selected_template_ids,
                )
                output_amount = craft_count * sum(
                    output.amount for output in outputs
                )
                from dso_server.protocol.consumable_protocol import load_consumable_catalog
                consumables = load_consumable_catalog(self.static_database_path)
                consumable_amount = craft_count * sum(
                    output.amount for output in outputs
                    if consumables.definition(output.template_id) is not None
                )
                for template_id, ingredient_amount in ingredients:
                    builder.consume_template(
                        template_id,
                        ingredient_amount * craft_count,
                        preferred_item_ids=request.item_ids,
                        preserve_item_ids=True,
                    )
                result_item_ids = set()
                for output in outputs:
                    result_definition = load_purchase_item_definition(
                        self.static_database_path, output.template_id,
                    )
                    previous_changes = len(builder.changed_items)
                    builder.add_item(
                        result_definition, craft_count * int(output.amount),
                        item_level=max(
                            1,
                            int(
                                output.item_level
                                if output.item_level is not None
                                else character.level
                            ),
                        ),
                    )
                    added_ids = {
                        int(item.item_id)
                        for item in builder.changed_items[previous_changes:]
                    }
                    result_item_ids.update(added_ids)
                    if output.rarity is not None:
                        for item_id in added_ids:
                            added_item = builder.item(item_id)
                            added_item.field_08 = int(output.rarity)
                            if output.item_level is not None:
                                added_item.item_level = int(output.item_level)
                        special_equipment_result_ids.update(added_ids)
                        updated_by_id = {
                            int(item.item_id): copy.deepcopy(item)
                            for item in builder.inventory.items
                            if int(item.item_id) in added_ids
                        }
                        builder.changed_items = [
                            copy.deepcopy(updated_by_id.get(int(item.item_id), item))
                            for item in builder.changed_items
                        ]
            result_row = prime_world_loot_cache(
                self.static_database_path
            ).items_by_id.get(recipe.result_template_id)
            if (
                special_equipment_result_ids
                or str((result_row or {}).get("ItemCategory") or "")
                in {"MercenaryJewelry", "MercenaryDefenseBackitem"}
            ):
                crafted_item_ids = tuple(
                    special_equipment_result_ids
                    or {
                        int(item.item_id)
                        for item in builder.changed_items
                        if item.template_id == recipe.result_template_id
                    }
                )
                enchanted_item_ids = roll_new_equipment_enchantments(
                    self.static_database_path,
                    builder.inventory,
                    crafted_item_ids,
                    class_name=CLASS_NAMES[int(character.class_id)],
                    map_difficulty=int(s.gameplay_map_difficulty),
                )
                if enchanted_item_ids:
                    refresh_inventory_economy_values(
                        self.static_database_path,
                        builder.inventory,
                        item_ids=enchanted_item_ids,
                        force_melt_value=True,
                    )
                    enchanted_id_set = set(enchanted_item_ids)
                    enchanted_by_id = {
                        int(item.item_id): item
                        for item in builder.inventory.items
                        if int(item.item_id) in enchanted_id_set
                    }
                    builder.changed_items = [
                        copy.deepcopy(
                            enchanted_by_id.get(
                                int(item.item_id), item
                            )
                        )
                        for item in builder.changed_items
                    ]
            mutation = builder.finish()
            if mutation.inventory.equipment_slots != equipment_before:
                raise ValueError(
                    "crafting attempted to change unrelated equipment slots"
                )
            # Retail keeps this final InventoryInfo flag clear. The generic
            # mutation path sets it for predictive inventory actions, which
            # makes the workbench render the output as another input.
            mutation.delta.field_1e0 = False
            membership_discount = (
                crafting_membership_discount(
                    self.static_database_path,
                    int(s.gameplay_membership_type),
                )
                if session_membership_is_active(s)
                else 0.0
            )
            total_price = crafting_price_for_payment(
                recipe.price,
                request.payment_currency,
                craft_count,
                player_level=int(character.level),
                static_database_path=self.static_database_path,
                membership_discount=membership_discount,
                # Keep a mixed rolling deployment of the interaction handler
                # and recipe protocol backward-compatible. Older recipe
                # objects do not carry the scaling flags yet.
                scale_rc_to_player_level=getattr(
                    recipe, "scale_price_rc", False
                ),
                scale_vc_to_player_level=getattr(
                    recipe, "scale_price_vc", False
                ),
            )
            updated_currency, updated_ic = debit_currency(
                currency,
                total_price,
                ic_balance=ic_balance,
            )
            if reroll_glyph_compensation:
                updated_currency = replace(
                    updated_currency,
                    delta=(
                        int(updated_currency.glyph_of_power)
                        + reroll_glyph_compensation
                    ),
                    notify=True,
                )
            result_items = tuple(
                copy.deepcopy(item)
                for item in mutation.changed_items
                if int(item.item_id) in result_item_ids
            )
            if not result_items and not is_unique_reroll:
                raise ValueError("crafting mutation did not publish its result item")
            # R225's CraftingResult carries one ItemInfo, never a count-prefixed
            # item array. A lost unique reroll still requires a structurally
            # valid placeholder item in that field.
            result_item = (
                result_items[0]
                if result_items
                else ItemInfo(item_id=0, amount=0, template_id="")
            )
            revert_mutation = None
            if (
                len(request.item_ids) == 4
                and recipe.crafting_recipe_type in {
                    "InheritEnchantmentsIncreaseRarity",
                    "InheritEnchantmentsKeepRarity",
                }
            ):
                # The workbench's Revert behavior keeps input slots 1 and 2,
                # while slots 3 and 4 are consumed. Build that partial outcome
                # from the pre-craft snapshot; acceptance still uses the full
                # four-item mutation above.
                revert_builder = InventoryMutationBuilder(inventory, next_item_id)
                for item_id in request.item_ids[2:4]:
                    revert_builder.consume(
                        int(item_id), 1, preserve_item_id=True,
                    )
                revert_mutation = revert_builder.finish()
            # State 1 is preview-only; publish the Combine price now, but keep
            # mutation.delta out of inventory until Accept. Publishing the
            # result item here would make it look like another input.
            packet, packet_bits = encode_server_command_batch(
                (
                    ServerCommand(
                        CURRENCY_CHANGED_COMMAND,
                        updated_currency,
                        self._inventory_actor_id(s),
                    ),
                    ServerCommand(
                        CRAFTING_RESULT_COMMAND,
                        CraftingResult(
                            status=0,
                            item=result_item,
                            result_type=1,
                            item_relations=(),
                            # R225 stores this ID with the preview and uses it
                            # to resolve the accepted item after state 2.
                            field_70=int(result_item.item_id),
                        ),
                        0,
                    ),
                ),
                include_terminator=True,
            )
        except (OSError, ValueError) as exc:
            print(f"[{GAMEPLAY_SERVICE_NAME}] rejected crafting: {exc}")
            return
        with s.flow_lock:
            if (
                s.gameplay_inventory is not source_inventory
                or s.gameplay_character is not source_character
                or s.gameplay_currency_state != currency
                or s.gameplay_currency_ic != ic_balance
                or s.gameplay_next_item_id != next_item_id
                or s.gameplay_pending_crafting_result is not None
            ):
                print(f"[{GAMEPLAY_SERVICE_NAME}] rejected crafting: player state changed before result")
                return
            # Combine charges the fee immediately. Inventory and the crafted
            # result remain staged until CraftingResultAcceptanceCommand=true.
            s.gameplay_currency_state = updated_currency
            s.gameplay_currency_ic = int(updated_ic)
            s.gameplay_next_item_id = mutation.next_item_id
            s.gameplay_pending_crafting_result = PendingCraftingResult(
                source_inventory=source_inventory,
                inventory_before=clone_inventory_info(source_inventory),
                currency_before=currency,
                currency_ic_before=int(ic_balance),
                mutation=mutation,
                result_item=result_item,
                currency_after=updated_currency,
                currency_ic_after=int(updated_ic),
                recipe_resource_id=str(recipe.resource_id),
                result_template_id=str(recipe.result_template_id),
                craft_input_item_ids=tuple(
                    int(item_id) for item_id in request.item_ids
                ),
                craft_count=int(craft_count),
                output_amount=int(output_amount),
                consumable_amount=int(consumable_amount),
                membership_discount=membership_discount,
                charge_on_prepare=True,
                mode=int(request.mode),
                payment_currency=int(request.payment_currency),
                source_slot=int(request.source_slot),
                price=tuple(total_price.as_tuple()),
                revert_mutation=revert_mutation,
            )
        CharacterService._send_world_loot_state_batch(
            s, packet, packet_bits, label="workbench-crafting"
        )
        if (
            updated_currency != currency
            or int(updated_ic) != int(ic_balance)
        ):
            CharacterService._request_account_save(
                s, "workbench combine cost charged", flush=True
            )
        print(
            f"[{GAMEPLAY_SERVICE_NAME}] prepared {craft_count}x "
            f"{recipe.result_template_id!r} from {recipe.resource_id!r}; "
            f"result_item_id={result_item.item_id}, "
            f"result_enchantments={_crafting_enchantment_debug(result_item)}, "
            f"output={output_amount}, "
            f"mode={request.mode}, payment={request.payment_currency}, "
            f"membership_discount={membership_discount:.0%}, "
            "charged_at_combine=True, "
            f"source_slot={request.source_slot}, "
            f"price={total_price.as_tuple()}; awaiting result acceptance"
        )
