"""Same-row confirmations via signed workspace items and real autonomous tool sessions."""
import json
from unittest.mock import patch

import pytest

from agentbridge.core import conversation_confirmed_read as confirmed
from agentbridge.core.store_transactions import store_transaction
from agentbridge.workspace.stores import WorkspaceConflictError
from tests import test_conversation_proposals as base
from tests.support.native_tool_scenarios import OWNER
from tests.support.web_items import post, present
from tests.test_conversation_confirmed_oa_read import _local, _read, _unread, client  # noqa: F401
from tests.test_native_tool_oa import DETAIL, ITEM, OPINIONS, SENT, STATE, QUERY, TEMPORAL, _ok, _pages

QUESTION = "核对合成流程正文及审批意见，对照说明。"
OTHER = dict(ITEM, affair_id="secret-other", date="2026-11-04")


def _ask(client, *, split=False, extra=False, separate=False):
    view = client.open(QUESTION)["toolSession"]
    assert "分别申请" in view["system"]
    with patch.object(client.service, "invoke", return_value=_ok(collection="sent", items=[ITEM, OTHER])) as oa:
        listing, = client.call((SENT, {}))
        first, second = listing["result"]["items"]
        args = dict(rowRef=first["rowRef"])
        requests = [(DETAIL, args), (OPINIONS, dict(rowRef=second['rowRef']) if separate else args)]
        if extra:
            requests += [(DETAIL, args), (OPINIONS, dict(rowRef=second["rowRef"]))]
        offers = [client.call(c)[0] for c in requests] if split else client.call(*requests)
        assert all(r["status"] == "confirmation_required" and not r["executed"] for r in offers)
        client.finish("两项请分别确认。")
        oa.assert_called_once()
    return present(client.service, OWNER)


def _accept(client, button, key, *, item=ITEM):
    result = {
        DETAIL: _ok(collection="sent", source_item=item, detail=dict(text="合成正文", textOffset=0,
                    textLength=5, returnedTextLength=4, textTruncated=True,
                    nextTextOffset=4, textRevision="secret-revision")),
        OPINIONS: _ok(collection="sent", source_item=item, count=1, items=[dict(handler="甲", opinion="请补附件")]),
        STATE: _ok(workflow_state="in_progress", completeness="partial", unavailable_fields=["current_handlers"]),
    }[key]
    with patch.object(client.service, "invoke", return_value=result) as oa:
        reply = post(client.service, OWNER, button, decision="confirm")
        assert reply["state"] == "completed"
        oa.assert_called_once()
    return reply.get("autoContinue", False)


def _summary(client, shown):
    with patch.object(client.service, "invoke", side_effect=AssertionError("local summary fetched OA")) as oa:
        ref = _local(client, *shown)["resultRef"]
        _unread(client)
        page = _read(client, ref)
        assert page["nextOffset"] is None
        assert "rowRef" not in page["text"] and "secret-" not in page["text"]
        data = json.loads(page["text"])
        assert data["originalQuestion"] == QUESTION
        client.finish("已按原题核对获准范围。")
        oa.assert_not_called()
        return data["result"]["steps"]


@pytest.mark.parametrize("split,reverse", [(False, False), (True, True)])
def test_both_sources_once_in_plan_order_and_continue_after_local_answer(client, split, reverse):
    (_, detail), (_, opinions) = _ask(client, split=split)
    order = [(detail, DETAIL), (opinions, OPINIONS)]
    if reverse:
        order.reverse()
    assert not _accept(client, *order[0])
    assert _accept(client, *order[1])
    shown = present(client.service, OWNER)
    anchor = shown[0 if reverse else 1]
    first, second = _summary(client, anchor)
    assert [first["source"], second["source"]] == [DETAIL, OPINIONS]
    assert first["result"]["detail"]["text"] == "合成正文"
    assert second["result"]["items"][0]["opinion"] == "请补附件"
    assert all(not item.get("canSummarize") for item, _ in present(client.service, OWNER))
    with pytest.raises(WorkspaceConflictError):
        _local(client, *shown[1 if reverse else 0])
    # The latest turn is a summary with no OA tool call. Recover both exact
    # results and the detail's own version/offset, never the opinion's copy.
    rendered = present(client.service, OWNER)[0][1]["context"]
    with patch.object(base, "_signed_web_view", return_value=rendered):
        client.open("继续看这张单的下一段。")
    listed, = client.call(("list_results", {}))
    entries = listed["result"]["items"]
    assert {e["source"] for e in entries} == {DETAIL, OPINIONS}
    ref = next(e["resultRef"] for e in entries if e["source"] == DETAIL)
    row_ref = json.loads(_read(client, ref)["text"])["result"]["rowRef"]
    offer, = client.call((DETAIL, dict(rowRef=row_ref, continueText=True)))
    assert offer["status"] == "confirmation_required"
    client.finish("请本人确认续读。")
    (_, button), = present(client.service, OWNER)
    with patch.object(client.service, "invoke", return_value=_ok(collection="sent", source_item=ITEM,
            detail=dict(text="尾", textOffset=4, textRevision="secret-revision"))) as oa:
        assert post(client.service, OWNER, button, decision="confirm")["state"] == "completed"
        assert oa.call_args.kwargs["arguments"] == dict(collection="sent", affair_id=ITEM["affair_id"],
                                                        expected_text_revision="secret-revision", text_offset=4)


@pytest.mark.parametrize("state", ["waiting", "rejected"])
def test_partial_summary_never_reads_pending_or_rejected_then_only_new_result_can_continue(client, state):
    (_, detail), (_, opinions) = _ask(client)
    assert not _accept(client, detail, DETAIL)
    if state == "rejected":
        assert post(client.service, OWNER, opinions, decision="reject")["state"] == state
    first, second = _summary(client, present(client.service, OWNER)[0])
    assert first["status"] == "completed"
    assert second == dict(source=OPINIONS, status=state)
    assert len(client.rows("SELECT action_id FROM conversation_effects")) == 1
    assert not present(client.service, OWNER)[0][0].get("canSummarize")
    if state == "waiting":
        assert _accept(client, present(client.service, OWNER)[1][1], OPINIONS)
        assert all(step["status"] == "completed" for step in _summary(client, present(client.service, OWNER)[1]))
        assert len(client.rows("SELECT action_id FROM conversation_effects")) == 2


def test_duplicate_call_and_same_title_different_row_do_not_expand_scope(client):
    (_, detail), (_, opinions), (_, other) = _ask(client, extra=True)
    assert not _accept(client, detail, DETAIL)
    assert _accept(client, other, OPINIONS, item=OTHER)
    assert _accept(client, opinions, OPINIONS)
    data = _summary(client, present(client.service, OWNER)[1])
    assert len(data) == 2
    assert all(step["result"]["source_item"]["date"] == ITEM["date"] for step in data)
    assert present(client.service, OWNER)[2][0]["canSummarize"]
    assert len(client.rows("SELECT action_id FROM conversation_effects")) == 3
    rendered = present(client.service, OWNER)[0][1]["context"]
    with patch.object(base, "_signed_web_view", return_value=rendered):
        client.open("刚才谁提了什么意见？")
    listed, = client.call(("list_results", {}))
    assert [e["source"] for e in listed["result"]["items"]] == [DETAIL, OPINIONS]


def test_unpresented_sibling_cannot_be_silently_added(client):
    (_, detail), (_, opinions) = _ask(client)
    assert not _accept(client, detail, DETAIL)
    stale = present(client.service, OWNER)[0]
    assert _accept(client, opinions, OPINIONS)
    with pytest.raises(WorkspaceConflictError):
        _local(client, *stale)
    shown = present(client.service, OWNER)
    with store_transaction(client.store) as db:
        db.execute("DELETE FROM conversation_item_receipts WHERE action_id=? AND revision=?",
                   (shown[1][0]["actionId"], shown[1][0]["revision"]))
    with pytest.raises(WorkspaceConflictError):
        _local(client, *shown[0])


def test_non_anchor_oa_authority_checked_again_before_each_local_page(client):
    (_, detail), (_, opinions) = _ask(client)
    assert not _accept(client, detail, DETAIL)
    assert _accept(client, opinions, OPINIONS)
    _, anchor = present(client.service, OWNER)
    ref = _local(client, *anchor)["resultRef"]
    with store_transaction(client.store) as db:
        changed = db.execute("UPDATE conversation_result_sources SET generation='stale' WHERE result_id=?",
                             (detail["actionId"],))
        assert changed.rowcount == 1
    client.attempt += 1
    assert not client.op("check", **client.proof())["allowed"]
    assert client.op("toolStep", **client.batch(("read_result", dict(resultRef=ref))))["mode"] == "stop"


def test_partial_followup_does_not_restore_a_later_confirmation(client):
    (_, detail), (_, opinions) = _ask(client)
    assert not _accept(client, detail, DETAIL)
    _summary(client, present(client.service, OWNER)[0])
    assert _accept(client, opinions, OPINIONS)
    rendered = present(client.service, OWNER)[0][1]["context"]
    with patch.object(base, "_signed_web_view", return_value=dict(rendered, reply=rendered["seen"][-1][0])):
        client.open("只核对刚才回答依据。")
    listed, = client.call(("list_results", {}))
    assert [e["source"] for e in listed["result"]["items"]] == [DETAIL]


def test_expired_pending_sibling_does_not_block_an_answer(client):
    (_, detail), (_, opinions) = _ask(client)
    with store_transaction(client.store) as db:
        db.execute("UPDATE conversation_actions SET expires=0 WHERE action_id=?", (opinions["actionId"],))
    assert _accept(client, detail, DETAIL)
    first, second = _summary(client, present(client.service, OWNER)[0])
    assert first["status"] == "completed"
    assert second == dict(source=OPINIONS, status="expired")
    assert len(client.rows("SELECT action_id FROM conversation_effects")) == 1


def test_same_history_row_all_three_reads_including_status(client):
    from tests.test_conversation_confirmed_oa_read import _confirm
    client.open("查上月已发事项")
    _, shown = _confirm(client, QUERY, TEMPORAL, _pages()[1])
    with patch.object(base, "_signed_web_view", return_value=dict(shown["context"], reply=shown["ticket"])):
        client.open(QUESTION)
    listing, = client.call(("list_results", {}))
    ref = listing["result"]["items"][0]["resultRef"]
    row = json.loads(_read(client, ref)["text"])["result"]["items"][0]["rowRef"]
    keys = [DETAIL, STATE, OPINIONS]
    proposals = client.call(*[(k, dict(rowRef=row)) for k in keys])
    assert all(p["status"] == "confirmation_required" for p in proposals)
    client.finish("三项请分别确认。")
    for n, ((_, button), key) in enumerate(zip(present(client.service, OWNER), keys, strict=True)):
        assert _accept(client, button, key) == (n == 2)
    result = _summary(client, present(client.service, OWNER)[2])
    assert [s["source"] for s in result] == keys
    assert result[1]["result"]["completeness"] == "partial"
    assert "未完全核实" in client.reply["toolSession"]["system"]


def test_service_read_through_notice_takes_precedence():
    note = "已按原版本读至末尾。"
    assert confirmed.scope_note(DETAIL, dict(readThrough=dict(notice=note), detail=dict(textTruncated=True))) == note


def test_detail_and_opinions_on_distinct_rows_keep_separate_decisions(client):
    (_, detail), (_, opinions) = _ask(client, separate=True)
    assert not _accept(client, opinions, OPINIONS, item=OTHER)
    assert _accept(client, detail, DETAIL)
    data = _summary(client, present(client.service, OWNER)[0])
    assert [d["result"]["source_item"]["date"] for d in data] == [ITEM["date"], OTHER["date"]]


@pytest.mark.parametrize("constraint", ["previewOnly", "noFetch"])
def test_confirmed_followup_reuses_material_without_capabilities(client, constraint):
    (_, detail), (_, opinions) = _ask(client)
    _accept(client, detail, DETAIL)
    _accept(client, opinions, OPINIONS)
    _summary(client, present(client.service, OWNER)[-1])
    rendered = present(client.service, OWNER)[0][1]["context"]
    with patch.object(base, "_signed_web_view", return_value=rendered):
        client.open("只引用已取得的正文和审批意见。", turn_limits={constraint: True})
    with patch.object(client.service, "invoke", side_effect=AssertionError("local only")):
        listed, = client.call(("list_results", {}))
        entries = listed["result"]["items"]
        assert [e["source"] for e in entries] == [DETAIL, OPINIONS]
        text = "".join(_read(client, e["resultRef"])["text"] for e in entries)
        assert "请补附件" in text and "合成正文" in text and "rowRef" not in text


@pytest.mark.parametrize("total", [None, 1, 4])
def test_opinion_scope_matches_projected_confirmation(client, total):
    (_, _), (_, opinions) = _ask(client)
    raw = dict(count=1, items=[dict(handler="甲", opinion="先核对")])
    if total is not None:
        raw.update(available_count=total, has_more=total > 1)
    with patch.object(client.service, "invoke", return_value=_ok(collection="sent", source_item=ITEM, **raw)):
        assert post(client.service, OWNER, opinions, decision="confirm")["state"] == "completed"
    item, _ = present(client.service, OWNER)[1]
    assert ("尚未取全" in item["summary"]) is (total == 4)
    assert ("总数未核实" in item["summary"]) is (total is None)
    data = _summary(client, present(client.service, OWNER)[1])
    result = data[1]["result"]
    assert result["count"] == 1 and result.get("available_count") == total
