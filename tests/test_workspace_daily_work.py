"""Exercise the Workspace day-selection contract against central stores and simulated source transports."""
from datetime import datetime
from threading import Thread
from unittest.mock import patch

import pytest

from agentbridge.workspace.application import WorkspaceApplication
from agentbridge.workspace.daily_work import workspace_daily_work
from agentbridge.workspace.host_instances import HostInstanceConflict
from agentbridge.workspace.server import create_workspace_http_server, validate_workspace_server_config
from agentbridge.workspace.stores import WorkspaceConflictError
from tests.authorization_fixtures import grant_permissions
from tests.test_workspace import PASSWORD, _cookies, _create_account, _free_port, _request
from tests.test_workspace_daily_comparison import DAY, _entry, workspace


def _query(app, account):
    hosts = app.hosts.choices(account["account_id"])
    return {"date": DAY, "expectedRevision": hosts["revision"], "instanceId": hosts["default_instance_id"]}


@pytest.fixture
def day(workspace):
    service, account, data, calls = workspace
    data["done"].append(_entry("done", "2468", "合成项目验收"))
    data["sent"].append(dict(_entry("sent", "1357", "自动公告"), category="系统通知", is_automatic=True))
    app = WorkspaceApplication(service=service)
    try:
        yield app, account, _query(app, account), data, calls
        # Even denied or malformed requests must not start a durable plan or create a form.
        with service.tasks._connect() as db:
            for table in ("agent_tasks", "task_plans", "field_submissions", "business_drafts",
                          "write_authorizations", "interactions"):
                assert db.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0] == 0
            assert {row[0] for row in db.execute("SELECT capability_name FROM operations")} <= {
                "oa.workflow.done.list", "oa.workflow.sent.list", "taihua.work_log.my.list"}
    finally:
        app.close()


def _item(report, key):
    section = next(section for section in report["sections"] if section["key"] == key)
    return section["items"][0]


def _selection(body, report, *groups):
    return {**body, "snapshot": report["snapshot"], "refs": [_item(report, group)["ref"] for group in groups]}


def test_nonempty_summary_previews_only_explicitly_confirmed_refs_and_never_requeries(day):
    app, account, body, _, calls = day
    report = workspace_daily_work(app, account, body)
    assert report["status"] == "complete" and report["date"] == DAY and report["readOnly"] is True
    assert report["counts"] == {"recorded": 2, "linked": 1, "candidate": 1, "suggested": 1, "excluded": 1}
    assert calls == [(key, DAY, DAY) for key in ("done", "sent", "logs")]
    assert "Alice" not in str(report) and "user-a" not in str(report)
    for key in ("recorded", "linked", "excluded"):
        assert not _item(report, key)["selectable"]
        with pytest.raises(ValueError):
            workspace_daily_work(app, account, _selection(body, report, "suggested", key))

    chosen = _selection(body, report, "suggested")
    with patch.object(app.service, "invoke", side_effect=AssertionError("preview must reuse the original receipts")):
        result = workspace_daily_work(app, account, chosen)
        assert result["readOnly"] is True and result["date"] == DAY
        assert result["canPrepare"] is False and result["prepareHint"]
        with pytest.raises(PermissionError):
            workspace_daily_work(app, account, chosen, prepare=True)
        assert result["snapshot"] == report["snapshot"] and result["expiresAt"] == report["expiresAt"]
        assert "合成项目验收" in result["draft"] and "2468" in result["draft"]
        assert all(omitted not in result["draft"] for omitted in ("合成采购申请", "合成月度研发报告", "自动公告"))
        multiple = workspace_daily_work(app, account, _selection(body, report, "suggested", "candidate"))
        assert len(multiple["draft"].splitlines()) == 2
        assert "合成月度研发报告" in multiple["draft"] and "67890" in multiple["draft"]
        with pytest.raises(WorkspaceConflictError):
            workspace_daily_work(app, account, chosen, prepare=True)


def test_selection_is_bound_to_original_receipts_not_a_newer_same_day_query(day):
    app, account, body, data, calls = day
    first = workspace_daily_work(app, account, body)
    selected = _selection(body, first, "suggested")
    data["done"][-1]["title"] = "后来的事项"
    latest = workspace_daily_work(app, account, body)
    assert first["snapshot"] != latest["snapshot"]
    assert "后来的事项" in workspace_daily_work(app, account, _selection(body, latest, "suggested"))["draft"]
    assert "合成项目验收" in workspace_daily_work(app, account, selected)["draft"]
    with app.service.tasks._connect() as db:
        db.execute("""UPDATE operations SET result_json=json_set(result_json,'$.items[1].title','未核实标题')
                      WHERE capability_name='oa.workflow.done.list'""")
    with pytest.raises(WorkspaceConflictError):
        workspace_daily_work(app, account, selected)
    assert len(calls) == 6


def test_strict_workspace_request_shape_rejects_filters_forged_drafts_and_stale_hosts(day):
    app, account, body, _, calls = day
    for extra in ({"keyword": "验收"}, {"draft": "绕过选择"}, {"refs": ["A1"]}, {"snapshot": "123"},
                  {"expectedRevision": True}, {"date": "2099-03-13"}):
        with pytest.raises(ValueError):
            workspace_daily_work(app, account, {**body, **extra})
    with pytest.raises(ValueError):
        workspace_daily_work(app, account, body, prepare=True)
    for changed in ({"instanceId": "other"}, {"expectedRevision": body["expectedRevision"] + 1}):
        with pytest.raises(HostInstanceConflict):
            workspace_daily_work(app, account, {**body, **changed})
    assert not calls


def test_snapshot_rejects_tampering_wrong_day_other_account_and_expiry(day):
    app, account, body, _, calls = day
    report = workspace_daily_work(app, account, body)
    chosen = _selection(body, report, "suggested")
    with pytest.raises(WorkspaceConflictError):
        workspace_daily_work(app, account, chosen, prepare=True)
    for change in ({"snapshot": report["snapshot"] + "f"}, {"date": "2026-08-29"}):
        with pytest.raises(WorkspaceConflictError):
            workspace_daily_work(app, account, {**chosen, **change})
    foreign = _create_account(app.service, user_subject="user-b", username="bob", endpoint_key="telegram:*:bob")
    with pytest.raises(WorkspaceConflictError):
        workspace_daily_work(app, foreign, {**chosen, **_query(app, foreign)})
    with patch("agentbridge.core.actionable_results._now", return_value=datetime.fromisoformat(report["expiresAt"])):
        with pytest.raises(WorkspaceConflictError):
            workspace_daily_work(app, account, chosen)
    assert len(calls) == 3


def test_grant_change_invalidates_selection_and_incomplete_sources_stay_read_only(day):
    app, account, body, _, calls = day
    report = workspace_daily_work(app, account, body)
    grant_permissions(app.service.user_grants, account["user_subject"], ["oa.workflow.read"])
    with pytest.raises(WorkspaceConflictError):
        workspace_daily_work(app, account, _selection(body, report, "suggested"))
    partial = workspace_daily_work(app, account, body)
    assert partial["status"] == "partial" and partial["counts"]["suggested"] == 0
    assert partial["sources"][-1]["status"] == "unavailable" and partial["sources"][-1]["count"] is None
    assert all(not row["selectable"] for s in partial["sections"] for row in s["items"])
    with pytest.raises(ValueError):
        workspace_daily_work(app, account, _selection(body, partial, "candidate"))
    assert [source for source, _, _ in calls] == ["done", "sent", "logs", "done", "sent"]


def test_rebinding_after_an_initial_read_invalidates_both_the_active_and_previous_reports(day):
    app, account, body, _, calls = day
    first = workspace_daily_work(app, account, body)
    session = app.service.sessions.find(user_subject=account["user_subject"], system_id="oa")
    invoke = app.service.invoke
    calls.clear()

    def rebind_during_read(**arguments):
        result = invoke(**arguments)
        if arguments["capability_name"] == "oa.workflow.done.list":
            with pytest.raises(WorkspaceConflictError):
                workspace_daily_work(app, account, body)
            app.service.sessions.rebind_expected_principal(session["session_id"], expected_principal_ref="Other",
                                                          reason="test")
        return result

    with patch.object(app.service, "invoke", side_effect=rebind_during_read), pytest.raises(PermissionError):
        workspace_daily_work(app, account, body)
    with pytest.raises(WorkspaceConflictError):
        workspace_daily_work(app, account, _selection(body, first, "suggested"))
    assert calls == [("done", DAY, DAY)]
    assert workspace_daily_work(app, account, body)["status"] == "partial"


def test_workspace_post_requires_csrf_and_authenticated_session_and_rejects_unpreviewed_prepare(day):
    app, account, body, _, calls = day
    port = _free_port()
    origin = f"http://127.0.0.1:{port}"
    config = validate_workspace_server_config(host="127.0.0.1", port=port, public_base_url=origin,
                                              tls_cert=None, tls_key=None)
    server = create_workspace_http_server(config=config, application=app)
    thread = Thread(target=server.serve_forever, kwargs={"poll_interval": .01}, daemon=True)
    thread.start()
    try:
        path = "/api/daily-work"
        status, headers, _ = _request(port, "POST", "/api/login", origin=origin,
                                      body={"username": account["username"], "password": PASSWORD})
        assert status == 200
        cookies = _cookies(headers)
        assert _request(port, "POST", path, origin=origin, body=body)[0] == 401
        assert _request(port, "POST", path, origin=origin, body=body, cookies=cookies)[0] == 401
        assert _request(port, "POST", path, origin="https://other.example.test", body=body, cookies=cookies)[0] == 403
        assert not calls
        auth = {"origin": origin, "cookies": cookies, "csrf": cookies["agentbridge_workspace_csrf"]}
        status, _, report = _request(port, "POST", path, body=body, **auth)
        assert status == 200 and report["status"] == "complete"
        selected = _selection(body, report, "suggested")
        assert _request(port, "POST", path + "/prepare", body=selected, **auth)[0] == 409
        status, _, preview = _request(port, "POST", path, body=selected, **auth)
        assert status == 200 and "合成项目验收" in preview["draft"]
        assert len(calls) == 3
    finally:
        server.shutdown()
        thread.join(timeout=3)
        server.server_close()


def test_current_pending_separate_from_completed_sources(workspace, monkeypatch):
    from agentbridge.workspace.daily_work import _current_pending
    from agentbridge.workspace.daily_comparison import _binding
    service, account, _, _ = workspace
    origin = _binding(service, account, True)
    pending = [_entry("pending", "8585", "合成待办事项")]
    monkeypatch.setattr(service.adapter, "_fetch_workflow_collection",
                        lambda worker, collection, **kwargs: {"total": 1, "page": 1, "items": pending})
    summary = _current_pending(service, origin)
    assert "待办 1 条" in summary and "合成待办事项" in summary
    monkeypatch.setattr(service.adapter, "_fetch_workflow_collection",
                        lambda worker, collection, **kwargs: {"total": 5, "page": 1, "items": pending})
    assert "未核实" in _current_pending(service, origin)
