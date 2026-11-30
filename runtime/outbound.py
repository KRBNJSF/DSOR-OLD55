"""Bounded, paced UDP output with prioritized FIFOs per endpoint."""

from collections import deque
from dataclasses import dataclass, field
import threading
import time

from dso_server.runtime.gameplay_scheduler import GameplayDeadlineScheduler
from dso_server.runtime import latency_stats


class OutboundCapacityError(RuntimeError):
    """The peer must be retired; silently losing ordered output is unsafe."""


@dataclass
class _Mailbox:
    # RakNet order channels are independent, so time-sensitive remote player
    # frames can pass ordinary world traffic without reordering their own
    # channel. Keep each priority in FIFO order.
    queues: tuple[deque, deque, deque] = field(
        default_factory=lambda: (deque(), deque(), deque())
    )
    queued_packets: int = 0
    bytes: int = 0
    next_due: float = 0.0
    timer: object | None = None
    scheduled_due: float | None = None
    schedule_token: int = 0
    draining: bool = False
    remote_burst: int = 0
    combat_burst: int = 0


class BoundedOutboundSender:
    """Keep socket waits and pacing off receive and simulation threads.

    Each endpoint has one scheduled drain. A bounded slice yields to other
    endpoints, including when a large response is being paced. Frame indices
    are allocated by Session before enqueueing, under its outbound lock.
    """

    def __init__(self, *, name, max_packets=32768, max_bytes=64 << 20,
                 peer_packets=4096, peer_bytes=8 << 20, worker_count=2):
        self._scheduler = GameplayDeadlineScheduler(
            name=name, worker_count=worker_count, max_pending=max_packets,
        )
        self._lock = threading.Lock()
        self._mailboxes = {}
        self._packets = self._bytes = 0
        self._closed = False
        self.max_packets, self.max_bytes = max_packets, max_bytes
        self.peer_packets, self.peer_bytes = peer_packets, peer_bytes

    def start(self):
        self._scheduler.start()

    def enqueue(self, session, data, *, pace_after=0.0, priority=0, label=""):
        priority = min(2, max(0, int(priority)))
        with self._lock:
            mailbox = self._mailboxes.get(session)
            if (self._closed or self._packets >= self.max_packets
                    or self._bytes + len(data) > self.max_bytes
                    or len(data) > self.peer_bytes
                    or (mailbox is not None and (
                        mailbox.queued_packets >= self.peer_packets
                        or mailbox.bytes + len(data) > self.peer_bytes))):
                raise OutboundCapacityError("outbound queue capacity exceeded")
            if mailbox is None:
                mailbox = self._mailboxes[session] = _Mailbox()
            now = time.perf_counter()
            if priority:
                due = now
            else:
                due = max(now, mailbox.next_due)
                mailbox.next_due = due + max(0.0, pace_after)
            mailbox.queues[priority].append((due, data, now, str(label)))
            mailbox.queued_packets += 1
            mailbox.bytes += len(data)
            self._packets += 1
            self._bytes += len(data)

            # A new urgent frame must wake a mailbox whose ordinary FIFO is
            # parked behind a pacing deadline. The token makes a callback
            # already picked up by a scheduler worker harmless if it races
            # with this replacement.
            delay = 0.0 if priority else self._next_delay_locked(mailbox, now)
            self._schedule_locked(session, mailbox, delay, expedite=bool(priority))

    @staticmethod
    def _next_delay_locked(mailbox, now):
        for queue in reversed(mailbox.queues):
            if queue:
                return max(0.0, queue[0][0] - now)
        return 0.0

    def _schedule_locked(self, session, mailbox, delay, *, expedite=False):
        if mailbox.draining:
            return
        due = time.perf_counter() + max(0.0, delay)
        if mailbox.timer is not None:
            if mailbox.scheduled_due is not None and mailbox.scheduled_due <= due:
                return
            if not expedite and mailbox.scheduled_due is not None:
                return
            mailbox.timer.cancel()

        mailbox.schedule_token += 1
        token = mailbox.schedule_token
        timer = self._scheduler.timer(
            max(0.0, due - time.perf_counter()), self._drain,
            (session, mailbox, token),
        )
        mailbox.timer = timer
        mailbox.scheduled_due = due
        try:
            timer.start()
        except Exception:
            mailbox.timer = None
            mailbox.scheduled_due = None
            if self._mailboxes.pop(session, None) is mailbox:
                self._packets -= mailbox.queued_packets
                self._bytes -= mailbox.bytes
            raise

    @staticmethod
    def _pop_ready_locked(mailbox, now):
        queues = mailbox.queues
        remote_ready = bool(queues[2] and queues[2][0][0] <= now)
        combat_ready = bool(queues[1] and queues[1][0][0] <= now)
        normal_ready = bool(queues[0] and queues[0][0][0] <= now)

        # Let an uninterrupted urgent stream make progress immediately, while
        # giving ready combat and world frames a turn after bounded bursts.
        if remote_ready and (
            mailbox.remote_burst < 8 or not (combat_ready or normal_ready)
        ):
            mailbox.remote_burst += 1
            return queues[2].popleft(), 2
        if combat_ready and (mailbox.combat_burst < 8 or not normal_ready):
            mailbox.combat_burst += 1
            mailbox.remote_burst = 0
            return queues[1].popleft(), 1
        if normal_ready:
            mailbox.remote_burst = mailbox.combat_burst = 0
            return queues[0].popleft(), 0
        if remote_ready:
            mailbox.remote_burst = 1
            return queues[2].popleft(), 2
        if combat_ready:
            mailbox.combat_burst = 1
            return queues[1].popleft(), 1
        return None, None

    def _drain(self, session, mailbox, token):
        with self._lock:
            if (self._closed or self._mailboxes.get(session) is not mailbox
                    or mailbox.schedule_token != token or mailbox.draining):
                return
            mailbox.timer = None
            mailbox.scheduled_due = None
            mailbox.draining = True

        sent = 0
        try:
            while sent < 16:
                with self._lock:
                    if self._closed or self._mailboxes.get(session) is not mailbox:
                        return
                    now = time.perf_counter()
                    item, _priority = self._pop_ready_locked(mailbox, now)
                    if item is None:
                        break
                    _due, data, queued_at, label = item
                    mailbox.queued_packets -= 1
                    mailbox.bytes -= len(data)
                    self._packets -= 1
                    self._bytes -= len(data)
                if not session.retired and not session.retiring and not session.transport_failure_reason:
                    if label.startswith("remote-player-skill"):
                        latency_stats.record(
                            "remote skill egress queue",
                            time.perf_counter() - queued_at,
                        )
                    try:
                        session.sock.sendto(data, session.transport_addr)
                    except OSError:
                        # Reliable datagrams remain pending and will be retried.
                        pass
                    session._mark_send_attempt(data)
                sent += 1
        finally:
            try:
                with self._lock:
                    if self._mailboxes.get(session) is mailbox:
                        mailbox.draining = False
                        if mailbox.queued_packets == 0:
                            del self._mailboxes[session]
                        else:
                            now = time.perf_counter()
                            delay = (
                                0.0 if sent >= 16
                                else self._next_delay_locked(mailbox, now)
                            )
                            self._schedule_locked(session, mailbox, delay)
            except RuntimeError:
                self.discard(session)
                if not self._closed:
                    session.transport_failure_reason = "outbound scheduler stopped"

    def discard(self, session):
        with self._lock:
            mailbox = self._mailboxes.pop(session, None)
            if mailbox is not None:
                if mailbox.timer is not None:
                    mailbox.timer.cancel()
                self._packets -= mailbox.queued_packets
                self._bytes -= mailbox.bytes

    def close(self):
        with self._lock:
            self._closed = True
            for mailbox in self._mailboxes.values():
                if mailbox.timer is not None:
                    mailbox.timer.cancel()
            self._mailboxes.clear()
            self._packets = self._bytes = 0
        self._scheduler.shutdown(wait=True, cancel_pending=True)
