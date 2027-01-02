"""Selected previews reach a source-bound, unsubmitted card only on explicit confirmation."""
import json
from types import SimpleNamespace

import pytest

from agentbridge.core.mcp_identities import McpIdentityTokenStore
from agentbridge.workspace.daily_work import workspace_daily_work
from agentbridge.workspace.stores import WorkspaceConflictError
from tests.test_workspace_daily_comparison import workspace, DAY, _log, _entry  # noqa: F401
from tests.test_workspace_query_projection import register


def _ready(workspace):
    service, account, data, calls = workspace
    tokens = McpIdentityTokenStore(service.db_path)
    identity = tokens.issue(user_subject="user-a", expected_principal_ref="Alice")
    service.set_task_plan_authority_resolver(lambda token, scopes: tokens.resolve_client(token, required_scopes=scopes))
    register(service, "user-a", "openclaw", "openclaw-gateway", identity["token_id"])
    app = SimpleNamespace(service=service, store=service.workspace, hosts=service.workspace.hosts)
    c = app.hosts.choices(account["account_id"])
    body = {"date": DAY, "instanceId": c["default_instance_id"], "expectedRevision": c["revision"]}
    data["done"].append(_entry("done", "30303", "合成未关联事项"))
    summary = workspace_daily_work(app, account, body)
    assert summary["status"] == "complete"
    ref, = [i["ref"] for s in summary["sections"] if s["key"] == "suggested" for i in s["items"]]
    selected = dict(body, snapshot=summary["snapshot"], refs=[ref])
    return app, selected


def test_user_confirmed_daily_plan_binds_one_card_and_does_not_commit(workspace):
    service, account, data, calls = workspace
    app, selected = _ready(workspace)
    with pytest.raises(WorkspaceConflictError):
        workspace_daily_work(app, account, selected, prepare=True)
    preview = workspace_daily_work(app, account, selected)
    assert preview["canPrepare"], preview["prepareHint"]
    assert "30303" in preview["draft"] and "12345" not in preview["draft"]
    result = workspace_daily_work(app, account, selected, prepare=True)
    task = service.tasks.get_task(result["taskId"], user_subject="user-a")
    plan = service.task_plans.get_for_task(parent_task_id=task["task_id"], user_subject="user-a")
    assert task["status"] == plan["state"] == "waiting_user", [(v["step_key"], v["state"],v.get("error_code")) for v in plan["steps"]]
    with service.tasks._connect() as db:
        schema = json.loads(db.execute("SELECT schema_json FROM field_submissions").fetchone()[0])
        values = {f["name"]: f.get("value", f.get("default")) for f in schema["fields"]}
        assert values["content"] == preview["draft"]
        assert values["log_date"] == DAY and not values.get("hours")
    assert workspace_daily_work(app, account, selected, prepare=True) == result
    with service.tasks._connect() as db:
        for table in ["agent_tasks", "task_plans", "field_submissions", "task_interactions"]:
            assert db.execute("SELECT count(*) FROM " + table).fetchone()[0] == 1
        assert not db.execute("SELECT 1 FROM write_authorizations").fetchone()


def test_new_matching_log_before_card_stops_plan(workspace):
    service, account, data, calls = workspace
    app, selected = _ready(workspace)
    assert workspace_daily_work(app, account, selected)["canPrepare"]
    data["logs"].append(_log("new", "已核对 OA 事项编号：30303"))
    with pytest.raises(WorkspaceConflictError):
        workspace_daily_work(app, account, selected, prepare=True)
    with service.tasks._connect() as db:
        assert not db.execute("SELECT 1 FROM agent_tasks").fetchone()


def test_confirmed_selection_cannot_be_forged_by_an_agent_host(workspace):
    from agentbridge.workspace.daily_prepare import _proposal
    from agentbridge.core.task_plan_validation import PlanValidationError
    from agentbridge.workspace.daily_comparison import _binding
    service, account, _, _ = workspace
    app, selected = _ready(workspace)
    host = _binding(service, account, True)
    task, _ = service.tasks.ensure_task(user_subject="user-a", agent_host="openclaw", host_task_key="test:forged",
        origin_endpoint_id=host["endpoint_id"], active_conversation_ref=host["session_key"], title="synthetic draft")
    with pytest.raises(PlanValidationError, match="本人在工作汇总中确认"):
        service.prepare_task_plan(user_subject="user-a", task_id=task["task_id"],
            proposal=_proposal(DAY, [{"collection":"done","id":"30303"}], "tampered"),
            granted_scopes=service.user_grants.effective_scopes("user-a"))


def test_source_changed_inside_plan_does_not_prepare_a_card(workspace, monkeypatch):
    service, account, data, calls = workspace
    app, selected = _ready(workspace)
    assert workspace_daily_work(app, account, selected)["canPrepare"]
    start = service.prepare_task_plan

    def change(**kwargs):
        data["done"][-1]["title"] = "合成事项已变化"
        return start(**kwargs)

    monkeypatch.setattr(service, "prepare_task_plan", change)
    result = workspace_daily_work(app, account, selected, prepare=True)
    plan = service.task_plans.get_for_task(parent_task_id=result["taskId"], user_subject="user-a")
    assert plan["state"] == "failed"
    with service.tasks._connect() as db:
        assert not db.execute("SELECT 1 FROM field_submissions").fetchone()
        assert not db.execute("SELECT 1 FROM write_authorizations").fetchone()


@pytest.mark.parametrize("planned", [True, False])
def test_prepare_interruption_only_releases_unplanned_task(workspace, monkeypatch, planned):
    svc, account, *_ = workspace
    app, selected = _ready(workspace)
    assert workspace_daily_work(app, account, selected)["canPrepare"]
    prepare = svc.prepare_task_plan

    def interrupt(**kwargs):
        if planned:
            prepare(**kwargs)
        raise TimeoutError

    with monkeypatch.context() as m:
        m.setattr(svc, "prepare_task_plan", interrupt)
        with pytest.raises(TimeoutError):
            workspace_daily_work(app, account, selected, prepare=True)
    assert workspace_daily_work(app, account, selected)["canPrepare"] is not planned
    receipt = workspace_daily_work(app, account, selected, prepare=True)
    assert workspace_daily_work(app, account, selected, prepare=True) == receipt
    with svc.tasks._connect() as db:
        assert db.execute("SELECT count(*) FROM task_plans").fetchone()[0] == 1
        assert db.execute("SELECT parent_task_id FROM task_plans").fetchone()[0] == receipt["taskId"]
        assert db.execute("SELECT count(*) FROM field_submissions").fetchone()[0] == 1
        assert not db.execute("SELECT 1 FROM write_authorizations").fetchone()
