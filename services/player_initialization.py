"""Local-player initialization, assembled from its phase services.

``_send_local_player_initialization`` is the single entry point.  Each phase
lives in a sibling module so the sequence stays readable:

* :mod:`.player_init_state` derives and commits the session snapshot.
* :mod:`.player_init_world` loads the map and builds/sends the 0x85 batch.
* :mod:`.player_persistence` captures and stores the account state.
"""

from __future__ import annotations

import os
import threading
import time

from dso_server.runtime.context import *
from dso_server.runtime.transport import Session
from dso_server.services.player_init_state import (
    PlayerInitializationStateService,
    begin_initialization_window,
    end_initialization_window,
)
from dso_server.services.player_init_world import PlayerInitializationWorldService
from dso_server.services.player_persistence import PlayerPersistenceService

# Report every map entry slower than this, and sample all threads for the ones
# slow enough that a profile is worth the 2 s of sampling overhead. A warm hub
# entry is 90-170 ms, so the log threshold sits above normal variance.
INIT_TIMING_LOG_SECONDS = max(
    0.0, float(os.getenv("DSO_INIT_TIMING_LOG_SECONDS", "0.25")),
)
INIT_PROFILE_SECONDS = max(
    0.0, float(os.getenv("DSO_INIT_PROFILE_SECONDS", "0.75")),
)
# A phase is reported as starved rather than busy once its wall time exceeds
# its own CPU time by this much. Below it the two are just measurement noise.
_PHASE_STARVED_RATIO = 1.35
_PHASE_STARVED_SECONDS = 0.05
# A single inventory repair pass below this is noise; the ``[Init]`` line
# already carries fourteen phase labels before any of these.
_INVENTORY_PASS_REPORT_SECONDS = 0.005


class _PhaseCost(float):
    """Wall seconds for one entry phase, carrying the CPU it really used.

    A plain float keeps the existing ``value * 1000.0`` formatting working
    everywhere; ``cpu`` is what separates "this phase did the work" from "this
    phase waited for the GIL while another thread did the work".
    """

    __slots__ = ("cpu",)


def _format_phase_cost(label: str, value: float) -> str:
    """Render one phase as ``label=WALLms``, adding ``cpu=`` when it waited."""

    text = f"{label}={value * 1000.0:.0f}ms"
    cpu = getattr(value, "cpu", None)
    if cpu is None:
        return text
    if (
        value >= _PHASE_STARVED_SECONDS
        and cpu * _PHASE_STARVED_RATIO < value
    ):
        return f"{text}/cpu={cpu * 1000.0:.0f}ms"
    return text


class PlayerInitializationService(
        PlayerInitializationStateService,
        PlayerInitializationWorldService,
        PlayerPersistenceService):
    """Drive the phases that bring one session up to PlayerReady."""

    def _begin_local_player_initialization(
            self, s: Session, *, scheduled: bool) -> bool:
        """Install the session callbacks and claim the one-shot handoff."""

        if s.gameplay_persist_callback is None:
            s.gameplay_persist_callback = (
                lambda session, reason, flush=False:
                CharacterService._persist_gameplay_session(
                    self, session, reason=reason, flush=flush
                )
            )
        if s.gameplay_presence_callback is None:
            s.gameplay_presence_callback = (
                lambda session, event:
                CharacterService._handle_presence_event(
                    self, session, event
                )
            )
        if s.gameplay_match_callback is None:
            # Combat resolution runs without a server handle, so battleground
            # scoring is reported through a closure the same way presence and
            # persistence are.
            s.gameplay_match_callback = (
                lambda session, event:
                CharacterService._handle_match_event(self, session, event)
            )
        if s.gameplay_world_loot_allocator is None:
            s.gameplay_world_loot_allocator = (
                self._generate_world_loot_for_session
            )
        timer_to_cancel = None
        active = not scheduled or self.is_session_current(s)
        with s.flow_lock:
            if not active:
                s.gameplay_initialization_timer = None
                if NPC_TRACE:
                    print(
                        f"[NPC-TRACE] init skipped: session not current "
                        f"(scheduled={scheduled}, map={s.gameplay_map!r})"
                    )
                return False
            if s.gameplay_initialization_sent:
                if NPC_TRACE:
                    print(
                        f"[NPC-TRACE] init skipped: already sent "
                        f"(map={s.gameplay_map!r}, access_group="
                        f"{getattr(s, 'gameplay_map_access_group_id', None)!r})"
                    )
                return False
            if not scheduled:
                timer_to_cancel = s.gameplay_initialization_timer
            s.gameplay_initialization_sent = True
            # A Session can be reused by a map-transfer path after its
            # initialization claim is reset. Keep it hidden until this map's
            # complete NewPlayer/follow-up stream has been queued as well.
            s.gameplay_presence_ready = False
            s.gameplay_initialization_timer = None

        # A delayed fallback is installed after the client's 0x8d.  Some runs
        # send gameplay cmd 0x006f early enough to use it as an acceleration
        # signal; the retail trace also shows that 0x006f can follow NewPlayer,
        # so the bounded fallback remains necessary.  Cancel it whenever the
        # explicit path wins to avoid duplicate initialization.
        if timer_to_cancel is not None:
            timer_to_cancel.cancel()
        if NPC_TRACE:
            print(
                f"[NPC-TRACE] init claimed for map={s.gameplay_map!r} "
                f"scheduled={scheduled}"
            )
        return True

    def _send_local_player_initialization(
            self, s: Session, *, scheduled: bool = False):
        # Announced before the lock is taken so a background prewarm that is
        # already waiting to build a map yields to this entry instead of
        # splitting the GIL with it; see ``_prewarm_map_encounter``.
        begin_initialization_window()
        try:
            return CharacterService._send_local_player_initialization_gated(
                self, s, scheduled=scheduled,
            )
        finally:
            end_initialization_window()

    def _send_local_player_initialization_gated(
            self, s: Session, *, scheduled: bool = False):
        # Initialization publishes inventory and a durable snapshot just like
        # an ordinary mutation. Retirement must wait for that publication,
        # and a delayed fallback must not revive an already retired session.
        with s.gameplay_mutation_lock:
            if s.retired or s.retiring or s.transport_failure_reason:
                return
            if getattr(self, "gameplay_command_offload", False) and (
                    not s.connected or not self.is_session_current(s)):
                return
            started_at = time.perf_counter()
            phases: dict[str, float] = {}
            try:
                return CharacterService._send_local_player_initialization_locked(
                    self, s, scheduled=scheduled, phases=phases,
                )
            finally:
                elapsed = time.perf_counter() - started_at
                CharacterService._report_initialization_cost(
                    self, s, elapsed, scheduled=scheduled, phases=phases,
                )

    @staticmethod
    def _timed_phase(phases, label: str, call):
        """Run ``call`` and record how long it took under ``label``.

        The recorded value is wall time, but it also carries the CPU time this
        thread actually consumed. A phase that reports 1335 ms of wall time and
        95 ms of CPU did not do 1335 ms of work: it was waiting, either on the
        GIL held by another thread in the same process or on a lock. Those two
        cases need opposite fixes, and wall time alone cannot tell them apart.

        ``thread_time`` is quantized on Windows to the scheduler tick (about
        15.6 ms), so it is only meaningful on phases long enough to span
        several ticks. ``_format_phase_cost`` therefore only prints it for
        phases over 50 ms that are also clearly starved; a short phase would
        report ``cpu=0ms`` no matter how busy it was.
        """

        if phases is None:
            return call()
        started = time.perf_counter()
        started_cpu = time.thread_time()
        try:
            return call()
        finally:
            cost = _PhaseCost(time.perf_counter() - started)
            cost.cpu = time.thread_time() - started_cpu
            phases[label] = cost

    def _report_initialization_cost(
            self, s: Session, elapsed: float, *, scheduled: bool,
            phases: dict | None = None) -> None:
        """Publish how long one map entry cost, and profile the slow ones.

        The entry only ever logged the byte size of the 0x85 batch, so a slow
        map load was invisible: the client is already sending input while the
        server still builds the batch, and that input waits on
        ``gameplay_mutation_lock`` for the whole time (a 2026-12-04 entry
        stalled a ClientLogEvent for 2.408 s this way). Print the wall time per
        entry, and on a slow one start the existing all-thread sampler so the
        cost is attributed instead of guessed.

        ``phases`` carries the world-load, build and send split. Without it a
        slow entry only says *that* it was slow: a 2243 ms ``h0001_hub`` entry
        left 1035 ms unaccounted for between the quest log and the status
        effect wire guard, and nothing in the log said which phase owned it.

        A phase whose wall time is far above its own CPU time was starved
        rather than busy, so print ``cpu=`` next to it. Without that number a
        1335 ms ``build`` on the hub reads as 1335 ms of command assembly, when
        it may be a background prewarm holding the GIL for most of it.
        """

        if elapsed < INIT_TIMING_LOG_SECONDS:
            return
        map_id = getattr(s, "gameplay_map", None)
        detail = ""
        if phases:
            detail = " [" + ", ".join(
                _format_phase_cost(label, value)
                for label, value in phases.items()
            ) + "]"
        print(
            f"[Init] {map_id!r} initialization took {elapsed * 1000.0:.0f}ms"
            f"{detail} (scheduled={scheduled})"
        )
        if elapsed >= INIT_PROFILE_SECONDS:
            from dso_server.runtime import hotspot_sampler

            hotspot_sampler.trigger(
                f"slow player initialization ({map_id!r}, "
                f"{elapsed * 1000.0:.0f}ms)"
            )

    @staticmethod
    def _resolve_initialization_state(
            self, s: Session, state, phases: dict | None = None,
            inventory_phases: dict | None = None) -> None:
        """Turn the saved character into the session fields the build reads.

        Split out of ``_send_local_player_initialization_locked`` so the
        ``[Init]`` breakdown can time it. This block runs before the world
        load, so a slow entry used to report only world/build/send and leave
        the rest unattributed.

        Each call is timed on its own because this phase is the largest one
        that is not merely *waiting*: the 08:17 ``a0200_kingscity`` entry
        reported ``state=596ms`` with no ``cpu=`` beside it, which is the
        formatter's way of saying the thread really was busy for those 596 ms.
        A single number for nine calls cannot say which of them to change.
        """

        timed = CharacterService._timed_phase

        timed(
            phases, "dungeon",
            lambda: CharacterService._select_dungeon_instance(
                self, s, state.map_access,
            ),
        )
        timed(
            phases, "inventory",
            lambda: CharacterService._resolve_initialization_inventory(
                self, state, s, inventory_phases,
            ),
        )
        # Persistent effects use NewPlayer's actor-variable payload while
        # deriving their concrete values. Re-encode after vitality resolution
        # so the outgoing snapshot still observes hub restoration.
        timed(
            phases, "newplayer.1",
            lambda: CharacterService._encode_initialization_new_player(
                self, state, session=s,
            ),
        )
        timed(
            phases, "talents",
            lambda: CharacterService._resolve_initialization_talents(
                self, state,
            ),
        )
        timed(
            phases, "effects",
            lambda: CharacterService._resolve_initialization_persistent_effects(
                self, s, state,
            ),
        )
        timed(
            phases, "vitals",
            lambda: CharacterService._resolve_initialization_vitals(
                self, state,
            ),
        )
        timed(
            phases, "newplayer.2",
            lambda: CharacterService._encode_initialization_new_player(
                self, state, session=s,
            ),
        )
        timed(
            phases, "apply",
            lambda: CharacterService._apply_initialization_state(
                self, s, state,
            ),
        )
        timed(
            phases, "respawn",
            lambda: CharacterService._initialize_respawn_state(
                self, s, state.persisted_state, map_id=state.gameplay_map,
            ),
        )

    def _send_local_player_initialization_locked(
            self, s: Session, *, scheduled: bool = False,
            phases: dict | None = None):
        if not CharacterService._begin_local_player_initialization(
            self, s, scheduled=scheduled
        ):
            return

        state = CharacterService._resolve_initialization_character(self, s)
        # Establish the concrete world key before rekeying inventory items.
        # World drops and player inventory IDs share the same per-instance
        # allocator, so a joining character must reserve IDs against drops
        # that already exist in this map instance.
        s.gameplay_map = state.gameplay_map
        s.gameplay_map_access_id = state.map_access.request_map_id
        s.gameplay_map_access_group_id = state.map_access.access_group_id
        s.gameplay_map_difficulty = state.map_access.map_difficulty
        s.gameplay_scaling_difficulty = state.map_access.scaling_difficulty
        # Everything from the saved state to a resolved session sits outside
        # the world/build/send triple, and it is not free: a 866 ms hub entry
        # reported 200 ms across those three phases, so two thirds of the entry
        # was invisible. Name the prefix and the suffix separately instead of
        # guessing which one owns the remainder.
        state_phases: dict[str, float] = {}
        inventory_phases: dict[str, float] = {}
        CharacterService._timed_phase(
            phases, "state",
            lambda: CharacterService._resolve_initialization_state(
                self, s, state, state_phases, inventory_phases,
            ),
        )
        if phases is not None:
            for label, value in state_phases.items():
                phases[f"state.{label}"] = value
            # Twelve repair passes would bury the answer; name only the ones
            # that cost more than noise.
            for label, value in inventory_phases.items():
                if value >= _INVENTORY_PASS_REPORT_SECONDS:
                    phases[f"state.inventory.{label}"] = value

        # Retail puts SetBattlegroundId at the head of the arena's
        # initialization, before NewPlayer -- the client's battleground
        # manager has to exist before any of the PvP UI it drives is built,
        # or the countdown and the result panel arrive with nobody listening.
        CharacterService._announce_battleground(self, s)

        world = CharacterService._timed_phase(
            phases, "world",
            lambda: CharacterService._load_initialization_world(self, s, state),
        )
        # ``build`` is the single largest phase on the hub (1335 ms of a
        # 2564 ms entry) yet only 105 ms in a dungeon, so it needs its own
        # split: the flat world/build/send triple says the cost is in the
        # command assembly without saying which catalog or decoration owns it.
        build_phases: dict[str, float] = {}
        commands = CharacterService._timed_phase(
            phases, "build",
            lambda: CharacterService._build_initialization_commands(
                self, s, state, world, phases=build_phases
            ),
        )
        if phases is not None:
            for label, value in build_phases.items():
                phases[f"build.{label}"] = value
        def queue_initialization() -> bytes:
            begin_order_barrier = getattr(
                s, "begin_gameplay_initialization_order_barrier", None
            )
            if begin_order_barrier is not None:
                begin_order_barrier()
            initialization = CharacterService._send_initialization_commands(
                self, s, commands
            )
            complete_order_barrier = getattr(
                s, "complete_gameplay_initialization_order_barrier_queue", None
            )
            if complete_order_barrier is not None:
                complete_order_barrier()
            return initialization

        initialization = CharacterService._timed_phase(
            phases, "send", queue_initialization,
        )

        def send_followups() -> None:
            CharacterService._send_initialization_followups(self, s, state)
            CharacterService._send_town_rest_vitals(self, s, state)
            CharacterService._restore_consumable_timers(self, s)
            CharacterService._restore_talent_preset_cooldowns(self, s)
            CharacterService._log_initialization_summary(
                s, state, world, commands, initialization
            )

        CharacterService._timed_phase(phases, "followups", send_followups)
        CharacterService._timed_phase(
            phases, "persist",
            lambda: CharacterService._persist_gameplay_session(
                self, s, reason='map initialization', flush=True
            ),
        )
        # Publish the session only after NewPlayer, PlayerInfo and every
        # initialization follow-up have been queued.  The claim flag above is
        # deliberately set much earlier and cannot safely be used as a
        # presence-readiness signal.
        with s.flow_lock:
            s.gameplay_presence_ready = True

        def finish_map_entry() -> None:
            """Everything the client receives after PlayerReady."""

            CharacterService._refresh_local_equipment_skins_after_model_load(
                self,
                s,
                int(state.local_actor_id),
                str(state.gameplay_map),
                state.inventory,
            )
            # A trigger may have started a map-local event during the world-load
            # phase, before this session could receive its scripted actor.
            # Replay the active gated spawns now that its complete PlayerReady
            # stream is queued; the event helper deduplicates actors already
            # materialized.
            runtime = getattr(s, "gameplay_map_event_runtime", None)
            if runtime is not None and s.gameplay_combat_state is not None:
                with runtime.lock:
                    running_event_sets = frozenset(runtime.enabled_event_sets)
                CharacterService._spawn_event_monsters(
                    self, runtime, (s,), running_event_sets
                )
            CharacterService._quest_start_active_holdgrounds(self, s)
            CharacterService._refresh_premium_bags(s)
            CharacterService._announce_remote_presence(self, s)
            CharacterService._on_map_entered(self, s)
            CharacterService._reconcile_world_loot_visibility(
                s, label="map-entry-world-loot",
            )
            maintenance = getattr(self, "maintenance", None)
            if maintenance is not None:
                maintenance.notify_session(s)

        # Diagnostic switch for client-side reactions (a sound or an animation
        # on every map entry) that have no server-side counterpart: moving this
        # block in time shows whether the reaction belongs to it or to the
        # initialization batch that precedes it.
        stagger_ms = 0
        try:
            stagger_ms = max(0, int(os.getenv("DSO_MAP_ENTRY_STAGGER_MS", "0") or 0))
        except ValueError:
            stagger_ms = 0
        if stagger_ms <= 0:
            # The post-PlayerReady block is the last unmeasured stretch of a
            # map entry: skin refresh, event spawns, presence and map-entered
            # hooks all run here, after ``send`` already reported.
            CharacterService._timed_phase(phases, "entry", finish_map_entry)
            return
        with s.flow_lock:
            previous = getattr(s, "gameplay_map_entry_stagger_timer", None)
            s.gameplay_map_entry_stagger_timer = None
        if previous is not None:
            previous.cancel()
        timer = threading.Timer(stagger_ms / 1000.0, finish_map_entry)
        timer.daemon = True
        with s.flow_lock:
            s.gameplay_map_entry_stagger_timer = timer
        timer.start()
        print(
            f"[{GAMEPLAY_SERVICE_NAME}] deferred the post-PlayerReady map-entry "
            f"block by {stagger_ms}ms"
        )
