"""Actor-zero NPCRequest resolution against the full scene catalog.

The client sends ``NPCRequest`` with actor id 0 for a scene NPC it has no
network actor for. The active catalog only holds registered NPCs, so an
event-gated row has to come from the scene catalog or the request fails (or,
when a registered NPC happens to stand closer, answers with the wrong role).
"""
import math

import pytest

from dso_server.gameplay.local_map_state import load_local_npc_definitions
from dso_server.paths import DEFAULT_STATIC_DB_PATH
from dso_server.tests import test_map_events as fixtures

from .test_event_waves_and_vendors import enter


@pytest.fixture
def world():
    case = fixtures.MapEventServiceTests(methodName="runTest")
    case.setUp()
    try:
        yield case
    finally:
        case.doCleanups()


def _scene_row(map_id, template_id):
    rows = [
        definition
        for definition in load_local_npc_definitions(
            DEFAULT_STATIC_DB_PATH, map_id, include_inactive_event_sets=True,
        )
        if definition.template_id == template_id
    ]
    assert len(rows) == 1, f"{template_id} appears {len(rows)} times"
    return rows[0]


def _stand_on(session, definition):
    session.gameplay_spawn_position = definition.position
    session.gameplay_last_move = None


def test_actor_zero_resolves_an_event_gated_scene_npc(world):
    case = world
    session, _runtime = enter(case, "pw000_hub")
    herald = _scene_row("pw000_hub", "e_bos_02_event_herold_01")

    # The herald's event set is not running, so the active catalog drops it and
    # the client has no actor id to name it with -- exactly the actor-zero case.
    active = case.server._active_npc_definitions(session)
    assert herald.template_id not in {row.template_id for row in active}
    # A registered NPC stands inside the interaction gate of the herald, which
    # is what made the old active-only lookup answer with the wrong role.
    nearest_active = min(
        active,
        key=lambda row: math.hypot(
            row.position[0] - herald.position[0],
            row.position[2] - herald.position[2],
        ),
    )
    assert math.hypot(
        nearest_active.position[0] - herald.position[0],
        nearest_active.position[2] - herald.position[2],
    ) <= 8.0

    _stand_on(session, herald)
    resolved = case.server._resolve_npc_interaction(session, 0)

    assert resolved is not None
    assert resolved.template_id == "e_bos_02_event_herold_01"


def test_actor_zero_keeps_the_registered_answer_when_it_is_nearest(world):
    case = world
    session, _runtime = enter(case, "pw000_hub")
    smith = _scene_row("pw000_hub", "pw000_smith")

    active = case.server._active_npc_definitions(session)
    assert smith.template_id in {row.template_id for row in active}

    _stand_on(session, smith)
    resolved = case.server._resolve_npc_interaction(session, 0)

    assert resolved is not None
    assert resolved.template_id == "pw000_smith"
