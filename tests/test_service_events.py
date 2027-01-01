"""Cross-host account notifications and verified references, without business writes."""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from threading import Barrier
import time

import pytest

from agentbridge.core import conversation_heads, oa_daily_digest as digest, service_events as events, tasks
from agentbridge.core.oa_daily_digest_report import DigestReport, _pending_section, _selections
from tests.test_oa_daily_digest import _claim_schedule, _workspace_account, arguments_for_claim, context  # noqa: F401
from tests.test_taihua_log_reminder import account, ctx  # noqa: F401
from tests.test_workspace_notifications import PATH, change, http_context, publish, request, seed, setup_log  # noqa: F401

OWNER = "user-a"
ROWS = [{"affair_id": str(n), "title": "相同的标题", "category": "业务结算", "read": False} for n in (101, 102)]


def _get(http, query="", status=200, **kwargs):
    actual, _, result = request(http, "GET", PATH + query, **kwargs)
    assert actual == status
    return result


def _ack(http, item, status=200, **kwargs):
    actual, _, result = request(http, "POST", PATH + "/read", body={"ids": [item["id"]], "feed": item["kind"]}, **kwargs)
    assert actual == status
    return result


def test_history_without_backfill_preserves_receipts_and_day(http_context):
    http = http_context
    setup_log(http)
    stamp = (datetime.now(timezone.utc) - timedelta(days=150)).isoformat()
    with http.app.store._connect() as db:
        db.execute("UPDATE sessions SET created_at=? WHERE user_subject=?", (stamp, OWNER))
    for age in range(102):
        publish(http, "digest", age=age)
    publish(http, "log", age=45)
    publish(http, "digest", age=104, web=False)
    with http.app.store._connect() as db:
        db.execute("UPDATE user_timeline SET text='合成原文 '||substr(created_at,1,10)")
        for _ in range(2):
            events.initialize(db)
    first = _get(http, "?feed=digest")
    assert first["hasMore"] and len(first["items"]) == 100
    assert all(not item["read"] for item in first["items"])
    assert not any("合成原文" in str(item) for item in first["items"])
    before = first["items"][-1]["id"]
    older = _get(http, "?feed=digest&before=" + before)
    assert not older["hasMore"] and len(older["items"]) == 2
    assert len(_get(http)["items"]) == 30
    old_log, = _get(http, "?feed=log")["items"]
    for item in (older["items"][-1], old_log):
        key = "?detail=" + item["id"]
        detail = _get(http, key)["item"]
        assert detail["text"] == "合成原文 " + item["at"][:10]
        assert detail["numbers"] == [] and not detail["read"]
        _get(http, key, 400, subject="user-b")
        _ack(http, item, 400, subject="user-b")
        assert not _get(http, key)["item"]["read"]
        _ack(http, item)
        assert _get(http, key)["item"]["read"]
    with http.app.store._connect() as db:
        assert db.execute("SELECT count(*) FROM workspace_notification_reads").fetchone()[0] == 2
        assert db.execute("SELECT count(*) FROM service_events").fetchone()[0] == 0
        assert db.execute("SELECT count(*) FROM user_timeline").fetchone()[0] == 103
    for query in ("?feed=other", "?feed=log&feed=digest", "?before="+before, "?detail=1", "?feed=log&before="+before):
        _get(http, query, 400)
    assert not http.workers and not http.read.called and not http.service.tasks.list_outbox(user_subject=OWNER)


def test_watch_history_keeps_distinct_transitions_and_privacy(http_context):
    http = http_context
    watch = seed(http)
    for name in ("第一节点", "第二节点", "第一节点"):
        watch = change(http, watch, name)
    current, = _get(http)["items"]
    history = _get(http, "?feed=watch")["items"]
    assert len(history) == 3 and len({item["id"] for item in history}) == 3
    assert current == history[0]
    for record, node in zip(history, ("第一节点", "第二节点", "第一节点"), strict=True):
        path = "?detail=" + record["id"]
        assert node in _get(http, path)["item"]["text"]
        _get(http, path, 400, subject="user-b")
    _ack(http, history[1])
    assert not _get(http)["items"][0]["read"]
    assert [r["read"] for r in _get(http, "?feed=watch")["items"]] == [False, True, False]
    http.service.sessions.mark_expired(http.sessions[OWNER]["session_id"])
    _get(http, path, 400)


def test_expiry_coalesced_per_system_without_downstream_error(http_context):
    http = http_context
    setup_log(http)
    for system in ("oa", "taihua"):
        session = http.service.sessions.find(user_subject=OWNER, system_id=system)
        for _ in range(2):
            http.service.sessions.mark_expired(session["session_id"], "synthetic-private-error")
    alerts = _get(http)["alerts"]
    assert len(alerts) == 2 and {i["system"] for i in alerts} == {"oa", "taihua"}
    assert "synthetic-private-error" not in str(alerts)
    assert "synthetic-private-error" not in _get(http, "?detail=" + alerts[0]["id"])["item"]["text"]
    assert not _get(http, subject="user-b").get("alerts")


def _schedule(context, monkeypatch, web=True):
    service, target, *_ = context
    session = service.sessions.get_or_create(user_subject=OWNER, system_id="oa", expected_principal_ref="synthetic")
    service.sessions.activate(session["session_id"], observed_principal_ref="synthetic")
    settings, account, claim, clock, _ = _claim_schedule(context, workspace=web, telegram=True)
    monkeypatch.setattr(tasks, "_utc_now", lambda: clock[0].isoformat())
    monkeypatch.setattr(tasks, "_utc_after", lambda seconds: (clock[0] + timedelta(seconds=seconds)).isoformat())
    class LocalClock(datetime):
        @classmethod
        def now(cls, tz=None):
            return clock[0].astimezone(tz)
    monkeypatch.setattr(events, "datetime", LocalClock)
    result = {"items": ROWS, "coverage": {"status": "complete", "hasMore": False}}
    section = _pending_section(result, None)
    report = DigestReport(section, True, _selections(result, section))
    monkeypatch.setattr(digest, "collect_oa_daily_digest", lambda *a, **kw: report)
    return (service, target, account, clock, lambda: digest.publish_scheduled_oa_digest(
        service, claim, now=clock[0], clock=settings._now))


def test_concurrent_publication_reuses_same_body_and_delivery(context, monkeypatch):
    service, target, account, _, run = _schedule(context, monkeypatch)
    barrier = Barrier(2)
    previous = digest.collect_oa_daily_digest
    def collect(*a, **kw):
        barrier.wait(timeout=10)
        return previous(*a, **kw)
    monkeypatch.setattr(digest, "collect_oa_daily_digest", collect)
    with ThreadPoolExecutor(2) as pool:
        a, b = list(pool.map(lambda _: run(), range(2)))
    assert {a["status"], b["status"]} == {"published", "reused"}
    assert a["timelineEntryId"] == b["timelineEntryId"] and a["deliveryId"] == b["deliveryId"]
    with service.tasks._connect() as db:
        row, = db.execute("SELECT * FROM service_events").fetchall()
        assert row["entry"] == a["timelineEntryId"] and row["delivery"] == a["deliveryId"]
        assert row["account"] == account["account_id"] and row["endpoint"] == target["endpoint_id"]
        assert db.execute("SELECT count(*) FROM notification_outbox").fetchone()[0] == 1
        assert db.execute("SELECT count(*) FROM workspace_notification_reads").fetchone()[0] == 0


@pytest.mark.parametrize("web", [True, False])
def test_single_part_telegram_proof_and_web_selection_require_identical_fresh_target(context, monkeypatch, web):
    service, target, acct, clock, run = _schedule(context, monkeypatch, web)
    result = run()
    kwargs = {**arguments_for_claim(target), "host_instance_id": "openclaw-default"}
    claim, = service.claim_host_notifications(**kwargs)["notifications"]
    assert claim["scheduled"] and "第 2 项" in claim["message"]
    ack = dict(**kwargs, delivery_id=result["deliveryId"], attempt_count=1, succeeded=True)
    with pytest.raises(ValueError):
        service.acknowledge_host_notification(**ack, telegram_message_id=True)
    service.acknowledge_host_notification(**ack, telegram_message_id=91)
    service.acknowledge_host_notification(**ack, telegram_message_id=92)
    with service.tasks._connect() as db:
        db.execute("BEGIN IMMEDIATE")
        receipt, = db.execute("SELECT * FROM service_delivery_receipts").fetchall()
        assert receipt["message"] == 91
        event, = db.execute("SELECT * FROM service_events").fetchall()
        assert not db.execute("SELECT 1 FROM workspace_notification_reads").fetchone()
        endpoint = target["endpoint_id"]
        row = {"subject": OWNER, "channel": "telegram", "endpoint": endpoint, "created": time.time() + 2,
               "context": {"options": {"inbound": 95, "presentedBefore": time.time() + 1}}}
        native = dict(row, id="synthetic", context=dict(options=dict(row["context"]["options"], unmatchedReply=91)))
        reference = events.digest_reference(service, db, native)
        assert "第 2 项" in reference and event["id"] not in reference
        resumed = dict(native, context=dict(options=dict(native["context"]["options"],
            digestSelection={"event": event["id"]})))
        assert events.digest_reference(service, db, resumed) == reference
        assert "第 2 项" not in events.digest_reference(service, db, dict(resumed, endpoint="another"))
        assert not db.execute("SELECT 1 FROM workspace_notification_reads").fetchone()
        assert not events.digest_reference(service, db, dict(native, endpoint="another"))
        if web:
            selected = events.web_digest_selection(service, db, OWNER, acct["account_id"], event["id"], 2)
            assert '"number": 2' in events.digest_reference(
                service, db, dict(row, channel="web", context=dict(options=dict(digestSelection=selected))))
        assert not events.digest_selection(service, db, row, 92, "办理第 1 项")
        assert not events.digest_selection(service, db, {**row, "endpoint": "another"}, 91, "办理第 1 项")
        assert events.digest_selection(service, db, row, 91, "办理第 3 项")["error"]
        assert events.digest_selection(service, db, row, 91, "办理第 1、2 项")["error"]
        assert events.digest_selection(service, db, row, 91, "办理第 1 项并提交")["error"]
        choice = events.digest_selection(service, db, row, 91, "查看第 1 项")
        assert choice == {"event": event["id"], "number": 1}
        assert db.execute("SELECT count(*) FROM workspace_notification_reads").fetchone()[0] == int(web)
        web_args = service, db, OWNER, acct["account_id"], event["id"]
        if web:
            assert events.web_digest_selection(*web_args, 1) == choice
        else:
            with pytest.raises(PermissionError):
                events.web_digest_selection(*web_args, 1)
        row["context"]["options"]["digestSelection"] = choice
        current = [ROWS[1], {**ROWS[0], "read": True}]
        assert "清单第 2 项" in events.review_selection(service, db, row, current)
        for changed in ([ROWS[1]], [ROWS[0], ROWS[0]], [{**ROWS[0], "category": "变更"}]):
            assert "已变化" in events.review_selection(service, db, row, changed)
        db.execute("UPDATE workspace_accounts SET state='disabled' WHERE account_id=?", (acct["account_id"],))
        assert events.digest_selection(service, db, row, 91, "办理第 1 项")["error"]
        db.execute("UPDATE workspace_accounts SET state='active' WHERE account_id=?", (acct["account_id"],))
        clock[0] += timedelta(days=1)
        assert events.digest_selection(service, db, row, 91, "办理第 1 项")["error"]
        with pytest.raises(PermissionError):
            events.web_digest_selection(*web_args, 1)


def test_late_ack_does_not_create_a_quote_or_retry(context, monkeypatch):
    service, target, _, clock, run = _schedule(context, monkeypatch)
    result = run()
    kwargs = {**arguments_for_claim(target), "host_instance_id": "openclaw-default"}
    claim, = service.claim_host_notifications(**kwargs)["notifications"]
    clock[0] += timedelta(minutes=20)
    service.acknowledge_host_notification(**kwargs, delivery_id=result["deliveryId"], attempt_count=claim["attemptCount"],
                                          succeeded=True, telegram_message_id=91)
    assert not service.claim_host_notifications(**kwargs)["notifications"]
    assert service.tasks.get_delivery(result["deliveryId"])["state"] == "failed"
    with service.tasks._connect() as db:
        assert not db.execute("SELECT 1 FROM service_delivery_receipts").fetchone()


def test_digest_truncated_redacted_partial_or_duplicate_is_read_only():
    for rows in ([ROWS[0], ROWS[0]], [{"title":"标题"}], [{**ROWS[0], "title": "a" * 111}],
                 [{**ROWS[0], "title": "https://example.test/"}],
                 [{**ROWS[0], "affair_id": str(i), "title": "a" * 100} for i in range(35)]):
        payload = {"coverage": {"status": "complete"}, "items": rows}
        assert not _selections(payload, _pending_section(payload, None))
    payload = {"coverage": {"status": "partial"}, "items": ROWS}
    assert not _selections(payload, _pending_section(payload, None))


@pytest.mark.parametrize("host", ["nanobot", "pi"])
def test_directly_provisioned_account_publishes_without_openclaw(context, host):
    service = context[0]
    account = _workspace_account(service)
    aid = account["account_id"]
    with service.tasks._connect() as db:
        db.execute("UPDATE workspace_accounts SET endpoint_id=NULL WHERE account_id=?", (aid,))
        db.execute("UPDATE client_endpoints SET state='revoked' WHERE endpoint_id=?", (account["endpoint_id"],))
    directory = service.workspace.hosts
    directory.save_instance("office", host_type=host, display_name="office", route_ref="route-office",
        adapter_version="0.4.2", state="enabled", subjects=[OWNER], expected_revision=0,
        actor="admin", reason="synthetic test")
    endpoint, _ = service.tasks.ensure_endpoint(user_subject=OWNER, agent_host=host, account_id=aid, token_id="test",
        client_type="web", external_subject=aid, endpoint_key="direct-web", conversation_ref="direct-session")
    directory.bind(aid, "office", endpoint_id=endpoint["endpoint_id"], credential_ref="cred-synthetic")
    settings, _, claimed, clock, _ = _claim_schedule(context, workspace=True, telegram=False)
    publication = digest.publish_scheduled_oa_digest(service, claimed, now=clock[0], clock=settings._now)
    assert publication["status"] == "published"
    with service.tasks._connect() as db:
        assert db.execute("SELECT source_endpoint_id FROM user_timeline WHERE entry_id=?",
                          (publication["timelineEntryId"],)).fetchone()[0] == endpoint["endpoint_id"]
    assert not service.tasks.list_outbox(user_subject=OWNER)


def test_pausing_telegram_keeps_workspace_channel(context, monkeypatch):
    service, target, _, _, run = _schedule(context, monkeypatch)
    with service.tasks._connect() as db:
        conversation_heads.pause(db, OWNER, target["endpoint_id"], True)
    publication = run()
    assert publication["status"] == "partial" and publication["timelineEntryId"] and not publication["deliveryId"]


def test_log_reminder_respects_independent_workspace_consent(ctx):
    ctx.due()
    with ctx.service.tasks._connect() as db:
        conversation_heads.pause(db, OWNER, ctx.tg, True)
    assert ctx.scheduler.run_due() == {"claimed": 1, "published": 1}
    assert len(ctx.timeline()) == 1 and not ctx.outbox()


def test_scheduled_original_on_three_web_views_is_read_only_after_relogin(http_context, monkeypatch):
    from agentbridge.workspace import notifications
    http = http_context
    service, acct = http.service, http.accounts[OWNER]
    settings = service.oa_digest_settings
    now = datetime.now(timezone.utc) + timedelta(minutes=2)
    when = now.astimezone(events.SHANGHAI).strftime("%H:%M")
    settings.clock = lambda: now - timedelta(minutes=2)
    saved = settings.update(acct, dict(enabled=True, time=when, workspace=True, telegramEndpointId=None,
                                        expectedVersion=0))
    clock = datetime.fromisoformat(saved["nextRunAt"])
    settings.clock = lambda: clock
    class LocalClock(datetime):
        @classmethod
        def now(cls, tz=None):
            return clock.astimezone(tz)
    monkeypatch.setattr(events, "datetime", LocalClock)
    monkeypatch.setattr(notifications, "datetime", LocalClock)
    monkeypatch.setattr(tasks, "_utc_now", lambda: clock.isoformat())
    monkeypatch.setattr(service.adapter, "list_workflows", lambda *a, **kw: {
        "collection": "pending", "items": ROWS, "coverage": {"status": "complete"}})
    assert settings.run_due()["claimed"] == 1
    item, = _get(http)["items"]
    detail = _get(http, "?detail=" + item["id"])
    assert detail["item"]["numbers"] == [1, 2]
    assert not detail["item"]["read"] and "第 2 项" in detail["item"]["text"]
    assert item["at"] == clock.isoformat()
    _ack(http, item)
    for host in ("openclaw", "nanobot", "pi"):
        published = http.app.notifications({**acct, "_workspace_view_instance": host}, detail=item["id"])
        assert published["item"]["read"] and published["item"]["text"] == detail["item"]["text"]
    sid = http.sessions[OWNER]["session_id"]
    service.sessions.mark_expired(sid)
    _get(http, "?detail=" + item["id"], 400)
    service.sessions.activate(sid, observed_principal_ref="Alice")
    old = _get(http, "?detail=" + item["id"])
    assert old["visibility"] != detail["visibility"]
    assert old["item"]["numbers"] == [] and old["item"]["read"]
    assert old["item"]["text"] == detail["item"]["text"]
    assert not service.tasks.list_outbox(user_subject=OWNER)


def test_revoked_watch_grant_hides_historical_digest_body(http_context):
    from tests.authorization_fixtures import grant_permissions
    http = http_context
    publish(http, "digest")
    item, = _get(http)["items"]
    with http.app.store._connect() as db:
        db.execute("UPDATE user_timeline SET text='关注事项｜1 项关注中，本期记录到 1 次变化'")
    assert "关注事项" in _get(http, "?detail=" + item["id"])["item"]["text"]
    grant_permissions(http.service.user_grants, OWNER, ["oa.workflow.read"])
    _get(http, "?detail=" + item["id"], 400)
    grant_permissions(http.service.user_grants, OWNER, [])
    assert _get(http)["alerts"][0]["reason"] == "access"


def test_connection_checks_merge_until_recovery_without_rearming_telegram(http_context):
    http = http_context
    setup_log(http)
    sessions = http.service.sessions
    oa = http.sessions[OWNER]["session_id"]
    taihua = sessions.find(user_subject=OWNER, system_id="taihua")["session_id"]
    def defer(sid, source="keepalive"):
        sessions.record_event(sid, event_type="check_deferred", source=source, reason="private diagnostics")

    defer(oa, "admin_live_check")
    assert not _get(http).get("alerts")
    defer(oa)
    first, = _get(http)["alerts"]
    assert first["system"] == "oa" and first["reason"] == "deferred"
    detail_path = "?detail=" + first["id"]
    assert "原登录状态已保留" in _get(http, detail_path)["item"]["text"]
    assert request(http, "POST", PATH + "/read", body={"ids": [first["id"]]})[0] == 200
    defer(oa, "login_reuse")
    defer(oa)
    defer(taihua, "capability:taihua.work_log.my.read")
    alerts = {item["system"]: item for item in _get(http)["alerts"]}
    assert alerts["oa"] == {**first, "read": True} and not alerts["taihua"]["read"]
    assert "private diagnostics" not in str(alerts) + str(_get(http, detail_path))
    assert not _get(http, subject="user-b").get("alerts")
    sessions.record_keepalive(oa)
    sessions.activate(taihua, observed_principal_ref="Alice")
    assert not _get(http).get("alerts")
    _get(http, detail_path, 400)
    defer(oa)
    again, = _get(http)["alerts"]
    assert again["id"] != first["id"] and not again["read"]
    sessions.mark_expired(oa)
    expired, = _get(http)["alerts"]
    assert expired["reason"] == "expired" and expired["id"] != again["id"]
    assert not http.workers and not http.read.called and not http.service.tasks.list_outbox(user_subject=OWNER)


def test_digest_receipt_allows_same_second_and_brief_ack_lag_but_rejects_stale_turns(context, monkeypatch):
    service, target, _, _, run = _schedule(context, monkeypatch, web=True)
    result = run()
    kwargs = {**arguments_for_claim(target), "host_instance_id": "openclaw-default"}
    service.claim_host_notifications(**kwargs)
    service.acknowledge_host_notification(**kwargs, delivery_id=result["deliveryId"], attempt_count=1,
                                          succeeded=True, telegram_message_id=91)
    with service.tasks._connect() as db:
        recorded = db.execute("SELECT recorded FROM service_delivery_receipts").fetchone()[0]
        endpoint = target["endpoint_id"]
        same_second = int(recorded)
        # Same-second Telegram integer receivedAt (recorded has fractional seconds > presentedBefore).
        same_sec_row = {"subject": OWNER, "channel": "telegram", "endpoint": endpoint,
                        "created": recorded + 0.2,
                        "context": {"options": {"inbound": 92, "presentedBefore": same_second}}}
        assert events.digest_selection(service, db, same_sec_row, 91, "办理第 1 项")["number"] == 1
        # Host ACK recorded briefly after inbound turn creation, with strict message ID order 91 < 92.
        late_ack_row = {"subject": OWNER, "channel": "telegram", "endpoint": endpoint,
                        "created": recorded - 2.0,
                        "context": {"options": {"inbound": 92, "presentedBefore": same_second - 2}}}
        assert events.digest_selection(service, db, late_ack_row, 91, "办理第 1 项")["number"] == 1
        # Much older turn cannot retroactively bind to a much later receipt.
        stale_row = {"subject": OWNER, "channel": "telegram", "endpoint": endpoint,
                     "created": recorded - 120.0,
                     "context": {"options": {"inbound": 92, "presentedBefore": same_second - 120}}}
        assert events.digest_selection(service, db, stale_row, 91, "办理第 1 项")["error"]
        # Non-monotonic message id still fails closed.
        reordered_row = {"subject": OWNER, "channel": "telegram", "endpoint": endpoint,
                         "created": recorded + 1.0,
                         "context": {"options": {"inbound": 91, "presentedBefore": same_second + 1}}}
        assert events.digest_selection(service, db, reordered_row, 91, "办理第 1 项")["error"]


def test_publication_endpoint_stays_anchored_when_alphabetically_earlier_host_is_added(context):
    service = context[0]
    account = _workspace_account(service)
    aid = account["account_id"]
    with service.tasks._connect() as db:
        db.execute("UPDATE workspace_accounts SET endpoint_id=NULL WHERE account_id=?", (aid,))
        db.execute("UPDATE client_endpoints SET state='revoked' WHERE endpoint_id=?", (account["endpoint_id"],))
    directory = service.workspace.hosts
    directory.save_instance("pi-office", host_type="pi", display_name="Pi", route_ref="route-pi",
        adapter_version="0.1.28", state="enabled", subjects=[OWNER], expected_revision=0,
        actor="admin", reason="synthetic test")
    pi_ep, _ = service.tasks.ensure_endpoint(user_subject=OWNER, agent_host="pi", account_id=aid, token_id="tok-pi",
        client_type="web", external_subject=aid, endpoint_key="pi-web", conversation_ref="pi-session")
    directory.bind(aid, "pi-office", endpoint_id=pi_ep["endpoint_id"], credential_ref="cred-pi")
    with service.tasks._connect() as db:
        before = events.publication_endpoint(db, OWNER, aid)
    assert before[0] == pi_ep["endpoint_id"]
    # Later bind an alphabetically earlier instance ("nanobot-office" < "pi-office").
    directory.save_instance("nanobot-office", host_type="nanobot", display_name="NanoBot", route_ref="route-nb",
        adapter_version="0.3.20", state="enabled", subjects=[OWNER], expected_revision=0,
        actor="admin", reason="synthetic test")
    nb_ep, _ = service.tasks.ensure_endpoint(user_subject=OWNER, agent_host="nanobot", account_id=aid, token_id="tok-nb",
        client_type="web", external_subject=aid, endpoint_key="nb-web", conversation_ref="nb-session")
    directory.bind(aid, "nanobot-office", endpoint_id=nb_ep["endpoint_id"], credential_ref="cred-nb")
    with service.tasks._connect() as db:
        after = events.publication_endpoint(db, OWNER, aid)
        all_eps = [ep[0] for ep in events.web_endpoints(db, OWNER, aid)]
    assert after == before
    assert all_eps == [pi_ep["endpoint_id"], nb_ep["endpoint_id"]]


@pytest.mark.parametrize("change", ["past_day", "pause_resume", "rebind"])
def test_queued_digest_cannot_be_revived_by_a_later_day_or_recipient_aba(context, monkeypatch, change):
    service, target, _, clock, run = _schedule(context, monkeypatch)
    result = run()
    if change == "past_day":
        clock[0] += timedelta(days=1)
    elif change == "pause_resume":
        with service.tasks._connect() as db:
            for pause in (True, False):
                conversation_heads.pause(db, OWNER, target["endpoint_id"], pause)
    else:
        from tests.watch_recipients import recipient
        recipient(service, OWNER, target["external_subject"])
        recipient(service, OWNER, target["external_subject"], token_id=target["token_id"])
    assert not service.claim_host_notifications(**arguments_for_claim(target))["notifications"]
    row = service.tasks.get_delivery(result["deliveryId"])
    assert not row["acknowledged_at"]
    with service.tasks._connect() as db:
        assert not db.execute("SELECT 1 FROM service_delivery_receipts").fetchone()
        assert db.execute("SELECT count(*) FROM service_events").fetchone()[0] == 1
