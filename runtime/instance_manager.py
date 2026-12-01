"""Own and route optional per-map gameplay worker processes."""

from __future__ import annotations

import logging
import os
import secrets
import socket
import subprocess
import sys
import threading
import time
from dataclasses import dataclass
from pathlib import Path


_LOGGER = logging.getLogger("dso_server.instance_manager")


@dataclass
class InstanceWorkerRecord:
    map_id: str
    port: int
    control_port: int
    authkey: bytes
    process: subprocess.Popen
    log_file: object
    created_at: float
    last_active: float
    ready: bool = False
    player_count: int = 0


class InstanceManager:
    """Start one isolated CharacterServer process per active physical map."""

    def __init__(
        self,
        dispatcher,
        *,
        project_root: str | os.PathLike[str],
        player_database_file: str | os.PathLike[str],
        social_state_file: str | os.PathLike[str],
        static_database_file: str | os.PathLike[str],
        account_registry_file: str | os.PathLike[str] | None = None,
        require_login: bool = False,
        public_host: str = "127.0.0.1",
        server_clock_origin_ns: int,
        base_worker_port: int = 21921,
        base_control_port: int = 32921,
        max_workers: int = 4,
        startup_timeout_seconds: float = 30.0,
    ) -> None:
        self.dispatcher = dispatcher
        self.project_root = Path(project_root).resolve()
        self.worker_script = self.project_root / "worker.py"
        self.player_database_file = Path(player_database_file).resolve()
        self.social_state_file = Path(social_state_file).resolve()
        self.static_database_file = Path(static_database_file).resolve()
        self.account_registry_file = (
            Path(account_registry_file).resolve()
            if account_registry_file is not None else None
        )
        self.require_login = bool(require_login)
        self.public_host = str(public_host)
        self.server_clock_origin_ns = int(server_clock_origin_ns)
        self.excluded_maps = frozenset(
            map_id.strip().casefold()
            for map_id in os.getenv(
                "DSO_MAP_WORKER_EXCLUDED_MAPS", "pw000_hub",
            ).split(",")
            if map_id.strip()
        )
        self.base_worker_port = int(base_worker_port)
        self.base_control_port = int(base_control_port)
        self.max_workers = max(1, min(32, int(max_workers)))
        self.startup_timeout_seconds = max(1.0, float(startup_timeout_seconds))
        self._lock = threading.RLock()
        # A map must stay in one CharacterServer process. A handoff that falls
        # back while its worker is still starting pins the map to the default
        # service for this server run, so later clients cannot split into the
        # worker after it becomes ready.
        self._routing_lock = threading.RLock()
        self._pinned_default_maps: set[str] = set()
        self._workers: dict[int, InstanceWorkerRecord] = {}
        self._map_to_port: dict[str, int] = {}
        self._client_to_port: dict[tuple[str, int], int] = {}
        self._next_port_offset = 0
        self._job_handle = None
        self._job_unavailable = False
        self._port_exhaustion_logged_at = 0.0
        self.callback_port = 32920
        self.callback_authkey = secrets.token_bytes(32)
        self._login_service = None
        self._fallback_service = None
        self._callback_listener = None
        self._callback_thread: threading.Thread | None = None
        self._callback_stop = threading.Event()
        self._monitor_stop = threading.Event()
        self._monitor_thread: threading.Thread | None = None
        self.dispatcher.stale_client_callback = self._release_stale_client
        self.dispatcher.tunnel_created_callback = self._register_tunnel

    def start_control(self, login_service, fallback_service=None) -> None:
        """Accept map-handoff requests from workers on loopback only."""

        if self._callback_thread is not None and self._callback_thread.is_alive():
            return
        from multiprocessing.connection import Listener

        listener = Listener(
            ("127.0.0.1", self.callback_port),
            family="AF_INET",
            authkey=self.callback_authkey,
        )
        listener._listener._socket.settimeout(0.5)
        self._login_service = login_service
        self._fallback_service = fallback_service
        self._callback_listener = listener
        self._callback_stop.clear()
        self._callback_thread = threading.Thread(
            target=self._serve_worker_callbacks,
            daemon=True,
            name="map-worker-handoffs",
        )
        self._callback_thread.start()
        self._monitor_stop.clear()
        self._monitor_thread = threading.Thread(
            target=self._monitor_workers,
            daemon=True,
            name="map-worker-monitor",
        )
        self._monitor_thread.start()

    def stop_control(self) -> None:
        self._stop_monitor()
        self._callback_stop.set()
        listener, self._callback_listener = self._callback_listener, None
        if listener is not None:
            try:
                listener.close()
            except OSError:
                pass
        if self._callback_thread is not None:
            self._callback_thread.join(timeout=1.0)
            self._callback_thread = None
        self._login_service = None
        self._fallback_service = None

    def route_player_to_map(self, client_addr: tuple[str, int], route) -> int | None:
        with self._routing_lock:
            return self._route_player_to_map(client_addr, route)

    def _route_player_to_map(
        self, client_addr: tuple[str, int], route
    ) -> int | None:
        """Arm the destination worker and steer its reconnect to that process.

        A missing/full worker pool returns ``None``. The caller can then leave
        this handoff on the default in-process character server.
        """

        map_id = str(getattr(route, "map_name", "") or "").strip()
        if not map_id:
            return None
        map_key = map_id.casefold()
        if self._fallback_has_map_session(map_id):
            with self._lock:
                self._pinned_default_maps.add(map_key)
        with self._lock:
            pinned_to_default = map_key in self._pinned_default_maps
        if map_key in self.excluded_maps or pinned_to_default:
            # Social presence and cross-map services still live in the main
            # process. A map that has already fallen back also stays here so
            # its players continue sharing one in-memory world.
            self.dispatcher.set_next_client_route(
                client_addr, self.dispatcher.default_worker_port,
            )
            if not bool(getattr(route, "login_handoff", False)):
                fallback = self._fallback_service
                arm_fallback = getattr(fallback, "arm_gameplay", None)
                if arm_fallback is not None:
                    arm_fallback(
                        str(client_addr[0]),
                        map_id,
                        getattr(route, "character", None),
                        getattr(route, "template_row_index", None),
                        getattr(route, "mount_ride", None),
                        getattr(route, "spawn_position", None),
                        prewarm=False,
                    )
                return self.dispatcher.default_worker_port
            _LOGGER.info(
                "map %s stays on default gameplay service UDP/%d",
                map_id, self.dispatcher.default_worker_port,
            )
            return self.dispatcher.default_worker_port
        record = self._get_ready_worker(map_id)
        if record is None:
            # This player will use the in-process CharacterServer. Keep every
            # later player for this map there too, even if prewarming finishes
            # before their handoff arrives.
            with self._lock:
                self._pinned_default_maps.add(map_key)
            self.dispatcher.set_next_client_route(
                client_addr, self.dispatcher.default_worker_port,
            )
            # A worker may still be starting from the earlier map-load
            # prewarm. Do not start one here: this map has already committed
            # to the default CharacterServer for this run.
            return None
        try:
            self._send_control(record, {
                "op": "arm",
                "client_ip": str(client_addr[0]),
                "map_name": map_id,
                "character": getattr(route, "character", None),
                "template_row_index": getattr(route, "template_row_index", None),
                "mount_ride": getattr(route, "mount_ride", None),
                "spawn_position": getattr(route, "spawn_position", None),
            }, timeout_seconds=1.0)
        except Exception as exc:
            _LOGGER.warning(
                "worker for %s could not be armed; using the default server: %s",
                map_id, exc,
            )
            self._remove_failed_worker(record)
            with self._lock:
                self._pinned_default_maps.add(map_key)
            self.dispatcher.set_next_client_route(
                client_addr, self.dispatcher.default_worker_port,
            )
            return None

        # Legacy direct routes normally live only on the login service. Once
        # redirected through the public dispatcher they need a matching route
        # on the in-process CharacterServer too, so a worker crash can fall
        # back without losing the character/map state. Standard login handoffs
        # already arm that route before reaching this point.
        if not bool(getattr(route, "login_handoff", False)):
            fallback = self._fallback_service
            arm_fallback = getattr(fallback, "arm_gameplay", None)
            if arm_fallback is not None:
                try:
                    arm_fallback(
                        str(client_addr[0]),
                        map_id,
                        getattr(route, "character", None),
                        getattr(route, "template_row_index", None),
                        getattr(route, "mount_ride", None),
                        getattr(route, "spawn_position", None),
                        prewarm=False,
                    )
                except Exception:
                    _LOGGER.exception(
                        "could not arm fallback route for direct map %s", map_id
                    )

        key = (str(client_addr[0]), int(client_addr[1]))
        with self._lock:
            previous_port = self._client_to_port.get(key)
            if previous_port != record.port:
                if previous_port is not None:
                    previous = self._workers.get(previous_port)
                    if previous is not None and previous.player_count > 0:
                        previous.player_count -= 1
                record.player_count += 1
            record.last_active = time.monotonic()
            self._client_to_port[key] = record.port
        self.dispatcher.set_client_route(key, record.port)
        _LOGGER.info(
            "routed %s to map %s worker on UDP/%d (PID %s)",
            key, map_id, record.port, record.process.pid,
        )
        return record.port

    def release_player(
        self, client_addr: tuple[str, int], map_id: str | None = None
    ) -> None:
        key = (str(client_addr[0]), int(client_addr[1]))
        self.dispatcher.remove_client_route(key)
        with self._lock:
            port = self._client_to_port.pop(key, None)
            record = self._workers.get(port) if port is not None else None
            if record is not None:
                record.player_count = max(0, record.player_count - 1)
                record.last_active = time.monotonic()

    def terminate_all(self) -> None:
        self._stop_monitor()
        with self._lock:
            records = tuple(self._workers.values())
            self._workers.clear()
            self._map_to_port.clear()
            self._client_to_port.clear()
        for record in records:
            if record.process.poll() is None:
                try:
                    self._send_control(
                        record, {"op": "shutdown"},
                        timeout_seconds=2.0,
                    )
                except Exception:
                    pass
        for record in records:
            process = record.process
            try:
                if process.poll() is None:
                    process.wait(timeout=10.0)
            except subprocess.TimeoutExpired:
                process.terminate()
                try:
                    process.wait(timeout=3.0)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait(timeout=2.0)
            finally:
                try:
                    record.log_file.close()
                except Exception:
                    pass

    def prewarm_map_worker(self, map_id: str) -> int | None:
        """Start a map worker in the background while the client loads its map."""

        map_key = str(map_id).strip().casefold()
        if self._fallback_has_map_session(map_id):
            with self._lock:
                self._pinned_default_maps.add(map_key)
        with self._lock:
            pinned_to_default = map_key in self._pinned_default_maps
        if map_key in self.excluded_maps or pinned_to_default:
            return None
        with self._lock:
            current_port = self._map_to_port.get(map_key)
            if current_port is not None:
                current = self._workers.get(current_port)
                if current is not None and current.process.poll() is None:
                    current.last_active = time.monotonic()
                    return current.port
                self._drop_worker_locked(current_port)
            self._prune_dead_workers_locked()
            if len(self._workers) >= self.max_workers:
                _LOGGER.warning(
                    "worker limit (%d) reached; map %s stays on the default server",
                    self.max_workers, map_id,
                )
                return None
            offset = self._allocate_offset_locked()
            if offset is None:
                return None
            record = self._spawn_worker_locked(map_id, offset)
            return record.port if record is not None else None

    def _get_ready_worker(self, map_id: str) -> InstanceWorkerRecord | None:
        map_key = map_id.casefold()
        with self._lock:
            current_port = self._map_to_port.get(map_key)
            current = self._workers.get(current_port) if current_port is not None else None
            if (
                current is None
                or current.process.poll() is not None
                or not current.ready
            ):
                return None
            current.last_active = time.monotonic()
            return current

    def _allocate_offset_locked(self) -> int | None:
        blocked: list[str] = []
        for _ in range(self.max_workers):
            offset = self._next_port_offset
            self._next_port_offset = (self._next_port_offset + 1) % self.max_workers
            port = self.base_worker_port + offset
            control_port = self.base_control_port + offset
            if port in self._workers:
                blocked.append(f"UDP/{port} owned by this run")
                continue
            available, reason = self._ports_available(port, control_port)
            if available:
                return offset
            blocked.append(reason)
        self._log_port_exhaustion(blocked)
        return None

    def _log_port_exhaustion(self, blocked: list[str]) -> None:
        """One line per stall in allocation, not one per candidate port."""

        now = time.monotonic()
        if now - self._port_exhaustion_logged_at < 30.0:
            return
        self._port_exhaustion_logged_at = now
        _LOGGER.warning(
            "no free map-worker port in UDP/%d-%d (TCP/%d-%d): %d/%d pair(s) "
            "busy, so this map stays on the default server. Another DSO "
            "server, or orphaned map workers from an earlier run, still own "
            "them. First blockers: %s",
            self.base_worker_port,
            self.base_worker_port + self.max_workers - 1,
            self.base_control_port,
            self.base_control_port + self.max_workers - 1,
            len(blocked), self.max_workers,
            "; ".join(blocked[:3]) or "unknown",
        )

    def _ports_available(
        self, worker_port: int, control_port: int
    ) -> tuple[bool, str]:
        """Avoid stale/orphan workers that still own a configured port."""

        sockets = []
        try:
            for sock_type, port, label in (
                (socket.SOCK_DGRAM, worker_port, "UDP"),
                (socket.SOCK_STREAM, control_port, "TCP"),
            ):
                probe = socket.socket(socket.AF_INET, sock_type)
                sockets.append(probe)
                try:
                    probe.bind(("127.0.0.1", int(port)))
                except OSError:
                    _LOGGER.debug(
                        "map worker %s/%d is already in use", label, port,
                    )
                    return False, f"{label}/{port} already bound"
            return True, ""
        finally:
            for probe in sockets:
                probe.close()

    def _adopt_into_kill_on_close_job(self, process) -> None:
        """Tie a child's lifetime to this process on Windows.

        ``CREATE_NEW_PROCESS_GROUP`` keeps the console's Ctrl+C away from map
        workers, but nothing killed them when the parent died: closing the
        terminal or a taskkill left every worker holding its UDP/TCP pair.
        A job object with KILL_ON_JOB_CLOSE closes that gap even for an
        abrupt exit; the worker's own ``--parent-pid`` check is the portable
        fallback.
        """

        if os.name != "nt" or self._job_unavailable:
            return
        try:
            handle = self._job_handle
            if handle is None:
                handle = self._create_kill_on_close_job()
                self._job_handle = handle
            import ctypes
            from ctypes import wintypes

            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            kernel32.AssignProcessToJobObject.argtypes = (
                wintypes.HANDLE, wintypes.HANDLE,
            )
            if not kernel32.AssignProcessToJobObject(
                handle, wintypes.HANDLE(int(process._handle)),
            ):
                raise ctypes.WinError(ctypes.get_last_error())
        except Exception as exc:
            self._job_unavailable = True
            _LOGGER.debug(
                "could not bind map workers to a kill-on-close job (%s); "
                "falling back to the worker's parent check", exc,
            )

    @staticmethod
    def _create_kill_on_close_job():
        import ctypes
        from ctypes import wintypes

        class _IoCounters(ctypes.Structure):
            _fields_ = [
                ("ReadOperationCount", ctypes.c_ulonglong),
                ("WriteOperationCount", ctypes.c_ulonglong),
                ("OtherOperationCount", ctypes.c_ulonglong),
                ("ReadTransferCount", ctypes.c_ulonglong),
                ("WriteTransferCount", ctypes.c_ulonglong),
                ("OtherTransferCount", ctypes.c_ulonglong),
            ]

        class _BasicLimits(ctypes.Structure):
            _fields_ = [
                ("PerProcessUserTimeLimit", ctypes.c_longlong),
                ("PerJobUserTimeLimit", ctypes.c_longlong),
                ("LimitFlags", wintypes.DWORD),
                ("MinimumWorkingSetSize", ctypes.c_size_t),
                ("MaximumWorkingSetSize", ctypes.c_size_t),
                ("ActiveProcessLimit", wintypes.DWORD),
                ("Affinity", ctypes.c_size_t),
                ("PriorityClass", wintypes.DWORD),
                ("SchedulingClass", wintypes.DWORD),
            ]

        class _ExtendedLimits(ctypes.Structure):
            _fields_ = [
                ("BasicLimitInformation", _BasicLimits),
                ("IoInfo", _IoCounters),
                ("ProcessMemoryLimit", ctypes.c_size_t),
                ("JobMemoryLimit", ctypes.c_size_t),
                ("PeakProcessMemoryUsed", ctypes.c_size_t),
                ("PeakJobMemoryUsed", ctypes.c_size_t),
            ]

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.CreateJobObjectW.restype = wintypes.HANDLE
        kernel32.CreateJobObjectW.argtypes = (wintypes.LPVOID, wintypes.LPCWSTR)
        kernel32.SetInformationJobObject.argtypes = (
            wintypes.HANDLE, ctypes.c_int, wintypes.LPVOID, wintypes.DWORD,
        )
        job = kernel32.CreateJobObjectW(None, None)
        if not job:
            raise ctypes.WinError(ctypes.get_last_error())
        limits = _ExtendedLimits()
        limits.BasicLimitInformation.LimitFlags = 0x00002000  # KILL_ON_JOB_CLOSE
        if not kernel32.SetInformationJobObject(
            job, 9, ctypes.byref(limits), ctypes.sizeof(limits),  # Extended
        ):
            raise ctypes.WinError(ctypes.get_last_error())
        return job

    def _fallback_has_map_session(self, map_id: str) -> bool:
        fallback = self._fallback_service
        if fallback is None:
            return False
        snapshot = getattr(fallback, "session_snapshot", None)
        sessions = snapshot() if callable(snapshot) else tuple(
            getattr(fallback, "sessions", {}).values()
        )
        wanted = str(map_id).casefold()
        for session in sessions:
            if (
                getattr(session, "connected", False)
                and getattr(session, "gameplay_mode", False)
                and not getattr(session, "gameplay_presence_departed", False)
                and str(getattr(session, "gameplay_map", "") or "").casefold()
                == wanted
            ):
                return True
        return False

    def _spawn_worker_locked(
        self, map_id: str, offset: int
    ) -> InstanceWorkerRecord | None:
        worker_port = self.base_worker_port + offset
        control_port = self.base_control_port + offset
        authkey = secrets.token_bytes(32)
        log_dir = self.project_root / "data" / "logs"
        log_dir.mkdir(parents=True, exist_ok=True)
        log_file = (log_dir / f"map-worker-{worker_port}.log").open("ab")
        command = [
            sys.executable, "-u", str(self.worker_script),
            "--host", "127.0.0.1",
            "--port", str(worker_port),
            "--map-id", map_id,
            "--control-port", str(control_port),
            "--control-authkey", authkey.hex(),
            "--parent-control-port", str(self.callback_port),
            "--parent-control-authkey", self.callback_authkey.hex(),
            "--player-db", str(self.player_database_file),
            "--social-db", str(self.social_state_file),
            "--static-db", str(self.static_database_file),
            "--public-host", self.public_host,
            "--require-login", "1" if self.require_login else "0",
            "--server-clock-origin-ns", str(self.server_clock_origin_ns),
            "--parent-pid", str(os.getpid()),
        ]
        if self.account_registry_file is not None:
            command.extend(("--account-registry", str(self.account_registry_file)))
        creationflags = 0
        if os.name == "nt":
            creationflags = (
                getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
                | getattr(subprocess, "CREATE_NO_WINDOW", 0)
            )
        try:
            process = subprocess.Popen(
                command,
                cwd=self.project_root,
                stdin=subprocess.DEVNULL,
                stdout=log_file,
                stderr=subprocess.STDOUT,
                creationflags=creationflags,
            )
        except Exception:
            log_file.close()
            _LOGGER.exception("could not start map worker for %s", map_id)
            return None
        self._adopt_into_kill_on_close_job(process)
        record = InstanceWorkerRecord(
            map_id=map_id,
            port=worker_port,
            control_port=control_port,
            authkey=authkey,
            process=process,
            log_file=log_file,
            created_at=time.monotonic(),
            last_active=time.monotonic(),
        )
        self._workers[worker_port] = record
        self._map_to_port[map_id.casefold()] = worker_port
        _LOGGER.info(
            "launching map worker %s on UDP/%d (PID %s)",
            map_id, worker_port, process.pid,
        )
        threading.Thread(
            target=self._wait_for_worker_ready,
            args=(record,),
            daemon=True,
            name=f"map-worker-ready-{worker_port}",
        ).start()
        return record

    def _wait_for_worker_ready(self, record: InstanceWorkerRecord) -> None:
        try:
            self._send_control(record, {"op": "ready"})
        except Exception as exc:
            _LOGGER.warning(
                "map worker startup failed for %s (PID %s): %s",
                record.map_id, record.process.pid, exc,
            )
            with self._lock:
                is_current = self._workers.get(record.port) is record
                if is_current:
                    self._drop_worker_locked(record.port)
            if is_current:
                self._stop_record(record)
            return
        with self._lock:
            if self._workers.get(record.port) is not record:
                return
            record.ready = True
        _LOGGER.info(
            "map worker %s is ready on UDP/%d (PID %s)",
            record.map_id, record.port, record.process.pid,
        )

    def _send_control(
        self,
        record: InstanceWorkerRecord,
        payload: dict,
        *,
        timeout_seconds: float | None = None,
    ):
        from multiprocessing.connection import Client

        deadline = time.monotonic() + (
            self.startup_timeout_seconds
            if timeout_seconds is None else max(0.1, float(timeout_seconds))
        )
        last_error = None
        while time.monotonic() < deadline:
            if record.process.poll() is not None:
                raise RuntimeError(
                    f"worker exited with code {record.process.returncode}"
                )
            connection = None
            try:
                connection = Client(
                    ("127.0.0.1", record.control_port),
                    family="AF_INET",
                    authkey=record.authkey,
                )
                connection.send(payload)
                response = connection.recv()
                if not isinstance(response, dict) or not response.get("ok"):
                    raise RuntimeError(
                        str(response.get("error", "invalid worker response"))
                        if isinstance(response, dict) else "invalid worker response"
                    )
                return response
            except (OSError, EOFError, ConnectionError, RuntimeError) as exc:
                last_error = exc
                if isinstance(exc, RuntimeError) and connection is not None:
                    break
                time.sleep(0.1)
            finally:
                if connection is not None:
                    try:
                        connection.close()
                    except OSError:
                        pass
        raise RuntimeError(f"worker control request failed: {last_error}")

    def live_character_snapshot(self) -> dict[int, str | None]:
        """Return live characters hosted by child map workers.

        A failed query to a worker that currently owns client tunnels is an
        error: callers must not mistake those characters for offline saves.
        """
        with self._lock:
            records = tuple(
                record for record in self._workers.values()
                if record.ready and record.process.poll() is None
            )
        result: dict[int, str | None] = {}
        for record in records:
            try:
                response = self._send_control(
                    record, {"op": "admin_snapshot"}, timeout_seconds=2.0,
                )
            except RuntimeError as exc:
                if record.player_count > 0:
                    raise ValueError(
                        "could not inspect an active map worker; retry shortly"
                    ) from exc
                continue
            for entry in response.get("characters", ()):
                try:
                    character_id = int(entry["character_id"])
                except (KeyError, TypeError, ValueError):
                    continue
                result[character_id] = entry.get("map_id")
        return result

    def admin_quest_action(self, character_id: int, action: str, payload: dict):
        """Run one allow-listed live quest action on its owning map worker."""
        if action not in {
            "complete_active", "complete_ammon_pw", "complete_main_quests",
            "replay_quest", "undo_main_quests",
        }:
            raise ValueError("unknown live quest action")
        with self._lock:
            records = tuple(
                record for record in self._workers.values()
                if record.ready and record.process.poll() is None
            )
        for record in records:
            try:
                response = self._send_control(record, {
                    "op": "admin_quest_action",
                    "character_id": int(character_id),
                    "action": action,
                    "payload": payload,
                }, timeout_seconds=30.0)
            except RuntimeError as exc:
                if record.player_count > 0:
                    raise ValueError(
                        "could not reach the character's map worker; retry shortly"
                    ) from exc
                continue
            if not response.get("found"):
                continue
            if response.get("action_error"):
                raise ValueError(str(response["action_error"]))
            if not response.get("ready"):
                raise ValueError(
                    "character is changing maps or initializing; try again shortly"
                )
            return response.get("result")
        return None

    def _serve_worker_callbacks(self) -> None:
        listener = self._callback_listener
        if listener is None:
            return
        while not self._callback_stop.is_set():
            connection = None
            try:
                connection = listener.accept()
                request = connection.recv()
                if not isinstance(request, dict) or request.get("op") != "arm_login_handoff":
                    response = {"ok": False, "error": "unknown operation"}
                else:
                    service = self._login_service
                    if service is None:
                        response = {"ok": False, "error": "login service unavailable"}
                    else:
                        fallback = self._fallback_service
                        if fallback is not None:
                            fallback.arm_gameplay(
                                str(request["client_ip"]),
                                str(request["map_name"]),
                                request.get("character"),
                                request.get("template_row_index"),
                                request.get("mount_ride"),
                                request.get("spawn_position"),
                                prewarm=False,
                            )
                        service.arm_gameplay_handoff(
                            str(request["client_ip"]),
                            str(request["map_name"]),
                            request.get("character"),
                            request.get("template_row_index"),
                            request.get("mount_ride"),
                            request.get("spawn_position"),
                        )
                        response = {"ok": True}
                connection.send(response)
            except (TimeoutError, OSError):
                continue
            except Exception as exc:
                _LOGGER.exception("worker handoff callback failed")
                if connection is not None:
                    try:
                        connection.send({
                            "ok": False,
                            "error": f"{type(exc).__name__}: {exc}",
                        })
                    except Exception:
                        pass
            finally:
                if connection is not None:
                    try:
                        connection.close()
                    except OSError:
                        pass

    def _monitor_workers(self) -> None:
        while not self._monitor_stop.wait(0.5):
            with self._lock:
                dead = tuple(
                    (port, record)
                    for port, record in self._workers.items()
                    if record.process.poll() is not None
                )
                for port, _record in dead:
                    self._drop_worker_locked(port)
            for port, record in dead:
                affected = self.dispatcher.reroute_worker(port)
                _LOGGER.error(
                    "map worker %s (PID %s) exited with code %s; "
                    "rerouted %d client tunnel(s) to the default service",
                    record.map_id, record.process.pid,
                    record.process.returncode, len(affected),
                )
                try:
                    record.log_file.close()
                except Exception:
                    pass

    def _stop_monitor(self) -> None:
        self._monitor_stop.set()
        if self._monitor_thread is not None:
            self._monitor_thread.join(timeout=1.0)
            self._monitor_thread = None

    def _remove_failed_worker(self, record: InstanceWorkerRecord) -> None:
        with self._lock:
            self._drop_worker_locked(record.port)
        self._stop_record(record)

    def _drop_worker_locked(self, port: int) -> None:
        record = self._workers.pop(int(port), None)
        if record is not None:
            self._map_to_port.pop(record.map_id.casefold(), None)
            for client_addr, worker_port in tuple(self._client_to_port.items()):
                if worker_port == record.port:
                    self._client_to_port.pop(client_addr, None)

    def _prune_dead_workers_locked(self) -> None:
        for port, record in tuple(self._workers.items()):
            if record.process.poll() is not None:
                _LOGGER.warning(
                    "map worker %s (PID %s) exited with code %s",
                    record.map_id, record.process.pid, record.process.returncode,
                )
                self._drop_worker_locked(port)
                try:
                    record.log_file.close()
                except Exception:
                    pass

    def _register_tunnel(
        self,
        client_addr: tuple[str, int],
        tunnel_port: int,
        worker_port: int,
    ) -> None:
        if int(worker_port) == self.dispatcher.default_worker_port:
            return
        with self._lock:
            record = self._workers.get(int(worker_port))
        if record is None or record.process.poll() is not None:
            self.dispatcher.set_client_route(
                client_addr, self.dispatcher.default_worker_port
            )
            return
        try:
            self._send_control(record, {
                "op": "register_tunnel",
                "tunnel_port": int(tunnel_port),
                "client_ip": str(client_addr[0]),
                "client_port": int(client_addr[1]),
            }, timeout_seconds=3.0)
        except Exception as exc:
            _LOGGER.warning(
                "could not register tunnel for %s with worker %s; "
                "using the default server: %s",
                client_addr, record.map_id, exc,
            )
            self.dispatcher.set_client_route(
                client_addr, self.dispatcher.default_worker_port
            )

    def _release_stale_client(
        self,
        client_addr: tuple[str, int],
        tunnel_port: int,
        worker_port: int,
    ) -> None:
        key = (str(client_addr[0]), int(client_addr[1]))
        with self._lock:
            port = self._client_to_port.pop(key, None)
            record = self._workers.get(port) if port is not None else None
            tunnel_record = self._workers.get(int(worker_port))
            if record is not None:
                record.player_count = max(0, record.player_count - 1)
                record.last_active = time.monotonic()
        if tunnel_record is not None and tunnel_record.process.poll() is None:
            try:
                self._send_control(tunnel_record, {
                    "op": "unregister_tunnel",
                    "tunnel_port": int(tunnel_port),
                }, timeout_seconds=0.5)
            except Exception:
                pass

    @staticmethod
    def _stop_record(record: InstanceWorkerRecord) -> None:
        try:
            if record.process.poll() is None:
                record.process.terminate()
                try:
                    record.process.wait(timeout=3.0)
                except subprocess.TimeoutExpired:
                    record.process.kill()
                    record.process.wait(timeout=2.0)
        finally:
            try:
                record.log_file.close()
            except Exception:
                pass
