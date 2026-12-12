"""Read-only task dashboard, checked with actual role, task and watch stores."""
from datetime import datetime, timedelta, timezone
from unittest.mock import patch
import os

import pytest

from agentbridge.workspace.application import WorkspaceApplication
from agentbridge.workspace.host_instances import HostInstanceConflict
from agentbridge.workspace.stores import WorkspaceConflictError
from agentbridge.workspace.today import _watch_changes
from tests.support.latency_acceptance import LatencyAcceptanceFixture, LatencyContract, OWNER
from tests.test_business_watch_notifications import context, create_watch, observe, deliveries, revoke_permission
from tests.test_workspace_daily_comparison import workspace, DAY


@pytest.fixture(autouse=True)
def session_key(tmp_path, monkeypatch):
    key = tmp_path / "workspace-test-key"
    key.write_bytes(os.urandom(32))
    key.chmod(0o600)
    monkeypatch.setenv("AGENTBRIDGE_SESSION_KEY_FILE", str(key))


@pytest.fixture
def board(tmp_path):
    fixture = LatencyAcceptanceFixture(tmp_path / 'board', seed=False,
        latency=LatencyContract(io_delay_seconds=0, worker_start_seconds=0))
    try:
        yield fixture
    finally:
        fixture.close()


def test_today_get_shows_only_latest_result_and_never_runs_a_worker(board):
    assert board.app.today(board.account)["pending"]["status"] == "empty"
    first = board.add_query_case(case_key="first")
    second = board.add_query_case(case_key="second")
    with patch.object(board.service, "invoke", side_effect=AssertionError("GET must not invoke")):
        report = board.app.today(board.account)
        assert report["pending"]["status"] == "complete"
        item, = report["pending"]["items"]
        assert item["taskId"] == second["task_id"]
        assert set(item) == {"taskId", "title", "label", "at"}
        assert first["task_id"] not in str(report)
        assert report["pending"] == board.app.today(board.account)["pending"]
    with pytest.raises(PermissionError):
        board.app.today({**board.account, "_workspace_view_instance": "another"})
    with board.service.tasks._connect() as db:
        db.execute("UPDATE operations SET status='failed' WHERE operation_id=?", (second["operation_id"],))
    assert board.app.today(board.account)["pending"]["status"] == "unconfirmed"
    assert not board.app.today(board.account)["pending"]["items"]


def test_expired_results_and_lost_grants_are_not_presented_as_current(board):
    board.add_query_case()
    future = datetime.now(timezone.utc) + timedelta(hours=1)
    with patch("agentbridge.core.actionable_results._now", return_value=future):
        assert board.app.today(board.account)["pending"]["status"] == "expired"
    with patch.object(board.service.user_grants, "require_capability", side_effect=PermissionError):
        assert board.app.today(board.account)["pending"] == {"status": "unavailable", "items": []}


def test_today_keeps_outstanding_and_unknown_tasks_separate_when_daily_view_refreshes(board):
    a = board.add_query_case(case_key="a")
    b = board.add_query_case(case_key="b")
    with board.service.tasks._connect() as db:
        for task, state in [(a, "waiting_user"), (b, "outcome_unknown")]:
            db.execute("UPDATE agent_tasks SET status=? WHERE user_subject=? AND task_id=?", (state, OWNER, task["task_id"]))
    report = board.app.today(board.account)
    assert [r["taskId"] for r in report["waiting"]["items"]] == [a["task_id"]]
    assert [r["taskId"] for r in report["review"]["items"]] == [b["task_id"]]
    assert not report["pending"]["items"]


def test_today_groups_events_by_target_without_sending_or_querying(context):
    ctx = context
    watch = create_watch(ctx)
    for node in ("节点1", "节点2"):
        watch = observe(ctx, watch, node)["watch"]
    before = len(deliveries(ctx))
    now = datetime.now(timezone.utc)
    view = _watch_changes(ctx.service, "user-a", now-timedelta(hours=1), now)
    item, = view["items"]
    assert item["watchId"] == watch["watch_id"] and "节点" not in str(item)
    assert not _watch_changes(ctx.service, "user-b", now-timedelta(hours=1), now)["items"]
    assert not _watch_changes(ctx.service, "user-a", now, now+timedelta(hours=1))["items"]
    assert not ctx.attempts and len(deliveries(ctx)) == before
    revoke_permission(ctx, "oa.workflow.watch")
    assert not _watch_changes(ctx.service, "user-a", now-timedelta(hours=1), now)["available"]


def test_today_refresh_only_accepts_current_host_and_serializes_reads(workspace):
    service, account, _, calls = workspace
    app = WorkspaceApplication(service=service)
    choices = app.hosts.choices(account["account_id"])
    body = {"instanceId": choices["default_instance_id"], "expectedRevision": choices["revision"], "date": DAY}
    with pytest.raises(ValueError):
        app.daily_comparison(account, DAY, refresh={**body, "capability": "forbidden"})
    with pytest.raises(HostInstanceConflict):
        app.daily_comparison(account, DAY, refresh={**body, "expectedRevision": choices["revision"]+1})
    assert not calls
    app._comparing.add(account["user_subject"])
    with pytest.raises(WorkspaceConflictError):
        app.daily_comparison(account, DAY, refresh=body)
    app._comparing.clear()
    assert app.daily_comparison(account, DAY, refresh=body)["status"] == "complete"
    assert app.daily_comparison(account, DAY)["status"] == "complete"
    assert len(calls) == 3 and not app._comparing
