"""Synthetic wire-level checks for one-turn restrictions, through the real intake and turn stores."""
import json
import os
import time
from uuid import UUID

import pytest

from agentbridge.core import conversation_context as context, conversation_inbox as inbox
from agentbridge.core import conversation_tool_catalog as catalog, conversation_turns as turns, conversations as conv
from agentbridge.core.store_transactions import store_transaction
from tests.support.native_tool_scenarios import HOSTS, OWNER
from tests.test_conversation_mirrors import claim, gateway, policy, send  # noqa: F401
from tests.test_native_cross_endpoint import _checked, conversation  # noqa: F401
from tests.test_native_six_endpoints import ROUTE, _hash

BODY = "核对这份记录。"
RAW = "/once noSend,noHistory   " + BODY
LIMITS = dict(noSend=True, noHistory=True)


def test_mirror_source_remains_a_canonical_delivery_id_for_nanobot_and_pi(gateway):
    policy(gateway, "all")
    send(gateway)
    entry, = claim(gateway)
    assert str(UUID(entry["sourceEntryId"])) == entry["sourceEntryId"]


@pytest.fixture
def active(conversation, monkeypatch):
    routes = [dict(rule, autonomy=True) for rule in json.loads(os.environ[catalog.ROUTES])]
    monkeypatch.setenv(catalog.ROUTES, json.dumps(routes))
    monkeypatch.setattr(conversation[0], "invoke", lambda **kw: pytest.fail("unexpected downstream call"))
    return conversation


def private(active, host="pi"):
    service, start, _ = active
    with service.workspace._connect() as db:
        route = conv.endpoints(db, OWNER)[host + "-telegram"]
    rule = next(r for r in json.loads(os.environ[catalog.ROUTES]) if r["host"] == host)
    identity = dict(agentHost=host, hostVersion=rule["version"], hostInstanceId=rule["instance"])
    endpoint = route["key"]
    key = f"tg:{endpoint[9:]}:{start.next_message()}"
    scope = dict(endpointKey=endpoint, requestKey=key)
    if "routeRef" in route:
        scope["routeRef"] = route["routeRef"]

    def call(action, **data):
        if action != "receive":
            data.update(runId=key)
        return turns.host_call(service.workspace, OWNER, route["credential"], identity, action,
                               {**scope, **data}, service=service)

    request = dict(kind="limitedText", headProtocol=1, receivedAt=int(time.time()) + 2, inputHash=_hash(RAW),
                   bodyHash=_hash(BODY), turnLimits=LIMITS)
    opening = dict(message=RAW, hasExtras=False, skillProtocol=1, contextProtocol=1, toolProtocol=1, toolRoute=ROUTE)
    return call, request, opening


@pytest.mark.parametrize("host", HOSTS)
def test_replay_and_dual_hash_across_native_steps(active, monkeypatch, host):
    def unexpected(*args, **kwargs):
        pytest.fail("limitedText cannot select a different conversation")
    monkeypatch.setattr(inbox, "quoted", unexpected)
    monkeypatch.setattr(inbox, "locate", unexpected)
    op, receipt, opening = private(active, host)
    for _ in range(2):
        assert op("receive", **receipt)["mode"] == "shared"
    for change in (dict(bodyHash=_hash("换正文")), dict(inputHash=_hash(BODY)),
                   dict(turnLimits=dict(noSend=True)), dict(receivedAt=receipt["receivedAt"] + 1)):
        assert op("receive", **(receipt | change))["mode"] == "stop"
    opened = op("open", **opening)
    assert opened["toolSession"]["prompt"] == BODY and not opened["history"]
    with active[0].workspace._connect() as db:
        row, = db.execute("SELECT * FROM conversation_turns")
        assert row["input_hash"] == _hash(RAW) and row["prompt"] == BODY
        options = context.options_for(db, row)
        assert options["bodyHash"] == _hash(BODY) and options["turnLimits"] == LIMITS
    assert op("finish", **_checked(op, opened), answer="没有额外材料。")["allowed"]


def test_invalid_intake_never_queues_a_turn(active):
    op, receipt, _ = private(active)
    changes = [dict(replyTo=5), dict(quote="old"), dict(count=1), dict(media=True), dict(forward_origin={}),
               dict(kind="text"), dict(kind="media", count=1), dict(headProtocol=0), dict(inputHash=None),
               dict(bodyHash="bad"), dict(command="/continue"), dict(message=RAW)]
    for value in (None, [], {}, {"noFetch": False}, {"disable": True}, {"noFetch": 1}, {"noSend": "yes"}):
        changes.append(dict(turnLimits=value))
    for change in changes:
        assert op("receive", **(receipt | change))["mode"] == "stop"
    with active[0].workspace._connect() as db:
        assert not db.execute("SELECT 1 FROM conversation_turns").fetchone()


def test_replay_cannot_follow_a_new_endpoint_generation(active):
    op, receipt, opening = private(active)
    assert op("receive", **receipt)["mode"] == "shared"
    with active[0].workspace._connect() as db:
        conv.endpoints(db, OWNER)["pi-telegram"]["generation"] = "replacement"
    assert op("receive", **receipt)["mode"] == "stop"
    assert op("open", **opening)["mode"] == "stop"


@pytest.mark.parametrize("bad", ["sent_body", "unsigned", "body_hash", "controls", "extras", "old_host",
                                 "old_route", "prefix", "unknown", "nested", "duplicate", "empty", "plain"])
def test_open_never_downgrades_or_rebinds_limited_text(active, bad):
    op, receipt, opening = private(active)
    if bad == "unsigned":
        receipt.pop("bodyHash")
        receipt.pop("turnLimits")
        receipt["kind"] = "text"
    elif bad == "body_hash":
        receipt["bodyHash"] = _hash(RAW)
    elif bad == "controls":
        receipt["turnLimits"] = dict(noFetch=True)
    elif bad == "sent_body":
        opening["message"] = BODY
    elif bad == "extras":
        opening["hasExtras"] = True
    elif bad == "old_host":
        opening.pop("toolProtocol")
    elif bad == "old_route":
        opening["toolRoute"] = dict(ROUTE, model="old")
    else:
        message = dict(plain=BODY, prefix="/once@bot noSend,noHistory " + BODY, unknown="/once x " + BODY,
                       nested="/once noSend,noHistory /continue", duplicate="/once noSend,noSend,noHistory " + BODY,
                       empty="/once noSend,noHistory")[bad]
        if bad == "nested":
            receipt["bodyHash"] = _hash("/continue")
        receipt["inputHash"] = _hash(message)
        opening["message"] = message
    assert op("receive", **receipt)["mode"] == "shared"
    assert op("open", **opening)["mode"] == "stop"
    with active[0].workspace._connect() as db:
        assert not db.execute("SELECT 1 FROM conversation_tool_runs").fetchone()


@pytest.mark.parametrize("endpoint", ["nanobot-web", "openclaw-telegram"])
@pytest.mark.parametrize("change", ["turnLimits", "limitsDigest", "all", "alter", "invalid"])
def test_snapshot_loss_or_change_does_not_restore_delivery_or_finish(active, endpoint, change):
    service, start, _ = active
    op, opened = start(endpoint, BODY, turn_limits=LIMITS)
    proof = _checked(op, opened)
    tid = opened["turnId"]
    with store_transaction(service.workspace) as db:
        options = json.loads(db.execute(
            "SELECT options FROM conversation_turn_contexts WHERE turn=?", (tid,)).fetchone()[0])
        if change == "all":
            options.clear()
        elif change == "invalid":
            options = []
        elif change == "alter":
            options["turnLimits"].pop("noSend")
        else:
            options.pop(change)
        db.execute("UPDATE conversation_turn_contexts SET options=? WHERE turn=?", (json.dumps(options), tid))
        assert not context.can_send(db, tid)
    assert not op("finish", **proof, answer="无法核对。").get("allowed")


@pytest.mark.parametrize("limited", [False, True])
@pytest.mark.parametrize("fault", ["old_host", "other_model", "body"])
def test_invalid_open_cannot_route_to_legacy_or_hold_queue(active, monkeypatch, limited, fault):
    from agentbridge.core import conversation_decisions as decisions
    def rejected(*args, **kwargs):
        pytest.fail("unexpected legacy dispatch")
    for module, name in ((inbox, "locate"), (decisions, "claim"), (decisions, "resolve_claim")):
        monkeypatch.setattr(module, name, rejected)
    op, receipt, opening = private(active)
    if not limited:
        receipt = dict(kind="text", headProtocol=1, receivedAt=receipt["receivedAt"], inputHash=_hash(BODY))
        opening["message"] = BODY
    if fault == "old_host":
        opening.pop("toolProtocol")
    elif fault == "other_model":
        opening["toolRoute"] = dict(ROUTE, model="invalid")
    else:
        opening["message"] += "附加内容"
    assert op("receive", **receipt)["mode"] == "shared"
    assert op("open", **opening)["mode"] == "stop"
    with active[0].workspace._connect() as db:
        assert db.execute("SELECT state FROM conversation_turns").fetchone()[0] == "stopped"
    op, receipt, opening = private(active)
    assert op("receive", **receipt)["mode"] == "shared"
    assert op("open", **opening)["toolSession"]["prompt"] == BODY


@pytest.mark.parametrize("send", [True, False])
def test_origin_limits_checked_before_private_card_notification_and_reauthorization(active, monkeypatch, send):
    from agentbridge.core import conversation_notifications as notices
    service, start, _ = active
    op, view = start("pi-telegram", BODY, turn_limits={} if send else dict(noSend=True))
    assert op("finish", **_checked(op, view), answer="本人终答。")["allowed"]
    delivered = []
    with store_transaction(service.workspace) as db:
        origin = db.execute("SELECT * FROM conversation_turns WHERE id=?", (view["turnId"],)).fetchone()
        route = conv.endpoints(db, OWNER)[origin["endpoint"]]
        consumer = dict(subject=OWNER, host="pi", instance=route["instanceId"], source="shared",
                        endpoint_id=origin["endpoint"], token_id=route["credential"], pair_proof="fixture", endpoint_hash="demo")
        monkeypatch.setattr(notices, "_destination", lambda *_: (origin, consumer))
        monkeypatch.setattr(notices.views, "destinations", lambda *a, **kw: iter(()))
        monkeypatch.setattr(notices, "_send", lambda *args: delivered.append(args[1]))
        notices.publish(db, "fixture", "id", notices.WAITING, {}, "now")
        assert delivered == (["fixture"] if send else [])
        assert notices.allowed(db, service, dict(consumer, task_id="fixture", kind="interaction", interaction_id="i")) is send


@pytest.mark.parametrize("fault", ["rule_override", "scope_duplicate", "malformed", "mixed_models", "old_version"])
def test_autonomous_route_cannot_reenter_business_dispatch(active, monkeypatch, fault):
    from agentbridge.core import conversation_decisions as decisions
    op, receipt, opening = private(active)
    receipt = dict(kind="text", headProtocol=1, receivedAt=receipt["receivedAt"], inputHash=_hash(BODY))
    opening["message"] = BODY
    assert op("receive", **receipt)["mode"] == "shared"
    rows = json.loads(os.environ[catalog.ROUTES])
    rules = [{k: v for k, v in row.items() if k not in {"subject", "autonomy"}} for row in rows]
    config = dict(version=2, subjects=[OWNER], routes=rules)
    if fault == "rule_override":
        config["routes"] = [dict(r, autonomy=False) for r in rules]
    elif fault == "scope_duplicate":
        config["subjects"] *= 2
    elif fault == "mixed_models":
        config = [dict(row, model="alternate") for row in rows] + [dict(row, autonomy=False) for row in rows]
    elif fault == "old_version":
        config["routes"] = [dict(r, version="next") for r in rules]
    monkeypatch.setenv(catalog.ROUTES, "{" if fault == "malformed" else json.dumps(config))
    monkeypatch.setattr(decisions, "claim", lambda *a, **kw: pytest.fail("legacy dispatch"))
    assert op("open", **opening)["mode"] == "stop"
    with active[0].workspace._connect() as db:
        assert db.execute("SELECT state FROM conversation_turns").fetchone()[0] == "stopped"


@pytest.mark.parametrize("endpoint", [f"{host}-{ch}" for host in HOSTS for ch in ("web", "telegram")])
def test_native_turn_and_exact_controls_bypass_legacy_business_routing(active, monkeypatch, endpoint):
    from agentbridge.core import conversation_decisions as decisions

    _, start, _ = active
    rules = [dict(row, navigation=True) for row in json.loads(os.environ[catalog.ROUTES])]
    monkeypatch.setenv(catalog.ROUTES, json.dumps(rules))

    def reject(*args, **kwargs):
        pytest.fail("old semantic dispatch")

    for module, name in ((decisions.intents, "parse"), (decisions.skills, "catalog_for_selector"),
                         (decisions.memory, "skip_requested"), (decisions.memory, "command"),
                         (decisions.conversation_documents, "plan"), (catalog, "legacy_request")):
        monkeypatch.setattr(module, name, reject)
    for text in ("汇总今天工作，顺便查故障维修", "周报，先不保存", "停止任务", "待办第一项"):
        op, view = start(endpoint, text)
        assert op("finish", **_checked(op, view), answer="本轮仅展示文本。")["allowed"]
    if endpoint.endswith("telegram"):
        assert start(endpoint, "/pending", direct=True)
    assert start(endpoint, "确认发送deadbeef", direct=True)
