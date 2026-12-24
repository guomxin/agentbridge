"""The same project, notice and work-log card must not compete for one edit."""

from uuid import uuid4

import pytest

from agentbridge.core import conversation_context as context
from agentbridge.core import conversation_decisions as decisions
from agentbridge.core import conversation_turns as turns
from agentbridge.core import conversations
from agentbridge.core.store_transactions import store_transaction
from tests import test_conversation_tasks as tasks
from tests.test_conversation_lifecycle import assert_no_write, cancellation, decide, expire
from tests.test_conversation_worklog import FILL, HOST, OWNER

case, shared = tasks.case, tasks.shared


def model_turn(shared, text, answer):
    service = shared.service
    endpoint = shared.task["origin_endpoint_id"]
    run = uuid4().hex
    with store_transaction(service.tasks) as db:
        routes = conversations.endpoints(db, OWNER)
        snapshot = shared.view()
        if snapshot.get("context"):
            context.presented(db, OWNER, routes, {
                "expectedRevision": snapshot["revision"],
                "context": snapshot["context"],
            })
        tid = turns._enqueue(
            db, OWNER, shared.cid, routes, endpoint, run, turns._hash(text), text,
            context=snapshot["context"],
        )
        row = db.execute("SELECT * FROM conversation_turns WHERE id=?", (tid,)).fetchone()
        claim = decisions.claim(db, row, run, text)
    result = decisions.resolve_claim(service.workspace, service, HOST, shared.origin["token_id"], claim)
    assert "directReply" not in result
    data = dict(result, runId=run)
    if "skillSystem" in result:
        data["loadedHash"] = decisions.digest(result["skillSystem"])
    with store_transaction(service.tasks) as db:
        for op, extra in (("check", {"attempt": 1}), ("finish", {"answer": answer})):
            row = db.execute("SELECT * FROM conversation_turns WHERE id=?", (tid,)).fetchone()
            assert turns._operate(db, row, op, data | extra, service)["allowed"]
    return result["history"]


@pytest.mark.parametrize(
    ("request_text", "target"),
    [
        ("项目周期改为自然月", "period"),
        ("把通知改为三点", "notice"),
        ("把日志改为两小时", "hours"),
        ("项目周期改为自然月，同时把通知改为三点", "clarify"),
        ("把通知改为三点，然后把日志改为两小时", "clarify"),
        ("把日志改为两小时，项目周期改为自然月", "clarify"),
    ],
)
def test_same_history_only_changes_the_named_object(shared, request_text, target):
    task = shared.ask(FILL)["task"]
    model_turn(shared, "项目周期约定为自然周", "已知悉")
    model_turn(shared, "起草一份通知", "初稿")
    if target == "period":
        model_turn(shared, request_text, "已更正")
    elif target == "notice":
        history = model_turn(shared, request_text, "三点版")
        assert history == [{"prompt": "起草一份通知", "answer": "初稿"}]
    elif target == "hours":
        assert shared.ask(request_text)["task"]["taskId"] == task["taskId"]
    else:
        assert "分开" in shared.ask(request_text)["text"]

    docs = [m["document"] for m in shared.view()["messages"] if m.get("document")]
    assert [d["version"] for d in docs] == ([1, 2] if target == "notice" else [1])
    assert len({d["id"] for d in docs}) == 1
    with shared.service.tasks._connect() as db:
        periods = db.execute(
            """SELECT kind FROM conversation_fact_index WHERE field='period' ORDER BY ticket"""
        )
        assert [r[0] for r in periods] == (["assert", "change"] if target == "period" else ["assert"])
        assert db.execute("SELECT COUNT(*) FROM conversation_business_tasks").fetchone()[0] == 1

    after = shared.ask("查看原任务 " + task["code"])["task"]
    assert after["taskId"] == task["taskId"]
    assert (after["cardRevision"] != task["cardRevision"]) == (target == "hours")
    if target == "hours":
        assert shared.ask(FILL.replace("1 小时", "2 小时"))["task"] == after
    assert shared.read_calls == (4 if target == "hours" else 2)
    assert not shared.write.created_payload
    assert_no_write(shared.service)


@pytest.mark.parametrize("fault", ["unnamed", "relative", "multiple", "expired", "canceled"])
def test_an_intervening_notice_cannot_redirect_a_log_edit(shared, fault):
    first = shared.ask(FILL)["task"]
    if fault in ("multiple", "expired", "canceled"):
        second = shared.ask(FILL.replace("1 小时", "4 小时"))["task"]
        if fault == "expired":
            expire(shared.service, second["taskId"])
        if fault == "canceled":
            shared.ask("取消原任务 " + second["code"])
            assert decide(shared, cancellation(shared))["canceled"]
    model_turn(shared, "起草一份通知", "初稿")
    reads = shared.read_calls
    request_text = {"unnamed": "换成两小时", "relative": "把刚才的日志改为两小时"}.get(
        fault, "把日志改为两小时"
    )
    assert not shared.ask(request_text).get("task")
    assert shared.ask("查看原任务 " + first["code"])["task"] == first
    assert shared.read_calls == reads and not shared.write.created_payload
    assert_no_write(shared.service)
