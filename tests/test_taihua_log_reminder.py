"""Real scheduler, sessions, timeline and Telegram queue with isolated workers."""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from threading import Event
from unittest.mock import patch

import pytest

from agentbridge.core import tasks, taihua_reminder_read
from agentbridge.core.oa_daily_digest import is_current_digest_destination
from agentbridge.core.taihua_log_reminder import TaihuaLogReminder
from tests.authorization_fixtures import grant_permissions
from tests.test_taihua_reminder_read import account, NOW, PRINCIPAL, RANGE, READ, WATCH, _log
from tests.test_nanobot_workspace_chat_mirror import mirror, pair_fixture
from tests.support.nanobot_telegram_setup import INSTANCE
from tests.test_workspace import _create_account
from tests.test_workspace_daily_digest import bind_telegram

OWNER = "user-a"


@pytest.fixture
def ctx(account, monkeypatch):
    service = account.service
    account.web = _create_account(service, user_subject=OWNER, username="log-reminder", endpoint_key="enrollment")
    account.tg = bind_telegram(account, OWNER, "2801")
    account.now = NOW
    account.scheduler = service.taihua_log_reminder
    account.scheduler.clock = lambda: account.now
    monkeypatch.setattr(tasks, "_utc_now", lambda: account.now.isoformat())
    account.get = lambda: account.scheduler.get(account.web)
    account.outbox = lambda: service.tasks.list_outbox(user_subject=OWNER)
    account.timeline = lambda: service.tasks.list_timeline(user_subject=OWNER, entry_type="chat_message")
    account.scope = dict(user_subject=OWNER, agent_host="openclaw", endpoint_key="telegram:default:2801")
    account.claim = lambda: service.claim_host_notifications(**account.scope)["notifications"]

    def save(*, enabled=True, web=True, tg=True, time="00:01"):
        view = account.get()
        return account.scheduler.update(account.web, {
            "enabled": enabled, "backgroundAllowed": enabled, "workspace": web, "time": time,
            "expectedVersion": view["version"], "telegramEndpointId": view["telegramOptions"][0]["id"] if tg else None,
        })
    account.save = save

    def due(**kwargs):
        account.now = datetime.fromisoformat(save(**kwargs)["nextRunAt"])
    account.due = due
    return account


@pytest.mark.parametrize(("web", "tg"), [(True, False), (False, True), (True, True)])
def test_real_presence_read_publishes_once_to_exact_selection_and_uses_actual_ack(ctx, web, tg):
    ctx.due(web=web, tg=tg)
    assert ctx.scheduler.run_due() == {"claimed": 1, "published": 1}
    assert ctx.calls == [("GET", PRINCIPAL), ("GET", RANGE)]
    assert len(ctx.timeline()) == int(web) and len(ctx.outbox()) == int(tg)
    view = ctx.get()
    assert view["lastStatus"] == "published" and view["lastCheckedAt"] == ctx.now.isoformat()
    assert view["telegramStatus"] == ("pending" if tg else None)
    if tg:
        delivery, = ctx.outbox()
        assert delivery["endpoint_id"] == ctx.tg and is_current_digest_destination(ctx.service, delivery)
        if web:
            assert delivery["event_id"] == ctx.timeline()[0]["entry_id"]
        note, = ctx.claim()
        assert "未查到今天的日志记录" in note["message"] and "漏报" not in note["message"]
        assert "targetEndpointBinding" not in note["timeline"]
        assert note["message"].startswith("泰华本人日志 · ")
        assert ctx.service.validate_host_notification(**ctx.scope, delivery_id=note["deliveryId"],
            attempt_count=note["attemptCount"])["allowed"]
        ctx.service.tasks.acknowledge_outbox(user_subject=OWNER, endpoint_id=ctx.tg,
            delivery_id=note["deliveryId"], succeeded=True, expected_attempt_count=note["attemptCount"])
        assert ctx.get()["telegramStatus"] == "sent"
    assert ctx.scheduler.run_due()["claimed"] == 0
    ctx.save(enabled=False)
    assert ctx.save(time="19:00")["nextRunAt"] == "2026-09-01T11:00:00+00:00"
    assert len(ctx.calls) == 2 and not ctx.service.tasks.list_outbox(user_subject="user-b")


@pytest.mark.parametrize("status", ["recorded", "incomplete", "session_unavailable", "failed", "malformed"])
def test_only_complete_empty_results_generate_reminders(ctx, status):
    ctx.due()
    if status == "recorded":
        ctx.rows.append(_log())
        ctx.scheduler.run_due()
    else:
        with patch.object(taihua_reminder_read, "check_log_today", return_value=status):
            ctx.scheduler.run_due()
    assert not ctx.outbox() and not ctx.timeline()
    assert ctx.get()["lastStatus"] == ("failed" if status == "malformed" else status)
    assert bool(ctx.get()["lastCheckedAt"]) == (status == "recorded")


def test_restart_releases_expired_lease_never_backfills_missed_days(ctx):
    ctx.due()
    assert ctx.scheduler._claim()
    fresh = TaihuaLogReminder(ctx.service, clock=lambda: ctx.now)
    assert not fresh.run_due()["claimed"]
    ctx.now += timedelta(seconds=91)
    assert fresh.run_due()["published"] == 1
    ctx.now += timedelta(days=3)
    assert not fresh.run_due()["claimed"]
    assert len(ctx.outbox()) == 1 and len(ctx.timeline()) == 1


def test_duplicate_claim_and_inflight_opt_out_are_fenced(ctx):
    ctx.due()
    entered, release = Event(), Event()

    def check(*args, still_allowed, **kwargs):
        assert still_allowed()
        entered.set()
        assert release.wait(5)
        assert not still_allowed()
        return "empty"

    with patch.object(taihua_reminder_read, "check_log_today", side_effect=check), ThreadPoolExecutor(1) as pool:
        future = pool.submit(ctx.scheduler.run_due)
        try:
            assert entered.wait(5)
            assert ctx.scheduler.run_due()["claimed"] == 0
            ctx.save(enabled=False)
        finally:
            release.set()
        assert future.result(timeout=5)["discarded"] == 1
    assert not ctx.outbox() and not ctx.timeline() and not ctx.get()["lastCheckedAt"]


def test_midnight_crossing_does_not_date_a_stale_empty_result_as_today(ctx):
    ctx.due(time="23:59")

    def late(*args, **kwargs):
        ctx.now += timedelta(seconds=65)
        return "empty"

    with patch.object(taihua_reminder_read, "check_log_today", side_effect=late):
        assert ctx.scheduler.run_due()["discarded"] == 1
    assert not ctx.outbox() and not ctx.timeline()
    assert ctx.get()["nextRunAt"] == "2026-09-01T15:59:00+00:00"


@pytest.mark.parametrize("when", ["before", "reading", "queued", "claimed"])
def test_grant_revocation_and_restoration_never_authorize_a_stale_check(ctx, when):
    ctx.due()

    def revoke(*args, **kwargs):
        grant_permissions(ctx.service.user_grants, OWNER, [READ])
        grant_permissions(ctx.service.user_grants, OWNER, [READ, WATCH])
        return "empty"

    if when == "before":
        revoke()
    with patch.object(taihua_reminder_read, "check_log_today", side_effect=revoke if when == "reading" else None,
                      return_value="empty") as read:
        ctx.scheduler.run_due()
        assert read.call_count == int(when != "before")
    if when == "claimed":
        note, = ctx.claim()
        revoke()
        assert not ctx.service.validate_host_notification(**ctx.scope, delivery_id=note["deliveryId"],
            attempt_count=note["attemptCount"])["allowed"]
    elif when == "queued":
        revoke()
        assert not ctx.claim()
    else:
        assert not ctx.outbox() and not ctx.timeline()
    assert ctx.get()["lastStatus"] == "permission_unavailable" and not ctx.get()["nextRunAt"]


@pytest.mark.parametrize("change", ["disable", "disconnect", "expired", "too_late", "failed", "unknown"])
def test_queued_delivery_does_not_fan_out_retry_or_survive_stale_binding(ctx, change):
    ctx.due(web=False)
    ctx.scheduler.run_due()
    delivery, = ctx.outbox()
    if change == "disable":
        ctx.save(enabled=False)
    elif change == "disconnect":
        with ctx.service.tasks._connect() as db:
            db.execute("UPDATE client_endpoints SET state='revoked' WHERE endpoint_id=?", (ctx.tg,))
    elif change == "expired":
        ctx.service.sessions.mark_expired(ctx.sid)
    elif change == "too_late":
        ctx.now += timedelta(minutes=6)
    else:
        note, = ctx.claim()
        ctx.service.tasks.acknowledge_outbox(user_subject=OWNER, endpoint_id=ctx.tg, delivery_id=note["deliveryId"],
            succeeded=False, terminal_failure=change == "failed", expected_attempt_count=note["attemptCount"])
        assert ctx.get()["telegramStatus"] == change
        ctx.now += timedelta(seconds=20)
        assert not ctx.claim()
        return
    assert not is_current_digest_destination(ctx.service, delivery)
    assert not ctx.timeline() and len(ctx.outbox()) == 1


def test_paired_private_bot_validates_mirror_and_rebind_before_sending(mirror, pair_fixture, monkeypatch):
    from agentbridge.adapters.taihua import TaihuaCentralAdapter

    service, links, accounts, owner, other, _, deploy = mirror
    target = links.ensure_endpoint(owner, pair_fixture[0].tokens["a"], INSTANCE, 8001, 501)
    web = service.workspace.get_account(accounts[owner])
    grant_permissions(service.user_grants, owner, [READ, WATCH])
    adapter = TaihuaCentralAdapter(base_url="https://logs.example.test")
    monkeypatch.setitem(service._adapters_by_system, "taihua", adapter)
    monkeypatch.setitem(service._worker_factories_by_system, "taihua", lambda *_: None)
    session = service.sessions.get_or_create(user_subject=owner, system_id="taihua", expected_principal_ref="Alice")
    service.sessions.activate(session["session_id"], observed_principal_ref="Alice")
    service.session_states.save(session["session_id"], {"cookies": [], "http": {"authorization": "synthetic"}})
    scheduler = service.taihua_log_reminder
    selection, = [choice for choice in scheduler.get(web)["telegramOptions"] if "NanoBot" in choice["label"]]
    saved = scheduler.update(web, {"enabled": True, "time": "17:30", "workspace": False,
        "backgroundAllowed": True, "telegramEndpointId": selection["id"], "expectedVersion": 0})
    scheduler.clock = lambda: datetime.fromisoformat(saved["nextRunAt"])
    monkeypatch.setattr(tasks, "_utc_now", lambda: saved["nextRunAt"])
    with patch.object(taihua_reminder_read, "check_log_today", return_value="empty"):
        assert scheduler.run_due()["published"] == 1
    assert not service.tasks.list_outbox(user_subject=other)
    assert not service.tasks.list_timeline(user_subject=owner, entry_type="chat_message")
    scope = dict(user_subject=owner, agent_host="nanobot", endpoint_key=target["endpointKey"], host_instance_id=INSTANCE)
    assert not service.claim_host_notifications(**scope, include_workspace_chat=True)["notifications"]
    note, = service.claim_host_notifications(**scope, include_oa_digest=True)["notifications"]
    assert "未查到今天的日志记录" in note["timeline"]["text"]
    assert not {"pairProof", "targetEndpointBinding"} & note["timeline"].keys()
    held = dict(**scope, delivery_id=note["deliveryId"], attempt_count=note["attemptCount"])
    assert service.validate_host_notification(**held)["allowed"]
    deploy("8002")
    assert not service.validate_host_notification(**held)["allowed"]


def test_delivery_lease_lost_after_publication_does_not_repeat_the_business_check(ctx, monkeypatch):
    monkeypatch.setattr(tasks, "_utc_after", lambda seconds: (ctx.now + timedelta(seconds=seconds)).isoformat())
    ctx.due()
    assert ctx.scheduler.run_due()["published"] == 1
    first, = ctx.claim()
    ctx.now += timedelta(seconds=91)
    ctx.service.taihua_log_reminder = TaihuaLogReminder(ctx.service, clock=lambda: ctx.now)
    assert ctx.service.taihua_log_reminder.run_due()["claimed"] == 0
    assert not ctx.claim()
    assert ctx.get()["telegramStatus"] == "unknown"
    assert ctx.calls == [("GET", PRINCIPAL), ("GET", RANGE)]
    row, = ctx.outbox()
    assert row["delivery_id"] == first["deliveryId"] and not row["acknowledged_at"]
    assert len(ctx.timeline()) == 1
