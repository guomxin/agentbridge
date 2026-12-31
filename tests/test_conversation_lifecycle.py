"""Original shared cards, with real stores and synthetic OA and work-log adapters."""

from datetime import datetime, timedelta
from unittest.mock import patch

import pytest

from agentbridge.core import conversation_lifecycle as lifecycle
from agentbridge.core import conversation_tasks, conversation_worklog, conversations
from agentbridge.core.business_drafts import BusinessDraftError, BusinessDraftService
from agentbridge.core.field_submissions import FieldSubmissionStateError
from tests import test_conversation_pending as oa
from tests import test_conversation_tasks as logs
from tests.test_conversation_oa_selection import shared_oa

lab = oa.lab
case = logs.case
shared = logs.shared


def cancellation(lab, accept=True):
    view = conversations.workspace(lab.service.workspace, lab.account, service=lab.service)
    message = view["messages"][-1]
    assert message["task"]["status"] == "waiting_user"
    return dict(action="taskCancel", conversationId=view["activeId"], expectedRevision=view["revision"],
                ticket=message["seq"] // 2, proof=message["cancelConfirmation"]["proof"], confirm=accept)


def decide(lab, body):
    return conversations.workspace(lab.service.workspace, lab.account, body, service=lab.service)


def current(service, tid):
    with service.tasks._connect() as db:
        db.execute("BEGIN")
        task = db.execute(conversation_tasks._JOIN + " WHERE b.task_id=?", (tid,)).fetchone()
        before = db.total_changes
        state = lifecycle.describe(db, task)
        assert db.total_changes == before
    owner, iid = task["subject"], task["current_interaction_id"]
    card = service.interactions.get(iid, user_subject=owner)
    return dict(task), state, card["resource_id"]


def expire(service, tid, *, observe=True):
    task, _, sid = current(service, tid)
    fields = service.field_submissions
    expired = datetime.fromisoformat(fields.get(sid)["expires_at"]) + timedelta(seconds=1)
    with patch.object(fields, "clock", return_value=expired):
        assert fields.get(sid)["state"] == "expired"
        if observe:
            service.get_interaction(
                user_subject=task["subject"], interaction_id=task["current_interaction_id"]
            )


def assert_no_write(service):
    with service.tasks._connect() as db:
        assert not db.execute("SELECT 1 FROM write_authorizations").fetchone()
        assert not db.execute("SELECT 1 FROM business_draft_decisions").fetchone()
        assert not db.execute("SELECT 1 FROM notification_outbox WHERE state='pending'").fetchone()


def prepare_oa(lab, text):
    lab.ask(oa.QUERY)
    return lab.ask(text)["taskId"]


@pytest.mark.parametrize("text", [oa.ONE, oa.TWO])
@pytest.mark.parametrize("observe", [False, True])
def test_explicit_oa_restore_preserves_the_frozen_target_and_closes_old_cards(lab, text, observe):
    service, tid = lab.service, prepare_oa(lab, text)
    task, status, sid = current(service, tid)
    assert status["canCancel"] and not status["canRestore"]
    old_id = task["current_interaction_id"]
    original = service.field_submissions.get(sid)
    old = service.field_submissions.create_presentation(
        sid, user_subject=oa.OWNER, endpoint_id=task["endpoint"]
    )
    expire(service, tid, observe=observe)
    assert current(service, tid)[1]["canRestore"]
    assert "过期" in lab.ask("继续原任务 " + task["code"])["reply"]
    assert current(service, tid)[2] == sid
    message = lab.ask("恢复原任务 " + task["code"])["reply"]
    assert "已恢复" in message and "http" not in message
    fresh, state, new = current(service, tid)
    assert fresh["code"] == task["code"] and fresh["current_interaction_id"] != old_id and new != sid
    assert state["status"] == "waiting_user" and state["canCancel"] and not state["canRestore"]
    restored = service.field_submissions.get(new)
    assert restored["create_operation_id"] == original["create_operation_id"]
    assert restored["form_schema"] == original["form_schema"]
    assert service.field_submissions.get_presentation(sid, old["presentation_id"])["state"] == "expired"
    drafts = BusinessDraftService(service)
    with pytest.raises(BusinessDraftError):
        drafts.open(sid)
    assert drafts.open(new)["state"]["state"] == "editing"
    service.get_interaction(user_subject=oa.OWNER, interaction_id=old_id)
    lab.ask("恢复原任务 " + task["code"])
    assert current(service, tid)[2] == new
    if text == oa.TWO:
        # A delayed poll of the old card may have already loaded this ordinal.
        batch = service.tasks.fail_current_batch_item(
            parent_task_id=tid,
            user_subject=oa.OWNER,
            operation_id=original["create_operation_id"],
            expected_ordinal=1,
            expected_interaction_id=old_id,
            item_state="expired",
            error_code="INTERACTION_EXPIRED",
        )
        assert batch["state"] == "waiting_user" and batch["failed_count"] == 0
        assert batch["items"][0]["interaction_id"] == fresh["current_interaction_id"]
        assert batch["items"][1]["state"] == "queued"
    assert_no_write(service)


@pytest.mark.parametrize("text", [oa.ONE, oa.TWO])
def test_restored_oa_can_follow_the_trusted_synthetic_approval_only_once(lab, text):
    service, tid = lab.service, prepare_oa(lab, text)
    task, _, sid = current(service, tid)
    expire(service, tid)
    assert "已恢复" in lab.ask("恢复原任务 " + task["code"])["reply"]
    _, _, new = current(service, tid)
    assert new != sid
    drafts = BusinessDraftService(service)
    csrf = drafts.open(new)["csrfToken"]
    args = dict(source_submission_id=new, csrf_token=csrf, csrf_cookie=csrf)
    saved = drafts.save(**args, expected_revision=1, values={"opinion": "核对合成材料"})
    checked = drafts.preview(**args, expected_revision=saved["revision"])
    assert_no_write(service)
    assert drafts.approve(
        **args,
        expected_revision=checked["revision"],
        preview_id=checked["preview"]["previewId"],
        request_key="synthetic-authorization-request",
    )["receipt"]
    assert not lab.oa.writes
    lab.ask("继续原任务 " + task["code"])
    lab.ask("继续原任务 " + task["code"])
    assert len(lab.oa.writes) == 1
    _, state, _ = current(service, tid)
    assert not state["canRestore"] and not state["canCancel"]
    if text == oa.TWO:
        batch = service.tasks.get_batch_for_task(parent_task_id=tid, user_subject=oa.OWNER)
        assert batch["succeeded_count"] == 1 and batch["current_ordinal"] == 2
    else:
        assert state["status"] == "succeeded"


@pytest.mark.parametrize("text", [oa.ONE, oa.TWO])
def test_oa_cancel_is_terminal_and_does_not_create_authority(lab, text, shared_oa):
    shared_oa(oa.QUERY)
    service, tid = lab.service, shared_oa(text)[1]
    task, _, sid = current(service, tid)
    assert "取消不可撤销" in shared_oa("取消原任务 " + task["code"])[0]
    assert decide(lab, cancellation(lab)) == {"canceled": True}
    shared_oa("恢复原任务 " + task["code"])
    _, state, old = current(service, tid)
    assert old == sid and state["status"] == "canceled" and not state["canRestore"]
    assert service.field_submissions.get(sid)["state"] == "superseded"
    assert_no_write(service)


@pytest.mark.parametrize("fault", ["materials", "identity", "lease", "uncertain"])
def test_expiry_is_not_authority_to_change_original_oa_scope(lab, fault, monkeypatch):
    service, tid = lab.service, prepare_oa(lab, oa.ONE)
    task, _, sid = current(service, tid)
    expire(service, tid)
    if fault == "materials":
        resolve = lifecycle.resolve_write_function

        def changed(name):
            return lambda *args: {**resolve(name)(*args), "review_fingerprint": "sha256:" + "f" * 64}

        monkeypatch.setattr(lifecycle, "resolve_write_function", changed)
    else:
        with service.tasks._connect() as db:
            if fault == "uncertain":
                db.execute(
                    "INSERT INTO conversation_resumptions VALUES(?,?,'uncertain')",
                    (tid, task["current_interaction_id"]),
                )
            if fault == "lease":
                db.execute(
                    "UPDATE agent_task_coordinator_leases SET version=version+1 WHERE task_id=?", (tid,)
                )
            if fault == "identity":
                db.execute("UPDATE sessions SET downstream_principal_ref='changed' WHERE system_id='oa'")
    assert "已恢复" not in lab.ask("恢复原任务 " + task["code"])["reply"]
    assert current(service, tid)[2] == sid
    assert_no_write(service)


@pytest.mark.parametrize("observe", [False, True])
def test_duplicate_after_expiry_points_back_to_unsubmitted_worklog_without_replacing_it(shared, observe):
    original = shared.ask(logs.FILL)["task"]
    service, tid = shared.service, original["taskId"]
    initial = current(service, tid)[2]
    expire(service, tid, observe=observe)
    repeated = shared.ask(logs.FILL)
    assert repeated["task"]["taskId"] == tid and repeated["task"]["canRestore"]
    assert "过期" in repeated["text"] and "未提交" in repeated["text"] and "恢复" in repeated["text"]
    assert "截止北京时间" not in repeated["text"] and "等待本人操作" not in repeated["text"]
    assert all("截止北京时间" not in msg["text"] for msg in shared.view()["messages"])
    assert shared.read_calls == 2 and current(service, tid)[2] == initial
    assert_no_write(service)


def test_worklog_edit_expiry_restore_then_trusted_page_approval(shared, monkeypatch):
    service = shared.service
    task = shared.ask(logs.FILL + "项目：AB-01。")["task"]
    tid, code = task["taskId"], task["code"]
    _, _, sid = current(service, tid)
    csrf = service.field_submissions.issue_csrf(sid)
    initial = service.task_plans.get_for_task(parent_task_id=tid, user_subject=logs.OWNER)
    assert "已修改工时" in shared.ask("换成两个小时")["text"]
    edited, _, edited_id = current(service, tid)
    assert service.field_submissions.get(sid)["state"] == "superseded"
    with pytest.raises(FieldSubmissionStateError):
        service.field_submissions.submit(sid, csrf_cookie=csrf, csrf_token=csrf, values={"hours": 1})
    expire(service, tid)
    assert current(service, tid)[1]["canRestore"]
    assert "已恢复" in shared.ask("恢复原任务 " + code)["text"]
    latest, _, fresh = current(service, tid)
    assert len({sid, edited_id, fresh}) == 3 and latest["code"] == code
    plan = service.task_plans.get_for_task(parent_task_id=tid, user_subject=logs.OWNER)
    for key in ("plan_id", "plan_hash", "authority_snapshot", "revision", "coordinator_lease_version"):
        assert plan[key] == initial[key]
    assert plan["state"] == "waiting_user"
    assert plan["steps"][-1]["interaction_id"] == latest["current_interaction_id"]
    assert not service.task_plans.step_for_interaction(
        edited["current_interaction_id"], user_subject=logs.OWNER
    )
    delayed = service.task_plans.mark_step_failed(
        plan["plan_id"],
        user_subject=logs.OWNER,
        step_key="write",
        state="failed",
        operation_id=plan["steps"][-1]["operation_id"],
        expected_interaction_id=edited["current_interaction_id"],
        error_code="INTERACTION_EXPIRED",
        error_message="delayed card expiry",
    )
    assert delayed is None and current(service, tid)[1]["canModify"]
    assert_no_write(service)
    monkeypatch.setattr(
        shared.write, "probe_session", lambda worker: {"observed_principal_ref": "Alice"}, raising=False
    )
    drafts = BusinessDraftService(service)
    opened = drafts.open(fresh)
    token = opened["csrfToken"]
    args = dict(source_submission_id=fresh, csrf_token=token, csrf_cookie=token, expected_revision=1)
    checked = drafts.preview(**args)
    assert float(checked["values"]["hours"]) == 2 and checked["values"]["project"] == "AB-01"
    assert_no_write(service)
    assert drafts.approve(
        **args, preview_id=checked["preview"]["previewId"], request_key="synthetic-authorization-request"
    )["receipt"]
    assert not shared.write.created_payload
    assert shared.ask("继续原任务 " + code)["task"]["status"] == "succeeded"
    assert shared.write.created_payload["hours"] == 2


def test_worklog_cancel_prevents_restart_and_closes_the_original_plan(shared):
    task = shared.ask(logs.FILL)["task"]
    tid, code = task["taskId"], task["code"]
    assert "取消不可撤销" in shared.ask("取消原任务 " + code)["text"]
    assert decide(shared, cancellation(shared)) == {"canceled": True}
    assert shared.ask("恢复原任务 " + code)["task"]["status"] == "canceled"
    assert (
        shared.service.task_plans.get_for_task(parent_task_id=tid, user_subject=logs.OWNER)["state"]
        == "canceled"
    )
    assert_no_write(shared.service)


def test_saved_private_edits_are_not_replaced_or_sent_to_chat(shared):
    service = shared.service
    task = shared.ask(logs.FILL)["task"]
    tid = task["taskId"]
    _, _, sid = current(service, tid)
    drafts = BusinessDraftService(service)
    page = drafts.open(sid)
    token = page["csrfToken"]
    drafts.save(
        sid,
        csrf_cookie=token,
        csrf_token=token,
        expected_revision=1,
        values={**page["state"]["values"], "content": "仅在本人页面保存"},
    )
    assert "未替换" in shared.ask("换成两个小时")["text"]
    assert current(service, tid)[2] == sid
    expire(service, tid)
    assert "未自动带入" in shared.ask("恢复原任务 " + task["code"])["text"]
    new = drafts.open(current(service, tid)[2])["state"]
    assert new["contentDraft"]["restore"] and "仅在本人页面保存" not in str(shared.view())
    assert_no_write(service)


def test_submit_wins_a_race_with_refresh_and_expired_submitted_card_is_not_restorable(shared, monkeypatch):
    service = shared.service
    task = shared.ask(logs.FILL)["task"]
    tid = task["taskId"]
    _, _, sid = current(service, tid)
    refresh = conversation_worklog.refresh_fields

    def concurrent(*args, **kwargs):
        schema = refresh(*args, **kwargs)
        logs.submit_input(shared, tid)
        return schema

    monkeypatch.setattr(conversation_worklog, "refresh_fields", concurrent)
    assert "已修改工时" not in shared.ask("换成两个小时")["text"]
    assert current(service, tid)[2] == sid
    assert service.field_submissions.get(sid)["state"] == "submitted"
    expire(service, tid)
    assert not current(service, tid)[1]["canRestore"]
    assert "已恢复" not in shared.ask("恢复原任务 " + task["code"])["text"]
    assert_no_write(service)


def test_original_authorization_never_replaced_by_lifecycle_commands(shared):
    task = shared.ask(logs.FILL)["task"]
    tid, code = task["taskId"], task["code"]
    logs.submit_input(shared, tid)
    shared.ask("继续原任务 " + code)
    _, state, aid = current(shared.service, tid)
    assert not any(state[key] for key in ("canRestore", "canCancel", "canModify"))
    for action in ("取消原任务 ", "恢复原任务 ", "修改原任务 "):
        shared.ask(action + code)
        assert current(shared.service, tid)[2] == aid
        assert shared.service.write_authorizations.get(aid)["state"] == "pending"
    assert shared.write.created_payload is None


@pytest.mark.parametrize("field", ["expiresAt", "tokenId"])
def test_restoring_does_not_rebind_or_extend_authority_snapshot(shared, field):
    service = shared.service
    task = shared.ask(logs.FILL)["task"]
    tid = task["taskId"]
    expire(service, tid)
    _, _, sid = current(service, tid)
    reads = shared.read_calls
    value = "2000-01-01T00:00:00+00:00" if field == "expiresAt" else shared.other["token_id"]
    with service.tasks._connect() as db:
        db.execute(
            """UPDATE task_plans SET authority_snapshot_json=json_set(authority_snapshot_json,?,?)
               WHERE parent_task_id=?""",
            ("$." + field, value, tid),
        )
    assert "已恢复" not in shared.ask("恢复原任务 " + task["code"])["text"]
    assert shared.read_calls == reads and current(service, tid)[2] == sid
    assert_no_write(service)


def test_card_registration_failure_rolls_back_edit_and_deduplication(shared, monkeypatch):
    service = shared.service
    tid = shared.ask(logs.FILL)["task"]["taskId"]
    before, _, sid = current(service, tid)

    def reject(*args, **kwargs):
        raise BusinessDraftError("SYNTHETIC_ROLLBACK", "private failure", status=409)

    monkeypatch.setattr(service, "_business_input_interaction", reject)
    answer = shared.ask("换成两个小时")["text"]
    assert "private failure" not in answer and "已修改" not in answer
    after, _, new = current(service, tid)
    assert sid == new and after["request_hash"] == before["request_hash"]
    assert service.field_submissions.get(sid)["state"] == "pending"
    with service.tasks._connect() as db:
        assert db.execute("SELECT COUNT(*) FROM field_submissions").fetchone()[0] == 1
    assert_no_write(service)


def test_recheck_scopes_at_swap_after_worklog_source_read(shared, monkeypatch):
    service = shared.service
    tid = shared.ask(logs.FILL)["task"]["taskId"]
    _, _, sid = current(service, tid)
    refresh = conversation_worklog.refresh_fields
    resolve = service._task_plan_authority_resolver
    scopes = set(service.planning_required_scopes("oa.workflow.done.list"))
    scopes.update(service.planning_required_scopes("taihua.work_log.create.prepare"))
    blocked = []

    def narrowed(key, required):
        if scopes.issubset(required):
            blocked.append(True)
            raise PermissionError("Permission changed")
        return resolve(key, required)

    def change_authority(*args, **kwargs):
        schema = refresh(*args, **kwargs)
        monkeypatch.setattr(service, "_task_plan_authority_resolver", narrowed)
        return schema

    monkeypatch.setattr(conversation_worklog, "refresh_fields", change_authority)
    assert "已修改" not in shared.ask("换成两个小时")["text"]
    assert blocked and current(service, tid)[2] == sid
    assert_no_write(service)


@pytest.mark.parametrize("uncertain", [False, True])
def test_expired_later_input_requires_verified_prefix(lab, uncertain):
    from agentbridge.core.store_transactions import store_transaction

    service, tid = lab.service, prepare_oa(lab, oa.TWO)
    task, _, first = current(service, tid)
    app = BusinessDraftService(service)
    csrf = app.open(first)["csrfToken"]
    args = dict(source_submission_id=first, csrf_token=csrf, csrf_cookie=csrf)
    saved = app.save(**args, expected_revision=1, values={"opinion": "核对第一项"})
    app.confirm(**args, expected_revision=saved["revision"], review_id=saved["confirmation"]["reviewId"],
                request_key="synthetic-first-approval")
    lab.ask("继续原任务 " + task["code"])
    _, state, second = current(service, tid)
    assert len(lab.oa.writes) == 1 and first != second and not state["canCancel"]
    expire(service, tid)
    if uncertain:
        with store_transaction(service.tasks) as db:
            db.execute("UPDATE conversation_resumptions SET state='uncertain' WHERE task_id=?", (tid,))
        assert not current(service, tid)[1]["canRestore"]
    else:
        assert current(service, tid)[1]["canRestore"]
    message = lab.ask("恢复原任务 " + task["code"])["reply"]
    _, state, restored = current(service, tid)
    if uncertain:
        assert "已恢复" not in message and restored == second
    else:
        assert "已恢复" in message and restored not in {first, second}
        assert state["status"] == "waiting_user" and not state["canCancel"]
        assert app.open(restored)["state"]["batch"]["ordinal"] == 2
    assert len(lab.oa.writes) == 1
