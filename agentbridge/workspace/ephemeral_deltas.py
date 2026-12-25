"""Process-local in-memory hub for provisional shared text deltas."""

from __future__ import annotations

from collections import OrderedDict
import threading
import time
from typing import Any

from agentbridge.core.commit_notifications import publish_change


class _EphemeralDeltaHub:
    """Process-local in-memory buffer for provisional shared text deltas.

    Shared conversation text MUST NEVER be persisted into agent_host_dispatch_events.
    Entries are bounded, coalesced per dispatch_id, and purged on terminal/cancel/TTL.
    """

    def __init__(self, *, max_entries: int = 256, ttl_seconds: float = 360.0) -> None:
        self._lock = threading.Lock()
        self._entries: OrderedDict[str, dict[str, Any]] = OrderedDict()
        self._max_entries = max_entries
        self._ttl_seconds = ttl_seconds

    def _prune_locked(self, now: float) -> None:
        cutoff = now - self._ttl_seconds
        expired = [k for k, v in self._entries.items() if v["updated_at"] < cutoff]
        for key in expired:
            self._entries.pop(key, None)
        while len(self._entries) > self._max_entries:
            self._entries.popitem(last=False)

    def publish(self, dispatch_id: str, *, db_path, user_subject: str, run_id: str, text: str) -> int:
        now = time.monotonic()
        with self._lock:
            self._prune_locked(now)
            prev = self._entries.get(dispatch_id)
            seq = (prev["seq"] if prev else 0) + 1
            self._entries[dispatch_id] = {
                "seq": seq,
                "run_id": run_id,
                "text": text,
                "reset": False,
                "updated_at": now,
            }
            self._entries.move_to_end(dispatch_id)
            self._prune_locked(now)
        publish_change(db_path, user_subject=user_subject, topic="dispatch")
        return seq

    def revoke(self, dispatch_id: str, *, db_path, user_subject: str, run_id: str) -> bool:
        now = time.monotonic()
        with self._lock:
            prev = self._entries.get(dispatch_id)
            if not prev or prev.get("reset"):
                return False
            self._entries[dispatch_id] = {
                "seq": prev["seq"] + 1,
                "run_id": run_id or prev["run_id"],
                "text": "",
                "reset": True,
                "updated_at": now,
            }
            self._entries.move_to_end(dispatch_id)
        publish_change(db_path, user_subject=user_subject, topic="dispatch")
        return True

    def latest(self, dispatch_id: str, *, after_seq: int) -> dict[str, Any] | None:
        with self._lock:
            entry = self._entries.get(dispatch_id)
            if not entry or entry["seq"] <= after_seq:
                return None
            return dict(entry)

    def clear(self, dispatch_id: str) -> None:
        with self._lock:
            self._entries.pop(dispatch_id, None)
            self._prune_locked(time.monotonic())
