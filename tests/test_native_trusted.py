"""R5 pilot on the real central task ledgers with a wholly synthetic OA."""
from dataclasses import replace
from unittest.mock import patch

import pytest

from agentbridge.core import conversation_decisions as decisions
from agentbridge.core import conversation_tool_catalog as catalog
from agentbridge.core import conversation_tool_trusted as trusted
from agentbridge.core import conversation_turns as turns
from agentbridge.core import conversations as conv
from agentbridge.core.store_transactions import store_transaction
from tests import test_conversation_oa_selection as oa
from tests.test_conversation_context import queued, view
from tests.test_conversation_lifecycle import assert_no_write, cancellation, current, decide, expire
from tests.test_conversation_task_choices import chats, displayed

lab, shared_oa, OWNER = oa.lab, oa.shared_oa, oa.OWNER
FIRST = "办理第 1 项待办"


def begin(lab, text, *, seen=True, rendered=True, reply=None):
    svc, endpoint = lab.service, lab.account["endpoint_id"]
    if rendered:
        displayed(lab)
    ctx = view(lab)["context"] if seen else None
    if reply:
        ctx["reply"] = reply
    tid = queued(lab, text, context=ctx)
    with store_transaction(svc.tasks) as db:
        routes = conv.endpoints(db, OWNER)
        row = db.execute("SELECT * FROM conversation_turns WHERE id=?", (tid,)).fetchone()
        claim = turns._open(db, row, dict(message=text, skillProtocol=1, hasExtras=False), tid, svc)
        return svc, lab.host, routes[endpoint]["credential"], claim


def offered(args):
    with args[0].tasks._connect() as db:
        db.execute("BEGIN")
        before = db.total_changes
        offer = trusted.offer(db, *args)
        assert db.total_changes == before
        return offer


def call(args, key):
    tool = offered(args)
    assert tool and tool["name"] == key
    schema = tool["parameters"]
    assert schema["additionalProperties"] is False and schema["required"] == ["selectionRef"]
    ref, = schema["properties"]["selectionRef"]["enum"]
    return [{"key": key, "args": {"selectionRef": ref}}]


def finish(args, calls):
    service, _, _, claim = args
    decision = trusted.execute(*args, calls)
    with store_transaction(service.tasks) as db:
        opened = decisions._prepare(db, service, claim, decision)
        assert "toolSession" not in opened and "skillSystem" not in opened
        tid = claim.row["id"]
        row = db.execute("SELECT * FROM conversation_turns WHERE id=?", (tid,)).fetchone()
        text = opened["directReply"]
        assert turns._operate(db, row, "finish", {**opened, "runId": claim.run, "answer": text}, service)["allowed"]
        task = db.execute("SELECT task_id FROM conversation_task_turns WHERE turn=?", (tid,)).fetchone()[0]
        return text, task


@pytest.fixture
def listed(lab, shared_oa, monkeypatch):
    lab.oa.data["affairs"].clear()
    lab.oa.add_affair("synthetic-leave-1")
    lab.oa.add_affair("synthetic-leave-2")
    lab.oa.add_affair("synthetic-other", profile="attendance_confirmation")
    for name in ("present_interaction", "resume_interaction"):
        monkeypatch.setattr(lab.service, name, lambda **_: pytest.fail("No interaction presentation or resume"))
    _, tid = shared_oa(oa.QUERY)
    yield tid
    assert not lab.oa.writes
    assert_no_write(lab.service)


def test_prepare_and_reopen_exact_original_without_id_or_link(lab, listed):
    args = begin(lab, "办理第 2 项待办，不提交")
    calls = call(args, trusted.LEAVE)
    answer, tid = finish(args, calls)
    assert "尚未提交" in answer
    task, state, sid = current(lab.service, tid)
    assert state["canCancel"] and state["status"] == "waiting_user"
    command = lab.service.tasks.get_task(tid, user_subject=OWNER)["summary"]["command"]
    assert command["sourceTaskId"] == listed and command["affairIds"] == ["synthetic-leave-2"]
    args = begin(lab, "查看原任务 " + task["code"])
    calls = call(args, trusted.GET)
    reply, same = finish(args, calls)
    assert same == tid and current(lab.service, tid)[2] == sid
    assert "核对" in reply
    for marker in ("http", sid, tid, task["current_interaction_id"], task["code"], "synthetic-leave-2"):
        assert marker not in repr(calls) + answer + reply


def test_cancel_requires_authenticated_workspace_confirmation(lab, listed, shared_oa):
    tid = shared_oa(FIRST)[1]
    task, _, sid = current(lab.service, tid)
    args = begin(lab, "取消原任务 " + task["code"])
    calls = call(args, trusted.CANCEL)
    reply, same = finish(args, calls)
    assert tid == same and "尚未取消" in reply
    assert lab.service.field_submissions.get(sid)["state"] == "pending"
    body = cancellation(lab)
    assert body["proof"] not in reply and "http" not in reply
    assert decide(lab, body) == {"canceled": True}
    assert current(lab.service, tid)[1]["status"] == "canceled"
    assert lab.service.field_submissions.get(sid)["state"] == "superseded"
    assert offered(begin(lab, "取消原任务 " + task["code"])) is None


@pytest.mark.parametrize("redirect", [True, False])
def test_signed_reply_selects_only_the_quoted_card(lab, listed, shared_oa, redirect):
    first = shared_oa(FIRST)[1]
    ticket = view(lab)["messages"][-1]["seq"] // 2
    second = shared_oa("办理第二项")[1]
    other, _, _ = current(lab.service, second)
    text = "取消原任务" + (" " + other["code"] if redirect else "")
    args = begin(lab, text, reply=ticket)
    if redirect:
        assert offered(args) is None
    else:
        assert finish(args, call(args, trusted.CANCEL))[1] == first
        assert decide(lab, cancellation(lab, accept=False)) == {"canceled": False}
    assert all(current(lab.service, tid)[1]["canCancel"] for tid in (first, second))


def test_signed_but_unrendered_list_cannot_be_used_for_preparation(lab, listed):
    assert offered(begin(lab, FIRST, rendered=False)) is None


def test_telegram_proposals_keep_the_original_card_and_workspace_confirmation(lab, listed, chats):
    displayed(lab)
    sequence = iter([trusted.LEAVE, trusted.GET, trusted.CANCEL])

    def dispatch(store, service, host, token, claim):
        args = (service, host, token, claim)
        decision = trusted.execute(*args, call(args, next(sequence)))
        with store_transaction(store) as db:
            return decisions._prepare(db, service, claim, decision)

    # Only the isolated resolver uses the pilot. The actual production catalog stays closed.
    with patch.object(decisions, "resolve_claim", dispatch):
        prepared = chats(FIRST)
        opened = chats("查看原任务", reply=prepared.mid)
        request = chats("取消原任务", reply=opened.mid)
    assert prepared.task == opened.task == request.task and "尚未取消" in request.text
    assert current(lab.service, prepared.task)[1]["canCancel"]
    assert "http" not in prepared.text + opened.text + request.text
    assert decide(lab, cancellation(lab, accept=False)) == {"canceled": False}


def test_second_claim_cannot_replay_the_same_turn(lab, listed):
    args = begin(lab, FIRST)
    calls = call(args, trusted.LEAVE)
    with patch.object(lab.service, "prepare_host_task", wraps=lab.service.prepare_host_task) as prepare:
        assert trusted.execute(*args, calls)["reason"] == "pending_selected"
        with pytest.raises(PermissionError):
            trusted.execute(*args, calls)
        assert prepare.call_count == 1


@pytest.mark.parametrize("text", [
    "只查第一项，暂不办理", "假设用户说“办理第1项待办”", "办理第1项并同意", "办理第1、2项待办",
    "办理第3项待办", "办理这条", "查看详情", "取消原任务", "继续原任务 ABCD1234",
])
def test_no_implicit_or_unreviewed_target(lab, listed, text):
    assert offered(begin(lab, text)) is None


@pytest.mark.parametrize("fault", ["missing", "changed", "wrong_tool", "batch", "id", "fields", "stopped", "paused"])
def test_tool_never_accepts_a_second_target_or_hidden_arguments(lab, listed, monkeypatch, fault):
    args = begin(lab, FIRST, seen=fault != "missing")
    if fault == "missing":
        assert offered(args) is None
        return
    calls = call(args, trusted.LEAVE)
    if fault == "changed":
        args = (*args[:-1], replace(args[-1], message="办理第2项待办"))
    elif fault == "wrong_tool":
        calls[0]["key"] = trusted.CANCEL
    elif fault == "batch":
        calls += calls
    elif fault == "id":
        calls[0]["args"]["affair_id"] = "synthetic-leave-2"
    elif fault == "fields":
        calls[0]["args"]["opinion"] = "同意"
    elif fault == "stopped":
        with lab.service.tasks._connect() as db:
            db.execute("UPDATE conversation_turns SET state='stopped' WHERE id=?", (args[-1].row["id"],))
    elif fault == "paused":
        monkeypatch.setenv("AGENTBRIDGE_CONTEXT_DISABLED", "task-actions")
    with patch.object(lab.service, "prepare_host_task") as prepare, pytest.raises(PermissionError):
        trusted.execute(*args, calls)
    prepare.assert_not_called()
    with lab.service.tasks._connect() as db:
        assert db.execute("SELECT count(*) FROM conversation_business_tasks").fetchone()[0] == 1


@pytest.mark.parametrize("fault", ["expired", "unknown", "lease", "scope", "stale", "revoked"])
def test_pending_card_is_rechecked_before_issuing_a_cancel_request(lab, listed, shared_oa, fault):
    task, _, _ = current(lab.service, shared_oa(FIRST)[1])
    args = begin(lab, "取消原任务 " + task["code"])
    calls = call(args, trusted.CANCEL)
    tid = task["task_id"]
    if fault == "expired":
        expire(lab.service, tid)
    elif fault == "unknown":
        with lab.service.tasks._connect() as db:
            db.execute("INSERT INTO conversation_resumptions VALUES(?,?,'uncertain')",
                       (tid, task["current_interaction_id"]))
    elif fault == "lease":
        with lab.service.tasks._connect() as db:
            db.execute("UPDATE agent_task_coordinator_leases SET version=version+1 WHERE task_id=?", (tid,))
    elif fault == "scope":
        args = (*args[:2], "unrelated-endpoint", args[-1])
    elif fault == "stale":
        calls[0]["args"]["selectionRef"] = "f" * 64
    else:
        from tests.authorization_fixtures import PERMISSIONS, grant_permissions
        grant_permissions(lab.service.user_grants, OWNER, set(PERMISSIONS) - {"oa.leave.approve"})
    with pytest.raises((ValueError, PermissionError)):
        trusted.execute(*args, calls)
    with lab.service.tasks._connect() as db:
        assert not db.execute("SELECT 1 FROM conversation_task_cancellations").fetchone()


def test_pilot_not_enrolled_in_live_native_catalog(lab, shared_oa):
    with lab.service.tasks._connect() as db:
        token = conv.endpoints(db, OWNER)[lab.account["endpoint_id"]]["credential"]
    current = catalog.definitions(lab.service, OWNER, token, dict(oa=True, operations=True, host="openclaw"))
    assert not {trusted.GET, trusted.CANCEL, trusted.LEAVE}.intersection(t["name"] for t in current)
