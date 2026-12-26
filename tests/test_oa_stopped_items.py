"""Partial OA stops retain the exact item state across shared views."""
import pytest

from agentbridge.core import conversation_execution, conversation_cards, oa_batch_remaining
from agentbridge.core.task_projections import stopped_batch_text, trusted_batch_projection
from agentbridge.core.telegram_result_views import _batch_message
from tests import test_conversation_cards as cards, test_conversation_lifecycle as life
from tests.test_conversation_pending import lab, OWNER, QUERY
from tests.test_conversation_oa_selection import shared_oa


@pytest.mark.parametrize("reason,label", [("expired", "已过期"), ("canceled", "已取消"),
                                           ("failed", "失败"), ("outcome_unknown", "结果未知")])
def test_second_item_stopped_preserves_first_and_only_offers_untouched_tail(lab, shared_oa, reason, label):
    service = lab.service
    lab.oa.data["affairs"].clear()
    for index in range(4):
        lab.oa.add_affair(f"synthetic-{index}", profile="leave")
    shared_oa(QUERY)
    source = cards.view(lab)["messages"][-1]["oaRows"]["prefix"]
    _, tid = shared_oa(source + " 第 1、2、3、4 项待办")
    cards.approve(lab, tid)
    conversation_execution.cycle(service)
    assert cards.batch(lab, tid) == ("waiting_user", 2, 1, 0)
    if reason == "expired":
        life.expire(service, tid)
    else:
        service.tasks.fail_current_batch_item(parent_task_id=tid, user_subject=OWNER, operation_id=None,
                                             expected_ordinal=2, item_state=reason, error_code="SYNTHETIC")
    batch = service.tasks.get_batch_for_task(parent_task_id=tid, user_subject=OWNER)
    assert [item["state"] for item in batch["items"]] == ["succeeded", reason, "queued", "queued"]
    assert batch["state"] == ("outcome_unknown" if reason == "outcome_unknown" else "partially_succeeded")
    assert batch["failed_count"] == 1
    projected = trusted_batch_projection(batch)
    progress = cards.view(lab)["messages"][-1]["task"]["card"]["progress"]
    with service.tasks._connect() as db:
        mirror = conversation_cards.result_text(db, life.current(service, tid)[0])
    for message in (progress, mirror, projected["outcomeText"], _batch_message(projected)):
        assert "已核验成功 1 项" in message and "未开始 2 项" in message and f"{label} 1 项" in message
        assert f"失败 {int(reason == 'failed')} 项" in message and "全部办理成功" not in message
    remaining = oa_batch_remaining.remaining_presentation(service, OWNER, tid)
    assert [item["ordinal"] for item in remaining["items"]] == [3, 4]
    assert len(lab.oa.writes) == 1


def test_broken_ordinals_do_not_infer_not_started_or_successes():
    items = [{"state":"succeeded", "ordinal":1}, {"state":"expired", "ordinal":1}]
    assert "待核对" in stopped_batch_text("partially_succeeded", 2, items)
    assert "待核对" in stopped_batch_text("partially_succeeded", 3, items[:1])
