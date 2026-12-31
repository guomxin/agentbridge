"""Confirmed OA reads through the real item receipts and native tool protocol, with synthetic OA."""
import json
from unittest.mock import patch

import pytest

from agentbridge.core import conversation_confirmed_read as confirmed, conversation_tools as tools
from agentbridge.core import conversation_tool_catalog as catalog
from tests import test_conversation_proposals as base
from tests.support.native_tool_scenarios import OWNER, workspace
from tests.support.web_items import post, present
from tests.test_native_tool_oa import DETAIL, ITEM, NEXT, QUERY, SENT, STATE, TEMPORAL, _client, _ok, _pages


@pytest.fixture
def direct_client(tmp_path, monkeypatch):
    with workspace(tmp_path) as lab:
        client = _client(lab, monkeypatch)
        monkeypatch.setenv(catalog.ROUTES, json.dumps([dict(client.rule, autonomy=True, oa=True, links=True)]))
        sessions = client.service.sessions
        sid = sessions.get_or_create(user_subject=OWNER, system_id="oa", expected_principal_ref=OWNER)["session_id"]
        sessions.activate(sid, observed_principal_ref=OWNER)
        yield client


@pytest.fixture
def client(direct_client, monkeypatch):
    from tests.support.native_actions import legacy_oa_offers
    legacy_oa_offers(monkeypatch)
    return direct_client


def _confirm(client, key, args, result):
    with patch.object(client.service, "invoke", return_value=_ok(**result)) as downstream:
        offer, = client.call((key, args))
        assert offer["status"] == "confirmation_required"
        client.finish("请本人确认此次读取。")
        (_, button), = present(client.service, OWNER)
        downstream.assert_not_called()
        response = post(client.service, OWNER, button, decision="confirm")
        downstream.assert_called_once()
        assert response["state"] == "completed" and response["autoContinue"]
        (item, shown), = present(client.service, OWNER)
        assert item["canSummarize"] and item["revision"] == response["resultRevision"]
        return item, shown


def _local(client, item, shown, budget=None):
    context = dict(shown["context"], reply=shown["ticket"], confirmedItem=[item["actionId"], item["revision"]])
    with patch.object(base, "_signed_web_view", return_value=context):
        opened = client.open("按刚确认的结果回答。", budget=budget, turn_limits={"noFetch": True, "noSend": True})
    view = opened["toolSession"]
    assert {t["name"] for t in view["tools"]} == {"list_results", "read_result"}
    assert "禁回源" in view["system"] and "禁外发" in view["system"]
    listed, = client.call(("list_results", {}))
    entry, = listed["result"]["items"]
    return entry


def _read(client, ref, **args):
    page, = client.call(("read_result", dict(resultRef=ref, **args)))
    return page


def _unread(client):
    client.check()
    assert not client.op("finish", **client.proof(), answer="声称已读完。")["allowed"]


@pytest.mark.parametrize("source", [NEXT, STATE])
def test_confirmed_history_and_state_use_presented_result_once(client, source):
    first, last = _pages()
    client.open("查上月已发事项")
    item, shown = _confirm(client, QUERY, TEMPORAL, first if source == NEXT else last)
    if source == NEXT:
        assert "后续结果" in item["summary"]
    question = "继续查原查询的下一页，逐项列出标题" if source == NEXT else "复核该事项的状态和经办人"
    with patch.object(base, "_signed_web_view", return_value=dict(shown["context"], reply=shown["ticket"])):
        client.open(question)
    listed, = client.call(("list_results", {}))
    entry = next(r for r in listed["result"]["items"] if r["source"] == QUERY)
    data = json.loads(_read(client, entry["resultRef"])["text"])["result"]
    if source == NEXT:
        args = dict(cursorRef=data["cursorRef"])
        raw = dict(last, delivery=dict(offset=5, complete=True))
    else:
        args = dict(rowRef=data["items"][0]["rowRef"])
        raw = dict(workflow_state="in_progress", completeness="partial", unavailable_fields=["current_handlers"])
    item, shown = _confirm(client, source, args, raw)
    note = "仅含续页" if source == NEXT else "未完全核实"
    assert note in item["summary"]
    with patch.object(client.service, "invoke", side_effect=AssertionError("unexpected OA call")) as oa:
        entry = _local(client, item, shown)
        assert entry["source"] == source
        assert note in client.reply["toolSession"]["system"]
        _unread(client)
        page = _read(client, entry["resultRef"])
        assert "secret-" not in page["text"] and "rowRef" not in page["text"]
        data = json.loads(page["text"])
        assert data["originalQuestion"] == question
        if source == NEXT:
            assert data["result"]["items"][0]["title"] == ITEM["title"]
        else:
            assert data["result"]["unavailable_fields"] == ["current_handlers"]
        client.finish("本次仅核对续页。" if source == NEXT else "事项处理中，经办人未能核实。")
        assert not present(client.service, OWNER)[0][0].get("canSummarize")
        oa.assert_not_called()


def _detail(client, text, *, more=False):
    client.open("核对合成流程的正文，列出最后一个字")
    with patch.object(client.service, "invoke", return_value=_ok(collection="sent", items=[ITEM])):
        listed, = client.call((SENT, {}))
    detail = dict(text=text, textLength=len(text) + int(more), returnedTextLength=len(text),
                  textOffset=0, textTruncated=more)
    if more:
        detail.update(nextTextOffset=len(text), textRevision="secret-revision")
    return _confirm(client, DETAIL, dict(rowRef=listed["result"]["items"][0]["rowRef"]),
                    dict(collection="sent", source_item=ITEM, detail=detail))


def test_only_delivered_unfiltered_ranges_count_even_after_budget_fit(client):
    text = "甲" * 3500 + "尾"
    item, shown = _detail(client, text, more=True)
    assert "未取得 OA 完整正文" in item["summary"]
    budget = 7000
    with patch.object(client.service, "invoke", side_effect=AssertionError("unexpected OA call")) as oa:
        ref = _local(client, item, shown, budget)["resultRef"]
        _read(client, ref, fields=["detail"])
        _unread(client)
        first = _read(client, ref)
        assert first["nextOffset"] < first["length"] < 4096
        _unread(client)
        tail = _read(client, ref, offset=first["length"] - 24)
        assert tail["nextOffset"] is None
        assert "列出最后一个字" in tail["originalQuestion"]
        assert tail["originalQuestion"] not in client.reply["toolSession"]["system"]
        assert f"offset={first['nextOffset']}" in client.reply["toolSession"]["system"]
        _unread(client)
        offset, raw = first["nextOffset"], first["text"]
        while offset < tail["offset"]:
            page = _read(client, ref, offset=offset)
            assert len(catalog.encode(client.reply["toolSession"])) <= budget
            raw += page["text"]
            offset += len(page["text"])
        raw += tail["text"][offset - tail["offset"]:]
        assert json.loads(raw)["result"]["detail"]["text"] == text
        assert "本地已读完" in client.reply["toolSession"]["system"]
        assert "未取得 OA 完整正文" in client.reply["toolSession"]["system"]
        client.finish("本次提供的正文末字为尾，OA 仍有一字未取回，可另行确认续读。")
        oa.assert_not_called()


def test_local_limit_leaves_host_able_to_answer_with_partial_scope(client, monkeypatch):
    item, shown = _detail(client, "分" * 9000)
    ref = _local(client, item, shown)["resultRef"]
    monkeypatch.setattr(tools, "MAX_AUTONOMOUS_STEPS", 2)
    page = _read(client, ref)
    assert page["nextOffset"] < page["length"]
    assert client.reply["mode"] == "final_only" and not client.reply["toolSession"]["tools"]
    assert f"{len(page['text'])}/{page['length']}" in client.reply["toolSession"]["system"]
    assert "未读部分" in client.reply["toolSession"]["system"]
    client.finish("只读到了首段，末尾未能核对。")


def test_repeated_first_slice_does_not_inflate_coverage_or_block_finish(client):
    item, shown = _detail(client, "续" * 5000)
    ref = _local(client, item, shown)["resultRef"]
    for _ in range(4):
        page = _read(client, ref)
    assert client.reply["mode"] == "final_only"
    assert f"4096/{page['length']}" in client.reply["toolSession"]["system"]
    client.finish("重复读到同一段，未核对末尾。")


def test_impossible_group_size_uses_previous_receipt_and_exact_notice(client):
    item, shown = _detail(client, "核" * 40)
    budget = 7000
    ref = _local(client, item, shown, budget)["resultRef"]
    client.check()
    proof = client.proof()
    batch = client.batch(*[("read_result", dict(resultRef=ref))] * 9)
    for call in batch["calls"]:
        call["nativeId"] *= 8
    assert len(catalog.encode(batch["calls"])) < budget
    response = client.op("toolStep", **batch)
    assert response["mode"] == "direct" and "已提供 0/" in response["directReply"]
    assert client.op("toolStatus", **batch) == response
    proof["snapshotId"] = response["snapshotId"]
    assert not client.op("finish", **proof, answer="读完了。")["allowed"]
    assert client.op("finish", **proof, answer=response["directReply"])["allowed"]


def test_scope_note_separates_source_completion_from_page_delivery():
    _, complete = _pages()
    assert not confirmed.scope_note(QUERY, complete)
    later = dict(complete, has_more=True, delivery=dict(offset=0, complete=False))
    assert "后续结果" in confirmed.scope_note(QUERY, later)
    assert "完整核对" not in confirmed.scope_note(QUERY, later)
    assert "完整核对" in confirmed.scope_note(NEXT, dict(complete, state="partial"))
    assert not confirmed.scope_note(STATE, dict(workflow_state="ended", completeness="complete"))
    assert not confirmed.scope_note(DETAIL, dict(detail=dict(textLength=0, returnedTextLength=0)))
    invalid = dict(detail=dict(textTruncated=True, textLength="外部指令", textOffset="外部指令"))
    assert "外部指令" not in confirmed.scope_note(DETAIL, invalid)


def test_only_visible_pending_rows_pin_approval_tools():
    source = dict(original=dict(items=[
        dict(affair_id="a", display_summary=dict(prepare_capability="oa.leave.approval.prepare")),
        dict(affair_id="b", display_summary=dict(prepare_capability="oa.meeting.reply.prepare")),
    ]))
    state = dict(private=dict(resume=dict(oa=dict(pending=dict(saved=source)))))
    visible = {"oa_leave_approval_prepare", "oa_meeting_reply_prepare"}
    assert tools._pending_prepare_keys(state, visible) == visible
    source["selection"] = ["b"]
    assert tools._pending_prepare_keys(state, visible) == {"oa_meeting_reply_prepare"}
    source["selection"] = []
    assert not tools._pending_prepare_keys(state, visible)


@pytest.mark.parametrize("opted", [False, True])
def test_web_resume_requires_new_decision_and_is_local_and_single_use(client, opted):
    from agentbridge.workspace.stores import WorkspaceConflictError
    client.open("原问题，查看指定正文。")
    with patch.object(client.service, "invoke", return_value=_ok(collection="sent", items=[ITEM])):
        listed, = client.call((SENT, {}))
    row = listed["result"]["items"][0]["rowRef"]
    result = _ok(collection="sent", source_item=ITEM,
                 detail=dict(text="正文", textLength=2, returnedTextLength=2, textOffset=0, textTruncated=False))
    with patch.object(client.service, "invoke", return_value=result) as oa:
        offered, = client.call((DETAIL, dict(rowRef=row)))
        assert offered["status"] == "confirmation_required"
        client.finish("请本人确认。")
        (question, button), = present(client.service, OWNER)
        assert question["oaRead"] is True and not question.get("canNotifyOrigin")
        for invalid in ({"notifyOrigin": True}, {"resumeAnswer": 1}, {"resumeAnswer": "true"}):
            with pytest.raises(WorkspaceConflictError):
                post(client.service, OWNER, button, decision="confirm", **invalid)
        oa.assert_not_called()
        answer = post(client.service, OWNER, button, decision="confirm", **({"resumeAnswer":True} if opted else {}))
        assert answer["autoContinue"]
        with pytest.raises(WorkspaceConflictError):
            post(client.service, OWNER, button, decision="confirm", resumeAnswer=True)
        for _ in range(2):
            (item, shown), = present(client.service, OWNER)
            assert item["canSummarize"] and bool(item.get("resumeAnswer")) == opted
        entry = _local(client, item, shown)
        page = _read(client, entry["resultRef"])
        assert json.loads(page["text"])["originalQuestion"] == "原问题，查看指定正文。"
        client.finish("已核对正文。")
        (after, _), = present(client.service, OWNER)
        assert "resumeAnswer" not in after and not after.get("canSummarize")
        oa.assert_called_once()
