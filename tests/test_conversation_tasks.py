"""Original-task routing, fencing and idempotence with a real central plan and isolated workers."""

from datetime import datetime, timedelta
from uuid import uuid4

import pytest

from agentbridge.core import conversation_decisions as decisions
from agentbridge.core import conversation_turns as turns
from agentbridge.core import conversations as conv
from agentbridge.core.store_transactions import store_transaction
from tests import test_conversation_worklog as worklog
from tests.test_conversation_worklog import FILL, HOST, OWNER

case = worklog.case


@pytest.fixture
def shared(case):
    service = case.service
    token = case.origin["token_id"]
    conv.advertise(service.workspace, OWNER, token, HOST)
    endpoint = case.task["origin_endpoint_id"]

    def new():
        with store_transaction(service.tasks) as db:
            cid = conv.create(db, OWNER, "办理", conv.endpoints(db, OWNER), [endpoint])
            conv.point(db, OWNER, "web", cid)
            conv.point(db, OWNER, endpoint, cid)
        return cid

    def view():
        with service.tasks._connect() as db:
            return conv.view(db, OWNER, conv.endpoints(db, OWNER), service=service)

    def ask(text, choice=None):
        run = uuid4().hex
        with store_transaction(service.tasks) as db:
            tid = turns._enqueue(
                db,
                OWNER,
                conv.cursor(db, OWNER)["active"],
                conv.endpoints(db, OWNER),
                endpoint,
                run,
                turns._hash(text),
                text, context=view().get("context"),
            )
            if choice:
                import json

                db.execute(
                    "INSERT INTO conversation_decisions(turn,choice) VALUES(?,?)", (tid, json.dumps(choice))
                )
            row = db.execute("SELECT * FROM conversation_turns WHERE id=?", (tid,)).fetchone()
            claim = decisions.claim(db, row, run, text)
        result = decisions.resolve_claim(service.workspace, service, HOST, token, claim)
        assert result.get("directReply") and result["history"] == [] and "skillSystem" not in result, result
        with store_transaction(service.tasks) as db:
            row = db.execute("SELECT * FROM conversation_turns WHERE id=?", (tid,)).fetchone()
            assert turns._operate(
                db, row, "finish", {**result, "runId": run, "answer": result["directReply"]}, service
            )["allowed"]
        return view()["messages"][-1]

    case.new = new
    case.cid = new()
    case.ask = ask
    case.view = view
    return case


def test_shared_plan_binding_and_continuation(shared):
    msg = shared.ask(FILL)
    assert msg["skill"]["id"] == "oa-work-log" and msg["skill"]["profile"] == "fill"
    task = msg["task"]
    tid, code = task["taskId"], task["code"]
    assert (msg["hostType"], msg["instanceId"]) == ("openclaw", "openclaw-default")
    assert (task["hostType"], task["instanceId"]) == ("openclaw", "openclaw-default")
    assert code not in msg["text"] and tid not in msg["text"]
    assert "http" not in msg["text"] and task["status"] == "waiting_user"
    assert "核对当天是否已有" in msg["text"] and "截止北京时间" in msg["text"]
    interaction = shared.service.tasks.get_task(tid, user_subject=OWNER)["current_interaction_id"]
    assert task["card"]["expiresAt"] == shared.service.interactions.get(interaction, user_subject=OWNER)["expires_at"]
    assert shared.ask("继续原任务")["task"] == task
    assert shared.ask("查看原任务 " + code)["task"] == task
    duplicate = shared.ask(FILL)
    assert duplicate["task"] == task and "未重复发起" in duplicate["text"] and "截止北京时间" in duplicate["text"]
    assert shared.read_calls == 2 and not shared.write.created_payload
    with shared.service.tasks._connect() as db:
        assert not db.execute(
            "SELECT 1 FROM task_subscriptions WHERE task_id=? AND state='active'", (tid,)
        ).fetchone()
        assert not db.execute(
            "SELECT 1 FROM notification_outbox WHERE task_id=? AND state='pending'", (tid,)
        ).fetchone()


def test_same_preview_reopens_only_the_original_private_draft_until_explicit_refresh(shared):
    text = "根据 2026-08-30 的 OA 已办和已发预览工作日志草稿。"
    original = shared.ask(text)
    assert "草稿已生成" in original["text"] and "从 2 条 OA 记录中选入" in original["text"]
    assert original["task"]["kind"] == "preview" and "card" not in original["task"]
    duplicate = shared.ask(text)
    assert "未重新读取" in duplicate["text"] and original["task"] == duplicate["task"]
    assert "离线" not in str(shared.view()) and shared.read_calls == 2
    update = duplicate["text"].split("「")[1].split("」")[0]
    refreshed = shared.ask(update)
    assert refreshed["task"]["taskId"] != original["task"]["taskId"] and shared.read_calls == 4
    assert shared.ask(text)["task"] == refreshed["task"]
    assert shared.ask(text.replace("已办和", ""))["task"] != refreshed["task"] and shared.read_calls == 5
    shared.new()
    assert shared.ask(text)["task"] != refreshed["task"] and shared.read_calls == 7
    with shared.service.tasks._connect() as db:
        assert not db.execute("SELECT 1 FROM write_authorizations").fetchone()
        assert not db.execute("SELECT 1 FROM field_submissions").fetchone()
    assert not shared.write.created_payload


def test_another_conversation_cannot_use_the_code(shared):
    task = shared.ask(FILL)["task"]
    shared.new()
    answer = shared.ask("继续原任务 " + task["code"])
    assert "task" not in answer
    assert "未重复发起" in shared.ask(FILL)["text"]
    assert shared.read_calls == 2 and not shared.write.created_payload


def test_mismatched_mode_and_negation_never_start(shared):
    item = shared.service.skills.registry.get("oa-work-log")
    choice = {"skill_id": "oa-work-log", "version": item["manifest"]["version"], "profile": "preview"}
    for text, pin in [
        (FILL, choice),
        ("请不要查询今天的 OA 已办填报工作日志", None),
        ("继续原任务 12345678 并同意", None),
    ]:
        assert "task" not in shared.ask(text, pin)
    assert shared.read_calls == 0


def submit_input(shared, task_id):
    service = shared.service
    task = service.tasks.get_task(task_id, user_subject=OWNER)
    iid = task["current_interaction_id"]
    submission = service.interactions.get(iid, user_subject=OWNER)["resource_id"]
    csrf = service.field_submissions.issue_csrf(submission)
    service.field_submissions.submit(
        submission,
        csrf_token=csrf,
        csrf_cookie=csrf,
        values={"log_date": "2026-08-30", "hours": 1, "content": "仅留在可信表单", "project": ""},
    )
    return iid


def approve(shared, task_id):
    service = shared.service
    task = service.tasks.get_task(task_id, user_subject=OWNER)
    iid = task["current_interaction_id"]
    auth_id = service.interactions.get(iid, user_subject=OWNER)["resource_id"]
    csrf = service.write_authorizations.issue_csrf(auth_id)
    service.write_authorizations.decide(auth_id, decision="approve", csrf_token=csrf, csrf_cookie=csrf)
    return iid


def test_expired_log_authorization_does_not_offer_another_submission(shared, monkeypatch):
    tid = shared.ask(FILL)["task"]["taskId"]
    submit_input(shared, tid)
    shared.ask("继续原任务")
    service = shared.service
    iid = service.tasks.get_task(tid, user_subject=OWNER)["current_interaction_id"]
    aid = service.interactions.get(iid, user_subject=OWNER)["resource_id"]
    auth = service.write_authorizations
    after = datetime.fromisoformat(auth.get(aid)["expires_at"]) + timedelta(seconds=1)
    monkeypatch.setattr(auth, "clock", lambda: after)
    assert auth.get(aid)["state"] == "expired"
    duplicate = shared.ask(FILL)
    assert duplicate["task"]["taskId"] == tid and duplicate["task"]["card"]["action"] is None
    assert "授权已过期" in duplicate["text"] and "未重复发起" in duplicate["text"]
    assert "截止北京时间" not in duplicate["text"] and "等待本人操作" not in duplicate["text"]
    assert not shared.write.created_payload and shared.read_calls == 2


def test_two_interactions_and_card_only_authorization(shared):
    task = shared.ask(FILL)["task"]
    tid = task["taskId"]
    first = submit_input(shared, tid)
    resume = "继续原任务 " + task["code"]
    assert shared.ask(resume)["task"]["status"] == "waiting_user"
    assert shared.write.created_payload is None
    second = approve(shared, tid)
    assert second != first
    assert shared.ask("请找回我的2026年8月30日工作日志填写卡。")["task"]["taskId"] == tid
    assert shared.ask("查看原任务 " + task["code"])["task"]["taskId"] == tid
    assert shared.write.created_payload is None
    done = shared.ask(resume)
    assert "回读核验" in done["text"] and done["task"]["status"] == "succeeded"
    assert shared.ask(resume)["task"] == done["task"]
    duplicate = shared.ask(FILL)
    assert duplicate["task"] == done["task"]
    assert "回读核验" in duplicate["text"] and "未重复发起" in duplicate["text"]
    assert "仅留在可信表单" not in str(shared.view())
    with shared.service.tasks._connect() as db:
        assert dict(
            db.execute("SELECT interaction,state FROM conversation_resumptions WHERE task_id=?", (tid,))
        ) == {first: "observed", second: "observed"}


def test_clearing_severs_reference_not_transaction(shared):
    task = shared.ask(FILL)["task"]
    with store_transaction(shared.service.tasks) as db:
        decisions.erase(db, shared.cid)
        db.execute("UPDATE conversations SET epoch=epoch+1 WHERE id=?", (shared.cid,))
    assert "task" not in shared.ask("继续原任务 " + task["code"])
    assert shared.service.tasks.get_task(task["taskId"], user_subject=OWNER)["status"] == "waiting_user"
    assert "未重复发起" in shared.ask(FILL)["text"]


def test_missing_scope_before_start(shared, monkeypatch):
    def deny(*args):
        raise PermissionError("private details")

    monkeypatch.setattr(shared.service, "_task_plan_authority_resolver", deny)
    result = shared.ask(FILL)
    assert "task" not in result and "private" not in result["text"]
    assert shared.read_calls == 0


def test_lease_drift_does_not_transfer_or_advance(shared):
    task = shared.ask(FILL)["task"]
    tid = task["taskId"]
    first = submit_input(shared, tid)
    with store_transaction(shared.service.tasks) as db:
        db.execute("UPDATE agent_task_coordinator_leases SET version=version+1 WHERE task_id=?", (tid,))
    result = shared.ask("继续原任务 " + task["code"])
    assert "无法核实" in result["text"]
    assert shared.service.tasks.get_task(tid, user_subject=OWNER)["current_interaction_id"] == first
    assert shared.write.created_payload is None


def test_preflight_failure_is_retryable_without_consuming_authority(shared, monkeypatch):
    task = shared.ask(FILL)["task"]
    tid = task["taskId"]
    first = submit_input(shared, tid)

    def reject(**args):
        raise PermissionError("context invalid")

    with monkeypatch.context() as m:
        m.setattr(shared.service, "validate_host_call_context", reject)
        assert "无法核实" in shared.ask("继续原任务")["text"]
    with shared.service.tasks._connect() as db:
        assert not db.execute("SELECT 1 FROM conversation_resumptions WHERE task_id=?", (tid,)).fetchone()
    shared.ask("继续原任务")
    assert shared.service.tasks.get_task(tid, user_subject=OWNER)["current_interaction_id"] != first
    assert shared.write.created_payload is None


def test_uncertain_resume_is_never_reissued_or_reported_successful(shared, monkeypatch):
    from agentbridge.core import conversation_quality

    task = shared.ask(FILL)["task"]
    tid = task["taskId"]
    submit_input(shared, tid)
    attempts = []

    def lose_reply(**args):
        attempts.append(1)
        raise TimeoutError("private details")

    monkeypatch.setattr(shared.service, "resume_interaction", lose_reply)
    for command in ("继续原任务", "查看原任务", "继续原任务"):
        reply = shared.ask(command + " " + task["code"])
        assert "不要重复提交" in reply["text"] and "继续原任务" not in reply["text"]
        assert "private" not in reply["text"] and reply["task"]["status"] == "outcome_unknown"
    assert len(attempts) == 1
    with shared.service.tasks._connect() as db:
        rows = list(conversation_quality.events(db, OWNER))
    assert [(r["outcome"], r["reason"]) for r in rows[-3:]] == [("lookup", "task_outcome_unknown")] * 3
    blocked = shared.ask(FILL.replace("1 小时", "2 小时"))
    assert "不要重复提交" in blocked["text"] and blocked["task"]["taskId"] == tid
    assert len(attempts) == 1 and shared.read_calls == 2 and not shared.write.created_payload


def test_uncreated_plan_does_not_block_later_explicit_request(shared, monkeypatch):
    def reject(*args, **kwargs):
        raise PermissionError("not authorized")

    with monkeypatch.context() as m:
        m.setattr(worklog.worklog, "start", reject)
        assert shared.ask(FILL)["task"]["status"] == "failed"
    assert shared.ask(FILL)["task"]["status"] == "waiting_user"


def test_original_task_events_never_become_private_chat_events(shared):
    task = shared.ask(FILL)["task"]
    tid = task["taskId"]
    submit_input(shared, tid)
    shared.ask("继续原任务")
    approve(shared, tid)
    shared.ask("继续原任务")
    with shared.service.tasks._connect() as db:
        assert db.execute(
            "SELECT 1 FROM task_events WHERE task_id=? AND event_type='task.completed'", (tid,)
        ).fetchone()
        for table in ("notification_outbox", "user_timeline", "telegram_notification_deliveries"):
            assert not db.execute("SELECT 1 FROM " + table + " WHERE task_id=?", (tid,)).fetchone()
        assert not db.execute(
            "SELECT 1 FROM task_subscriptions WHERE task_id=? AND state='active'", (tid,)
        ).fetchone()


def test_same_day_distinct_durations_require_a_code(shared):
    first = shared.ask(FILL)["task"]
    second = shared.ask(FILL.replace("1 小时", "2 小时"))["task"]
    assert first["taskId"] != second["taskId"]
    assert "task" not in shared.ask("继续原任务")
    assert "task" not in shared.ask("继续刚才的任务")
    assert shared.ask("查看原任务 " + first["code"])["task"] == first
    assert shared.ask(FILL)["task"] == first
    assert shared.write.created_payload is None


def test_original_command_uses_binding_instead_of_auto_selection(shared):
    task = shared.ask(FILL)["task"]
    command = "继续原任务 " + task["code"]
    assert "task" not in shared.ask(command, {"disabled": True})
    with store_transaction(shared.service.tasks) as db:
        decisions.set_preference(db, OWNER, shared.cid, {"disabled": True})
    assert shared.ask(command)["task"] == task
    assert shared.write.created_payload is None
