"""Queue barriers, stale web views and authenticated cross-surface receipts, local OA only."""

from uuid import uuid4

import pytest

from agentbridge.core import conversation_decisions as decisions
from agentbridge.core import conversation_turns as turns
from agentbridge.core import conversations
from agentbridge.core.conversation_followups import OPINION_SAVED
from agentbridge.core.store_transactions import store_transaction
from tests import test_conversation_opinions as cases
from tests.test_conversation_lifecycle import current

lab = cases.lab
shared_oa = cases.shared_oa
editor = cases.editor
OWNER = cases.cases.OWNER


def queued(lab, text, **options):
    eid = lab.account["endpoint_id"]
    with store_transaction(lab.service.tasks) as db:
        routes = conversations.endpoints(db, OWNER)
        if "context" not in options:
            options["context"] = conversations.view(db, OWNER, routes, service=lab.service)["context"]
        turn = turns._enqueue(
            db, OWNER, lab.cid, routes, eid, uuid4().hex, turns._hash(text), text, **options
        )
    return turn


def run(lab, tid, *, wait=False):
    service = lab.service
    with store_transaction(service.tasks) as db:
        row = db.execute("SELECT * FROM conversation_turns WHERE id=?", (tid,)).fetchone()
        data = {"message": row["prompt"], "skillProtocol": 1, "hasExtras": False}
        claim = turns._open(db, row, data, tid, service)
        if wait:
            assert claim == {"mode": "wait"}
            return
        credential = conversations.endpoints(db, OWNER)[row["endpoint"]]["credential"]
    result = decisions.resolve_claim(service.workspace, service, lab.host, credential, claim)
    assert result["mode"] == "shared" and not result["history"] and "skillSystem" not in result
    answer = result["directReply"]
    with store_transaction(service.tasks) as db:
        row = db.execute("SELECT * FROM conversation_turns WHERE id=?", (tid,)).fetchone()
        assert turns._operate(db, row, "finish", {**result, "runId": tid, "answer": answer}, service)[
            "allowed"
        ]
        task = db.execute("SELECT task_id FROM conversation_task_turns WHERE turn=?", (tid,)).fetchone()
    return answer, task and task[0]


def view(lab):
    with lab.service.tasks._connect() as db:
        routes = conversations.endpoints(db, OWNER)
        for r in routes.values():
            r.update(label="Test")
        return conversations.view(db, OWNER, routes, service=lab.service)


@pytest.mark.parametrize("explicit", [False, True])
def test_pending_b_cannot_steal_a_at_queue_head(editor, lab, explicit):
    app, a, sid = editor
    b = queued(lab, "办理第一条")
    follow = queued(lab, "帮我拟一个审批意见" + (" " + a["code"] if explicit else ""))
    run(lab, follow, wait=True)
    _, other = run(lab, b)
    sid_b = current(lab.service, other)[2]
    before_b = app.open(sid_b)["state"]
    answer, origin = run(lab, follow)
    after_b = app.open(sid_b)["state"]
    assert (after_b["values"], after_b["revision"]) == (before_b["values"], before_b["revision"])
    assert origin == a["task_id"] and answer.startswith(OPINION_SAVED)
    assert app.open(sid)["state"]["values"]["opinion"]


def test_tab_still_displaying_a_does_not_change_b(editor, lab, shared_oa):
    app, a, sid = editor
    old = view(lab)
    _, other = shared_oa("办理第一条")
    assert view(lab)["revision"] == old["revision"]
    sid_b = current(lab.service, other)[2]
    options = {"context": old["context"]}
    answer, origin = run(lab, queued(lab, "帮我拟一个审批意见", **options))
    assert app.open(sid_b)["state"]["values"] == {"opinion": ""}
    assert origin == a["task_id"] and answer.startswith(OPINION_SAVED)
    assert app.open(sid)["state"]["values"]["opinion"]


def test_selection_is_bound_to_view_and_cannot_redirect_an_explicit_code(editor, lab, shared_oa):
    from agentbridge.workspace.stores import WorkspaceConflictError

    app, a, sid = editor
    _, other = shared_oa("办理第一条")
    task_b, _, sid_b = current(lab.service, other)
    state = view(lab)
    ref = next(
        r["seq"] // 2
        for r in state["messages"]
        if r["role"] == "assistant" and r["task"]["taskId"] == a["task_id"]
    )
    selected = dict(state["context"], focus=ref)
    for invalid in (dict(selected, seen=[]), dict(selected, focus=999999), dict(selected, viewId="fake")):
        with pytest.raises(WorkspaceConflictError):
            queued(lab, "帮我拟一个审批意见", context=invalid)
    answer, origin = run(lab, queued(lab, "帮我拟一个审批意见 " + task_b["code"], context=selected))
    assert origin is None and not answer.startswith(OPINION_SAVED)
    assert all(app.open(i)["state"]["values"] == {"opinion": ""} for i in (sid, sid_b))
    answer, origin = run(lab, queued(lab, "帮我拟一个审批意见", context=selected))
    assert origin == a["task_id"] and answer.startswith(OPINION_SAVED)


def test_late_rewrite_cannot_overwrite_a_newer_generated_revision(editor, lab, shared_oa):
    app, _, sid = editor
    shared_oa("帮我拟一个审批意见")
    before = view(lab)
    shared_oa("改得简短一点")
    saved = app.open(sid)["state"]
    answer, origin = run(lab, queued(lab, "改得正式一点", context=before["context"]))
    assert "未覆盖" in answer and origin is None
    assert app.open(sid)["state"]["values"] == saved["values"]
    assert app.open(sid)["state"]["revision"] == saved["revision"]


def test_unknown_web_view_cannot_infer_original_task(editor, lab):
    app, _, sid = editor
    text, origin = run(lab, queued(lab, "帮我拟一个审批意见", context=None))
    assert not origin and OPINION_SAVED not in text
    assert app.open(sid)["state"]["values"] == {"opinion": ""}
def test_ordinal_return_finds_original_without_creating_or_editing_other_task(editor, shared_oa, lab):
    app, a, sid = editor
    shared_oa("帮我拟一个审批意见")
    saved = app.open(sid)["state"]
    _, other = shared_oa("办理第一条")
    sid_b = current(lab.service, other)[2]
    before = len(lab.service.tasks.list_tasks(user_subject=OWNER))
    missing, tid = shared_oa("回到第二条")
    assert not tid and "未发起新办理" in missing
    answer, origin = shared_oa("回到刚才第三条，把审批意见改短一点")
    assert origin == a["task_id"] and answer.startswith(OPINION_SAVED)
    assert len(app.open(sid)["state"]["values"]["opinion"]) < len(saved["values"]["opinion"])
    assert app.open(sid_b)["state"]["values"] == {"opinion": ""}
    assert len(lab.service.tasks.list_tasks(user_subject=OWNER)) == before
    assert not shared_oa("回到第三条，并授权提交")[1]
    shared_oa(cases.cases.QUERY)
    ambiguous, tid = shared_oa("回到第三条")
    assert not tid and "多份" in ambiguous
