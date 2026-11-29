"""R225 is the fixed wire profile; the event schedule remains configurable."""
import json
import os
from pathlib import Path
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[1]


def profile(extra_env=None):
    env = dict(os.environ)
    for key in (
        'DSO_COMMAND_IDS', 'DSO_SKILL_HIT_MARKER_BITS', 'DSO_EVENT_SCHEDULE',
    ):
        env.pop(key, None)
    env.update(extra_env or {})
    code = '''
import json, runpy
runpy.run_path('run.py')['load_package']()
from dso_server.protocol.command_ids import active_table_path, command_id
from dso_server.protocol.combat_protocol import SKILL_HIT_MARKER_BITS
from dso_server.runtime.context import EVENT_SCHEDULE_PATH
print(json.dumps([active_table_path().name, command_id('MoveCommand', 95),
                  SKILL_HIT_MARKER_BITS, str(EVENT_SCHEDULE_PATH)]))
'''
    result = subprocess.run(
        [sys.executable, '-c', code], cwd=ROOT, env=env,
        check=True, capture_output=True, text=True,
    )
    return json.loads(result.stdout.splitlines()[-1])


def test_server_is_pinned_to_r225_profile():
    table, move, marker, schedule = profile()
    assert (table, move, marker) == ('command_ids_rel225_13.json', 94, False)
    assert Path(schedule).name == 'events_rel225_13.json'


def test_release_overrides_cannot_select_another_wire_layout():
    table, move, marker, _ = profile({
        'DSO_COMMAND_IDS': 'unsupported-command-table.json',
        'DSO_SKILL_HIT_MARKER_BITS': '1',
    })
    assert (table, move, marker) == ('command_ids_rel225_13.json', 94, False)


def test_custom_r225_event_schedule_remains_available():
    _, _, _, schedule = profile({'DSO_EVENT_SCHEDULE': 'custom/events.json'})
    assert Path(schedule).as_posix() == 'custom/events.json'
