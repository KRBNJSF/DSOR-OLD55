import threading
from types import SimpleNamespace

from dso_server.protocol.combat_protocol import decode_combat_batch
from dso_server.services.combat_resolution import CombatResolutionService
from dso_server.services.player_resources import PlayerResourceService


def test_heal_transition_uses_distinct_attacker_so_r225_shows_healing_text():
    sent = []
    session = SimpleNamespace(
        gameplay_character=SimpleNamespace(character_id=200000008),
        gameplay_remote_actor_id=132040,
        gameplay_socket_event_state={},
        flow_lock=threading.Lock(),
        send_reliable_ordered=lambda packet, *, track, label: sent.append(
            (packet, track, label)
        ),
    )

    CombatResolutionService._send_player_heal_transition(
        session,
        current_health=150000,
        maximum_health=200000,
        recovered=12345,
        server_tick=777,
        label="player-life-leech",
        show_combat_text=True,
    )
    CombatResolutionService._send_player_heal_transition(
        session,
        current_health=200000,
        maximum_health=200000,
        recovered=50000,
        server_tick=778,
        label="town-rest-health",
        show_combat_text=False,
    )

    assert len(sent) == 2
    visible_batch = decode_combat_batch(*sent[0][0])
    visible_cmd = visible_batch.commands[0]
    assert visible_cmd.actor_id == 132040
    assert visible_cmd.value.attacker_actor_id != visible_cmd.actor_id
    assert visible_cmd.value.attacker_actor_id == 0
    assert visible_cmd.value.source_actor_id == 0
    assert visible_cmd.value.damage == 12345
    assert visible_cmd.value.combat_text_type == "HealingSelf"
    assert visible_cmd.value.field_81 is False

    silent_batch = decode_combat_batch(*sent[1][0])
    silent_cmd = silent_batch.commands[0]
    assert silent_cmd.actor_id == 132040
    assert silent_cmd.value.attacker_actor_id == 132040
    assert silent_cmd.value.source_actor_id == 132040
    assert silent_cmd.value.field_81 is True
    assert silent_cmd.value.combat_text_type == ""


def test_status_resource_popup_uses_distinct_attacker_for_healing_self():
    sent = []
    combat = SimpleNamespace(
        lock=threading.RLock(),
        player_resource={132040: [20.0, 100.0]},
        player_health={132040: [150000, 200000]},
        last_player_resource_change_at={},
        last_player_resource_regeneration_at={},
        player_status_resource_delta=lambda defs, maximum_resource: 25.0,
    )
    session = SimpleNamespace(
        gameplay_combat_state=combat,
        gameplay_character=SimpleNamespace(character_id=200000008, class_name="ranger"),
        gameplay_inventory=SimpleNamespace(
            health_points=200000,
            secondary_resource=20.0,
        ),
        gameplay_remote_actor_id=132040,
        gameplay_chase_server_tick=779,
        flow_lock=threading.Lock(),
        send_reliable_ordered=lambda packet, *, track, label: sent.append(
            (packet, track, label)
        ),
    )
    definition = SimpleNamespace(
        modifier_kinds=("currskillresource",),
        resource_id="test_resource_restore",
    )

    PlayerResourceService._apply_player_status_resource(session, (definition,))

    popups = [item for item in sent if item[2] == "player-status-resource-popup"]
    assert len(popups) == 1
    popup_batch = decode_combat_batch(*popups[0][0])
    popup_cmd = popup_batch.commands[0]
    assert popup_cmd.actor_id == 132040
    assert popup_cmd.value.attacker_actor_id != popup_cmd.actor_id
    assert popup_cmd.value.attacker_actor_id == 0
    assert popup_cmd.value.source_actor_id == 0
    assert popup_cmd.value.damage == 25
    assert popup_cmd.value.combat_text_type == "ResourceRanger"
    assert popup_cmd.value.field_81 is False


def test_deadly_blow_kill_notifies_concentration_even_at_full_pool():
    for start_resource, expected_damage in ((40.0, 60), (100.0, 100)):
        sent = []
        combat = SimpleNamespace(
            lock=threading.RLock(),
            player_resource={132040: [start_resource, 100.0]},
            player_health={132040: [150000, 200000]},
            last_player_resource_change_at={},
            last_player_resource_regeneration_at={},
            player_status_resource_delta=lambda defs, maximum_resource: float(
                maximum_resource
            ),
        )
        session = SimpleNamespace(
            gameplay_combat_state=combat,
            gameplay_character=SimpleNamespace(
                character_id=200000008, class_id=2
            ),
            gameplay_inventory=SimpleNamespace(
                health_points=200000,
                secondary_resource=start_resource,
            ),
            gameplay_remote_actor_id=132040,
            gameplay_chase_server_tick=780,
            flow_lock=threading.Lock(),
            send_reliable_ordered=lambda packet, *, track, label: sent.append(
                (packet, track, label)
            ),
        )
        definition = SimpleNamespace(
            modifier_kinds=("currskillresource",),
            resource_id="ranger_mightystab_kill",
        )

        PlayerResourceService._apply_player_status_resource(
            session, (definition,)
        )

        popups = [
            item
            for item in sent
            if item[2] == "deadly-blow-concentration-popup"
        ]
        assert len(popups) == 1
        popup_cmd = decode_combat_batch(*popups[0][0]).commands[0]
        assert popup_cmd.actor_id == 132040
        assert popup_cmd.value.attacker_actor_id == 0
        assert popup_cmd.value.source_actor_id == 0
        assert popup_cmd.value.damage == expected_damage
        assert popup_cmd.value.combat_text_type == "ResourceRanger"
        assert popup_cmd.value.field_81 is False
