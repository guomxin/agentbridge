"""A background presence check. Never publish, persist or return the underlying work logs."""
from datetime import datetime
import time
from zoneinfo import ZoneInfo

from agentbridge.adapters.taihua import (
    TAIHUA_ADAPTER_ID, TAIHUA_MY_LOGS_CAPABILITY, TAIHUA_SYSTEM_ID,
    TaihuaLoginContractMismatch, TaihuaLoginRequired, TaihuaSessionCheckUnavailable,
)
from agentbridge.browser.http import CentralHttpWorker
from agentbridge.browser.read_budget import check_read_deadline, current_read_deadline, read_deadline_scope, remaining_seconds
from agentbridge.core.business_content_identity import principal_binding
from agentbridge.core.capability_runtime import CapabilityRejected
from agentbridge.core.session_secrets import SessionSecretError

_ZONE = ZoneInfo("Asia/Shanghai")
_WATCH = "taihua.work_log.my.watch"


class _NoSession(RuntimeError):
    pass


def _access(service, subject, *, expected=None):
    grants = service.user_grants
    revision = (grants.get(subject) or {}).get("revision")
    grants.require(subject, _WATCH)
    grants.require_capability(subject, TAIHUA_MY_LOGS_CAPABILITY)
    if revision is None or (grants.get(subject) or {}).get("revision") != revision:
        raise PermissionError
    spec = service.registry.get(TAIHUA_MY_LOGS_CAPABILITY)
    if spec.effect != "read" or spec.adapter != TAIHUA_ADAPTER_ID:
        raise PermissionError
    session = service.sessions.find(user_subject=subject, system_id=TAIHUA_SYSTEM_ID)
    principal = principal_binding(session) if session else None
    if (not principal or session["state"] != "active" or session["user_subject"] != subject
            or not service._runtime_for_system(TAIHUA_SYSTEM_ID)):
        raise _NoSession
    stamp = (revision, session["session_id"], session["authority_generation"], principal)
    if expected and expected[0] != revision:
        raise PermissionError
    if expected and stamp != expected:
        raise _NoSession
    return session, stamp


def _state(service, session):
    state = service.session_states.load(session["session_id"])
    http = state.get("http") if isinstance(state, dict) else None
    if not isinstance(http, dict) or not isinstance(http.get("authorization"), str) or not http["authorization"].strip():
        raise _NoSession
    return state


def check_access(service, *, user_subject) -> str:
    """Local delivery/scheduling guard only. It does not contact Taihua or extend the activity lease."""
    try:
        session, stamp = _access(service, user_subject)
        _state(service, session)
        _access(service, user_subject, expected=stamp)
        return "ok"
    except PermissionError:
        return "permission_unavailable"
    except (_NoSession, SessionSecretError):
        return "session_unavailable"
    except Exception:
        return "failed"


class _ReadTransport:
    """Share one short budget across the normal central HTTP probe, token renewal and range read."""

    def __init__(self, worker):
        self._worker = worker

    def get_http_state(self):
        return self._worker.get_http_state()

    def set_http_state(self, state):
        self._worker.set_http_state(state)

    def request(self, method, url, **kwargs):
        return self._worker.request(method, url, **kwargs, timeout_seconds=remaining_seconds(15),
                                    deadline=current_read_deadline(), max_response_bytes=8 * 1024 * 1024)


def _classify(result, day, probe):
    # Same date, count, truncation, owner and field checks as the daily comparison.
    # This check has no persisted operation, card, artifact or task.
    from agentbridge.workspace.daily_comparison import _coverage, _item

    try:
        rows, complete, _ = _coverage("logs", day, {"result": result, "finished_at": None})
        if not complete or "nextOffset" not in result:
            return "incomplete"
        owner = probe.get("principal") or {}
        by_id = {}
        for row in rows:
            value = _item("logs", day, row, probe["observed_principal_ref"])
            if (not value or by_id.setdefault(value["id"], value) != value
                    or row.get("userId") and owner.get("id") and str(row["userId"]) != str(owner["id"])
                    or row.get("username") and owner.get("username") and row["username"] != owner["username"]):
                return "incomplete"
        return "recorded" if rows else "empty"
    except (KeyError, TypeError, AttributeError, ValueError, OverflowError):
        return "incomplete"


def _allowed(service, subject, stamp, still_allowed):
    check_read_deadline()
    if still_allowed is not None and not still_allowed():
        raise PermissionError
    _access(service, subject, expected=stamp)


def _verified_probe(service, session, stamp, transport, adapter, still_allowed, previous=None):
    probe = adapter.probe_session(transport)
    _allowed(service, session["user_subject"], stamp, still_allowed)
    if not isinstance(probe, dict) or probe.get("authenticated") is not True or not probe.get("observed_principal_ref"):
        raise _NoSession
    before = (previous or {}).get("principal") or {}
    after = probe.get("principal") or {}
    if (probe["observed_principal_ref"] != session["expected_principal_ref"]
            or any(before.get(k) and before[k] != after.get(k) for k in ("id", "username"))):
        service.sessions.quarantine(session["session_id"], "日志系统当前身份与绑定不符。", source="taihua_reminder")
        raise _NoSession
    return probe


def _check(service, subject, day, still_allowed):
    session, stamp = _access(service, subject)
    adapter, factory = service._runtime_for_system(TAIHUA_SYSTEM_ID)
    sid = session["session_id"]
    with read_deadline_scope(time.monotonic() + 15), service._session_lock(
            sid, wait_seconds=0.05, purpose="taihua_reminder"):
        _allowed(service, subject, stamp, still_allowed)
        state = _state(service, session)
        with factory(session, adapter) as worker:
            worker.restore_session_state(state)
            transport = _ReadTransport(worker) if isinstance(worker, CentralHttpWorker) else worker
            try:
                probe = _verified_probe(service, session, stamp, transport, adapter, still_allowed)
                verified_state = worker.get_http_state()
                try:
                    result = adapter.list_my_logs(transport, {"start_date": day, "end_date": day, "limit": 500})
                except TaihuaSessionCheckUnavailable:
                    result = None
                _allowed(service, subject, stamp, still_allowed)
                # A renewal during the range read must still name the same account,
                # especially when an empty result contains no row-level identity.
                if worker.get_http_state() != verified_state:
                    probe = _verified_probe(service, session, stamp, transport, adapter, still_allowed, previous=probe)
                if _state(service, session) != state:
                    raise _NoSession
                if worker.get_http_state() != state["http"]:
                    service.session_states.save(sid, worker.capture_session_state())
            except TaihuaLoginRequired:
                _access(service, subject, expected=stamp)
                service.sessions.mark_expired(sid, "日志系统登录已失效。", source="taihua_reminder")
                raise _NoSession from None
            return _classify(result, day, probe)


def check_log_today(service, *, user_subject, now, still_allowed=None) -> str:
    """Use the scheduler's timezone-aware clock, with no caller-controlled date range or filters."""
    if not isinstance(now, datetime) or now.utcoffset() is None:
        return "failed"
    try:
        return _check(service, user_subject, now.astimezone(_ZONE).date().isoformat(), still_allowed)
    except PermissionError:
        return "permission_unavailable"
    except (_NoSession, SessionSecretError, TaihuaLoginContractMismatch, TaihuaSessionCheckUnavailable):
        return "session_unavailable"
    except CapabilityRejected as exc:
        return "incomplete" if exc.code in {"RESULT_INCOMPLETE", "DATA_CONTRACT_CHANGED"} else "failed"
    except Exception:
        # Worker and adapter messages can contain server response text. Only a closed state escapes.
        return "failed"
