"""Workspace business actions, daily work, watches, OA recovery, and queued preparations."""

from __future__ import annotations

from contextlib import contextmanager
from datetime import date, datetime, timezone
import logging
import re
import threading
import time
from typing import Any

from agentbridge.workspace.formatting import _public_timeline_entry
from agentbridge.workspace.gateway import GatewayRequestError
from agentbridge.workspace.host_instances import LEGACY_INSTANCE_ID
from agentbridge.workspace.stores import WorkspaceConflictError


_LOG = logging.getLogger(__name__)


class WorkspaceBusinessActionsMixin:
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
        with self._comparison_slot(subject):
            pinned = {**account, "_workspace_view_instance": refresh["instanceId"]}
            report = compare_day(self.service, pinned, day, refresh=True)
            if verify_origin() != origin:
                raise PermissionError("工作台绑定已变化，请刷新。")
            return report

    def compare_work_log(self, account, task_id, body, *, session_valid):
        from .work_log_comparison import compare

        self.require_task_origin(account, task_id)
        with self._comparison_slot(account["user_subject"]):
            return compare(self.service, account, task_id, body, session_valid=session_valid)

    @contextmanager
    def _comparison_slot(self, subject):
        with self._comparison_lock:
            if subject in self._comparing:
                raise WorkspaceConflictError("本人已有对照查询正在进行，请稍后刷新已有记录。")
            self._comparing.add(subject)
        try:
            yield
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
