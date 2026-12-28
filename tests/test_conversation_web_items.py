"""Every control requires its own current signed rendering on the authenticated page."""
import json
from uuid import uuid4

import pytest

from agentbridge.core import conversation_tool_authoring as drafts, conversation_tool_catalog as catalog
from agentbridge.core import conversation_tool_prepare as forms
from agentbridge.workspace.stores import WorkspaceConflictError
from tests.support.web_items import _workspace, present, post
from tests.test_native_authoring import OWNER, PROPOSAL, client
from tests.test_native_cross_endpoint import _checked, _finish
from tests.test_native_form_proposals import SLOT, OWNER as OA_OWNER, lab, open_proposals, shared_oa, start, ephemeral_key


def test_signed_item_order_version_and_render_before_consuming(client, monkeypatch):
    service = client.service
    monkeypatch.setenv(catalog.ROUTES, json.dumps([dict(client.rule, autonomy=True)]))
    client.open("拟两份助手草稿")
    for name in ("汇总演练", "汇总复核"):
        request, = client.call((drafts.SAVE, dict(proposal=dict(PROPOSAL, name=name))))
        assert request["status"] == "confirmation_required"
    client.finish("请逐项核对。")
    page = _workspace(service, OWNER)
    view = page["context"]
    ticket, _ = view["seen"][-1]
    pair = view["items"]
    assert len(pair) == 2 and pair[0][2] < pair[1][2]
    render = dict(page=uuid4().hex, sequence=1, visible=[ticket])
    for changed in (pair[::-1], pair[:1], pair * 2, [pair[0], [*pair[1][:3], 2, pair[1][4]]]):
        with pytest.raises(WorkspaceConflictError):
            _workspace(service, OWNER, dict(action="present", expectedRevision=page["revision"],
                                           context=view, render=dict(render, items=changed)))
    assert not client.rows("SELECT 1 FROM conversation_item_receipts WHERE state='presented'")
    (_, first), (_, second) = present(service, OWNER)
    for wrong in (dict(context=view), dict(actionId=second["actionId"]), dict(proof=second["proof"]),
                  dict(expectedRevision=0), dict(position=second["position"]), dict(revision=2),
                  dict(context=dict(first["context"], sequence=2)), dict(decision="yes"),
                  dict(args={"proposal": {"name": "替换"}})):
        with pytest.raises(WorkspaceConflictError):
            post(service, OWNER, dict(first, decision="confirm") | wrong)
    assert not client.rows("SELECT 1 FROM conversation_effects")
    assert post(service, OWNER, first, decision="reject")["state"] == "rejected"
    with pytest.raises(WorkspaceConflictError):
        post(service, OWNER, first, decision="confirm")
    calls = []

    def ambiguous(*args, **kwargs):
        calls.append(1)
        raise TimeoutError

    monkeypatch.setattr(catalog, "execute", ambiguous)
    assert post(service, OWNER, second, decision="confirm")["state"] == "unknown"
    with pytest.raises(WorkspaceConflictError):
        post(service, OWNER, second, decision="confirm")
    assert calls == [1]
    assert client.rows("SELECT state FROM conversation_effects") == [{"state": "unknown"}]


def test_two_web_cards_replay_open_and_cancel_one_only(lab, open_proposals):
    service = lab.service
    op, view = open_proposals("准备两张会议核对卡")
    calls = [dict(key=forms.KEYS[forms.MEETING], nativeId=uuid4().hex, callId=uuid4().hex,
                  args=dict(mode="prepare", subject=name, **SLOT)) for name in ("周会", "月会")]
    batch = dict(**_checked(op, view), batchId=uuid4().hex, calls=calls)
    reply = op("toolStep", **batch)
    assert reply == op("toolStep", **batch)
    results = reply["toolSession"]["groups"][-1]["results"]
    assert all(json.loads(r["content"])["status"] == "succeeded" for r in results)
    _finish(op, reply, "请分别核对两张卡片。")
    (a, first), (b, second) = present(service, OA_OWNER)
    assert a["task"]["code"] != b["task"]["code"]
    assert a["task"]["canCancel"] and b["task"]["canCancel"]
    assert post(service, OA_OWNER, first, action="openCard")["url"]
    assert post(service, OA_OWNER, first, action="cancelItem", decision="confirm")["canceled"]
    for action in ("openCard", "cancelItem"):
        with pytest.raises(WorkspaceConflictError):
            post(service, OA_OWNER, first, action=action, decision="confirm")
    assert post(service, OA_OWNER, second, action="openCard")["url"]
    (closed, _), (other, _) = present(service, OA_OWNER)
    assert closed["task"]["status"] == "canceled" and other["task"]["canCancel"]
    assert other["revision"] == b["revision"]
    with service.tasks._connect() as db:
        effect, = db.execute("SELECT action_id, kind, state FROM conversation_effects")
        assert tuple(effect) == (a["actionId"], "agentbridge_task_cancel", "completed")


def test_confirmation_cannot_switch_browser_page_or_login(client):
    from agentbridge.core import conversations

    client.open("准备助手草稿")
    client.call((drafts.SAVE, dict(proposal=PROPOSAL)))
    client.finish("请核对后确认。")
    store = client.store
    account = client.rows("SELECT account_id,user_subject FROM workspace_accounts WHERE state='active'")[0]
    account["session_id"] = store.create_session(account["account_id"])["session_id"]

    def request(surface, op, **kw):
        return conversations.workspace(store, account, dict(webPage=surface, action=op, **kw), service=client.service)

    one, two = uuid4().hex, uuid4().hex
    page = request(one, "page", headProtocol=1)
    request(two, "page", headProtocol=1)
    view = page["context"]
    ticket, aid, position, revision, proof = view["items"][0]
    ack = request(one, "present", context=view, expectedRevision=page["revision"],
                  render=dict(page=uuid4().hex, sequence=1, visible=[ticket], items=view["items"]))
    fields = dict(context=ack["rendered"], conversationId=page["activeId"], expectedRevision=page["revision"],
                  actionId=aid, ticket=ticket, position=position, revision=revision, proof=proof, decision="confirm")
    with pytest.raises(WorkspaceConflictError):
        request(two, "decideAction", **fields)
    account["session_id"] = store.create_session(account["account_id"])["session_id"]
    with pytest.raises(WorkspaceConflictError):
        request(one, "decideAction", **fields)
    assert not client.rows("SELECT 1 FROM conversation_effects")


def test_item_transition_on_same_page_preserves_answer_rendering(client):
    import time
    from agentbridge.core import conversation_web_views

    client.open("请准备助手草稿")
    client.call((drafts.SAVE, dict(proposal=PROPOSAL)))
    client.finish("待本人确认。")
    (_, fields), = present(client.service, OWNER)
    post(client.service, OWNER, fields, decision="reject")
    page = _workspace(client.service, OWNER)
    revision = page["revision"]
    ticket = fields["ticket"]
    ack = _workspace(client.service, OWNER, dict(action="present", expectedRevision=revision, context=page["context"],
        render=dict(page=fields["context"]["page"], sequence=2, visible=[ticket], items=page["context"]["items"])))
    assert ack["rendered"]["viewId"] != fields["context"]["viewId"]
    with client.store._connect() as db:
        row = dict(subject=OWNER, epoch=page["epoch"], conversation=page["activeId"],
                   cursor_revision=revision, created=time.time())
        options = {}
        conversation_web_views.capture(db, row, ack["rendered"], options)
        assert options["webRendered"] == [ticket]


def test_many_actions_page_at_complete_turn_boundaries_within_workspace_post_limit(client):
    from agentbridge.core import conversation_actions, conversations
    from agentbridge.core.store_transactions import store_transaction
    from agentbridge.workspace.server import MAX_BODY_BYTES

    with store_transaction(client.store) as db:
        cursor = conversations.cursor(db, OWNER)
        epoch = db.execute("SELECT epoch FROM conversations WHERE id=?", (client.cid,)).fetchone()[0]
        for _ in range(100):
            turn = uuid4().hex
            db.execute("""INSERT INTO conversation_turns(id,subject,conversation,epoch,endpoint,channel,instance,
                host,request_key,input_hash,prompt,answer,state,cursor_revision,created,deadline)
                VALUES(?,?,?,?,?,'web','openclaw-default','openclaw',?,?,'问题','回答','answered',?,1,2)""",
                (turn, OWNER, client.cid, epoch, client.eid, turn, turn, cursor["revision"]))
            for index in range(6):
                call = uuid4().hex
                db.execute("""INSERT INTO conversation_tool_calls VALUES(?,1,?,?,?,?,'tool','done',?)""",
                           (turn, index, call, call, call, call))
                conversation_actions._new(db, {"id": turn}, call, "notice", "completed", call)
    page = _workspace(client.service, OWNER)
    tickets = []
    while True:
        context = page["context"]
        rendered = [ticket for ticket, _ in context["seen"]]
        assert len(context["items"]) == len(rendered) * 6
        render = dict(page=uuid4().hex, sequence=1, visible=rendered, items=context["items"])
        body = dict(action="present", expectedRevision=page["revision"], context=context, render=render)
        size = len(json.dumps(body, separators=(",", ":")).encode())
        assert size < MAX_BODY_BYTES
        assert _workspace(client.service, OWNER, body)["recorded"]
        tickets.extend(rendered)
        if not page.get("earlier"):
            break
        page = _workspace(client.service, OWNER, dict(action="history", expectedRevision=page["revision"],
                          conversationId=client.cid, before=page["earlier"]))
    assert len(set(tickets)) == len(tickets) == 100
