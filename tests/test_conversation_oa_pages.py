"""One signed decision, real operation/idempotency store, synthetic OA page responses."""
import json
from unittest.mock import patch

import pytest

from agentbridge.core import conversation_oa_pages as pages
from agentbridge.core import conversation_tool_oa as oa
from tests import test_conversation_oa_notice as notices, test_conversation_proposals as base
from tests.support.native_tool_scenarios import OWNER
from tests.support.web_items import post, present
from tests.test_conversation_confirmed_oa_read import client, direct_client, _local, _read
from tests.test_conversation_oa_notice import route, lab, paired, shared_oa, chats, ephemeral_key
from tests.test_native_tool_oa import DETAIL, ITEM, NEXT, OPINIONS, QUERY, SENT, STATE, TEMPORAL, _ok, _pages


def _offer(client, *, key=DETAIL, **args):
    client.open("请逐段核对同一版正文" if key == DETAIL else "查上月已发事项，包括后续结果页")
    if key == DETAIL:
        with patch.object(client.service, "invoke", return_value=_ok(collection="sent", items=[ITEM])):
            listed, = client.call((SENT, {}))
        args = dict({"rowRef": listed["result"]["items"][0]["rowRef"], "text_limit": 2}, **args)
    elif key == QUERY:
        args = dict(TEMPORAL, **args)
    args.setdefault("readThrough", True)
    with patch.object(client.service, "invoke") as downstream:
        offer, = client.call((key, args))
        assert offer["status"] == "confirmation_required"
        client.finish("请核对范围。")
        (item, button), = present(client.service, OWNER)
        assert ("调用" in item["summary"]) is args["readThrough"]
        downstream.assert_not_called()
    return button


def _part(text, offset=0, total=6, revision="private-version"):
    end = offset + len(text)
    return dict(collection="sent", source_item=ITEM, detail=dict(
        title=ITEM["title"], text=text, textTruncated=offset > 0 or end < total,
        textOffset=offset, returnedTextLength=len(text), textLength=total, textRevision=revision,
        nextTextOffset=end if end < total else None))


def _saved(client):
    (item, shown), = present(client.service, OWNER)
    assert item["canSummarize"]
    with patch.object(client.service, "invoke", side_effect=AssertionError("no OA in local turn")) as downstream:
        entry = _local(client, item, shown)
        text, offset = "", 0
        while offset is not None:
            page = _read(client, entry["resultRef"], offset=offset)
            text += page["text"]
            offset = page["nextOffset"]
        assert "private-" not in text and "secret-" not in text
        client.finish("仅核对本次取得的内容。")
        downstream.assert_not_called()
    return json.loads(text)["result"]


def _confirm(client, button, responses):
    with patch.object(client.service, "_invoke_adapter", side_effect=responses) as downstream:
        res = post(client.service, OWNER, button, decision="confirm")
    assert res["state"] == "completed" and res["autoContinue"]
    return res["result"], [c.kwargs["arguments"] for c in downstream.call_args_list]


def test_same_edition_detail_and_one_local_answer(client):
    button = _offer(client)
    out, requests = _confirm(client, button, [_part("正文"), _part("第二", 2), _part("段落", 4)])
    assert out["status"] == "succeeded" and len(requests) == 3
    assert "readThrough" not in str(requests)
    assert requests[0] == dict(collection="sent", affair_id=ITEM["affair_id"], text_limit=2)
    for i in (1, 2):
        assert requests[i] == dict(requests[0], text_offset=2 * i, expected_text_revision="private-version")
    operations = client.rows("SELECT request_id, idempotency_key FROM operations WHERE capability_name='oa.workflow.detail.get'")
    assert len({op["idempotency_key"] for op in operations}) == 3
    assert all(op["request_id"] == op["idempotency_key"] for op in operations)
    result = _saved(client)
    assert result["detail"]["text"] == "正文第二段落" and not result["detail"]["textTruncated"]
    assert result["readThrough"]["complete"] and result["readThrough"]["count"] == 6


def test_no_opt_in_still_one_call(client):
    out, requests = _confirm(client, _offer(client, readThrough=False), [_part("正文")])
    assert len(requests) == 1 and "readThrough" not in requests[0]
    assert "readThrough" not in out["result"]
    assert _saved(client)["detail"]["text"] == "正文"


@pytest.mark.parametrize("fault", ["version", "identity", "offset", "length", "failure"])
def test_no_unproven_page_appended(client, fault):
    button = _offer(client)
    second = _part("错误", 2)
    if fault == "identity":
        second["source_item"] = dict(ITEM, affair_id="another")
    elif fault == "version":
        second["detail"]["textRevision"] = "private-other"
    elif fault == "offset":
        second["detail"]["textOffset"] = 3
    elif fault == "length":
        second["detail"]["returnedTextLength"] = 1
    else:
        second = ValueError("private-error")
    out, requests = _confirm(client, button, [_part("首段"), second])
    assert out["status"] == "partial" and len(requests) == 2
    result = _saved(client)
    assert result["detail"]["text"] == "首段" and result["detail"]["textTruncated"]
    assert result["readThrough"]["pages"] == 1 and not result["readThrough"]["complete"]


def _history():
    first, end = _pages()
    middle = dict(end, delivery=dict(offset=0, complete=False), has_more=True,
                  total=2, next_cursor="secret-next", replay_cursor=first["next_cursor"])
    end = dict(end, delivery=dict(offset=1, complete=True), total=2, replay_cursor=middle["next_cursor"],
               items=[dict(ITEM, title="合成流程另一记录")])
    return [first, middle, end]


@pytest.mark.parametrize("question", ["核对第一项正文和第二项意见", "请按清单看第一条正文、第二条意见。"])
def test_direct_read_through_and_another_row_in_one_step(direct_client, question):
    client = direct_client
    tools = client.open(question)["toolSession"]["tools"]
    assert all("无需额外确认" in tool["description"] for tool in tools if tool["name"] in oa._MAY_MARK_READ)
    other = dict(ITEM, title="合成流程乙", affair_id="secret-other")
    with patch.object(client.service, "invoke", return_value=_ok(collection="sent", items=[ITEM, other])):
        listed, = client.call((SENT, {}))
    first, second = listed["result"]["items"]
    opinions = dict(collection="sent", source_item=other, items=[dict(handler="甲", opinion="合成意见")])
    with patch.object(client.service, "_invoke_adapter", side_effect=[
            _part("合成"), _part("核对", 2), _part("正文", 4), opinions]) as downstream:
        text, comments = client.call((DETAIL, dict(rowRef=first["rowRef"], readThrough=True, text_limit=2)),
                                     (OPINIONS, dict(rowRef=second["rowRef"])))
    assert text["status"] == comments["status"] == "succeeded"
    assert text["result"]["detail"]["text"] == "合成核对正文"
    assert text["result"]["readThrough"]["pages"] == 3
    assert comments["result"]["items"][0]["opinion"] == "合成意见"
    calls = [c.kwargs["arguments"] for c in downstream.call_args_list]
    assert [c["affair_id"] for c in calls] == [ITEM["affair_id"]] * 3 + [other["affair_id"]]
    assert [c.get("text_offset") for c in calls] == [None, 2, 4, None]
    assert "secret-" not in str([text, comments])
    assert not client.rows("SELECT 1 FROM conversation_actions")
    client.finish("已按原项核对正文和意见。")


@pytest.mark.parametrize("fault", ["unknown", "revision"])
def test_direct_partial_read_does_not_replay_or_append_unproven_data(direct_client, fault):
    client = direct_client
    client.open("读取原流程完整正文")
    with patch.object(client.service, "invoke", return_value=_ok(collection="sent", items=[ITEM])):
        listed, = client.call((SENT, {}))
    ref = listed["result"]["items"][0]["rowRef"]
    second = RuntimeError() if fault == "unknown" else _ok(**_part("错误", 2, revision="private-other"))
    with patch.object(client.service, "invoke", side_effect=[_ok(**_part("首段")), second]) as downstream:
        result, = client.call((DETAIL, dict(rowRef=ref, text_limit=2, readThrough=True)))
        assert downstream.call_count == 2
    assert result["status"] == "partial" and result["result"]["detail"]["text"] == "首段"
    assert result["result"]["readThrough"]["stopReason"] == (
        pages.UNKNOWN if fault == "unknown" else pages.SOURCE_CHANGED)
    assert not client.rows("SELECT 1 FROM conversation_actions")


def test_unresolved_direct_first_page_never_replays(direct_client):
    client = direct_client
    client.open("查询上月已发事项")
    with patch.object(client.service, "invoke", side_effect=RuntimeError()) as downstream:
        result, = client.call((QUERY, dict(TEMPORAL, readThrough=True)))
        downstream.assert_called_once()
    assert result["status"] == "unknown" and result["effectUnknown"] and "勿重复" in result["nextStep"]
    assert "result" not in result and not client.rows("SELECT 1 FROM conversation_actions")


@pytest.mark.parametrize("through", [True, False])
def test_direct_history_pages_keep_one_query_without_confirmation(direct_client, through):
    client = direct_client
    client.open("查上月已发事项，核对状态")
    pages = _history()
    pages[-1]["items"][0]["target_ref"] = "secret-last-target"
    with patch.object(client.service, "_invoke_adapter", side_effect=pages) as downstream:
        page, = client.call((QUERY, dict(TEMPORAL, readThrough=through)))
        if not through:
            for _ in range(2):
                page, = client.call((NEXT, dict(cursorRef=page["result"]["cursorRef"])))
        assert page["result"]["mayMarkRead"] and not page["result"]["has_more"]
        assert page["status"] == "succeeded"
        item = page["result"]["items"][-1]
    with patch.object(client.service.business_watch, "state",
                      return_value=dict(workflow_state="ended", completeness="complete")) as lookup:
        state, = client.call((STATE, dict(rowRef=item["rowRef"])))
        assert state["result"]["workflow_state"] == "ended"
        lookup.assert_called_once()
        assert lookup.call_args.args == (OWNER, "secret-last-target")
    args = [c.kwargs["arguments"] for c in downstream.call_args_list]
    assert [c.get("cursor") for c in args] == [None, "secret-cursor", "secret-next"]
    assert not client.rows("SELECT 1 FROM conversation_actions")


def test_history_distinguishes_scan_and_delivery_and_preserves_records(client):
    button = _offer(client, key=QUERY, keyword="合成")
    out, requests = _confirm(client, button, _history())
    assert [r.get("cursor") for r in requests] == [None, "secret-cursor", "secret-next"]
    assert requests[0]["keyword"] == "合成" and "readThrough" not in requests[0]
    assert out["status"] == "succeeded" and "cursorRef" not in out["result"]
    result = _saved(client)
    assert result["delivery"] == dict(offset=0, complete=True)
    assert result["readThrough"]["pages"] == 3
    assert [i["title"] for i in result["items"]] == [ITEM["title"], "合成流程另一记录"]


@pytest.mark.parametrize("fault", ["source", "repeat", "gap", "limit"])
def test_history_stops_at_proven_boundary(client, fault):
    first, middle, last = _history()
    if fault == "source":
        last["query_id"] = "private-another"
    elif fault == "repeat":
        last.update(has_more=True, total=3, next_cursor=first["next_cursor"])
    elif fault == "gap":
        last["delivery"]["offset"] = 2
    else:
        middle["total"] = 3
        last.update(has_more=True, total=3, next_cursor="secret-more", delivery=dict(offset=1, complete=False))
    out, requests = _confirm(client, _offer(client, key=QUERY), [first, middle, last])
    assert out["status"] == "partial" and len(requests) == 3
    result = _saved(client)
    assert len(result["items"]) == (2 if fault == "limit" else 1)
    assert result["has_more"] and not result["delivery"]["complete"]
    assert result["readThrough"]["stopReason"] == (pages.CALL_LIMIT if fault == "limit" else pages.SOURCE_CHANGED)


class _Crash(BaseException):
    pass


def _age(client):
    with client.store._connect() as db:
        db.execute("UPDATE conversation_actions SET updated=updated-100 WHERE state='executing'")


@pytest.mark.parametrize("fault", ["before", "after", "lost", "expired"])
def test_interruption_reconciles_only_recorded_pages_and_never_reissues(client, fault):
    service = client.service
    button = _offer(client)
    invoke = service.invoke

    def interrupt(**kwargs):
        if kwargs["arguments"].get("text_offset"):
            if fault == "before":
                raise _Crash
            invoke(**kwargs)
            if fault == "lost":
                raise TimeoutError
            raise _Crash
        return invoke(**kwargs)

    with patch.object(service, "_invoke_adapter", side_effect=[_part("首段"), _part("二段", 2)]) as downstream, \
            patch.object(service, "invoke", side_effect=interrupt):
        if fault == "lost":
            response = post(service, OWNER, button, decision="confirm")
            assert response["state"] == "completed" and response["result"]["status"] == "partial"
        else:
            with pytest.raises(_Crash):
                post(service, OWNER, button, decision="confirm")
            assert pages.recover(service) == 0
            if fault == "expired":
                service.sessions.mark_expired(service.sessions.find(user_subject=OWNER, system_id="oa")["session_id"])
            _age(client)
            assert pages.recover(service) == 1
        assert pages.recover(service) == 0
        assert downstream.call_count == (1 if fault == "before" else 2)
    effect, = client.rows("SELECT state FROM conversation_effects WHERE kind='oa_workflow_detail_get'")
    assert effect["state"] == ("unknown" if fault in ("before", "expired") else "completed")
    if fault == "expired":
        assert not client.rows("SELECT * FROM conversation_result_versions WHERE slot=1")
        return
    result = _saved(client)
    assert result["detail"]["text"] == ("首段" if fault == "before" else "首段二段")
    assert result["readThrough"]["stopReason"] == (pages.UNKNOWN if fault == "before" else pages.INTERRUPTED)


def test_lost_unknown_followup_marks_effect_unknown(client):
    button = _offer(client)
    with patch.object(client.service, "invoke", side_effect=[_ok(**_part("首段")), RuntimeError()]) as downstream:
        response = post(client.service, OWNER, button, decision="confirm")
        assert response["state"] == "completed" and response["result"]["effectUnknown"]
        assert downstream.call_count == 2
    assert client.rows("SELECT state FROM conversation_effects WHERE kind='oa_workflow_detail_get'") == [dict(state="unknown")]
    result = _saved(client)
    assert result["detail"]["text"] == "首段"
    assert "未重试" in result["readThrough"]["notice"]


def test_new_instruction_during_page_freezes_prior_fragment(client):
    button = _offer(client)
    calls = []

    def downstream(**kwargs):
        calls.append(kwargs)
        if len(calls) == 1:
            return _part("首段")
        client.open("停止读取，改看其他问题")
        client.finish("已收到新的要求。")
        return _part("二段", 2)

    out, requests = _confirm(client, button, downstream)
    assert len(requests) == 2
    assert out["status"] == "partial" and out["result"]["readThrough"]["stopReason"] == pages.SCOPE_CHANGED
    assert _saved(client)["detail"]["text"] == "首段"


@pytest.mark.parametrize("kind", ["text", "deadline"])
def test_caps_do_not_advance_past_authorization(client, monkeypatch, kind):
    if kind == "text":
        monkeypatch.setattr(pages, "MAX_TEXT", 3)
    else:
        monkeypatch.setattr(pages, "MAX_SECONDS", pages.NEXT_CALL_RESERVE)
    out, requests = _confirm(client, _offer(client), [_part("首段"), _part("续", 2)])
    if kind == "text":
        assert requests[1]["text_limit"] == 1
    else:
        assert len(requests) == 1
    assert out["status"] == "partial"
    result = _saved(client)
    assert result["readThrough"]["stopReason"] == (pages.SIZE_LIMIT if kind == "text" else pages.TIME_LIMIT)


def test_unsupported_and_prohibited_calls_never_get_a_read_through_plan():
    assert pages.plan({}, STATE, dict(readThrough=True)) is None
    assert pages.plan({}, QUERY, {}) is None
    for restriction in ("noFetch", "previewOnly"):
        with pytest.raises(PermissionError):
            pages.plan(dict(route=dict(autonomy=True, oa=True), limits={restriction: True}), DETAIL,
                       dict(rowRef="1" * 32, readThrough=True))
    with pytest.raises(ValueError):
        oa.validate(DETAIL, dict(rowRef="1" * 32, readThrough=True, text_limit=0))
    with pytest.raises(ValueError):
        oa.validate(STATE, dict(rowRef="1" * 32, readThrough=True))


@pytest.mark.parametrize("notify", [False, True])
def test_frozen_tg_decision_carries_only_explicit_options_and_issues_nothing(route, notify):
    op, opened, *_ = route.tg("按原题核对内部明细。")
    view, (offer,) = notices._group(op, opened, (QUERY, dict(TEMPORAL, readThrough=True)))
    assert offer["status"] == "confirmation_required"
    notices._answer(op, view)
    (item, button), = present(route.service, notices.OWNER)
    assert item.get("canNotifyOrigin")
    fields = dict(notifyOrigin=True, resumeAnswer=True) if notify else {}
    with patch.object(route.service, "invoke", side_effect=[_ok(**_history()[0]), _Crash]) as reader:
        with pytest.raises(_Crash):
            post(route.service, notices.OWNER, button, decision="confirm", **fields)
        with route.service.workspace._connect() as db:
            db.execute("UPDATE conversation_actions SET updated=updated-100 WHERE state='executing'")
        assert pages.recover(route.service) == 1
        assert reader.call_count == 2 and not route.claim()
    (control,) = present(route.service, notices.OWNER)
    assert bool(control[0].get("resumeAnswer")) == notify
    notices._read(route, control)
    assert bool(route.claim()) == notify


def test_explicit_next_page_uses_original_cursor_and_no_new_query(client):
    first, middle, end = _history()
    button = _offer(client, key=QUERY, readThrough=False)
    _confirm(client, button, [first])
    (_, shown), = present(client.service, OWNER)
    with patch.object(base, "_signed_web_view", return_value=dict(shown["context"], reply=shown["ticket"])):
        client.open("按原条件续读后续记录。")
    listed, = client.call(("list_results", {}))
    saved = next(e for e in listed["result"]["items"] if e["source"] == QUERY)
    prior = json.loads(_read(client, saved["resultRef"])["text"])["result"]
    proposal, = client.call((NEXT, dict(cursorRef=prior["cursorRef"], readThrough=True)))
    assert proposal["status"] == "confirmation_required"
    client.finish("请确认按原条件继续。")
    (_, button), = present(client.service, OWNER)
    out, requests = _confirm(client, button, [middle, end])
    assert requests == [{"cursor": first["next_cursor"]}, {"cursor": middle["next_cursor"]}]
    assert out["status"] == "succeeded" and len(_saved(client)["items"]) == 2


def test_history_row_budget_does_not_consume_unapproved_cursor(client, monkeypatch):
    first, middle, end = _history()
    monkeypatch.setattr(pages, "MAX_ROWS", 1)
    out, requests = _confirm(client, _offer(client, key=QUERY, limit=1), [first, middle, end])
    assert len(requests) == 2 and out["status"] == "partial"
    assert out["result"]["readThrough"]["stopReason"] == pages.SIZE_LIMIT
    assert "cursorRef" in out["result"]
    assert len(_saved(client)["items"]) == 1


@pytest.mark.parametrize("partial", [False, True])
def test_expiry_never_recommends_repeating_an_unknown_read(client, partial):
    import time
    from tests.support.web_items import _workspace
    from agentbridge.core import conversation_actions

    button = _offer(client)
    responses = ([_ok(**_part("首段"))] if partial else []) + [RuntimeError()]
    with patch.object(client.service, "invoke", side_effect=responses):
        post(client.service, OWNER, button, decision="confirm")
    with client.service.tasks._connect() as db:
        db.execute("UPDATE conversation_actions SET expires=? WHERE kind='confirm'", (time.time() - 1,))
        conversation_actions.expire(db, time.time())
        db.commit()
    item = _workspace(client.service, OWNER)["messages"][-1]["items"][0]
    assert "勿重复" in item["summary"] and "首段" not in item["summary"]
    assert not item.get("canSummarize")


@pytest.mark.parametrize("through,rows,details", [(False, 1000, 5), (True, 3000, 15)])
def test_history_discloses_source_access_separately(client, through, rows, details):
    _offer(client, key=QUERY, limit=1, readThrough=through)
    (item, _), = present(client.service, OWNER)
    assert f"扫描 {rows} 条" in item["summary"] and f"最多 {details} 条详情" in item["summary"]
    assert "已发" in item["summary"] and "sent" not in item["summary"]


def test_recovery_does_not_finalize_slow_inflight_read(client):
    button = _offer(client, text_limit=4)
    invoke = client.service.invoke
    replies = [_part("首段中间"), _part("末尾", 4)]

    def delayed(**kwargs):
        _age(client)
        assert pages.recover(client.service) == 0
        reply = invoke(**kwargs)
        assert pages.recover(client.service) == 0
        return reply

    with patch.object(client.service, "invoke", side_effect=delayed):
        result, calls = _confirm(client, button, replies)
    assert len(calls) == 2 and result["result"]["detail"]["text"] == "首段中间末尾"
    assert pages.recover(client.service) == 0


def test_new_confirmation_recovers_only_contiguous_text_and_original_question(client):
    first = _offer(client, readThrough=False)
    _confirm(client, first, [_part("首段")])
    assert _saved(client)["detail"]["text"] == "首段"
    with patch.object(base, "_signed_web_view", return_value=present(client.service, OWNER)[0][1]["context"]):
        client.open("请继续。")
    listing, = client.call(("list_results", {}))
    entry, = listing["result"]["items"]
    ref = json.loads(_read(client, entry["resultRef"])["text"])["result"]["rowRef"]
    offer, = client.call((DETAIL, dict(rowRef=ref, continueText=True, readThrough=True)))
    assert offer["status"] == "confirmation_required"
    client.finish("请确认续读。")
    _confirm(client, present(client.service, OWNER)[-1][1], [_part("中间末尾", 2)])
    saved = _local(client, *present(client.service, OWNER)[-1])
    data = json.loads(_read(client, saved["resultRef"])["text"])
    assert data["originalQuestion"] == "请逐段核对同一版正文"
    assert data["result"]["detail"]["text"] == "首段中间末尾"
    assert data["result"]["readThrough"]["complete"]


def test_partial_history_title_only_with_retrieved_rows(client, monkeypatch):
    from agentbridge.core import conversations as conv
    with client.service.workspace._connect() as db:
        db.execute("UPDATE conversation_directory SET source='placeholder'")
        db.execute("UPDATE conversations SET title='新对话'")
    first, middle, _ = _history()
    monkeypatch.setattr(pages, "MAX_ROWS", 1)
    offered = _offer(client, key=QUERY, limit=1)
    out, _ = _confirm(client, offered, [first, middle])
    assert out["status"] == "partial" and out["result"]["items"]
    with client.service.workspace._connect() as db:
        view = conv.view(db, OWNER, conv.endpoints(db, OWNER), service=client.service)
    assert view["activeDirectory"]["title"].startswith("OA 历史 · ")
