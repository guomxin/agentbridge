"""Fault-injection tests proving interruption stages, categories and recovery boundaries persist."""
from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
import json
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from starlette.exceptions import HTTPException

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "integrations/nanobot-agentbridge"))
sys.path.insert(0, str(ROOT / "integrations/pi-agentbridge"))

from agentbridge.workspace.gateway import GatewayRequestError
from nanobot_agentbridge.runs import RunCoordinator
from nanobot_agentbridge.telegram_errors import TelegramUnavailable
from nanobot_agentbridge.turn_transport import TracedSession, WorkerFailure, category, phase, recovery_policy
from pi_agentbridge.ledger import Ledger
from pi_agentbridge.runtime import PiRuntime
from pi_agentbridge.server import Host as PiHost, binding_key as pi_binding_key
from tests.support.nanobot_telegram_loopback import BOT, fixture as telegram_fixture, update as telegram_update


def _http_status_error(code: int) -> httpx.HTTPStatusError:
    req = httpx.Request("POST", "https://central.invalid/mcp")
    resp = httpx.Response(code, request=req)
    return httpx.HTTPStatusError("sensitive-body-token", request=req, response=resp)


def test_http_status_and_provider_errors_classify_without_leaking_secrets(monkeypatch):
    assert category(_http_status_error(429)) == "rate_limited"
    assert category(_http_status_error(503)) == "upstream_http_5xx"
    assert category(_http_status_error(403)) == "binding_or_permission"
    assert category(_http_status_error(400)) == "upstream_http_4xx"

    monkeypatch.setitem(sys.modules, "nanobot", SimpleNamespace())
    monkeypatch.setitem(sys.modules, "nanobot.providers", SimpleNamespace())
    monkeypatch.setitem(sys.modules, "nanobot.providers.factory", SimpleNamespace(make_provider=lambda _c: None))
    from nanobot_agentbridge.provider import CheckedProvider

    provider = object.__new__(CheckedProvider)
    provider.failed = False
    provider.read_task = None
    provider.skill_context = ""
    provider.turn_material = None

    async def exercise(exc=None, response=None):
        provider.failed = False
        provider.failure_category = None
        async def chat(**_kwargs):
            if exc is not None:
                raise exc
            return response
        provider.provider = SimpleNamespace(chat_stream_with_retry=chat)
        with pytest.raises(WorkerFailure) as caught:
            await provider.chat_stream_with_retry(messages=[{"role": "user", "content": "hi"}])
        assert caught.value.stage == "model"
        assert "sensitive" not in str(caught.value)
        return caught.value.category

    assert asyncio.run(exercise(exc=_http_status_error(429))) == "model_overload"
    assert asyncio.run(exercise(exc=httpx.ReadTimeout("sensitive-timeout"))) == "timeout"
    assert asyncio.run(exercise(exc=ConnectionResetError("sensitive-reset"))) == "transport"
    assert asyncio.run(exercise(response=SimpleNamespace(finish_reason="error", content="overloaded sensitive"))) == "model_overload"
    assert asyncio.run(exercise(response=SimpleNamespace(finish_reason="error", content="bad gateway sensitive"))) == "model_provider"


def test_traced_session_tags_init_list_tools_and_call_tool_phases():
    seen = []

    class FakeSession:
        async def initialize(self):
            return {"ok": True}

        async def list_tools(self, cursor=None):
            raise httpx.ReadTimeout("sensitive-list")

        async def call_tool(self, name, args=None, meta=None):
            raise _http_status_error(429)

    session = TracedSession(FakeSession(), "NanoBot", on_trace=lambda stage, **kw: seen.append((stage, kw)))
    asyncio.run(session.initialize())
    assert seen == [("mcp_init", {"tool": None, "reason": None})]

    with pytest.raises(httpx.ReadTimeout) as list_exc:
        asyncio.run(session.list_tools())
    assert phase(list_exc.value) == "tools_list"
    assert category(list_exc.value) == "timeout"

    with pytest.raises(httpx.HTTPStatusError) as call_exc:
        asyncio.run(session.call_tool("agentbridge_task_plan_catalog", {}))
    assert phase(call_exc.value) == "planning"
    assert category(call_exc.value) == "rate_limited"


def test_nanobot_run_persists_post_tool_disconnect_and_process_restart(tmp_path):
    async def exercise():
        owner = RunCoordinator(tmp_path)
        binding = dict(subject="alice", endpoint="ep-1", conversation="conv-1")
        try:
            async def execute(run_id, emit):
                owner.record_step(run_id, "task", task_id="task-abc12345")
                owner.record_step(run_id, "tool_started", tool="database_execute", task_id="task-abc12345")
                owner.record_step(run_id, "tool_finished", tool="database_execute", task_id="task-abc12345")
                raise WorkerFailure("timeout", "finish")

            row = owner.accept(**binding, request_key="req-post-tool", payload_digest="d1", execute=execute)
            await owner._tasks[row["run_id"]]
            diag = owner.diagnostic(row["run_id"], **binding)
            assert diag["taskId"] == "task-abc12345"
            assert diag["lastConfirmedStage"] == "tool_finished"
            assert diag["lastTool"] == "database_execute"
            assert diag["failureStage"] == "finish"
            assert diag["failureCategory"] == "timeout"
            assert diag["terminalState"] == "unknown"
            assert diag["recoveryAllowed"] == "reconcile_only"
            assert [s["stage"] for s in diag["steps"]] == ["task", "tool_started", "tool_finished"]
        finally:
            await owner.close()

    asyncio.run(exercise())

    # Inject a hard crash mid-run and verify startup restart recovery marks process_restart.
    crash_dir = tmp_path / "crash"
    script = """
import asyncio, os, sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from nanobot_agentbridge.runs import RunCoordinator
async def main():
    owner = RunCoordinator(Path(sys.argv[2]))
    async def execute(run_id, emit):
        owner.record_step(run_id, "task", task_id="task-crash1234")
        owner.record_step(run_id, "tool_started", tool="agentbridge_skill_get", task_id="task-crash1234")
        os._exit(7)
    owner.accept(subject="alice", endpoint="ep-1", conversation="conv-1",
                 request_key="req-crash", payload_digest="d2", execute=execute)
    await asyncio.Event().wait()
asyncio.run(main())
"""
    res = subprocess.run([sys.executable, "-I", "-c", script, str(ROOT / "integrations/nanobot-agentbridge"), str(crash_dir)], timeout=10)
    assert res.returncode == 7
    restarted = RunCoordinator(crash_dir)
    try:
        binding = dict(subject="alice", endpoint="ep-1", conversation="conv-1")
        row = restarted.lookup("req-crash", **binding)
        assert row["state"] == "unknown"
        diag = restarted.diagnostic(row["run_id"], **binding)
        assert diag["taskId"] == "task-crash1234"
        assert diag["lastConfirmedStage"] == "tool_started"
        assert diag["lastTool"] == "agentbridge_skill_get"
        assert diag["failureStage"] == "tool_started"
        assert diag["failureCategory"] == "process_restart"
        assert diag["recoveryAllowed"] == "reconcile_only"
    finally:
        asyncio.run(restarted.close())


def test_pi_ledger_persists_post_tool_overload_and_restart_without_replay(tmp_path):
    async def exercise():
        ledger = Ledger(tmp_path, "pi-diag")
        binding = json.dumps(["owner", "ep-pi", "telegram:1:2", "conv-pi", "cred"])
        try:
            async def execute(run_id, history, emit):
                ledger.record_step(run_id, "task", task_id="task-pi123456")
                emit("tool_started", "database_execute")
                emit("tool_finished", "database_execute")
                ledger.record_step(run_id, "tool_result_sent", task_id="task-pi123456")
                raise WorkerFailure("model_overload", "model_after_tool")

            row = ledger.accept("owner", binding, "req-pi-1", "dig", "prompt", execute)
            await ledger.active[row["id"]]
            diag = ledger.diagnostic(row["id"], subject="owner", endpoint="ep-pi", conversation="conv-pi")
            assert diag["taskId"] == "task-pi123456"
            assert diag["lastConfirmedStage"] == "tool_result_sent"
            assert diag["lastTool"] == "database_execute"
            assert diag["failureStage"] == "model_after_tool"
            assert diag["failureCategory"] == "model_overload"
            assert diag["terminalState"] == "unknown"
            assert diag["recoveryAllowed"] == "reconcile_only"

            entered = asyncio.Event()
            async def hang(run_id, history, emit):
                emit("tool_started", "agentbridge_task_plan_catalog")
                entered.set()
                await asyncio.Event().wait()

            second = ledger.accept("owner", binding, "req-pi-2", "dig2", "prompt2", hang)
            await entered.wait()
            await ledger.close()
        finally:
            pass

        recovered = Ledger(tmp_path, "pi-diag")
        try:
            diag2 = recovered.diagnostic(second["id"], subject="owner", endpoint="ep-pi", conversation="conv-pi")
            assert diag2["terminalState"] == "unknown"
            assert diag2["lastConfirmedStage"] == "tool_started"
            assert diag2["lastTool"] == "agentbridge_task_plan_catalog"
            assert diag2["failureCategory"] == "process_restart"
            assert diag2["recoveryAllowed"] == "reconcile_only"
        finally:
            await recovered.close()

    asyncio.run(exercise())


@pytest.mark.parametrize(("exc", "expected_status", "expected_cat", "expected_recovery"), [
    (httpx.ReadTimeout("transient"), 503, "timeout", "pre_admission_retry"),
    (_http_status_error(429), 503, "rate_limited", "pre_admission_retry"),
    (PermissionError("revoked"), 403, "binding_or_permission", "none"),
])
def test_pi_accept_distinguishes_transient_admission_failure_from_permission_denial(
    tmp_path, exc, expected_status, expected_cat, expected_recovery
):
    async def exercise():
        host = object.__new__(PiHost)
        host.instance = "pi-test"
        host.runtime = SimpleNamespace(ready=True, images=False)
        host.level = "L3"
        host.coordinator = None
        host.cards = SimpleNamespace(waiting=lambda *_: None)
        owner = dict(
            user_subject="owner", endpoint_id="web-1", endpoint_key="workspace:pi-test:u",
            session_key="conv", credential_ref="cred", tokenFile="tok",
        )
        host.bindings = {pi_binding_key(owner): owner}
        host.telegram = SimpleNamespace(verified=AsyncMock(return_value=None))
        host.ledger = Ledger(tmp_path, "pi-test")

        @asynccontextmanager
        async def failing_bound(_record, **_kwargs):
            raise exc
            yield  # pragma: no cover

        host.bound_session = failing_bound
        try:
            with pytest.raises(HTTPException) as caught:
                await host.action("accept", {"binding": owner, "requestKey": "req-admit-1", "message": "hello"})
            assert caught.value.status_code == expected_status
            assert host.ledger.lookup(json.dumps(pi_binding_key(owner), ensure_ascii=False), "req-admit-1") is None
            diag = host.ledger.admission_diagnostic("req-admit-1", endpoint="web-1")
            assert diag["stage"] == "admission_bind"
            assert diag["category"] == expected_cat
            assert diag["recoveryAllowed"] == expected_recovery
        finally:
            await host.ledger.close()

    asyncio.run(exercise())


def test_telegram_pilot_correlates_admission_interruption_work_log_binding_and_lost_receipt(tmp_path, monkeypatch):
    with telegram_fixture(tmp_path) as (state, _, create):
        pilot = create()

        # 1. Pre-admission connect error preserves exact failure stage & pre_admission_retry.
        def fail_connect(*_args, **_kwargs):
            raise GatewayRequestError("GATEWAY_CONNECTION_FAILED", "无法连接宿主。", {"stage": "connect"})

        monkeypatch.setattr(pilot.gateway, "send_dispatch", fail_connect)
        monkeypatch.setattr(pilot.gateway, "dispatch_evidence", lambda *_a: {"prompt_observed": False})
        pilot.ingest(telegram_update(1, 501, message=20, text="请预览工作日志"))
        pilot.reconcile()
        assert pilot._record(501, 20)["state"] == "admission_unknown"
        tr_conn = pilot.trace(501, 20)
        assert tr_conn["failure_stage"] == "admission_connect"
        assert tr_conn["failure_category"] == "transport"
        assert tr_conn["recovery_allowed"] == "pre_admission_retry"
        assert tr_conn["delivery_state"] == "not_sent"

        # 2. Post-write request disconnect keeps recovery_allowed=reconcile_only (never blind retry).
        def fail_request(*_args, **_kwargs):
            raise GatewayRequestError("GATEWAY_CONNECTION_CLOSED", "宿主收据待核对。", {"stage": "request"})

        monkeypatch.setattr(pilot.gateway, "send_dispatch", fail_request)
        pilot.ingest(telegram_update(2, 501, message=21, text="请预览空日期日志"))
        pilot.reconcile()
        tr_req = pilot.trace(501, 21)
        assert tr_req["failure_stage"] == "admission_request"
        assert tr_req["failure_category"] == "transport"
        assert tr_req["recovery_allowed"] == "reconcile_only"

        # 3. Work-log recovery hitting transient _binding error is NOT misclassified as admission_unknown.
        orig_request = pilot.gateway._request
        fail_next_binding = {"remaining": 0, "lookups": 0}
        def intercept_request(action, body, **kw):
            if action == "telegram-task":
                fail_next_binding["lookups"] += 1
                fail_next_binding["remaining"] = fail_next_binding["lookups"]
                return {"state": "not_found"}
            return orig_request(action, body, **kw)

        monkeypatch.setattr(pilot.gateway, "_request", intercept_request)
        orig_binding = pilot._binding
        def flaky_binding(chat):
            if fail_next_binding["remaining"]:
                fail_next_binding["remaining"] -= 1
                raise TelegramUnavailable("transient-verify-error")
            return orig_binding(chat)

        monkeypatch.setattr(pilot, "_binding", flaky_binding)
        pilot.ingest(telegram_update(3, 501, message=28, text="请找回我的 2026 年 12 月 2 日工作日志填写卡。"))
        assert pilot._record(501, 28)["state"] == "delivered"
        assert pilot.trace(501, 28)["last_confirmed_stage"] == "delivery_confirmed"
        assert fail_next_binding == {"remaining": 0, "lookups": 1}
        pilot.ingest(telegram_update(4, 501, message=29, text="请找回我的 2026 年 12 月 3 日工作日志填写卡。"))
        assert fail_next_binding == {"remaining": 0, "lookups": 2}
        monkeypatch.setattr(pilot, "_binding", orig_binding)
        pilot.reconcile()
        assert pilot._record(501, 29)["state"] == "binding_unavailable"
        tr_wl = pilot.trace(501, 29)
        assert tr_wl["last_confirmed_stage"] == "work_log_recovery"
        assert tr_wl["failure_stage"] == "binding"
        assert tr_wl["failure_category"] == "transport"
        assert tr_wl["recovery_allowed"] == "pre_admission_retry"
        pilot.db.close()

    # 4. Lost delivery receipt retains delivery_unknown, correlates run_id & task_id, recovery_allowed=none.
    lost_dir = tmp_path / "lost"
    lost_dir.mkdir(mode=0o700)
    with telegram_fixture(lost_dir) as (state, _, create):
        pilot = create()
        orig_evidence = pilot.gateway.dispatch_evidence
        def enriched_evidence(dispatch, binding, run_ref):
            res = orig_evidence(dispatch, binding, run_ref)
            if res.get("prompt_observed"):
                res["diagnostic"] = {
                    "taskId": "task-lost1234",
                    "lastConfirmedStage": "completed",
                    "failureStage": None,
                    "failureCategory": None,
                    "recoveryAllowed": "none",
                }
            return res

        monkeypatch.setattr(pilot.gateway, "dispatch_evidence", enriched_evidence)
        state["updates"] = [telegram_update(1, 501, message=30)]
        state["lost_delivery"] = True
        pilot.poll_once()
        assert pilot._record(501, 30)["state"] == "delivery_unknown"
        tr_lost = pilot.trace(501, 30)
        assert tr_lost["run_id"] is not None
        assert tr_lost["task_id"] == "task-lost1234"
        assert tr_lost["failure_stage"] == "delivery_sending"
        assert tr_lost["failure_category"] == "delivery_unknown"
        assert tr_lost["delivery_state"] == "delivery_unknown"
        assert tr_lost["delivery_receipt"] is None
        assert tr_lost["recovery_allowed"] == "none"
        assert len(state["deliveries"]) == 1
        pilot.db.close()

        # Restart never resends delivery_unknown.
        pilot = create()
        pilot.poll_once()
        assert len(state["deliveries"]) == 1
        pilot.db.close()


def test_recovery_policy_never_permits_replay_after_side_effect_or_send():
    assert recovery_policy(last_confirmed_stage="intake", failure_stage="admission_connect",
                           failure_category="transport", terminal_state="admission_unknown", has_run=False) == "pre_admission_retry"
    assert recovery_policy(last_confirmed_stage="intake", failure_stage="admission_request",
                           failure_category="transport", terminal_state="admission_unknown", has_run=False) == "reconcile_only"
    assert recovery_policy(last_confirmed_stage="tool_finished", failure_stage="model_after_tool",
                           failure_category="model_overload", terminal_state="unknown", has_run=True, has_task=True) == "reconcile_only"
    assert recovery_policy(last_confirmed_stage="delivery_sending", failure_stage="delivery_sending",
                           failure_category="delivery_unknown", terminal_state="delivery_unknown",
                           has_run=True, delivery_state="delivery_unknown") == "none"


def test_pi_runtime_translates_worker_failed_stage_and_category(tmp_path):
    script = tmp_path / "fake-worker.py"
    script.write_text(
        "import json, sys\n"
        "req = json.loads(sys.stdin.readline())\n"
        "rid = req['runId']\n"
        "print(json.dumps({'runId': rid, 'kind': 'stage', 'stage': 'tool_result_sent'}), flush=True)\n"
        "print(json.dumps({'runId': rid, 'kind': 'model_error', 'reason': 'overload'}), flush=True)\n"
        "print(json.dumps({'runId': rid, 'kind': 'failed', 'stage': 'model_after_tool', 'category': 'model_overload'}), flush=True)\n"
        "sys.exit(1)\n",
        encoding="utf-8",
    )
    state = tmp_path / "state"
    state.mkdir(mode=0o700)
    runtime = object.__new__(PiRuntime)
    runtime.state = state
    runtime.node = Path(sys.executable)
    runtime.sdk = tmp_path
    runtime.model = {"provider": "synthetic", "id": "synthetic"}
    traces = []

    async def exercise():
        from unittest.mock import patch
        with patch("pi_agentbridge.runtime.Path.with_name", return_value=script):
            with pytest.raises(WorkerFailure) as caught:
                await runtime.invoke(
                    "chat",
                    subject="owner",
                    run="run-pi-fail",
                    emit=lambda *_: None,
                    trace=lambda stage, **kw: traces.append((stage, kw)),
                    message="hi",
                )
        assert caught.value.stage == "model_after_tool"
        assert caught.value.category == "model_overload"
        assert ("tool_result_sent", {}) in traces
        assert ("model_error", {"reason": "model_overload"}) in traces

    asyncio.run(exercise())


def test_recovery_binding_retry_never_resends_or_switches_recipient(tmp_path, monkeypatch):
    from unittest.mock import Mock
    from nanobot_agentbridge.telegram_navigation import TelegramNavigation
    from nanobot_agentbridge.telegram_errors import TelegramUnavailable

    with telegram_fixture(tmp_path) as (_, _, create):
        pilot = create()
        lookup = Mock(return_value={"state": "waiting_user", "lookupOnly": True, "taskId": "existing-card"})
        send = Mock(return_value=None)
        monkeypatch.setattr(pilot.gateway, "_request", lookup)
        monkeypatch.setattr(pilot, "_confirmed_send", send)
        navigation = TelegramNavigation(pilot)
        for n, proof in enumerate(("changed", "original"), 1):
            check = Mock(side_effect=[TelegramUnavailable("offline"), ({"owner": 1}, proof)])
            monkeypatch.setattr(pilot, "_binding", check)
            assert navigation.handle(501, n, {"owner": 1}, "original", None, "continue", None, work_log="找回原卡")
            assert check.call_count == 2 and lookup.call_count == n
            assert send.call_count == n - 1
            expected = "binding_changed" if n == 1 else "delivery_unknown"
            assert pilot.trace(501, n)["terminal_state"] == expected
        pilot.db.close()


def test_long_native_trace_preserves_counts_and_first_error_outside_sample(tmp_path):
    binding = dict(subject="alice", endpoint="ep-1", conversation="conv-1")

    async def exercise():
        owner = RunCoordinator(tmp_path)
        try:
            async def execute(run_id, emit):
                for i in range(72):
                    owner.record_step(run_id, "model_request")
                owner.record_step(run_id, "tool_error", reason="timeout")
                owner.record_step(run_id, "model_error", reason="invalid_data")
                owner.record_step(run_id, "tool_error", reason="invalid_data")
                return "完成"
            row = owner.accept(**binding, request_key="req-long", payload_digest="d", execute=execute)
            await owner._tasks[row["run_id"]]
        finally:
            await owner.close()
        restored = RunCoordinator(tmp_path)
        try:
            diag = restored.diagnostic(row["run_id"], **binding)
            assert len(diag["steps"]) == 64
            assert diag["stageCounts"] == dict(model_request=72, tool_error=2, model_error=1)
            assert diag["firstError"]["stage"] == "tool_error"
            assert diag["firstError"]["category"] == "timeout" and diag["elapsedMs"] >= 0
        finally:
            await restored.close()
    asyncio.run(exercise())
