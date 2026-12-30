"""Content-free Workspace timings, isolated from business task lifecycle."""
from datetime import datetime, timedelta, timezone
import logging
import threading
import time
import re

_LOG = logging.getLogger(__name__)


class WorkspacePerformance:
    def __init__(self, governance):
        self.governance = governance
        self._lock = threading.Lock()
        self._seen = set()
        self._dropped_counts = {"action": 0, "dispatch": 0}
        self._last_error = None
        self._last_at = None

    def _record_drop(self, bucket: str, exc: Exception) -> None:
        with self._lock:
            self._dropped_counts[bucket] = self._dropped_counts.get(bucket, 0) + 1
            self._last_error = type(exc).__name__
            self._last_at = datetime.now(timezone.utc).isoformat()

    def diagnostics(self) -> dict:
        with self._lock:
            action = int(self._dropped_counts.get("action", 0))
            dispatch = int(self._dropped_counts.get("dispatch", 0))
            return {
                "dropped": {"action": action, "dispatch": dispatch, "total": action + dispatch},
                "last_error": self._last_error,
                "last_at": self._last_at,
            }

    def record_action(self, account, kind, request_key, *, started, started_at, task_id=None, status="succeeded"):
        if kind not in {"query", "selection", "recovery_probe", "recovery_prepare", "open_original"} or not isinstance(request_key, str) or not re.fullmatch(r"[A-Za-z0-9_:-]{16,128}", request_key):
            return
        try:
            trace, _ = self.governance.ensure_trace(user_subject=account["user_subject"], task_id=task_id,
                request_id=f"workspace-action:{kind}:{request_key}", origin_endpoint_id=account["endpoint_id"],
                host_type="workspace", request_kind="read" if kind in {"query", "recovery_probe", "open_original"} else "interaction", lock_timeout=.02)
            self.governance.record_timing(trace_id=trace["trace_id"], stage=f"workspace.action.{kind}",
                started_at=started_at, duration_ms=max(0, round((time.perf_counter()-started)*1000)), status=status,
                metadata={"requestId":request_key, "taskId":task_id, "durationClock":"central.monotonic"},
                dedupe_key=f"action:{kind}:{request_key}:{status}")
            with self.governance._connect(timeout=.02) as connection:
                finished_at = datetime.now(timezone.utc).isoformat()
                connection.execute("UPDATE runtime_traces SET status=?,finished_at=?,updated_at=? WHERE trace_id=? AND user_subject=?",
                    (status, finished_at, finished_at, trace["trace_id"], account["user_subject"]))
        except Exception as exc:
            self._record_drop("action", exc)
            _LOG.debug("Workspace action timing unavailable: %s", type(exc).__name__)

    def record(self, dispatch, stage, *, started=None, status="succeeded", terminal=False, user_cancelled=False):
        # Retry/refresh observation must not produce duplicate milestones. The
        # database dedupe key also protects process restart and multiple workers.
        key = (dispatch["dispatch_id"], stage)
        with self._lock:
            if key in self._seen:
                return
            if len(self._seen) >= 2048:
                self._seen.clear()
            self._seen.add(key)
        try:
            request_id = "workspace:" + dispatch["idempotency_key"]
            trace = self.governance.trace_for_request(request_id, user_subject=dispatch["user_subject"])
            if trace is None:
                trace, _ = self.governance.ensure_trace(
                    user_subject=dispatch["user_subject"], request_id=request_id,
                    host_type="workspace", host_run_id=dispatch.get("accepted_run_id") or dispatch["idempotency_key"],
                    origin_endpoint_id=dispatch["origin_endpoint_id"], request_kind="read", lock_timeout=.02)
            now = datetime.now(timezone.utc)
            origin = datetime.fromisoformat(dispatch["created_at"].replace("Z", "+00:00"))
            elapsed = max(0, round((now - origin).total_seconds() * 1000))
            duration = elapsed if started is None else max(0, round((time.perf_counter()-started)*1000))
            extra = {}
            if terminal and status in ("stopped", "canceled"):
                extra["dispatchState"] = status
                status = "cancelled"
            if user_cancelled:
                extra["userCancelled"] = True
            record = self.governance.record_workspace_terminal if terminal else self.governance.record_timing
            record(
                trace_id=trace["trace_id"], stage=stage, status=status,
                started_at=origin.isoformat() if started is None else (now-timedelta(milliseconds=duration)).isoformat(),
                duration_ms=duration,
                metadata={"dispatchId":dispatch["dispatch_id"], "requestId":dispatch["idempotency_key"],
                          "runId":dispatch.get("accepted_run_id") or dispatch["idempotency_key"],
                          "durationClock":"central.wall" if started is None else "central.monotonic",
                          "measurementKind":"elapsed_since_durable_request" if started is None else "duration",
                          **extra},
                dedupe_key=dispatch["dispatch_id"] + ":" + stage)
        except Exception as exc:
            # Telemetry cannot fail a request or disclose request contents.
            with self._lock:
                self._seen.discard(key)
            self._record_drop("dispatch", exc)
            _LOG.debug("Workspace timing unavailable: %s", type(exc).__name__)
