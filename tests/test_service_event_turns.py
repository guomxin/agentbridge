"""Scheduled OA digest -> authenticated Telegram quote -> normal new pending list."""
from datetime import datetime, timedelta, timezone
import json

from agentbridge.core import conversation_turns, oa_daily_digest, service_events, tasks
from tests.test_conversation_task_choices import lab, shared_oa, chats, OWNER  # noqa: F401
from tests.test_conversation_oa_selection import _items, QUERY


def test_quoted_scheduled_digest_never_reuses_the_first_number(lab, chats, shared_oa, monkeypatch):
    service = lab.service
    _, first = shared_oa(QUERY)
    original = _items(lab, first)
    assert len(original) >= 2
    with service.tasks._connect() as db:
        endpoint = db.execute("SELECT endpoint_id FROM client_endpoints WHERE user_subject=? AND endpoint_key=?",
                              (OWNER, "telegram:one:501")).fetchone()[0]
        db.execute("UPDATE client_endpoints SET capabilities_json=? WHERE endpoint_id=?",
                   (json.dumps(["direct_status"]), endpoint))
    now = datetime.now(service_events.SHANGHAI).replace(hour=10, minute=0, second=0, microsecond=0).astimezone(timezone.utc)
    scheduler = service.oa_digest_settings
    with monkeypatch.context() as patch:
        scheduler.clock = lambda: now - timedelta(minutes=2)
        scheduler.update(lab.account, dict(enabled=True, time="10:00", workspace=True,
                                          telegramEndpointId=endpoint, expectedVersion=0))
        scheduler.clock = lambda: now
        patch.setattr(tasks, "_utc_now", lambda: now.isoformat())
        patch.setattr(tasks, "_utc_after", lambda seconds: (now + timedelta(seconds=seconds)).isoformat())
        patch.setattr(service, "worker_factory", service._worker_factories_by_system["oa"])
        patch.setattr(service.adapter, "list_workflows", lambda *a, **kw: {
            "collection": "pending", "items": list(reversed(original)), "coverage": {"status": "complete"}})
        claim = scheduler._claim_due(now)
        publication = oa_daily_digest.publish_scheduled_oa_digest(service, claim, now=now, clock=scheduler._now)
        args = dict(user_subject=OWNER, agent_host="openclaw", endpoint_key="telegram:one:501",
                    host_instance_id="openclaw-default")
        delivery, = (n for n in service.claim_host_notifications(**args)["notifications"]
                     if n["deliveryId"] == publication["deliveryId"])
        assert "第 1 项" in delivery["message"]
        service.acknowledge_host_notification(**args, delivery_id=delivery["deliveryId"],
            attempt_count=delivery["attemptCount"], succeeded=True, telegram_message_id=91)

    host_call = conversation_turns.host_call
    def current_adapter(store, subject, token, host, action, data, **opts):
        if action == "receive":
            data = dict(data, headProtocol=1)
        return host_call(store, subject, token, host, action, data, **opts)
    monkeypatch.setattr(conversation_turns, "host_call", current_adapter)
    review = chats("办理第 1 项", reply=91)
    assert review.task and review.task != first and f"简报第 1 项对应本次清单第 {len(original)} 项" in review.text
    assert _items(lab, review.task)[-1]["affair_id"] == original[-1]["affair_id"]
    assert not lab.oa.writes
    assert not chats("办理第 1 项", alias="two", reply=91).task


def test_digest_reply_does_not_break_active_task_continuation(lab, chats, shared_oa, monkeypatch):
    from tests.test_conversation_cards import displayed

    service = lab.service
    _, first = shared_oa(QUERY)
    displayed(lab)
    original = _items(lab, first)
    assert len(original) >= 2
    with service.tasks._connect() as db:
        endpoint = db.execute("SELECT endpoint_id FROM client_endpoints WHERE user_subject=? AND endpoint_key=?",
                              (OWNER, "telegram:one:501")).fetchone()[0]
        db.execute("UPDATE client_endpoints SET capabilities_json=? WHERE endpoint_id=?",
                   (json.dumps(["direct_status", "trusted_interaction"]), endpoint))
    now = datetime.now(service_events.SHANGHAI).replace(hour=10, minute=0, second=0, microsecond=0).astimezone(timezone.utc)
    scheduler = service.oa_digest_settings
    with monkeypatch.context() as patch:
        scheduler.clock = lambda: now - timedelta(minutes=2)
        scheduler.update(lab.account, dict(enabled=True, time="10:00", workspace=True,
                                          telegramEndpointId=endpoint, expectedVersion=0))
        scheduler.clock = lambda: now
        patch.setattr(tasks, "_utc_now", lambda: now.isoformat())
        patch.setattr(tasks, "_utc_after", lambda seconds: (now + timedelta(seconds=seconds)).isoformat())
        patch.setattr(service, "worker_factory", service._worker_factories_by_system["oa"])
        patch.setattr(service.adapter, "list_workflows", lambda *a, **kw: {
            "collection": "pending", "items": list(reversed(original)), "coverage": {"status": "complete"}})
        claim = scheduler._claim_due(now)
        publication = oa_daily_digest.publish_scheduled_oa_digest(service, claim, now=now, clock=scheduler._now)
        args = dict(user_subject=OWNER, agent_host="openclaw", endpoint_key="telegram:one:501",
                    host_instance_id="openclaw-default")
        delivery, = (n for n in service.claim_host_notifications(**args)["notifications"]
                     if n["deliveryId"] == publication["deliveryId"])
        service.acknowledge_host_notification(**args, delivery_id=delivery["deliveryId"],
            attempt_count=delivery["attemptCount"], succeeded=True, telegram_message_id=91)

    host_call = conversation_turns.host_call
    def current_adapter(store, subject, token, host, action, data, **opts):
        if action == "receive":
            data = dict(data, headProtocol=1)
        return host_call(store, subject, token, host, action, data, **opts)
    monkeypatch.setattr(conversation_turns, "host_call", current_adapter)

    # Start an active business task on the conversation first.
    active = chats("办理第 1 项待办")
    assert active.task and active.task != first
    # User replies to the daily digest (writes a digestSelection review turn).
    review = chats("办理第 1 项", reply=91)
    assert review.task and review.task != active.task
    # Continuing the active business task must still find active.task instead of breaking on the digest turn.
    continued = chats("继续办理")
    assert continued.task == active.task, continued.text
    assert not lab.oa.writes
