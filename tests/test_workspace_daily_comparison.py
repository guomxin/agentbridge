"""Workspace comparison uses the real central authority, stores and read adapters with simulated transports."""

from datetime import datetime, timedelta
import os
from unittest.mock import patch

import pytest

from agentbridge.workspace import daily_comparison
from agentbridge.workspace.daily_comparison import compare_day

from tests.authorization_fixtures import authorized_service, grant_permissions
from tests.test_central_service import FakeWorker, BASE_URL
from tests.test_workspace import _create_account


DAY = "2026-08-30"


def _entry(collection, affair, title):
    return {"affair_id": affair, "title": title, "date": DAY + " 13:33",
            "date_basis": "processed_at" if collection == "done" else "initiated_at"}


def _log(key, content):
    return {"id": key, "logDate": DAY, "content": content, "hours": 1, "fullname": "Alice",
            "createdAt": DAY + "T13:35:00+08:00"}


@pytest.fixture
def workspace(tmp_path, monkeypatch):
    key = tmp_path / "test-session-key"
    key.write_bytes(os.urandom(32))
    key.chmod(0o600)
    monkeypatch.setenv("AGENTBRIDGE_SESSION_KEY_FILE", str(key))
    service = authorized_service(home=tmp_path / "home", base_url=BASE_URL,
                                 taihua_base_url="http://taihua.example.test", worker_factory=lambda *_: FakeWorker())
    service._worker_factories_by_system["taihua"] = lambda *_: FakeWorker()
    for system in ("oa", "taihua"):
        session = service.sessions.get_or_create(user_subject="user-a", system_id=system, expected_principal_ref="Alice")
        service.sessions.activate(session["session_id"], observed_principal_ref="Alice")
        service.session_states.save(session["session_id"], {"cookies": []})
    account = _create_account(service, user_subject="user-a", username="alice", endpoint_key="telegram:*:alice")
    data = {"done": [_entry("done", "12345", "合成采购申请")],
            "sent": [_entry("sent", "67890", "合成月度研发报告")],
            "logs": [_log("log-1", "核对 OA 事项编号：12345"), _log("log-2", "整理合成月度研发报告")]}
    calls = []

    def oa(worker, collection, *, start_date, end_date):
        calls.append((collection, start_date.isoformat(), end_date.isoformat()))
        return {"total": len(data[collection]), "page": 1, "items": data[collection]}

    def taihua(worker, method, url):
        assert (method, url) == ("GET", f"/api/work-logs/range?startDate={DAY}&endDate={DAY}")
        calls.append(("logs", DAY, DAY))
        return data["logs"]

    monkeypatch.setattr(service.adapter, "_fetch_workflow_collection", oa)
    monkeypatch.setattr(service._adapters_by_system["taihua"], "_authorized_json", taihua)
    return service, account, data, calls


def test_explicit_refresh_reads_three_authorized_sources_once_and_never_writes(workspace):
    service, account, data, calls = workspace
    data["done"].append(dict(data["done"][0]))
    data["logs"].append(dict(data["logs"][0]))
    assert compare_day(service, account, DAY)["status"] == "unavailable"
    assert not calls
    report = compare_day(service, account, DAY, refresh=True)
    assert report["status"] == "complete"
    assert report["timeZone"] == "Asia/Shanghai"
    assert report["date"] == DAY and report["readOnly"] is True
    assert report["counts"] == {"linked": 1, "candidate": 1, "unmatched": 0}
    assert [s["count"] for s in report["sources"]] == [1, 1, 2]
    linked, candidate = report["items"]
    assert linked["oa"][0]["collection"] == "done" and linked["oa"][0]["id"] == "12345"
    assert linked["logs"][0]["id"] == "log-1"
    assert candidate["oa"][0]["title"] == data["sent"][0]["title"]
    assert candidate["oa"][0]["time"] == data["sent"][0]["date"]
    assert candidate["logs"][0]["content"] == data["logs"][1]["content"]
    assert candidate["logs"][0]["time"] == data["logs"][1]["createdAt"]
    assert "Alice" not in str(report) and "userId" not in str(report)
    assert compare_day(service, account, DAY) == report
    assert compare_day(service, account, "2026-08-29")["status"] == "unavailable"
    assert calls == [(key, DAY, DAY) for key in ("done", "sent", "logs")]
    with service.tasks._connect() as db:
        for table in ("agent_tasks", "field_submissions", "business_drafts", "write_authorizations", "interactions"):
            assert db.execute(f"SELECT count(*) FROM {table}").fetchone()[0] == 0
        assert {row[0] for row in db.execute("SELECT capability_name FROM operations")} == {
            "oa.workflow.done.list", "oa.workflow.sent.list", "taihua.work_log.my.list"}


def test_ids_are_scoped_and_titles_are_never_proof(workspace):
    service, account, data, _ = workspace
    data["sent"] = [_entry("sent", "12345", "合成采购申请"), _entry("sent", "98765", "不同申请")]
    data["logs"].extend([_log("log-3", "合成采购申请"), _log("log-4", "核对 98765 和 OA 事项编号 987650")])
    report = compare_day(service, account, DAY, refresh=True)
    assert report["counts"] == {"linked": 0, "candidate": 1, "unmatched": 4}
    assert len(report["items"][0]["oa"]) == 2
    assert sum(len(g["logs"]) for g in report["items"]) == 4


def test_invalid_rows_conflicts_outside_day_and_incomplete_sources_are_not_complete(workspace):
    service, account, data, _ = workspace
    data["done"].append(_entry("done", "12345", "冲突标题"))
    data["sent"][0]["date_basis"] = "processed_at"
    data["logs"].extend([dict(_log("log-3", "另一天"), logDate="2026-08-29"),
                         dict(_log("log-4", "其他用户"), fullname="Other"),
                         _log("log-5", "https://example.test/input/synthetic")])
    report = compare_day(service, account, DAY, refresh=True)
    assert report["status"] == "partial"
    assert [s["status"] for s in report["sources"]] == ["partial"] * 3
    # A processing date on the sent side cannot establish a same-day initiation.
    assert [s["count"] for s in report["sources"]] == [0, 0, 2]
    assert not any(text in str(report) for text in ("冲突标题", "另一天", "其他用户", "example.test", "67890"))
    assert not report["counts"]["linked"]


def test_partial_date_evidence_preserves_only_proven_rows(workspace):
    service, account, data, _ = workspace
    data["sent"].extend([
        dict(_entry("sent", "30111", "处理日并非发起日"), date_basis="processed_at"),
        dict(_entry("sent", "30112", "发起日未知"), date="今天 08:30"),
    ])
    report = compare_day(service, account, DAY, refresh=True)
    assert report["status"] == "partial"
    assert [(s["status"], s["count"]) for s in report["sources"]] == [
        ("complete", 1), ("partial", 1), ("complete", 2)]
    assert {(item["collection"], item["id"]) for group in report["items"] for item in group["oa"]} == {
        ("sent", "67890"), ("done", "12345")}


def test_real_adapter_limits_leave_partial_not_an_empty_day(workspace):
    service, account, data, _ = workspace
    data["done"] = [_entry("done", str(i), "待核验申请") for i in range(1001)]
    data["logs"] = [_log(str(i), "处理团队事务") for i in range(501)]
    data["sent"] = []
    report = compare_day(service, account, DAY, refresh=True)
    assert [s["status"] for s in report["sources"]] == ["partial", "complete", "partial"]
    assert [s["count"] for s in report["sources"]] == [1000, 0, 500]
    assert report["status"] == "partial" and report["counts"]["unmatched"] == 1500


def test_current_grants_session_and_binding_are_mandatory(workspace):
    service, account, _, calls = workspace
    compare_day(service, account, DAY, refresh=True)
    foreign = _create_account(service, user_subject="user-b", username="bob", endpoint_key="telegram:*:bob")
    assert not compare_day(service, foreign, DAY)["items"]
    for forged in (dict(account, user_subject="user-b"), dict(account, endpoint_id=foreign["endpoint_id"]),
                   dict(account, _workspace_view_instance="other")):
        with pytest.raises(PermissionError):
            compare_day(service, forged, DAY, refresh=True)
    calls.clear()
    grant_permissions(service.user_grants, "user-a", ["oa.workflow.read"])
    assert not compare_day(service, account, DAY)["items"]
    report = compare_day(service, account, DAY, refresh=True)
    assert [s["status"] for s in report["sources"]] == ["complete", "complete", "unavailable"]
    assert calls == [(key, DAY, DAY) for key in ("done", "sent")]
    assert all(not item["logs"] for item in report["items"])
    session = service.sessions.find(user_subject="user-a", system_id="oa")
    service.sessions.rebind_expected_principal(session["session_id"], expected_principal_ref="Other", reason="test")
    with patch.object(service, "invoke", side_effect=AssertionError("do not trigger login")):
        assert compare_day(service, account, DAY, refresh=True)["status"] == "unavailable"
    service.sessions.activate(session["session_id"], observed_principal_ref="Other")
    assert not compare_day(service, account, DAY)["items"]


def test_authority_change_during_read_discards_otherwise_successful_data(workspace):
    service, account, _, _ = workspace
    original = service.invoke

    def revoke(**args):
        reply = original(**args)
        if args["capability_name"] == "taihua.work_log.my.list":
            grant_permissions(service.user_grants, "user-a", [])
        return reply

    with patch.object(service, "invoke", side_effect=revoke), pytest.raises(PermissionError):
        compare_day(service, account, DAY, refresh=True)
    assert not compare_day(service, account, DAY)["items"]


def test_invalid_and_future_dates_are_rejected_using_beijing_calendar(workspace):
    service, account, _, calls = workspace
    for value in ("", "today", "20261210", "2026-8-30", "2026-02-30", None, {"date": DAY}):
        with pytest.raises(ValueError):
            compare_day(service, account, value, refresh=True)
    with patch.object(daily_comparison.actions, "_now", return_value=datetime.fromisoformat("2026-08-29T16:00:00Z")):
        assert compare_day(service, account, DAY)["date"] == DAY
        with pytest.raises(ValueError):
            compare_day(service, account, "2026-08-31", refresh=True)
    assert not calls


def test_original_card_is_a_task_id_only_and_requires_one_live_form(workspace):
    from tests.test_plan_write_boundaries import PlanWriteBoundaryTests
    case = PlanWriteBoundaryTests()
    case.setUp()
    try:
        account, _, _, prepare = case.workspace_log()
        report = compare_day(case.service, account, DAY)
        assert report["originalTaskId"] == case.task_id
        assert "url" not in str(report)
        assert "originalTaskId" not in compare_day(case.service, account, "2026-08-29")
        prepare("second")
        assert "originalTaskId" not in compare_day(case.service, account, DAY)
        assert case.write.created_payload is None
    finally:
        case.doCleanups()


def test_failure_cannot_resurrect_previous_complete_read(workspace):
    service, account, data, _ = workspace
    assert compare_day(service, account, DAY, refresh=True)["status"] == "complete"
    data["logs"] = "malformed response"
    assert compare_day(service, account, DAY, refresh=True)["status"] == "partial"
    report = compare_day(service, account, DAY)
    assert report["sources"][-1]["status"] == "unavailable"
    assert all(not item["logs"] for item in report["items"])


def test_reuse_of_original_task_read_requires_current_task_access_and_evidence(workspace):
    service, account, _, calls = workspace
    task, _ = service.tasks.ensure_task(user_subject="user-a", agent_host="openclaw",
        origin_endpoint_id=account["endpoint_id"], host_task_key="day-query",
        active_conversation_ref=account["openclaw_session_key"], title="合成日报")
    result = service.invoke(user_subject="user-a", task_id=task["task_id"], host_type="openclaw",
                            capability_name="oa.workflow.done.list", origin_endpoint_id=account["endpoint_id"],
                            arguments={"start_date": DAY, "end_date": DAY})
    assert result["status"] == "succeeded"
    assert compare_day(service, account, DAY)["sources"][0]["count"] == 1
    with patch.object(service, "require_task_result_access", side_effect=PermissionError()):
        assert not compare_day(service, account, DAY)["items"]
    with service.tasks._connect() as db:
        db.execute("""UPDATE operations SET result_json=json_set(result_json,'$.coverage.queryHash','invalid')
                      WHERE operation_id=?""", (result["operationId"],))
    assert not compare_day(service, account, DAY)["items"]
    assert calls == [("done", DAY, DAY)]


def test_cache_bound_to_one_instance_and_expires_within_a_day(workspace):
    service, account, _, _ = workspace
    host = service.workspace.hosts
    compare_day(service, account, DAY, refresh=True)
    host.save_instance("office", host_type="nanobot", display_name="合成实例", route_ref="office-route",
                       adapter_version="0.4.2", state="enabled", subjects=["user-a"],
                       expected_revision=0, actor="test", reason="test")
    endpoint, _ = service.tasks.ensure_endpoint(user_subject="user-a", agent_host="nanobot",
        account_id=account["account_id"], token_id="test-only", client_type="web",
        external_subject=account["account_id"], endpoint_key="office-web", conversation_ref="office-chat")
    host.bind(account["account_id"], "office", endpoint_id=endpoint["endpoint_id"], credential_ref="office-user")
    office = dict(account, _workspace_view_instance="office")
    assert compare_day(service, office, DAY)["status"] == "unavailable"
    assert compare_day(service, office, DAY, refresh=True)["status"] == "complete"
    now = daily_comparison.actions._now()
    with patch.object(daily_comparison.actions, "_now", return_value=now+timedelta(hours=25)):
        assert compare_day(service, office, DAY)["status"] == "unavailable"


def test_rebinding_while_another_source_is_loading_removes_earlier_records(workspace):
    service, account, _, _ = workspace
    original = service.invoke
    session = service.sessions.find(user_subject="user-a", system_id="oa")

    def rebind(**kwargs):
        if kwargs["capability_name"] == "taihua.work_log.my.list":
            service.sessions.rebind_expected_principal(session["session_id"], expected_principal_ref="Bob", reason="test")
        return original(**kwargs)

    with patch.object(service, "invoke", side_effect=rebind):
        report = compare_day(service, account, DAY, refresh=True)
    assert [source["status"] for source in report["sources"]] == ["unavailable", "unavailable", "complete"]
    assert not any(row["oa"] for row in report["items"])


def test_empty_sources_are_complete_and_distinct_from_unavailable(workspace):
    service, account, data, calls = workspace
    for rows in data.values():
        rows.clear()
    report = compare_day(service, account, DAY, refresh=True)
    assert report["status"] == "complete"
    assert report["items"] == [] and len(calls) == 3
    assert all(s["count"] == 0 and s["status"] == "complete" for s in report["sources"])


def test_plan_authority_revocation_hides_original_card_without_presenting_it(workspace):
    from tests.test_plan_write_boundaries import PlanWriteBoundaryTests
    case = PlanWriteBoundaryTests()
    case.setUp()
    try:
        account, _, _, _ = case.workspace_log()
        case.tokens.revoke(case.origin["token_id"])
        with patch.object(case.service, "present_interaction", side_effect=AssertionError("no card minting")):
            assert "originalTaskId" not in compare_day(case.service, account, DAY)
    finally:
        case.doCleanups()
