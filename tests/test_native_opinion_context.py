"""Presented approval material and explicit owner adoption into the original editor."""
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
from tests.support.web_items import present, post
from tests.test_native_trusted_routes import ephemeral_key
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


def _open(lab, monkeypatch, message, *, rendered=True):
    owner, service, eid = prior.cases.OWNER, lab.service, lab.account["endpoint_id"]
    with service.tasks._connect() as db:
        routes = conversations.endpoints(db, owner)
    token = routes[eid]["credential"]
    client = Host((service, lab.cid, eid, "web", lab.host, token), monkeypatch)
    config = dict(client.rule, oa=True, autonomy=True, subject=owner, operations=True, trustedCards=True)
    monkeypatch.setenv(catalog.ROUTES, json.dumps([config]))
    run = uuid4().hex
    with store_transaction(service.tasks) as db:
        conversation_heads.activate(db, owner, routes)
        view = conversations.view(db, owner, routes, service=service)
        if rendered:
            from agentbridge.core.conversation_web_views import presented
            assert presented(db, owner, routes, dict(expectedRevision=view["revision"], context=view["context"]))["recorded"]
        tid = turns._enqueue(db, owner, lab.cid, routes, eid, run, turns._hash(message), message,
                             context=view.get("context"))
        row = db.execute("SELECT * FROM conversation_turns WHERE id=?", (tid,)).fetchone()
        client.reply = turns._open(db, row, dict(message=message, hasExtras=False,
            skillProtocol=1, contextProtocol=1, toolProtocol=1, toolRoute=ROUTE), run, service, lab.host, token)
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
    return client, tid


@pytest.mark.parametrize("multiple", [False, True])
def test_read_original_cards_and_recheck_manual_edits(lab, shared_oa, editor, monkeypatch, multiple):
    app, task, sid = editor
    owner, service, eid = prior.cases.OWNER, lab.service, lab.account["endpoint_id"]
    page = app.open(sid)
    prior.save_page(app, sid, page, "保留本人的个人意见")
    saved = app.open(sid)
    message = "帮我起草两句话，先弄清原委。"
    if multiple:
        lab.oa.add_affair("synthetic-second-opinion", profile="missed_punch")
        shared_oa(prior.cases.QUERY)
        answer, second = shared_oa("办理最近清单第四条")
        assert second and second != task["task_id"] and "尚未提交" in answer, answer
        message = "把这两件事的分歧理一下，分别给个建议。"
    client, tid = _open(lab, monkeypatch, message)
    args = dict(kind="approval")
    if multiple:
        args["approvalCount"] = 2
    result, = client.call(("search_context", args))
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


@pytest.mark.parametrize("decision", ["confirm", "reject", "edited", "opened"])
def test_adopt_requires_owner_and_rebinds_only_the_saved_revision(lab, editor, monkeypatch, ephemeral_key, decision):
    from agentbridge.workspace.stores import WorkspaceConflictError
    from agentbridge.core.conversation_tool_operations import INTERACTION

    owner, service = prior.cases.OWNER, lab.service
    app, task, sid = editor
    client, tid = _open(lab, monkeypatch, "帮我想个提法。")
    for args in (dict(kind="approval"), dict(kind="approval", approvalCount=1)):
        read, = client.call(("search_context", args))
        assert read["status"] == "succeeded"
    listing, = client.call((INTERACTION, {}))
    entry, = listing["result"]["items"]
    opinion = "建议与现场签到记录交叉核对后再决定。"
    proposal, = client.call((INTERACTION, dict(taskRef=entry["taskRef"], action="adoptOpinion", opinion=opinion)))
    assert proposal["status"] == "confirmation_required" and not proposal["executed"], proposal
    assert task["task_id"] not in str(client.reply) and sid not in str(client.reply)
    client.finish("请核对建议。")
    (item, body), = present(service, owner)
    assert opinion in item["summary"] and task["code"] in item["summary"]
    with service.tasks._connect() as db:
        row = db.execute("SELECT * FROM conversation_turns WHERE id=?", (tid,)).fetchone()
        assert decisions.permitted(db, service, row)
        original = db.execute("SELECT sources FROM conversation_turn_contexts WHERE turn=?", (tid,)).fetchone()[0]
        assert not db.execute("SELECT 1 FROM business_drafts WHERE source_submission_id=?", (sid,)).fetchone()
    presentation = service.field_submissions.create_presentation(
        sid, user_subject=owner, endpoint_id=lab.account["endpoint_id"])["presentation_id"]

    def manual_save(page, value):
        app.save(sid, presentation_id=presentation, csrf_cookie=page["csrfToken"], csrf_token=page["csrfToken"],
                 expected_revision=page["state"]["revision"], values={"opinion": value})

    if decision == "edited":
        manual_save(app.open(sid, presentation_id=presentation), "人工改稿")
        with pytest.raises(WorkspaceConflictError):
            post(service, owner, body, decision="confirm")
        assert app.open(sid, presentation_id=presentation)["state"]["values"] == {"opinion": "人工改稿"}
        return
    if decision == "opened":
        untouched = app.open(sid, presentation_id=presentation)
        decision = "confirm"
    else:
        untouched = None
    result = post(service, owner, body, decision=decision)
    assert result["state"] == ("completed" if decision == "confirm" else "rejected"), result
    if decision == "confirm":
        assert result["result"]["result"] == {"updated": True, "submitted": False}
    if untouched:
        with pytest.raises(prior.BusinessDraftError) as stale:
            manual_save(untouched, "原页迟到的改稿")
        assert stale.value.code == "DRAFT_REVISION_CONFLICT"
    with pytest.raises(WorkspaceConflictError):
        post(service, owner, body, decision="confirm")
    with service.tasks._connect() as db:
        assert decisions.permitted(db, service, row)
        assert original == db.execute("SELECT sources FROM conversation_turn_contexts WHERE turn=?", (tid,)).fetchone()[0]
        for table in ("conversation_task_turns", "conversation_task_views"):
            assert not db.execute(f"SELECT 1 FROM {table} WHERE turn=?", (tid,)).fetchone()
        assert not db.execute("SELECT 1 FROM private_business_draft_contents").fetchone()
        assert not db.execute("SELECT 1 FROM business_draft_previews").fetchone()
    page = app.open(sid, presentation_id=presentation)
    assert page["state"]["values"] == {"opinion": opinion if decision == "confirm" else ""}
    assert page["state"]["revision"] == (2 if decision == "confirm" else 1)
    manual_save(page, page["state"]["values"]["opinion"])
    with service.tasks._connect() as db:
        assert not decisions.permitted(db, service, row)


@pytest.mark.parametrize("fault", ["unread", "unrendered", "personal", "other_card"])
def test_opinion_proposal_requires_this_original_observation(lab, shared_oa, editor, monkeypatch, ephemeral_key, fault):
    from agentbridge.core.conversation_tool_operations import INTERACTION

    app, _, sid = editor
    if fault == "personal":
        prior.save_page(app, sid, app.open(sid), "本人已改")
    if fault == "other_card":
        lab.oa.add_affair("synthetic-other-opinion", profile="missed_punch")
        shared_oa(prior.cases.QUERY)
        assert shared_oa("办理最近清单第四条")[1]
    client, tid = _open(lab, monkeypatch, "立即采纳我给的意见", rendered=fault != "unrendered")
    if fault != "unread":
        read, = client.call(("search_context", {"kind": "approval"}))
        assert read["status"] == "succeeded"
    listing, = client.call((INTERACTION, {}))
    items = listing["result"]["items"]
    assert len(items) == (2 if fault == "other_card" else 1)
    result, = client.call((INTERACTION, dict(taskRef=items[-1]["taskRef"], action="adoptOpinion", opinion="建议另核。")))
    if fault == "personal":
        assert result["code"] == "opinion_compare_only" and result["result"]["comparisonOnly"]
        assert "本人已改" not in json.dumps(result, ensure_ascii=False)
    else:
        assert result["status"] == "invalid_arguments"
    client.finish("未回填。")
    if fault == "personal":
        from agentbridge.workspace.stores import WorkspaceConflictError
        (notice, body), = present(lab.service, prior.cases.OWNER)
        assert notice["kind"] == "notice" and "仅供对照" in notice["summary"] and "建议另核。" in notice["summary"]
        assert "本人已改" not in notice["summary"]
        with pytest.raises(WorkspaceConflictError):
            post(lab.service, prior.cases.OWNER, body, decision="confirm")
    with lab.service.tasks._connect() as db:
        assert not db.execute("SELECT 1 FROM conversation_actions WHERE turn=? AND kind!='notice'", (tid,)).fetchone()
        draft = db.execute("SELECT values_json FROM business_drafts WHERE source_submission_id=?", (sid,)).fetchone()
        if fault == "personal":
            assert json.loads(draft[0]) == {"opinion": "本人已改"}
        else:
            assert not draft


def test_choose_visible_approvals_out_of_order_and_adopt_only_the_observed_card(
        lab, shared_oa, editor, monkeypatch, ephemeral_key):
    from agentbridge.core.conversation_tool_operations import INTERACTION
    app, task, sid = editor
    for i in range(2):
        lab.oa.add_affair("synthetic-approval-" + str(i), profile="missed_punch")
        shared_oa(prior.cases.QUERY)
        assert shared_oa("办理最近清单第" + str(i + 4) + "条")[1]
    client, _ = _open(lab, monkeypatch, "把其中两份的材料对照看看。")
    from agentbridge.core import conversation_tool_operations
    monkeypatch.setattr(conversation_tool_operations, "_INTERACTION_PAGE", 2)
    listing, = client.call((INTERACTION, {}))
    last, middle = [v["taskRef"] for v in listing["result"]["items"]]
    offset = listing["result"]["nextOffset"]
    page, = client.call((INTERACTION, dict(offset=offset)))
    first, = [v["taskRef"] for v in page["result"]["items"]]
    assert "nextOffset" not in page["result"]
    read, = client.call(("search_context", dict(kind="approval", approvalRefs=[last, first])))
    assert [v["taskRef"] for v in read["result"]["items"]] == [last, first]
    assert sid not in str(read) and task["task_id"] not in str(read)
    opinion = "建议补充核实。"
    for ref, status in ((middle, "invalid_arguments"), (first, "confirmation_required"), (last, "confirmation_required")):
        result, = client.call((INTERACTION, dict(taskRef=ref, action="adoptOpinion", opinion=opinion)))
        assert result["status"] == status, result
    client.finish("请核对拟定意见。")
    owner = prior.cases.OWNER
    (item, body), (sibling, _) = present(lab.service, owner)
    assert task["code"] in item["summary"]
    assert post(lab.service, owner, body, decision="confirm")["state"] == "completed"
    _, (other, fresh) = present(lab.service, owner)
    assert other["actionId"] == sibling["actionId"] and other["state"] == "waiting"
    assert post(lab.service, owner, fresh, decision="confirm")["state"] == "completed"
    issued = lab.service.field_submissions.create_presentation(
        sid, user_subject=owner, endpoint_id=lab.account["endpoint_id"])
    assert app.open(sid, presentation_id=issued["presentation_id"])["state"]["values"]["opinion"] == opinion
