"""Standalone per-map CharacterServer worker used by optional MP mode."""

from __future__ import annotations

import argparse
import importlib.util
import os
import signal
import sys
import threading
import time
import traceback
from multiprocessing.connection import Client, Listener
from pathlib import Path


def _load_local_package() -> None:
    """Make ``dso_server.*`` imports work when launched from this checkout."""

    if "dso_server" in sys.modules:
        return
    root = Path(__file__).resolve().parent
    spec = importlib.util.spec_from_file_location(
        "dso_server",
        root / "__init__.py",
        submodule_search_locations=[str(root)],
    )
    if spec is None or spec.loader is None:
        raise RuntimeError(f"could not load local server package from {root}")
    package = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = package
    spec.loader.exec_module(package)


def _parse_args():
    parser = argparse.ArgumentParser(description="DSO gameplay map worker")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, required=True)
    parser.add_argument("--map-id", required=True)
    parser.add_argument("--control-port", type=int, required=True)
    parser.add_argument("--control-authkey", required=True)
    parser.add_argument("--parent-control-port", type=int, required=True)
    parser.add_argument("--parent-control-authkey", required=True)
    parser.add_argument("--player-db", required=True)
    parser.add_argument("--social-db", required=True)
    parser.add_argument("--static-db", required=True)
    parser.add_argument("--account-registry")
    parser.add_argument("--public-host", default="127.0.0.1")
    parser.add_argument("--require-login", choices=("0", "1"), default="0")
    parser.add_argument("--server-clock-origin-ns", type=int, required=True)
    parser.add_argument(
        "--parent-pid", type=int, default=0,
        help="server process that owns this worker; exit when it disappears",
    )
    return parser.parse_args()


def _parent_gone(parent_pid: int) -> bool:
    """Report whether the owning server process has exited.

    Workers are launched in their own process group so a console Ctrl+C in the
    parent does not reach them; without this check a parent that is killed
    (window closed, taskkill, crash) leaves the worker holding UDP/219xx and
    TCP/329xx forever. Enough of those accumulate and the whole worker port
    range looks "already in use", which silently disables multi-process mode.
    """

    if parent_pid <= 0:
        return False
    if os.name != "nt":
        try:
            os.kill(parent_pid, 0)
        except ProcessLookupError:
            return True
        except PermissionError:
            return False
        return False
    import ctypes
    from ctypes import wintypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
    kernel32.CloseHandle.argtypes = (wintypes.HANDLE,)
    kernel32.WaitForSingleObject.argtypes = (wintypes.HANDLE, wintypes.DWORD)
    synchronize = 0x00100000
    handle = kernel32.OpenProcess(synchronize, False, int(parent_pid))
    if not handle:
        error = ctypes.get_last_error()
        # 87 (invalid parameter) means no such process; 5 (access denied)
        # means it exists but is not ours to open.
        return error == 87
    try:
        return kernel32.WaitForSingleObject(handle, 0) == 0
    finally:
        kernel32.CloseHandle(handle)


def _watch_parent(parent_pid: int, stop_event, pid: int) -> None:
    """Shut this worker down as soon as the owning server is gone."""

    while not stop_event.wait(1.0):
        if _parent_gone(parent_pid):
            print(
                f"[MapWorker PID {pid}] parent {parent_pid} exited; "
                "releasing this worker's ports"
            )
            stop_event.set()
            return


class WorkerLoginRouter:
    """Bridge a worker's map handoffs into the parent login service."""

    port = 2190

    def __init__(self, control_port: int, authkey: bytes) -> None:
        self.control_address = ("127.0.0.1", int(control_port))
        self.authkey = bytes(authkey)

    def arm_gameplay_handoff(
        self, client_ip, map_name, character=None, template_row_index=None,
        mount_ride=None, spawn_position=None,
    ):
        deadline = time.monotonic() + 5.0
        last_error = None
        while time.monotonic() < deadline:
            connection = None
            try:
                connection = Client(
                    self.control_address,
                    family="AF_INET",
                    authkey=self.authkey,
                )
                connection.send({
                    "op": "arm_login_handoff",
                    "client_ip": str(client_ip),
                    "map_name": str(map_name),
                    "character": character,
                    "template_row_index": template_row_index,
                    "mount_ride": mount_ride,
                    "spawn_position": spawn_position,
                })
                response = connection.recv()
                if isinstance(response, dict) and response.get("ok"):
                    return response
                raise RuntimeError(
                    str(response.get("error", "login handoff rejected"))
                    if isinstance(response, dict) else "invalid login response"
                )
            except (OSError, EOFError, ConnectionError) as exc:
                last_error = exc
                time.sleep(0.05)
            finally:
                if connection is not None:
                    try:
                        connection.close()
                    except OSError:
                        pass
        raise RuntimeError(
            f"could not arm map handoff on login service: {last_error}"
        )

    arm_gameplay = arm_gameplay_handoff


def main() -> int:
    args = _parse_args()
    os.environ["DSO_SERVER_CLOCK_ORIGIN_NS"] = str(
        args.server_clock_origin_ns
    )
    _load_local_package()

    from dso_server.paths import DEFAULT_QUESTS_PATH
    from dso_server.runtime.context import (
        CHEST_CONTENTS_MAP_PATH,
        EVENT_SCHEDULE_PATH,
        AccountStateStore,
        SocialStateStore,
    )
    from dso_server.runtime.content_warmup import (
        warm_content_catalogs_in_background,
    )
    from dso_server.runtime.resident_content import install as install_resident_content
    from dso_server.runtime.timer_resolution import raise_timer_resolution

    # This process advances the same 25 Hz game clock as the main server; the
    # Windows wait period therefore has to be raised in each child process.
    raise_timer_resolution()
    install_resident_content(
        args.static_db,
        extra_files=(
            DEFAULT_QUESTS_PATH, EVENT_SCHEDULE_PATH, CHEST_CONTENTS_MAP_PATH,
        ),
    )

    from dso_server.persistence.account_registry import AccountRegistry
    from dso_server.protocol.character_generation import CHARACTER_ALTERATION_FIELDS
    from dso_server.services.character_server import CharacterServer
    from dso_server.app import PeriodicAccountSaver
    from dso_server.runtime.context import ACCOUNT_STATE_SAVE_INTERVAL_SECONDS

    pid = os.getpid()
    print(
        f"[MapWorker PID {pid}] starting {args.map_id} on "
        f"{args.host}:{args.port}"
    )
    account_store = AccountStateStore(
        args.player_db, static_database_path=args.static_db,
    )
    social_store = SocialStateStore(args.social_db)
    registry = (
        AccountRegistry(args.account_registry)
        if args.account_registry else None
    )
    account_store.account_registry = registry
    server = CharacterServer(
        host=args.host,
        port=args.port,
        account_store=account_store,
        social_store=social_store,
        static_database=args.static_db,
    )
    server.gameplay_router = WorkerLoginRouter(
        args.parent_control_port,
        bytes.fromhex(args.parent_control_authkey),
    )
    server.advertised_host = args.public_host
    server.account_registry = registry
    server.require_account_identity = (
        args.require_login == "1" and registry is not None
    )
    if server.require_account_identity:
        server.connection_filter = registry.authorized_ip
    client_addresses: dict[int, tuple[str, int]] = {}
    client_addresses_lock = threading.Lock()

    def resolve_client_address(transport_addr):
        with client_addresses_lock:
            return client_addresses.get(
                int(transport_addr[1]), transport_addr
            )

    server.client_address_resolver = resolve_client_address

    stop_event = threading.Event()
    control_listener = None

    def stop_from_signal(_signum, _frame):
        stop_event.set()

    def control_loop():
        nonlocal control_listener
        try:
            control_listener = Listener(
                ("127.0.0.1", args.control_port),
                family="AF_INET",
                authkey=bytes.fromhex(args.control_authkey),
            )
            # Listener.accept is blocking by default; a bounded wait lets the
            # loop release the socket promptly during normal worker shutdown.
            control_listener._listener._socket.settimeout(0.5)
        except Exception:
            traceback.print_exc()
            stop_event.set()
            return
        while not stop_event.is_set():
            connection = None
            try:
                connection = control_listener.accept()
                request = connection.recv()
                operation = request.get("op") if isinstance(request, dict) else None
                if operation == "ready":
                    response = {"ok": True}
                elif operation == "arm":
                    character = request.get("character")
                    if character is not None:
                        # A resident worker may have loaded the roster before
                        # the character was edited in the parent process.
                        with server.character_roster_lock:
                            for entry in server.character_selection.characters:
                                if entry.character_id == character.character_id:
                                    for field in CHARACTER_ALTERATION_FIELDS:
                                        setattr(entry, field, getattr(character, field))
                                    break
                    server.arm_gameplay(
                        str(request["client_ip"]),
                        str(request["map_name"]),
                        character,
                        request.get("template_row_index"),
                        request.get("mount_ride"),
                        request.get("spawn_position"),
                    )
                    response = {"ok": True}
                elif operation == "register_tunnel":
                    with client_addresses_lock:
                        client_addresses[int(request["tunnel_port"])] = (
                            str(request["client_ip"]),
                            int(request["client_port"]),
                        )
                    response = {"ok": True}
                elif operation == "unregister_tunnel":
                    with client_addresses_lock:
                        client_addresses.pop(int(request["tunnel_port"]), None)
                    response = {"ok": True}
                elif operation == "admin_snapshot":
                    from dso_server.services.admin_live import ready

                    characters = []
                    for session in server.session_snapshot():
                        with session.flow_lock:
                            character = session.gameplay_character
                            if (not session.connected or not session.gameplay_mode
                                    or character is None or session.gameplay_presence_departed
                                    or getattr(session, "retired", False)):
                                continue
                            character_id = int(character.character_id)
                            map_id = session.gameplay_map
                            is_ready = ready(session, character_id)
                        characters.append({
                            "character_id": character_id,
                            "map_id": map_id,
                            "ready": bool(is_ready and server.is_session_current(session)),
                        })
                    response = {"ok": True, "characters": characters}
                elif operation == "admin_quest_action":
                    from dso_server.services.admin_live import ready
                    from dso_server.services.admin_quest_actions import (
                        complete_active_quests_locked,
                        complete_ammon_parallel_world_quests_locked,
                        complete_main_quests_locked,
                        replay_completed_quest_locked,
                        undo_main_quests_locked,
                    )

                    try:
                        character_id = int(request["character_id"])
                        action = request.get("action")
                        payload = request.get("payload")
                        if action not in {
                            "complete_active", "complete_ammon_pw",
                            "complete_main_quests", "replay_quest",
                            "undo_main_quests",
                        }:
                            raise ValueError("unknown live quest action")
                        if not isinstance(payload, dict):
                            raise ValueError("invalid live quest action")
                    except (KeyError, TypeError, ValueError) as exc:
                        response = {"ok": False, "error": str(exc)}
                    else:
                        target = None
                        for session in server.session_snapshot():
                            with session.flow_lock:
                                character = session.gameplay_character
                                matches = (
                                    character is not None
                                    and int(character.character_id) == character_id
                                    and session.connected and session.gameplay_mode
                                    and not session.gameplay_presence_departed
                                    and not getattr(session, "retired", False)
                                )
                            if matches:
                                target = session
                                break
                        if target is None:
                            response = {"ok": True, "found": False}
                        elif not server.is_session_current(target):
                            response = {
                                "ok": True, "found": True, "ready": False,
                            }
                        else:
                            try:
                                with target.gameplay_mutation_lock:
                                    with target.flow_lock:
                                        is_ready = ready(target, character_id)
                                    if not is_ready or not server.is_session_current(target):
                                        response = {
                                            "ok": True, "found": True, "ready": False,
                                        }
                                    else:
                                        if action == "complete_active":
                                            result = complete_active_quests_locked(
                                                server, target, character_id,
                                            )
                                        elif action == "replay_quest":
                                            result = replay_completed_quest_locked(
                                                server, target, character_id,
                                                payload.get("quest_id"),
                                            )
                                        elif action == "complete_main_quests":
                                            result = complete_main_quests_locked(
                                                server, target, character_id,
                                                payload.get("quest_ids"),
                                                payload.get("stamp"),
                                            )
                                        elif action == "undo_main_quests":
                                            result = undo_main_quests_locked(
                                                server, target, character_id,
                                                payload.get("quest_ids"),
                                            )
                                        else:
                                            result = complete_ammon_parallel_world_quests_locked(
                                                server, target, character_id,
                                                payload.get("quest_ids"),
                                                payload.get("stamp"),
                                            )
                                        response = {
                                            "ok": True, "found": True,
                                            "ready": True, "result": result,
                                        }
                            except ValueError as exc:
                                response = {
                                    "ok": True, "found": True,
                                    "ready": True, "action_error": str(exc),
                                }
                elif operation == "shutdown":
                    response = {"ok": True}
                    stop_event.set()
                else:
                    response = {"ok": False, "error": "unknown operation"}
                connection.send(response)
            except (TimeoutError, OSError):
                continue
            except Exception as exc:
                response = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
                if connection is not None:
                    try:
                        connection.send(response)
                    except Exception:
                        pass
            finally:
                if connection is not None:
                    try:
                        connection.close()
                    except OSError:
                        pass

    signal.signal(signal.SIGINT, stop_from_signal)
    signal.signal(signal.SIGTERM, stop_from_signal)
    control_thread = threading.Thread(
        target=control_loop,
        name=f"map-worker-control-{args.port}",
        daemon=True,
    )
    saver = PeriodicAccountSaver(
        account_store, (server,), ACCOUNT_STATE_SAVE_INTERVAL_SECONDS,
    )
    try:
        server.start()
        saver.start()
        control_thread.start()
        # The worker now answers the parent's ready handshake, so warming the
        # shared catalogs here cannot delay it. Do it before any player is
        # routed in: a cold first map entry paid 345-395 ms of catalog
        # parsing on the receive thread, holding gameplay_mutation_lock.
        warm_content_catalogs_in_background(
            args.static_db, name=f"map-worker-warmup-{args.port}",
        )
        if args.parent_pid > 0:
            threading.Thread(
                target=_watch_parent,
                args=(args.parent_pid, stop_event, pid),
                name=f"map-worker-parent-watch-{args.port}",
                daemon=True,
            ).start()
        print(
            f"[MapWorker PID {pid}] ready for {args.map_id}; "
            f"game tick 25 Hz"
        )
        while not stop_event.wait(0.5):
            if not control_thread.is_alive():
                break
    except Exception as exc:
        print(f"[MapWorker PID {pid}] failed: {type(exc).__name__}: {exc}")
        traceback.print_exc()
        return 1
    finally:
        stop_event.set()
        saver.stop()
        try:
            server.stop()
        except Exception:
            traceback.print_exc()
        try:
            social_store.close()
        except Exception:
            traceback.print_exc()
        if control_listener is not None:
            try:
                control_listener.close()
            except OSError:
                pass
        try:
            account_store.close()
        except Exception:
            traceback.print_exc()
        if registry is not None:
            try:
                registry.close()
            except Exception:
                traceback.print_exc()
        print(f"[MapWorker PID {pid}] stopped")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
