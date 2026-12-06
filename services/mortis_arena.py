"""Authoritative Mortis' Exile phase and incident-effect lifecycle."""

from __future__ import annotations

from dataclasses import replace
from functools import lru_cache
import math
import sqlite3
import threading
import time

from dso_server.runtime import resident_content
from dso_server.runtime.player_level import PLAYER_LEVEL_CAP
from dso_server.gameplay.mortis_arena import (
    DRAGON, ADD_DRAGON, MOUNTED, UNBOUND, LEGACY_PHASE1, LEGACY_PHASE2,
    LEGACY_PHASE_KNIGHT, LEGACY_SOUL_SPAWNER, LEGACY_SOUL_TEMPLATES,
    freeze_effect_ids,
    is_legacy_phase_map, is_mortis_map,
)
from dso_server.gameplay.map_event_state import GatedSpawnRow
from dso_server.gameplay.local_monster_state import load_monster_permanent_status_effects
from dso_server.protocol.combat_protocol import (
    CombatBatch, Kill, KillServerCommand, encode_combat_batch,
)
from dso_server.protocol.gameplay_protocol import (
    MonsterSpawnBatch, MonsterUpdate, StatusEffect, StatusEffectEntry,
    StatusEffectServerCommand, encode_monster_update, encode_status_effect,
)

LEGACY_PHASE1_STARTUP_SECONDS = 5.0


@lru_cache(maxsize=128)
def _lifetime(static_path, template):
    with sqlite3.connect(resident_content.resolved(static_path).as_uri() + "?mode=ro", uri=True) as db:
        row = db.execute("SELECT LifeTime, DespawnDuration FROM _Template_Monster WHERE Id=?", (template,)).fetchone()
    return tuple(max(0.0, float(v or 0.0)) for v in row) if row else (0.0, 0.0)


@lru_cache(maxsize=128)
def _death_duration(static_path, template):
    with sqlite3.connect(resident_content.resolved(static_path).as_uri() + "?mode=ro", uri=True) as db:
        row = db.execute(
            "SELECT DeathDuration FROM _Template_Monster WHERE Id=?",
            (template,),
        ).fetchone()
    return max(0.0, float(row[0] or 0.0)) if row else 0.0


@lru_cache(maxsize=8)
def _healing_aura(static_path):
    with sqlite3.connect(resident_content.resolved(static_path).as_uri() + "?mode=ro", uri=True) as db:
        row = db.execute(
            "SELECT AuraEffectAffectedTemplateId, AuraEffectId FROM _Template_StatusEffect "
            "WHERE Id='boss_mortis_unbound_white_mage_HealBuff_Effect_Aura'",
        ).fetchone()
        if row is None:
            return "", 0.0
        child = db.execute("SELECT StartModifiers FROM _Template_StatusEffect WHERE Id=?", (row[1],)).fetchone()
    for instruction in str(child[0] or "").split(";") if child else ():
        kind, _, args = instruction.partition(":")
        values = args.split(",")
        if kind.casefold() == "currhealthpoints" and len(values) >= 2 and values[1].casefold() == "relative":
            return str(row[0]).casefold(), max(0.0, float(values[0]))
    return "", 0.0


@lru_cache(maxsize=8)
def _soul_target_effect(static_path):
    with sqlite3.connect(resident_content.resolved(static_path).as_uri() + "?mode=ro", uri=True) as db:
        row = db.execute(
            "SELECT rowid - 1, COALESCE(StatusEffectDuration, 0) "
            "FROM _Template_StatusEffect WHERE Id='boss05_soul_target' "
            "LIMIT 1",
        ).fetchone()
    if row is None:
        return None
    return int(row[0]), max(0, round(float(row[1]) * 25.0))


def _soul_target_entry(static_path, actor_id):
    definition = _soul_target_effect(static_path)
    if definition is None:
        return None
    effect_id, duration_ticks = definition
    return StatusEffectEntry(
        effect_id=effect_id,
        # Keep this outside the permanent-effect ordinal range (1..n).
        field_04=((int(actor_id) & 0xFFFFFF) << 8) | 0xFF,
        field_0c=0,
        field_14=25,
        field_08=0,
        field_18=0,
        field_10=duration_ticks,
        field_1c=PLAYER_LEVEL_CAP,
        field_20=int(actor_id),
        field_25=False,
        field_26=False,
        field_39=True,
        has_details=True,
        values=(0.0, 0.0, 0.0, 0.0, 0.0),
    )


def arena(server, runtime):
    if runtime is None or not is_mortis_map(runtime.map_id):
        return None
    with runtime.lock:
        controller = getattr(runtime, "mortis_arena", None)
        if controller is None:
            controller = MortisArena(server, runtime)
            runtime.mortis_arena = controller
    return controller


class MortisArena:
    def __init__(self, server, runtime):
        self.server, self.runtime = server, runtime
        self.is_legacy = is_legacy_phase_map(runtime.map_id)
        self.lock = threading.RLock()
        self.phase = "waiting"
        self.started = False
        self.completed = False
        self.incidents = set()
        self.awakening = {}
        self.mounted_position = (48.6, 0.0, 21.0)
        self.serial = 0
        self.timer_pending = False
        self.mounted_death_at = None
        self.unbound_due_at = None
        self.legacy_phase_event = None
        self.phase2_due_at = None
        self.phase1_death_position = None
        self.phase1_death_yaw = 0.0
        self.legacy_knight_actor_ids = set()
        self.legacy_soul_arrivals = {}
        self.legacy_soul_target_statuses = {}
        self.lifetimes = {}
        self.transforms = {}
        self.waking = set()
        self.healing_members = set()

    def _context(self):
        sessions = self.server._map_event_sessions(self.runtime)
        return sessions, self.server._map_event_combat_state(sessions)

    def transition(self, transition):
        if not transition.active or self.completed:
            return
        event = transition.event.key
        if self.is_legacy:
            if event in {"boss_start", "boss_spawn"}:
                self._start_legacy_boss()
            elif event == "boss_death":
                self._complete_legacy_boss()
            return
        if event in {"boss_start", "boss_spawn"}:
            with self.lock:
                if self.started:
                    return
                self.started = True
                self.phase = "dragon"
            self._wake(DRAGON)
            self._schedule()
        elif event == "boss_mortis_phase_02_trigger_spawn":
            self.phase = "wave"
            self._check_wave()
        elif event == "boss_mortis_mounted_spawn":
            self.phase = "mounted"
        elif event == "boss_mortis_unbound_spawn":
            self.phase = "unbound_pending"
            # The map event starts after 4 s, but the mounted actor's authored
            # Die incident delays the actual minion until its death clip ends.
            path = resident_content.resolved(self.server.static_database_path).as_uri()
            delay = 0.0
            with sqlite3.connect(path + "?mode=ro", uri=True) as db:
                row = db.execute("SELECT IncidentActorStatusEffects FROM _Template_Monster WHERE Id=?", (MOUNTED,)).fetchone()
                for spec in str(row[0] or "").split(";") if row else ():
                    if spec.partition(",")[0] == "Boss_Mortis_Unbound_Spawn":
                        delay = next((float(p[3:]) for p in spec.split(",") if p.startswith("DE:")), 0.0)
            self.unbound_due_at = (self.mounted_death_at or time.perf_counter()) + delay
            if getattr(self.runtime, "scheduler", None) is None:
                self._spawn_unbound()
        elif event == "boss_mortis_unbound_add_dragon_spawn":
            self._wake(ADD_DRAGON)

    def _schedule(self):
        scheduler = getattr(self.runtime, "scheduler", None)
        if (
            self.is_legacy
            and self.phase not in {"phase2_pending", "phase2"}
            and not self.awakening
        ):
            return
        if scheduler is not None and not self.completed and self.server._map_event_sessions(self.runtime):
            with self.lock:
                if self.timer_pending:
                    return
                self.timer_pending = True
            scheduler.timer(0.25, self._tick).start()

    def resume(self):
        if self.is_legacy:
            if not self.started and not self.completed:
                # The legacy PW Mortis map has no server-visible trigger
                # volume for BOSS_start_trigger. Start the encounter when a
                # player enters its dedicated arena so it cannot remain in
                # the dormant phase waiting for a trigger the server cannot
                # observe. A later client trigger is harmless because start
                # is idempotent.
                self._start_legacy_boss()
            if self.started and not self.completed and self.phase == "phase1":
                self._wake(LEGACY_PHASE1)
            self._schedule()
            return
        if self.started and not self.completed:
            if self.phase == "dragon":
                self._wake(DRAGON)
            self._schedule()

    def _set_legacy_phase(self, phase):
        next_event = f"boss05_phase_{int(phase)}"
        if self.legacy_phase_event == next_event:
            return
        previous = (
            self.runtime.catalog.event(self.legacy_phase_event)
            if self.legacy_phase_event else None
        )
        if previous is not None:
            self.server._stop_map_local_event(self.runtime, previous)
        self.legacy_phase_event = next_event
        definition = self.runtime.catalog.event(next_event)
        if definition is not None:
            self.server._start_map_local_event(self.runtime, definition)

    def _start_legacy_boss(self):
        if self.started or self.completed:
            return
        self.started = True
        self.phase = "phase1"
        self._set_legacy_phase(1)
        self._wake(LEGACY_PHASE1)
        _sessions, combat = self._context()
        if combat is not None:
            with combat.lock:
                position = next((
                    combat.monster_positions.get(actor, monster.position)
                    for actor, monster in combat.monsters.items()
                    if monster.template_id.casefold() == LEGACY_PHASE1
                    and combat.monster_health.get(actor, 0) > 0
                ), None)
            if position is not None:
                self._spawn(self._legacy_phase_support(position, phase=1))
        self._schedule()

    @staticmethod
    def _legacy_phase_support(position, *, phase):
        x, y, z = position
        # The extracted legacy maps have no SpawnPoint rows for these authored
        # Boss05 helpers. Place a pair around Mortis so their native templates
        # and strategies still participate in each phase.
        entries = [
            (
                LEGACY_PHASE_KNIGHT,
                (x + math.cos(angle) * 5.0, y, z + math.sin(angle) * 5.0),
            )
            for angle in (math.pi / 2.0, math.pi * 3.0 / 2.0)
        ]
        if int(phase) == 2:
            entries.append((LEGACY_SOUL_SPAWNER, (x + 7.0, y, z + 3.0)))
        return tuple(entries)

    def _retire_legacy_actor_ids(self, actor_ids):
        sessions, _combat = self._context()
        actors = tuple(sorted({int(actor) for actor in actor_ids}))
        if not sessions or not actors:
            return
        slots = []
        with self.runtime.lock:
            for actor in actors:
                # One-off scripted retirement gets its own event-set row; the
                # actors remain in -214 for normal encounter cleanup.
                slot = -2_250_000 - actor
                self.runtime.event_set_actor_ids.setdefault(slot, set()).add(actor)
                slots.append(slot)
        self.server._retire_event_monsters(self.runtime, sessions, tuple(slots))

    def _retire_legacy_knights(self):
        with self.lock:
            actors = tuple(self.legacy_knight_actor_ids)
            self.legacy_knight_actor_ids.clear()
        self._retire_legacy_actor_ids(actors)

    def _spawn_legacy_phase2(self, *, force=False):
        with self.lock:
            if self.phase != "phase2_pending" or self.completed:
                return
            if (
                not force and self.phase2_due_at is not None
                and time.perf_counter() < self.phase2_due_at
            ):
                return
            position = self.phase1_death_position
            rotation = self.phase1_death_yaw
            self.phase = "phase2"
            self.phase2_due_at = None
        if position is None:
            return
        self._set_legacy_phase(2)
        self._retire_legacy_knights()
        self._spawn((
            (LEGACY_PHASE2, position, rotation),
            *self._legacy_phase_support(position, phase=2),
        ))

    def _complete_legacy_boss(self):
        if self.completed:
            return
        self.completed = True
        self.phase = "completed"
        self.phase2_due_at = None
        self._set_legacy_phase(3)
        sessions, combat = self._context()
        if combat is None:
            return
        with combat.lock:
            remaining = set(combat.alive_actor_ids)
            for actor, monster in combat.monsters.items():
                if monster.template_id.casefold() in LEGACY_SOUL_TEMPLATES:
                    combat.scripted_monster_targets.pop(actor, None)
        with self.lock:
            self.legacy_knight_actor_ids.clear()
            self.legacy_soul_arrivals.clear()
        if not remaining:
            return
        with self.runtime.lock:
            self.runtime.event_set_actor_ids.setdefault(-214, set()).update(remaining)
        self.server._retire_event_monsters(self.runtime, sessions, (-214,))

    def _spawn_unbound(self):
        with self.lock:
            if self.phase != "unbound_pending" or self.completed:
                return
            self.phase = "unbound"
            self.unbound_due_at = None
        x, y, z = self.mounted_position
        self._spawn(((UNBOUND, (x - 1.8, y, z + 2.5)),))

    def _tick(self):
        with self.lock:
            self.timer_pending = False
        if self.completed or not self.server._map_event_runtime_is_live(self.runtime):
            return
        try:
            sessions, combat = self._context()
            if self.is_legacy:
                if combat is not None:
                    now = time.perf_counter()
                    with combat.lock:
                        for actor, deadline in tuple(self.awakening.items()):
                            if now >= deadline:
                                if actor in combat.monsters:
                                    combat.monsters[actor] = replace(
                                        combat.monsters[actor], invulnerable=False,
                                    )
                                del self.awakening[actor]
                    if self.phase == "phase2_pending":
                        self._spawn_legacy_phase2()
                    elif self.phase == "phase2":
                        self._guide_legacy_souls(combat, now)
                return
            if combat is not None:
                now = time.perf_counter()
                self._expire_minions(combat, now)
                if self.unbound_due_at is not None and now >= self.unbound_due_at:
                    self._spawn_unbound()
                with combat.lock:
                    for actor, deadline in tuple(self.awakening.items()):
                        if now >= deadline:
                            if actor in combat.monsters:
                                combat.monsters[actor] = replace(combat.monsters[actor], invulnerable=False)
                            del self.awakening[actor]
                    bosses = tuple(
                        (m, combat.monster_health.get(a, 0))
                        for a, m in combat.monsters.items()
                        if m.template_id.casefold() == UNBOUND
                    )
                for boss, hp in bosses:
                    if 0 < hp < boss.maximum_health:
                        self._incident_once(boss, "damaged")
                    if 0 < hp <= boss.maximum_health / 3:
                        self._incident_once(boss, "lowhealth")
                self._heal_auras(combat, sessions, now)
                self._check_wave()
        except Exception as exc:
            print(f"[mortis-arena] tick failed: {type(exc).__name__}: {exc}")
        finally:
            self._schedule()

    def _wake(self, template):
        sessions, combat = self._context()
        if combat is None:
            return
        with combat.lock:
            actors = tuple(
                a for a, m in combat.monsters.items()
                if m.template_id.casefold() == template
                and combat.monster_health.get(a, 0) > 0
                and a not in combat.mortis_released_actor_ids
            )
        for actor in actors:
            with self.lock:
                if actor in self.waking:
                    continue
                self.waking.add(actor)
            # Publish the frozen actor before removing its lock: ending the
            # authored effect plays Resurrect / boss_05_phase_1_spawn.
            group = combat.group_for_actor(actor)
            for viewer in sessions:
                if group is not None:
                    self.server._announce_runtime_group(viewer, combat, group, force_actor_ids=(actor,))
            frozen_effect_ids = freeze_effect_ids(
                str(combat.encounter.static_database_path)
            )
            effects = tuple(
                effect for effect in load_monster_permanent_status_effects(
                    combat.encounter.static_database_path, template, actor,
                ) if effect.effect_id not in frozen_effect_ids
            )
            now = time.perf_counter()
            with combat.lock:
                active_effects = combat.monster_status_effects.get(actor)
                removed_freeze = 0
                if active_effects:
                    for resource_id, (definition, _expires_at) in tuple(
                        active_effects.items()
                    ):
                        if int(definition.effect_id) in frozen_effect_ids:
                            del active_effects[resource_id]
                            removed_freeze += 1
                    if not active_effects:
                        combat.monster_status_effects.pop(actor, None)
                combat.mortis_released_actor_ids.add(actor)
                combat.scripted_dormant_actor_ids.discard(actor)
                combat.monster_spawn_started_at.pop(actor, None)
                # Dormant Mortis actors are invulnerable while frozen. Clear
                # that state before begin_monster_spawn snapshots it, so the
                # entrance lock restores the intended vulnerable state.
                combat.monsters[actor] = replace(
                    combat.monsters[actor], invulnerable=False,
                )
                startup_overrides = (
                    {actor: LEGACY_PHASE1_STARTUP_SECONDS}
                    if self.is_legacy and template.casefold() == LEGACY_PHASE1
                    else None
                )
                combat.begin_monster_spawn(
                    (actor,), now=now, startup_overrides=startup_overrides,
                )
                ready = combat.monster_skill_unblock_at.get(actor, now)
                self.awakening[actor] = ready
                combat.activate_monsters((actor,))
            for viewer in sessions:
                if actor in viewer.gameplay_spawned_monster_actor_ids:
                    viewer.send_reliable_ordered(
                        encode_status_effect(StatusEffect(True, effects), actor_id=actor),
                        track=True, label="mortis-dragon-awakening",
                    )
            print(
                f"[mortis-arena] awakening {template}, actor={actor}; "
                f"removed {removed_freeze} initial-freeze effect(s) from combat state"
            )

    def _guide_legacy_souls(self, combat, now):
        if self.phase != "phase2":
            return
        with combat.lock:
            boss_position = next((
                combat.monster_positions.get(actor, monster.position)
                for actor, monster in combat.monsters.items()
                if monster.template_id.casefold() == LEGACY_PHASE2
                and combat.monster_health.get(actor, 0) > 0
            ), None)
            soul_positions = {}
            for actor, monster in combat.monsters.items():
                if monster.template_id.casefold() not in LEGACY_SOUL_TEMPLATES:
                    continue
                if combat.monster_health.get(actor, 0) <= 0:
                    combat.scripted_monster_targets.pop(actor, None)
                    continue
                position = combat.monster_positions.get(actor, monster.position)
                soul_positions[actor] = position
                if boss_position is not None:
                    # Boss05SoulStrategy is client-authored content; drive the
                    # missing server AI toward Mortis so each soul reaches the
                    # destination that advances the encounter's soul counter.
                    combat.scripted_monster_targets[actor] = boss_position

        if boss_position is None:
            return
        arrived = []
        with self.lock:
            for actor in tuple(self.legacy_soul_arrivals):
                if actor not in soul_positions:
                    del self.legacy_soul_arrivals[actor]
            for actor, position in soul_positions.items():
                if math.dist(position, boss_position) <= 1.5:
                    deadline = self.legacy_soul_arrivals.setdefault(
                        actor, now + 1.25,
                    )
                    if now >= deadline:
                        arrived.append(actor)
                else:
                    self.legacy_soul_arrivals.pop(actor, None)
        if not arrived:
            return
        self._absorb_legacy_souls(combat, arrived)
        with combat.lock:
            for actor in arrived:
                combat.scripted_monster_targets.pop(actor, None)
        with self.lock:
            for actor in arrived:
                self.legacy_soul_arrivals.pop(actor, None)

    def _spawn(self, entries):
        sessions, combat = self._context()
        if combat is None or self.completed:
            return
        rows = []
        with self.lock:
            for entry in entries:
                template, position = entry[:2]
                rotation = float(entry[2]) if len(entry) > 2 else 0.0
                self.serial += 1
                rows.append(GatedSpawnRow(
                    -2_140_000 - self.serial, -214, template,
                    tuple(position), rotation,
                ))
        self.server._spawn_event_monsters(self.runtime, sessions, (), extra_rows=tuple(rows))

    def _incident_once(self, monster, trigger):
        key = (int(monster.actor_id), trigger)
        with self.lock:
            if key in self.incidents or self.completed:
                return
            self.incidents.add(key)
        self._spawn_incident_minions(monster, trigger)
        sessions, _combat = self._context()
        if sessions:
            signal = (
                "boss_mortis_unbound_gate_trigger_start_signal" if trigger == "damaged"
                else "boss_mortis_unbound_add_dragon_spawn_start_signal"
            )
            self.server._emit_map_signal(sessions[0], self.runtime, signal)

    def _spawn_incident_minions(self, monster, trigger, *, origin=None):
        sessions, combat = self._context()
        if combat is None:
            return
        path = resident_content.resolved(combat.encounter.static_database_path).as_uri()
        entries = []
        with sqlite3.connect(path + "?mode=ro", uri=True) as db:
            row = db.execute("SELECT IncidentActorStatusEffects FROM _Template_Monster WHERE Id=?", (monster.template_id,)).fetchone()
            for spec in str(row[0] or "").split(";") if row else ():
                tokens = [p.strip() for p in spec.split(",")]
                if f"on:{trigger}" not in {p.casefold() for p in tokens[1:]}:
                    continue
                effect = db.execute("SELECT StartModifiers FROM _Template_StatusEffect WHERE Id=?", (tokens[0],)).fetchone()
                for instruction in str(effect[0] or "").split(";") if effect else ():
                    kind, _, args = instruction.partition(":")
                    if kind.casefold() != "minion":
                        continue
                    values = args.split(",")
                    if len(values) < 5:
                        continue
                    template, amount = values[0], min(16, max(0, int(values[1])))
                    dx, dy, dz = map(float, values[2:5])
                    with combat.lock:
                        x, y, z = origin if origin is not None else combat.monster_positions.get(monster.actor_id, monster.position)
                    for index in range(amount):
                        angle = math.tau * index / max(1, amount)
                        radius = 1.5 if amount > 1 else 0.0
                        entries.append((template, (x + dx + math.cos(angle) * radius, y + dy, z + dz + math.sin(angle) * radius)))
        if entries:
            self._spawn(entries)

    def spawned(self, combat, monsters):
        now = time.perf_counter()
        boss_position = None
        if self.is_legacy and self.phase == "phase2":
            with combat.lock:
                boss_position = next((
                    combat.monster_positions.get(actor, monster.position)
                    for actor, monster in combat.monsters.items()
                    if monster.template_id.casefold() == LEGACY_PHASE2
                    and combat.monster_health.get(actor, 0) > 0
                ), None)
        for monster in monsters:
            lifetime, despawn = _lifetime(str(combat.encounter.static_database_path), monster.template_id)
            if lifetime > 0:
                self.lifetimes[monster.actor_id] = (now + lifetime, despawn)
            if self.is_legacy:
                template = monster.template_id.casefold()
                if template == LEGACY_PHASE_KNIGHT:
                    with self.lock:
                        self.legacy_knight_actor_ids.add(int(monster.actor_id))
                elif template == LEGACY_PHASE2:
                    # Phase two has no authored damage immunity. Its permanent
                    # BOSS_Immunity_ALL effect blocks debuffs only; make sure
                    # a phase transition cannot carry over a damage gate.
                    combat.set_monster_invulnerable(
                        (int(monster.actor_id),), False,
                    )
                    entry = _soul_target_entry(
                        combat.encounter.static_database_path,
                        int(monster.actor_id),
                    )
                    if entry is not None:
                        self.legacy_soul_target_statuses[
                            int(monster.actor_id)
                        ] = entry
                        self._remember_legacy_soul_target_status(
                            combat, int(monster.actor_id), entry,
                        )
                elif template in LEGACY_SOUL_TEMPLATES:
                    with combat.lock:
                        if boss_position is not None:
                            combat.scripted_monster_targets[int(monster.actor_id)] = boss_position

    def _remember_legacy_soul_target_status(
            self, combat, actor_id, entry) -> None:
        """Keep the target in future NewMonster snapshots for late viewers."""

        command = StatusEffectServerCommand(
            StatusEffect(False, (entry,)), int(actor_id),
        )
        with combat.lock:
            groups = getattr(combat, "_runtime_spawn_groups", ())
            for index, group in enumerate(groups):
                if int(actor_id) not in group.actor_id_set:
                    continue
                already_present = any(
                    isinstance(existing, StatusEffectServerCommand)
                    and int(existing.actor_id) == int(actor_id)
                    and any(
                        int(effect.effect_id) == int(entry.effect_id)
                        for effect in existing.value.entries
                    )
                    for existing in group.spawn_batch.commands
                )
                if already_present:
                    return
                combat._runtime_spawn_groups[index] = replace(
                    group,
                    spawn_batch=MonsterSpawnBatch(
                        (*group.spawn_batch.commands, command),
                    ),
                )
                return

    def published(self, combat, monsters):
        """Send phase-two target status after the actor's NewMonster packet."""

        if not self.is_legacy:
            return
        sessions, _combat = self._context()
        for monster in monsters:
            actor = int(monster.actor_id)
            entry = self.legacy_soul_target_statuses.get(actor)
            if entry is None:
                continue
            packet = encode_status_effect(
                StatusEffect(False, (entry,)), actor_id=actor,
            )
            sent = 0
            for viewer in sessions:
                with viewer.flow_lock:
                    ready = (
                        viewer.gameplay_combat_state is combat
                        and actor in viewer.gameplay_spawned_monster_actor_ids
                    )
                if not ready:
                    continue
                viewer.send_reliable_ordered(
                    packet, track=True, label="mortis-soul-target",
                )
                sent += 1
            print(
                f"[mortis-arena] published boss05_soul_target "
                f"effect_id={entry.effect_id}, actor={actor}, viewers={sent}"
            )

    def _absorb_legacy_souls(self, combat, actor_ids):
        """Finish arrived souls through their authored soul_despawn sequence."""

        sessions, _combat = self._context()
        static_path = str(combat.encounter.static_database_path)
        despawn_ticks = max(1, round(_death_duration(
            static_path, "d3103_heroic_boss_weak_soul",
        ) * 25.0))
        with combat.lock:
            boss_actor = next((
                int(actor)
                for actor, monster in combat.monsters.items()
                if monster.template_id.casefold() == LEGACY_PHASE2
            ), 0)
            absorb = tuple(
                int(actor) for actor in actor_ids
                if int(actor) in combat.monsters
                and combat.monster_health.get(int(actor), 0) > 0
            )
            positions = {
                actor: tuple(combat.monster_positions.get(
                    actor, combat.monsters[actor].position,
                ))
                for actor in absorb
            }
            combat.retire_monsters(absorb)
            for actor in absorb:
                combat.scripted_monster_targets.pop(actor, None)
        if not absorb:
            return

        with self.runtime.lock:
            for registered in self.runtime.event_set_actor_ids.values():
                registered.difference_update(absorb)

        server_tick = max(
            (
                int(getattr(viewer, "gameplay_chase_server_tick", 0) or 0)
                for viewer in sessions
            ),
            default=0,
        ) & 0xFFFFFFFF
        for viewer in sessions:
            with viewer.flow_lock:
                if viewer.gameplay_combat_state is not combat:
                    continue
                visible = set(viewer.gameplay_spawned_monster_actor_ids)
            commands = tuple(
                KillServerCommand(
                    Kill(
                        server_tick=server_tick,
                        hit_tags=(),
                        animation_time=despawn_ticks,
                        field_4c=0,
                        killer_actor_id=boss_actor,
                        position=positions[actor],
                        skill_id=0,
                        projectile_id=0xFFFFFFFF,
                        # SetDespawn runs the soul's authored soul_despawn
                        # sequence instead of the missing default death clip.
                        field_78=True,
                    ),
                    actor,
                )
                for actor in absorb if actor in visible
            )
            if commands:
                viewer.send_reliable_ordered(
                    encode_combat_batch(CombatBatch(commands)),
                    track=True, label="mortis-soul-absorption",
                )
        print(
            f"[mortis-arena] absorbed {len(absorb)} soul(s) with "
            f"soul_despawn; killer={boss_actor}"
        )

    def _expire_minions(self, combat, now):
        # Mortis' gate skeletons transform only if they survive their lifetime;
        # killed ones never advance to a ripper/mage or award another kill.
        for actor, (deadline, despawn) in tuple(self.lifetimes.items()):
            if now < deadline:
                continue
            self.lifetimes.pop(actor, None)
            with combat.lock:
                alive = combat.monster_health.get(actor, 0) > 0
                if alive:
                    monster = combat.monsters[actor]
                    position = combat.monster_positions[actor]
                    combat.retire_monsters((actor,))
            if alive:
                self.transforms[actor] = (deadline + despawn, monster, position)
        for actor, (deadline, monster, position) in tuple(self.transforms.items()):
            if now < deadline:
                continue
            self.transforms.pop(actor, None)
            sessions, _ = self._context()
            slot = -2_140_000 - actor
            with self.runtime.lock:
                self.runtime.event_set_actor_ids[slot] = {actor}
            self.server._retire_event_monsters(self.runtime, sessions, (slot,))
            self._spawn_incident_minions(monster, "despawn", origin=position)

    def _check_wave(self):
        if self.phase != "wave" or self.completed:
            return
        sessions, combat = self._context()
        if combat is None or not sessions:
            return
        with self.runtime.lock:
            actors = tuple(self.runtime.event_set_actor_ids.get(4216, ()))
        with combat.lock:
            cleared = bool(actors) and all(combat.monster_health.get(a, 0) <= 0 for a in actors)
        if cleared:
            with self.lock:
                if self.phase != "wave":
                    return
                self.phase = "mounted_pending"
            self.server._emit_map_signal(sessions[0], self.runtime, "boss_mortis_mounted_spawn_start_signal")

    def _heal_auras(self, combat, sessions, now):
        target, fraction = _healing_aura(str(combat.encounter.static_database_path))
        members, updates = set(), []
        with combat.lock:
            for visual in combat.active_player_location_visuals(now=now):
                if visual.definition.resource_id.casefold() != "boss_mortis_unbound_white_mage_healbuff_effect_aura":
                    continue
                start = visual.expires_at - visual.definition.duration_ticks / 25.0
                if now < start or combat.monster_health.get(visual.owner_actor_id, 0) <= 0:
                    continue
                for actor, monster in combat.monsters.items():
                    hp = combat.monster_health.get(actor, 0)
                    if monster.template_id.casefold() != target or hp <= 0:
                        continue
                    if math.dist(visual.position, combat.monster_positions[actor]) > visual.definition.aura_radius:
                        continue
                    key = (visual.instance_id, actor)
                    members.add(key)
                    if key in self.healing_members:
                        continue
                    healed = min(monster.maximum_health, hp + round(monster.maximum_health * fraction))
                    if healed > hp:
                        combat.monster_health[actor] = healed
                        updates.append((actor, healed, monster.maximum_health))
            self.healing_members = members
        for actor, hp, maximum in updates:
            for viewer in sessions:
                if actor in viewer.gameplay_spawned_monster_actor_ids:
                    viewer.send_reliable_ordered(
                        encode_monster_update(MonsterUpdate(hp, maximum, 0, 0, 100), actor_id=actor),
                        track=True, label="mortis-white-mage-heal",
                    )

    def killed(self, monsters):
        if self.completed:
            return
        sessions, combat = self._context()
        if combat is None:
            return
        if self.is_legacy:
            for monster in monsters:
                template = str(monster.template_id).casefold()
                with self.lock:
                    self.legacy_knight_actor_ids.discard(int(monster.actor_id))
                    self.legacy_soul_arrivals.pop(int(monster.actor_id), None)
                with combat.lock:
                    combat.scripted_monster_targets.pop(int(monster.actor_id), None)
                if template == LEGACY_PHASE1 and self.phase == "phase1":
                    with combat.lock:
                        self.phase1_death_position = combat.monster_positions.get(
                            monster.actor_id, monster.position,
                        )
                        self.phase1_death_yaw = float(combat.monster_yaws.get(
                            monster.actor_id, 0.0,
                        ))
                    self.phase = "phase2_pending"
                    self.phase2_due_at = time.perf_counter() + _death_duration(
                        str(combat.encounter.static_database_path), monster.template_id,
                    )
                    if getattr(self.runtime, "scheduler", None) is None:
                        self._spawn_legacy_phase2(force=True)
                    else:
                        self._schedule()
                elif template == LEGACY_PHASE2:
                    self._complete_legacy_boss()
            return
        for monster in monsters:
            self.lifetimes.pop(monster.actor_id, None)
            template = monster.template_id.casefold()
            if template == MOUNTED:
                self.mounted_death_at = time.perf_counter()
                with combat.lock:
                    self.mounted_position = combat.monster_positions.get(monster.actor_id, monster.position)
            elif template == UNBOUND:
                self.completed = True
                self.phase = "completed"
                with combat.lock:
                    remaining = set(combat.alive_actor_ids)
                with self.runtime.lock:
                    self.runtime.event_set_actor_ids.setdefault(-214, set()).update(remaining)
                self.server._retire_event_monsters(self.runtime, sessions, (-214,))
                return
            # Mounted -> unbound is owned by its delayed map event. Other
            # arena adds retain their authored skeleton -> ripper -> mage chain.
            if template != MOUNTED:
                self._spawn_incident_minions(monster, "die")
        self._check_wave()
