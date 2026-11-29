# World Loot Currency Notifications

This note documents how ground Materi Fragments are picked up, credited to the
wallet, and announced to the client. Use it when a future change makes the
wallet update late, shows a coin message, or displays no pickup notification.

## Confirmed behavior

On the Release 225.13 client, a ground `materi_fragment_01` drop is picked up
automatically (`AutoPickUp=All`), credited directly to the Materi Fragment
wallet, and announced with the generic item-received toast showing the item and
amount. It is not first placed in inventory and does not require a separate
right-click/use action.

Last confirmed in-game: 2026-11-28.

The observed static item row has:

- `ItemCategory=ItemCurrency`
- `AutoPickUp=All`
- `LocaleIdDesc=rightClickForCurrencyBag`
- `IconBrush=icons/quest_gen_materi_fragments`

The wallet resource ID is `materi_fragment_01`, mapped to the server name
`materi_fragment` in `protocol/currency_protocol.py`.

## Pickup and notification flow

1. `services/world.py::_pickup_nearby_auto_loot` detects an in-range
   `AutoPickUp=All` item.
2. `CharacterService._pickup_world_item_serialized` recognizes the mapped
   `ItemCurrency`, calls `credit_currency_item`, updates the session wallet,
   and queues account persistence for the pickup.
3. `protocol/world_loot_protocol.py::encode_world_pickup_response` sends one
   reliable ordered batch. For Materi, the intended sequence is:

   ```text
   0x85 batch
     MessageCommand 0x0089 / LootReceived 0x19
       text type 7 (generic received-item toast)
       amount, world item ID, template ID, actor ID
     DiscardItem 0x002E
     GameCurrencyChanged 0x0136
       resource ID "materi_fragment_01", updated wallet balance, actor ID
   ```

   Materi intentionally omits `PickupInfo`: its item-received message is the
   notification, and the authoritative destination is the wallet update.

## Important wire details

- Loot-received text type `0` is the coin/gold presentation. Do not use it for
  Materi; it makes the pickup look like coins.
- Type `5` did not produce a visible Materi notification in the tested client.
  Use type `7`, the generic received-item text that includes the item's
  template and amount.
- Since Materi omits `PickupInfo`, `GameCurrencyChanged` must immediately follow
  the `DiscardItem` separator. Do not insert an extra `0xFF` before
  `GameCurrencyChanged`. When `PickupInfo` is present, its separator is needed
  before the following state command.
- Keep the message, discard, and wallet update in the same ordered response so
  the message can refer to the still-registered world item and the client sees
  the resulting balance without waiting for another map update.

## Comparing with quest-item notifications

Quest drops such as `quest_pw001_unlock_pw002_unholy_water` are added to
inventory. Their automatic pickup can send a `LootReceived` message and
`PickupInfo`, followed by inventory state. Materi shares the visible
item-received message behavior, but its destination differs: it is credited to
the wallet and receives `GameCurrencyChanged`, not `InventoryInfo`.

When comparing logs, an `auto-picked world item (... materi_fragment_01 xN)`
line and a nearby `queued account state (... world loot pickup)` line confirm
that the server processed the pickup and queued persistence. They do not prove
that the client rendered the toast or accepted the wallet packet. Achievement
progress is also separate from the pickup toast.

## Troubleshooting checklist

1. **Confirm the running process has the change.** Restart the server after
   changing protocol code. Check the startup log for the expected protocol
   command table (`command_ids_rel225_13.json` in the confirmed session).
2. **Confirm pickup classification.** Check `_Template_Item` for
   `materi_fragment_01`; it should remain `ItemCurrency` with `AutoPickUp=All`.
   Check `GAME_CURRENCY_BY_WIRE_ID` for its wallet mapping.
3. **Confirm server-side credit.** Look for the Materi auto-pickup log and the
   account-state queue entry. If the world item is removed but the account
   state is not queued, inspect the save condition in
   `_pickup_world_item_serialized`.
4. **Confirm the toast payload.** Decode the pickup batch and check that its
   first message is `LootReceived 0x19`, with text type `7`, the picked amount,
   the same world item ID, and template `materi_fragment_01`.
5. **Confirm command framing and order.** After the `DiscardItem` separator,
   expect `GameCurrencyChanged 0x0136` directly for Materi, then the batch
   terminator. An extra separator or an inventory command can make the client
   treat the response differently.
6. **Compare with a working quest pickup.** Quest items normally have an
   inventory destination and may include `PickupInfo`; do not copy that
   destination into the Materi wallet path. Compare the toast type and message
   ordering separately from the destination state.

Relevant implementation: `services/world.py`,
`protocol/world_loot_protocol.py`, and `protocol/currency_protocol.py`.
