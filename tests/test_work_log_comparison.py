"""A private comparison reads one original day. It cannot become write authority."""
from threading import Thread
from unittest.mock import patch

import pytest

from agentbridge.core.store_transactions import store_transaction
from agentbridge.core.tasks import TaskNotFound
from agentbridge.workspace.application import WorkspaceApplication
from agentbridge.workspace.daily_work import workspace_daily_work
from agentbridge.workspace.stores import WorkspaceConflictError
from tests import test_conversation_tasks as chat, test_conversation_lifecycle as life, test_daily_prepare as daily
from tests.authorization_fixtures import grant_permissions
from tests.support.work_log_comparison import PREVIEW, install_reads, server
from tests.test_workspace import FakeGateway, PASSWORD, _cookies, _request
from tests.test_workspace_daily_comparison import DAY, _log

case, shared, workspace = chat.case, chat.shared, daily.workspace
OWNER = chat.OWNER


@pytest.fixture
def original(shared):
    shared.preview = shared.ask(PREVIEW)["task"]["taskId"]
    shared.fill = shared.ask(chat.FILL)["task"]["taskId"]
    install_reads(shared)
    shared.app = WorkspaceApplication(service=shared.service, gateway=FakeGateway())
    try:
        yield shared
    finally:
        shared.app.close()


def choice(f, tid):
    return f.app.task_detail(f.account, tid)["workLogComparison"]


def compare(f, tid, selected, valid=lambda: True):
    return f.app.compare_work_log(f.account, tid, {"revision": selected["revision"]}, session_valid=valid)


def ledger(f):
    with f.service.tasks._connect() as db:
        return {table: [tuple(row) for row in db.execute("SELECT * FROM " + table)] for table in (
            "agent_tasks", "task_plans", "task_plan_steps", "task_operations", "task_interactions", "interactions",
            "field_submissions", "business_drafts", "write_authorizations", "business_draft_decisions",
            "conversation_resumptions", "conversation_turns", "user_timeline")}


@pytest.mark.parametrize("profile", ["preview", "fill", "expired"])
def test_explicit_day_comparison_is_private_and_does_not_touch_original(original, profile):
    f = original
    tid = f.preview if profile == "preview" else f.fill
    if profile == "expired":
        life.expire(f.service, tid)
    entry = choice(f, tid)
    assert entry["status"] == "unchecked" and entry["date"] == DAY and entry["readOnly"]
    assert entry["expired"] == (profile == "expired")
    assert not f.log_calls and "content" not in entry
    before = ledger(f)
    result = compare(f, tid, entry)
    assert result["status"] == "similar" and result["date"] == DAY and result["readOnly"]
    assert result["count"] == 2 and result["checkedAt"] and "离线事项" in result["original"]["content"]
    similar, other = result["items"]
    assert similar["similar"] and "正文不同" in similar["differences"] and not other["similar"]
    assert ("工时不同" in similar["differences"]) == (profile != "preview")
    assert not any(key in str(result) for key in ("userId", "Alice", "operationId", "taskId", "token", "username"))
    assert len(f.log_calls) == 1 and f.read_calls == 4 and not f.write.created_payload
    assert before == ledger(f)
    assert "合成库存盘点" not in str(f.view())
    assert choice(f, tid)["status"] == "unchecked" and len(f.log_calls) == 1


def test_scope_and_permissions_are_not_derived_from_caller_or_previous_read(original):
    f = original
    entry = choice(f, f.preview)
    for args in ({"date": "2026-08-29"}, {"user_subject": "other"}, {"limit": 1}, {"prepare": True}):
        with pytest.raises(ValueError):
            f.app.compare_work_log(f.account, f.preview, dict(args, revision=entry["revision"]), session_valid=lambda: True)
    with pytest.raises(TaskNotFound):
        f.app.compare_work_log(dict(f.account, user_subject="user-b"), f.preview, {}, session_valid=lambda: True)
    assert compare(f, f.fill, entry)["status"] == "forbidden"
    assert compare(f, f.preview, entry, valid=lambda: False)["status"] == "forbidden"
    with f.app._comparison_slot(OWNER), pytest.raises(WorkspaceConflictError):
        compare(f, f.preview, entry)
    assert not f.log_calls
    assert compare(f, f.preview, entry)["status"] == "similar"
    f.logs = []
    result = compare(f, f.preview, entry)
    assert result["status"] == "empty" and result["items"] == [] and result["count"] == 0
    f.logs = [_log("new", "全新合同验收")]
    assert compare(f, f.preview, entry)["status"] == "other"
    assert len(f.log_calls) == 3


def test_incomplete_conflicting_foreign_or_wrong_day_records_never_prove_empty(original):
    f = original
    entry = choice(f, f.preview)
    f.logs = [dict(_log("a", "其他人"), fullname="Bob"), dict(_log("b", "无归属"), fullname=None),
              dict(_log("c", "其他日期"), logDate="2026-08-28"),
              _log("d", "同编号内容"), _log("d", "冲突内容"), _log("a", "编号归属冲突")]
    result = compare(f, f.preview, entry)
    assert result["status"] == "partial" and result["checkedAt"] and not result["items"]
    f.logs = [_log(str(i), "离线事项") for i in range(501)]
    result = compare(f, f.preview, entry)
    assert result["status"] == "partial" and result["count"] == 500
    assert len(f.log_calls) == 2
    with patch.object(f.service, "invoke", side_effect=RuntimeError("合成故障")) as invoke:
        result = compare(f, f.preview, entry)
    assert invoke.call_count == 1 and not result["items"] and result["status"] == "unavailable"
    assert result["count"] is None and result["checkedAt"] is None


@pytest.mark.parametrize("when", ["before", "during"])
@pytest.mark.parametrize("failure", ["permission", "skill", "token", "principal", "host", "card"])
def test_lost_access_before_or_during_read_withholds_data(original, failure, when):
    f = original
    entry = choice(f, f.fill)

    def revoke():
        if failure == "permission":
            grants = f.service.user_grants
            grant_permissions(grants, OWNER, set(grants.get(OWNER)["permissions"]) - {"taihua.work_log.my.read"})
        elif failure == "token":
            f.tokens.revoke(f.origin["token_id"])
        elif failure == "principal":
            sessions = f.service.sessions
            session = sessions.find(user_subject=OWNER, system_id="taihua")["session_id"]
            sessions.rebind_expected_principal(session, expected_principal_ref="Other", reason="fixture")
            sessions.activate(session, observed_principal_ref="Other")
        elif failure == "card":
            life.expire(f.service, f.fill)
        else:
            with store_transaction(f.service.tasks) as db:
                if failure == "host":
                    db.execute("UPDATE workspace_host_instances SET state='disabled'")
                else:
                    db.execute("UPDATE skill_bindings SET revoked=1")

    invoke = f.service.invoke

    def intercepted(**kwargs):
        response = invoke(**kwargs)
        revoke()
        return response

    if when == "before":
        revoke()
    with patch.object(f.service, "invoke", side_effect=intercepted):
        result = compare(f, f.fill, entry)
    assert result["status"] == "forbidden" and not any(k in result for k in ("items", "original", "count"))
    assert len(f.log_calls) == int(when == "during")
    assert not f.write.created_payload
    if failure == "permission":
        assert choice(f, f.preview)["status"] == "forbidden"


def test_modified_private_projection_and_unknown_task_are_not_eligible(original):
    f = original
    entry = choice(f, f.preview)
    with store_transaction(f.service.tasks) as db:
        db.execute("""UPDATE task_plans SET result_projection_json=json_set(result_projection_json,'$.result.draft','外部正文')
                      WHERE parent_task_id=?""", (f.preview,))
        db.execute("UPDATE agent_tasks SET status='outcome_unknown' WHERE task_id=?", (f.fill,))
    assert compare(f, f.preview, entry)["status"] == "forbidden"
    assert choice(f, f.fill)["status"] == "forbidden"
    assert not f.log_calls


def test_daily_selection_card_uses_sealed_draft_and_verified_own_log(workspace):
    service, account, data, calls = workspace
    app, selected = daily._ready(workspace)
    preview = workspace_daily_work(app, account, selected)
    task_id = workspace_daily_work(app, account, selected, prepare=True)["taskId"]
    public = WorkspaceApplication(service=service, gateway=FakeGateway())
    try:
        data["logs"].append(_log("new", preview["draft"]))
        before = len(calls)
        entry = public.task_detail(account, task_id)["workLogComparison"]
        result = public.compare_work_log(account, task_id, {"revision": entry["revision"]}, session_valid=lambda: True)
        assert result["status"] == "similar" and result["items"][0]["sameText"]
        assert calls[before:] == [("logs", DAY, DAY)]
    finally:
        public.close()


def test_original_check_uses_sealed_target_date_without_changing_the_oa_window(workspace, monkeypatch):
    service, account, _, calls = workspace
    app, selected = daily._ready(workspace)
    target = "2026-08-31"
    selected["logDate"] = target
    current = service._adapters_by_system["taihua"]._authorized_json

    def logs(worker, method, url):
        if url == f"/api/work-logs/range?startDate={target}&endDate={target}":
            calls.append(("logs", target, target))
            return []
        return current(worker, method, url)

    monkeypatch.setattr(service._adapters_by_system["taihua"], "_authorized_json", logs)
    preview = workspace_daily_work(app, account, selected)
    assert preview["date"] == DAY and preview["logDate"] == target
    with pytest.raises(WorkspaceConflictError):
        workspace_daily_work(app, account, dict(selected, logDate=DAY), prepare=True)
    tid = workspace_daily_work(app, account, selected, prepare=True)["taskId"]
    public = WorkspaceApplication(service=service, gateway=FakeGateway())
    try:
        before = len(calls)
        entry = public.task_detail(account, tid)["workLogComparison"]
        assert entry["status"] == "unchecked" and entry["date"] == target
        result = public.compare_work_log(account, tid, {"revision": entry["revision"]}, session_valid=lambda: True)
        assert result["status"] == "empty" and result["original"]["content"] == preview["draft"]
        assert calls[before:] == [("logs", target, target)]
    finally:
        public.close()


def test_http_requires_session_csrf_and_binds_only_the_detail_revision(original):
    f = original
    with server(f.app) as (http, port, origin):
        Thread(target=http.serve_forever, daemon=True).start()
        try:
            status, headers, _ = _request(port, "POST", "/api/login", origin=origin,
                                          body={"username": "alice", "password": PASSWORD})
            assert status == 200
            cookies = _cookies(headers)
            task = "/api/tasks/" + f.preview
            status, _, detail = _request(port, "GET", task, cookies=cookies)
            assert status == 200
            body = {"revision": detail["workLogComparison"]["revision"]}
            path = task + "/work-log/compare"
            assert _request(port, "POST", path, origin=origin, body=body, cookies=cookies)[0] in (401, 403)
            assert not f.log_calls
            status, _, result = _request(port, "POST", path, origin=origin, body=body, cookies=cookies,
                                         csrf=cookies["agentbridge_workspace_csrf"])
            assert status == 200 and result["status"] == "similar" and len(f.log_calls) == 1
        finally:
            http.shutdown()


def test_previous_read_receipt_cannot_be_substituted_for_current_check(original):
    f = original
    entry = choice(f, f.preview)
    invoke = f.service.invoke
    reads = []

    def replay(**kwargs):
        if not reads:
            reads.append(invoke(**kwargs))
        return reads[0]

    with patch.object(f.service, "invoke", side_effect=replay):
        assert compare(f, f.preview, entry)["status"] == "similar"
        second = compare(f, f.preview, entry)
        assert second["status"] == "unavailable" and second["count"] is None and not second["items"]


def test_expired_form_is_not_restored_or_reused_after_an_explicit_replacement(original):
    f = original
    life.expire(f.service, f.fill)
    entry = choice(f, f.fill)
    assert entry["expired"]
    f.service._adapters_by_system["taihua"] = f.write
    restored = f.ask("恢复原任务")
    assert restored["task"]["status"] == "waiting_user"
    install_reads(f)
    assert compare(f, f.fill, entry)["status"] == "forbidden"
    assert not f.log_calls
    current = choice(f, f.fill)
    assert not current["expired"] and current["revision"] != entry["revision"]
    assert compare(f, f.fill, current)["status"] == "similar"
