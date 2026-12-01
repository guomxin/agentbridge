"""Exercise the real owner loop while discovery and binding reads are slow."""

from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace
import sys
import threading
import time

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "integrations/nanobot-agentbridge"))

from nanobot_agentbridge.channel_steps import Request
from nanobot_agentbridge.telegram import TelegramPilot, TelegramUnavailable
from tests.support.channel_idle import close


@pytest.fixture
def channel(tmp_path):
    made = []

    def create(host="nanobot", *, paired=False):
        owner = threading.get_ident()
        binding = {"user_subject": "fixture", "endpoint_id": "fixture-endpoint",
                   "endpoint_key": "telegram:8001:501", "session_key": "fixture-conversation",
                   "credential_ref": "tg-" + "a" * 64}
        routes = {} if paired else {"501": deepcopy(binding)}
        state = SimpleNamespace(owner=owner, routes=routes, binding=binding, updates=[], calls=[],
            verified=True, binding_hold=None, peers_hold=None, replies=[], binding_entered=threading.Event(),
            peers_entered=threading.Event(), delivered=[], resolve_count=0)

        class Gateway:
            host_type = host

            def resolve_telegram_sender(self, bot, chat):
                assert threading.get_ident() != owner
                state.resolve_count += 1
                return deepcopy(state.binding)

            def verify_telegram_binding(self, value):
                assert threading.get_ident() != owner
                state.binding_entered.set()
                if state.binding_hold is not None:
                    assert state.binding_hold.wait(5)
                return state.verified and value == state.binding

            def _request(self, route, body, **options):
                assert threading.get_ident() != owner
                state.calls.append((route, deepcopy(body)))
                if route == "telegram-mirror-peers":
                    state.peers_entered.set()
                    if state.peers_hold is not None:
                        assert state.peers_hold.wait(5)
                    return {"senderIds": ["501"]}
                if route == "telegram-notifications":
                    return {"deliveries": state.replies}
                if route == "telegram-workspace-media":
                    return {"available": False}
                assert route == "known-receipt"
                return {"recorded": True}

        def local_bindings():
            assert threading.get_ident() == owner
            return routes

        def sender(chat):
            assert threading.get_ident() == owner
            return "fixture" if chat == 501 else None

        def api(method, **options):
            assert threading.get_ident() == owner
            if method == "sendMessage":
                state.delivered.append(options)
                return {"message_id": len(state.delivered), "from": {"id": 8001},
                        "chat": {"id": options["chat_id"], "type": "private"}}
            assert method == "getUpdates"
            updates, state.updates = state.updates, []
            return updates

        pilot = TelegramPilot(tmp_path / (str(len(made)) + ".db"), api=SimpleNamespace(call=api),
            gateway=Gateway(), bindings=local_bindings, bot_id=8001, instance="fixture",
            allow_pairing=True, sender_subject=sender if host == "pi" else None)
        made.append((pilot, state))
        return pilot, state

    yield create
    for pilot, state in made:
        for hold in (state.binding_hold, state.peers_hold):
            if hold is not None:
                hold.set()
        close(pilot)


def tick(pilot):
    pilot.next_notifications = 0
    started = time.monotonic()
    pilot.poll_once()
    assert time.monotonic() - started < .5, "Idle network read blocked the owner"


def until(pilot, check):
    end = time.monotonic() + 3
    while not check():
        assert time.monotonic() < end
        tick(pilot)
        time.sleep(.002)


@pytest.mark.parametrize("host", ["nanobot", "pi"])
@pytest.mark.parametrize("paired", [False, True])
@pytest.mark.parametrize("slow", ["binding", "peers"])
def test_slow_idle_read_leaves_owner_receipts_and_empty_queue_progress(channel, host, paired, slow):
    pilot, state = channel(host, paired=paired)
    hold = threading.Event()
    setattr(state, slow + "_hold", hold)
    # Previously discovered peers are only candidates; every poll still needs
    # this request's live binding check, including paired-only configurations.
    pilot._mirror_peers_cache = [501]
    completed = []

    def receipt():
        reply = yield Request("known-receipt", {}, stage="ack")
        assert threading.get_ident() == state.owner and reply["recorded"]
        pilot.db.execute("SELECT 1").fetchone()
        completed.append(True)

    pilot.legacy_steps.submit("receipt", receipt())
    until(pilot, lambda: completed and getattr(state, slow + "_entered").is_set())
    for _ in range(10):
        tick(pilot)
    assert not state.delivered
    assert sum(route == "telegram-mirror-peers" for route, _ in state.calls) == 1
    assert len(pilot.terminal.idle.checks) <= 1
    if slow == "binding":
        assert not any(route == "telegram-notifications" for route, _ in state.calls)
    hold.set()
    until(pilot, lambda: any(route == "telegram-notifications" for route, _ in state.calls))
    if paired:
        assert state.resolve_count >= 1 and pilot._paired_bindings[501] == state.binding


@pytest.mark.parametrize("host", ["nanobot", "pi"])
def test_late_static_binding_check_cannot_claim_after_local_repair(channel, host):
    pilot, state = channel(host)
    pilot._mirror_peers_cache = [501]
    state.binding_hold = threading.Event()
    tick(pilot)
    assert state.binding_entered.wait(1)
    snapshot, future = pilot.terminal.idle.checks[("poll", 501)]
    state.routes["501"] = {**state.binding, "credential_ref": "tg-" + "b" * 64}
    state.binding_hold.set()
    future.result(timeout=1)
    tick(pilot)
    assert not any(route == "telegram-notifications" for route, _ in state.calls)
    assert pilot._paired_bindings == {}


def test_private_sender_gate_precedes_binding_map_and_late_read_keeps_new_cache(channel):
    pilot, state = channel("pi", paired=True)
    pilot.bindings = lambda: pytest.fail("Unknown sender must not read the identity mapping")
    assert pilot._binding(502) == (None, None)
    pilot.bindings = lambda: {}
    snapshot = pilot._binding_snapshot(501)
    newer = {**state.binding, "credential_ref": "tg-" + "b" * 64}
    pilot._paired_bindings[501] = newer
    assert pilot._accept_binding(snapshot, {"binding": None, "cached": None}) == (None, None)
    assert pilot._paired_bindings[501] == newer


def test_idle_queue_rejection_is_consumed_without_blocking_owner_or_claiming(channel):
    from concurrent.futures import Future
    from agentbridge.workspace.gateway import GatewayRequestError
    pilot, state = channel()
    pilot._mirror_peers_cache = [501]

    def full(*args, **kwargs):
        future = Future()
        future.set_exception(GatewayRequestError("CHANNEL_QUEUE_FULL", "Synthetic full queue"))
        return future

    pilot.terminal.idle.executor.submit = full
    for _ in range(4):
        tick(pilot)
    assert len(pilot.terminal.idle.checks) <= 1
    assert not any(route == "telegram-notifications" for route, _ in state.calls)


@pytest.mark.parametrize("command", ["start", "enroll"])
@pytest.mark.parametrize("inflight", [False, True])
def test_pairing_action_invalidates_discovery_delay_and_discards_older_reply(channel, command, inflight):
    pilot, state = channel()
    pilot._mirror_peers_cache = [502]
    pilot._mirror_peers_at = time.monotonic()
    idle = pilot.terminal.idle
    old = None
    if inflight:
        state.peers_hold = threading.Event()
        pilot._discover_mirror_peers()
        assert state.peers_entered.wait(1)
        old = idle.peers
    else:
        idle.next_peers = time.monotonic() + 100
    pilot.gateway.confirm_telegram_enrollment = lambda *args: True
    pilot.gateway.present_telegram_challenge = lambda *args: "12345678"
    text = "/start " + "a" * 32 if command == "start" else "/agentbridge link ABCDEFGH"
    pilot.ingest({"update_id": 1, "message": {"message_id": 1,
        "chat": {"id": 501, "type": "private"}, "from": {"id": 501, "is_bot": False}, "text": text}})
    assert idle.discovery_generation == 1 and idle.next_peers == 0
    assert pilot._mirror_peers_cache == [] and pilot.next_notifications == 0
    if inflight:
        # A pre-action discovery reply must neither restore its stale list nor
        # consume the fresh generation's retry/refresh deadline.
        state.peers_hold.set()
        old.result(timeout=1)
        assert pilot._discover_mirror_peers() == []
        assert idle.peers is not old
    else:
        assert pilot._discover_mirror_peers() == []
    idle.peers.result(timeout=1)
    assert pilot._discover_mirror_peers() == [501]
    assert sum(route == "telegram-mirror-peers" for route, _ in state.calls) == (2 if inflight else 1)


def test_failed_enrollment_does_not_invalidate_current_discovery(channel):
    pilot, state = channel()
    pilot._mirror_peers_cache = [501]
    pilot.terminal.idle.next_peers = deadline = time.monotonic() + 100
    pilot.gateway.confirm_telegram_enrollment = lambda *args: False
    pilot.ingest({"update_id": 1, "message": {"message_id": 1,
        "chat": {"id": 501, "type": "private"}, "from": {"id": 501, "is_bot": False},
        "text": "/agentbridge link ABCDEFGH"}})
    assert pilot.terminal.idle.discovery_generation == 0
    assert pilot.terminal.idle.next_peers == deadline and pilot._mirror_peers_cache == [501]


@pytest.mark.parametrize("host", ["nanobot", "pi"])
def test_completed_claim_requires_fresh_async_binding_and_rejects_revocation(channel, host):
    pilot, state = channel(host)
    pilot._mirror_peers_cache = [501]
    # Keep the original poll result pending manually so its fresh post-claim
    # check can be delayed independently of the pre-poll route read.
    state.binding_hold = threading.Event()
    from concurrent.futures import Future
    from nanobot_agentbridge.channel_work import started
    snapshot = pilot._binding_snapshot(501)
    binding, digest = pilot._accept_binding(snapshot, {"binding": state.binding, "cached": None})
    future = Future()
    future.channel_timing = started()
    future.set_result({"deliveries": [{"kind": "synthetic-must-not-consume"}]})
    pilot.terminal.pending_polls[501] = binding, digest, future
    consumed = []
    pilot.terminal._consume = lambda *args: consumed.append(args)
    tick(pilot)
    assert state.binding_entered.wait(1) and 501 in pilot.terminal.pending_polls
    state.verified = False
    state.binding_hold.set()
    check = pilot.terminal.idle.checks[("claimed", 501)][1]
    check.result(timeout=1)
    tick(pilot)
    assert not consumed and 501 not in pilot.terminal.pending_polls
    row = pilot.db.execute("SELECT reason FROM telegram_delivery_stages WHERE stage='claim'").fetchone()
    assert row[0] == "binding_changed"


@pytest.mark.parametrize("failed_update", [False, True])
def test_full_update_page_yields_completed_receipt_between_updates_without_advancing_failed_offset(channel, failed_update):
    pilot, state = channel()
    gate = threading.Event()
    observed = []
    original = pilot.gateway._request

    def request(route, *args, **kwargs):
        if route == "known-receipt":
            assert gate.wait(2)
        return original(route, *args, **kwargs)

    pilot.gateway._request = request

    def receipt():
        yield Request("known-receipt", {}, stage="ack")
        observed.append("receipt")

    pilot.legacy_steps.submit("receipt", receipt())
    future = pilot.legacy_steps.pending["receipt"][2]

    def ingest(update):
        assert threading.get_ident() == state.owner
        number = update["update_id"]
        observed.append(number)
        if number == 1:
            gate.set()
            future.result(timeout=1)
            if failed_update:
                raise TelegramUnavailable("Synthetic intake remains unacknowledged")
        else:
            assert "receipt" in observed

    pilot.ingest = ingest
    state.updates = [{"update_id": number} for number in range(1, 101)]
    tick(pilot)
    assert observed[:3] == [1, "receipt", 2]
    row = pilot.db.execute("SELECT next_update FROM channel_meta").fetchone()
    assert (row is None) if failed_update else row[0] == 101
