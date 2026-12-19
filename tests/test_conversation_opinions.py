"""Real shared routing, versioned trusted editor, synthetic OA. No approval or write."""

import json

import pytest

from agentbridge.core import conversation_lifecycle as lifecycle
from agentbridge.core import conversation_opinions as opinions
from agentbridge.core.business_drafts import BusinessDraftError, BusinessDraftService
from agentbridge.core.conversation_followups import OPINION_SAVED
from tests import test_conversation_oa_selection as cases
from tests.test_conversation_lifecycle import assert_no_write, current, expire

lab = cases.lab
shared_oa = cases.shared_oa


@pytest.fixture
def editor(lab, shared_oa):
    lab.oa.add_affair("synthetic-approval-opinion", profile="missed_punch")
    shared_oa(cases.QUERY)
    _, tid = shared_oa("办理第三条")
    task, state, sid = current(lab.service, tid)
    assert task["kind"] == "single" and state["canCancel"]
    yield BusinessDraftService(lab.service), task, sid
    assert not lab.oa.writes
    assert_no_write(lab.service)


def test_live_material_and_edits_stay_on_one_card(lab, shared_oa, editor):
    app, task, sid = editor
    tid = task["task_id"]
    answer, origin = shared_oa("看一下具体内容")
    assert origin == tid and "补签" in answer and "核对卡" in answer
    first, origin = shared_oa("帮我拟一个审批意见")
    assert first.startswith(OPINION_SAVED) and origin == tid
    original = app.open(sid)["state"]
    value = original["values"]["opinion"]
    assert "补签" in value and value not in first and value not in answer
    assert original["state"] == "editing" and not original["preview"] and original["confirmation"]
    for text in ("改得简短一点", "再正式一点"):
        answer, origin = shared_oa(text)
        assert answer.startswith(OPINION_SAVED) and origin == tid
        latest = app.open(sid)["state"]
        revised = latest["values"]["opinion"]
        assert revised and revised != value and revised not in answer
        if "简短" in text:
            assert len(revised) < len(value)
        assert latest["revision"] == original["revision"] + 1
        assert latest["draftId"] == original["draftId"]
        assert latest["confirmation"] == original["confirmation"]
        assert current(lab.service, tid)[2] == sid
        original, value = latest, revised
    with lab.service.tasks._connect() as db:
        assert not db.execute("SELECT 1 FROM private_business_draft_contents").fetchone()
        assert not db.execute("SELECT 1 FROM business_draft_previews").fetchone()
        for row in db.execute(
            "SELECT proof,answer FROM conversation_decisions JOIN conversation_turns ON turn=id WHERE proof IS NOT NULL"
        ):
            assert set(json.loads(row["proof"])) == {"opinion"}
            assert value not in row["answer"] + row["proof"]


def save_page(app, sid, page, text):
    return app.save(
        sid,
        expected_revision=page["state"]["revision"],
        csrf_cookie=page["csrfToken"],
        csrf_token=page["csrfToken"],
        values={"opinion": text},
    )


@pytest.mark.parametrize("manual", ["新的个人意见", "", None])
def test_personal_save_invalidates_editor_claim_even_when_text_was_identical(shared_oa, editor, manual):
    app, _, sid = editor
    assert OPINION_SAVED in shared_oa("帮我拟一个审批意见")[0]
    page = app.open(sid)
    value = page["state"]["values"]["opinion"] if manual is None else manual
    saved = save_page(app, sid, page, value)
    for prompt in ("改得简短一点", "帮我拟一个审批意见"):
        answer, _ = shared_oa(prompt)
        assert OPINION_SAVED not in answer and "未覆盖" in answer and "新的个人意见" not in answer
        assert app.open(sid)["state"]["values"] == saved["values"]
        assert app.open(sid)["state"]["revision"] == saved["revision"]


def test_concurrent_card_edit_wins_over_slow_review(shared_oa, editor, monkeypatch):
    app, _, sid = editor
    page = app.open(sid)
    read = lifecycle._oa_fields

    def concurrent(*args):
        fields = read(*args)
        save_page(app, sid, page, "仅保留人工编辑")
        return fields

    monkeypatch.setattr(lifecycle, "_oa_fields", concurrent)
    answer, _ = shared_oa("帮我拟一个审批意见")
    assert "未覆盖" in answer and "仅保留人工编辑" not in answer
    assert app.open(sid)["state"]["values"] == {"opinion": "仅保留人工编辑"}


def test_old_browser_page_cannot_overwrite_new_revision(shared_oa, editor):
    app, _, sid = editor
    page = app.open(sid)
    assert OPINION_SAVED in shared_oa("帮我拟一个审批意见")[0]
    with pytest.raises(BusinessDraftError) as stale:
        save_page(app, sid, page, "迟到的编辑")
    assert stale.value.code == "DRAFT_REVISION_CONFLICT"
    assert app.open(sid)["state"]["values"]["opinion"] != "迟到的编辑"


@pytest.mark.parametrize("fault", ["changed", "expired", "proof", "task", "new_card"])
def test_rewrite_requires_same_live_card_and_unchanged_materials(lab, editor, shared_oa, monkeypatch, fault):
    app, task, sid = editor
    assert OPINION_SAVED in shared_oa("帮我拟一个审批意见")[0]
    page = app.open(sid)["state"]
    if fault == "changed":
        resolve = lifecycle.resolve_write_function

        def altered(name):
            return lambda *args: {**resolve(name)(*args), "review_fingerprint": "sha256:" + "f" * 64}

        monkeypatch.setattr(lifecycle, "resolve_write_function", altered)
    elif fault == "expired" or fault == "new_card":
        expire(lab.service, task["task_id"])
        if fault == "new_card":
            assert "已恢复" in shared_oa("恢复原任务 " + task["code"])[0]
            _, _, sid = current(lab.service, task["task_id"])
            page = app.open(sid)["state"]
            assert page["values"] == {"opinion": ""}
    elif fault == "proof":
        with app.store._connect() as db:
            db.execute("UPDATE conversation_decisions SET proof='{}' WHERE proof IS NOT NULL")
    else:
        shared_oa("办理第一条")
    answer, _ = shared_oa("改得简短一点" + (" " + task["code"] if fault == "new_card" else ""))
    assert OPINION_SAVED not in answer
    if fault == "expired":
        with pytest.raises(BusinessDraftError):
            app.open(sid)
    else:
        state = app.open(sid)["state"]
        assert state["revision"] == page["revision"] and state["values"] == page["values"]


def test_explicit_target_and_later_rewrite(lab, shared_oa, editor):
    app, task, sid = editor
    _, other = shared_oa("办理第一条")
    _, _, sid2 = current(lab.service, other)
    answer, origin = shared_oa("帮我拟一个审批意见 原任务 " + task["code"])
    assert origin == task["task_id"] and OPINION_SAVED in answer
    first = app.open(sid)["state"]["values"]["opinion"]
    assert OPINION_SAVED in shared_oa("改得简短一点")[0]
    assert len(app.open(sid)["state"]["values"]["opinion"]) < len(first)
    assert app.open(sid2)["state"]["values"] == {"opinion": ""}


@pytest.mark.parametrize("prompt", ["帮我拟一个审批意见并提交", "不要拟审批意见", "改得简短一点并审批"])
def test_compound_does_not_become_an_edit(editor, prompt):
    app, _, sid = editor
    from agentbridge.core.conversation_followups import Clarify, parse

    try:
        follow = parse(prompt)
    except Clarify:
        follow = None
    assert follow is None
    assert app.open(sid)["state"]["values"] == {"opinion": ""}


def test_explicit_style_after_context_check_uses_same_receipt(shared_oa, editor):
    app, task, sid = editor
    shared_oa("帮我拟一个审批意见")
    state = app.open(sid)["state"]
    text, tid = shared_oa("当前在办理什么事项？")
    assert "补签" in text and tid == task["task_id"]
    answer, original = shared_oa("把审批意见改得简短一点")
    assert original == tid and OPINION_SAVED in answer
    revised = app.open(sid)["state"]
    assert revised["revision"] == state["revision"] + 1
    assert len(revised["values"]["opinion"]) < len(state["values"]["opinion"])


def test_receipt_failure_rolls_back_card_change(shared_oa, editor, monkeypatch):
    app, _, sid = editor
    state = app.open(sid)["state"]
    applied = []

    def fail(turn, task, source, draft):
        applied.append(draft["revision"])
        raise ValueError("synthetic receipt failure")

    monkeypatch.setattr(opinions, "_receipt", fail)
    shared_oa("帮我拟一个审批意见", expect_stop=True)
    assert applied == [state["revision"] + 1]
    after = app.open(sid)["state"]
    assert after["revision"] == state["revision"] and after["values"] == state["values"]


def test_task_code_cannot_cross_shared_conversations(lab, shared_oa, editor):
    app, task, sid = editor
    endpoint = lab.account["endpoint_id"]
    with lab.service.tasks._connect() as db:
        routes = cases.conversations.endpoints(db, cases.OWNER)
        lab.cid = cases.conversations.create(db, cases.OWNER, "other", routes, list(routes))
        cases.conversations.point(db, cases.OWNER, "web", lab.cid)
        cases.conversations.point(db, cases.OWNER, endpoint, lab.cid)
    reply, tid = shared_oa("帮我拟一个审批意见 原任务 " + task["code"])
    assert tid is None and task["code"] not in reply and OPINION_SAVED not in reply
    assert app.open(sid)["state"]["values"] == {"opinion": ""}


def test_no_card_change_for_compound_submission_request(shared_oa, editor):
    app, _, sid = editor
    reply, tid = shared_oa("帮我拟一个审批意见并提交")
    assert tid is None and "不会授权或提交" in reply
    assert app.open(sid)["state"]["values"] == {"opinion": ""}


def preference(lab, operation, **params):
    from uuid import uuid4

    from agentbridge.core import conversation_memory as memory
    from agentbridge.core import conversations as conv
    from agentbridge.core.store_transactions import store_transaction

    with store_transaction(lab.service.tasks) as db:
        subject = cases.OWNER
        body = {
            "action": "memory",
            "operation": operation,
            "expectedRevision": conv.cursor(db, subject)["revision"],
            "conversationId": lab.cid,
            "memoryRevision": memory.settings(db, subject)["revision"],
            "requestId": uuid4().hex,
            "data": params,
        }
        return memory.manage(db, subject, conv.endpoints(db, subject), body)


def personalized(lab):
    preference(lab, "settings", reading=True, writing=True)
    for field, value in (("opinion", "short"), ("layout", "points")):
        preference(lab, "save", field=field, value=value, scope="account", audience="both", days=7)


def test_original_facts_survive_edits_on_the_same_card_and_manual_save_detaches_basis(lab, shared_oa, editor):
    app, task, sid = editor
    personalized(lab)
    page = app.open(sid)
    previous = page["state"]["revision"]
    for prompt, style, layout, uses in (
        ("按我的习惯拟一版，提醒核对时间", "精简", "分点", True),
        ("保留时间，改得正式些", "正式", "分点", True),
        ("本轮不用记忆，帮我拟一个审批意见", "标准", "段落", False),
        ("改成标准版", "标准", "分点", True),
    ):
        answer, tid = shared_oa(prompt)
        assert tid == task["task_id"] and OPINION_SAVED in answer and style in answer
        page = app.open(sid)
        state = page["state"]
        basis = state["ui"]["opinionBasis"]
        assert (basis["style"], basis["layout"], basis["personalized"]) == (style, layout, uses)
        assert basis["fromRevision"] == previous and basis["revision"] == state["revision"] == previous + 1
        previous += 1
        text = state["values"]["opinion"]
        if "提醒" in prompt:
            assert "起止时间" in text
        assert ("二、" in text) is (layout == "分点")
        assert all(value in text and value not in answer for value in ("13:30", "17:30"))
        assert all(fact["value"] in text for fact in basis["facts"])
        assert "checksum" not in json.dumps(basis)
        with lab.service.tasks._connect() as db:
            row = db.execute(
                "SELECT * FROM conversation_opinion_evidence WHERE revision=?", (previous,)
            ).fetchone()
            assert row and "13:30" not in str(dict(row)) and text not in str(dict(row))
    saved = save_page(app, sid, page, text)
    assert "opinionBasis" not in saved["ui"] and "opinionBasis" not in app.open(sid)["state"]["ui"]


def test_disabled_preference_does_not_silently_invent_a_personal_style(lab, shared_oa, editor):
    app, _, sid = editor
    initial = app.open(sid)["state"]
    assert "没有可使用" in shared_oa("按我的习惯拟一版，提醒核对时间")[0]
    assert app.open(sid)["state"]["revision"] == initial["revision"]


def test_pausing_preferences_during_review_cannot_apply_an_old_personalized_edit(
    lab, shared_oa, editor, monkeypatch
):
    app, _, sid = editor
    personalized(lab)
    initial = app.open(sid)["state"]
    read = lifecycle._oa_fields

    def pause(*args):
        fields = read(*args)
        preference(lab, "settings", reading=False, writing=False)
        return fields

    monkeypatch.setattr(lifecycle, "_oa_fields", pause)
    assert OPINION_SAVED not in shared_oa("按我的习惯拟一版，提醒核对时间")[0]
    assert app.open(sid)["state"]["revision"] == initial["revision"]


def test_continuing_the_task_requires_naming_the_opinion_again(shared_oa, editor):
    app, task, sid = editor
    assert OPINION_SAVED in shared_oa("帮我拟一个审批意见")[0]
    _, tid = shared_oa("继续刚才的办理")
    assert tid == task["task_id"]
    initial = app.open(sid)["state"]
    reply, _ = shared_oa("保留时间，改得正式些")
    assert OPINION_SAVED not in reply
    assert app.open(sid)["state"]["revision"] == initial["revision"]
    # After clarification select the original task explicitly.
    reply, tid = shared_oa("保留时间，把审批意见改得正式些 " + task["code"])
    assert OPINION_SAVED in reply and tid == task["task_id"]
    assert app.open(sid)["state"]["ui"]["opinionBasis"]["style"] == "正式"


@pytest.mark.parametrize(
    "word", ["拟一版审批意见", "帮我写一版正式的审批意见", "请拟写一版审批意见，提醒核对时间"]
)
def test_explicit_approval_draft_with_version_classifier(word, editor, shared_oa):
    app, task, sid = editor
    answer, tid = shared_oa(word)
    assert tid == task["task_id"] and OPINION_SAVED in answer
    before = app.open(sid)["state"]
    assert before["revision"] == 2
    from agentbridge.core.conversation_followups import Clarify, parse

    with pytest.raises(Clarify):
        parse(word.split("，")[0] + "并直接提交")
    assert app.open(sid)["state"]["revision"] == before["revision"]
