from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
import time
from unittest.mock import patch

import pytest

from agentbridge.core.runtime_governance import RuntimeGovernanceStore
from agentbridge.workspace.nanobot_gateway import NanoBotGatewayClient
from agentbridge.workspace.performance import WorkspacePerformance
from agentbridge.mcp.central import _request_runtime_context
from tests.test_pi_workspace import pi  # noqa: F401
from tests.test_workspace_host_dispatch_routing import workspace  # noqa: F401


def _check_cancelled(app, dispatch, business_state):
    store = app.service.runtime_governance
    assert app.store.get_host_dispatch(dispatch["dispatch_id"])["state"] == business_state
    trace = store.trace_for_request("workspace:" + dispatch["idempotency_key"], user_subject=dispatch["user_subject"])
    assert trace["status"] == "cancelled" and trace["finished_at"]
    terminal = [s for s in store.trace_detail(trace["trace_id"])["spans"] if s["stage"] == "workspace.host.terminal"]
    assert len(terminal) == 1 and terminal[0]["status"] == "cancelled"
    assert terminal[0]["metadata"]["dispatchState"] == business_state
    assert app.performance.diagnostics()["dropped"]["dispatch"] == 0
    metrics = {m["metricKey"]: m for m in store.refresh_slo_rollups()["metrics"]}
    assert metrics["workspace_user_cancelled_count"]["value"] == 1
    assert metrics["trace_success_rate"]["sampleCount"] == 0


@pytest.mark.parametrize("waiting", [False, True])
def test_cancel_before_acceptance_settles_once_even_after_restart(workspace, waiting):
    app, account = workspace
    app.send_chat_stream(account, message="取消排队", idempotency_key="cancel-queued")
    dispatch = app.store.list_host_dispatches(user_subject=account["user_subject"])[0]
    if waiting:
        claim = app.store.claim_next_host_dispatch(account_id=account["account_id"], claim_owner="test")
        app.performance.record(claim, "workspace.dispatch.claimed")
        app.store.mark_host_dispatch_waiting(dispatch["dispatch_id"], claim_token=claim["claim_token"],
                                             error_code="GATEWAY_NOT_READY", delay_seconds=30)
    for _ in range(2):
        assert app.cancel_chat_dispatch(account, dispatch["dispatch_id"])["state"] == "canceled"
        _check_cancelled(app, dispatch, "canceled")
        app.performance = WorkspacePerformance(app.service.runtime_governance)


@pytest.mark.parametrize("fixture,instance", [("workspace", "office"), ("pi", "pi-office")])
@pytest.mark.parametrize("worker_first", [True, False])
def test_confirmed_stop_and_host_terminal_can_arrive_in_either_order(request, tmp_path, fixture, instance, worker_first):
    setup = request.getfixturevalue(fixture)
    app, account = (setup.app, setup.accounts["a"]) if fixture == "pi" else setup
    choices = app.hosts.set_default(account["account_id"], instance, expected_revision=1)
    with patch.object(app, "_ensure_dispatch_worker"):
        app.send_chat_stream(account, message="主动停止", idempotency_key="stop-after-accept",
                             instance_id=instance, expected_revision=choices["revision"])
    claim = app.store.claim_next_host_dispatch(account_id=account["account_id"], claim_owner="test")
    dispatch = app.store.mark_host_dispatch_accepted(claim["dispatch_id"], claim_token=claim["claim_token"], run_id="pinned")
    app.performance.record(dispatch, "workspace.host.accepted")
    route = app.store.dispatch_binding(dispatch)["route_ref"]
    if fixture == "workspace":
        app.host_routes[route] = NanoBotGatewayClient(
            url="http://127.0.0.1:1", token_file=tmp_path / "unused", instance_id=instance)

    def receipt(action, body):
        if worker_first and action == "cancel":
            app._observe_accepted_dispatch(dispatch)
        return {"runId": "pinned", "state": "stopped"}

    with patch.object(app.host_routes[route], "_request", side_effect=receipt):
        assert app.stop_chat_generation(account, dispatch["dispatch_id"])["runState"] == "stopped"
        if not worker_first:
            app._observe_accepted_dispatch(dispatch)
    _check_cancelled(app, dispatch, "stopped")


class WorkspacePerformanceTests(unittest.TestCase):
    def test_action_timings_keep_failed_attempts_when_the_same_request_later_recovers(self):
        with TemporaryDirectory() as tmp:
            store = RuntimeGovernanceStore(Path(tmp)/"runtime.db")
            timing = WorkspacePerformance(store)
            account = {"user_subject":"owner", "endpoint_id":"workspace-endpoint"}
            started_at = datetime.now(timezone.utc).isoformat()
            for status in ["failed", "failed", "succeeded"]:
                timing.record_action(account, "recovery_probe", "safe-request-key-001",
                    started=time.perf_counter(), started_at=started_at, task_id="task-1", status=status)
            trace = store.trace_for_request("workspace-action:recovery_probe:safe-request-key-001", user_subject="owner")
            with store._connect() as db:
                spans = db.execute("SELECT status,metadata_json FROM runtime_spans WHERE trace_id=? ORDER BY status", (trace["trace_id"],)).fetchall()
            self.assertEqual([row["status"] for row in spans], ["failed", "succeeded"])
            self.assertEqual(trace["status"], "succeeded")
            self.assertNotIn("opinion", str([dict(row) for row in spans]))

    def test_duration_dedupe_and_host_terminal_do_not_close_business_trace(self):
        with TemporaryDirectory() as tmp:
            store = RuntimeGovernanceStore(Path(tmp)/"runtime.db")
            business, _ = store.ensure_trace(user_subject="owner", task_id="business-task", request_id="turn-1")
            dispatch = {"dispatch_id":"dispatch-1", "idempotency_key":"turn-1", "user_subject":"owner",
                        "origin_endpoint_id":"endpoint-1", "created_at":(datetime.now(timezone.utc)-timedelta(seconds=2)).isoformat()}
            timing = WorkspacePerformance(store)
            timing.record(dispatch, "workspace.host.accepted")
            timing.record(dispatch, "workspace.host.accepted")
            timing.record(dispatch, "workspace.host.terminal", terminal=True)
            trace = store.trace_for_request("workspace:turn-1", user_subject="owner")
            self.assertEqual(trace["status"], "succeeded")
            WorkspacePerformance(store).record(dispatch, "workspace.host.terminal", status="stopped",
                                               terminal=True, user_cancelled=True)
            self.assertEqual(store.get_trace(trace["trace_id"]), trace)
            with store._connect() as db:
                spans = db.execute("SELECT stage,duration_ms FROM runtime_spans WHERE trace_id=?", (trace["trace_id"],)).fetchall()
                original = db.execute("SELECT status,finished_at FROM runtime_traces WHERE trace_id=?", (business["trace_id"],)).fetchone()
            self.assertEqual(len(spans), 2)
            self.assertGreaterEqual(spans[0]["duration_ms"], 1900)
            self.assertEqual(original["status"], "active")
            self.assertIsNone(original["finished_at"])

    def test_terminal_span_failure_rolls_back_trace_and_allows_retry(self):
        with TemporaryDirectory() as tmp:
            store = RuntimeGovernanceStore(Path(tmp) / "runtime.db")
            timing = WorkspacePerformance(store)
            dispatch = dict(dispatch_id="d", idempotency_key="r", user_subject="u", origin_endpoint_id="e",
                            created_at=datetime.now(timezone.utc).isoformat())
            with patch.object(store, "record_timing", return_value=None):
                timing.record(dispatch, "workspace.host.terminal", status="stopped", terminal=True)
            trace = store.trace_for_request("workspace:r", user_subject="u")
            self.assertEqual(trace["status"], "active")
            self.assertEqual(timing.diagnostics()["dropped"]["dispatch"], 1)
            timing.record(dispatch, "workspace.host.terminal", status="stopped", terminal=True)
            self.assertEqual(store.get_trace(trace["trace_id"])["status"], "cancelled")

    def test_telemetry_failure_does_not_reject_dispatch(self):
        class Unavailable:
            def trace_for_request(self, *args, **kwargs): raise RuntimeError("unavailable")
        WorkspacePerformance(Unavailable()).record({"dispatch_id":"d", "idempotency_key":"r", "user_subject":"u"}, "workspace.host.accepted")

    def test_request_and_run_correlation_do_not_change_task_or_lease(self):
        context = SimpleNamespace(request_context=SimpleNamespace(meta={
            "io.agentbridge/timing":{"requestId":"turn-1", "runId":"run-1", "taskId":"untrusted-task", "coordinatorLeaseVersion":999}}))
        result = _request_runtime_context(context)
        self.assertEqual(result["requestId"], "turn-1")
        self.assertEqual(result["hostRunId"], "run-1")
        self.assertIsNone(result["coordinatorLeaseVersion"])


if __name__ == "__main__":unittest.main()
