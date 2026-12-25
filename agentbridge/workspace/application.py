from __future__ import annotations

import base64
import binascii
from collections import OrderedDict
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
import hashlib
import json
import logging
import re
import sqlite3
import threading
import time
from contextlib import contextmanager
from typing import Any, Iterator
from uuid import UUID, uuid4
from urllib.parse import urlsplit

from agentbridge.core.central_service import CentralCapabilityService
from agentbridge.core.commit_notifications import current_version, publish_change, wait_for_change
from agentbridge.core.user_grants import UserGrantConflict
from agentbridge.core.task_plans import task_plan_response
from agentbridge.core.task_projections import workspace_batch_projection
from agentbridge.core.task_state_rules import ACTIVE_TASK_STATUSES
from agentbridge.core.tasks import TaskNotFound, WORKSPACE_RESPONSE_MAX_CHARACTERS
from agentbridge.core.session_secrets import SessionSecretError
from agentbridge.core.timeline_attachments import (
    TimelineAttachmentExpired,
    TimelineAttachmentIntegrityError,
    TimelineAttachmentNotFound,
    public_attachment,
)
from agentbridge.workspace.gateway import GatewayRequestError, OpenClawGatewayClient
from agentbridge.workspace.skill_choice import host_message, normalize_choice, verify_choice, verify_shared_choice
from agentbridge.workspace.stores import WorkspaceConflictError, normalize_skill_trial
from agentbridge.workspace.host_instances import LEGACY_INSTANCE_ID
from agentbridge.workspace.performance import WorkspacePerformance


_LOG = logging.getLogger(__name__)

MAX_CHAT_ATTACHMENTS = 4
MAX_CHAT_ATTACHMENT_BYTES = 6 * 1024 * 1024
MAX_CHAT_ATTACHMENTS_TOTAL_BYTES = 12 * 1024 * 1024
_CHAT_IMAGE_TYPES = {
    "image/jpeg": (b"\xff\xd8\xff", ".jpg"),
    "image/png": (b"\x89PNG\r\n\x1a\n", ".png"),
    "image/webp": (b"RIFF", ".webp"),
}
_HOST_DISPATCH_RETRY_DELAYS = (1.0, 2.0, 3.0, 5.0, 8.0, 10.0)
_HOST_TRANSPORT_ERROR_CODES = {
    "GATEWAY_CONNECTION_CLOSED",
    "GATEWAY_CONNECTION_FAILED",
    "GATEWAY_PROCESS_FAILED",
    "GATEWAY_TIMEOUT",
}
_HOST_SAFE_PRE_ACCEPT_STAGES = {"connect", "preflight_abort", "bind"}
_HOST_DISPATCH_TERMINAL_STATES = {
    "completed",
    "failed",
    "expired",
    "failed_before_accept",
    "acceptance_unknown",
    "result_unknown",
    "stopped",
    "canceled",
}


class WorkspaceArtifactError(RuntimeError):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


@dataclass(frozen=True)
class WorkspaceChatResult:
    run_id: str | None
    status: str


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


class WorkspaceApplication:
    def notifications(self, account, **kwargs):
        from .notifications import inbox
        return inbox(self, account, **kwargs)

    def today(self, account):
        from .today import snapshot
        return snapshot(self, account)

    def daily_comparison(self, account, day, *, refresh=None):
        from .daily_comparison import compare_day
        if refresh is None:
            if not self.store.view_instance_id(account):
                raise PermissionError("当前宿主不可用。")
            return compare_day(self.service, account, day)
        if (not isinstance(refresh, dict) or set(refresh) != {"date", "instanceId", "expectedRevision"}
                or not isinstance(refresh["instanceId"], str) or type(refresh["expectedRevision"]) is not int):
            raise ValueError("请选择日期并确认当前宿主。")

        def verify_origin():
            with self.store._connect() as db:
                db.execute("BEGIN")
                binding = self.hosts.resolve(db, account["account_id"], instance_id=refresh["instanceId"],
                                             expected_revision=refresh["expectedRevision"], allow_selected=True)
                if binding["user_subject"] != account["user_subject"]:
                    raise PermissionError("工作台账号已变化。")
                return binding["endpoint_id"]

        origin = verify_origin()
        subject = account["user_subject"]
        with self._comparison_lock:
            if subject in self._comparing:
                raise WorkspaceConflictError("本人已有对照查询正在进行，请稍后刷新已有记录。")
            self._comparing.add(subject)
        try:
            pinned = {**account, "_workspace_view_instance": refresh["instanceId"]}
            report = compare_day(self.service, pinned, day, refresh=True)
            if verify_origin() != origin:
                raise PermissionError("工作台绑定已变化，请刷新。")
            return report
        finally:
            with self._comparison_lock:
                self._comparing.discard(subject)

    def log_reminder_settings(self, account):
        return self.service.taihua_log_reminder.get(account)

    def update_log_reminder_settings(self, account, body):
        return self.service.taihua_log_reminder.update(account, body)

    def daily_digest_settings(self, account):
        return self.service.oa_digest_settings.get(account)

    def update_daily_digest_settings(self, account, body):
        return self.service.oa_digest_settings.update(account, body)

    def business_watches(self, account, *, cursor=None, limit=32, state=None):
        return self.service.business_watch.list(account['user_subject'],cursor=cursor,limit=limit,state=state)

    def business_watch_detail(self, account, watch_id):
        return self.service.business_watch.get(account['user_subject'],watch_id)

    def create_business_watch(self, account, body):
        return self.service.business_watch.create(account['user_subject'],body)

    def update_business_watch(self, account, watch_id, body):
        return self.service.business_watch.update(account['user_subject'],watch_id,body)

    def check_business_watch(self, account, watch_id, body):
        if not isinstance(body,dict) or set(body) != {'expected_version'}:
            raise ValueError('核验需要当前关注版本。')
        return self.service.business_watch.check(account['user_subject'],watch_id,**body)

    def __init__(
        self,
        *,
        service: CentralCapabilityService,
        gateway: OpenClawGatewayClient | None = None,
        host_routes: dict | None = None,
    ) -> None:
        self.service = service
        self.store = service.workspace
        self.host_routes = dict(host_routes or {})
        self.gateway = gateway
        self.performance = WorkspacePerformance(service.runtime_governance)
        self._client_diag_lock = threading.Lock()
        self._client_diag_counts: dict[tuple[str, str], int] = {}
        self._client_diag_recent: list[dict[str, Any]] = []
        self._client_diag_total = 0
        self._comparison_lock = threading.Lock()
        self._comparing: set[str] = set()
        self._dispatch_instance_id = f"workspace-{uuid4()}"
        self._dispatch_stop = threading.Event()
        self._dispatch_workers_lock = threading.Lock()
        self._dispatch_workers: dict[tuple[str, str], threading.Thread] = {}
        self._preparation_workers: dict[str, threading.Thread] = {}
        self._preparation_queue: dict[str, tuple[dict, dict]] = {}
        self._readiness_lock = threading.Lock()
        self._readiness_cache: tuple[float, dict] | None = None
        self._ephemeral_deltas = _EphemeralDeltaHub()
        if gateway is not None or self.host_routes:
            for account_id, instance_id in self.store.recover_host_dispatches():
                self._ensure_dispatch_worker(account_id, instance_id)

    def observability_diagnostics(self) -> dict[str, Any]:
        return {
            "lock_drops": self.performance.diagnostics(),
            "client_diagnostics": self.client_diagnostics_summary(),
        }

    def client_diagnostics_summary(self) -> dict[str, Any]:
        with self._client_diag_lock:
            by_event: dict[str, dict[str, int]] = {}
            for (event_name, reason), count in sorted(self._client_diag_counts.items()):
                by_event.setdefault(event_name, {})[reason] = count
            return {
                "total": self._client_diag_total,
                "by_event": by_event,
                "recent": list(self._client_diag_recent[-20:]),
            }

    def record_client_diagnostic(self, account: dict, payload: Any) -> dict[str, Any]:
        if not isinstance(payload, dict):
            raise ValueError("无效的诊断数据。")
        allowed_keys = {"event", "reason", "durationMs", "requestId", "host"}
        if set(payload) - allowed_keys:
            raise ValueError("诊断数据包含未允许的字段。")
        allowed_events = {
            "send_blocked",
            "present_ack_timeout",
            "stream_incomplete",
            "head_sync_lag",
            "receipt_disposed",
        }
        event_name = payload.get("event")
        reason = payload.get("reason")
        if event_name not in allowed_events:
            raise ValueError("不支持的诊断事件。")
        if not isinstance(reason, str) or not re.fullmatch(r"[a-z0-9_:-]{1,64}", reason):
            raise ValueError("无效的诊断原因。")
        host = payload.get("host", "")
        if not isinstance(host, str) or host not in {"", "openclaw", "nanobot", "pi"}:
            raise ValueError("无效的宿主标识。")
        duration_ms = payload.get("durationMs")
        if duration_ms is not None and (
            type(duration_ms) is not int or not 0 <= duration_ms <= 600000
        ):
            raise ValueError("无效的耗时数值。")
        request_id = payload.get("requestId")
        if request_id is not None and (
            not isinstance(request_id, str)
            or not re.fullmatch(r"[A-Za-z0-9_:-]{8,128}", request_id)
        ):
            raise ValueError("无效的请求标识。")
        entry: dict[str, Any] = {
            "observedAt": datetime.now(timezone.utc).isoformat(),
            "event": event_name,
            "reason": reason,
            "host": host or None,
        }
        if duration_ms is not None:
            entry["durationMs"] = duration_ms
        if request_id is not None:
            entry["requestId"] = request_id
        with self._client_diag_lock:
            self._client_diag_total += 1
            key = (event_name, reason)
            self._client_diag_counts[key] = self._client_diag_counts.get(key, 0) + 1
            self._client_diag_recent.append(entry)
            if len(self._client_diag_recent) > 256:
                del self._client_diag_recent[:-256]
        if event_name in {"present_ack_timeout", "stream_incomplete", "receipt_disposed"}:
            try:
                self.service.runtime_governance.record_signal(
                    signal_type=f"client.{event_name}",
                    source="workspace.client_diagnostics",
                    status="warning",
                    user_subject=account.get("user_subject"),
                    host_type=host or None,
                    value={"reason": reason, **({"durationMs": duration_ms} if duration_ms is not None else {})},
                )
            except Exception:
                pass
        return {"recorded": True}

    @property
    def hosts(self):
        return self.store.hosts

    def start_workbench(self):
        if self.gateway is not None or self.host_routes:
            self.service.skill_authoring.workbench.start(
                self._skill_completion, self._capture_skill_method, bound_completion=self._bound_skill_completion)

    def _skill_completion(self, system: str, prompt: str) -> dict:
        return self._gateway().call('agentbridge.skills.complete', {'system': system, 'prompt': prompt}, timeout_seconds=100)

    def _bound_skill_completion(self, owner, recorded, system, prompt):
        from agentbridge.workspace.skill_model_route import checked_binding
        from agentbridge.core.skill_job_origin import public_model_origin
        binding = checked_binding(self.store, owner, recorded)
        telegram_origin = recorded.get("telegram_origin") if recorded else None
        if telegram_origin:
            host = telegram_origin.get("host", "pi")
            self.service.require_host_registration(
                user_subject=owner, agent_host=host, host_instance_id=telegram_origin["instance"],
                host_version=telegram_origin["version"], minimum_level="L3" if host in {"nanobot", "pi"} else "L1",
            )
        result = (self._skill_completion(system, prompt) if binding is None or binding["instance_id"] == LEGACY_INSTANCE_ID
                  else self._bound_client(binding).skill_completion(binding, system, prompt))
        if telegram_origin:
            checked_binding(self.store, owner, recorded)
        return {**result, "model_origin": public_model_origin(recorded)} if recorded else result

    def skill_authoring_catalog(self):
        from agentbridge.core.skill_catalog import authoring_catalog
        return authoring_catalog(self.service)

    def _capture_skill_method(self, capture):
        try:
            dispatch = self.store.get_host_dispatch(capture['dispatch_id'], user_subject=capture['owner_subject'])
            if self.store.skill_trial_for_dispatch(dispatch['dispatch_id'], user_subject=capture['owner_subject']):
                return
            account = self.store.get_account(dispatch['account_id'])
            material, attachments = self._host_dispatch_payload(dispatch)
            if not attachments and not re.search(r'(创建|做个|发布|审批|评测|试用|沉淀).{0,10}(助手|skill|草稿)|草稿', material, re.I):
                self.service.skill_authoring.workbench.generate_from_dispatch(account['user_subject'],
                    material=('用户：' + material + '\n助手：' + capture['assistant_text'])[:16000],
                    account_id=account['account_id'], dispatch_id=dispatch['dispatch_id'])
        except (PermissionError, ValueError, KeyError, UserGrantConflict):
            return  # Opt-out, unavailable material and quota cannot affect a completed task.

    def start_enrollment(self) -> dict:
        return self.store.start_link()

    def enrollment_status(self, enrollment_token: str) -> dict | None:
        return self.store.link_status(enrollment_token)

    def complete_enrollment(
        self,
        *,
        enrollment_token: str,
        username: str,
        password: str,
    ) -> dict:
        account = self.store.create_account(
            enrollment_token=enrollment_token,
            username=username,
            password=password,
        )
        # Native-only assignments can activate with the OpenClaw runtime absent.
        if any(item["instance_id"] == LEGACY_INSTANCE_ID
               for item in self.hosts.choices(account["account_id"])["items"]):
            account = self.service.register_workspace_endpoint(account_id=account["account_id"])["account"]
        self._bind_enrolled_hosts(account)
        session = self.store.create_session(account["account_id"])
        return {
            "account": _public_account(account),
            "session": session,
        }

    def _bind_enrolled_hosts(self, account: dict) -> None:
        if not self.host_routes:
            return
        from agentbridge.admin.stores import AdminAuditStore
        from agentbridge.workspace.host_provision import WorkspaceHostProvision
        WorkspaceHostProvision(self.service, AdminAuditStore(self.service.db_path),
                               self.gateway).bind_enrolled_account(account)

    def login(self, *, username: str, password: str) -> dict | None:
        account = self.store.authenticate(
            username=username,
            password=password,
        )
        if account is None:
            return None
        if self.host_routes:
            try:
                self._bind_enrolled_hosts(account)
            except (PermissionError, ValueError):
                # Existing accounts retain access when an administrator must repair a new instance.
                _LOG.warning("Workspace enrollment binding needs administrator review")
        account = self.store.record_login(account["account_id"])
        session = self.store.create_session(account["account_id"])
        return {
            "account": _public_account(account),
            "session": session,
        }

    def session(
        self,
        session_token: str | None,
        *,
        csrf_token: str | None = None,
        touch: bool = True,
    ) -> dict | None:
        account = self.store.verify_session(
            session_token,
            csrf_token=csrf_token,
            touch=touch,
        )
        if account is not None and touch and account.get("endpoint_id"):
            try:
                self.service.tasks.touch_endpoint(
                    endpoint_id=account["endpoint_id"],
                    user_subject=account["user_subject"],
                )
            except (KeyError, RuntimeError, ValueError, sqlite3.Error):
                # Session verification remains available during optional
                # Task Hub projection failures.
                pass
        return account

    @staticmethod
    def public_account(account: dict | None) -> dict | None:
        return _public_account(account) if account else None

    def logout(self, session_token: str | None) -> None:
        self.store.revoke_session(session_token)

    def _public_tasks(self, account: dict, tasks: list[dict]) -> list[dict]:
        origins = self.store.task_origin_names(account, [t["task_id"] for t in tasks]) if self.host_routes else {}
        return [{**_public_task(t), **({"host_name": origins[t["task_id"]]} if t["task_id"] in origins else {})}
                for t in tasks]

    def list_tasks(
        self,
        account: dict,
        *,
        active_only: bool = False,
        limit: int = 100,
    ) -> list[dict]:
        tasks = self.service.tasks.list_tasks(user_subject=account["user_subject"], active_only=active_only, limit=limit,
                                             task_scope=self.store.view_task_scope(account))
        return self._public_tasks(account, tasks)

    def require_task_origin(self, account: dict, task_id: str) -> dict:
        # Explicit links may follow an existing task across a default switch, after
        # checking the original instance and endpoint remain available to this account.
        try:
            return self.store.task_host(account, task_id)
        except (KeyError, PermissionError):
            raise TaskNotFound("未找到可访问的原任务") from None

    def task_detail(self, account: dict, task_id: str) -> dict:
        self.require_task_origin(account, task_id)
        return self._task_projection(account, task_id, include_history=True)

    def open_original_task(self, account: dict, task_id: str) -> dict:
        # This navigation hint never grants access. Keep read timings off the
        # original business trace, including when ownership checks fail.
        with self._time_business_action(account, "open_original", {"requestKey": str(uuid4())}):
            return self.task_detail(account, task_id)

    def task_page(self, account: dict, *, q: str | None = None, system_id: str | None = None,
                  status: str = "all", updated_from: str | None = None, updated_to: str | None = None,
                  cursor: str | None = None, before_updated_at: str | None = None,
                  before_task_id: str | None = None, limit: int = 32, active_only: bool = False) -> dict:
        """Owned task discovery; date filters use Shanghai calendar days.

        A cursor is a read boundary, never authorization. Authenticate it against
        the account and normalized filters using the existing protector, then
        reapply user ownership and every filter in the query on every page.
        """
        if type(limit) is not int or not 1 <= limit <= 100:
            raise ValueError("每页数量需为1至100。")
        if q is not None and (not isinstance(q, str) or len(q) > 200 or "\x00" in q):
            raise ValueError("关键词不能超过200字。")
        q = (q or "").strip()
        status_filters = {
            "all": None, "active": ("active", "running", "waiting_user"),
            "attention": ("waiting_user", "outcome_unknown", "failed"),
            "waiting_user": ("waiting_user",), "outcome_unknown": ("outcome_unknown",),
            "failed": ("failed",), "completed": ("succeeded",), "canceled": ("canceled",),
            "succeeded": ("succeeded",), "running": ("running",), "expired": ("expired",),
            "superseded": ("superseded",), "partially_succeeded": ("partially_succeeded",),
        }
        if not isinstance(status, str) or status not in status_filters:
            raise ValueError("请选择有效任务状态。")
        if active_only:
            if status not in {"all", "active"}:
                raise ValueError("任务状态条件冲突。")
            status = "active"
        known_systems = tuple(sorted({spec.system for spec in self.service.registry.list()} | {"database"}))
        if system_id in (None, "", "all"):
            system_id = None
        elif not isinstance(system_id, str) or system_id not in {*known_systems, "other"}:
            raise ValueError("请选择有效系统。")
        dates = []
        for value in (updated_from, updated_to):
            if value in (None, ""):
                dates.append(None)
                continue
            try:
                if not isinstance(value, str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
                    raise ValueError()
                dates.append(date.fromisoformat(value))
            except ValueError as exc:
                raise ValueError("请输入有效日期。") from exc
        if dates[0] and dates[1] and dates[0] > dates[1]:
            raise ValueError("开始日期不能晚于结束日期。")
        shanghai = timezone(timedelta(hours=8))
        try:
            lower = datetime.combine(dates[0], datetime.min.time(), shanghai).astimezone(timezone.utc).isoformat() if dates[0] else None
            upper = datetime.combine(dates[1] + timedelta(days=1), datetime.min.time(), shanghai).astimezone(timezone.utc).isoformat() if dates[1] else None
        except (ValueError, OverflowError) as exc:
            raise ValueError("日期超出可查询范围。") from exc
        task_scope = self.store.view_task_scope(account)
        scope = {"instance": task_scope[0], "account": account["account_id"], "subject": account["user_subject"], "q": q,
                 "system": system_id, "status": status, "from": lower, "before": upper}
        context = b"agentbridge.workspace-task-search.v1\x00" + json.dumps(scope, sort_keys=True, ensure_ascii=False).encode()
        boundary = None
        if cursor is not None:
            try:
                if not isinstance(cursor, str) or not 1 <= len(cursor) <= 1024:
                    raise ValueError()
                ciphertext = base64.b64decode(cursor, altchars=b"-_", validate=True)
                boundary = json.loads(self.service.session_states.protector.unprotect(ciphertext, context=context))
                if (not isinstance(boundary, list) or len(boundary) != 2
                        or not isinstance(boundary[0], str) or not isinstance(boundary[1], str)
                        or not re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{1,6})?\+00:00", boundary[0])
                        or datetime.fromisoformat(boundary[0]).utcoffset() != timedelta(0)
                        or str(UUID(boundary[1])) != boundary[1]):
                    raise ValueError()
            except (ValueError, TypeError, UnicodeError, SessionSecretError) as exc:
                raise ValueError("翻页信息已失效，请重新查询。") from exc
        if before_updated_at is not None or before_task_id is not None:
            if boundary is None or [before_updated_at, before_task_id] != boundary:
                raise ValueError("翻页信息与当前查询不一致。")
        page = self.service.tasks.list_task_page(user_subject=account["user_subject"], task_scope=task_scope,
            title_query=q, statuses=status_filters[status], updated_from=lower, updated_before=upper,
            system_id=system_id, known_systems=known_systems,
            before_updated_at=boundary[0] if boundary else None,
            before_task_id=boundary[1] if boundary else None, limit=limit + 1)
        rows = page["items"]
        has_more = len(rows) > limit
        rows = rows[:limit]
        next_cursor = None
        if has_more:
            last = rows[-1]
            value = json.dumps([last["updated_at"], last["task_id"]]).encode()
            opaque = base64.urlsafe_b64encode(self.service.session_states.protector.protect(value, context=context)).decode()
            next_cursor = {"updatedAt": last["updated_at"], "taskId": last["task_id"], "cursor": opaque}
        return {"items": self._public_tasks(account, rows), "hasMore": has_more,
                "nextCursor": next_cursor, "timeZone": "Asia/Shanghai", "activeCount": page["activeCount"]}

    def task_history(self, account: dict, *, before_updated_at: str | None = None,
                     before_task_id: str | None = None, limit: int = 32) -> dict:
        if (before_updated_at is None) != (before_task_id is None):
            raise ValueError("both task cursor fields are required")
        if before_updated_at is not None:
            if (not isinstance(before_updated_at, str) or len(before_updated_at) > 40
                    or not re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{1,6})?(?:\+00:00|Z)", before_updated_at)):
                raise ValueError("task cursor timestamp must be UTC ISO-8601")
            before_updated_at = datetime.fromisoformat(before_updated_at.replace("Z", "+00:00")).isoformat()
            if not isinstance(before_task_id, str) or str(UUID(before_task_id)) != before_task_id:
                raise ValueError("task cursor id must be a canonical UUID")
        limit = min(max(int(limit), 1), 32)
        tasks = self.service.tasks.list_tasks(user_subject=account["user_subject"],
            before_updated_at=before_updated_at, before_task_id=before_task_id, limit=limit + 1,
            task_scope=self.store.view_task_scope(account))
        has_more = len(tasks) > limit
        items = tasks[:limit]
        return {"items": self._public_tasks(account, items), "hasMore": has_more,
                "nextCursor": {"updatedAt": items[-1]["updated_at"], "taskId": items[-1]["task_id"]}
                if has_more else None}

    def _task_projection(self, account: dict, task_id: str, *, include_history: bool) -> dict:
        self.service.require_task_result_access(user_subject=account["user_subject"], task_id=task_id)
        task = self.service.tasks.get_task(
            task_id,
            user_subject=account["user_subject"],
        )
        events = self.service.tasks.list_events(
            task_id=task_id,
            user_subject=account["user_subject"],
            limit=200,
        ) if include_history else []
        artifacts = self.service.tasks.list_artifacts(
            task_id=task_id,
            user_subject=account["user_subject"],
            limit=100 if include_history else 6,
        )
        artifacts_have_more = not include_history and len(artifacts) > 5
        if not include_history:
            artifacts = artifacts[:5]
        artifacts.sort(
            key=lambda item: (
                str(item.get("created_at") or ""),
                str(item.get("artifact_id") or ""),
            )
        )
        linked_interactions = self.service.tasks.list_task_interactions(
            task_id=task_id,
            user_subject=account["user_subject"],
            limit=101,
        )
        interactions_have_more = len(linked_interactions) > 100
        linked_interactions = linked_interactions[:100]
        current_id = task.get("current_interaction_id")
        if current_id and not any(item["interaction_id"] == current_id for item in linked_interactions):
            try:
                linked_interactions.append(self.service.tasks.get_task_interaction(
                    task_id=task_id,
                    user_subject=account["user_subject"],
                    interaction_id=current_id,
                ))
            except TaskNotFound:
                # Never turn a stale or foreign task pointer into an unscoped
                # interaction lookup. Only the exact owned link may be shown.
                pass
        observations = []
        login_instance = None
        for linked in linked_interactions:
            try:
                response = self.service.get_interaction(
                    user_subject=account["user_subject"],
                    interaction_id=linked["interaction_id"],
                )
                interaction = response["interaction"]
                if (interaction["type"] == "credential" and interaction["display"].get("systemId") == "oa"
                        and interaction["state"] == "expired" and linked["interaction_id"] == current_id):
                    login_instance = self.store.task_host(account, task_id)["instance_id"]
                observations.append(
                    {
                        **interaction,
                        "presentation": {},
                        "linkedAt": linked["linked_at"],
                        "lastObservedAt": linked["last_observed_at"],
                    }
                )
            except (KeyError, PermissionError, RuntimeError):
                continue
        if observations and task["status"] in ACTIVE_TASK_STATUSES:
            # Observing an expired or consumed card can retire the original task.
            task = self.service.tasks.get_task(task_id, user_subject=account["user_subject"])
        plan = self.service.task_plans.get_for_task(
            parent_task_id=task_id,
            user_subject=account["user_subject"],
        )
        batch = self.service.tasks.get_batch_for_task(
            parent_task_id=task_id,
            user_subject=account["user_subject"],
        )
        interactions = []
        for card in observations:
            if not _can_present_task_card(task, card, plan, batch):
                interactions.append(card)
                continue
            try:
                binding = self.store.task_host(account, task_id)
                if plan and any(step.get("capability_name") == "taihua.work_log.create.prepare"
                                and step.get("interaction_id") == card["interactionId"] for step in plan["steps"]):
                    # A task ID from history is never a grant to issue a fresh presentation.
                    from agentbridge.core.task_plan_validation import PlanValidationError
                    try:
                        self.service.validate_task_plan_execution(plan)
                    except PlanValidationError:
                        interactions.append(card)
                        continue
                presented = self.service.present_interaction(
                    user_subject=account["user_subject"],
                    agent_host=binding["host_type"],
                    endpoint_key=binding["endpoint_key"],
                    interaction_id=card["interactionId"],
                    continuous_flow=True,
                )["interaction"]
            except (KeyError, PermissionError, RuntimeError):
                continue
            if presented.get("taskId") != task_id or presented.get("interactionId") != card["interactionId"]:
                continue
            card.update(presented)
            if card["state"] != "pending":
                card["presentation"] = {}
            interactions.append(card)
        interaction = next((card for card in interactions if card["interactionId"] == task["current_interaction_id"]), None)
        from agentbridge.core.actionable_results import preparation_source_task_ids
        with self.service.tasks._connect() as connection:
            actionable_sources = preparation_source_task_ids(connection, account["user_subject"], task_id, service=self.service)
        from agentbridge.workspace.credential_health import preparation_health
        delivery = preparation_health(self.service, task)
        business = self._business_task_presentation(account, task, interactions)
        from agentbridge.core.oa_batch_remaining import remaining_presentation
        from agentbridge.workspace.oa_history import grouping as history_grouping, presentation as history_presentation
        history_query = history_presentation(self.service, account["user_subject"], task_id)
        grouping = history_grouping(self.service, account["user_subject"], task, history_query, plan=plan, batch=batch)
        return {
            "task": self._public_tasks(account, [task])[0],
            **({"expiredOaLoginInstance": login_instance} if login_instance and task["status"] == "expired" else {}),
            "oaHistoryQuery": history_query,
            **({"oaHistoryGrouping": grouping} if grouping is not None else {}),
            "actionableResults": self.actionable_results(account, task_id),
            "actionableSourceTaskIds": actionable_sources,
            "preparationHealth": delivery,
            "skill": self.service.skills.task_presentation(account["user_subject"], task_id),
            "feedback": self.service.skill_authoring.workbench.task_feedback(account["user_subject"], task_id),
            "plan": task_plan_response(plan) if plan is not None else None,
            "events": [_public_event(event) for event in events],
            "artifacts": [self._artifact_projection(account, item) for item in artifacts],
            "interaction": interaction,
            "interactions": interactions,
            "interactionsHasMore": interactions_have_more,
            "interactionHistoryLimit": 100,
            "batch": workspace_batch_projection(batch),
            **({"oaBatchRemaining":remaining_presentation(self.service, account["user_subject"], task_id)} if batch else {}),
            **business,
            **({"artifactsHasMore": artifacts_have_more, "historyIncluded": False} if not include_history else {}),
        }

    def _business_task_presentation(self, account: dict, task: dict, interactions: list[dict]) -> dict:
        """Display durable confirmations without rewriting the original contracts.

        A trusted business-view entry identifies the one-confirmation form; only
        its task- and owner-bound decision proves that confirmation was recorded.
        No form values, authorization IDs, error messages or source JSON escape.
        """
        user_subject, task_id = account["user_subject"], task["task_id"]
        inputs = {item["interactionId"]: item for item in interactions
                  if item.get("type") == "business_input"
                  and item.get("display", {}).get("businessView", {}).get("schemaVersion")
                  == "agentbridge.business-view.v1"}
        result = {}
        decisions, operation_linked = [], False
        if inputs:
            with self.service.tasks._connect() as connection:
                rows = connection.execute(
                    "SELECT i.interaction_id,i.resume_json,s.schema_json,d.created_at AS confirmed_at,"
                    "d.interaction_id AS authorization_interaction_id,a.authorization_id,"
                    "a.state AS authorization_state,a.commit_operation_id,a.consumed_at,"
                    "a.capability_name AS authorization_capability,a.capability_version AS authorization_version "
                    "FROM task_interactions t "
                    "JOIN interactions i ON i.interaction_id=t.interaction_id AND i.user_subject=t.user_subject "
                    "JOIN field_submissions s ON s.submission_id=i.resource_id AND s.user_subject=i.user_subject "
                    "LEFT JOIN business_draft_decisions d ON d.source_submission_id=s.submission_id "
                    "AND d.user_subject=t.user_subject AND d.task_id=t.task_id "
                    "LEFT JOIN write_authorizations a ON a.authorization_id=d.authorization_id AND a.user_subject=d.user_subject "
                    "WHERE t.task_id=? AND t.user_subject=? AND i.interaction_type='business_input' "
                    "ORDER BY i.created_at DESC LIMIT 100", (task_id, user_subject)).fetchall()
                if task.get("status") == "failed":
                    operation_linked = connection.execute(
                        "SELECT 1 FROM task_operations WHERE task_id=? AND user_subject=? AND operation_id=?",
                        (task_id, user_subject, task.get("current_operation_id"))).fetchone() is not None
            for row in rows:
                item = inputs.get(row["interaction_id"])
                if item is None or json.loads(row["resume_json"]).get("businessDraft") != "v1":
                    continue
                recorded = row["confirmed_at"] is not None
                # A legacy submit may have used a once-capable form without a
                # draft decision. Its completed history keeps the old meaning.
                if recorded or item.get("state") in {"pending", "processing"}:
                    item["confirmation"] = {"mode": "single", "state": "recorded" if recorded else "pending"}
                if recorded:
                    decisions.append(row)
                    for authorization in interactions:
                        if (authorization.get("interactionId") == row["authorization_interaction_id"]
                                and authorization.get("type") == "execution_authorization"):
                            authorization["confirmation"] = {"mode": "single", "state": "recorded",
                                "sourceInteractionId": row["interaction_id"]}
                schema = json.loads(row["schema_json"])
                title = (schema.get("review") or {}).get("title")
                if not result.get("businessTitle") and isinstance(title, str) and title.strip():
                    batch = (task.get("summary") or {}).get("batch") or {}
                    if not batch or batch.get("totalCount") == 1:
                        result["businessTitle"] = _safe_text(title, 300)
        operation_id = task.get("current_operation_id")
        # An in-flight commit is linked by the host only after it returns. Even
        # when progress storage fails, its exact owned decision/input binding
        # identifies the current attempt without inventing a phase or replay.
        if decisions and task.get("status") not in {"succeeded", "failed", "outcome_unknown", "canceled", "expired"}:
            with self.service.tasks._connect() as connection:
                for decision in decisions:
                    if decision["authorization_state"] not in {"approved", "consumed"}:
                        continue
                    exact_input = json.dumps({"authorization_id":decision["authorization_id"]},
                        ensure_ascii=False, sort_keys=True, separators=(",", ":"))
                    running = connection.execute("SELECT operation_id FROM operations WHERE user_subject=? AND capability_name=? "
                        "AND capability_version=? AND input_hash=? AND status='running' AND created_at>=? ORDER BY created_at DESC LIMIT 1",
                        (user_subject, decision["authorization_capability"], decision["authorization_version"],
                         hashlib.sha256(exact_input.encode()).hexdigest(), decision["confirmed_at"])).fetchone()
                    if running and (decision["authorization_state"] == "approved" or decision["commit_operation_id"] == running["operation_id"]):
                        operation_id = running["operation_id"]
                        break
        from agentbridge.core.business_execution_progress import pending_progress
        progress = pending_progress(self.service.tasks, user_subject=user_subject, task_id=task_id)
        if progress:
            observed_operation = self.service.operations.get(progress["operationId"])
            previous = self.service.operations.get(operation_id) if operation_id else None
            if previous is None or observed_operation["created_at"] >= previous["created_at"]:
                operation_id = progress["operationId"]
        if operation_id:
            operation = self.service.operations.get(operation_id)
            if operation.get("user_subject") == user_subject:
                execution = _public_business_execution(operation, task)
                if execution:
                    if operation["status"] == "running":
                        execution.update(operationId=operation_id, requestId=operation["request_id"],
                            operationStartedAt=operation["created_at"])
                        if not progress or progress["operationId"] != operation_id:
                            execution["phase"] = "awaiting_progress"
                    if progress and progress["operationId"] == operation_id:
                        execution.update(operationId=operation_id, requestId=operation["request_id"],
                            operationStartedAt=operation["created_at"], actualPhase=progress["phase"],
                            phaseStartedAt=progress["phaseStartedAt"], phaseObservedAt=progress["phaseObservedAt"],
                            observedPhases=progress["observedPhases"])
                        if operation["status"] == "running" and task.get("status") not in {"succeeded", "failed", "outcome_unknown", "canceled", "expired"}:
                            execution["phase"] = {"verification_completed":"verifying_result"}.get(progress["phase"], progress["phase"])
                        if "request_observed" in progress["observedPhases"]:
                            execution["requestObserved"] = True
                        if operation["status"] == "running":
                            if "submission_invoked" in progress["observedPhases"]:
                                execution["submissionState"] = "invoked"
                            elif "submission_scheduled" in progress["observedPhases"]:
                                execution["submissionState"] = "scheduled"
                    if operation_linked and any(_unconsumed_pending_attempt(operation, row) for row in decisions):
                        execution.update(phase="not_submitted", reason="pre_submit_validation_failed")
                    result["businessExecution"] = execution
                    if execution.get("readOnlyQuery") == "oa_pending" and task.get("status") == "outcome_unknown":
                        from agentbridge.core.oa_pending_recovery import pending_recovery_presentation
                        recovery = pending_recovery_presentation(self.service, subject=user_subject, task_id=task_id)
                        result["oaPendingRecovery"] = recovery
                        result["oaPendingRecoveryAvailable"] = recovery["canProbe"]
        result["businessTiming"] = self._business_journey_timing(user_subject, task, operation_id, progress)
        return result

    def _business_journey_timing(self, subject, task, operation_id, progress):
        """Read existing durable boundaries; never infer a missing event time."""
        command = (task.get("summary") or {}).get("command") or {}
        stages = [{"stage":"task_created", "observedAt":task["created_at"]}]
        requested = _public_observation_time(command.get("requestedAt"))
        if requested:
            stages.append({"stage":"preparation_requested", "observedAt":requested})
        with self.service.tasks._connect() as connection:
            ready = connection.execute("SELECT MAX(i.created_at) FROM task_interactions t JOIN interactions i "
                "ON i.interaction_id=t.interaction_id AND i.user_subject=t.user_subject "
                "WHERE t.task_id=? AND t.user_subject=? AND i.interaction_type='business_input'",
                (task["task_id"], subject)).fetchone()[0]
            decision = connection.execute("SELECT MAX(created_at) FROM business_draft_decisions WHERE task_id=? AND user_subject=?",
                (task["task_id"], subject)).fetchone()[0]
        if ready:
            stages.append({"stage":"form_ready", "observedAt":ready})
        if decision and (not ready or decision >= ready):
            stages.append({"stage":"decision_recorded", "observedAt":decision})
        operation = self.service.operations.get(operation_id) if operation_id else None
        if operation:
            stages.append({"stage":"operation_started", "observedAt":operation["created_at"]})
            if operation.get("finished_at"):
                stages.append({"stage":"operation_terminal", "observedAt":operation["finished_at"]})
        stages.extend({"stage":item["phase"], "observedAt":item["observedAt"]} for item in (progress or {}).get("stages", []))
        expected = ["task_created"]
        if command:
            expected.append("preparation_requested")
        if ready or decision:
            expected.extend(["form_ready", "decision_recorded"])
        from agentbridge.adapters.seeyon_pending_actions import PendingActionContractMismatch
        from agentbridge.core.write_catalog import _TRUSTED_WRITE_DEFINITIONS
        pending_commits = {item["commit_capability"] for item in _TRUSTED_WRITE_DEFINITIONS.values()
                           if item["contract_error"] is PendingActionContractMismatch}
        if operation and (operation["capability_name"] in pending_commits or progress) and decision:
            expected.extend(["operation_started", "waiting_business_page", "final_revalidation", "submission_scheduled", "verifying_result"])
        if task["status"] in {"succeeded", "failed", "outcome_unknown", "canceled", "expired", "partially_succeeded"} and operation:
            expected.append("operation_terminal")
        present = {item["stage"] for item in stages}
        return {"schemaVersion":"agentbridge.business-timing.v1", "taskId":task["task_id"],
            "operationId":operation_id, "requestId":operation.get("request_id") if operation else command.get("commandKey"),
            "clockSource":"central.wall", "status":task["status"], "stages":stages,
            "missingStages":[stage for stage in expected if stage not in present]}

    def task_projections(self, account: dict, task_ids: list[str], *, versions: list[int] | None = None) -> dict:
        if not isinstance(task_ids, list) or not 1 <= len(task_ids) <= 32:
            raise ValueError("task ids must contain between 1 and 32 identifiers")
        if versions is not None and (not isinstance(versions, list) or len(versions) != len(task_ids)
                or any(not isinstance(value, int) or isinstance(value, bool) or value < 0 for value in versions)):
            raise ValueError("versions must match the bounded task identifiers")
        normalized = []
        for task_id in task_ids:
            if not isinstance(task_id, str):
                raise ValueError("task id must be a UUID")
            try:
                canonical = str(UUID(task_id))
            except (ValueError, AttributeError) as exc:
                raise ValueError("task id must be a UUID") from exc
            if canonical != task_id.lower():
                raise ValueError("task id must be a UUID")
            if canonical not in normalized:
                normalized.append(canonical)
        visible = self.service.tasks.workspace_task_ids(user_subject=account["user_subject"], task_ids=normalized,
                                                       task_scope=self.store.view_task_scope(account))
        items, unavailable = [], []
        for task_id in normalized:
            if task_id not in visible:
                unavailable.append(task_id)
                continue
            try:
                # Version hints never bypass live access, presentation expiry,
                # actionable source TTL or a freshly signed active interaction.
                detail = self._task_projection(account, task_id, include_history=False)
            except (KeyError, PermissionError):
                unavailable.append(task_id)
                continue
            items.append({"taskId": task_id, "version": detail["task"]["version"],
                          "unchanged": False, "detail": detail})
        return {"items": items, "unavailableTaskIds": unavailable}

    def history_page(self, account: dict, *, before_created_at: str | None = None,
                     before_kind: str | None = None, before_id: str | None = None,
                     limit: int = 32, message_max_sequence: int | None = None) -> dict:
        cursor = (before_created_at, before_kind, before_id)
        if any(value is not None for value in cursor):
            if not all(value is not None for value in cursor):
                raise ValueError("all workspace history cursor fields are required")
            if (not isinstance(before_created_at, str) or len(before_created_at) > 40
                    or not re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{1,6})?(?:\+00:00|Z)", before_created_at)):
                raise ValueError("workspace history cursor timestamp must be UTC ISO-8601")
            # Preserve stored fractional precision: a cursor is a keyset key,
            # so normalizing .000000 away would skip rows tied at that instant.
            before_created_at = before_created_at.replace("Z", "+00:00")
            datetime.fromisoformat(before_created_at)
            if before_kind not in {"message", "task"}:
                raise ValueError("workspace history cursor kind is invalid")
            if not isinstance(before_id, str) or str(UUID(before_id)) != before_id:
                raise ValueError("workspace history cursor id must be a canonical UUID")
        limit = min(max(int(limit), 1), 32)
        rows = self.service.tasks.list_workspace_history(
            user_subject=account["user_subject"], before_created_at=before_created_at,
            before_kind=before_kind, before_id=before_id, limit=limit + 1,
            message_max_sequence=message_max_sequence, chat_endpoints=self.store.visible_chat_endpoints(account),
            task_scope=self.store.view_task_scope(account))
        has_more, selected = len(rows) > limit, rows[:limit]
        # Rows descend from newest to oldest. Workspace admission records its
        # question before a task; asynchronous channel projections may arrive
        # after that task completes and cannot define the same turn boundary.
        # Trimmed rows stay behind the actual returned cursor for the next
        # page. With no user boundary, return the bounded slice unchanged so
        # large single turns and task-only histories always make progress.
        oldest_user = next((index for index in range(len(selected) - 1, -1, -1)
                            if selected[index]["kind"] == "message"
                            and selected[index]["message"].get("role") == "user"), None)
        if oldest_user is not None and oldest_user < len(selected) - 1:
            try:
                origin = self.service.tasks.get_endpoint(
                    selected[oldest_user]['message']['source_endpoint_id'], user_subject=account['user_subject'])
            except (TaskNotFound, ValueError):
                origin = {}
            if origin.get('client_type') in {'web','webchat'} and origin.get('account_id') == account['account_id']:
                selected = selected[:oldest_user + 1]
                has_more = True
        messages = self._project_timeline_entries(account,
            [row["message"] for row in reversed(selected) if row["kind"] == "message"])
        task_ids = [row["id"] for row in selected if row["kind"] == "task"]
        projections = self.task_projections(account, task_ids) if task_ids else {
            "items": [], "unavailableTaskIds": []}
        return {"schemaVersion": "agentbridge.workspace-history.v1",
                "timeline": {"items": messages},
                "cards": [item["detail"] for item in projections["items"]],
                "unavailableTaskIds": projections["unavailableTaskIds"],
                "hasMore": has_more,
                "nextCursor": {"createdAt": selected[-1]["created_at"],
                               "kind": selected[-1]["kind"], "id": selected[-1]["id"]}
                if has_more else None}

    def current(self, account: dict, *, active_limit=20, recent_limit=8, message_limit=80,
                history_limit=0) -> dict:
        active_limit = min(max(int(active_limit), 1), 20)
        recent_limit = min(max(int(recent_limit), 0), 8)
        message_limit = min(max(int(message_limit), 1), 80)
        # Watermarks precede every snapshot read. Bound chat to this watermark;
        # subsequent commits are replayed by SSE, including an explicit zero.
        timeline_cursor = self.timeline_cursor(account)
        event_cursor = self.event_cursor(account)
        history_limit = min(max(int(history_limit), 0), 32)
        task_scope = self.store.view_task_scope(account)
        if history_limit:
            history = self.history_page(account, limit=history_limit, message_max_sequence=timeline_cursor)
            active = self.service.tasks.list_tasks(user_subject=account["user_subject"], active_only=True,
                                                   limit=active_limit + 1, task_scope=task_scope)
            known = {card["task"]["task_id"] for card in history["cards"]} | set(history["unavailableTaskIds"])
            extra_ids = [task["task_id"] for task in active[:active_limit] if task["task_id"] not in known]
            extra = self.task_projections(account, extra_ids) if extra_ids else {"items": [], "unavailableTaskIds": []}
            messages = history["timeline"]["items"]
            return {"schemaVersion": "agentbridge.workspace-current.v1",
                    "cards": history["cards"] + [item["detail"] for item in extra["items"]],
                    "unavailableTaskIds": history["unavailableTaskIds"] + extra["unavailableTaskIds"],
                    "timeline": {"items": messages, "cursor": timeline_cursor,
                                 "oldestSequence": min((entry["sequence"] for entry in messages), default=None),
                                 "hasMore": history["hasMore"]},
                    "history": {key: history[key] for key in ("schemaVersion", "hasMore", "nextCursor")},
                    "dispatches": {"items": self.list_chat_dispatches(account, active_only=True, limit=20)},
                    "cursors": {"timeline": timeline_cursor, "event": event_cursor},
                    "hasMoreActive": len(active) > active_limit, "hasMoreRecent": history["hasMore"]}
        active = self.service.tasks.list_tasks(user_subject=account["user_subject"], active_only=True,
                                               limit=active_limit + 1, task_scope=task_scope)
        recent = self.service.tasks.list_tasks(user_subject=account["user_subject"], terminal_only=True,
                                               limit=recent_limit + 1, task_scope=task_scope) if recent_limit else []
        selected = active[:active_limit] + recent[:recent_limit]
        projections = self.task_projections(account, [task["task_id"] for task in selected]) if selected else {
            "items": [], "unavailableTaskIds": []}
        messages = self.list_timeline(account, entry_type="chat_message", before_sequence=timeline_cursor + 1,
                                      limit=message_limit + 1)
        more_messages = len(messages) > message_limit
        messages = messages[-message_limit:]
        return {"schemaVersion": "agentbridge.workspace-current.v1",
                "cards": [item["detail"] for item in projections["items"]],
                "unavailableTaskIds": projections["unavailableTaskIds"],
                "timeline": {"items": messages, "cursor": timeline_cursor,
                             "oldestSequence": messages[0]["sequence"] if messages else None,
                             "hasMore": more_messages},
                "dispatches": {"items": self.list_chat_dispatches(account, active_only=True, limit=20)},
                "cursors": {"timeline": timeline_cursor, "event": event_cursor},
                "hasMoreActive": len(active) > active_limit, "hasMoreRecent": len(recent) > recent_limit}

    def actionable_results(self, account: dict, task_id: str) -> list[dict]:
        from agentbridge.core.actionable_results import list_actionable_results
        return list_actionable_results(self.service, account["user_subject"], task_id, include_partial=True)

    def next_oa_history_page(self, account: dict, task_id: str, body: dict) -> dict:
        self.require_task_origin(account, task_id)
        from agentbridge.workspace.oa_history import next_page
        return next_page(self.service, account, task_id, body)

    def prepare_selected_results(self, account: dict, task_id: str, body: dict) -> dict:
        self.require_task_origin(account, task_id)
        from agentbridge.core.actionable_results import queue_preparation
        with self._time_business_action(account, "selection", body, task_id) as timing:
            result = queue_preparation(self.service, account, task_id, body)
            timing["task_id"] = result["taskId"]
            return self._queued_command(account, result)

    def probe_oa_pending_recovery(self, account: dict, task_id: str, body: dict) -> dict:
        from agentbridge.core.oa_pending_recovery import probe_unknown_pending
        original = self.require_task_origin(account, task_id)
        self._validate_oa_recovery_body(body, prepare=False)
        self.service.require_task_result_access(user_subject=account["user_subject"], task_id=task_id)
        with self._time_business_action(account, "recovery_probe", body, task_id):
            result = probe_unknown_pending(self.service, subject=account["user_subject"], task_id=task_id,
                request_key=body["requestKey"], endpoint_id=original["endpoint_id"])
            return self._public_oa_recovery(result)

    def prepare_oa_pending_recovery(self, account: dict, task_id: str, body: dict) -> dict:
        from agentbridge.core.oa_pending_recovery import prepare_recovery_attempt
        original = self.require_task_origin(account, task_id)
        self._validate_oa_recovery_body(body, prepare=True)
        self.service.require_task_result_access(user_subject=account["user_subject"], task_id=task_id)
        with self._time_business_action(account, "recovery_prepare", body, task_id) as timing:
            result = prepare_recovery_attempt(self.service, subject=account["user_subject"], task_id=task_id,
                assessment_id=body["assessmentId"], assessment_hash=body["assessmentHash"],
                expected_revision=body["expectedRevision"], request_key=body["requestKey"],
                acknowledgement=body["acknowledgement"], endpoint_id=original["endpoint_id"])
            timing["task_id"] = result.get("taskId", task_id)
            return self._public_oa_recovery(result)

    @contextmanager
    def _time_business_action(self, account, kind, body, task_id=None):
        started, started_at = time.perf_counter(), datetime.now(timezone.utc).isoformat()
        timing = {"task_id":task_id}
        status = "failed"
        try:
            yield timing
            status = "succeeded"
        finally:
            self.performance.record_action(account, kind, body.get("requestKey") if isinstance(body, dict) else None,
                started=started, started_at=started_at, task_id=timing["task_id"], status=status)

    @staticmethod
    def _validate_oa_recovery_body(body: dict, *, prepare: bool) -> None:
        from agentbridge.core.oa_pending_recovery import ACK_VERSION
        fields = {"requestKey", "assessmentId", "assessmentHash", "expectedRevision", "acknowledgement"} if prepare else {"requestKey"}
        if not isinstance(body, dict) or set(body) != fields:
            raise ValueError("原事项核对请求字段无效。")
        if not isinstance(body["requestKey"], str) or not re.fullmatch(r"[a-zA-Z0-9_:-]{16,128}", body["requestKey"]):
            raise ValueError("原事项核对请求标识无效。")
        if prepare and (not isinstance(body["assessmentId"], str)
                or not re.fullmatch(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", body["assessmentId"])
                or not isinstance(body["assessmentHash"], str) or not re.fullmatch(r"sha256:[0-9a-f]{64}", body["assessmentHash"])
                or not isinstance(body["expectedRevision"], int) or isinstance(body["expectedRevision"], bool)
                or body["expectedRevision"] < 1 or body["acknowledgement"] != ACK_VERSION):
            raise ValueError("请先核对原事项，并明确确认重新准备的风险。")

    @staticmethod
    def _public_oa_recovery(result: dict) -> dict:
        # The core owns the assessment. Never expose its persisted principal,
        # original authorization, captured materials or recovery plan here.
        allowed = {"status", "assessmentId", "assessmentHash", "revision", "observedAt", "expiresAt", "reason",
            "canPrepare", "previousOutcome", "recoveryTaskId", "taskId", "originalTaskId"}
        public = {key: value for key, value in result.items() if key in allowed}
        if isinstance(result.get("doneCoverage"), str) and result["doneCoverage"] in {"complete", "partial", "incomplete", "unknown"}:
            public["doneCoverage"] = result["doneCoverage"]
        if isinstance(result.get("childPreparation"), str) and result["childPreparation"] in {"retryable", "ready", "locked"}:
            public["childPreparation"] = result["childPreparation"]
        public["canExecute"] = False
        return public

    def query_oa_pending(self, account: dict, body: dict) -> dict:
        from agentbridge.core.quick_queries import queue_query
        with self._time_business_action(account, "query", body) as timing:
            result = queue_query(self.service, account, body)
            timing["task_id"] = result["taskId"]
            message_key = result.pop("userMessageKey", None)
            response = self._queued_command(account, result)
            if message_key:
                entry = self.service.tasks.get_timeline_message(user_subject=account["user_subject"], message_key=message_key)
                endpoint = self.service.tasks.get_endpoint(entry["source_endpoint_id"], user_subject=account["user_subject"])
                response["userMessage"] = _public_timeline_entry(entry, source=endpoint, is_origin=True)
            return response

    def query_oa_batch_remaining(self, account: dict, task_id: str, body: dict) -> dict:
        self.require_task_origin(account, task_id)
        from agentbridge.core.oa_batch_remaining import queue_remaining_query
        with self._time_business_action(account, "query", body) as timing:
            queued = queue_remaining_query(self.service, account, task_id, body)
            timing["task_id"] = queued["taskId"]
            return self._queued_command(account, queued)

    def _queued_command(self, account: dict, result: dict) -> dict:
        queued_task = self.service.tasks.get_task(result["taskId"], user_subject=account["user_subject"])
        try:
            requested_at = queued_task["summary"]["command"]["requestedAt"]
            governance = self.service.runtime_governance
            trace, _ = governance.ensure_trace(user_subject=account["user_subject"], task_id=result["taskId"],
                request_id=result["commandKey"], origin_endpoint_id=queued_task["origin_endpoint_id"],
                host_type=queued_task["agent_host"], request_kind="interaction", lock_timeout=.02)
            governance.record_timing(trace_id=trace["trace_id"], stage="workspace.preparation.queued",
                started_at=requested_at, finished_at=requested_at, duration_ms=0,
                metadata={"clockSource": "central.wall", "measurementKind": "event", "requestId": result["commandKey"]},
                dedupe_key="preparation-queued:" + result["commandKey"])
        except Exception as exc:
            _LOG.debug("Workspace preparation timing unavailable: %s", type(exc).__name__)
        # The HTTP request records an intent. Only the original host obtains a
        # coordinator lease and prepares the fixed, source-bound business action.
        if (self.gateway is not None or self.host_routes) and queued_task["summary"]["command"]["state"] == "pending":
            with self._dispatch_workers_lock:
                if result["taskId"] not in self._preparation_workers and len(self._preparation_queue) < 32:
                    self._preparation_queue[result["taskId"]] = (dict(account), dict(result))
                    self._start_preparation_workers_locked()
        return {**result, "detail": self.task_detail(account, result["taskId"])}

    def _start_preparation_workers_locked(self) -> None:
        while self._preparation_queue and len(self._preparation_workers) < 4 and not self._dispatch_stop.is_set():
            task_id = next(iter(self._preparation_queue))
            account, command = self._preparation_queue.pop(task_id)
            worker = threading.Thread(target=self._wake_preparation, args=(account, command), daemon=True)
            self._preparation_workers[task_id] = worker
            worker.start()

    def _wake_preparation(self, account: dict, command: dict) -> None:
        try:
            host = self.store.task_host(account, command["taskId"])
            if host["instance_id"] == LEGACY_INSTANCE_ID:
                grant = self.store.issue_gateway_grant(account["account_id"])
                self._gateway().call("agentbridge.task.wake", {
                    "sessionKey": grant["session_key"], "endpointKey": grant["endpoint_key"],
                    "grant": grant["grant"], "taskId": command["taskId"], "commandKey": command["commandKey"],
                }, timeout_seconds=60)
            else:
                self._bound_client(host).prepare_command(host, command["taskId"], command["commandKey"])
            self._record_preparation_delivery(account, command, "accepted")
        except Exception as exc:
            code = exc.code if isinstance(exc, GatewayRequestError) else "unavailable"
            self._record_preparation_delivery(account, command, code if code in {"FORBIDDEN", "UNAUTHORIZED", "MCP_HTTP_401", "HTTP_401"} else "unavailable")
            # The committed command remains recoverable through the host runtime
            # channel. Never execute a business action from this worker.
            _LOG.debug("Workspace preparation wake unavailable: %s", type(exc).__name__)
        finally:
            with self._dispatch_workers_lock:
                self._preparation_workers.pop(command["taskId"], None)
                self._start_preparation_workers_locked()

    def _record_preparation_delivery(self, account, command, code):
        from agentbridge.workspace.credential_health import record_delivery
        try:
            record_delivery(self.service, account, command, code)
        except Exception as exc:
            _LOG.warning("Preparation delivery diagnostic unavailable: %s", type(exc).__name__)

    def skill_load_feedback(self, account: dict, event_id: str, body: dict) -> dict:
        if not isinstance(body, dict) or set(body) != {"rating", "comment", "requestKey"}:
            raise ValueError("使用反馈只能包含评价、说明和请求标识。")
        receipt = self.service.skill_authoring.workbench.record_load_feedback(account['user_subject'], event_id,
            rating=body['rating'], comment=body['comment'], request_key=body['requestKey'])
        return {'feedback': {'available': False, 'receipt': receipt}}

    def task_feedback(self, account: dict, task_id: str, body: dict) -> dict:
        self.require_task_origin(account, task_id)
        if not isinstance(body, dict) or set(body) != {"rating", "comment", "requestKey"}:
            raise ValueError("原任务反馈只能包含评价、补充说明和请求标识。")
        receipt = self.service.skill_authoring.workbench.record_task_feedback(account["user_subject"], task_id,
            rating=body["rating"], comment=body["comment"], request_key=body["requestKey"])
        return {"feedback": {"available": False, "receipt": receipt}}

    def artifact_history(self, account: dict, *, limit: int = 20) -> list[dict]:
        limit = min(max(int(limit), 1), 50)
        artifacts = self.service.tasks.list_user_artifacts(
            user_subject=account["user_subject"], task_scope=self.store.view_task_scope(account),
            limit=min(max(limit * 10, 100), 500),
        )
        artifacts.sort(
            key=lambda item: str(item.get("updated_at") or ""),
            reverse=True,
        )
        grouped: dict[str, list[dict]] = {}
        for artifact in artifacts:
            grouped.setdefault(artifact["task_id"], []).append(artifact)
        items = []
        for task_id, task_artifacts in grouped.items():
            if len(items) >= limit:
                break
            try:
                self.service.require_task_result_access(user_subject=account["user_subject"], task_id=task_id)
                task = self.service.tasks.get_task(task_id, user_subject=account["user_subject"])
            except (KeyError, PermissionError):
                continue
            task_artifacts.sort(
                key=lambda item: (
                    str(item.get("created_at") or ""),
                    str(item.get("artifact_id") or ""),
                )
            )
            items.append(
                {
                    "task": self._public_tasks(account, [task])[0],
                    "plan": None,
                    "events": [],
                    "artifacts": [
                        self._artifact_projection(account, item) for item in task_artifacts
                    ],
                    "interaction": None,
                }
            )
        return items

    def analytics_report(self, account: dict, report_id: str) -> dict:
        raise WorkspaceArtifactError('CAPABILITY_RETIRED', '旧数据库报告入口已退役。请重新查询导出。')

    def _database_reports(self, subject, source_id, task_id):
        from agentbridge.core.business_skills import SkillRejected
        from agentbridge.database.independent import IndependentDatabase, DatabaseRejected
        from agentbridge.database.reports import Reports

        def check_query(query_capability):
            try:
                self.service.require_task_result_access(user_subject=subject, task_id=task_id)
                for capability in ('database.report.download', query_capability):
                    self.service.validate_skill_task(subject, task_id, capability=capability, source_id=source_id)
            except (SkillRejected, PermissionError, KeyError):
                raise DatabaseRejected('DATABASE_REPORT_DENIED') from None

        return Reports(IndependentDatabase(self.service.home), check_query=check_query if task_id else None)

    def database_report(self, account: dict, source_id: str, report_id: str, *, artifact_id=None) -> dict:
        from agentbridge.database.independent import DatabaseRejected
        subject = account['user_subject']
        try:
            links = self.service.tasks.database_report_artifacts(subject, source_id, report_id)
            if artifact_id is not None:
                if artifact_id not in links:
                    raise DatabaseRejected('DATABASE_REPORT_DENIED')
                task = links[artifact_id]
            else:
                if len(links) > 1:
                    raise DatabaseRejected('DATABASE_REPORT_DENIED')
                task = next(iter(links.values()), None)
            return self._database_reports(subject, source_id, task).web_download(subject, source_id, report_id)
        except PermissionError as exc:
            raise WorkspaceArtifactError('DATABASE_REPORT_DENIED', '此文件不可下载，请检查权限或重新导出。') from exc
        except DatabaseRejected as exc:
            raise WorkspaceArtifactError(str(exc),'此文件不可下载，请检查权限或重新导出。') from exc

    def database_original(self, account: dict, source_id: str, log_id: str) -> dict:
        from agentbridge.database.independent import IndependentDatabase
        return IndependentDatabase(self.service.home).read_original(account['user_subject'], source_id, log_id)

    def _database_artifact_identity(self, account: dict, artifact: dict) -> tuple[str, str]:
        match = re.fullmatch(r"/api/database/reports/([a-z][a-z0-9_-]{0,63})/([0-9a-f]{32})/download", str(artifact.get("download_url") or ""))
        if not match:
            raise WorkspaceArtifactError("DATABASE_REPORT_UNAVAILABLE", "原报告记录不可用，请重新查询导出。")
        owned = self.service.tasks.get_artifact(task_id=artifact["task_id"], artifact_id=artifact["artifact_id"],
            user_subject=account["user_subject"], include_source_ref=True)
        if owned.get("source_ref") != f"{match[2]}:{artifact['task_id']}":
            raise WorkspaceArtifactError("DATABASE_REPORT_UNAVAILABLE", "原报告记录不可用，请重新查询导出。")
        return match[1], match[2]

    def _artifact_projection(self, account: dict, artifact: dict) -> dict:
        result = _public_artifact(artifact)
        if artifact.get("artifact_type") != "database_csv":
            return result
        from agentbridge.database.independent import DatabaseRejected
        try:
            source_id, report_id = self._database_artifact_identity(account, artifact)
            subject = account['user_subject']
            retained = self._database_reports(subject, source_id, artifact['task_id']).describe(subject, source_id, report_id)
            if retained['download_url'] and len(self.service.tasks.database_report_artifacts(subject, source_id, report_id)) > 1:
                retained['download_url'] += '?artifact_id=' + artifact['artifact_id']
        except (DatabaseRejected, WorkspaceArtifactError, KeyError, PermissionError):
            return {**result, "state":"expired", "download_url":None,
                    "report_state":"unavailable", "can_reissue":False}
        return {**result, "state":retained["state"], "download_url":retained["download_url"],
                "expires_at":retained["download_expires_at"], "report_expires_at":retained["report_expires_at"],
                "report_state":"ready", "can_reissue":retained["can_reissue"]}

    def reissue_artifact(
        self,
        account: dict,
        *,
        task_id: str,
        artifact_id: str,
    ) -> dict:
        self.require_task_origin(account, task_id)
        self.service.require_task_result_access(user_subject=account["user_subject"], task_id=task_id)
        artifact = self.service.tasks.get_artifact(task_id=task_id, artifact_id=artifact_id,
            user_subject=account["user_subject"])
        if artifact.get("artifact_type") == "database_csv":
            from agentbridge.database.independent import DatabaseRejected
            try:
                source_id, report_id = self._database_artifact_identity(account, artifact)
                subject = account['user_subject']
                self._database_reports(subject, source_id, task_id).renew_web_download(subject, source_id, report_id)
            except DatabaseRejected as exc:
                raise WorkspaceArtifactError("DATABASE_REPORT_UNAVAILABLE", "原报告已过期或访问权限已变化，请重新查询导出。") from exc
            return self.task_detail(account, task_id)
        task = self.service.tasks.get_task(task_id, user_subject=account["user_subject"])
        if task["agent_host"] in {"pi", "nanobot"}:
            dispatch = self.store.dispatch_for_result(task, account)
            if dispatch is not None:
                binding = self.store.dispatch_binding(dispatch)
                try:
                    renewed = self._bound_client(binding).reissue_artifact(binding, dispatch, task_id, artifact_id)
                except GatewayRequestError:
                    renewed = "unavailable"
                if renewed == "renewed":
                    return self.task_detail(account, task_id)
                if renewed != "owner_required":
                    raise WorkspaceArtifactError("ARTIFACT_REISSUE_UNAVAILABLE", "原宿主暂未确认下载入口已更新，请刷新文件状态。")
                # The live signed-in owner can independently request the retained file.
        result = self.service.reissue_document_download(
            user_subject=account["user_subject"],
            task_id=task_id,
            artifact_id=artifact_id,
        )
        if result.get("status") != "succeeded":
            code = str(result.get("error", {}).get("code") or "REISSUE_FAILED")
            messages = {
                "LOGIN_REQUIRED": "对应系统登录已失效，请先登录后再重新生成下载。",
                "DOWNLOAD_NOT_FOUND": "原文件记录不存在，无法重新生成下载。",
                "DOWNLOAD_ACCESS_DENIED": "无权重新生成这份文件。",
                "DOWNLOAD_INTEGRITY_FAILED": "原文件记录校验失败，无法重新生成下载。",
                "ARTIFACT_REISSUE_UNSUPPORTED": "这个文件暂不支持重新生成下载。",
                "ARTIFACT_REISSUE_CONFLICT": "文件已在另一端更新，请刷新后重试。",
                "REPORT_REGENERATION_FAILED": "报告数据暂时无法重新读取，请稍后再试。",
            }
            raise WorkspaceArtifactError(
                code,
                messages.get(code, "重新生成文件失败，请稍后再试。"),
            )
        return self.task_detail(account, task_id)

    def continue_task(self, account: dict, task_id: str) -> dict:
        from agentbridge.core import conversation_heads, conversations
        subject = account["user_subject"]
        with self.store._connect() as db:
            if (conversation_heads.enabled(db, subject) or conversation_heads.pending(db, subject)
                    or account.get("session_id") and conversations.endpoints(db, subject)):
                conversations.changed()
        binding = self.require_task_origin(account, task_id)
        task = self.service.tasks.get_task(task_id, user_subject=account["user_subject"])
        if task.get("status") == "outcome_unknown":
            # A conversational continuation can choose a write path. Unknown
            # outcomes only expose the separate, closed read-only query action.
            raise ValueError("原提交结果仍待核对，请使用只读查询或到业务系统核对；不要重复提交。")
        response = self.service.resolve_host_task_continuation(
            user_subject=account["user_subject"],
            agent_host=binding["host_type"],
            endpoint_key=binding["endpoint_key"],
            task_id=task_id,
            reuse_selected=False,
            allow_follow_up=False,
        )
        if response.get("status") != "selected":
            raise KeyError(f"task not found: {task_id}")
        task = response["task"]
        return {
            "status": "selected",
            "task": {
                "task_id": task["taskId"],
                "title": task["title"],
                "status": task["status"],
            },
            "continuation": response["continuation"],
            "message": f"继续刚才选择的“{task['title']}”任务。",
        }

    def list_events(
        self,
        account: dict,
        *,
        after_event_id: str | None = None,
        limit: int = 100,
    ) -> list[dict]:
        return [
            _public_event(event)
            for event in self.service.tasks.list_user_events(
                user_subject=account["user_subject"],
                after_event_id=after_event_id,
                task_scope=self.store.view_task_scope(account), limit=limit,
            )
        ]

    def latest_event_id(self, account: dict) -> str | None:
        return self.service.tasks.latest_user_event_id(
            user_subject=account["user_subject"], task_scope=self.store.view_task_scope(account),
        )

    def event_cursor(self, account: dict) -> str:
        return self.service.tasks.current_user_event_cursor(
            user_subject=account["user_subject"], task_scope=self.store.view_task_scope(account),
        )

    def list_timeline(
        self,
        account: dict,
        *,
        after_sequence: int | None = None,
        before_sequence: int | None = None,
        entry_type: str | None = None,
        limit: int = 200,
    ) -> list[dict]:
        entries = self.service.tasks.list_timeline(user_subject=account["user_subject"],
            after_sequence=after_sequence, before_sequence=before_sequence, entry_type=entry_type, limit=limit,
            chat_endpoints=self.store.visible_chat_endpoints(account), task_scope=self.store.view_task_scope(account))
        return self._project_timeline_entries(account, entries)

    def _project_timeline_entries(self, account: dict, entries: list[dict]) -> list[dict]:
        from agentbridge.core.telegram_media_receipts import failure_attachment
        from agentbridge.workspace import work_log_recovery
        endpoints = {
            endpoint["endpoint_id"]: endpoint
            for endpoint in self.service.tasks.list_endpoints(
                user_subject=account["user_subject"],
                active_only=False,
                limit=100,
            )
        }
        hosts = self.store.endpoint_host_names(account["account_id"])
        attachment_ids = [item.get("attachmentId") for entry in entries
            for item in _timeline_attachments(entry)]
        media = self.service.timeline_attachments.public_metadata(user_subject=account["user_subject"],
            attachment_ids=attachment_ids)
        from agentbridge.core import actionable_results as actions
        from agentbridge.core import workspace_query_delivery as query_delivery
        from agentbridge.core.endpoint_instances import endpoint_instances
        cutoff_24h = (actions._now() - timedelta(hours=24)).isoformat()
        candidates = [e["dedupe_key"].removeprefix("message:") for e in entries
                      if e.get("entry_type") == "chat_message" and
                      endpoints.get(e.get("source_endpoint_id"), {}).get("client_type") == "telegram"
                      and str(e.get("dedupe_key") or "").startswith("message:")
                      and str(e.get("created_at") or "") >= cutoff_24h]
        reference_ids = set()
        if candidates:
            subject = account["user_subject"]
            with self.service.tasks._connect() as db:
                ownership = endpoint_instances(db, subject)
                valid_pairs = set()
                web_endpoints = [
                    ep for ep in endpoints.values()
                    if ep.get("state") == "active" and ep.get("client_type") in {"web", "webchat"}
                    and (ep.get("account_id") == account["account_id"] or ep.get("endpoint_id") == account.get("endpoint_id"))
                ]
                tg_endpoints = [
                    ep for ep in endpoints.values()
                    if ep.get("state") == "active" and ep.get("client_type") == "telegram"
                ]
                for web_ep in web_endpoints:
                    scope = ownership.get(web_ep["endpoint_id"])
                    if not scope:
                        continue
                    peers = []
                    for tg_ep in tg_endpoints:
                        if ownership.get(tg_ep["endpoint_id"]) != scope:
                            continue
                        paired = query_delivery.pair(db, subject, web_ep["endpoint_id"], tg_ep["endpoint_id"], ownership)
                        if paired:
                            peers.append((paired[0]["endpoint_id"], paired[1]))
                    if len(peers) == 1:
                        valid_pairs.add(peers[0])
                if valid_pairs:
                    for row in db.execute(
                        "SELECT entry_id, endpoint_id, authority FROM telegram_history_receipts WHERE subject=? AND message_key IN ("
                        + ",".join("?" for _ in candidates) + ")",
                        (subject, *candidates),
                    ):
                        if (row["endpoint_id"], row["authority"]) in valid_pairs:
                            reference_ids.add(row["entry_id"])
        projected = []
        for entry in entries:
            if _timeline_attachments(entry):
                entry = {**entry, "payload":{**entry["payload"], "attachments":[
                    media.get(item.get("attachmentId"), failure_attachment(item) or {"type":"image", "attachmentId":item.get("attachmentId"),
                        "fileName":item.get("fileName", "附加图片"), "state":"unavailable", "mediaUrl":None})
                    for item in _timeline_attachments(entry)]}}
            source = endpoints.get(entry.get("source_endpoint_id")) or {}
            own_web = source.get("client_type") in {"web", "webchat"} and source.get("account_id") == account["account_id"]
            public = _public_timeline_entry(entry, source=source,
                is_origin=own_web or entry.get("source_endpoint_id") == account.get("endpoint_id"))
            if (entry.get("entry_type") == "chat_message" and entry.get("role") == "assistant"
                    and source.get("agent_host")):
                public["source"]["hostType"] = source["agent_host"]
            if entry.get("source_endpoint_id") in hosts:
                public["source"]["host"] = hosts[entry["source_endpoint_id"]]
            if public["entry_id"] in reference_ids and str(entry.get("created_at") or "") >= cutoff_24h:
                public["referenceable"] = True
            if str(entry.get("created_at") or "") >= cutoff_24h:
                recovery = work_log_recovery.project(self, account, entry, source,
                                                     referenceable=public.get("referenceable") is True)
                if recovery:
                    public["workLogRecovery"] = recovery
            projected.append(public)
        return projected

    def timeline_cursor(self, account: dict) -> int:
        return self.service.tasks.latest_timeline_sequence(
            user_subject=account["user_subject"],
        )

    def timeline_attachment(self, account: dict, attachment_id: str) -> dict:
        from agentbridge.core.telegram_media_receipts import authorize_download
        authorize_download(self.service, account['user_subject'], attachment_id)
        try:
            attachment = self.service.timeline_attachments.ready_payload(
                attachment_id
            )
        except TimelineAttachmentNotFound as exc:
            raise WorkspaceArtifactError(
                "TIMELINE_ATTACHMENT_NOT_FOUND",
                "The timeline attachment was not found.",
            ) from exc
        except TimelineAttachmentExpired as exc:
            raise WorkspaceArtifactError(
                "TIMELINE_ATTACHMENT_EXPIRED",
                "The timeline attachment has expired.",
            ) from exc
        except TimelineAttachmentIntegrityError as exc:
            raise WorkspaceArtifactError(
                "TIMELINE_ATTACHMENT_INTEGRITY_FAILED",
                "The timeline attachment failed its integrity check.",
            ) from exc
        if attachment["user_subject"] != account["user_subject"]:
            raise PermissionError("timeline attachment belongs to another user")
        return attachment

    def list_endpoints(self, account: dict) -> list[dict]:
        return [
            _public_endpoint(endpoint)
            for endpoint in self.service.tasks.list_endpoints(
                user_subject=account["user_subject"],
                active_only=False,
                limit=100,
            )
        ]

    def telegram_hosts(self, account: dict) -> dict:
        from agentbridge.workspace.nanobot_gateway import pi_telegram_sender, route_specs_for
        if not self.host_routes:
            return {}
        result = {}
        for item in self.hosts.choices(account["account_id"])["items"]:
            if not item["selectable"] or item["host_type"] not in {"nanobot", "pi"}:
                continue
            with self.store._connect() as db:
                db.execute("BEGIN")
                host = self.hosts.resolve(db, account["account_id"], instance_id=item["instance_id"], existing=True)
            spec = route_specs_for(host["host_type"]).get(host["route_ref"]) or {}
            public = spec.get("telegram")
            if (spec.get("instanceId") != item["instance_id"] or host["route_ref"] not in self.host_routes
                    or not isinstance(public, dict)):
                continue
            if host["host_type"] == "pi" and (not pi_telegram_sender(spec, account["user_subject"])
                    or (spec.get("subjects") or {}).get(account["user_subject"]) != host["credential_ref"]):
                continue
            username = public.get("username")
            bot_id = str(public.get("botId", ""))
            if isinstance(username, str) and re.fullmatch(r"[A-Za-z0-9_]{5,32}", username) and re.fullmatch(r"[1-9][0-9]{1,19}", bot_id):
                result[item["instance_id"]] = {"display_name": item["display_name"], "username": username, "bot_id": bot_id}
        return result

    def telegram_links(self, account: dict) -> list[dict]:
        items = []
        hosts = self.telegram_hosts(account)
        if hosts:
            from agentbridge.workspace.telegram_pilot_links import TelegramPilotLinks
            links = TelegramPilotLinks(self.service)
            for instance_id, bot in hosts.items():
                items.append({"instance_id": instance_id, "display_name": bot["display_name"], "username": bot["username"],
                              **links.status(account["account_id"], instance_id, bot["bot_id"])})
        return items

    def telegram_link_action(self, account: dict, action: str, body: dict) -> dict:
        from agentbridge.workspace.telegram_pilot_links import TelegramPilotLinks
        fields = {"instance_id", "challenge_id", "confirmation_code"} if action == "confirm" else {"instance_id"}
        if set(body) != fields or not isinstance(body["instance_id"], str):
            raise ValueError("Telegram 绑定请求字段无效。")
        instance_id = body["instance_id"]
        bot = self.telegram_hosts(account).get(instance_id)
        if not bot:
            raise PermissionError("该实例未开放 Telegram。")
        links = TelegramPilotLinks(self.service)
        identity = (account["account_id"], instance_id, bot["bot_id"])
        if action == "confirm":
            return links.confirm(*identity, body["challenge_id"], body["confirmation_code"])
        if action in {"begin", "migrate"}:
            return links.begin(*identity, migrate=action == "migrate")
        if action == "revoke":
            return links.revoke(*identity)
        raise ValueError("未知的 Telegram 绑定操作。")

    def credential_health(self, account: dict) -> dict:
        from agentbridge.workspace.credential_health import credential_health
        try:
            host = self.store.view_host(account)
        except PermissionError:
            return {"state": "unknown", "blocked": False}
        return credential_health(self.service, account["user_subject"], host_type=host["host_type"],
                                 instance_id=None if host["instance_id"] == LEGACY_INSTANCE_ID else host["instance_id"])

    def gateway_status(self, account: dict | None = None) -> dict:
        if account is not None:
            try:
                binding = self.store.view_host(account)
            except PermissionError:
                return {"available": False, "code": "HOST_SELECTION_UNAVAILABLE"}
            if binding["instance_id"] != LEGACY_INSTANCE_ID:
                try:
                    status = self._bound_client(binding).readiness()
                except GatewayRequestError as exc:
                    status = {"available": False, "code": exc.code}
                return {**status, "instanceId": binding["instance_id"]}
        if self.gateway is None:
            return {
                "available": False,
                "code": "GATEWAY_NOT_CONFIGURED",
            }
        try:
            result = self.gateway.call(
                "system.info",
                {},
                timeout_seconds=8,
            )
        except GatewayRequestError as exc:
            return {
                "available": False,
                "code": exc.code,
            }
        return {
            "available": True,
            "version": _safe_text(
                result.get("version") if isinstance(result, dict) else None,
                80,
            ),
        }

    def chat_history(self, account: dict, *, limit: int = 100) -> dict:
        try:
            binding = self.store.view_host(account)
        except PermissionError:
            # Local account-scoped history still works when its original host is suspended.
            return {"messages": [], "sessionId": None, "source": "workspace_timeline"}
        from agentbridge.core.conversation_turns import gateway_history_managed
        origin = {"hostType": binding["host_type"], "instanceId": binding["instance_id"]}
        if (binding["instance_id"] != LEGACY_INSTANCE_ID or
                gateway_history_managed(self.store, account["user_subject"])):
            history = self.store.host_chat_history(binding, limit=limit)
            for message in history["messages"]:
                message.update(origin)
            return {**history, "source": "workspace_timeline"}
        gateway = self._gateway()
        result = gateway.call(
            "chat.history",
            {
                "sessionKey": account["openclaw_session_key"],
                "limit": min(max(int(limit), 1), 200),
                "maxChars": 200_000,
            },
            timeout_seconds=20,
        )
        from agentbridge.workspace.skill_delivery import delivered_preview_history
        result = delivered_preview_history(self.service, binding, result, account_id=account['account_id'])
        return {
            "messages": [{**message, **origin} for message in _visible_messages(result)],
            "sessionId": (
                _safe_text(result.get("sessionId"), 256)
                if isinstance(result, dict)
                else None
            ),
        }

    def chat_stream(
        self,
        account: dict,
        *,
        timeout_seconds: float = 25,
    ) -> Iterator[dict[str, Any]]:
        binding = self.store.view_host(account)
        if binding["instance_id"] != LEGACY_INSTANCE_ID:
            return iter(())
        source = self._gateway().stream(
            session_key=binding["session_key"],
            timeout_seconds=timeout_seconds,
        )
        # Old tabs can keep a private SSE reader open across a mode change.
        return ({**event, "hostType": binding["host_type"], "instanceId": binding["instance_id"]}
                for event in source if not str(event.get("runId") or "").startswith("shared:"))

    def send_chat_stream(
        self,
        account: dict,
        *,
        message: str,
        idempotency_key: str | None = None,
        attachments: list[dict] | None = None,
        skill_trial: dict | None = None,
        skill_choice: dict | None = None,
        instance_id: str | None = None,
        expected_revision: int | None = None,
        conversation: dict | None = None,
        continuation_task_id: str | None = None,
    ) -> Iterator[dict[str, Any]]:
        if self.gateway is None and not self.host_routes:
            self._gateway()
        message = str(message or "").strip()
        shared = bool(isinstance(conversation,dict) and (conversation.get("id") or "create" in conversation))
        normalized_attachments = _validated_chat_attachments(attachments, shared=shared)
        skill_trial = normalize_skill_trial(skill_trial)
        skill_choice = normalize_choice(skill_choice)
        if skill_choice and (skill_trial or continuation_task_id):
            raise ValueError("不能在试用或续办时更换助手。")
        if skill_trial is not None and (not message or len(message) > 3000 or '\0' in message or normalized_attachments):
            raise ValueError('短试用仅支持1至3000字的文本，不支持附件')
        if not message and normalized_attachments:
            message = "上传共享附件" if shared else "请处理附加图片中的内容。"
        if not message or len(message) > 20_000:
            raise ValueError("chat message is empty or too long")
        effective_key = _safe_text(idempotency_key, 128) or str(uuid4())
        dispatch, _reused = self.store.accept_chat_request(
            service=self.service,
            account_id=account["account_id"],
            user_subject=account["user_subject"],
            message=message,
            idempotency_key=effective_key,
            attachments=normalized_attachments,
            tasks=self.service.tasks,
            attachment_store=self.service.timeline_attachments,
            media_base_url=self.service.trusted_card_base_url,
            instance_id=instance_id, expected_revision=expected_revision, continuation_task_id=continuation_task_id,
            skill_trial=skill_trial,
            conversation=conversation,
            login_id=account.get('session_id'),
            skill_choice=skill_choice,
            validate_skill_choice=lambda choice: (
                verify_shared_choice if shared else verify_choice
            )(self.service, account["user_subject"], choice),
            validate_skill_trial=lambda db, trial: self.service.skill_authoring.validate_workspace_trial(
                db, account['user_subject'], trial),
        )
        self._ensure_dispatch_worker(account["account_id"], dispatch["instance_id"])
        return self._stream_host_dispatch(
            user_subject=account["user_subject"],
            dispatch_id=dispatch["dispatch_id"],
        )

    def list_chat_dispatches(
        self,
        account: dict,
        *,
        active_only: bool = True,
        limit: int = 20,
    ) -> list[dict]:
        items = []
        instance_id = self.store.view_instance_id(account)
        if instance_id is None:
            return []
        for dispatch in self.store.list_host_dispatches(
            user_subject=account["user_subject"],
            instance_id=instance_id,
            active_only=active_only,
            limit=limit,
        ):
            if dispatch["idempotency_key"].startswith("shared:"):
                continue
            try:
                message = self.service.tasks.get_timeline_message(
                    user_subject=account["user_subject"],
                    message_key=dispatch["message_key"],
                )
            except Exception:
                message = {"text": ""}
            items.append(
                {
                    "dispatchId": dispatch["dispatch_id"],
                    "instanceId": dispatch["instance_id"],
                    "hostType": dispatch["agent_host"],
                    "hasPrivateCard": dispatch["has_private_card"] and dispatch["state"] == "accepted",
                    **({"canStopGeneration": True} if dispatch["agent_host"] == "pi" and dispatch["state"] == "accepted" else {}),
                    "cardRevision": dispatch.get("card_revision"),
                    "state": dispatch["state"],
                    "runId": dispatch["accepted_run_id"],
                    "idempotencyKey": dispatch["idempotency_key"],
                    "requestMessage": message.get("text") or "",
                    "attemptCount": dispatch["attempt_count"],
                    "retryCount": dispatch["retry_count"],
                    "createdAt": dispatch["created_at"],
                    "updatedAt": dispatch["updated_at"],
                    "deadlineAt": dispatch["deadline_at"],
                    "lastErrorCode": dispatch["last_error_code"],
                }
            )
        return items

    def private_card_url(self, account: dict, dispatch_id: str, *, expected_revision: int | None = None) -> str:
        dispatch = self.store.get_host_dispatch(dispatch_id, user_subject=account["user_subject"])
        if (dispatch["account_id"] != account["account_id"] or not dispatch["accepted_run_id"]
                or dispatch["state"] != "accepted" or dispatch["instance_id"] == LEGACY_INSTANCE_ID):
            raise KeyError("该请求当前没有待办可信卡。")
        binding = self.store.dispatch_binding(dispatch)
        result = self._bound_client(binding).private_card(dispatch, binding, dispatch["accepted_run_id"])
        if not result.get("available"):
            raise KeyError("该请求当前没有待办可信卡。")
        if expected_revision is not None and result.get("cardRevision") != expected_revision:
            raise KeyError("可信卡已更新，请回到原任务打开当前卡。")
        target = urlsplit(result["url"])
        trusted = urlsplit(self.service.trusted_card_base_url or "")
        if (target.scheme != "https" or target.hostname != trusted.hostname or (target.port or 443) != (trusted.port or 443)
                or target.username or target.password or target.fragment):
            raise PermissionError("可信卡签发地址与中央服务不符。")
        return result["url"]

    def cancel_chat_dispatch(
        self,
        account: dict,
        dispatch_id: str,
    ) -> dict:
        self._ephemeral_deltas.clear(dispatch_id)
        dispatch = self.store.cancel_host_dispatch(
            dispatch_id,
            user_subject=account["user_subject"],
        )
        return {
            "dispatchId": dispatch["dispatch_id"],
            "state": dispatch["state"],
        }

    def stop_chat_generation(self, account, dispatch_id):
        dispatch = self.store.get_host_dispatch(dispatch_id, user_subject=account["user_subject"])
        if dispatch["account_id"] != account["account_id"] or dispatch["agent_host"] != "pi":
            raise KeyError("此请求没有可停止的 Pi 运行。")
        if dispatch["state"] != "accepted" or not dispatch["accepted_run_id"]:
            raise WorkspaceConflictError("HOST_DISPATCH_CANCEL_NOT_ALLOWED")
        binding = self.store.dispatch_binding(dispatch)
        state = self._bound_client(binding).stop_generation(binding, dispatch)
        if state == "stopped":
            self._ephemeral_deltas.revoke(
                dispatch_id,
                db_path=self.store.db_path,
                user_subject=account["user_subject"],
                run_id=dispatch["accepted_run_id"],
            )
        return {"dispatchId": dispatch_id, "runState": state}

    def close(self) -> None:
        self.service.skill_authoring.workbench.close()
        self._dispatch_stop.set()
        with self._dispatch_workers_lock:
            self._preparation_queue.clear()
            workers = [*self._dispatch_workers.values(), *self._preparation_workers.values()]
        for worker in workers:
            worker.join(timeout=2)
        from agentbridge.core.sqlite_pool import close_pooled_connections

        db_path = getattr(self.service, "db_path", None)
        if db_path is not None:
            close_pooled_connections(db_path)

    def _ensure_dispatch_worker(self, account_id: str, instance_id: str) -> None:
        if (self.gateway is None and not self.host_routes) or self._dispatch_stop.is_set():
            return
        key = (account_id, instance_id)
        with self._dispatch_workers_lock:
            existing = self._dispatch_workers.get(key)
            if existing is not None and existing.is_alive():
                return
            worker = threading.Thread(
                target=self._dispatch_worker,
                args=key,
                name=f"workspace-dispatch-{account_id[:8]}-{instance_id}",
                daemon=True,
            )
            self._dispatch_workers[key] = worker
            worker.start()

    def _dispatch_worker(self, account_id: str, instance_id: str) -> None:
        key = (account_id, instance_id)
        current = threading.current_thread()
        try:
            while not self._dispatch_stop.is_set():
                dispatch = self.store.claim_next_host_dispatch(
                    account_id=account_id,
                    claim_owner=self._dispatch_instance_id,
                    instance_id=instance_id,
                )
                if dispatch is None:
                    with self._dispatch_workers_lock:
                        if not self.store.host_dispatch_work_pending(account_id, instance_id):
                            self._dispatch_workers.pop(key, None)
                            return
                    self._dispatch_stop.wait(0.2)
                    continue
                try:
                    self._process_host_dispatch(dispatch)
                except Exception as exc:
                    _LOG.exception(
                        "Workspace durable dispatch failed dispatch_id=%s "
                        "error=%s",
                        dispatch["dispatch_id"],
                        exc.__class__.__name__,
                    )
                    self._finish_dispatch_internal_error(dispatch, exc)
        finally:
            with self._dispatch_workers_lock:
                if self._dispatch_workers.get(key) is current:
                    self._dispatch_workers.pop(key, None)

    def _dispatch_account(self, dispatch: dict) -> dict:
        account = self.store.get_account(dispatch["account_id"])
        return {**account, "endpoint_id": dispatch["origin_endpoint_id"]}

    def _bound_client(self, binding: dict):
        client = self.host_routes.get(binding["route_ref"])
        if not client:
            raise GatewayRequestError("HOST_NOT_CONFIGURED", "原宿主实例尚未配置连接。")
        from agentbridge.workspace.nanobot_gateway import NanoBotGatewayClient, WorkspacePiGatewayClient
        if isinstance(client, NanoBotGatewayClient) and (
                client.host_type != binding["host_type"] or client.instance_id != binding["instance_id"]):
            raise GatewayRequestError("HOST_BINDING_UNAVAILABLE", "宿主连接与原实例绑定不符。")
        if isinstance(client, WorkspacePiGatewayClient):
            with self.store._connect() as db:
                reviewed = db.execute(
                    """SELECT h.adapter_version FROM workspace_host_instances h
                       JOIN workspace_host_bindings b ON b.instance_id=h.instance_id
                       JOIN workspace_accounts a ON a.account_id=b.account_id
                       WHERE h.instance_id=:instance_id AND h.host_type='pi' AND h.route_ref=:route_ref
                       AND h.state IN ('enabled','draining') AND a.state='active' AND a.user_subject=:user_subject
                       AND b.endpoint_id=:endpoint_id AND b.endpoint_key=:endpoint_key
                       AND b.session_key=:session_key AND b.credential_ref=:credential_ref""", binding,
                ).fetchone()
            if not reviewed:
                raise GatewayRequestError("HOST_BINDING_UNAVAILABLE", "原 Pi 实例的登记已失效。")
            return client.for_binding(binding, reviewed["adapter_version"])
        return client

    def _run_evidence(self, dispatch: dict, run_ref: str) -> dict:
        try:
            binding = self.store.dispatch_binding(dispatch)
        except PermissionError as exc:
            raise GatewayRequestError("HOST_BINDING_UNAVAILABLE", "原实例的绑定已失效。") from exc
        if binding["instance_id"] != LEGACY_INSTANCE_ID:
            return self._bound_client(binding).dispatch_evidence(dispatch, binding, run_ref)
        return self._gateway().run_history_evidence(session_key=dispatch["conversation_ref"],
                                                    run_ref=run_ref, timeout_seconds=8)

    def _process_host_dispatch(self, dispatch: dict) -> None:
        self.performance.record(dispatch, "workspace.dispatch.claimed")
        if dispatch["state"] == "accepted":
            self._observe_accepted_dispatch(dispatch)
            return
        if self.store.host_dispatch_deadline_passed(dispatch):
            account = self._dispatch_account(dispatch)
            if dispatch.get("request_sent_at"):
                self._finish_acceptance_unknown(dispatch, account)
            else:
                self._finish_expired_dispatch(dispatch, account)
            return
        if dispatch["state"] == "reconciling_acceptance":
            self._reconcile_host_acceptance(dispatch)
            return

        account = self._dispatch_account(dispatch)
        readiness_started = time.perf_counter()
        try:
            binding = self.store.dispatch_binding(dispatch)
            ready = (self._host_readiness() if binding["instance_id"] == LEGACY_INSTANCE_ID
                     else self._bound_client(binding).readiness())
        except (PermissionError, GatewayRequestError):
            ready = {"available": False, "recoverable": False, "code": "HOST_BINDING_UNAVAILABLE"}
        shared = dispatch["idempotency_key"].startswith("shared:")
        # OpenClaw proves support in the same authenticated workspace.bind
        # response that precedes chat.send. Pi/NanoBot use adapter readiness.
        if (shared and dispatch["instance_id"] != LEGACY_INSTANCE_ID
                and ready["available"] and "shared_text_v1" not in ready.get("capabilities", [])):
            ready = {"available": False, "recoverable": False, "code": "HOST_BINDING_UNAVAILABLE"}
        self.performance.record(dispatch, "workspace.gateway.readiness", started=readiness_started,
                                status="succeeded" if ready["available"] else "failed")
        if not ready["available"]:
            if ready["recoverable"]:
                self._defer_dispatch(dispatch, ready["code"])
            else:
                self._fail_dispatch_before_accept(
                    dispatch,
                    account,
                    code=ready["code"],
                    text="智能体连接配置无效，本次请求未进入业务系统。",
                )
            return

        try:
            message, attachments = self._host_dispatch_payload(dispatch, for_host=True)
            trial = self.store.skill_trial_for_dispatch(dispatch['dispatch_id'], user_subject=dispatch['user_subject'])
        except Exception as exc:
            self._fail_dispatch_before_accept(
                dispatch,
                account,
                code="HOST_DISPATCH_PAYLOAD_UNAVAILABLE",
                text="原消息或附件已不可用，本次请求未进入业务系统。",
            )
            _LOG.warning(
                "Workspace durable payload unavailable dispatch_id=%s error=%s",
                dispatch["dispatch_id"],
                exc.__class__.__name__,
            )
            return

        dispatch = self.store.record_host_dispatch_attempt(
            dispatch["dispatch_id"],
            claim_token=dispatch["claim_token"],
        )
        accepted = False
        terminal = False
        run_id = ""
        source = None
        shared_delta_suppressed = False
        shared_first_text_recorded = False
        try:
            binding = self.store.dispatch_binding(dispatch)
            if binding["instance_id"] == LEGACY_INSTANCE_ID:
                grant = self.store.issue_gateway_grant(account["account_id"])
                source = self._gateway().send_stream(
                    session_key=grant["session_key"],
                    endpoint_key=grant["endpoint_key"],
                    grant=grant["grant"],
                    binding_grant_provider=lambda: self.store.issue_gateway_grant(
                        account["account_id"]
                    )["grant"],
                    message=message,
                    idempotency_key=dispatch["idempotency_key"],
                    attachments=attachments,
                    timeout_seconds=300,
                    retry_before_accept=False,
                    abort_accepted_on_close=False,
                    **({'require_trial_binding': True} if trial else {}),
                )
            else:
                source = self._bound_client(binding).send_dispatch(dispatch, binding, message, attachments, trial)
            for item in source:
                item_type = item.get("type")
                if item_type == "accepted":
                    run_id = (
                        _safe_text(item.get("runId"), 256)
                        or dispatch["idempotency_key"]
                    )
                    dispatch = self.store.mark_host_dispatch_accepted(
                        dispatch["dispatch_id"],
                        claim_token=dispatch["claim_token"],
                        run_id=run_id,
                        status=_safe_text(item.get("status"), 80)
                        or "started",
                        recovered_from_run_id=_safe_text(item.get("recoveredFromRunId"), 256) or None,
                    )
                    accepted = True
                    self.performance.record(dispatch, "workspace.host.accepted")
                    recovery_attempts = dispatch["retry_count"] + max(
                        dispatch["attempt_count"] - 1,
                        0,
                    )
                    if recovery_attempts:
                        self._record_gateway_recovery(
                            account=account,
                            effective_key=dispatch["idempotency_key"],
                            attempt=recovery_attempts,
                            status="succeeded",
                        )
                    continue
                if shared and item_type == "progress":
                    if accepted and dispatch["instance_id"] == LEGACY_INSTANCE_ID:
                        from agentbridge.core.conversation_turns import gateway_result
                        final = gateway_result(self.store, dispatch, run_id, service=self.service, ended=False)
                        if final:
                            self._finish_accepted_dispatch(dispatch, account, final)
                            terminal = True
                            return
                    phase_labels = {
                        "queued": "已受理，等待宿主处理",
                        "waiting_host": "正在等待宿主就绪",
                        "dispatching": "正在交给宿主处理",
                        "reconciling_acceptance": "正在确认受理状态",
                        "thinking": "正在核验与思考",
                        "tool": "正在执行受控读取",
                        "reading": "正在读取授权材料",
                        "generating": "正在生成回复",
                    }
                    raw_phase = item.get("phase") if isinstance(item.get("phase"), str) else ""
                    raw_kind = item.get("kind") if isinstance(item.get("kind"), str) else ""
                    safe_kind = raw_kind if raw_kind in {"tool", "phase", "status", "thinking"} else "status"
                    safe_phase = raw_phase if raw_phase in phase_labels else ("tool" if safe_kind == "tool" else "thinking")
                    if safe_kind == "tool":
                        self.performance.record(dispatch, "workspace.host.first_tool")
                    self.store.append_host_dispatch_stream_event(
                        dispatch["dispatch_id"],
                        claim_token=dispatch["claim_token"],
                        event_name="host_progress",
                        payload={
                            "type": "progress",
                            "kind": safe_kind,
                            "phase": safe_phase,
                            "label": phase_labels[safe_phase],
                        },
                        had_tool_activity=(safe_kind == "tool"),
                    )
                    continue
                if shared and accepted and dispatch["instance_id"] == LEGACY_INSTANCE_ID:
                    from agentbridge.core.conversation_turns import gateway_result
                    final = gateway_result(self.store, dispatch, run_id, service=self.service, ended=item_type == "chat")
                    if final:
                        self._finish_accepted_dispatch(dispatch, account, final)
                        terminal = True
                        return
                    continue
                if shared and item_type == "chat" and item.get("state") not in {"final", "error", "aborted"}:
                    raw_delta = item.get("text")
                    if (
                        accepted
                        and not shared_delta_suppressed
                        and isinstance(raw_delta, str)
                        and raw_delta.strip()
                    ):
                        from agentbridge.core.chat_mirror import public_mirror_text
                        from agentbridge.core.conversation_turns import record_first_token, shared_streamable

                        if shared_streamable(self.store, dispatch, run=run_id, service=self.service):
                            safe_delta = public_mirror_text(raw_delta, maximum=40000)
                            if safe_delta:
                                self._ephemeral_deltas.publish(
                                    dispatch["dispatch_id"],
                                    db_path=self.store.db_path,
                                    user_subject=dispatch["user_subject"],
                                    run_id=run_id,
                                    text=safe_delta,
                                )
                                if not shared_first_text_recorded:
                                    shared_first_text_recorded = True
                                    self.performance.record(dispatch, "workspace.host.first_text")
                                    record_first_token(
                                        self.store,
                                        dispatch,
                                        run_id,
                                        time.time(),
                                        source="workspace_delta",
                                    )
                            else:
                                shared_delta_suppressed = True
                                self._ephemeral_deltas.revoke(
                                    dispatch["dispatch_id"],
                                    db_path=self.store.db_path,
                                    user_subject=dispatch["user_subject"],
                                    run_id=run_id,
                                )
                        else:
                            shared_delta_suppressed = True
                            self._ephemeral_deltas.revoke(
                                dispatch["dispatch_id"],
                                db_path=self.store.db_path,
                                user_subject=dispatch["user_subject"],
                                run_id=run_id,
                            )
                    continue
                if shared and item_type != "chat":
                    continue
                if item_type == "progress":
                    if item.get("kind") == "tool":
                        self.performance.record(dispatch, "workspace.host.first_tool")
                    self.store.append_host_dispatch_stream_event(
                        dispatch["dispatch_id"],
                        claim_token=dispatch["claim_token"],
                        event_name="host_progress",
                        payload=item,
                        had_tool_activity=(item.get("kind") == "tool"),
                    )
                    continue
                if item_type != "chat":
                    continue
                state = item.get("state")
                if item.get("text"):
                    self.performance.record(dispatch, "workspace.host.first_text")
                if state not in {"final", "error", "aborted"}:
                    self.store.append_host_dispatch_stream_event(
                        dispatch["dispatch_id"],
                        claim_token=dispatch["claim_token"],
                        event_name="host_chat_delta",
                        payload=item,
                    )
                    continue
                self._finish_accepted_dispatch(
                    dispatch,
                    account,
                    item,
                )
                terminal = True
                return
            if accepted and not terminal:
                self._observe_accepted_dispatch(dispatch)
                return
            if not accepted:
                self._reconcile_host_acceptance(dispatch)
        except PermissionError:
            if accepted:
                self._finish_result_unknown(dispatch, account)
            else:
                self._finish_acceptance_unknown(dispatch, account)
        except GatewayRequestError as exc:
            _LOG.warning(
                "Workspace durable Gateway failure dispatch_id=%s run_id=%s "
                "code=%s stage=%s accepted=%s",
                dispatch["dispatch_id"],
                run_id,
                exc.code,
                _safe_text(exc.details.get("stage"), 80),
                accepted,
            )
            if accepted:
                self._observe_accepted_dispatch(dispatch)
            elif _is_safe_recoverable_pre_accept_error(exc):
                self._defer_dispatch(dispatch, exc.code)
            elif _may_have_reached_host(exc):
                dispatch = self.store.mark_host_dispatch_reconciling(
                    dispatch["dispatch_id"],
                    claim_token=dispatch["claim_token"],
                    error_code=exc.code,
                )
                self._reconcile_host_acceptance(dispatch)
            else:
                self._fail_dispatch_before_accept(
                    dispatch,
                    account,
                    code=exc.code,
                    text=_workspace_gateway_failure_text(exc),
                )
        finally:
            if shared and terminal:
                self._ephemeral_deltas.clear(dispatch["dispatch_id"])
            close = getattr(source, "close", None)
            if callable(close):
                close()

    def _host_readiness(self) -> dict:
        now = time.monotonic()
        with self._readiness_lock:
            if self._readiness_cache and now - self._readiness_cache[0] <= 2:
                return dict(self._readiness_cache[1])
        try:
            self._gateway().call("system.info", {}, timeout_seconds=5)
            result = {"available": True, "recoverable": False, "code": None}
        except GatewayRequestError as exc:
            result = {
                "available": False,
                "recoverable": exc.code in _HOST_TRANSPORT_ERROR_CODES,
                "code": exc.code,
            }
        with self._readiness_lock:
            self._readiness_cache = (time.monotonic(), dict(result))
        return result

    def _host_dispatch_payload(
        self,
        dispatch: dict,
        *, for_host: bool = False,
    ) -> tuple[str, list[dict]]:
        if dispatch["idempotency_key"].startswith("shared:"):
            from agentbridge.core.conversation_turns import web_text
            prompt = web_text(self.store, dispatch, service=self.service)
            if not prompt:
                raise PermissionError("共享会话已失效。")
            return prompt, []
        entry = self.service.tasks.get_timeline_message(
            user_subject=dispatch["user_subject"],
            message_key=dispatch["message_key"],
        )
        attachments = []
        for attachment_id in dispatch["attachment_refs"]:
            record = self.service.timeline_attachments.ready_payload(
                attachment_id
            )
            if (
                record["user_subject"] != dispatch["user_subject"]
                or record["message_key"] != dispatch["message_key"]
            ):
                raise PermissionError(
                    "host dispatch attachment belongs to another message"
                )
            attachments.append(
                {
                    "type": "image",
                    "mimeType": record["content_type"],
                    "fileName": record["filename"],
                    "content": base64.b64encode(record["body"]).decode("ascii"),
                }
            )
        text = str(entry["text"])
        choice = normalize_choice(entry["payload"].get("skillChoice"))
        if for_host and choice:
            verify_choice(self.service, dispatch["user_subject"], choice)
            text = host_message(choice, text)
        return text, attachments

    def _defer_dispatch(self, dispatch: dict, error_code: str) -> None:
        retry_count = max(int(dispatch.get("retry_count") or 0), 0)
        delay = _HOST_DISPATCH_RETRY_DELAYS[
            min(retry_count, len(_HOST_DISPATCH_RETRY_DELAYS) - 1)
        ]
        self.store.mark_host_dispatch_waiting(
            dispatch["dispatch_id"],
            claim_token=dispatch["claim_token"],
            error_code=error_code,
            delay_seconds=delay,
        )

    def _reconcile_host_acceptance(self, dispatch: dict) -> None:
        account = self._dispatch_account(dispatch)
        try:
            evidence = self._run_evidence(dispatch, dispatch["idempotency_key"])
        except AttributeError:
            self._finish_acceptance_unknown(dispatch, account)
            return
        except GatewayRequestError as exc:
            if exc.code in _HOST_TRANSPORT_ERROR_CODES:
                self._defer_acceptance_reconciliation(dispatch, account, exc.code)
            else:
                self._finish_acceptance_unknown(dispatch, account)
            return
        if evidence.get("prompt_observed"):
            run_id = (
                _safe_text(evidence.get("observed_run_id"), 256)
                or dispatch["idempotency_key"]
            )
            dispatch = self.store.mark_host_dispatch_accepted(
                dispatch["dispatch_id"],
                claim_token=dispatch["claim_token"],
                run_id=run_id,
                status="recovered",
            )
            if evidence.get("final_text"):
                self._finish_accepted_dispatch(
                    dispatch,
                    account,
                    {
                        "type": "chat",
                        "runId": run_id,
                        "state": "final",
                        "text": evidence["final_text"],
                        "recovered": True,
                    },
                )
            else:
                self._observe_accepted_dispatch(dispatch)
            return
        self._defer_acceptance_reconciliation(
            dispatch,
            account,
            "HOST_ACCEPTANCE_NOT_OBSERVED",
        )

    def _defer_acceptance_reconciliation(
        self,
        dispatch: dict,
        account: dict,
        error_code: str,
    ) -> None:
        self.store.defer_host_dispatch_reconciliation(
            dispatch["dispatch_id"],
            claim_token=dispatch["claim_token"],
            error_code=error_code,
            delay_seconds=2,
        )

    def _finish_acceptance_unknown(
        self,
        dispatch: dict,
        account: dict,
    ) -> None:
        text = "无法确认智能体是否已接收，已停止重发，请等待系统核对。"
        self.store.finish_host_dispatch(
            dispatch["dispatch_id"],
            claim_token=dispatch["claim_token"],
            state="acceptance_unknown",
            error_code="HOST_ACCEPTANCE_UNKNOWN",
            event={
                "type": "chat",
                "runId": dispatch["idempotency_key"],
                "state": "error",
                "text": text,
                "safeToRetry": False,
            },
        )

        self.performance.record(dispatch, "workspace.host.terminal", status="unknown", terminal=True)

    def _observe_accepted_dispatch(self, dispatch: dict) -> None:
        account = self._dispatch_account(dispatch)
        run_id = dispatch["accepted_run_id"] or dispatch["idempotency_key"]
        evidence = None
        if self._dispatch_stop.is_set():
            return
        if dispatch["instance_id"] == LEGACY_INSTANCE_ID and dispatch["idempotency_key"].startswith("shared:"):
            from agentbridge.core.conversation_turns import gateway_result
            final = gateway_result(self.store, dispatch, run_id, service=self.service)
            if final:
                self._finish_accepted_dispatch(dispatch, account, final)
            else:
                self.store.defer_host_dispatch_result(dispatch["dispatch_id"], claim_token=dispatch["claim_token"],
                                                       had_tool_activity=False)
            return
        try:
            evidence = self._run_evidence(dispatch, run_id)
        except PermissionError:
            self._finish_result_unknown(dispatch, account)
            return
        except (AttributeError, GatewayRequestError):
            pass
        if evidence and evidence.get("state") == "stopped":
            self._finish_accepted_dispatch(dispatch, account, {"type": "chat", "runId": run_id, "state": "aborted",
                "text": "已停止生成回复。可在原任务中查看业务状态。", "safeToRetry": False})
            return
        if evidence and evidence.get("state") == "failed":
            self._finish_accepted_dispatch(dispatch, account, {"type": "chat", "runId": run_id, "state": "error"})
            return
        if evidence and evidence.get("final_text") and evidence.get("state") != "unknown":
            self._finish_accepted_dispatch(
                dispatch, account,
                {"type": "chat", "runId": run_id, "state": "final",
                 "text": evidence["final_text"], "recovered": True},
            )
            return
        if not (evidence and evidence.get("state") == "unknown") and not self.store.host_dispatch_result_deadline_passed(dispatch):
            self.store.defer_host_dispatch_result(
                dispatch["dispatch_id"], claim_token=dispatch["claim_token"],
                had_tool_activity=bool(evidence and evidence.get("had_tool_activity")),
            )
            return
        # Saving a sample happens before the host finishes presenting it. Wait
        # for the real final text so history and the Workspace receipt agree.
        # Only use the saved sample after the normal recovery deadline expires.
        trial = self.store.skill_trial_for_dispatch(dispatch['dispatch_id'], user_subject=account['user_subject'],
                                                   account_id=account['account_id'])
        sample = self.service.skill_authoring.workspace_trial_receipt(account['user_subject'], trial) if trial else None
        if sample and sample['status'] == 'reported' and sample['output']:
            self._finish_accepted_dispatch(dispatch, account, {
                'type': 'chat', 'runId': run_id, 'state': 'final', 'text': sample['output'], 'recovered': True})
            return
        self._finish_result_unknown(dispatch, account, evidence)

    def _finish_result_unknown(self, dispatch: dict, account: dict, evidence: dict | None = None) -> None:
        self._ephemeral_deltas.clear(dispatch["dispatch_id"])
        run_id = dispatch["accepted_run_id"] or dispatch["idempotency_key"]
        text = (
            "请求已接收，但在结果恢复时限内未能确认最终结果。"
            "这不代表后台任务失败；请核对任务状态，系统不会自动重发。"
        )
        if evidence and evidence.get("state") == "unknown" and dispatch["agent_host"] == "pi":
            text = "Pi 已接收请求，原运行的最终结果未知。系统已停止重发，请在原任务中核对业务状态。"
        verified = self._verified_trial_event(dispatch, {'state': 'error', 'text': text})
        text = verified['text']
        trial_payload = {'skillTrial': verified['skillTrial']} if verified.get('skillTrial') else {}
        self.store.finish_host_dispatch(
            dispatch["dispatch_id"],
            claim_token=dispatch["claim_token"],
            state="result_unknown",
            error_code=("HOST_RUN_RESULT_TIMEOUT" if self.store.host_dispatch_result_deadline_passed(dispatch)
                        else "HOST_RUN_RESULT_UNAVAILABLE"),
            event={
                "type": "chat",
                "runId": run_id,
                "state": "error",
                "text": text,
                "safeToRetry": False,
                **trial_payload,
                "hadToolActivity": bool(
                    dispatch.get("had_tool_activity") or (evidence and evidence.get("had_tool_activity"))
                ),
            },
        )
        self.performance.record(dispatch, "workspace.host.terminal", status="unknown", terminal=True)

    def _verified_trial_event(self, dispatch: dict, item: dict) -> dict:
        # Even a host-supplied status object must never become a saved receipt.
        item = {key: value for key, value in item.items() if key != 'skillTrial'}
        trial = self.store.skill_trial_for_dispatch(dispatch['dispatch_id'], user_subject=dispatch['user_subject'],
                                                   account_id=dispatch['account_id'])
        if trial:
            sample = self.service.skill_authoring.workspace_trial_receipt(dispatch['user_subject'], trial)
            reported = bool(sample and sample['status'] == 'reported' and sample['output'])
            item['skillTrial'] = {
                'draft_id': trial['draft_id'], 'name': trial['name'],
                'revision': trial['expected_revision'], 'profile': trial['profile'],
                'dispatch_id': trial['dispatch_id'], 'test_id': sample['test_id'] if sample else None,
                'status': 'reported' if reported else 'not_reported',
            }
            # Preserve diagnostic/model text; only this separately verified
            # status can tell the client that the sample was saved.
            item['text'] = (_safe_text(item.get('text'), 200_000) or
                            (sample['output'] if reported else _terminal_chat_failure_text(item)))
            # The host history and Workspace timeline deduplicate by text.
            # Keep the existing text normalization; the verified
            # skillTrial card, not a suffix, communicates whether saving worked.
        return item

    def _finish_accepted_dispatch(
        self,
        dispatch: dict,
        account: dict,
        item: dict,
    ) -> None:
        self._ephemeral_deltas.clear(dispatch["dispatch_id"])
        # Only the central verifier below may issue a durable preview receipt.
        item = {key: value for key, value in item.items() if key != 'agentbridgeWorkLogPreview'}
        item = self._verified_trial_event(dispatch, item)
        trial_payload = {'skillTrial': item['skillTrial']} if item.get('skillTrial') else {}
        state = item.get("state")
        run_id = dispatch["accepted_run_id"] or dispatch["idempotency_key"]
        supplied_run = _safe_text(item.get("runId"), 256)
        if dispatch["accepted_run_id"] and supplied_run and supplied_run != run_id:
            raise GatewayRequestError("GATEWAY_RESPONSE_INVALID", "宿主终态不属于原运行。")
        if dispatch["idempotency_key"].startswith("shared:"):
            from agentbridge.core.conversation_turns import web_text
            text = web_text(self.store, dispatch, service=self.service, run=run_id)
            if state == "final" and text and text == item.get("text"):
                terminal_state = "completed"
            else:
                terminal_state = "failed"
                item = {"type": "chat", "state": "error"}
                text = ""
        elif state == "final":
            from agentbridge.workspace.skill_delivery import DELIVERY_MARKER, work_log_preview
            original_draft = work_log_preview(self.service, dispatch)
            text = original_draft if original_draft is not None else _safe_text(item.get("text"), WORKSPACE_RESPONSE_MAX_CHARACTERS)
            if original_draft is not None:
                item['agentbridgeWorkLogPreview'] = DELIVERY_MARKER
            if text:
                self._append_workspace_message(
                    account,
                    role="assistant",
                    text=text,
                    message_key=f"workspace:assistant:{run_id}",
                    payload=trial_payload,
                    required=True,
                )
            terminal_state = "completed"
        else:
            text = item['text'] if trial_payload else _terminal_chat_failure_text(item)
            terminal_state = "stopped" if state == "aborted" else "failed"
        self.store.finish_host_dispatch(
            dispatch["dispatch_id"],
            claim_token=dispatch["claim_token"],
            state=terminal_state,
            error_code="HOST_RUN_FAILED" if terminal_state == "failed" else None,
            event={**item, "runId": run_id, "text": text},
        )
        self.performance.record(dispatch, "workspace.host.terminal",
                                status="succeeded" if terminal_state == "completed" else terminal_state, terminal=True)

    def _fail_dispatch_before_accept(
        self,
        dispatch: dict,
        account: dict,
        *,
        code: str,
        text: str,
    ) -> None:
        self._ephemeral_deltas.clear(dispatch["dispatch_id"])
        self.store.finish_host_dispatch(
            dispatch["dispatch_id"],
            claim_token=dispatch["claim_token"],
            state="failed_before_accept",
            error_code=code,
            event={
                "type": "chat",
                "runId": dispatch["idempotency_key"],
                "state": "error",
                "text": text,
                "safeToRetry": True,
            },
        )

        self.performance.record(dispatch, "workspace.host.terminal", status="failed", terminal=True)

    def _finish_expired_dispatch(
        self,
        dispatch: dict,
        account: dict,
    ) -> None:
        self._ephemeral_deltas.clear(dispatch["dispatch_id"])
        queued_only = not dispatch["attempt_count"] and not dispatch["retry_count"] and not dispatch["last_error_code"]
        from agentbridge.workspace.workspace_dispatch_terminal import QUEUE_TIMEOUT_TEXT, TEXT
        text = QUEUE_TIMEOUT_TEXT if queued_only else TEXT["expired"]
        self.store.finish_host_dispatch(
            dispatch["dispatch_id"],
            claim_token=dispatch["claim_token"],
            state="expired",
            error_code="HOST_QUEUE_TIMEOUT" if queued_only else "HOST_ACCEPT_TIMEOUT",
            event={
                "type": "chat",
                "runId": dispatch["idempotency_key"],
                "state": "error",
                "text": text,
                "safeToRetry": True,
            },
        )

        self.performance.record(dispatch, "workspace.host.terminal", status="failed", terminal=True)

    def _finish_dispatch_internal_error(
        self,
        dispatch: dict,
        exc: Exception,
    ) -> None:
        try:
            current = self.store.get_host_dispatch(dispatch["dispatch_id"])
            if current["state"] in _HOST_DISPATCH_TERMINAL_STATES:
                return
            if not current.get("claim_token") or current["claim_token"] != dispatch.get("claim_token"):
                return
            if current["state"] == "accepted":
                self.store.defer_host_dispatch_result(
                    current["dispatch_id"], claim_token=current["claim_token"],
                )
                return
            account = self._dispatch_account(current)
            if current.get("request_sent_at"):
                self._finish_acceptance_unknown(current, account)
                return
            self._fail_dispatch_before_accept(
                current,
                account,
                code="HOST_DISPATCH_INTERNAL_ERROR",
                text="智能体请求协调失败，本次请求已安全停止。",
            )
        except Exception:
            _LOG.error(
                "Workspace durable dispatch could not record internal failure "
                "dispatch_id=%s original_error=%s",
                dispatch.get("dispatch_id"),
                exc.__class__.__name__,
            )

    def _stream_host_dispatch(
        self,
        *,
        user_subject: str,
        dispatch_id: str,
    ) -> Iterator[dict[str, Any]]:
        sequence = 0
        ephemeral_seq = 0
        dispatch = self.store.get_host_dispatch(dispatch_id, user_subject=user_subject)
        is_shared = dispatch.get("idempotency_key", "").startswith("shared:")

        def public_event(event):
            payload = {key: value for key, value in event['payload'].items() if key not in {'skillTrial', 'agentbridgeWorkLogPreview'}}
            if payload.get('type') == 'accepted' and dispatch["agent_host"] == "pi":
                payload['canStopGeneration'] = True
            if payload.get('type') == 'chat' and payload.get('state') in {'final', 'error', 'aborted'}:
                if is_shared:
                    if payload.get("state") == "final":
                        from agentbridge.core.conversation_turns import web_text
                        text = web_text(self.store, dispatch, service=self.service, run=payload["runId"])
                        if text:
                            payload["text"] = text
                        else:
                            payload.update(state="error", text="会话已变更，请刷新后查看。")
                else:
                    payload = self._verified_trial_event(dispatch, payload)
            # Idempotent joins and continuations may outlive a default-host change.
            return {**payload, "dispatchId": dispatch_id, "hostType": dispatch["agent_host"],
                    "instanceId": dispatch["instance_id"]}

        while True:
            wake_version = current_version(self.store.db_path, user_subject=user_subject, topic="dispatch")
            events = self.store.list_host_dispatch_events(
                dispatch_id,
                after_sequence=sequence,
                limit=200,
            )
            for event in events:
                sequence = event["sequence"]
                yield public_event(event)
            dispatch = self.store.get_host_dispatch(
                dispatch_id,
                user_subject=user_subject,
            )
            if dispatch["state"] in _HOST_DISPATCH_TERMINAL_STATES:
                while True:
                    terminal_events = self.store.list_host_dispatch_events(
                        dispatch_id,
                        after_sequence=sequence,
                        limit=200,
                    )
                    if not terminal_events:
                        break
                    for event in terminal_events:
                        sequence = event["sequence"]
                        yield public_event(event)
                return
            if is_shared:
                delta = self._ephemeral_deltas.latest(dispatch_id, after_seq=ephemeral_seq)
                if delta is not None:
                    ephemeral_seq = delta["seq"]
                    yield {
                        "type": "chat",
                        "runId": delta["run_id"],
                        "state": "delta",
                        "text": "" if delta["reset"] else delta["text"],
                        "provisional": True,
                        **({"provisionalReset": True} if delta["reset"] else {}),
                        "dispatchId": dispatch_id,
                        "hostType": dispatch["agent_host"],
                        "instanceId": dispatch["instance_id"],
                    }
            wait_for_change(
                self.store.db_path,
                user_subject=user_subject,
                topic="dispatch",
                after_version=wake_version,
                timeout=1.0,
            )

    def _record_gateway_recovery(
        self,
        *,
        account: dict,
        effective_key: str,
        attempt: int,
        status: str,
        error_code: str | None = None,
    ) -> None:
        try:
            action, reused = self.service.runtime_governance.start_recovery_action(
                action_type="workspace_host_pre_accept_recovery",
                target_type="workspace_account",
                target_id=str(account["account_id"]),
                actor="agentbridge",
                reason="Agent Host recovered before accepting the Workspace request.",
                idempotency_key=(
                    f"workspace:{account['account_id']}:{effective_key}:"
                    f"gateway-recovery:{max(attempt, 1)}"
                ),
                side_effect_boundary="B0_NO_EFFECT",
                before={"attempt": max(attempt - 1, 0)},
            )
            if reused and action["status"] != "running":
                return
            self.service.runtime_governance.finish_recovery_action(
                action["action_id"],
                status=status,
                after={"attempt": max(attempt, 1)},
                error_code=error_code,
            )
        except Exception as exc:
            _LOG.warning(
                "Workspace Gateway recovery ledger failed: error=%s",
                exc.__class__.__name__,
            )

    def send_chat(
        self,
        account: dict,
        *,
        message: str,
        idempotency_key: str | None = None,
        attachments: list[dict] | None = None,
        skill_trial: dict | None = None,
        skill_choice: dict | None = None,
        instance_id: str | None = None,
        expected_revision: int | None = None,
        conversation: dict | None = None,
        continuation_task_id: str | None = None,
    ) -> WorkspaceChatResult:
        run_id = ""
        status = "completed"
        for item in self.send_chat_stream(
            account,
            message=message,
            idempotency_key=idempotency_key,
            attachments=attachments,
            skill_trial=skill_trial,
            conversation=conversation,
            skill_choice=skill_choice,
            instance_id=instance_id, expected_revision=expected_revision, continuation_task_id=continuation_task_id,
        ):
            if item.get("type") != "accepted":
                continue
            run_id = _safe_text(item.get("runId"), 256)
            status = _safe_text(item.get("status"), 80) or "accepted"
        if not run_id:
            raise GatewayRequestError(
                "GATEWAY_RESPONSE_INVALID",
                "OpenClaw Gateway did not accept the Workspace run.",
            )
        return WorkspaceChatResult(run_id=run_id, status=status)

    def _append_workspace_message(
        self,
        account: dict,
        *,
        role: str,
        text: str,
        message_key: str,
        payload: dict[str, Any] | None = None,
        required: bool = False,
    ) -> None:
        endpoint_id = _safe_text(account.get("endpoint_id"), 128)
        if not endpoint_id:
            if required:
                raise RuntimeError("workspace endpoint is unavailable")
            return
        try:
            append = (self.service.tasks.append_workspace_response
                      if role == "assistant" and message_key.startswith("workspace:assistant:")
                      else self.service.tasks.append_timeline_message)
            append(
                user_subject=account["user_subject"],
                source_endpoint_id=endpoint_id,
                message_key=message_key,
                **({} if append == self.service.tasks.append_workspace_response else {"role": role}),
                text=text,
                payload=payload,
            )
        except (KeyError, RuntimeError, ValueError, sqlite3.Error):
            if required:
                raise
            # Chat remains available if the optional cross-end projection fails.
            return

    def _gateway(self) -> OpenClawGatewayClient:
        if self.gateway is None:
            raise GatewayRequestError(
                "GATEWAY_NOT_CONFIGURED",
                "OpenClaw Gateway is not configured.",
            )
        return self.gateway


def _is_safe_recoverable_pre_accept_error(
    error: GatewayRequestError,
) -> bool:
    if error.code not in _HOST_TRANSPORT_ERROR_CODES:
        return False
    stage = _safe_text(error.details.get("stage"), 80)
    if stage:
        return stage in _HOST_SAFE_PRE_ACCEPT_STAGES
    return error.code in {"GATEWAY_CONNECTION_FAILED", "GATEWAY_PROCESS_FAILED"}


def _may_have_reached_host(error: GatewayRequestError) -> bool:
    stage = _safe_text(error.details.get("stage"), 80)
    if stage in _HOST_SAFE_PRE_ACCEPT_STAGES:
        return False
    if error.code == "PI_ADAPTER_VERSION_MISMATCH":
        return stage == "request"
    return error.code in {
        "GATEWAY_CONNECTION_CLOSED",
        "GATEWAY_RESPONSE_INVALID",
        "GATEWAY_TIMEOUT",
    }


def _validated_chat_attachments(values: list[dict] | None, *, shared=False) -> list[dict]:
    if values is None:
        return []
    if not isinstance(values, list) or len(values) > MAX_CHAT_ATTACHMENTS:
        raise ValueError("chat attachments must contain at most 4 images")
    normalized = []
    total_bytes = 0
    for index, value in enumerate(values):
        if not isinstance(value, dict):
            raise ValueError("chat attachment is invalid")
        mime_type = str(value.get("mimeType") or "").strip().lower()
        signature = _CHAT_IMAGE_TYPES.get(mime_type)
        if shared and mime_type=="application/pdf":
            signature=(b"%PDF-",".pdf")
        if shared and mime_type not in {"image/png","image/jpeg","application/pdf"}:
            raise ValueError("共享附件只支持 PNG、JPEG 或 PDF。")
        if signature is None:
            raise ValueError("chat attachment type is unsupported")
        content = str(value.get("content") or "").strip()
        if not content or content.startswith("data:"):
            raise ValueError("chat attachment content is invalid")
        try:
            body = base64.b64decode(content, validate=True)
        except (binascii.Error, ValueError) as exc:
            raise ValueError("chat attachment content is invalid") from exc
        if not body or len(body) > MAX_CHAT_ATTACHMENT_BYTES:
            raise ValueError("chat attachment exceeds the per-image size limit")
        if mime_type == "image/webp":
            magic_matches = (
                body.startswith(signature[0])
                and len(body) >= 12
                and body[8:12] == b"WEBP"
            )
        else:
            magic_matches = body.startswith(signature[0])
        if not magic_matches:
            raise ValueError("chat attachment content does not match its image type")
        total_bytes += len(body)
        if total_bytes > MAX_CHAT_ATTACHMENTS_TOTAL_BYTES:
            raise ValueError("chat attachments exceed the total size limit")
        supplied_name = str(value.get("fileName") or "").replace("\\", "/")
        supplied_name = supplied_name.rsplit("/", 1)[-1].strip()
        if not supplied_name or any(ord(character) < 32 for character in supplied_name):
            supplied_name = f"image-{index + 1}{signature[1]}"
        normalized.append(
            {
                "type": "document" if mime_type=="application/pdf" else "image",
                "mimeType": mime_type,
                "fileName": supplied_name[:120],
                "content": content,
            }
        )
    return normalized


def _workspace_gateway_failure_text(error: GatewayRequestError) -> str:
    code = str(error.code or "GATEWAY_REQUEST_FAILED")
    details = error.details if isinstance(error.details, dict) else {}
    if code in {"NANOBOT_CAPABILITY_UNAVAILABLE", "PI_CAPABILITY_UNAVAILABLE"}:
        return "此宿主尚未开放该输入能力，请检查实例支持的附件或技能试用范围。"
    if code == "WORKSPACE_RUN_IN_PROGRESS":
        return "\u4e0a\u4e00\u6761\u7f51\u9875\u4efb\u52a1\u4ecd\u5728\u5904\u7406\uff0c\u672c\u6b21\u8bf7\u6c42\u6ca1\u6709\u6392\u961f\u3002"
    if code == "GATEWAY_RUN_TIMEOUT_ABORTED":
        if details.get("hadToolActivity") is True:
            return "\u667a\u80fd\u4f53\u8fd0\u884c\u8d85\u65f6\uff0c\u5df2\u505c\u6b62\u540e\u7eed\u5904\u7406\uff1b\u5982\u6d89\u53ca\u5199\u64cd\u4f5c\uff0c\u8bf7\u5148\u6838\u5bf9\u4e1a\u52a1\u7cfb\u7edf\u7ed3\u679c\u3002"
        return "\u667a\u80fd\u4f53\u8fd0\u884c\u8d85\u65f6\uff0c\u5df2\u5b89\u5168\u4e2d\u6b62\uff1b\u672c\u6b21\u5c1a\u672a\u8c03\u7528\u4e1a\u52a1\u7cfb\u7edf\u3002"
    if code == "GATEWAY_RUN_TIMEOUT_ABORT_UNCONFIRMED":
        return "OpenClaw \u6682\u65f6\u65e0\u54cd\u5e94\uff0c\u672c\u6b21\u8bf7\u6c42\u5df2\u505c\u6b62\u7ee7\u7eed\u6392\u961f\uff1b\u5982\u6d89\u53ca\u5199\u64cd\u4f5c\uff0c\u8bf7\u5148\u6838\u5bf9\u4e1a\u52a1\u7cfb\u7edf\u7ed3\u679c\u3002"
    if code == "GATEWAY_SESSION_NOT_IDLE":
        return "\u4e0a\u4e00\u6761\u667a\u80fd\u4f53\u4efb\u52a1\u672a\u80fd\u53ca\u65f6\u7ed3\u675f\uff0c\u672c\u6b21\u8bf7\u6c42\u672a\u8fdb\u5165\u4e1a\u52a1\u7cfb\u7edf\u3002"
    if code == "GATEWAY_SESSION_STATE_UNAVAILABLE":
        return "\u6682\u65f6\u65e0\u6cd5\u786e\u8ba4\u667a\u80fd\u4f53\u4f1a\u8bdd\u662f\u5426\u7a7a\u95f2\uff0c\u672c\u6b21\u8bf7\u6c42\u672a\u8fdb\u5165\u4e1a\u52a1\u7cfb\u7edf\u3002"
    if code == "GATEWAY_START_STALLED_ABORTED":
        return "\u667a\u80fd\u4f53\u81ea\u52a8\u6062\u590d\u540e\u4ecd\u672a\u80fd\u542f\u52a8\uff0c\u5df2\u5b89\u5168\u4e2d\u6b62\uff1b\u672c\u6b21\u5c1a\u672a\u8c03\u7528\u4e1a\u52a1\u7cfb\u7edf\u3002"
    if code == "GATEWAY_START_STALLED_ABORT_UNCONFIRMED":
        return "\u667a\u80fd\u4f53\u542f\u52a8\u72b6\u6001\u65e0\u6cd5\u786e\u8ba4\uff0c\u5df2\u505c\u6b62\u81ea\u52a8\u6062\u590d\uff1b\u8bf7\u7a0d\u540e\u67e5\u8be2\u4efb\u52a1\u72b6\u6001\u3002"
    if code == "GATEWAY_START_RECOVERY_BLOCKED_TOOL_ACTIVITY":
        return "\u667a\u80fd\u4f53\u542f\u52a8\u5f02\u5e38\uff0c\u4f46\u68c0\u6d4b\u5230\u672c\u8f6e\u5df2\u5c1d\u8bd5\u8c03\u7528\u4e1a\u52a1\u5de5\u5177\uff1b\u5df2\u505c\u6b62\u81ea\u52a8\u91cd\u653e\uff0c\u8bf7\u5148\u6838\u5bf9\u4e1a\u52a1\u7cfb\u7edf\u72b6\u6001\u3002"
    if code == "GATEWAY_START_RECOVERY_EVIDENCE_UNAVAILABLE":
        return "\u667a\u80fd\u4f53\u542f\u52a8\u5f02\u5e38\uff0c\u4e14\u65e0\u6cd5\u786e\u8ba4\u672c\u8f6e\u662f\u5426\u5df2\u8c03\u7528\u4e1a\u52a1\u5de5\u5177\uff1b\u5df2\u505c\u6b62\u81ea\u52a8\u91cd\u653e\u3002"
    if code.startswith("GATEWAY_"):
        if details.get("hadToolActivity") is True:
            return (
                "OpenClaw \u5b9e\u65f6\u8fde\u63a5\u5df2\u4e2d\u65ad\uff1b\u672c\u6b21\u5df2\u8c03\u7528\u4e1a\u52a1\u80fd\u529b\uff0c"
                "\u4f46\u672a\u80fd\u53d6\u5f97\u6700\u7ec8\u7b54\u590d\u3002AgentBridge \u4e0d\u4f1a\u81ea\u52a8\u91cd\u653e\uff1b"
                "\u8bf7\u5237\u65b0\u67e5\u770b\u5df2\u843d\u76d8\u7ed3\u679c\uff0c\u6d89\u53ca\u5199\u64cd\u4f5c\u65f6\u8bf7\u5148\u6838\u5bf9\u4e1a\u52a1\u7cfb\u7edf\u3002"
            )
        return "OpenClaw \u6682\u65f6\u65e0\u54cd\u5e94\uff0c\u672c\u6b21\u8bf7\u6c42\u672a\u7ee7\u7eed\u8fdb\u5165\u4e1a\u52a1\u7cfb\u7edf\u3002"
    return f"\u667a\u80fd\u4f53\u672a\u80fd\u5b8c\u6210\u672c\u6b21\u8bf7\u6c42\uff08\u9519\u8bef\u7801\uff1a{code}\uff09\u3002"


def _terminal_chat_failure_text(item: dict[str, Any]) -> str:
    supplied = _safe_text(item.get("text"), 2_000)
    if supplied:
        return supplied
    if item.get("state") == "aborted":
        if item.get("hadToolActivity") is True:
            return "\u667a\u80fd\u4f53\u8fd0\u884c\u5df2\u505c\u6b62\uff1b\u4efb\u52a1\u5df2\u7ecf\u8c03\u7528\u4e1a\u52a1\u5de5\u5177\uff0c\u8bf7\u5148\u6838\u5bf9\u4e1a\u52a1\u7cfb\u7edf\u72b6\u6001\u3002"
        return "\u667a\u80fd\u4f53\u8fd0\u884c\u5df2\u505c\u6b62\uff0c\u5c1a\u672a\u8c03\u7528\u4e1a\u52a1\u5de5\u5177\uff0c\u53ef\u4ee5\u5b89\u5168\u5730\u91cd\u65b0\u53d1\u9001\u3002"
    return "\u667a\u80fd\u4f53\u672a\u80fd\u5b8c\u6210\u672c\u6b21\u8bf7\u6c42\u3002"


def _public_account(account: dict) -> dict:
    return {
        "accountId": account["account_id"],
        "username": account["username"],
        "state": account["state"],
        "lastLoginAt": account["last_login_at"],
    }


def _can_present_task_card(task: dict, card: dict, plan: dict | None, batch: dict | None) -> bool:
    """Only serial workflows have a single current card. Independent cards may coexist."""
    if task["status"] not in ACTIVE_TASK_STATUSES or card.get("state") != "pending":
        return False
    interaction_id = card["interactionId"]
    if plan:
        return (plan["state"] == "waiting_user" and task["current_interaction_id"] == interaction_id
                and any(step["step_key"] == plan["current_step_key"] and step["state"] == "waiting_user"
                        and step.get("interaction_id") == interaction_id for step in plan["steps"]))
    if batch:
        return (batch["state"] in {"running", "waiting_user"}
                and any(item["ordinal"] == batch["current_ordinal"] and item.get("interaction_id") == interaction_id
                        for item in batch["items"]))
    return True


def _public_task(task: dict) -> dict:
    names = (
        "task_id",
        "agent_host",
        "title",
        "status",
        "summary",
        "current_operation_id",
        "current_interaction_id",
        "version",
        "created_at",
        "updated_at",
        "finished_at",
    )
    result = {name: task.get(name) for name in names}
    summary = dict(task.get("summary") or {})
    recovery = summary.pop("oaPendingRecovery", None)
    if (isinstance(recovery, dict) and isinstance(recovery.get("originTaskId"), str)
            and re.fullmatch(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", recovery["originTaskId"])):
        summary["oaPendingRecovery"] = {"originalTaskId": recovery["originTaskId"]}
    command = summary.pop("command", None)
    if isinstance(command, dict):
        summary["preparation"] = {"state": command.get("state"),
            "selectedCount": len(command.get("selectedItems") or [])}
        if command.get("kind") in {"oa_pending_query", "oa_pending_prepare"}:
            summary["preparation"]["kind"] = command["kind"]
    result["summary"] = summary
    return result


_BUSINESS_READBACK_REASONS = frozenset({
    "read_budget_exceeded", "done_scan_unproven",
    "still_pending", "pending_response_invalid", "pending_coverage_incomplete",
    "pending_coverage_inconsistent", "done_response_invalid", "done_affair_not_found",
    "done_affair_ambiguous", "done_title_mismatch", "done_detail_affair_mismatch",
    "done_detail_identity_unavailable", "done_identity_mismatch", "frozen_identity_incomplete",
})
_BUSINESS_READINESS_REASONS = frozenset({
    "body_loading", "content_loading", "submit_entry_unavailable", "page_unavailable", "page_loading",
})


def _unconsumed_pending_attempt(operation: dict, confirmation: sqlite3.Row) -> bool:
    """Prove this failed attempt stayed before its exact authorization boundary."""
    from agentbridge.adapters.seeyon_pending_actions import PendingActionContractMismatch
    from agentbridge.core.write_catalog import _TRUSTED_WRITE_DEFINITIONS
    pending_commits = {item["commit_capability"] for item in _TRUSTED_WRITE_DEFINITIONS.values()
                       if item["contract_error"] is PendingActionContractMismatch}
    if (operation.get("status") != "failed" or operation.get("error_code") != "CAPABILITY_EXECUTION_FAILED"
            or operation.get("capability_name") not in pending_commits
            or confirmation["authorization_state"] != "approved"
            or confirmation["commit_operation_id"] is not None or confirmation["consumed_at"] is not None
            or confirmation["authorization_capability"] != operation.get("capability_name")
            or confirmation["authorization_version"] != operation.get("capability_version")):
        return False
    exact_input = json.dumps({"authorization_id": confirmation["authorization_id"]},
                             ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(exact_input.encode()).hexdigest() == operation.get("input_hash")


def _business_error_evidence(operation: dict) -> dict:
    """Read only a bounded trailing object emitted by the controlled executor.

    Historic OA errors combine prose and diagnostic JSON. Neither the prose nor
    arbitrary nested fields are public API; callers separately whitelist values.
    """
    if operation.get("error_code") not in {"RESULT_UNKNOWN", "OA_PENDING_ACTION_NOT_READY"}:
        return {}
    message = operation.get("error_message")
    if not isinstance(message, str) or len(message) > 65_536:
        return {}
    decoder = json.JSONDecoder()
    starts = [match.start() for match in re.finditer(r"\{", message)][:8]
    for start in starts:
        try:
            evidence, end = decoder.raw_decode(message, start)
        except (ValueError, RecursionError):
            continue
        if isinstance(evidence, dict) and not message[end:].strip():
            return evidence
    return {}


def _public_observation_time(value: Any) -> str | None:
    if not isinstance(value, str) or len(value) > 40 or not re.fullmatch(
            r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{1,6})?(?:\+00:00|Z)", value):
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).isoformat()
    except ValueError:
        return None


def _public_business_execution(operation: dict, task: dict) -> dict | None:
    from agentbridge.core.write_catalog import _TRUSTED_WRITE_DEFINITIONS
    commits = {definition["commit_capability"] for definition in _TRUSTED_WRITE_DEFINITIONS.values()}
    capability = operation.get("capability_name")
    if capability not in commits:
        return None
    status = operation.get("status")
    phase = {"running": "preparing_submission", "created": "preparing_submission",
        "unknown": "outcome_unknown", "succeeded": "verified", "failed": "failed"}.get(status)
    if operation.get("error_code") == "OA_PENDING_ACTION_NOT_READY" and status == "failed":
        phase = "not_submitted"
    if task.get("status") == "outcome_unknown":
        phase = "outcome_unknown"
    elif task.get("status") == "failed" and phase == "verified":
        phase = "failed"
    if phase is None:
        return None
    result = {"schemaVersion": "agentbridge.business-execution.v1", "phase": phase}
    updated_at = _public_observation_time(operation.get("updated_at"))
    if updated_at:
        result["updatedAt"] = updated_at
    evidence = operation.get("result") if status == "succeeded" else _business_error_evidence(operation)
    evidence = evidence if isinstance(evidence, dict) else {}
    execution = evidence.get("execution")
    execution = execution if isinstance(execution, dict) else {}
    readback = execution.get("readback", evidence.get("readback"))
    readback = readback if isinstance(readback, dict) else {}
    readiness = execution.get("readiness")
    readiness = readiness if isinstance(readiness, dict) else {}
    reason = readiness.get("reason") if phase == "not_submitted" else readback.get("reason")
    allowed = _BUSINESS_READINESS_REASONS if phase == "not_submitted" else _BUSINESS_READBACK_REASONS
    if isinstance(reason, str) and reason in allowed:
        result["reason"] = reason
    observed_at = _public_observation_time(readback.get("last_observed_at"))
    if observed_at:
        result["lastObservedAt"] = observed_at
    attempts = readback.get("attempts")
    if isinstance(attempts, int) and not isinstance(attempts, bool) and 0 <= attempts <= 1000:
        result["observationCount"] = attempts
    dispatch = execution.get("dispatch")
    dispatch = dispatch if isinstance(dispatch, dict) else {}
    if dispatch.get("state") in {"scheduled", "invoked", "not_invoked", "observation_unavailable"}:
        result["submissionState"] = dispatch["state"]
    # Querying current pending items is read-only and never changes the original
    # unknown result or proves success merely because the item is absent.
    if capability.startswith("oa.") and task.get("status") == "outcome_unknown":
        result["readOnlyQuery"] = "oa_pending"
    return result


def _public_event(event: dict) -> dict:
    names = (
        "event_id",
        "task_id",
        "event_type",
        "created_at",
    )
    return {name: event.get(name) for name in names}


def _public_artifact(artifact: dict) -> dict:
    state = artifact.get("state")
    return {
        "artifact_id": artifact.get("artifact_id"),
        "task_id": artifact.get("task_id"),
        "artifact_type": artifact.get("artifact_type"),
        "filename": artifact.get("filename"),
        "content_type": artifact.get("content_type"),
        "byte_size": artifact.get("byte_size"),
        "download_url": (
            artifact.get("download_url") if state == "ready" else None
        ),
        "state": state,
        "created_at": artifact.get("created_at"),
        "expires_at": artifact.get("expires_at"),
    }


def _timeline_attachments(entry: dict) -> list[dict]:
    payload = entry.get("payload")
    raw = payload.get("attachments") if isinstance(payload, dict) else None
    return [item for item in raw if isinstance(item, dict)] if isinstance(raw, list) else []


def _public_timeline_entry(
    entry: dict,
    *,
    source: dict | None,
    is_origin: bool,
) -> dict:
    client_type = str((source or {}).get("client_type") or "system")
    display_label = (source or {}).get("label") or {
        "web": "Agent Workspace",
        "webchat": "Agent Workspace",
        "telegram": "Telegram",
        "openclaw-weixin": "微信",
        "system": "AgentBridge",
    }.get(client_type, "已关联客户端")
    dedupe_key = str(entry.get("dedupe_key") or "")
    message_key = (
        dedupe_key.removeprefix("message:")
        if entry.get("entry_type") == "chat_message"
        and dedupe_key.startswith("message:")
        else None
    )
    payload = entry.get("payload") or {}
    event_type = payload.get("eventType") if isinstance(payload, dict) else None
    if entry.get("entry_type") == "task_event" and isinstance(event_type, str) and event_type.startswith("task.oa_recovery."):
        payload = {"eventType": event_type, "taskId": entry.get("task_id")}
    if entry.get("entry_type") == "task_event" and event_type == "task.business.progress":
        from agentbridge.core.business_execution_progress import PENDING_PHASES
        observation = payload.get("payload") or {}
        if not isinstance(observation, dict):
            observation = {}
        payload = {"eventType":event_type, "taskId":entry.get("task_id")}
        if observation.get("phase") in PENDING_PHASES:
            payload["phase"] = observation["phase"]
        for key in ("operationId", "requestId"):
            value = observation.get(key)
            if isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9_.:-]{1,256}", value):
                payload[key] = value
        observed = _public_observation_time(observation.get("observedAt"))
        if observed:
            payload["observedAt"] = observed
    return {
        "entry_id": entry["entry_id"],
        "sequence": entry["sequence"],
        "entry_type": entry["entry_type"],
        "message_key": message_key,
        "task_id": entry.get("task_id"),
        "role": entry.get("role"),
        "text": entry.get("text"),
        "payload": payload,
        "created_at": entry["created_at"],
        "source": {
            "client_type": client_type,
            "display_label": display_label,
            "is_origin": bool(is_origin),
        },
    }


def _public_endpoint(endpoint: dict) -> dict:
    client_type = str(endpoint.get("client_type") or "unknown")
    display_label = endpoint.get("label") or {
        "web": "Agent Workspace",
        "telegram": "Telegram",
        "openclaw-weixin": "微信",
    }.get(client_type, "已关联客户端")
    return {
        "endpoint_id": endpoint.get("endpoint_id"),
        "client_type": client_type,
        "display_label": display_label,
        "capabilities": list(endpoint.get("capabilities") or []),
        "state": endpoint.get("state"),
        "created_at": endpoint.get("created_at"),
        "updated_at": endpoint.get("updated_at"),
        "last_seen_at": endpoint.get("last_seen_at"),
    }


def _visible_messages(result: Any) -> list[dict]:
    if not isinstance(result, dict):
        return []
    values = result.get("messages")
    if not isinstance(values, list):
        return []
    messages: list[dict] = []
    for value in values[-200:]:
        if not isinstance(value, dict):
            continue
        role = str(value.get("role") or "").strip().lower()
        if role not in {"user", "assistant"}:
            continue
        text = _message_text(value.get("content"))
        if not text:
            continue
        messages.append(
            {
                "id": _safe_text(
                    value.get("id") or value.get("messageId"),
                    256,
                ),
                "role": role,
                "text": text,
                "timestamp": _safe_text(
                    _visible_timestamp(
                        value.get("timestamp")
                        or value.get("createdAt")
                        or value.get("created_at")
                    ),
                    80,
                ),
            }
        )
    return messages


def _visible_timestamp(value: Any) -> str | None:
    text = _safe_text(value, 80)
    if not text:
        return None
    if text.isdigit():
        numeric = int(text)
        if 1_000_000_000 <= numeric < 10_000_000_000:
            seconds = float(numeric)
        elif 1_000_000_000_000 <= numeric < 10_000_000_000_000:
            seconds = numeric / 1_000
        else:
            return text
        try:
            return datetime.fromtimestamp(
                seconds,
                tz=timezone.utc,
            ).isoformat(timespec="milliseconds")
        except (OverflowError, OSError, ValueError):
            return text
    return text


def _message_text(content: Any) -> str:
    if isinstance(content, str):
        return content[:WORKSPACE_RESPONSE_MAX_CHARACTERS]
    if not isinstance(content, list):
        return ""
    parts: list[str] = []
    for item in content:
        if not isinstance(item, dict):
            continue
        if item.get("type") in {"text", "input_text", "output_text"}:
            text = item.get("text")
            if isinstance(text, str) and text.strip():
                parts.append(text.strip())
        if sum(len(part) for part in parts) >= WORKSPACE_RESPONSE_MAX_CHARACTERS:
            break
    return "\n".join(parts)[:WORKSPACE_RESPONSE_MAX_CHARACTERS]


def _safe_text(value: object, maximum: int) -> str | None:
    if not isinstance(value, (str, int, float)):
        return None
    normalized = str(value).strip()
    return normalized[:maximum] if normalized else None
