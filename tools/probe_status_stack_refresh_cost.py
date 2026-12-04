"""Measure the wire cost of refreshing a stacked buff that is at its cap.

``_send_player_skill_status_effects`` keeps one client instance per counted
stack and, when a ``reset_run_time`` effect is already at ``MaxStackSize``,
re-sends *every* live stack as one command. Sticker-book pet bonuses have
``MaxStackSize = 200``, so that command carries 200 entries -- the
6899-byte, 6-datagram ``item-set-kill`` message in the stress-test log.

    python tools/probe_status_stack_refresh_cost.py

Prints the encoded size of one cap refresh for growing stack counts, so the
cost per kill can be read off directly instead of inferred from a datagram
count.
"""

from __future__ import annotations

import runpy

runpy.run_path("run.py")["load_package"]()

import sys  # noqa: E402
from dataclasses import replace  # noqa: E402

from dso_server.protocol.gameplay_commands import LOCAL_PLAYER_ACTOR_ID  # noqa: E402
from dso_server.protocol.gameplay_protocol import (  # noqa: E402
    StatusEffect, StatusEffectCommandBatch, StatusEffectEntry,
    StatusEffectServerCommand, encode_status_effect_command_batch,
)

_EFFECT_ID = 4244  # sb_pets_increased_hitpoints_01, MaxStackSize = 200


def _entry(instance_id: int, stack: int) -> StatusEffectEntry:
    return StatusEffectEntry(
        effect_id=_EFFECT_ID,
        field_04=instance_id,
        field_0c=100_000 + stack,
        field_14=25,
        field_08=1_000,
        field_18=stack,
        field_10=10_000,
        field_1c=54,
        field_20=LOCAL_PLAYER_ACTOR_ID,
        field_25=False,
        field_26=False,
        field_39=False,
        has_details=True,
        values=(0.0, 0.0),
    )


def _size(entries) -> int:
    body, bit_length = encode_status_effect_command_batch(
        StatusEffectCommandBatch((
            StatusEffectServerCommand(
                StatusEffect(False, tuple(entries)), LOCAL_PLAYER_ACTOR_ID,
            ),
        ))
    )
    return (bit_length + 7) // 8 if bit_length is not None else len(body)


def main():
    counts = [int(value) for value in sys.argv[1:]] or [1, 5, 10, 50, 100, 200, 290]
    print(f"{'stacks':>7s} {'bytes':>7s} {'datagrams':>10s}")
    for count in counts:
        entries = [_entry(900_000 + index, index) for index in range(count)]
        size = _size(entries)
        # One RakNet reliable-ordered datagram carries at most 1232 bytes.
        print(f"{count:7d} {size:7d} {(size + 1231) // 1232:10d}")


if __name__ == "__main__":
    main()
