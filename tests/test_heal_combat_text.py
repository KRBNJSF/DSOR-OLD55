import threading
from types import SimpleNamespace

import pytest

from dso_server.protocol.combat_protocol import decode_combat_batch
from dso_server.services.combat_resolution import (
    CombatResolutionService,
    _note_published_vitals,
)
from dso_server.services.player_resources import PlayerResourceService


def test_heal_transition_uses_distinct_attacker_so_r225_shows_healing_text(
    monkeypatch,
):
    # The envelope used for a silent republish is operator-selectable
    # (DSO_VITALS_SILENT_MODE); assert the default here instead of inheriting
    # whatever the local .env happens to be testing.
    monkeypatch.delenv("DSO_VITALS_SILENT_MODE", raising=False)
    monkeypatch.delenv("DSO_PLAYER_FEEDBACK_DAMAGE", raising=False)
    sent = []
    session = SimpleNamespace(
        gameplay_character=SimpleNamespace(character_id=200000008),
        gameplay_remote_actor_id=132040,
        gameplay_combat_state=None,
        gameplay_inventory=None,
        gameplay_death_pending=False,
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
    # R225 routes a Hit whose attacker is the local player into its "took a
    # hit" branch even at zero damage. Pool-only republications therefore come
    # from actor 0, exactly like the visible heal above.
    assert silent_cmd.value.attacker_actor_id == 0
    assert silent_cmd.value.source_actor_id == 0
    assert silent_cmd.value.field_81 is False
    assert silent_cmd.value.combat_text_type == ""
    # A silent transition only republishes current/max. Reporting the recovered
    # amount as damage made R225 play the local player's "took a hit" reaction,
    # so the character flashed red on every map entry.
    assert silent_cmd.value.damage == 0


def test_vitals_snapshot_reports_no_damage_so_the_pool_swap_does_not_flash(
    monkeypatch,
):
    monkeypatch.delenv("DSO_VITALS_SILENT_MODE", raising=False)
    sent = []
    session = SimpleNamespace(
        gameplay_character=SimpleNamespace(character_id=200000008),
        gameplay_remote_actor_id=132040,
        gameplay_combat_state=None,
        gameplay_inventory=None,
        gameplay_death_pending=False,
        gameplay_socket_event_state={},
        gameplay_chase_server_tick=900,
        gameplay_last_heal_server_tick=880,
        flow_lock=threading.Lock(),
        send_reliable_ordered=lambda packet, *, track, label: sent.append(
            (packet, track, label)
        ),
    )

    CombatResolutionService._send_player_vitals_snapshot(
        session,
        current_health=140000,
        maximum_health=155401,
        label="player-vitals-max-reconciled",
    )

    assert len(sent) == 1
    command = decode_combat_batch(*sent[0][0]).commands[0]
    assert command.actor_id == 132040
    # The pair must still travel: Hit is the only command carrying a maximum.
    assert command.value.current_health == 140000
    assert command.value.maximum_health == 155401
    assert command.value.damage == 0
    assert command.value.attacker_actor_id == 0
    assert command.value.source_actor_id == 0
    assert command.value.field_81 is False
    assert command.value.combat_text_type == ""


def test_status_resource_popup_uses_distinct_attacker_for_healing_self(
    monkeypatch,
):
    monkeypatch.delenv("DSO_PLAYER_FEEDBACK_DAMAGE", raising=False)
    sent = []
    combat = SimpleNamespace(
        lock=threading.RLock(),
        player_resource={132040: [20.0, 100.0]},
        player_health={132040: [150000, 200000]},
        player_actor_id=132040,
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
        gameplay_death_pending=False,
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


def test_frozen_sphere_mana_restore_changes_resource_without_a_player_hit():
    """The explosion's mana talent must not flash the character.

    R225 enters the local player's hit-reaction branch for every Hit addressed
    to that player, even when damage=0 and the attacker is 0. The talent still
    has to restore mana, so only its ResourceMage popup is dropped; the
    authoritative ActorStatsUpdate and vitals bookkeeping stay in place.
    """

    sent = []
    combat = SimpleNamespace(
        lock=threading.RLock(),
        player_resource={132040: [20.0, 100.0]},
        player_health={132040: [150000, 200000]},
        player_actor_id=132040,
        last_player_resource_change_at={},
        last_player_resource_regeneration_at={},
        player_status_resource_delta=lambda defs, maximum_resource: 25.0,
    )
    session = SimpleNamespace(
        gameplay_combat_state=combat,
        gameplay_character=SimpleNamespace(character_id=200000008, class_name="mage"),
        gameplay_inventory=SimpleNamespace(
            health_points=200000,
            secondary_resource=20.0,
        ),
        gameplay_remote_actor_id=132040,
        gameplay_death_pending=False,
        gameplay_chase_server_tick=779,
        flow_lock=threading.Lock(),
        send_reliable_ordered=lambda packet, *, track, label: sent.append(
            (packet, track, label)
        ),
    )
    definition = SimpleNamespace(
        modifier_kinds=("currskillresource",),
        resource_id="mage_frozen_orb_final_explosion_mana_talent_aura_effect",
        effect_id=3552,
    )

    PlayerResourceService._apply_player_status_resource(session, (definition,))

    assert combat.player_resource[132040][0] == 45.0
    assert [item[2] for item in sent] == ["player-status-resource"]
    assert session.gameplay_last_published_vitals[0] == (150000, 200000)


def test_deadly_blow_kill_notifies_concentration_even_at_full_pool(
    monkeypatch,
):
    monkeypatch.delenv("DSO_PLAYER_FEEDBACK_DAMAGE", raising=False)
    for start_resource, expected_damage in ((40.0, 60), (100.0, 100)):
        sent = []
        combat = SimpleNamespace(
            lock=threading.RLock(),
            player_resource={132040: [start_resource, 100.0]},
            player_health={132040: [150000, 200000]},
            player_actor_id=132040,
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
            gameplay_death_pending=False,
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


@pytest.mark.parametrize(
    "mode,expected_packets,expected_damage,expected_text,"
    "expected_attacker,expected_field81",
    [
        ("hit0", 1, 0, "", 0, False),
        ("notags", 1, 0, "", 0, False),
        ("self", 1, 0, "", 132040, True),
        ("heal", 1, 1, "HealingSelf", 132040, True),
        ("stats", 0, None, None, None, None),
    ],
)
def test_silent_vitals_snapshot_envelope_is_selectable(
    monkeypatch, mode, expected_packets, expected_damage, expected_text,
    expected_attacker, expected_field81,
):
    """Every candidate envelope stays wired while the red flash is chased.

    ``self`` and ``heal`` are the A/B rollbacks that R225 renders as a hit;
    the default envelopes keep the attacker off the local actor. ``stats``
    sends nothing at all: ActorStatsUpdate already carried the current value
    and the client derives the maximum from its own sheet.
    """

    monkeypatch.setenv("DSO_VITALS_SILENT_MODE", mode)
    sent = []
    session = SimpleNamespace(
        gameplay_character=SimpleNamespace(character_id=200000008),
        gameplay_remote_actor_id=132040,
        gameplay_combat_state=None,
        gameplay_inventory=None,
        gameplay_death_pending=False,
        gameplay_socket_event_state={},
        gameplay_chase_server_tick=900,
        gameplay_last_heal_server_tick=880,
        flow_lock=threading.Lock(),
        send_reliable_ordered=lambda packet, *, track, label: sent.append(
            (packet, track, label)
        ),
    )

    CombatResolutionService._send_player_vitals_snapshot(
        session,
        current_health=140000,
        maximum_health=155401,
        label=f"player-vitals-{mode}",
    )

    assert len(sent) == expected_packets
    if not expected_packets:
        return
    command = decode_combat_batch(*sent[0][0]).commands[0]
    assert command.value.current_health == 140000
    assert command.value.maximum_health == 155401
    assert command.value.damage == expected_damage
    assert command.value.combat_text_type == expected_text
    assert command.value.attacker_actor_id == expected_attacker
    assert command.value.source_actor_id == expected_attacker
    assert command.value.field_81 is expected_field81


def _silent_session(sent):
    return SimpleNamespace(
        gameplay_character=SimpleNamespace(character_id=200000008),
        gameplay_remote_actor_id=132040,
        gameplay_combat_state=None,
        gameplay_inventory=None,
        gameplay_death_pending=False,
        gameplay_socket_event_state={},
        gameplay_chase_server_tick=900,
        gameplay_last_heal_server_tick=880,
        flow_lock=threading.Lock(),
        send_reliable_ordered=lambda packet, *, track, label: sent.append(
            (packet, track, label)
        ),
    )


def test_town_rest_still_publishes_the_pair_when_it_restored_nothing(
    monkeypatch,
):
    """The HUD reads current/max from the Hit, so the packet must stay.

    What must not stay is the invented amount: the town-rest callers used to
    pass ``max(1, ...)`` so the transition survived its own ``recovered <= 0``
    guard, and that single point of damage is what the client played as a hit.
    """

    monkeypatch.delenv("DSO_VITALS_SILENT_MODE", raising=False)
    sent = []
    session = _silent_session(sent)

    CombatResolutionService._send_player_heal_transition(
        session,
        current_health=155401,
        maximum_health=155401,
        recovered=0,
        server_tick=777,
        label="late-town-rest-health",
        show_combat_text=False,
        publish_when_unchanged=True,
    )

    assert len(sent) == 1
    command = decode_combat_batch(*sent[0][0]).commands[0]
    assert command.value.current_health == 155401
    assert command.value.maximum_health == 155401
    assert command.value.damage == 0
    assert command.value.combat_text_type == ""


def test_heal_transition_with_nothing_recovered_stays_silent_by_default(
    monkeypatch,
):
    monkeypatch.delenv("DSO_VITALS_SILENT_MODE", raising=False)
    sent = []
    session = _silent_session(sent)

    CombatResolutionService._send_player_heal_transition(
        session,
        current_health=155401,
        maximum_health=155401,
        recovered=0,
        server_tick=777,
        label="no-op-heal",
        show_combat_text=True,
    )

    assert sent == []


def test_heal_envelope_does_not_invent_damage_for_a_zero_restore(monkeypatch):
    monkeypatch.setenv("DSO_VITALS_SILENT_MODE", "heal")
    sent = []
    session = _silent_session(sent)

    CombatResolutionService._send_player_heal_transition(
        session,
        current_health=155401,
        maximum_health=155401,
        recovered=0,
        server_tick=777,
        label="late-town-rest-health",
        show_combat_text=False,
        publish_when_unchanged=True,
    )

    command = decode_combat_batch(*sent[0][0]).commands[0]
    assert command.value.damage == 0


def test_published_vitals_delta_tells_a_repeat_from_a_change():
    session = SimpleNamespace(flow_lock=threading.Lock())

    assert _note_published_vitals(
        session, current_health=155401, maximum_health=155401
    ) == "first 155401/155401"
    assert _note_published_vitals(
        session, current_health=155401, maximum_health=155401
    ).startswith("same 155401/155401")
    assert _note_published_vitals(
        session, current_health=140000, maximum_health=155401
    ) == "155401/155401->140000/155401 (-15401hp)"


def test_repeating_an_identical_pair_does_not_send_a_second_hit(monkeypatch):
    """A town entry at full health used to re-announce the pair and flash."""

    monkeypatch.delenv("DSO_VITALS_SILENT_MODE", raising=False)
    monkeypatch.delenv("DSO_VITALS_SKIP_UNCHANGED", raising=False)
    sent = []
    session = _silent_session(sent)

    for _ in range(2):
        CombatResolutionService._send_player_vitals_snapshot(
            session,
            current_health=155401,
            maximum_health=155401,
            label="late-player-vitals",
        )

    assert len(sent) == 1


def test_skip_unchanged_can_be_disabled(monkeypatch):
    monkeypatch.delenv("DSO_VITALS_SILENT_MODE", raising=False)
    monkeypatch.setenv("DSO_VITALS_SKIP_UNCHANGED", "0")
    sent = []
    session = _silent_session(sent)

    for _ in range(2):
        CombatResolutionService._send_player_vitals_snapshot(
            session,
            current_health=155401,
            maximum_health=155401,
            label="late-player-vitals",
        )

    assert len(sent) == 2


def test_map_entry_announces_the_pool_only_once(monkeypatch):
    """Init rest and the late rest used to send the same pair back to back."""

    monkeypatch.delenv("DSO_VITALS_SILENT_MODE", raising=False)
    monkeypatch.delenv("DSO_VITALS_SKIP_UNCHANGED", raising=False)
    sent = []
    session = _silent_session(sent)

    for label in ("town-rest-health", "late-town-rest-health"):
        CombatResolutionService._send_player_heal_transition(
            session,
            current_health=155401,
            maximum_health=155401,
            recovered=0,
            server_tick=777,
            label=label,
            show_combat_text=False,
            publish_when_unchanged=True,
        )

    assert [item[2] for item in sent] == ["town-rest-health"]


def test_dungeon_entry_and_aura_max_swaps_never_address_the_hit_to_the_player(
    monkeypatch,
):
    """The reported flinch came from self-addressed pool republications.

    First dungeon entry sends ``late-map-vitals-sync``; an IncreasedHp
    SphereEffect then moves the maximum by 5864 in each direction, producing
    a ``player-vitals-max-reconciled`` Hit. R225 sends a local player into its
    hit-reaction branch when the Hit attacker is that same actor, even with
    damage=0, so every one of these packets must stay off the local actor.
    """

    monkeypatch.delenv("DSO_VITALS_SILENT_MODE", raising=False)
    sent = []
    session = _silent_session(sent)

    CombatResolutionService._send_player_vitals_snapshot(
        session,
        current_health=137809,
        maximum_health=137809,
        label="late-map-vitals-sync",
    )
    for current, maximum in (
        (143673, 143673),  # IncreasedHp aura begins
        (137809, 137809),  # aura expires
    ):
        CombatResolutionService._send_player_vitals_snapshot(
            session,
            current_health=current,
            maximum_health=maximum,
            label="player-vitals-max-reconciled",
        )

    assert [item[2] for item in sent] == [
        "late-map-vitals-sync",
        "player-vitals-max-reconciled",
        "player-vitals-max-reconciled",
    ]
    for packet, _track, _label in sent:
        command = decode_combat_batch(*packet).commands[0]
        assert command.value.damage == 0
        assert command.value.attacker_actor_id == 0
        assert command.value.source_actor_id == 0
        assert command.value.field_81 is False
        assert command.value.combat_text_type == ""


def test_feedback_hit_damage_number_is_an_ab_toggle(monkeypatch):
    """Heal/mana popups carry their number in the Hit's damage field.

    R225 may read that positive damage as a hit against the local player, so
    the A/B switch can remove the number without changing the rest of the
    envelope.
    """

    from dso_server.services.combat_resolution import _player_feedback_damage

    monkeypatch.delenv("DSO_PLAYER_FEEDBACK_DAMAGE", raising=False)
    assert _player_feedback_damage(1234) == 1234
    monkeypatch.setenv("DSO_PLAYER_FEEDBACK_DAMAGE", "0")
    assert _player_feedback_damage(1234) == 0


def test_visible_heal_can_drop_its_damage_number_for_ab(monkeypatch):
    monkeypatch.delenv("DSO_VITALS_SILENT_MODE", raising=False)
    monkeypatch.setenv("DSO_PLAYER_FEEDBACK_DAMAGE", "0")
    sent = []
    session = _silent_session(sent)

    CombatResolutionService._send_player_heal_transition(
        session,
        current_health=200000,
        maximum_health=200000,
        recovered=12345,
        server_tick=777,
        label="player-life-leech",
        show_combat_text=True,
    )

    command = decode_combat_batch(*sent[0][0]).commands[0]
    assert command.value.damage == 0
    assert command.value.attacker_actor_id == 0
    assert command.value.combat_text_type == "HealingSelf"
