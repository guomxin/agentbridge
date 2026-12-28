"""Original private receipts, independent controlled actions and a late workbench decision."""
import json
import time
from uuid import uuid4

import pytest

from agentbridge.core import conversation_heads as heads, conversations as conv
from agentbridge.core import conversation_tool_prepare as forms, conversation_tool_catalog as catalog
from agentbridge.core import conversation_turns as turns, telegram_notification_delivery as delivery
from agentbridge.core.store_transactions import store_transaction
from tests.test_conversation_cards import chats, paired
from tests.test_native_trusted_routes import OWNER, ROUTE, ephemeral_key, lab, shared_oa
from tests.test_native_cross_endpoint import _checked, _hash
from tests.test_native_form_proposals import SLOT, _request


@pytest.fixture
def private(lab, paired, monkeypatch, ephemeral_key):
    rule = dict(ROUTE, host=lab.host["agentHost"], instance=lab.host["hostInstanceId"],
                version=lab.host["hostVersion"], channel="telegram", subject=OWNER, trustedPrepare=True,
                trustedCards=True, oa=True, smartlight=True, autonomy=True, links=True)
    monkeypatch.setenv(catalog.ROUTES, json.dumps([rule]))
    service = lab.service
    with store_transaction(service.tasks) as db:
        routes = conv.endpoints(db, OWNER)
        heads.activate(db, OWNER, routes)
        route = next(r for r in routes.values() if r.get("routeRef") == "one")
    scope = dict(endpointKey=route["key"], routeRef="one", requestKey="tg:one:501:100")

    def op(action, **data):
        return turns.host_call(service.workspace, OWNER, route["credential"], lab.host, action,
                               {**scope, **data}, service=service)

    def ack(item, **fields):
        return delivery.handle(service, subject=OWNER, host="openclaw", instance="openclaw-gateway",
            token_id=route["credential"], endpoint_key=route["key"], pairing_ref=item["pairingRef"],
            delivery_id=item["deliveryId"], attempt_count=item["attemptCount"], action="ack", **fields)["recorded"]

    text = "请按两个主题拟稿，另查会议室。"
    assert op("receive", kind="text", headProtocol=1, inputHash=_hash(text), receivedAt=int(time.time()) + 2)["mode"] == "shared"
    scope["runId"] = uuid4().hex
    view = op("open", message=text, skillProtocol=1, hasExtras=False, toolProtocol=1, toolRoute=ROUTE)
    assert view["mode"] == "shared"
    return op, view, ack


def test_complete_receipt_unlocks_each_wait_once(lab, paired, private):
    claim, handle, _ = paired
    op, view, ack = private
    for subject in ["第一次", "第二次"]:
        data = _request(op, view, forms.KEYS[forms.MEETING], mode="prepare", subject=subject, **SLOT)
        view = op("toolStep", **data)
        assert view["mode"] == "continue" and view == op("toolStep", **data)
        result, = view["toolSession"]["groups"][-1]["results"]
        assert set(result) == {"nativeId", "content"}
        assert json.loads(result["content"])["result"] == dict(cardPrepared=True, submitted=False)
        assert not claim()
    view = op("toolStep", **_request(op, view, catalog.PROFILE))
    assert view["mode"] == "continue"
    answer = "&" * 699 + "1234😀<>"
    assert op("finish", **_checked(op, view), answer=answer)["allowed"]
    assert not claim()
    proof = dict(answerHash=_hash(answer), presentationVersion=3)
    assert not op("deliver", **proof, partCount=2)["allowed"]
    assert not op("deliver", answerHash=_hash(answer), presentationVersion=2, partCount=1)["allowed"]
    assert op("deliver", **proof) == dict(allowed=True, presentationVersion=3, partCount=2,
                                         displayHash=_hash(answer), tails=[])
    receipt = dict(**proof, displayHash=_hash(answer), partCount=2)
    assert op("present", **receipt, complete=False, deliveryState="partial", messageIds=[101])["recorded"]
    for ids in ([101], [103, 101], [101, 101], [102, 103]):
        assert not op("present", **receipt, complete=True, messageIds=ids)["allowed"]
    with lab.service.tasks._connect() as db:
        assert not db.execute("SELECT 1 FROM telegram_notification_deliveries").fetchone()
        for table in ("conversation_task_turns", "conversation_task_views"):
            assert not db.execute("SELECT 1 FROM " + table).fetchone()
    for _ in range(2):
        assert op("present", **receipt, complete=True, messageIds=[101, 103])["allowed"]
    first, second = claim()
    assert first["sourceTaskId"] != second["sourceTaskId"]
    assert all(i["sourceTaskId"] not in str(view) for i in (first, second))
    for item in (second, first):
        assert handle(item, "issue")["available"]
        assert handle(item, "begin")["allowed"]
        assert not handle(item, "begin")["allowed"]
    assert not ack(second, outcome="sent", receipt=103)
    assert ack(second, outcome="sent", receipt=105)
    assert ack(second, outcome="sent", receipt=105)
    assert not ack(first, outcome="sent", receipt=105)
    assert ack(first, outcome="delivery_unknown")
    assert not claim()
    assert op("present", **receipt, complete=True, messageIds=[101, 103])["allowed"]
    assert not claim()
    with lab.service.tasks._connect() as db:
        rows = db.execute("""SELECT r.state,r.message_id,d.task_id FROM conversation_item_receipts r
            JOIN telegram_notification_deliveries d USING(delivery_id)""").fetchall()
        assert {tuple(r) for r in rows} == {("unknown", None, first["sourceTaskId"]),
                                           ("presented", 105, second["sourceTaskId"])}
    assert ack(first, outcome="sent", receipt=104)
    assert not claim()


@pytest.mark.parametrize("early", [False, True])
def test_tail_does_not_forge_login_or_replace_a_later_authorized_card(lab, paired, private, monkeypatch, early):
    from agentbridge.adapters import seeyon_leave as leave
    from agentbridge.core import conversation_tool_proposal as proposals
    from tests.support.web_items import present, post

    claim, _, _ = paired
    op, view, _ = private
    original = lab.service.invoke

    def invoke(**kwargs):
        if kwargs["capability_name"] == "oa.template.list":
            return dict(status="succeeded", result=dict(items=[dict(template_id=leave.LEAVE_TEMPLATE_ID,
                title=leave.LEAVE_TEMPLATE_TITLE, form_app_id=leave.LEAVE_FORM_APP_ID)]))
        return original(**kwargs)

    monkeypatch.setattr(lab.service, "invoke", invoke)
    view = op("toolStep", **_request(op, view, forms.KEYS[proposals.LEAVE], mode="prepare", leave_type="事假"))
    assert view["mode"] == "continue"
    with monkeypatch.context() as patch:
        patch.setattr(catalog, "execute", lambda *a, **k: {"status": "login_required"})
        view = op("toolStep", **_request(op, view, catalog.PROFILE))
        assert view["mode"] == "continue"
    answer = "请核对下一步。"
    assert op("finish", **_checked(op, view), answer=answer)["allowed"]
    proof = dict(answerHash=_hash(answer), presentationVersion=3)
    response = op("deliver", **proof)
    confirm, login = response["tails"]
    assert "工作台" in confirm and "登录" in login and "http" not in str(response)
    shown = dict(**proof, complete=True, messageIds=[101], partCount=1, displayHash=_hash(
        "\n\n".join([answer, confirm, login])))
    if not early:
        assert op("present", **shown)["allowed"]
    assert not claim()
    with lab.service.workspace._connect() as db:
        assert not db.execute("SELECT 1 FROM conversation_business_tasks").fetchone()
        state = "pending" if early else "presented"
        assert [tuple(r) for r in db.execute("""SELECT kind,state,message_id FROM conversation_item_receipts
            ORDER BY position""")] == [("confirm", state, None), ("login", state, None)]
    (_, body), _ = present(lab.service, OWNER)
    decision = post(lab.service, OWNER, body, decision="confirm")
    assert decision["state"] == "completed"
    if early:
        assert not claim()
    assert op("deliver", **proof) == response
    assert op("present", **shown)["allowed"]
    item, = claim()
    assert item["notificationKind"] == "trusted_interaction"
    assert not claim()


def test_original_telegram_card_can_be_consumed_exactly_once(lab, paired, private):
    from agentbridge.core import conversation_execution as execution, conversation_tool_proposal as proposals
    from tests.test_conversation_controlled_actions import decide, effects

    claim, handle, _ = paired
    op, view, ack = private
    lab.smartlight.add_alarm("a123")
    view = op("toolStep", **_request(op, view, forms.KEYS[proposals.REMARK], mode="prepare",
                                    alarm_id="a123", remark="合成备注"))
    answer = "请核对告警备注。"
    assert op("finish", **_checked(op, view), answer=answer)["allowed"]
    proof = dict(answerHash=_hash(answer), presentationVersion=3)
    assert op("deliver", **proof)["tails"] == []
    assert op("present", **proof, complete=True, messageIds=[101], displayHash=_hash(answer), partCount=1)["allowed"]
    item, = claim()
    issued = handle(item, "issue")
    assert issued["available"] and handle(item, "begin")["allowed"]
    assert ack(item, outcome="sent", receipt=102)
    with lab.service.tasks._connect() as db:
        source = db.execute("""SELECT i.resource_id FROM interactions i JOIN conversation_actions a
            USING(interaction_id) WHERE a.task_id=?""", (item["sourceTaskId"],)).fetchone()
    pid = issued["interaction"]["presentation"]["presentationId"]
    aid = decide(lab.service, dict(input_id=source[0]), pid)
    assert effects(lab) == 0
    for _ in range(2):
        execution.cycle(lab.service)
    assert effects(lab) == 1
    assert lab.service.write_authorizations.get(aid)["state"] == "consumed"


def test_preempted_card_and_revoked_consumer_cannot_send(lab, paired, private):
    from tests.support.web_items import present, post

    claim, handle, _ = paired
    op, view, _ = private
    for subject in ("第一场", "第二场"):
        view = op("toolStep", **_request(op, view, forms.KEYS[forms.MEETING],
                                         mode="prepare", subject=subject, **SLOT))
    answer = "请分别核对。"
    assert op("finish", **_checked(op, view), answer=answer)["allowed"]
    proof = dict(answerHash=_hash(answer), presentationVersion=3)
    negotiated = op("deliver", **proof)
    (_, first), (second, _) = present(lab.service, OWNER)
    assert post(lab.service, OWNER, first, action="cancelItem", decision="confirm")["canceled"]
    assert not claim()
    assert op("present", **proof, complete=True, messageIds=[101], displayHash=negotiated["displayHash"],
              partCount=negotiated["partCount"])["allowed"]
    item, = claim()
    assert handle(item, "issue")["available"]
    with lab.service.tasks._connect() as db:
        assert db.execute("SELECT task_id FROM conversation_actions WHERE action_id=?",
                          (second["actionId"],)).fetchone()[0] == item["sourceTaskId"]
        db.execute("UPDATE telegram_notification_consumers SET pair_proof='replacement'")
    assert not handle(item, "begin")["allowed"]
    assert not claim()
