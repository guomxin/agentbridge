"""Real central task transactions, synthetic Taihua and OA only."""
from concurrent.futures import ThreadPoolExecutor
import json
from threading import Barrier

import pytest

from agentbridge.core import conversation_tasks, conversation_worklog
from agentbridge.core.business_drafts import BusinessDraftError, BusinessDraftService
from agentbridge.core.store_transactions import store_transaction
from agentbridge.workspace.daily_prepare import _in_progress
from agentbridge.workspace.daily_work import workspace_daily_work
from agentbridge.workspace.stores import WorkspaceConflictError
from tests import test_conversation_tasks as chat, test_conversation_lifecycle as life, test_daily_prepare as daily

case, shared, workspace = chat.case, chat.shared, daily.workspace
OWNER, FILL, DAY = chat.OWNER, chat.FILL, daily.DAY


def daily_reservation(shared, state, day=DAY, db=None):
    with store_transaction(shared.service.tasks, db) as connection:
        connection.execute("UPDATE agent_tasks SET status=?,summary_json=? WHERE task_id=? AND user_subject=?",
                           (state, json.dumps({"dailyWorkDate": day}), shared.task_id, OWNER))


def counts(service):
    with service.tasks._connect() as db:
        return tuple(db.execute("SELECT count(*) FROM " + table).fetchone()[0] for table in (
            "agent_tasks", "field_submissions", "write_authorizations", "business_draft_decisions",
        ))


@pytest.mark.parametrize("state", ["active", "running", "waiting_user", "outcome_unknown"])
def test_daily_reservation_before_plan_blocks_shared_even_after_duration_or_project_change(shared, state):
    daily_reservation(shared, state)
    before = counts(shared.service)
    for request in (FILL, FILL.replace("1 小时", "2 小时") + "项目：B。"):
        reply = shared.ask(request)
        assert "未重复发起" in reply["text"] and "task" not in reply
        assert ("尚未核实" in reply["text"]) == (state == "outcome_unknown")
        assert shared.task_id not in str(reply)
    assert before == counts(shared.service)
    assert not shared.read_calls and not shared.write.created_payload
    with shared.service.tasks._connect() as db:
        assert not _in_progress(db, "someone-else", DAY)
        assert not _in_progress(db, OWNER, "2026-08-29")


def test_verified_day_does_not_prevent_a_different_project(shared):
    task = shared.ask(FILL)["task"]
    chat.submit_input(shared, task["taskId"])
    shared.ask("继续原任务")
    chat.approve(shared, task["taskId"])
    assert "回读核验" in shared.ask("继续原任务")["text"]
    next_task = shared.ask(FILL + "项目：AB-01。")["task"]
    assert next_task["taskId"] != task["taskId"] and next_task["status"] == "waiting_user"
    assert counts(shared.service)[2] == 1


@pytest.mark.parametrize("expired", [True, False])
@pytest.mark.parametrize("race", [True, False])
def test_unknown_before_or_during_source_check_prevents_replacement(shared, monkeypatch, expired, race):
    task = shared.ask(FILL)["task"]
    tid = task["taskId"]
    if expired:
        life.expire(shared.service, tid)
    current = life.current(shared.service, tid)[2]
    before = counts(shared.service)
    refresh = conversation_worklog.refresh_fields

    if race:
        def changed(*args, **kwargs):
            schema = refresh(*args, **kwargs)
            daily_reservation(shared, "outcome_unknown")
            return schema

        monkeypatch.setattr(conversation_worklog, "refresh_fields", changed)
    else:
        daily_reservation(shared, "outcome_unknown")
    result = shared.ask("恢复原任务 " + task["code"] if expired else "换成两个小时")
    assert "不要重复提交" in result["text"]
    projected = shared.view()["messages"][1]["task"]
    assert not projected["canRestore"] and not projected["canModify"]
    assert projected["card"]["action"] is None and "待核实" in projected["card"]["label"]
    assert life.current(shared.service, tid)[2] == current
    assert before == counts(shared.service)
    assert shared.read_calls == (4 if race else 2)
    assert not shared.write.created_payload


@pytest.mark.parametrize("state", ["active", "outcome_unknown", "uncertain"])
def test_chat_reservation_on_another_endpoint_blocks_daily_after_preview(workspace, state):
    service, account, _, _ = workspace
    app, selected = daily._ready(workspace)
    assert workspace_daily_work(app, account, selected)["canPrepare"]
    with store_transaction(service.tasks) as db:
        task, _ = service.tasks.ensure_task(user_subject=OWNER, agent_host="openclaw",
            origin_endpoint_id=account["endpoint_id"], host_task_key="synthetic-shared",
            title="合成记录", active_conversation_ref=account["openclaw_session_key"], connection=db)
        tid = task["task_id"]
        db.execute("""INSERT INTO conversation_business_tasks
                   (task_id,subject,code,kind,endpoint,host,instance,log_date,request_hash)
                   VALUES(?,?,'abcde123','fill','other-endpoint','pi','pi-instance',?,'different')""",
                   (tid, OWNER, DAY))
        if state == "uncertain":
            db.execute("INSERT INTO conversation_resumptions VALUES(?, 'synthetic', 'uncertain')", (tid,))
        else:
            db.execute("UPDATE agent_tasks SET status=? WHERE task_id=?", (state, tid))
    before = counts(service)
    assert not workspace_daily_work(app, account, selected)["canPrepare"]
    with pytest.raises(WorkspaceConflictError, match="先在工作台|不要重复提交"):
        workspace_daily_work(app, account, selected, prepare=True)
    assert counts(service) == before


def test_daily_and_shared_creation_transactions_can_only_reserve_once(shared):
    start = Barrier(2)

    def reserve(entry):
        start.wait(timeout=5)
        with store_transaction(shared.service.tasks) as db:
            if entry == "daily":
                if _in_progress(db, OWNER, DAY):
                    return None
                daily_reservation(shared, "active", db=db)
            else:
                if conversation_tasks._existing_log(
                    db, shared.service, dict(subject=OWNER, conversation=shared.cid, epoch=1),
                    dict(log_date=DAY, profile="fill"), "different",
                ):
                    return None
                task, _ = shared.service.tasks.ensure_task(user_subject=OWNER, agent_host="openclaw",
                    origin_endpoint_id=shared.task["origin_endpoint_id"], host_task_key="shared-race",
                    title="合成记录", active_conversation_ref=shared.task["active_conversation_ref"], connection=db)
                db.execute("""INSERT INTO conversation_business_tasks
                   (task_id,subject,code,kind,endpoint,host,instance,log_date,request_hash)
                   VALUES(?,?,'abcde123','fill',?,'openclaw','openclaw-default',?,'different')""",
                   (task["task_id"], OWNER, task["origin_endpoint_id"], DAY))
            return entry

    with ThreadPoolExecutor(max_workers=2) as executor:
        assert len(list(filter(None, executor.map(reserve, ("daily", "shared"))))) == 1
    assert counts(shared.service)[1:] == (0, 0, 0)


def test_stale_trusted_preview_cannot_authorize_after_unknown(shared, monkeypatch):
    tid = shared.ask(FILL)["task"]["taskId"]
    sid = life.current(shared.service, tid)[2]
    monkeypatch.setattr(shared.write, "probe_session", lambda worker: {"observed_principal_ref": "Alice"}, raising=False)
    drafts = BusinessDraftService(shared.service)
    token = drafts.open(sid)["csrfToken"]
    args = dict(source_submission_id=sid, csrf_token=token, csrf_cookie=token, expected_revision=1)
    preview = drafts.preview(**args)["preview"]["previewId"]
    before = counts(shared.service)
    daily_reservation(shared, "outcome_unknown")
    with pytest.raises(BusinessDraftError, match="尚未核实"):
        drafts.approve(**args, preview_id=preview, request_key="synthetic-lost-response")
    assert counts(shared.service) == before
    assert shared.service.field_submissions.get(sid)["state"] == "pending"
    assert not shared.write.created_payload


def test_cannot_resume_an_already_approved_card_after_another_unknown(shared):
    tid = shared.ask(FILL)["task"]["taskId"]
    chat.submit_input(shared, tid)
    shared.ask("继续原任务")
    chat.approve(shared, tid)
    daily_reservation(shared, "outcome_unknown")
    before = counts(shared.service)
    assert "不要重复提交" in shared.ask("继续原任务")["text"]
    assert counts(shared.service) == before
    assert not shared.write.created_payload


def test_final_consumption_rechecks_even_without_shared_head_and_after_approval(shared):
    from agentbridge.core.write_authorizations import WriteAuthorizationAccessDenied

    service = shared.service
    tid = shared.ask(FILL)["task"]["taskId"]
    chat.submit_input(shared, tid)
    shared.ask("继续原任务")
    iid = chat.approve(shared, tid)
    aid = service.interactions.get(iid, user_subject=OWNER)["resource_id"]
    auth = service.write_authorizations.get(aid)
    daily_reservation(shared, "outcome_unknown")
    with pytest.raises(WriteAuthorizationAccessDenied):
        service.write_authorizations.consume(
            aid, user_subject=OWNER, system_id="taihua", session_id=auth["session_id"],
            capability_name=auth["capability_name"], capability_version=auth["capability_version"],
            commit_operation_id="synthetic-denied",
        )
    assert service.write_authorizations.get(aid)["state"] == "approved"
    assert not shared.write.created_payload


def test_edited_date_unknown_protects_actual_day_before_task_observation(shared):
    service = shared.service
    capability = "taihua.work_log.create"
    session = service.sessions.find(user_subject=OWNER, system_id="taihua")
    fields = dict(user_subject=OWNER, session_id=session["session_id"], system_id="taihua",
                  capability_name=capability, capability_version=service.registry.get(capability).version)
    store = service.write_authorizations
    auth = store.create(**fields, prepare_operation_id="synthetic-prepare", supersession_key="synthetic",
                        plan={"exact_input": {"log_date":DAY}}, summary={}, card_base_url=service.trusted_card_base_url)
    aid = auth["authorization_id"]
    token = store.issue_csrf(aid)
    store.decide(aid, decision="approve", csrf_token=token, csrf_cookie=token)
    operation, _ = service.operations.create(user_subject=OWNER, capability_name=capability,
                                             capability_version=fields["capability_version"], input_summary={})
    opid = operation["operation_id"]
    store.consume(aid, **fields, commit_operation_id=opid)
    service.operations.mark_unknown(opid, code="SYNTHETIC", message="合成回执丢失")
    before = counts(service)
    assert "不要重复提交" in shared.ask(FILL)["text"]
    with service.tasks._connect() as db:
        assert _in_progress(db, OWNER, DAY).unknown
        assert not _in_progress(db, OWNER, "2026-08-29")
    assert counts(service) == before and not shared.read_calls
