"""Transport boundaries common to both Python hosts. No replay of an RPC."""
from __future__ import annotations

import asyncio
import logging
import sqlite3
from time import monotonic

import httpx


def transport(tls):
    # httpcore retries only connection establishment. Read, write, protocol
    # and response failures may be post-admission and must reach the caller.
    return httpx.AsyncHTTPTransport(verify=tls, trust_env=False, retries=1,
                                    limits=httpx.Limits(keepalive_expiry=3.5))


PHASES = {
    "agentbridge_host_register": "registration",
    "agentbridge_host_identity_profile": "identity",
    "agentbridge_host_conversation": "conversation",
    "agentbridge_host_telegram_endpoint": "telegram_endpoint",
    "agentbridge_host_task_ensure": "task",
    "agentbridge_host_coordinator_lease_acquire": "lease",
    "agentbridge_server_profile": "profile",
    "agentbridge_skill_catalog": "catalog",
    "agentbridge_skill_get": "skill",
    "agentbridge_task_plan_catalog": "planning",
    "agentbridge_task_plan_prepare": "plan_prepare",
    "agentbridge_task_plan_get": "plan_get",
    "database_capabilities": "capabilities",
    "database_execute": "query",
    "oa_workflow_pending_list": "oa_pending",
    "oa_workflow_history_query": "oa_history",
    "oa_workflow_history_next": "oa_history",
    "agentbridge_host_task_finish": "finish",
    "agentbridge_host_task_snapshot": "snapshot",
    "agentbridge_host_timeline_append": "timeline",
    "agentbridge_host_task_continuation_resolve": "continuation",
    "agentbridge_host_daily_work": "daily_work",
}

STAGES = frozenset({
    *PHASES.values(),
    "intake",
    "binding",
    "reception",
    "admission_connect",
    "admission_bind",
    "admission_request",
    "admission_unknown",
    "work_log_recovery",
    "accepted",
    "mcp_connect",
    "mcp_init",
    "tools_list",
    "queued", "subject_lock", "startup", "worker_drain", "worker_exit",
    "central_open", "central_check", "central_checked", "central_finish",
    "model_prepare", "model_request", "model_sent", "model_headers", "model_first_packet", "model_finished",
    "model",
    "model_error",
    "model_after_tool",
    "tool",
    "tool_started",
    "tool_finished",
    "tool_error",
    "tool_wait",
    "tool_result_sent",
    "finalizing",
    "answer_generated",
    "delivery_sending",
    "delivery_confirmed",
    "completed",
    "reconciled",
    "stopped",
    "worker",
    "host",
    "multiple",
})

VALID_CATEGORIES = frozenset({
    "cancelled",
    "timeout",
    "binding_or_permission",
    "transport",
    "rate_limited",
    "upstream_http_5xx",
    "upstream_http_4xx",
    "model_overload",
    "model_provider",
    "model_incomplete",
    "model_aborted",
    "tool_closed",
    "invalid_tool_result",
    "invalid_data",
    "storage",
    "runtime",
    "process_restart",
    "process_exit",
    "delivery_unknown",
    "unconfirmed_operation",
    "admission_rejected",
    "admission_unavailable",
    "multiple",
    "other",
})

RECOVERY_MODES = frozenset({
    "none",
    "pre_admission_retry",
    "reconcile_only",
    "verify_receipt_only",
})

LIFECYCLE_STATES = frozenset({
    "unadmitted",
    "admitted",
    "tool_executed",
    "answer_generated",
    "sent",
    "confirmed",
    "delivery_unknown",
    "failed",
})

_PRE_ADMISSION_STAGES = frozenset({"intake", "binding", "reception", "admission_connect", "admission_bind"})
_TOOL_EXECUTED_STAGES = frozenset({
    "skill_load", "task", "lease", "tool_started", "tool_finished", "tool_error",
    "tool_wait", "tool_result_sent", "model_after_tool", "finish",
})
_TRANSIENT_CATEGORIES = frozenset({"timeout", "transport", "rate_limited", "upstream_http_5xx", "admission_unavailable"})


def lifecycle_state(*, last_confirmed_stage=None, failure_stage=None,
                    terminal_state=None, delivery_state=None, has_run=False):
    """Map persisted stage/delivery state into one unified, non-fabricated lifecycle bucket."""
    if delivery_state in {"delivered", "sent"} and (
        last_confirmed_stage == "delivery_confirmed" or terminal_state == "delivered"
    ):
        return "confirmed"
    if delivery_state == "delivery_unknown" or terminal_state == "delivery_unknown":
        return "delivery_unknown"
    if delivery_state == "sending" or last_confirmed_stage == "delivery_sending":
        return "sent"
    if last_confirmed_stage in {"answer_generated", "completed", "reconciled"} or terminal_state == "completed":
        return "answer_generated"
    if last_confirmed_stage in _TOOL_EXECUTED_STAGES:
        return "tool_executed"
    if not has_run and (
        failure_stage in _PRE_ADMISSION_STAGES
        or failure_stage in {"admission_request", "admission_unknown"}
        or last_confirmed_stage in _PRE_ADMISSION_STAGES
    ):
        return "unadmitted"
    if has_run or last_confirmed_stage in {
        "accepted", "startup", "mcp_connect", "mcp_init", "identity",
        "tools_list", "skill_catalog", "model", "finalizing", "work_log_recovery",
    }:
        return "admitted"
    return "failed"


def sanitize_stage(value, default="worker"):
    return value if isinstance(value, str) and value in STAGES else default


def sanitize_category(value, default="other"):
    return value if isinstance(value, str) and value in VALID_CATEGORIES else default


def sanitize_tool_name(value):
    import re
    if isinstance(value, str) and re.fullmatch(r"[a-z][a-z0-9_.-]{1,63}", value):
        return value
    return None


def sanitize_task_id(value):
    import re
    if isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9_-]{8,128}", value):
        return value
    return None


def classify_http_status(status_code):
    if status_code == 429:
        return "rate_limited"
    if status_code in (401, 403):
        return "binding_or_permission"
    if isinstance(status_code, int) and 500 <= status_code < 600:
        return "upstream_http_5xx"
    if isinstance(status_code, int) and 400 <= status_code < 500:
        return "upstream_http_4xx"
    return "other"


def classify_model_error(exc=None, *, text=None):
    import re
    if exc is not None:
        if isinstance(exc, httpx.HTTPStatusError):
            code = getattr(exc.response, "status_code", None)
            return "model_overload" if code == 429 else classify_http_status(code)
        base = category(exc)
        if base in {"cancelled", "timeout", "binding_or_permission", "transport", "rate_limited", "upstream_http_5xx", "upstream_http_4xx"}:
            return base
        haystack = f"{type(exc).__name__} {exc}"
    else:
        haystack = str(text or "")
    if re.search(r"\b(?:overloaded|rate[ _-]?limit|too many requests|429|capacity)\b", haystack, re.I):
        return "model_overload"
    if re.search(r"\b(?:timeout|timed out)\b", haystack, re.I):
        return "timeout"
    return "model_provider"


def recovery_policy(*, last_confirmed_stage, failure_stage=None, failure_category=None,
                    terminal_state="unknown", has_run=False, has_task=False, delivery_state=None):
    """Return a fail-closed recovery mode; unknown executions and sends never auto-replay."""
    if terminal_state in {"completed", "stopped", "delivered", "binding_changed"} and delivery_state != "delivery_unknown":
        return "none"
    if delivery_state == "delivery_unknown" or failure_stage == "delivery_sending" or failure_category == "delivery_unknown":
        return "none"
    if not has_run:
        if failure_stage in _PRE_ADMISSION_STAGES and failure_category in _TRANSIENT_CATEGORIES:
            return "pre_admission_retry"
        if failure_stage in {"admission_request", "admission_unknown"} or terminal_state == "admission_unknown":
            return "reconcile_only"
        return "none"
    if terminal_state == "unknown":
        if has_task or failure_category in {"process_restart", "unconfirmed_operation"}:
            return "reconcile_only"
        return "reconcile_only"
    return "none"


def category(exc):
    if isinstance(exc, BaseExceptionGroup):
        kinds = {category(e) for e in exc.exceptions}
        return kinds.pop() if len(kinds) == 1 else "multiple"
    if isinstance(exc, WorkerFailure):
        return exc.category
    tagged = getattr(exc, "_bridge_category", None)
    if isinstance(tagged, str) and tagged in VALID_CATEGORIES:
        return tagged
    if isinstance(exc, httpx.HTTPStatusError):
        return classify_http_status(getattr(exc.response, "status_code", None))
    return next((label for kind, label in (
        (asyncio.CancelledError, "cancelled"), ((TimeoutError, httpx.TimeoutException), "timeout"),
        (PermissionError, "binding_or_permission"), ((ConnectionError, httpx.TransportError), "transport"),
        (ValueError, "invalid_data"), (sqlite3.Error, "storage"), (RuntimeError, "runtime"),
    ) if isinstance(exc, kind)), "other")


def phase(exc):
    if isinstance(exc, BaseExceptionGroup):
        phases = {phase(e) for e in exc.exceptions}
        return phases.pop() if len(phases) == 1 else "multiple"
    if isinstance(exc, WorkerFailure):
        return exc.stage
    stage = getattr(exc, "_bridge_phase", None)
    return stage if stage in STAGES else "worker"


class TracedSession:
    """Log only fixed labels and a duration, including a swallowed cancellation."""
    def __init__(self, session, host, *, on_trace=None):
        self.session = session
        self.host = host
        self.on_trace = on_trace

    def __getattr__(self, name):
        return getattr(self.session, name)

    def _trace(self, stage, *, tool=None, reason=None):
        if self.on_trace is not None:
            try:
                self.on_trace(stage, tool=tool, reason=reason)
            except Exception:
                pass

    async def initialize(self, *args, **kwargs):
        start = monotonic()
        try:
            result = await self.session.initialize(*args, **kwargs)
            self._trace("mcp_init")
            return result
        except BaseException as exc:
            exc._bridge_phase = "mcp_init"
            logging.getLogger(__name__).warning(
                "%s MCP stage=mcp_init category=%s elapsed_ms=%d",
                self.host, category(exc), int((monotonic() - start) * 1000))
            raise

    async def list_tools(self, *args, **kwargs):
        start = monotonic()
        try:
            result = await self.session.list_tools(*args, **kwargs)
            self._trace("tools_list")
            return result
        except BaseException as exc:
            exc._bridge_phase = "tools_list"
            logging.getLogger(__name__).warning(
                "%s MCP stage=tools_list category=%s elapsed_ms=%d",
                self.host, category(exc), int((monotonic() - start) * 1000))
            raise

    async def call_tool(self, name, *args, **kwargs):
        start = monotonic()
        stage = PHASES.get(name, "tool")
        if stage == "conversation" and self.host == "NanoBot":
            data = args[0] if args else kwargs.get("arguments")
            action = data.get("action") if isinstance(data, dict) else None
            if action == "stop":
                # Best-effort cleanup must not overwrite the phase that failed.
                return await self.session.call_tool(name, *args, **kwargs)
            stage = {"open": "central_open", "check": "central_check", "finish": "central_finish",
                     "toolStep": "tool_started", "toolStatus": "tool_wait"}.get(action, stage)
            if stage != "tool_wait":
                self._trace(stage)
        try:
            result = await self.session.call_tool(name, *args, **kwargs)
            if stage in {"tool_started", "tool_wait"}:
                data = getattr(result, "structuredContent", None)
                mode = data.get("mode") if isinstance(data, dict) and not result.isError else None
                if mode == "waiting":
                    if stage == "tool_started":
                        self._trace("tool_wait")  # Don't fill the receipt with status polls.
                elif mode in ("direct", "continue", "final_only"):
                    self._trace("tool_finished", tool=sanitize_tool_name(name))
                else:
                    self._trace("tool_error", reason="invalid_data")
                return result
            done = {"central_check": "central_checked", "central_open": "conversation"}.get(stage, stage)
            if done != "central_finish":
                self._trace(done, tool=sanitize_tool_name(name))
            return result
        except BaseException as exc:
            if stage == "tool_started" and isinstance(exc, (TimeoutError, ConnectionError)):
                self._trace("tool_wait")  # native_turn reconciles a lost receipt via toolStatus.
            exc._bridge_phase = stage
            logging.getLogger(__name__).warning(
                "%s MCP stage=%s category=%s elapsed_ms=%d", self.host, stage,
                category(exc), int((monotonic() - start) * 1000))
            raise


class WorkerFailure(RuntimeError):
    def __init__(self, reason, stage=None, *, last_stage=None):
        self.stage = sanitize_stage(stage, "worker")
        self.last_stage = sanitize_stage(last_stage, self.stage) if last_stage is not None else None
        self.category = sanitize_category(reason, "other")
        super().__init__("SDK outcome unavailable")
