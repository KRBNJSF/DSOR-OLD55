"""Loopback UDP front door for optional per-map worker processes."""

from __future__ import annotations

import logging
import os
import select
import socket
import threading
import time


_LOGGER = logging.getLogger("dso_server.udp_dispatcher")


class ClientTunnel:
    """One stable local UDP endpoint for a client connection."""

    __slots__ = (
        "client_addr", "tunnel_sock", "worker_port", "last_active",
        "local_port",
    )

    def __init__(self, client_addr: tuple[str, int], worker_port: int) -> None:
        self.client_addr = client_addr
        self.worker_port = int(worker_port)
        self.last_active = time.monotonic()
        self.tunnel_sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.tunnel_sock.bind(("127.0.0.1", 0))
        self.tunnel_sock.setblocking(False)
        self.local_port = int(self.tunnel_sock.getsockname()[1])

    def close(self) -> None:
        try:
            self.tunnel_sock.close()
        except OSError:
            pass


class UdpDispatcher:
    """Keep the public gameplay port while steering clients to local workers."""

    def __init__(
        self,
        public_host: str,
        public_port: int,
        default_worker_port: int,
        *,
        idle_timeout_seconds: float = 120.0,
    ) -> None:
        self.public_host = public_host
        self.public_port = int(public_port)
        self.default_worker_port = int(default_worker_port)
        self.idle_timeout_seconds = max(1.0, float(idle_timeout_seconds))
        self._public_sock: socket.socket | None = None
        self._tunnels: dict[tuple[str, int], ClientTunnel] = {}
        self._tunnel_by_fileno: dict[int, ClientTunnel] = {}
        self._tunnel_by_local_port: dict[int, ClientTunnel] = {}
        self._route_overrides: dict[tuple[str, int], int] = {}
        self._route_overrides_by_ip: dict[str, int] = {}
        self._next_ip_routes: dict[str, int] = {}
        self._lock = threading.Lock()
        self._stop_event = threading.Event()
        self._worker_thread: threading.Thread | None = None
        self.stale_client_callback = None
        self.tunnel_created_callback = None

    def get_real_client_addr(
        self, transport_addr: tuple[str, int]
    ) -> tuple[str, int]:
        """Resolve a worker's local tunnel endpoint to the public client."""

        with self._lock:
            tunnel = self._tunnel_by_local_port.get(int(transport_addr[1]))
            if tunnel is not None:
                return tunnel.client_addr
        return transport_addr

    def set_client_route(
        self, client_addr: tuple[str, int], target_worker_port: int
    ) -> None:
        """Steer this endpoint to a worker, with IP fallback when unambiguous."""

        key = (str(client_addr[0]), int(client_addr[1]))
        target = int(target_worker_port)
        with self._lock:
            self._route_overrides[key] = target
            self._refresh_ip_route_locked(key[0])
            tunnel = self._tunnels.get(key)
            if tunnel is not None:
                tunnel.worker_port = target

    def remove_client_route(self, client_addr: tuple[str, int]) -> None:
        key = (str(client_addr[0]), int(client_addr[1]))
        with self._lock:
            self._route_overrides.pop(key, None)
            self._refresh_ip_route_locked(key[0])
            tunnel = self._tunnels.get(key)
            if tunnel is not None:
                tunnel.worker_port = self.default_worker_port

    def set_next_client_route(
        self, client_addr: tuple[str, int], target_worker_port: int,
    ) -> None:
        """Route this client through the next gameplay socket handoff."""

        client_ip = str(client_addr[0])
        client_key = (client_ip, int(client_addr[1]))
        target = int(target_worker_port)
        with self._lock:
            # Login and gameplay use separate sockets. If the gameplay tunnel
            # already has the login endpoint's address, retarget it directly;
            # otherwise carry the route across the reconnect by IP.
            if client_key in self._tunnels:
                self._next_ip_routes.pop(client_ip, None)
            else:
                self._next_ip_routes[client_ip] = target
            for tunnel in self._tunnels.values():
                if tunnel.client_addr[0] == client_ip:
                    tunnel.worker_port = target

    def reroute_worker(
        self, failed_worker_port: int, target_worker_port: int | None = None
    ) -> tuple[tuple[str, int], ...]:
        """Move active tunnels off a worker that has exited."""

        failed_worker_port = int(failed_worker_port)
        target = int(
            self.default_worker_port
            if target_worker_port is None else target_worker_port
        )
        with self._lock:
            affected = {
                addr for addr, port in self._route_overrides.items()
                if port == failed_worker_port
            }
            for addr in affected:
                self._route_overrides[addr] = target
                tunnel = self._tunnels.get(addr)
                if tunnel is not None:
                    tunnel.worker_port = target
            for addr, tunnel in self._tunnels.items():
                if tunnel.worker_port == failed_worker_port:
                    tunnel.worker_port = target
                    affected.add(addr)
            for client_ip in {addr[0] for addr in affected}:
                self._refresh_ip_route_locked(client_ip)
            return tuple(affected)

    def _refresh_ip_route_locked(self, client_ip: str) -> None:
        ports = {
            port for (ip, _source_port), port in self._route_overrides.items()
            if ip == client_ip
        }
        if len(ports) == 1:
            self._route_overrides_by_ip[client_ip] = next(iter(ports))
        else:
            self._route_overrides_by_ip.pop(client_ip, None)

    def start(self) -> None:
        if self._public_sock is not None:
            raise RuntimeError("UDP dispatcher is already running")
        self._stop_event.clear()
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        address_option = (
            socket.SO_EXCLUSIVEADDRUSE if os.name == "nt"
            else socket.SO_REUSEADDR
        )
        sock.setsockopt(socket.SOL_SOCKET, address_option, 1)
        for option in (socket.SO_RCVBUF, socket.SO_SNDBUF):
            try:
                sock.setsockopt(socket.SOL_SOCKET, option, 1 << 20)
            except OSError:
                pass
        try:
            sock.bind((self.public_host, self.public_port))
        except OSError:
            sock.close()
            raise
        sock.setblocking(False)
        self._public_sock = sock
        self._worker_thread = threading.Thread(
            target=self._run_loop,
            daemon=True,
            name=f"udp-dispatcher-{self.public_port}",
        )
        self._worker_thread.start()
        _LOGGER.info(
            "listening on %s:%d; default worker is 127.0.0.1:%d",
            self.public_host, self.public_port, self.default_worker_port,
        )

    def stop(self) -> None:
        self._stop_event.set()
        sock, self._public_sock = self._public_sock, None
        if sock is not None:
            try:
                sock.close()
            except OSError:
                pass
        if self._worker_thread is not None:
            self._worker_thread.join(timeout=1.0)
            self._worker_thread = None
        with self._lock:
            for tunnel in self._tunnels.values():
                tunnel.close()
            self._tunnels.clear()
            self._tunnel_by_fileno.clear()
            self._tunnel_by_local_port.clear()

    def _get_or_create_tunnel(
        self, client_addr: tuple[str, int]
    ) -> ClientTunnel:
        tunnel = self._tunnels.get(client_addr)
        if tunnel is None:
            worker_port = self._next_ip_routes.pop(client_addr[0], None)
            if worker_port is None:
                worker_port = self._route_overrides.get(
                    client_addr,
                    self._route_overrides_by_ip.get(
                        client_addr[0], self.default_worker_port
                    ),
                )
            tunnel = ClientTunnel(client_addr, worker_port)
            self._tunnels[client_addr] = tunnel
            self._tunnel_by_fileno[tunnel.tunnel_sock.fileno()] = tunnel
            self._tunnel_by_local_port[tunnel.local_port] = tunnel
        return tunnel

    def _cleanup_stale_tunnels(self, now: float):
        stale = tuple(
            (addr, tunnel.local_port, tunnel.worker_port)
            for addr, tunnel in self._tunnels.items()
            if now - tunnel.last_active > self.idle_timeout_seconds
        )
        for addr, _local_port, _worker_port in stale:
            tunnel = self._tunnels.pop(addr, None)
            if tunnel is not None:
                self._tunnel_by_fileno.pop(tunnel.tunnel_sock.fileno(), None)
                self._tunnel_by_local_port.pop(tunnel.local_port, None)
                tunnel.close()
            self._route_overrides.pop(addr, None)
        for client_ip in {addr[0] for addr, _port, _worker in stale}:
            self._refresh_ip_route_locked(client_ip)
        return stale

    def _run_loop(self) -> None:
        last_cleanup = time.monotonic()
        while not self._stop_event.is_set():
            public_sock = self._public_sock
            if public_sock is None:
                return
            now = time.monotonic()
            if now - last_cleanup >= 10.0:
                with self._lock:
                    stale = self._cleanup_stale_tunnels(now)
                callback = self.stale_client_callback
                if callback is not None:
                    for client_addr, local_port, worker_port in stale:
                        try:
                            callback(client_addr, local_port, worker_port)
                        except Exception:
                            _LOGGER.exception("stale-client cleanup failed")
                last_cleanup = now
            with self._lock:
                readable = [public_sock] + [
                    tunnel.tunnel_sock for tunnel in self._tunnels.values()
                ]
            try:
                ready, _, _ = select.select(readable, [], [], 0.020)
            except (OSError, ValueError):
                continue
            for current in ready:
                if current is public_sock:
                    while True:
                        try:
                            data, client_addr = public_sock.recvfrom(65535)
                        except (BlockingIOError, InterruptedError, OSError):
                            break
                        with self._lock:
                            is_new_tunnel = client_addr not in self._tunnels
                            tunnel = self._get_or_create_tunnel(client_addr)
                            tunnel.last_active = time.monotonic()
                            worker_port = tunnel.worker_port
                            local_sock = tunnel.tunnel_sock
                            local_port = tunnel.local_port
                        if is_new_tunnel and self.tunnel_created_callback is not None:
                            try:
                                self.tunnel_created_callback(
                                    client_addr, local_port, worker_port
                                )
                            except Exception:
                                _LOGGER.exception("tunnel registration failed")
                        try:
                            local_sock.sendto(data, ("127.0.0.1", worker_port))
                        except OSError as exc:
                            _LOGGER.debug("worker send failed: %s", exc)
                else:
                    with self._lock:
                        tunnel = self._tunnel_by_fileno.get(current.fileno())
                    if tunnel is None:
                        continue
                    while True:
                        try:
                            data, _worker_addr = current.recvfrom(65535)
                        except (BlockingIOError, InterruptedError, OSError):
                            break
                        tunnel.last_active = time.monotonic()
                        try:
                            public_sock.sendto(data, tunnel.client_addr)
                        except OSError as exc:
                            _LOGGER.debug(
                                "reply to %s failed: %s", tunnel.client_addr, exc
                            )
