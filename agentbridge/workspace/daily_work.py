"""Short-lived day selections. Only operation IDs and hashes survive a request."""
from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass
from datetime import timedelta
import secrets
import threading

from agentbridge.core import actionable_results as actions
from agentbridge.core.chat_mirror import public_mirror_text
from .daily_comparison import _hash, _session, _ZONE, read_day
from .daily_projection import preview_day, project_day
from .stores import WorkspaceConflictError


@dataclass
class _Snapshot:
    day: str
    scope: str
    expires: str
    receipts: dict
    facts: str
    preview: str | None = None


def _scope(service, host):
    subject = host["user_subject"]
    return _hash([host, (service.user_grants.get(subject) or {}).get("revision"),
                  *[_session(service, subject, system) for system in ("oa", "taihua")]])


def _facts(report):
    # Timestamps and original-task navigation are not input to a draft.
    return _hash([report["date"], report["status"], report["items"],
                  [(s["key"], s["status"], s["count"]) for s in report["sources"]]])


def _current_pending(service, origin):
    """Today's pending count is separate from historical work and is never used in the draft."""
    unavailable = "当前 OA 待办未核实，请单独查询。"
    subject = origin["user_subject"]
    session = _session(service, subject, "oa")
    if not session:
        return unavailable
    try:
        response = service.invoke(user_subject=subject, capability_name="oa.workflow.pending.list",
            arguments={}, host_type=origin.get("trace_host", "workspace"), host_instance_id=origin["instance_id"],
            origin_endpoint_id=origin["endpoint_id"], host_run_id="daily-work:pending")
        if response["status"] != "succeeded" or session != _session(service, subject, "oa"):
            return unavailable
        result = service.operations.get(response["operationId"])["result"]
        items = result["items"]
        if (result["collection"] != "pending" or result["coverage"]["status"] != "complete"
                or result["coverage"]["hasMore"] is not False or len(items) != result["count"]
                or len(items) != result["total"]):
            return unavailable
        titles = [public_mirror_text(r.get("title")) for r in items[:3]]
        head = "、".join(" ".join(t.split())[:32] + ("…" if len(t) > 32 else "") for t in titles if t)
        return f"当前 OA 待办 {len(items)} 条" + (" · " + head if head else "")
    except (KeyError, ValueError, RuntimeError, PermissionError, TypeError, OSError):
        return unavailable


class DailyWork:
    """Scope every choice to one verified endpoint, authority, day and set of source receipts."""
    def __init__(self):
        self._lock = threading.Lock()
        self._busy = set()
        self._snapshots = {}

    @contextmanager
    def _guard(self, subject):
        with self._lock:
            if subject in self._busy:
                raise WorkspaceConflictError("当前已有工作汇总请求，请稍后再试。")
            self._busy.add(subject)
            now = actions._now().isoformat()
            self._snapshots = {k: v for k, v in self._snapshots.items() if v.expires > now}
        try:
            yield
        finally:
            with self._lock:
                self._busy.discard(subject)

    def handle(self, service, account, verify, *, day=None, snapshot=None, refs=None, prepare=False, telegram=False):
        host = verify()
        with self._guard(host["user_subject"]):
            scope = _scope(service, host)

            def check():
                if verify() != host or _scope(service, host) != scope:
                    raise PermissionError("宿主绑定、权限或登录已变化，请重新汇总。")
                return host

            def read(date, receipts, refresh):
                return read_day(service, account, date, refresh=refresh, verify=check,
                                receipts=receipts, telegram=telegram)

            pending = None
            if snapshot is None:
                if refs is not None or prepare:
                    raise ValueError("请先汇总当日工作。")
                receipts = {}
                report = read(day, receipts, True)
                check()
                if day == actions._now().astimezone(_ZONE).date().isoformat():
                    pending = _current_pending(service, host)
                    check()
                saved = _Snapshot(day, scope, (actions._now() + timedelta(minutes=10)).isoformat(),
                                  receipts, _facts(report))
                with self._lock:
                    while len(self._snapshots) >= 512:
                        del self._snapshots[next(iter(self._snapshots))]
                    snapshot = secrets.token_hex(6)
                    self._snapshots[snapshot] = saved
            else:
                with self._lock:
                    saved = self._snapshots.get(snapshot)
                if not saved or saved.scope != scope or day is not None and saved.day != day:
                    raise WorkspaceConflictError("汇总已失效，请重新查询。")
                report = read(saved.day, saved.receipts, False)
                check()
                if saved.facts != _facts(report) or saved.expires <= actions._now().isoformat():
                    raise WorkspaceConflictError("原查询状态已变化，请重新汇总。")

            base = dict(date=saved.day, readOnly=True, snapshot=snapshot, expiresAt=saved.expires)
            if refs is None and not prepare:
                return {**base, "status": report["status"], "sources": report["sources"], **project_day(report),
                        **({"pending": pending} if pending else {})}
            from .daily_prepare import available, prepare_card
            draft = preview_day(report, refs)
            fingerprint = _hash([refs, draft])
            if prepare:
                if saved.preview != fingerprint:
                    raise WorkspaceConflictError("请先预览相同事项再核对填写卡。")
                return prepare_card(service, check, host, report, refs, draft, snapshot, saved.expires,
                                    lambda: read(saved.day, {}, True), telegram=telegram)
            saved.preview = fingerprint
            can_prepare, hint = available(service, host, report)
            return {**base, "draft": draft, "canPrepare": can_prepare, "prepareHint": hint,
                    **({"originalTaskId": report["originalTaskId"]} if report.get("originalTaskId") else {})}


def workspace_daily_work(app, account, body, *, prepare=False):
    fields = {"date", "instanceId", "expectedRevision"}
    selected = fields | {"snapshot", "refs"}
    if (not isinstance(body, dict) or set(body) not in (fields, selected)
            or (prepare and set(body) != selected) or type(body["expectedRevision"]) is not int
            or not isinstance(body["instanceId"], str) or not isinstance(body["date"], str)
            or (set(body) == selected and (not isinstance(body["snapshot"], str)
                                          or not isinstance(body["refs"], list)))):
        raise ValueError("请核对日期、宿主与选择。")

    def verify():
        with app.store._connect() as db:
            db.execute("BEGIN")
            actions._account(db, account)
            host = app.hosts.resolve(db, account["account_id"], instance_id=body["instanceId"],
                                     expected_revision=body["expectedRevision"], allow_selected=True)
            if host["user_subject"] != account["user_subject"]:
                raise PermissionError("工作台账号已变化。")
            return {**host, "preference_revision": body["expectedRevision"]}

    pinned = {**account, "_workspace_view_instance": body["instanceId"]}
    return app.service.daily_work.handle(app.service, pinned, verify, day=body["date"],
                                         snapshot=body.get("snapshot"), refs=body.get("refs"), prepare=prepare)
