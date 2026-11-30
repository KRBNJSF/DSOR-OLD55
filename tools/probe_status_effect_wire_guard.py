"""Offline probe: how many [StatusEffectWireGuard] lines one map entry prints.

Builds the same shape a max-level character produces on hub entry (250
persistent effects, causer level 55, five modifier values) and encodes it the
three ways the server does, counting console lines per call.
"""

from __future__ import annotations

import contextlib
import io
import runpy
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT.parent) not in sys.path:
    sys.path.insert(0, str(ROOT.parent))
runpy.run_path(str(ROOT / "run.py"))["load_package"]()

from dso_server.protocol.gameplay_protocol import (  # noqa: E402
    StatusEffect,
    StatusEffectCommandBatch,
    StatusEffectEntry,
    StatusEffectServerCommand,
    encode_status_effect,
    encode_status_effect_command_batch,
)

EFFECTS = 250


def _entry(index: int) -> StatusEffectEntry:
    return StatusEffectEntry(
        effect_id=900 + index,
        field_04=index + 1,
        field_0c=1000 + index,
        field_14=0,
        field_08=500,
        field_18=1,
        field_10=500,
        field_1c=55,
        field_20=132040,
        field_25=False,
        field_26=True,
        field_39=False,
        has_details=True,
        values=(1.0, 2.0, 3.0, 4.0, 5.0),
    )


def _count(call) -> tuple[int, list[str]]:
    buffer = io.StringIO()
    with contextlib.redirect_stdout(buffer):
        call()
    lines = [line for line in buffer.getvalue().splitlines() if line.strip()]
    return len(lines), lines


def main() -> int:
    entries = tuple(_entry(index) for index in range(EFFECTS))
    snapshot = StatusEffect(False, entries)

    single_lines, single_text = _count(
        lambda: encode_status_effect(snapshot, actor_id=132040)
    )
    print(f"encode_status_effect            lines={single_lines}")
    for line in single_text:
        print(f"  {line}")

    batch = StatusEffectCommandBatch(
        tuple(
            StatusEffectServerCommand(StatusEffect(False, entries[index::4]), 132040)
            for index in range(4)
        )
    )
    batch_lines, batch_text = _count(
        lambda: encode_status_effect_command_batch(batch)
    )
    print(f"encode_status_effect_command_batch lines={batch_lines} (4 actors)")
    for line in batch_text:
        print(f"  {line}")

    # Nothing to report when every entry already fits the wire.
    clean = StatusEffect(
        False,
        (
            StatusEffectEntry(
                effect_id=42,
                field_04=1,
                field_0c=100,
                field_14=0,
                field_08=10,
                field_18=1,
                field_10=90,
                field_1c=54,
                field_20=132040,
                field_25=False,
                field_26=False,
                field_39=False,
                has_details=True,
                values=(1.0,),
            ),
        ),
    )
    clean_lines, _ = _count(lambda: encode_status_effect(clean, actor_id=132040))
    print(f"clean snapshot                  lines={clean_lines}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
