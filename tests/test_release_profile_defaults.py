"""Check isolated imports: opcode constants are bound at process startup."""
import json
import os
from pathlib import Path
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[1]


def profile(table=None, marker=None, schedule=None):
    env = dict(os.environ)
    for key in ('DSO_COMMAND_IDS', 'DSO_SKILL_HIT_MARKER_BITS', 'DSO_EVENT_SCHEDULE'):
        env.pop(key, None)
    for key, value in (
        ('DSO_COMMAND_IDS', table), ('DSO_SKILL_HIT_MARKER_BITS', marker),
        ('DSO_EVENT_SCHEDULE', schedule),
    ):
        if value is not None:
            env[key] = value
    code = '''
import json, runpy
runpy.run_path('run.py')['load_package']()
from dso_server.protocol.command_ids import active_table_path, command_id
from dso_server.protocol.combat_protocol import SKILL_HIT_MARKER_BITS
from dso_server.runtime.context import EVENT_SCHEDULE_PATH
print(json.dumps([active_table_path().name, command_id('MoveCommand', 95),
                  SKILL_HIT_MARKER_BITS, str(EVENT_SCHEDULE_PATH)]))
'''
    result = subprocess.run([sys.executable, '-c', code], cwd=ROOT, env=env,
                            check=True, capture_output=True, text=True)
    return json.loads(result.stdout.splitlines()[-1])


def test_default_profile_uses_consistent_r225_protocol_and_events():
    table, move, marker, schedule = profile()
    assert (table, move, marker) == ('command_ids_rel225_13.json', 94, False)
    assert Path(schedule).name == 'events_rel225_13.json'


def test_explicit_modern_profile_retains_modern_defaults():
    table, move, marker, schedule = profile('docs/command_ids_rel261_1024.json')
    assert (table, move, marker) == ('command_ids_rel261_1024.json', 95, True)
    assert Path(schedule).name == 'events.json'


def test_explicit_marker_and_schedule_override_profile():
    _, _, marker, schedule = profile(marker='1', schedule='custom/events.json')
    assert marker is True
    assert Path(schedule).as_posix() == 'custom/events.json'
