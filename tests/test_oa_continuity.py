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


@pytest.mark.parametrize("earlier,prompt,word", [
    ("", "先看看同部门的处理意见", "同意"),
    ("先看同部门的待办", "请拟个意见", "同意"),
    ("", "查已办，再阅读待办", "已阅"),
    ("", "意见写同意", "同意"),
    ("第一句是同意", "第二句请按规定落实", "同意，请按规定落实。"),
    ("同意", "请按规定落实", "同意请按规定落实"),
    ("", "第一个字同，第二个字意", "同意"),
    ("", "按我说的逐字填写第一段", "同意"),
])
def test_prefill_origin_depends_on_the_card_event_only(
        lab, open_proposals, monkeypatch, earlier, prompt, word):
    if earlier:
        op, view = open_proposals(earlier)
        _finish(op, view, "请说明要处理的事项。")
    tid, _, _ = _create(lab, open_proposals, monkeypatch, prefill=word,
                        prompt=prompt + "，准备请假审批核对卡")
    with lab.service.tasks._connect() as db:
        entry, = db.execute("""SELECT j.value FROM conversation_turn_contexts c,
            json_each(c.options,'$.opinionOrigins') j WHERE j.key=?""", (tid,)).fetchone()
        assert json.loads(entry)["kind"] == "prefill"
        assert word not in entry
    proposal = _suggest(lab, monkeypatch)
    assert proposal["status"] == "confirmation_required"
    assert not proposal["executed"]


@pytest.mark.parametrize("fault", ["missing", "wrong_stamp", "legacy_protected", "legacy_prefill"])
def test_prefill_requires_verifiable_source_and_preserves_legacy_protection(lab, open_proposals, monkeypatch, fault):
    from agentbridge.core.conversations import digest
    from agentbridge.core.store_transactions import store_transaction
    tid, _, _ = _create(lab, open_proposals, monkeypatch, prefill="同意")
    with store_transaction(lab.service.tasks) as db:
        path = '$.opinionOrigins."' + tid + '"'
        if fault == "missing":
            db.execute("UPDATE conversation_turn_contexts SET options=json_remove(options,?)", (path,))
        elif fault.startswith("legacy_"):
            turn, sources, stamp = db.execute("""SELECT c.turn,c.sources,t.input_hash
                FROM conversation_turn_contexts c JOIN conversation_turns t ON t.id=c.turn
                WHERE json_extract(c.options,?) IS NOT NULL""", (path,)).fetchone()
            assert not json.loads(sources)
            kind = fault.removeprefix("legacy_")
            legacy = dict(kind=kind, stamp=digest(turn, tid, "同意", kind, sources, [(turn, stamp)]))
            db.execute("UPDATE conversation_turn_contexts SET options=json_replace(options,?,json(?)) WHERE turn=?",
                       (path, json.dumps(legacy), turn))
        else:
            db.execute("UPDATE conversation_turn_contexts SET options=json_replace(options,?,'stale')",
                       (path + '.stamp',))
    proposal = _suggest(lab, monkeypatch)
    if fault == "legacy_prefill":
        assert proposal["status"] == "confirmation_required" and not proposal["executed"]
        return
    assert proposal["code"] == "opinion_compare_only" and not proposal["executed"]
    assert proposal["result"] == dict(comparisonOnly=True, opinion="建议复核起止日期。", updated=False, submitted=False)


@pytest.mark.parametrize("personal", [True, False])
def test_second_suggestion_keeps_origin_of_the_adopted_revision(
        lab, open_proposals, monkeypatch, personal):
    _create(lab, open_proposals, monkeypatch)
    prompt = "新意见写同意" if personal else "先看同部门审批，帮我拟个意见"
    assert _suggest(lab, monkeypatch, prompt, "同意")["status"] == "confirmation_required"
    body, = [b for i, b in present(lab.service, OWNER) if i["kind"] == "confirm"]
    assert post(lab.service, OWNER, body, decision="confirm")["state"] == "completed"
    proposal = _suggest(lab, monkeypatch)
    assert proposal["status"] == "confirmation_required"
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


@pytest.mark.parametrize("change", ["none", "same_text", "preview", "materials"])
def test_multiple_suggestions_target_one_live_revision(lab, open_proposals, monkeypatch, change):
    from agentbridge.core import conversations
    from agentbridge.workspace.stores import WorkspaceConflictError
    from agentbridge.core import business_draft_confirmation as confirmation
    from agentbridge.core.store_transactions import store_transaction

    svc, prefill = lab.service, "同意"
    if change == "none":
        # Tickets are global. Gaps must not leak into the owner's visible turn number.
        with store_transaction(svc.tasks) as db:
            db.execute("INSERT INTO sqlite_sequence(name,seq) VALUES('conversation_turns',500)")
    if change == "same_text":
        with store_transaction(svc.tasks) as db:
            routes = conversations.endpoints(db, OWNER)
            web = routes[lab.account["endpoint_id"]]
            endpoint, _ = svc.tasks.ensure_endpoint(user_subject=OWNER, token_id=web["credential"],
                agent_host="openclaw", endpoint_key="web:other", client_type="web", external_subject=OWNER,
                conversation_ref="other", connection=db)
            other = endpoint["endpoint_id"]
            routes[other] = dict(web, id=other, key="web:other", generation="other")
            db.execute("INSERT INTO conversation_members VALUES(?,?,?)", (lab.cid, other, "other"))
    task, sid, _ = _create(lab, open_proposals, monkeypatch, prefill=prefill)
    app = BusinessDraftService(svc)
    page, kwargs = _editor(svc, sid)
    client, turn = _open(lab, monkeypatch, "第一段请逐字写同意，再列出两个参考版本。")
    listing, = client.call((INTERACTION, {}))
    item, = listing["result"]["items"]
    seen, = client.call(("search_context", dict(kind="approval", approvalRefs=[item["taskRef"]])))
    assert seen["status"] == "succeeded"
    alternatives = ["请复核天数。", "建议先核对假期起止。"]
    proposals = client.call(*[(INTERACTION, dict(taskRef=item["taskRef"], action="adoptOpinion", opinion=opinion))
                              for opinion in alternatives])
    assert len(proposals) == 2
    for result in proposals:
        assert result["status"] == "confirmation_required" and not result["executed"]
    client.finish("两份建议，请核对原稿。")
    first, second = present(svc, OWNER)
    assert alternatives[0] in first[0]["summary"] and alternatives[1] in second[0]["summary"]
    assert first[0]["summary"].startswith("原卡：第 1 轮")
    with svc.tasks._connect() as db:
        entries = db.execute("""SELECT j.value FROM conversation_turn_contexts c,
                json_each(c.options,'$.opinionSuggestions') j WHERE c.turn=?""", (turn,)).fetchall()
        assert [json.loads(entry[0])["origin"] for entry in entries] == ["prefill", "prefill"]
        draft = app._draft(db, sid)
        assert draft["revision"] == 1 and json.loads(draft["values_json"]) == {"opinion": prefill}
    if change == "same_text":
        pid = svc.field_submissions.create_presentation(sid, user_subject=OWNER, endpoint_id=other)["presentation_id"]
        assert pid != kwargs["presentation_id"]
        another = app.open(sid, presentation_id=pid)
        app.save(source_submission_id=sid, presentation_id=pid,
                 csrf_cookie=another["csrfToken"], csrf_token=another["csrfToken"],
                 expected_revision=page["revision"], values=page["values"])
    elif change == "preview":
        app.preview(**kwargs, expected_revision=page["revision"])
    elif change == "materials":
        source = svc.field_submissions.get(sid)
        with store_transaction(svc.tasks) as db:
            confirmation.insert(db, source, draft, identity=source["form_schema"]["_agentbridge_content_identity"],
                                fingerprint="sha256:" + "e"*64, review={}, now=app.store.clock())
    if change == "none":
        assert post(svc, OWNER, second[1], decision="confirm")["state"] == "completed"
        refreshed = present(svc, OWNER)
        assert [i["state"] for i, _ in refreshed] == ["expired", "completed"]
    for _, body in (first, second):
        with pytest.raises(WorkspaceConflictError):
            post(svc, OWNER, body, decision="confirm")
    with svc.tasks._connect() as db:
        saved = app._draft(db, sid)
        assert saved["revision"] == (2 if change in {"none", "same_text"} else 1)
        expected = alternatives[1] if change == "none" else prefill
        assert json.loads(saved["values_json"]) == {"opinion": expected}
        if change == "none":
            record, = db.execute("""SELECT j.value FROM conversation_turn_contexts c,
                    json_each(c.options,'$.opinionOrigins') j WHERE c.turn=? AND j.key=?""", (turn, task)).fetchone()
            assert json.loads(record)["action"] == second[0]["actionId"]
            assert json.loads(record)["kind"] == "adopted"
        assert not db.execute("SELECT 1 FROM business_draft_decisions").fetchone()
    assert not lab.oa.writes


@pytest.mark.parametrize("manual", [False, True])
def test_renewed_editor_preserves_the_opinion_source(lab, open_proposals, monkeypatch, manual):
    svc, value = lab.service, "同意"
    _, sid, _ = _create(lab, open_proposals, monkeypatch, prefill=value)
    page, kwargs = _editor(svc, sid)
    if manual:
        BusinessDraftService(svc).save(**kwargs, expected_revision=page["revision"], values=page["values"])
    _relogin(svc)
    current_page, fresh = _editor(svc, sid)
    assert current_page["values"] == {"opinion": value}
    assert current_page["revision"] == (2 if manual else 1)
    proposal = _suggest(lab, monkeypatch)
    if manual:
        assert proposal["code"] == "opinion_compare_only"
    else:
        assert proposal["status"] == "confirmation_required"
        (_, body), = present(svc, OWNER)
        assert post(svc, OWNER, body, decision="confirm")["state"] == "completed"
    state = BusinessDraftService(svc).state(**fresh)
    assert state["values"] == {"opinion": value if manual else "建议复核起止日期。"}
    assert not lab.oa.writes


@pytest.mark.parametrize("changed", [False, True])
def test_current_batch_card_can_adopt_and_continue_after_prior_success(
        lab, shared_oa, monkeypatch, ephemeral_key, changed):
    from agentbridge.core import conversation_execution
    from agentbridge.workspace.stores import WorkspaceConflictError
    from tests.test_native_form_proposals import _autonomy, make_start

    svc = lab.service
    open_proposals = _autonomy(lab, make_start(lab, monkeypatch), monkeypatch)
    policy = json.loads(os.environ[catalog.ROUTES])
    policy["routes"][0]["operations"] = True
    monkeypatch.setenv(catalog.ROUTES, json.dumps(policy))
    lab.oa.data["affairs"].clear()
    lab.oa.add_affair("synthetic-first", profile="leave")
    lab.oa.add_affair("synthetic-current", profile="missed_punch")
    op, view = open_proposals("按清单顺序核对两项")
    view, source = _step(op, view, "oa_workflow_pending_list", {})
    _, task = finish(lab, op, _request(op, view, forms.KEYS[forms.BATCH], mode="prepare",
                                    listRef=source["listRef"], rowRefs=[i["rowRef"] for i in source["items"]]))
    app = BusinessDraftService(svc)
    _, _, original = current(svc, task)
    page, first = _editor(svc, original)
    assert page["batch"]["ordinal"] == 1
    assert _suggest(lab, monkeypatch, opinion="原卡建议")["status"] == "confirmation_required"
    (_, old), = present(svc, OWNER)
    saved = app.save(**first, expected_revision=page["revision"], values={"opinion": "本人第一项意见"})
    app.confirm(**first, expected_revision=saved["revision"], review_id=saved["confirmation"]["reviewId"],
                request_key="synthetic-batch-first")
    conversation_execution.cycle(svc)
    _, state, sid = current(svc, task)
    assert len(lab.oa.writes) == 1 and sid != original and not state["canCancel"]
    with pytest.raises(WorkspaceConflictError):
        post(svc, OWNER, old, decision="confirm")
    page, second = _editor(svc, sid)
    assert page["batch"]["ordinal"] == 2 and page["values"] == {"opinion": ""}
    assert _suggest(lab, monkeypatch, opinion="核实补签时间。")["status"] == "confirmation_required"
    (suggestion, chosen), = present(svc, OWNER)
    assert "第 2 项" in suggestion["summary"] and "核实补签时间。" in suggestion["summary"]
    if changed:
        from agentbridge.core.store_transactions import store_transaction
        with store_transaction(svc.tasks) as db:
            db.execute("UPDATE task_batches SET version=version+1 WHERE parent_task_id=?", (task,))
        with pytest.raises(WorkspaceConflictError):
            post(svc, OWNER, chosen, decision="confirm")
        with svc.tasks._connect() as db:
            assert app._draft(db, sid)["revision"] == 1
        assert len(lab.oa.writes) == 1
        return
    assert post(svc, OWNER, chosen, decision="confirm")["state"] == "completed"
    saved = app.state(**second)
    assert saved["revision"] == 2 and saved["values"] == {"opinion": "核实补签时间。"}
    assert len(lab.oa.writes) == 1
    app.confirm(**second, expected_revision=saved["revision"], review_id=saved["confirmation"]["reviewId"],
                request_key="synthetic-batch-second")
    for _ in range(2):
        conversation_execution.cycle(svc)
    batch = svc.tasks.get_batch_for_task(parent_task_id=task, user_subject=OWNER)
    assert len(lab.oa.writes) == 2 and batch["succeeded_count"] == 2
    assert [(r["affair_id"], r["opinion"]) for r in lab.oa.writes] == [
        ("synthetic-first", "本人第一项意见"), ("synthetic-current", "核实补签时间。")]


@pytest.mark.parametrize("again", [False, True])
def test_blocked_renewed_decision_only_retries_before_dispatch(lab, shared_oa, ephemeral_key, monkeypatch, again):
    from unittest.mock import patch
    from agentbridge.core import conversation_execution as execution
    from agentbridge.workspace.stores import WorkspaceConflictError
    from tests.support.latency_action_matrix import MatrixHttpWorkload
    from tests.test_action_matrix_acceptance import effects
    from tests.test_native_form_proposals import _autonomy, make_start

    begin = _autonomy(lab, make_start(lab, monkeypatch), monkeypatch)
    s = lab.service
    tid, sid, _ = _create(lab, begin, monkeypatch)
    app = BusinessDraftService(s)
    st, args = _editor(s, sid)
    st = app.save(**args, expected_revision=st["revision"], values=MatrixHttpWorkload.values(st))
    app.preview(**args, expected_revision=st["revision"])
    _relogin(s)
    st, args = _editor(s, sid)
    app.confirm(**args, expected_revision=st["revision"], review_id=st["confirmation"]["reviewId"],
                request_key="synthetic-renewed-approval")
    with patch.object(execution, "execute", side_effect=TimeoutError):
        execution.cycle(s)
    execution.cycle(s)
    assert effects(lab) == 0
    if again:
        _relogin(s)
    (item, command), = present(s, OWNER)
    task = item["task"]
    assert task["taskId"] == tid and (task["card"]["action"] == "submit") is not again
    if not again:
        assert post(s, OWNER, command, action="resumeItem")["state"] == "queued"
    with pytest.raises(WorkspaceConflictError):
        post(s, OWNER, command, action="resumeItem")
    execution.cycle(s)
    execution.cycle(s)
    assert effects(lab) == (0 if again else 1)
