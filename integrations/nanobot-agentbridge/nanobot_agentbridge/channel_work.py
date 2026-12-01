"""Bounded network work; callbacks only wake the sole channel/SQLite owner."""

from collections import deque
from concurrent.futures import Future, ThreadPoolExecutor
import hashlib
import threading
import time

from agentbridge.workspace.gateway import GatewayRequestError


class ChannelExecutor:
    """Two requests at most, including at most one slow issuance.

    Permits and receipts cannot queue behind two slow cards. Endpoint rotation
    and a bounded control burst also leave progress for ordinary issuance.
    No callback here may access the channel database or send a Bot message.
    """

    def __init__(self, wake=None, *, capacity=64):
        self.pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix="channel-control")
        self.wake = wake or (lambda: None)
        self.capacity = capacity
        self.lock = threading.RLock()
        self.queue = deque()
        self.active = set()
        self.slow = 0
        self.closed = False
        self.last_endpoint = None
        self.control_burst = 0

    def submit(self, fn, *args, lane="control", endpoint=None, **kwargs):
        future = Future()
        future.channel_timing = {"queued": time.time(), "queued_monotonic": time.monotonic()}
        with self.lock:
            if self.closed or len(self.queue) + len(self.active) >= self.capacity:
                future.set_exception(GatewayRequestError("CHANNEL_QUEUE_FULL", "Channel request queue is full"))
                self.wake()
                return future
            self.queue.append((future, fn, args, kwargs, lane, endpoint))
            self._launch()
        return future

    def _launch(self):
        while not self.closed and len(self.active) < 2:
            eligible = [job for job in self.queue if not job[0].cancelled() and (job[4] != "slow" or not self.slow)]
            self.queue = deque(job for job in self.queue if not job[0].cancelled())
            if not eligible:
                return
            controls = [job for job in eligible if job[4] == "control"]
            issues = [job for job in eligible if job[4] != "control"]
            choices = controls if controls and (self.control_burst < 4 or not issues) else issues or controls
            job = next((item for item in choices if item[5] != self.last_endpoint), choices[0])
            self.queue.remove(job)
            future, fn, args, kwargs, lane, endpoint = job
            if not future.set_running_or_notify_cancel():
                continue
            self.active.add(future)
            self.slow += lane == "slow"
            self.last_endpoint = endpoint
            self.control_burst = self.control_burst + 1 if lane == "control" else 0

            def run(job=job):
                result, error = None, None
                item, call, values, options, kind, _ = job
                timing = item.channel_timing
                timing.update(started=time.time(), started_monotonic=time.monotonic())
                try:
                    result = call(*values, **options)
                except BaseException as exc:
                    error = exc
                timing.update(finished=time.time(), finished_monotonic=time.monotonic())
                if error is None:
                    item.set_result(result)
                else:
                    item.set_exception(error)
                with self.lock:
                    self.active.discard(item)
                    self.slow -= kind == "slow"
                    self._launch()
                self.wake()

            self.pool.submit(run)

    def shutdown(self, wait=True, *, cancel_futures=True):
        with self.lock:
            self.closed = True
            for job in self.queue:
                job[0].cancel()
            self.queue.clear()
        # An admitted outer future is already running; its wrapper must finish
        # even if a pool thread has not picked it up yet. Queued outer futures
        # were canceled above, and at most two wrappers can be admitted.
        self.pool.shutdown(wait=wait, cancel_futures=False)


class ChannelDiagnostics:
    """Owner-flushed bounded metadata; never bodies, destinations or card URLs."""

    STAGES = {"issue", "begin", "ack", "send", "claim", "intake", "projection", "reply",
              "reserve_check", "owner_completion", "owner_dispatch", "bot_send"}
    REASONS = {"ok", "transport_unavailable", "queue_full", "invalid_response", "unavailable",
               "binding_unavailable", "binding_changed", "lease_expired", "retry_after", "rejected",
               "delivery_unknown", "superseded", "shutdown"}

    def __init__(self, db):
        self.db, self.pending = db, deque(maxlen=256)
        self.enabled = True
        self.writes = 0
        try:
            with db:
                db.execute("""CREATE TABLE IF NOT EXISTS telegram_delivery_stages(
                    sequence INTEGER PRIMARY KEY, delivery TEXT NOT NULL, attempt INTEGER NOT NULL,
                    stage TEXT NOT NULL, queued_at REAL, started_at REAL NOT NULL, finished_at REAL NOT NULL,
                    queue_ms REAL NOT NULL, duration_ms REAL NOT NULL, reason TEXT NOT NULL)""")
        except Exception:
            self.enabled = False

    @staticmethod
    def message_key(bot, chat, message):
        return hashlib.sha256(f"{bot}:{chat}:{message}".encode()).hexdigest()

    def record(self, delivery, attempt, stage, timing, reason="ok"):
        if not self.enabled or stage not in self.STAGES or reason not in self.REASONS:
            return
        if not isinstance(delivery, str) or not 1 <= len(delivery) <= 64 or type(attempt) is not int:
            return
        started = timing.get("started", time.time())
        start_mono = timing.get("started_monotonic", time.monotonic())
        self.pending.append((delivery, attempt, stage, timing.get("queued"), started,
            timing.get("finished", time.time()),
            max(0, (start_mono - timing.get("queued_monotonic", start_mono)) * 1000),
            max(0, (timing.get("finished_monotonic", time.monotonic()) - start_mono) * 1000), reason))

    def flush(self):
        if not self.enabled or not self.pending or self.db.in_transaction:
            return
        rows = list(self.pending)
        self.pending.clear()
        try:
            with self.db:
                self.db.executemany("""INSERT INTO telegram_delivery_stages
                    (delivery,attempt,stage,queued_at,started_at,finished_at,queue_ms,duration_ms,reason)
                    VALUES(?,?,?,?,?,?,?,?,?)""", rows)
                self.writes += len(rows)
                if self.writes >= 100:
                    self.db.execute("""DELETE FROM telegram_delivery_stages WHERE sequence IN (
                        SELECT sequence FROM telegram_delivery_stages ORDER BY sequence DESC LIMIT -1 OFFSET 10000)
                        OR finished_at<?""", (time.time() - 7 * 86400,))
                    self.writes = 0
        except Exception:
            # Diagnostics never change delivery, retry or acknowledgement decisions.
            pass


def started():
    return {"started": time.time(), "started_monotonic": time.monotonic()}
