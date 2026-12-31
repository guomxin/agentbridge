"""Synthetic OA. Exercise the actual form, proposal, signed decision and history paths."""
import json
import os

import pytest

from agentbridge.core import conversation_tool_catalog as catalog, conversation_decisions as decisions
from agentbridge.core.business_drafts import BusinessDraftService
from agentbridge.core.conversation_tool_operations import INTERACTION
from tests.support.web_items import post, present
from tests.test_native_form_proposals import (
    lab, start, shared_oa, ephemeral_key, open_proposals, _step, _finish,
    _request, finish, OWNER, current, SLOT, forms,
)
from tests.test_native_opinion_context import _open


def _create(lab, begin, monkeypatch, *, meeting=False, prefill="", prompt="准备请假审批核对卡"):
    policy = json.loads(os.environ[catalog.ROUTES])
    policy["routes"][0]["operations"] = True
    monkeypatch.setenv(catalog.ROUTES, json.dumps(policy))
    if meeting:
        op, view = begin("准备会议核对卡")
        args = _request(op, view, forms.KEYS[forms.MEETING], mode="prepare", subject="周报", **SLOT)
    else:
        lab.oa.data["affairs"].clear()
        lab.oa.add_affair("fixture-approval", profile="leave")
        op, view = begin(prompt)
        view, source = _step(op, view, "oa_workflow_pending_list", {})
        key = forms.KEYS["oa.leave.approval.prepare"]
        args = _request(op, view, key, mode="prepare", listRef=source["listRef"],
                        rowRef=source["items"][0]["rowRef"], **({"opinion": prefill} if prefill else {}))
    _, tid = finish(lab, op, args)
    (_, button), = present(lab.service, OWNER)
    _, _, sid = current(lab.service, tid)
    return tid, sid, button


@pytest.mark.parametrize("prefill", ["", "建议核对假期。", "本人意见，照此办理。", "同意。请按规定落实。"])
@pytest.mark.parametrize("opened", [True, False])
def test_adopt_native_suggestion_with_or_without_editor(lab, open_proposals, monkeypatch, prefill, opened):
    service = lab.service
    supplied = prefill.startswith("本人")
    prompt = "准备请假审批核对卡" + ("，意见写「本人意见 照此办理」" if supplied else "")
    if prefill.startswith("同意"):
        supplied = True
        prompt += "，我的两句话，第一句同意，第二句请按规定落实。"
    tid, sid, button = _create(lab, open_proposals, monkeypatch, prefill=prefill, prompt=prompt)
    app = BusinessDraftService(service)
    pid = post(service, OWNER, button, action="openCard")["url"].rsplit("/", 1)[-1]
    if opened:
        assert app.open(sid, presentation_id=pid)["state"]["values"] == {"opinion": prefill}
    client, _ = _open(lab, monkeypatch, "帮我改一下审批建议。")
    seen, = client.call(("search_context", {"kind": "approval"}))
    assert seen["status"] == "succeeded"
    listing, = client.call((INTERACTION, {}))
    entry, = listing["result"]["items"]
    opinion = "建议复核起止日期。"
    proposal, = client.call((INTERACTION, dict(taskRef=entry["taskRef"], action="adoptOpinion", opinion=opinion)))
    if supplied:
        assert proposal["status"] == "invalid_arguments" and not proposal["executed"]
        assert "未覆盖" in proposal["message"]
        assert app.open(sid, presentation_id=pid)["state"]["values"] == {"opinion": prefill}
        return
    assert proposal["status"] == "confirmation_required", proposal
    client.finish("请核对建议。")
    item, body = next((i, b) for i, b in present(service, OWNER) if i["kind"] == "confirm")
    assert opinion in item["summary"] and prefill in item["summary"]
    assert "不提交" in item["summary"] and "originTicket" not in item["summary"]
    result = post(service, OWNER, body, decision="confirm")
    assert result["state"] == "completed", result
    assert result["result"]["result"] == {"updated": True, "submitted": False}
    page = app.open(sid, presentation_id=pid)
    assert page["state"]["values"] == {"opinion": opinion}
    assert page["state"]["revision"] == 2


def _suggest(lab, monkeypatch, prompt="帮我改一下审批建议。", opinion="建议复核起止日期。"):
    client, _ = _open(lab, monkeypatch, prompt)
    listing, = client.call((INTERACTION, {}))
    item, = listing["result"]["items"]
    seen, = client.call(("search_context", dict(kind="approval", approvalRefs=[item["taskRef"]])))
    assert seen["status"] == "succeeded"
    proposal, = client.call((INTERACTION, dict(taskRef=item["taskRef"], action="adoptOpinion",
                                               opinion=opinion)))
    if proposal["status"] == "confirmation_required":
        client.finish("请核对建议。")
    return proposal


@pytest.mark.parametrize("earlier,prompt,word,allowed", [
    ("", "先看看同部门的处理意见", "同意", True),
    ("先看同部门的待办", "请拟个意见", "同意", True),
    ("", "查已办，再阅读待办", "已阅", True),
    ("", "意见写同意", "同意", False),
    ("第一句是同意", "第二句请按规定落实", "同意，请按规定落实。", False),
    ("同意", "请按规定落实", "同意请按规定落实", False),
    ("", "第一个字同，第二个字意", "同意", False),
])
def test_prefill_source_distinguishes_short_words_and_dictation(
        lab, open_proposals, monkeypatch, earlier, prompt, word, allowed):
    if earlier:
        op, view = open_proposals(earlier)
        _finish(op, view, "请说明要处理的事项。")
    tid, _, _ = _create(lab, open_proposals, monkeypatch, prefill=word,
                        prompt=prompt + "，准备请假审批核对卡")
    with lab.service.tasks._connect() as db:
        entry, = db.execute("""SELECT j.value FROM conversation_turn_contexts c,
            json_each(c.options,'$.opinionOrigins') j WHERE j.key=?""", (tid,)).fetchone()
        assert json.loads(entry)["kind"] == ("prefill" if allowed else "protected")
        assert word not in entry
    proposal = _suggest(lab, monkeypatch)
    assert proposal["status"] == ("confirmation_required" if allowed else "invalid_arguments")
    assert not proposal["executed"]


@pytest.mark.parametrize("fault", ["missing", "wrong_stamp"])
def test_unverifiable_prefill_cannot_be_replaced(lab, open_proposals, monkeypatch, fault):
    from agentbridge.core.store_transactions import store_transaction
    tid, _, _ = _create(lab, open_proposals, monkeypatch, prefill="同意")
    with store_transaction(lab.service.tasks) as db:
        path = '$.opinionOrigins."' + tid + '"'
        if fault == "missing":
            db.execute("UPDATE conversation_turn_contexts SET options=json_remove(options,?)", (path,))
        else:
            db.execute("UPDATE conversation_turn_contexts SET options=json_replace(options,?,'stale')",
                       (path + '.stamp',))
    proposal = _suggest(lab, monkeypatch)
    assert proposal["status"] == "invalid_arguments" and not proposal["executed"]


@pytest.mark.parametrize("personal", [True, False])
def test_second_suggestion_keeps_origin_of_the_adopted_revision(
        lab, open_proposals, monkeypatch, personal):
    _create(lab, open_proposals, monkeypatch)
    prompt = "新意见写同意" if personal else "先看同部门审批，帮我拟个意见"
    assert _suggest(lab, monkeypatch, prompt, "同意")["status"] == "confirmation_required"
    body, = [b for i, b in present(lab.service, OWNER) if i["kind"] == "confirm"]
    assert post(lab.service, OWNER, body, decision="confirm")["state"] == "completed"
    proposal = _suggest(lab, monkeypatch)
    assert proposal["status"] == ("invalid_arguments" if personal else "confirmation_required")
    assert not proposal["executed"]


def _visible(service, *turns):
    with service.tasks._connect() as db:
        return [decisions.permitted(db, service, db.execute(
            "SELECT * FROM conversation_turns WHERE id=?", (turn,)).fetchone()) for turn in turns]


@pytest.mark.parametrize("meeting", [True, False])
def test_original_status_survives_save_and_relogin_only_for_same_principal(
        lab, open_proposals, monkeypatch, meeting):
    service = lab.service
    tid, sid, button = _create(lab, open_proposals, monkeypatch, meeting=meeting)
    op, view = open_proposals("有哪些核对卡？")
    view, listing = _step(op, view, INTERACTION, {})
    assert len(listing["items"]) == 1
    _finish(op, view, "核对卡需要本人确认。")
    op, reply = open_proposals("复述刚才的结果")
    _finish(op, reply, "先前有一项待确认。")
    turns = (view["turnId"], reply["turnId"])
    assert _visible(service, *turns) == [True, True]
    app = BusinessDraftService(service)
    pid = post(service, OWNER, button, action="openCard")["url"].rsplit("/", 1)[-1]
    page = app.open(sid, presentation_id=pid)
    app.save(sid, presentation_id=pid, csrf_cookie=page["csrfToken"], csrf_token=page["csrfToken"],
             expected_revision=page["state"]["revision"], values=page["state"]["values"])
    assert _visible(service, *turns) == [True, True]
    session = service.sessions.find(user_subject=OWNER, system_id="oa")
    service.sessions.mark_expired(session["session_id"])
    service.sessions.activate(session["session_id"], observed_principal_ref=session["downstream_principal_ref"])
    assert _visible(service, *turns) == [True, True]
    for person in ("other-fixture", session["downstream_principal_ref"]):
        service.sessions.rebind_expected_principal(session["session_id"], expected_principal_ref=person, reason="历史检查")
        service.sessions.activate(session["session_id"], observed_principal_ref=person)
        assert _visible(service, *turns) == [False, False]


def test_status_visibility_preserves_only_continuously_granted_item(lab, open_proposals, monkeypatch):
    from tests.authorization_fixtures import grant_permissions

    service = lab.service
    _create(lab, open_proposals, monkeypatch)
    op, view = open_proposals("回看请假审批")
    view, listing = _step(op, view, INTERACTION, {})
    assert listing["items"]
    _finish(op, view, "有一张请假核对卡。")
    turn = view["turnId"]
    from tests.test_native_trusted_routes import displayed
    displayed(lab)
    perms = set(service.user_grants.get(OWNER)["permissions"])
    assert "oa.leave.approve" in perms
    for removed, allowed in [({"smartlight.energy.read"}, True), ({"oa.leave.approve"}, False), (set(), False)]:
        grant_permissions(service.user_grants, OWNER, perms - removed)
        assert _visible(service, turn) == [allowed]


@pytest.mark.parametrize("meeting", [True, False])
@pytest.mark.parametrize("change", ["login", "unrelated", "revoked"])
def test_only_fresh_receipt_reopens_original_waiting_review(lab, open_proposals, monkeypatch, meeting, change):
    from agentbridge.workspace.stores import WorkspaceConflictError
    from tests.authorization_fixtures import grant_permissions
    from tests.support.web_items import _workspace

    svc = lab.service
    tid, sid, old = _create(lab, open_proposals, monkeypatch, meeting=meeting)
    initial = post(svc, OWNER, old, action="openCard")["url"].rsplit("/", 1)[-1]
    if change == "login":
        session = svc.sessions.find(user_subject=OWNER, system_id="oa")
        svc.sessions.mark_expired(session["session_id"])
        svc.sessions.activate(session["session_id"], observed_principal_ref=session["downstream_principal_ref"])
    else:
        perms = set(svc.user_grants.get(OWNER)["permissions"])
        removed = {"smartlight.energy.read"} if change == "unrelated" else {p for p in perms if p.startswith("oa.")}
        grant_permissions(svc.user_grants, OWNER, perms - removed)
        if change == "revoked":
            grant_permissions(svc.user_grants, OWNER, perms)
    with pytest.raises(WorkspaceConflictError):
        post(svc, OWNER, old, action="openCard")
    if change == "revoked":
        assert not any(m.get("items") for m in _workspace(svc, OWNER)["messages"])
        return
    (item, new), = present(svc, OWNER)
    assert new["proof"] != old["proof"]
    pid = post(svc, OWNER, new, action="openCard")["url"].rsplit("/", 1)[-1]
    assert pid != initial
    assert BusinessDraftService(svc).open(sid, presentation_id=pid)["state"]
    assert not lab.oa.writes


def _relogin(svc):
    session = svc.sessions.find(user_subject=OWNER, system_id="oa")
    sid = session["session_id"]
    svc.sessions.mark_expired(sid)
    svc.sessions.mark_awaiting_login(sid)
    svc.sessions.activate(sid, observed_principal_ref=session["downstream_principal_ref"])


def _editor(svc, sid):
    (_, button), = present(svc, OWNER)
    pid = post(svc, OWNER, button, action="openCard")["url"].rsplit("/", 1)[-1]
    page = BusinessDraftService(svc).open(sid, presentation_id=pid)
    return page["state"], dict(source_submission_id=sid, presentation_id=pid,
                               csrf_token=page["csrfToken"], csrf_cookie=page["csrfToken"])


@pytest.mark.parametrize("meeting", [False, True])
@pytest.mark.parametrize("change", ["login", "unrelated", "after_decision"])
def test_renewed_draft_is_reviewed_and_delivered_once(lab, shared_oa, ephemeral_key, monkeypatch, meeting, change):
    from agentbridge.core import conversation_execution
    from tests.authorization_fixtures import grant_permissions
    from tests.support.latency_action_matrix import MatrixHttpWorkload
    from tests.test_action_matrix_acceptance import effects
    from tests.test_native_form_proposals import _autonomy, make_start
    from tests.test_conversation_controlled_actions import decide

    begin = _autonomy(lab, make_start(lab, monkeypatch), monkeypatch)
    svc = lab.service
    tid, sid, _ = _create(lab, begin, monkeypatch, meeting=meeting)
    app = BusinessDraftService(svc)
    st, args = _editor(svc, sid)
    values = MatrixHttpWorkload.values(st)
    st = app.save(**args, expected_revision=st["revision"], values=values)
    if not meeting:
        st = app.preview(**args, expected_revision=st["revision"])
        assert st["preview"]
    if change == "unrelated":
        grant_permissions(svc.user_grants, OWNER, set(svc.user_grants.get(OWNER)["permissions"]) - {"smartlight.energy.read"})
    else:
        _relogin(svc)
    fresh, kw = _editor(svc, sid)
    assert kw["presentation_id"] != args["presentation_id"]
    assert not fresh["preview"] and fresh["values"] == st["values"]
    if meeting:
        decide(svc, dict(input_id=sid), kw["presentation_id"])
    else:
        confirm = dict(**kw, expected_revision=fresh["revision"], review_id=fresh["confirmation"]["reviewId"],
                       request_key="synthetic-renewed-approval")
        first = app.confirm(**confirm)
        assert first["receipt"] == app.confirm(**confirm)["receipt"]
    assert effects(lab) == 0
    if change == "after_decision":
        _relogin(svc)
    for _ in range(2):
        conversation_execution.cycle(svc)
    assert effects(lab) == int(change != "after_decision")
    if change != "after_decision":
        (item, _), = present(svc, OWNER)
        assert item["task"]["taskId"] == tid and item["task"]["status"] == "succeeded"
        assert not item["task"]["card"]["action"]
