"""Attempt-fenced watch ACKs use real isolated outbox rows, never OA IO."""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
import sqlite3
import threading

import pytest

from agentbridge.core.tasks import TaskHubStore
from tests.test_business_watch_notifications import context, create_watch, observe, revoke_permission


def prepare(ctx):
    observe(ctx, create_watch(ctx), "合成竞态新节点")
    endpoint = ctx.endpoints["user-a:selected"]
    parameters = dict(user_subject="user-a", agent_host="openclaw", endpoint_key=endpoint["endpoint_key"])
    return parameters, ctx.service.claim_host_notifications(**parameters)["notifications"][0]


def expire(ctx, delivery_id):
    with sqlite3.connect(ctx.service.db_path) as db:
        db.execute("UPDATE notification_outbox SET next_attempt_at=? WHERE delivery_id=?",
            ((datetime.now(timezone.utc) - timedelta(seconds=1)).isoformat(), delivery_id))


@pytest.mark.parametrize("succeeded,defer", [(True, False), (False, False), (False, True)])
def test_store_old_attempt_cannot_ack_retry_or_defer_new_attempt(context, succeeded, defer):
    ctx = context
    parameters, first = prepare(ctx)
    expire(ctx, first["deliveryId"])
    second = ctx.service.claim_host_notifications(**parameters)["notifications"][0]
    assert second["attemptCount"] == first["attemptCount"] + 1
    before = ctx.service.tasks.get_delivery(first["deliveryId"])
    result = ctx.service.tasks.acknowledge_outbox(user_subject="user-a", endpoint_id=before["endpoint_id"],
        delivery_id=before["delivery_id"], succeeded=succeeded, defer_until_activity=defer,
        expected_attempt_count=first["attemptCount"])
    assert result == before == ctx.service.tasks.get_delivery(first["deliveryId"])
    assert before["state"] == "delivering" and ctx.attempts == []


def test_central_old_ack_does_not_change_new_lease_then_current_attempt_can_ack(context):
    ctx = context
    parameters, first = prepare(ctx)
    expire(ctx, first["deliveryId"])
    second = ctx.service.claim_host_notifications(**parameters)["notifications"][0]
    before = ctx.service.tasks.get_delivery(first["deliveryId"])
    assert ctx.service.validate_host_notification(**parameters, delivery_id=first["deliveryId"],
        attempt_count=first["attemptCount"]) == {"allowed": False, "stale": True}
    obsolete = ctx.service.acknowledge_host_notification(**parameters, delivery_id=first["deliveryId"],
        succeeded=True, attempt_count=first["attemptCount"])
    assert obsolete["status"] == "succeeded" and obsolete["delivery"]["state"] == "delivering"
    assert obsolete["delivery"]["attemptCount"] == second["attemptCount"]
    assert ctx.service.tasks.get_delivery(first["deliveryId"]) == before
    assert ctx.service.validate_host_notification(**parameters, delivery_id=second["deliveryId"],
        attempt_count=second["attemptCount"])["allowed"]
    current = ctx.service.acknowledge_host_notification(**parameters, delivery_id=second["deliveryId"],
        succeeded=True, attempt_count=second["attemptCount"])
    assert current["delivery"]["state"] == "acknowledged" and ctx.attempts == []


def test_expired_attempt_never_changes_row_even_before_replacement_claim(context):
    ctx = context
    parameters, first = prepare(ctx)
    expire(ctx, first["deliveryId"])
    before = ctx.service.tasks.get_delivery(first["deliveryId"])
    assert ctx.service.validate_host_notification(**parameters, delivery_id=first["deliveryId"],
        attempt_count=first["attemptCount"]) == {"allowed": False, "stale": True}
    result = ctx.service.acknowledge_host_notification(**parameters, delivery_id=first["deliveryId"],
        succeeded=False, attempt_count=first["attemptCount"])
    assert result["delivery"]["state"] == "delivering"
    assert ctx.service.tasks.get_delivery(first["deliveryId"]) == before
    assert ctx.service.claim_host_notifications(**parameters)["notifications"][0]["attemptCount"] == first["attemptCount"] + 1


@pytest.mark.parametrize("attempt", [None, True, 1.0, "1", 0, 6])
def test_watch_ack_requires_a_valid_attempt_and_preserves_row_on_invalid_input(context, attempt):
    ctx = context
    parameters, first = prepare(ctx)
    before = ctx.service.tasks.get_delivery(first["deliveryId"])
    with pytest.raises(ValueError, match="current attempt count"):
        ctx.service.acknowledge_host_notification(**parameters, delivery_id=first["deliveryId"],
            succeeded=True, attempt_count=attempt)
    assert ctx.service.tasks.get_delivery(first["deliveryId"]) == before


def test_duplicate_ack_of_retry_pending_attempt_does_not_cancel_pending_retry(context):
    ctx = context
    parameters, first = prepare(ctx)
    ctx.service.acknowledge_host_notification(**parameters, delivery_id=first["deliveryId"], succeeded=False,
        attempt_count=first["attemptCount"], retry_after_seconds=1)
    before = ctx.service.tasks.get_delivery(first["deliveryId"])
    assert before["state"] == "pending"
    ctx.service.acknowledge_host_notification(**parameters, delivery_id=first["deliveryId"], succeeded=True,
        attempt_count=first["attemptCount"])
    assert ctx.service.tasks.get_delivery(first["deliveryId"]) == before


def test_current_attempt_revocation_can_cancel_but_cannot_send_content(context):
    ctx = context
    parameters, first = prepare(ctx)
    revoke_permission(ctx, "oa.workflow.watch")
    assert ctx.service.validate_host_notification(**parameters, delivery_id=first["deliveryId"],
        attempt_count=first["attemptCount"]) == {"allowed": False}
    result = ctx.service.acknowledge_host_notification(**parameters, delivery_id=first["deliveryId"], succeeded=False,
        attempt_count=first["attemptCount"])
    assert result["delivery"]["state"] == "failed" and ctx.attempts == []
    assert not ctx.service.tasks.get_delivery(first["deliveryId"])["acknowledged_at"]


def test_invalid_claim_cleanup_is_fenced_if_another_worker_reclaimed_during_validation(context, monkeypatch):
    ctx = context
    observe(ctx, create_watch(ctx), "合成竞态新节点")
    endpoint = ctx.endpoints["user-a:selected"]
    from agentbridge.core import business_watch_notifications as notifications
    original = notifications.validate_watch_delivery
    replacement = []

    def revoking(service, delivery):
        expire(ctx, delivery["delivery_id"])
        replacement.extend(service.tasks.claim_outbox(user_subject="user-a", endpoint_id=endpoint["endpoint_id"]))
        revoke_permission(ctx, "oa.workflow.watch")
        return original(service, delivery)

    monkeypatch.setattr(notifications, "validate_watch_delivery", revoking)
    assert ctx.service.claim_host_notifications(user_subject="user-a", agent_host="openclaw",
        endpoint_key=endpoint["endpoint_key"])["notifications"] == []
    assert len(replacement) == 1 and replacement[0]["attempt_count"] == 2
    assert ctx.service.tasks.get_delivery(replacement[0]["delivery_id"]) == replacement[0]


def test_real_threads_with_stale_ack_cannot_reschedule_a_concurrent_current_ack(context):
    ctx = context
    parameters, first = prepare(ctx)
    expire(ctx, first["deliveryId"])
    second = ctx.service.claim_host_notifications(**parameters)["notifications"][0]
    row = ctx.service.tasks.get_delivery(first["deliveryId"])
    stores = [TaskHubStore(ctx.service.db_path, maintain_on_startup=False) for _ in range(8)]
    barrier = threading.Barrier(8)

    def acknowledging(index):
        barrier.wait(timeout=10)
        return stores[index].acknowledge_outbox(user_subject="user-a", endpoint_id=row["endpoint_id"],
            delivery_id=row["delivery_id"], succeeded=index == 0,
            expected_attempt_count=second["attemptCount"] if index == 0 else first["attemptCount"])

    with ThreadPoolExecutor(max_workers=8) as pool:
        list(pool.map(acknowledging, range(8)))
    actual = ctx.service.tasks.get_delivery(first["deliveryId"])
    assert actual["state"] == "acknowledged" and actual["attempt_count"] == second["attemptCount"]
    assert ctx.attempts == []


def test_ordinary_task_notification_still_acknowledges_without_attempt_parameter(context):
    ctx = context
    endpoint = ctx.endpoints["user-a:selected"]
    ctx.service.tasks.ensure_task(user_subject="user-a", agent_host="openclaw", host_task_key="synthetic-legacy-task",
        origin_endpoint_id=endpoint["endpoint_id"], active_conversation_ref=endpoint["conversation_ref"], title="Legacy task")
    parameters = dict(user_subject="user-a", agent_host="openclaw", endpoint_key=endpoint["endpoint_key"])
    notification = ctx.service.claim_host_notifications(**parameters)["notifications"][0]
    assert notification["deliveryMode"] == "origin_handled"
    result = ctx.service.acknowledge_host_notification(**parameters, delivery_id=notification["deliveryId"], succeeded=True)
    assert result["delivery"]["state"] == "acknowledged" and ctx.attempts == []


def test_pausing_selected_endpoint_suppresses_claimed_and_later_watch_messages(context):
    from agentbridge.core import conversation_heads
    params, notification = prepare(context)
    service = context.service
    with service.tasks._connect() as db:
        conversation_heads.pause(db, params["user_subject"], context.endpoints["user-a:selected"]["endpoint_id"], True)
    validation = service.validate_host_notification(**params, delivery_id=notification["deliveryId"],
                                                  attempt_count=notification["attemptCount"])
    assert not validation["allowed"] and not validation.get("message")
    observe(context, create_watch(context, number=2), "paused-change")
    assert len(service.tasks.list_outbox(user_subject=params["user_subject"])) == 1
    assert not context.attempts


@pytest.mark.parametrize("outcome", ["lost", "delivery_unknown", "legacy", "not_sent"])
def test_restarted_notification_after_body_disclosure_has_no_ambiguous_replay(context, outcome):
    ctx = context
    params, first = prepare(ctx)
    assert set(first["event"]["payload"]) == {"watchId", "sequence"}
    lease = dict(delivery_id=first["deliveryId"], attempt_count=first["attemptCount"])
    for _ in range(2):  # The same host revalidates immediately before transport.
        assert ctx.service.validate_host_notification(**params, **lease)["allowed"]
    if outcome != "lost":
        ack = {} if outcome == "legacy" else {"watch_outcome": outcome}
        ctx.service.acknowledge_host_notification(**params, **lease, succeeded=False, **ack)
    expire(ctx, first["deliveryId"])
    ctx.service.tasks = TaskHubStore(ctx.service.db_path, maintain_on_startup=False)
    after = ctx.service.claim_host_notifications(**params)["notifications"]
    if outcome == "not_sent":
        second, = after
        assert second["deliveryId"] == first["deliveryId"] and second["attemptCount"] == 2
        lease["attempt_count"] = 2
        assert ctx.service.validate_host_notification(**params, **lease)["allowed"]
        ctx.service.acknowledge_host_notification(**params, **lease, succeeded=True)
    else:
        assert not after
    row = ctx.service.tasks.get_delivery(first["deliveryId"])
    assert row["state"] == ("acknowledged" if outcome == "not_sent" else "failed")
    assert bool(row["acknowledged_at"]) == (outcome == "not_sent")
    assert row["payload"]["watchOutcome"] == ("sent" if outcome == "not_sent" else "delivery_unknown")
    ctx.service.acknowledge_host_notification(**params, **lease, succeeded=True)
    assert ctx.service.tasks.get_delivery(first["deliveryId"]) == row
    assert not ctx.attempts


def test_cannot_claim_delivery_success_without_having_obtained_the_watch_message(context):
    ctx = context
    params, first = prepare(ctx)
    lease = dict(delivery_id=first["deliveryId"], attempt_count=first["attemptCount"])
    with pytest.raises(ValueError):
        ctx.service.acknowledge_host_notification(**params, **lease, succeeded=True, watch_outcome="not_sent")
    ctx.service.acknowledge_host_notification(**params, **lease, succeeded=True)
    row = ctx.service.tasks.get_delivery(first["deliveryId"])
    assert row["state"] == "failed" and not row["acknowledged_at"]
    assert not ctx.attempts


def test_partial_delivery_restarts_only_the_unopened_endpoint(context):
    ctx = context
    watch = create_watch(ctx)
    targets = [ctx.endpoints["user-a:" + key] for key in ("selected", "companion")]
    watch = ctx.store.update(watch["watch_id"], user_subject="user-a", expected_version=watch["version"],
        endpoints=[e["endpoint_id"] for e in targets], include_private=True)
    observe(ctx, watch, "双端核验")
    params = [dict(user_subject="user-a", agent_host="openclaw", endpoint_key=e["endpoint_key"]) for e in targets]
    claimed = [ctx.service.claim_host_notifications(**p)["notifications"][0] for p in params]
    lease = dict(delivery_id=claimed[0]["deliveryId"], attempt_count=1)
    assert ctx.service.validate_host_notification(**params[0], **lease)["allowed"]
    ctx.service.acknowledge_host_notification(**params[0], **lease, succeeded=True)
    expire(ctx, claimed[1]["deliveryId"])
    ctx.service.tasks = TaskHubStore(ctx.service.db_path, maintain_on_startup=False)
    assert not ctx.service.claim_host_notifications(**params[0])["notifications"]
    remaining, = ctx.service.claim_host_notifications(**params[1])["notifications"]
    assert remaining["deliveryId"] == claimed[1]["deliveryId"] and remaining["attemptCount"] == 2
    lease = dict(delivery_id=remaining["deliveryId"], attempt_count=2)
    assert ctx.service.validate_host_notification(**params[1], **lease)["allowed"]
    ctx.service.acknowledge_host_notification(**params[1], **lease, succeeded=True)
    rows = ctx.service.tasks.list_outbox(user_subject="user-a")
    assert len(rows) == 2 and all(r["acknowledged_at"] and r["payload"]["watchDispatchAt"] for r in rows)
    trigger, = {row["payload"]["watchTriggeredAt"] for row in rows}
    receipts = [row["acknowledged_at"] for row in rows]
    assert trigger <= min(receipts) <= max(receipts)
    assert not ctx.attempts
