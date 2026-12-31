"""Short-lived day selections. Only operation IDs and hashes survive a request."""
from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass
from datetime import date, timedelta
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


@dataclass(frozen=True)
class _Choice:
    snapshot: str
    refs: tuple
    log_date: str
    version: str
    origin: dict
    generations: dict


def log_day(day):
    if (not isinstance(day, str) or date.fromisoformat(day).isoformat() != day
            or day > actions._now().astimezone(_ZONE).date().isoformat()):
        raise ValueError("请选择北京时间今天或更早的填报日期。")
    return day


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
        self._choices = {}

    @contextmanager
    def _guard(self, subject):
        with self._lock:
            if subject in self._busy:
                raise WorkspaceConflictError("当前已有工作汇总请求，请稍后再试。")
            self._busy.add(subject)
            now = actions._now().isoformat()
            self._snapshots = {k: v for k, v in self._snapshots.items() if v.expires > now}
            self._choices = {k: v for k, v in self._choices.items() if v.snapshot in self._snapshots}
        try:
            yield
        finally:
            with self._lock:
                self._busy.discard(subject)

    def handle(self, service, account, verify, *, day=None, snapshot=None, refs=None, prepare=False, telegram=False,
               log_date=None, handoff=False):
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
            target = log_day(saved.day if log_date is None else log_date)
            fingerprint = _hash([refs, draft, target])
            if prepare:
                if saved.preview != fingerprint:
                    raise WorkspaceConflictError("请先预览相同事项再核对填写卡。")
                return prepare_card(service, check, host, report, refs, draft, snapshot, saved.expires,
                                    telegram=telegram, log_date=target)
            if handoff:
                from agentbridge.core import conversations
                with service.tasks._connect() as db:
                    routes = conversations.endpoints(db, host["user_subject"])
                if host["endpoint_id"] not in routes:
                    raise PermissionError("请先连接统一会话。")
                origin = {k: account[k] for k in ("account_id", "user_subject", "endpoint_id", "endpoint_key",
                                                 "openclaw_session_key", "_workspace_view_instance")}
                origin["revision"] = host["preference_revision"]
            with self._lock:
                if handoff:
                    self._choices[host["user_subject"]] = _Choice(snapshot, tuple(refs), target, secrets.token_hex(16),
                        origin, {k: r["generation"] for k, r in routes.items()})
                elif not telegram and (choice := self._choices.get(host["user_subject"])) and choice.snapshot == snapshot:
                    self._choices.pop(host["user_subject"])
                saved.preview = fingerprint
            can_prepare, hint = available(service, host, report, target)
            return {**base, "draft": draft, "canPrepare": can_prepare, "prepareHint": hint, "logDate": target,
                    "sharedSelection": handoff,
                    **({"originalTaskId": report["originalTaskId"]}
                       if target == saved.day and report.get("originalTaskId") else {})}

    def has_handoff(self, subject, endpoint):
        """Catalog priority only. Reading a selection still requires selected() and its checks."""
        with self._lock:
            choice = self._choices.get(subject)
            saved = self._snapshots.get(choice.snapshot) if choice else None
            return bool(saved and endpoint in choice.generations and saved.expires > actions._now().isoformat())

    def selected(self, service, row):
        """Re-open the owner's explicit web handoff, never any other day's last list."""
        from agentbridge.core import conversations
        from .daily_projection import selected_rows
        subject = row["subject"]
        with self._guard(subject):
            with self._lock:
                choice = self._choices.get(subject)
                saved = self._snapshots.get(choice.snapshot) if choice else None
            if not saved:
                raise ValueError("未找到有效的本人勾选。")
            origin = choice.origin

            def verify():
                with service.tasks._connect() as db:
                    db.execute("BEGIN")
                    actions._account(db, origin)
                    host = service.workspace.hosts.resolve(db, origin["account_id"],
                        expected_revision=origin["revision"], allow_selected=True,
                        instance_id=origin["_workspace_view_instance"])
                    host = {**host, "preference_revision": origin["revision"]}
                    routes = conversations.endpoints(db, subject)
                    members = conversations.members(db, row["conversation"])
                    if (any(e not in routes or choice.generations.get(e) != routes[e]["generation"]
                            for e in (host["endpoint_id"], row["endpoint"]))
                            or not conversations._matches(routes[row["endpoint"]], members.get(row["endpoint"]))
                            or saved.scope != _scope(service, host)):
                        raise PermissionError
                    return host

            report = read_day(service, origin, saved.day, refresh=False, verify=verify, receipts=saved.receipts)
            refs = list(choice.refs)
            draft = preview_day(report, refs)
            if (saved.expires <= actions._now().isoformat() or saved.facts != _facts(report)
                    or saved.preview != _hash([refs, draft, choice.log_date])):
                raise PermissionError
            return choice, report, selected_rows(report, refs), draft, saved.expires


def workspace_daily_work(app, account, body, *, prepare=False):
    fields = {"date", "instanceId", "expectedRevision"}
    selected = fields | {"snapshot", "refs"}
    optional = {"logDate"} if prepare else {"logDate", "handoff"}
    if (not isinstance(body, dict) or set(body) != fields and not selected <= set(body) <= selected | optional
            or (prepare and set(body) == fields) or type(body["expectedRevision"]) is not int
            or not isinstance(body["instanceId"], str) or not isinstance(body["date"], str)
            or type(body.get("handoff", False)) is not bool or not isinstance(body.get("logDate", ""), str)
            or ("snapshot" in body and (not isinstance(body["snapshot"], str)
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
                                         log_date=body.get("logDate"), handoff=body.get("handoff", False),
                                         snapshot=body.get("snapshot"), refs=body.get("refs"), prepare=prepare)
