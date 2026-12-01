"""Network progress cannot change the single sender or its durable safety fences."""

from concurrent.futures import wait
from contextlib import asynccontextmanager
import asyncio
import json
import sqlite3
import threading
import time
from types import SimpleNamespace
from uuid import uuid4

import pytest

from tests.test_workspace_query_delivery import setup, deadline, drain, DELIVERY, ENDPOINT, TASK, PAIR
from nanobot_agentbridge.channel_work import ChannelDiagnostics, ChannelExecutor, started
from agentbridge.workspace.gateway import GatewayRequestError


def until(check, advance, timeout=2):
    end = time.monotonic() + timeout
    while not check():
        assert time.monotonic() < end, "Independent control progress stalled"
        advance()
        time.sleep(.001)


def test_slow_issue_never_blocks_an_independent_text_permit_send_or_ack(setup):
    pilot, terminal, gateway, binding = setup
    owner = threading.get_ident()
    slow, release = threading.Event(), threading.Event()
    text_id, entry = str(uuid4()), str(uuid4())
    actions = []

    def request(route, body, **options):
        assert threading.get_ident() != owner
        action, delivery = body["action"], body["deliveryId"]
        actions.append((delivery, action))
        if action == "issue":
            if delivery == DELIVERY:
                slow.set()
                assert release.wait(3)
                return gateway.result
            return {"available": True, "publicText": "独立文字", "leaseExpiresAt": deadline()}
        return {"allowed": True} if action == "begin" else {"recorded": True}

    def send(method, **params):
        assert threading.get_ident() == owner
        pilot.sent.append(params)
        return {"chat": {"id": 501, "type": "private"}, "from": {"id": pilot.bot_id},
                "message_id": len(pilot.sent) + 10}

    gateway._request, pilot.api.call = request, send
    queries = terminal.workspace_queries
    try:
        queries.claim(501, binding, "digest", gateway.event)
        assert slow.wait(1)
        queries.claim(501, binding, "digest", {"kind": "workspace_text_v2", "deliveryId": text_id,
            "attempt": 1, "pairingRef": PAIR, "sourceEntryId": entry, "partIndex": 1, "partCount": 1})
        until(lambda: text_id not in queries.pending, queries.drain)
        assert len(pilot.sent) == 1 and pilot.sent[0]["text"] == "独立文字"
        assert [action for delivery, action in actions if delivery == text_id] == ["issue", "begin", "ack"]
        assert [action for delivery, action in actions if delivery == DELIVERY] == ["issue"]
    finally:
        release.set()
        drain(terminal)
    assert len(pilot.sent) == 2


def test_failure_attempt_is_retained_after_later_success_without_body_or_destination(setup):
    pilot, terminal, gateway, binding = setup
    request = gateway._request
    def unavailable(route, body, **options):
        raise GatewayRequestError("GATEWAY_TIMEOUT", "Bearer synthetic-sensitive-detail")
    gateway._request = unavailable
    terminal.workspace_queries.claim(501, binding, "digest", gateway.event)
    drain(terminal)
    gateway._request = request
    gateway.event["attempt"] = 2
    terminal.workspace_queries.claim(501, binding, "digest", gateway.event)
    drain(terminal)
    rows = pilot.db.execute("SELECT * FROM telegram_delivery_stages ORDER BY sequence").fetchall()
    delivery_rows = [r for r in rows if r["stage"] in {"issue", "begin", "send", "ack"}]
    assert [(r["attempt"], r["stage"], r["reason"]) for r in delivery_rows][:2] == [
        (1, "issue", "transport_unavailable"), (2, "issue", "ok")]
    assert delivery_rows[-1]["stage"] == "ack" and len(pilot.sent) == 1
    content = json.dumps([dict(r) for r in rows])
    assert not any(value in content for value in ("sensitive", "Bearer", "https:", "first", PAIR))
    assert not {"chat", "bot", "binding", "text", "url"}.intersection(rows[0].keys())


def test_late_old_begin_response_never_sends_after_a_new_attempt_claim(setup):
    pilot, terminal, gateway, binding = setup
    entered, release = threading.Event(), threading.Event()
    original = gateway._request
    def begin(route, body, **options):
        if body.get("action") == "begin":
            entered.set()
            assert release.wait(3)
        return original(route, body, **options)
    gateway._request = begin
    queries = terminal.workspace_queries
    try:
        queries.claim(501, binding, "digest", gateway.event)
        until(entered.is_set, queries.drain)
        previous = queries.pending[DELIVERY][2]
        queries.claim(501, binding, "digest", {**gateway.event, "attempt": 2})
        until(lambda: not queries.pending, queries.drain)
        assert not pilot.sent
        assert gateway.actions[-1]["action"] == "ack"
        assert gateway.actions[-1]["attempt"] == 2 and gateway.actions[-1]["outcome"] == "delivery_unknown"
        release.set()
        previous.result(timeout=1)
        queries.drain()
        assert not pilot.sent
    finally:
        release.set()


def test_executor_is_bounded_and_reserves_control_progress():
    blocked, release, wake = threading.Event(), threading.Event(), threading.Event()
    executor = ChannelExecutor(wake.set, capacity=12)
    order = []
    def slow():
        blocked.set()
        assert release.wait(3)
    try:
        first = executor.submit(slow, lane="slow", endpoint="a")
        assert blocked.wait(1)
        # A second slow issue is queued while short work uses the second slot.
        second = executor.submit(lambda: order.append("slow-b"), lane="slow", endpoint="b")
        receipt = executor.submit(lambda: order.append("receipt"), lane="control", endpoint="a")
        assert receipt.result(timeout=1) is None and wake.wait(1)
        assert not second.done() and order == ["receipt"]
        more = [executor.submit(lambda: None, lane="slow", endpoint="b") for _ in range(11)]
        with pytest.raises(GatewayRequestError) as rejected:
            more[-1].result(timeout=1)
        assert rejected.value.code == "CHANNEL_QUEUE_FULL"
        assert len(executor.active) <= 2 and executor.slow == 1
    finally:
        release.set()
        executor.shutdown()
    assert first.done() and all(f.done() for f in more)


def test_control_bursts_are_finite_and_alternate_ready_endpoints():
    executor = ChannelExecutor()
    release, other_slot = threading.Event(), threading.Event()
    order = []
    try:
        hold = executor.submit(lambda: release.wait(3), lane="slow", endpoint="slow")
        active = executor.submit(lambda: other_slot.wait(3), lane="control", endpoint="a")
        queued = [executor.submit(lambda label=label: order.append(label), lane="control", endpoint=endpoint)
            for label, endpoint in [("a1", "a"), ("a2", "a"), ("b1", "b"), ("b2", "b")]]
        ordinary = executor.submit(lambda: order.append("ordinary"), lane="light", endpoint="c")
        other_slot.set()
        assert not wait([active, *queued, ordinary], timeout=1).not_done
        assert order[:3] == ["b1", "a1", "b2"]
        assert order.index("ordinary") < order.index("a2")
    finally:
        release.set()
        other_slot.set()
        executor.shutdown()


def test_shutdown_settles_admitted_future_even_before_its_worker_starts(monkeypatch):
    executor = ChannelExecutor()
    occupied, release, closing = threading.Barrier(3), threading.Event(), threading.Event()
    def hold_worker():
        occupied.wait(timeout=2)
        assert release.wait(3)
    # Occupy both threads to force the otherwise narrow submit/start boundary.
    guards = [executor.pool.submit(hold_worker) for _ in range(2)]
    occupied.wait(timeout=2)
    future = executor.submit(lambda: 42)
    original = executor.pool.shutdown
    def shutdown(*, wait=True, cancel_futures=False):
        original(wait=False, cancel_futures=cancel_futures)
        closing.set()
        original(wait=wait)
    monkeypatch.setattr(executor.pool, "shutdown", shutdown)
    closer = threading.Thread(target=executor.shutdown)
    closer.start()
    try:
        assert closing.wait(1)
        release.set()
        closer.join(2)
        assert not closer.is_alive() and future.done() and future.result() == 42
    finally:
        release.set()
        closer.join(3)
        original(wait=True)


def test_projection_receipt_is_recovered_before_a_revoked_binding_can_discard_it(tmp_path):
    from tests.support.nanobot_telegram_loopback import fixture
    from tests.support.channel_idle import close, settle
    with fixture(tmp_path) as (_, _, create):
        pilot = create()
        calls = []
        try:
            binding, digest = pilot._binding(501)
            with pilot.db:
                pilot.db.execute("INSERT INTO messages VALUES(?,?,?,?,?,'binding_changed',NULL,NULL)",
                    (pilot.bot_id, 501, 9, "alpha", digest))
                pilot.db.execute("INSERT INTO telegram_inbound_sources VALUES(?,?,?,?,?,?)",
                    (pilot.bot_id, 501, 9, json.dumps(binding), "a" * 64, "2026-12-01T00:00:00+00:00"))
                pilot.timeline.queue(501, 9, "user", "原问题", projection_mode="telegram_received_v2")
            pilot.timeline.fresh.clear()  # A new owner has only durable evidence.
            def original_receipt(original, *args, **options):
                assert original == binding and options["receipt_only"] is True
                calls.append(options)
                return True
            pilot.gateway.publish_telegram_timeline = original_receipt
            pilot._binding = lambda _: pytest.fail("Recovery must use the original frozen receipt route")
            settle(pilot, reconcile=False)
            assert len(calls) == 1
            assert pilot.db.execute("SELECT status FROM telegram_projection_outcomes").fetchone()[0] == "acknowledged"
        finally:
            close(pilot)


def test_long_poll_runs_once_per_endpoint_and_rechecks_original_binding(setup):
    pilot, terminal, gateway, binding = setup
    entered, release = threading.Event(), threading.Event()
    calls = []
    def hold(route, body, **options):
        calls.append(route)
        entered.set()
        assert release.wait(3)
        return {"deliveries": [gateway.event]}
    gateway._request = hold
    try:
        terminal.schedule_poll(501, binding, "digest", wait_seconds=1)
        assert entered.wait(1)
        for _ in range(5):
            terminal.schedule_poll(501, binding, "digest", wait_seconds=1)
            terminal.drain_polls()
        assert calls == ["telegram-notifications"]
        pilot.authorized = False
        release.set()
        assert not wait([row[2] for row in terminal.pending_polls.values()], timeout=1).not_done
        terminal.drain_polls()
        assert not terminal.pending_polls and not terminal.workspace_queries.pending and not pilot.sent
        assert pilot.db.execute("SELECT reason FROM telegram_delivery_stages WHERE stage='claim'").fetchone()[0] == "binding_changed"
    finally:
        release.set()
        terminal.claim_executor.shutdown()


def test_diagnostics_are_bounded_and_cannot_change_delivery_on_database_failure():
    db = sqlite3.connect(":memory:")
    diagnostics = ChannelDiagnostics(db)
    for index in range(11000):
        diagnostics.record(str(uuid4()), 1, "issue", started(), "transport_unavailable")
        if index % 200 == 0:
            diagnostics.flush()
    diagnostics.flush()
    assert db.execute("SELECT count(*) FROM telegram_delivery_stages").fetchone()[0] <= 10000
    with db:
        db.execute("DROP TABLE telegram_delivery_stages")
    diagnostics.record(str(uuid4()), 1, "ack", started())
    diagnostics.flush()
    assert not diagnostics.pending
    db.close()


@pytest.mark.parametrize("host_type", ["nanobot", "pi"])
def test_lane_is_selected_only_after_exact_persisted_claim(tmp_path, host_type):
    from aiohttp import web
    from nanobot_agentbridge.workspace_query_delivery import delivery_lane, record_claim
    path = tmp_path / "claims.sqlite"
    req = {"endpoint": ENDPOINT, "hostType": host_type}
    record_claim(path, ENDPOINT, DELIVERY, 1, TASK, PAIR)
    body = {"deliveryId": DELIVERY, "attempt": 1, "sourceTaskId": TASK, "pairingRef": PAIR, "action": "issue"}
    assert delivery_lane(req, path, body) == "delivery-issue-card"
    assert delivery_lane(req, path, {**body, "action": "begin"}) == "delivery-permit"
    for change in ({"sourceEntryId": str(uuid4()), "sourceTaskId": None, "partIndex": 1, "partCount": 1},
                   {"pairingRef": "b" * 64}, {"attempt": 2}, {"notificationKind": "public_status", "sourceEventId": str(uuid4())}):
        with pytest.raises((web.HTTPForbidden, web.HTTPBadRequest)):
            delivery_lane(req, path, {**body, **change})


def test_real_mcp_pool_separates_slow_card_from_permit_and_text(tmp_path):
    from nanobot_agentbridge.session_pool import McpSessionPool
    token = tmp_path / "token"
    token.write_text("synthetic-local-only")
    token.chmod(0o600)
    @asynccontextmanager
    async def factory(request):
        yield object(), {}, "L3"
    request = dict(subject="fixture", endpointKey="telegram:fixture", instance="fixture", mcpUrl="https://fixture.invalid",
                   tokenFile=str(token))
    async def run():
        pool = McpSessionPool(session_factory=factory)
        try:
            async with pool.session(request, lane="delivery-issue-card") as slow:
                async with asyncio.timeout(1):
                    async with pool.session(request, lane="delivery-permit") as permit:
                        assert slow[0] is not permit[0]
                    async with pool.session(request, lane="delivery-issue-text") as text:
                        assert text[0] is not slow[0]
        finally:
            await pool.close()
    asyncio.run(run())


@pytest.mark.parametrize("state, outcome", [("admission_unknown", "source_unavailable"), ("binding_changed", "revoked")])
def test_async_projection_finishes_unpublishable_legacy_rows_without_network(tmp_path, state, outcome):
    from tests.support.nanobot_telegram_loopback import fixture
    from tests.support.channel_idle import close
    with fixture(tmp_path) as (service, _, create):
        pilot = create()
        try:
            _, digest = pilot._binding(501)
            with pilot.db:
                pilot.db.execute("INSERT INTO messages VALUES(?,?,?,?,?,?,NULL,NULL)",
                    (pilot.bot_id, 501, 9, "alpha", digest, state))
                pilot.timeline.queue(501, 9, "user", "旧协议合成问题")
            pilot.timeline.advance()
            assert not pilot.timeline.pending and not service["timeline"]
            assert pilot.db.execute("SELECT status FROM telegram_projection_outcomes").fetchone()[0] == outcome
            assert not pilot.db.execute("SELECT 1 FROM telegram_chat_projection").fetchone()
        finally:
            close(pilot)
