"""Evidence-only notes on one already presented approval, without opening or editing a draft."""
from copy import deepcopy
import json
from uuid import uuid4
import pytest

from agentbridge.core import conversation_opinion_facts as facts
from agentbridge.core import conversation_tool_catalog as catalog, conversation_tools as tools
from agentbridge.core import conversation_turns as turns, conversation_decisions as decisions
from agentbridge.core import conversations, conversation_heads
from agentbridge.core.store_transactions import store_transaction
from tests import test_conversation_opinions as prior
from tests.test_conversation_opinion_text import cases
from tests.test_native_tool_protocol import ROUTE, Host

lab = prior.lab
shared_oa = prior.shared_oa
editor = prior.editor


def test_projection_exposes_decimal_disagreement_as_an_observation(cases):
    profile, source = cases["business_settlement"]
    review = deepcopy(source)
    before = facts.projection(profile, review)
    assert before["expense"]["totalMinusSubtotal"] == "0.00"
    for field in review["fields"]:
        if field["label"] == "应付金额合计":
            field["value"] = "154.99"
    after = facts.projection(profile, review)
    assert after["expense"]["totalMinusSubtotal"] == "-0.01"
    assert after["expense"]["subtotal"] == "155.00"
    assert "明细" in after["conflict"] and "facts" not in after


@pytest.mark.parametrize("multiple", [False, True])
def test_read_original_cards_and_recheck_manual_edits(lab, shared_oa, editor, monkeypatch, multiple):
    app, task, sid = editor
    owner, service, eid = prior.cases.OWNER, lab.service, lab.account["endpoint_id"]
    page = app.open(sid)
    prior.save_page(app, sid, page, "保留本人的个人意见")
    saved = app.open(sid)
    with service.tasks._connect() as db:
        routes = conversations.endpoints(db, owner)
    token = routes[eid]["credential"]
    client = Host((service, lab.cid, eid, "web", lab.host, token), monkeypatch)
    config = dict(client.rule, oa=True, autonomy=True, subject=owner)
    monkeypatch.setenv(catalog.ROUTES, json.dumps([config]))
    message = "看原核对卡的材料，拟两句审批意见，指出金额疑点。"
    if multiple:
        lab.oa.add_affair("synthetic-second-opinion", profile="missed_punch")
        shared_oa(prior.cases.QUERY)
        answer, second = shared_oa("办理最近清单第四条")
        assert second and second != task["task_id"] and "尚未提交" in answer, answer
        message = "对比最近两张原核对卡的材料，逐单拟写意见，只给建议，不建卡，不提交。"
    run = uuid4().hex
    with store_transaction(service.tasks) as db:
        conversation_heads.activate(db, owner, routes)
        view = conversations.view(db, owner, routes, service=service)
        tid = turns._enqueue(db, owner, lab.cid, routes, eid, run, turns._hash(message), message,
                             context=view.get("context"))
        row = db.execute("SELECT * FROM conversation_turns WHERE id=?", (tid,)).fetchone()
        claim = decisions.claim(db, row, run, message, tool_request=(1, ROUTE))
    client.reply = decisions.resolve_claim(service.workspace, service, lab.host, token, claim)
    assert "toolSession" in client.reply
    client.attempt = 0

    def operate(action, **data):
        with store_transaction(service.tasks) as db:
            row = db.execute("SELECT * FROM conversation_turns WHERE id=?", (tid,)).fetchone()
            result = turns._operate(db, row, action, dict(data, runId=run), service, lab.host, token)
        if isinstance(result, tools.Claim):
            return tools.resolve(service.workspace, service, lab.host, token, result)
        return result

    client.op = operate
    result, = client.call(("search_context", dict(kind="approval")))
    assert result["status"] == "succeeded", result
    assert len(result["result"]["items"]) == (2 if multiple else 1)
    for observation in result["result"]["items"]:
        assert "补签" in observation["summary"] and "未读取附件" in observation["basis"]
    assert "保留本人的个人意见" not in json.dumps(result, ensure_ascii=False)
    presentation = service.field_submissions.create_presentation(
        sid, user_subject=owner, endpoint_id=eid)["presentation_id"]
    page = app.open(sid, presentation_id=presentation)
    assert page["state"]["values"] == saved["state"]["values"]
    with service.tasks._connect() as db:
        row = db.execute("SELECT * FROM conversation_turns WHERE id=?", (tid,)).fetchone()
        assert decisions.permitted(db, service, row)
    app.save(sid, presentation_id=presentation, csrf_cookie=page["csrfToken"], csrf_token=page["csrfToken"],
             expected_revision=page["state"]["revision"], values={"opinion": "本人的修改仍保留"})
    with service.tasks._connect() as db:
        assert not decisions.permitted(db, service, row)
