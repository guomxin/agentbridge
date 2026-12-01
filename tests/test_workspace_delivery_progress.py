"""Delivery permits keep their original deadline and never transfer the Bot owner."""

from concurrent.futures import wait
from datetime import datetime, timezone
import threading
import time
from types import MethodType, SimpleNamespace
from uuid import uuid4

import pytest

from tests.test_workspace_query_delivery import setup, drain, DELIVERY
from agentbridge.workspace.gateway import GatewayRequestError
from nanobot_agentbridge.telegram import TelegramPilot
from nanobot_agentbridge.channel_work import ChannelExecutor
from nanobot_agentbridge import workspace_query_delivery as delivery


def until(check, advance, timeout=2):
    end = time.monotonic() + timeout
    while not check():
        assert time.monotonic() < end, "Delivery continuation did not advance"
        advance()
        time.sleep(.001)


def test_begin_budget_is_capped_by_deadline_at_worker_start(monkeypatch):
    clock, calls = [100.0], []
    monkeypatch.setattr(delivery.time, "time", lambda: clock[0])
    gateway = SimpleNamespace(_request=lambda route, payload, **options:
                              calls.append(options["timeout"]) or {"allowed": True})
    assert delivery._begin_before_deadline(gateway, "route", {}, 180) == {"allowed": True}
    clock[0] = 174.5  # The executor queue consumed most of the original lease.
    assert delivery._begin_before_deadline(gateway, "route", {}, 180) == {"allowed": True}
    clock[0] = 180
    assert delivery._begin_before_deadline(gateway, "route", {}, 180) == {"allowed": False, "expired": True}
    assert calls == [30.0, 5.5]


@pytest.mark.parametrize("outcome", ["success", "lost", "expired"])
def test_slow_permit_uses_remaining_original_budget_and_never_replays(setup, monkeypatch, outcome):
    pilot, terminal, gateway, binding = setup
    clock = [float(int(time.time()))]
    deadline = datetime.fromtimestamp(clock[0] + 20, timezone.utc).isoformat()
    gateway.result = {"available": True, "publicText": "合成答复", "leaseExpiresAt": deadline}
    monkeypatch.setattr(delivery.time, "time", lambda: clock[0])
    request, budgets = gateway._request, []

    def controlled(route, body, **options):
        if body.get("action") == "begin":
            budgets.append(options["timeout"])
            assert 8 < options["timeout"] <= 20
            clock[0] += 9 if outcome != "expired" else 21
            if outcome == "lost":
                gateway.actions.append(dict(body))
                raise GatewayRequestError("GATEWAY_TIMEOUT", "synthetic lost permit receipt")
        return request(route, body, **options)

    gateway._request = controlled
    queries = terminal.workspace_queries
    queries.claim(501, binding, "digest", gateway.event)
    drain(terminal)
    gateway.event["attempt"] = 2
    queries.claim(501, binding, "digest", gateway.event)
    drain(terminal)
    assert len(budgets) == 1
    assert len(pilot.sent) == (1 if outcome == "success" else 0)
    assert gateway.actions[-1]["outcome"] == {
        "success": "sent", "lost": "delivery_unknown", "expired": "unavailable"}[outcome]
    if outcome == "lost":
        assert pilot.db.execute("SELECT state,receipt FROM telegram_card_deliveries").fetchone()[:] == (
            "delivery_unknown", None)


def real_binding_hooks(pilot, gateway, binding, mode):
    owner = threading.get_ident()
    routes = {"501": dict(binding)} if mode == "static" else {}
    pilot.instance, pilot.allow_pairing, pilot.sender_subject = "fixture-host", mode == "paired", None

    class OwnerCache(dict):
        def get(self, *args):
            assert threading.get_ident() == owner
            return super().get(*args)

        def __setitem__(self, key, value):
            assert threading.get_ident() == owner
            return super().__setitem__(key, value)

        def pop(self, *args):
            assert threading.get_ident() == owner
            return super().pop(*args)

    pilot._paired_bindings = OwnerCache({501: dict(binding)} if mode == "paired" else {})

    def bindings():
        assert threading.get_ident() == owner
        return routes

    pilot.bindings = bindings
    gateway.verify_telegram_binding = lambda value: True
    gateway.resolve_telegram_sender = lambda bot, chat: dict(binding)
    for name in ("_binding_snapshot", "_read_binding", "_accept_binding", "_binding"):
        setattr(pilot, name, MethodType(getattr(TelegramPilot, name), pilot))
    _, digest = pilot._binding(501)
    return owner, routes, digest


@pytest.mark.parametrize("mode", ["static", "paired"])
@pytest.mark.parametrize("changed", [False, True])
def test_reservation_binding_io_is_off_owner_and_late_route_change_cannot_send(setup, mode, changed):
    pilot, terminal, gateway, binding = setup
    owner, routes, digest = real_binding_hooks(pilot, gateway, binding, mode)
    entered, release = threading.Event(), threading.Event()
    checked = []

    def verify(value):
        checked.append((threading.get_ident(), dict(value)))
        if threading.get_ident() != owner:
            entered.set()
            assert release.wait(3)
        return True

    gateway.verify_telegram_binding = verify
    queries = terminal.workspace_queries
    try:
        queries.claim(501, binding, digest, gateway.event)
        until(entered.is_set, queries.drain)
        started = time.monotonic()
        queries.drain()
        assert time.monotonic() - started < .2
        assert not pilot.db.execute("SELECT 1 FROM telegram_card_deliveries").fetchone()
        assert not pilot.sent
        if changed:
            if mode == "static":
                routes["501"] = {**binding, "credential_ref": "changed-static-owner"}
            else:
                pilot._paired_bindings[501] = {**binding, "credential_ref": "changed-pair-generation"}
        release.set()
        drain(terminal)
    finally:
        release.set()
    assert checked[0][0] != owner and checked[0][1] == binding
    assert len(pilot.sent) == (0 if changed else 1)
    if changed:
        assert [x["action"] for x in gateway.actions] == ["issue"]
        assert not pilot.db.execute("SELECT 1 FROM telegram_card_deliveries").fetchone()
    else:
        # The final authorization remains a fresh owner check immediately before sending.
        assert checked[-1][0] == owner
        assert [x["action"] for x in gateway.actions] == ["issue", "begin", "ack"]


def test_binding_revoked_while_begin_is_in_flight_never_reaches_bot(setup):
    pilot, terminal, gateway, binding = setup
    _, routes, digest = real_binding_hooks(pilot, gateway, binding, "static")
    entered, release = threading.Event(), threading.Event()
    request = gateway._request

    def delayed(route, body, **options):
        if body.get("action") == "begin":
            entered.set()
            assert release.wait(3)
        return request(route, body, **options)

    gateway._request = delayed
    try:
        terminal.workspace_queries.claim(501, binding, digest, gateway.event)
        until(entered.is_set, terminal.workspace_queries.drain)
        routes.clear()
        release.set()
        drain(terminal)
    finally:
        release.set()
    assert not pilot.sent
    assert gateway.actions[-1]["outcome"] == "unavailable"


def test_two_binding_checks_leave_delivery_permit_and_ack_executor_available(setup):
    pilot, terminal, gateway, binding = setup
    owner, _, digest = real_binding_hooks(pilot, gateway, binding, "static")
    idle = ChannelExecutor()
    terminal.idle = SimpleNamespace(executor=idle)
    release, both, calls = threading.Event(), threading.Event(), []

    def verify(value):
        if threading.get_ident() != owner:
            calls.append(dict(value))
            if len(calls) == 2:
                both.set()
            assert release.wait(3)
        return True

    gateway.verify_telegram_binding = verify
    gateway.result = {"available": True, "publicText": "合成文字", "leaseExpiresAt":
                      datetime.fromtimestamp(time.time() + 60, timezone.utc).isoformat()}
    queries = terminal.workspace_queries
    try:
        for _ in range(2):
            queries.claim(501, binding, digest, {"kind": "workspace_text_v2", "deliveryId": str(uuid4()),
                "attempt": 1, "pairingRef": gateway.event["pairingRef"], "sourceEntryId": str(uuid4()),
                "partIndex": 1, "partCount": 1})
        until(both.is_set, queries.drain)
        assert len(queries.pending) == 2
        assert queries.executor.submit(lambda: "permit").result(timeout=.5) == "permit"
        assert queries.executor.submit(lambda: "ack").result(timeout=.5) == "ack"
        assert not pilot.sent
    finally:
        release.set()
        drain(terminal)
        idle.shutdown()
        terminal.idle = None


def test_owner_wait_and_bot_call_are_measured_without_folding_binding_into_bot(setup):
    pilot, terminal, gateway, binding = setup
    original_binding, original_send = pilot._binding, pilot.api.call

    def binding_check(chat):
        time.sleep(.025)
        return original_binding(chat)

    def send(*args, **kwargs):
        time.sleep(.005)
        return original_send(*args, **kwargs)

    pilot._binding, pilot.api.call = binding_check, send
    queries = terminal.workspace_queries
    queries.claim(501, binding, "digest", gateway.event)
    assert not wait([x[2] for x in queries.pending.values()], timeout=2).not_done
    time.sleep(.025)  # Completed network work has not yet been consumed by its owner.
    drain(terminal)
    rows = [dict(r) for r in pilot.db.execute(
        "SELECT stage,duration_ms FROM telegram_delivery_stages WHERE delivery=? ORDER BY sequence", (DELIVERY,))]
    durations = {stage: [r["duration_ms"] for r in rows if r["stage"] == stage]
                 for stage in ("send", "bot_send", "owner_completion", "owner_dispatch")}
    assert len(durations["send"]) == len(durations["bot_send"]) == 1
    assert durations["send"][0] - durations["bot_send"][0] >= 20
    assert max(durations["owner_completion"]) >= 20
    assert len(durations["owner_dispatch"]) == 3
