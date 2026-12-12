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
    "agentbridge_host_task_ensure": "task",
    "agentbridge_host_coordinator_lease_acquire": "lease",
    "agentbridge_skill_catalog": "catalog",
    "agentbridge_skill_get": "skill",
    "agentbridge_task_plan_catalog": "planning",
    "database_execute": "query",
    "agentbridge_host_task_finish": "finish",
}


def category(exc):
    if isinstance(exc, BaseExceptionGroup):
        kinds = {category(e) for e in exc.exceptions}
        return kinds.pop() if len(kinds) == 1 else "multiple"
    return next((label for kind, label in (
        (asyncio.CancelledError, "cancelled"), ((TimeoutError, httpx.TimeoutException), "timeout"),
        (PermissionError, "binding_or_permission"), ((ConnectionError, httpx.TransportError), "transport"),
        (ValueError, "invalid_data"), (sqlite3.Error, "storage"), (RuntimeError, "runtime"),
    ) if isinstance(exc, kind)), "other")


def phase(exc):
    if isinstance(exc, BaseExceptionGroup):
        phases = {phase(e) for e in exc.exceptions}
        return phases.pop() if len(phases) == 1 else "multiple"
    stage = getattr(exc, "_bridge_phase", None)
    return stage if stage in (*PHASES.values(), "tool") else "worker"


class TracedSession:
    """Log only fixed labels and a duration, including a swallowed cancellation."""
    def __init__(self, session, host):
        self.session = session
        self.host = host

    def __getattr__(self, name):
        return getattr(self.session, name)

    async def call_tool(self, name, *args, **kwargs):
        start = monotonic()
        try:
            return await self.session.call_tool(name, *args, **kwargs)
        except BaseException as exc:
            exc._bridge_phase = PHASES.get(name, "tool")
            logging.getLogger(__name__).warning(
                "%s MCP stage=%s category=%s elapsed_ms=%d", self.host, PHASES.get(name, "tool"),
                category(exc), int((monotonic() - start) * 1000))
            raise


class WorkerFailure(RuntimeError):
    def __init__(self, reason, stage=None):
        self.stage = stage if stage in (*PHASES.values(), "multiple", "tool") else "worker"
        self.category = reason if reason in (
            "cancelled", "timeout", "binding_or_permission", "transport", "invalid_data",
            "storage", "runtime", "multiple",
        ) else "other"
        super().__init__("SDK outcome unavailable")
