"""Private daily-work controls in the shared NanoBot/Pi poller and L3 gateway."""
import asyncio
from contextlib import asynccontextmanager
from pathlib import Path
import sqlite3
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

from aiohttp import web
import pytest

from tests.support.channel_idle import settle
from tests.support.nanobot_telegram_loopback import fixture, update
from nanobot_agentbridge import telegram_daily_work, telegram_reception, telegram_tasks, telegram_timeline

ASK = "帮我总结今天的工作，看看还有哪些没写进日志。"
DRAFT = "日志草稿 123abc456def A1,A2"
PREPARE = "核对填写卡 123abc456def A1,A2"
ANSWER = {"state": "daily_work", "text": "今日工作汇总\nA1 · 测试 <文本>"}


def intercept(monkeypatch, pilot, reply):
    calls = []
    original = pilot.gateway._request

    def request(action, body, **kwargs):
        if action == "telegram-task" and body.get("operation") == "daily_work":
            calls.append((body, kwargs.get("timeout")))
            return reply(body)
        return original(action, body, **kwargs)

    monkeypatch.setattr(pilot.gateway, "_request", request)
    return calls


def test_original_message_once_per_turn_and_no_replay_after_unknown_send(tmp_path, monkeypatch):
    with fixture(tmp_path) as (state, _, create):
        pilot = create()
        calls = intercept(monkeypatch, pilot, lambda body: ANSWER)
        for i, text in enumerate([ASK, "工作汇总 123abc456def 第2页", DRAFT], 20):
            pilot.ingest(update(i, message=i, text=text))
            pilot.ingest(update(i, message=i, text=text))
            settle(pilot)
            assert len(calls) == i - 19 and calls[-1][0]["text"] == text and calls[-1][1] >= 100
            assert len(state["deliveries"]) == i - 19
            delivery = state["deliveries"][-1]
            assert delivery["text"] == ANSWER["text"] and delivery["reply_parameters"]["message_id"] == i
            assert "parse_mode" not in delivery and "reply_markup" not in delivery
            assert state["timeline"]["test-endpoint-501", i, "assistant"] == ANSWER["text"]
            assert pilot.trace(501, i)["lifecycle_state"] == "confirmed"
        assert not state["admissions"]
        state["lost_delivery"] = True
        pilot.ingest(update(23, message=23, text=ASK))
        settle(pilot)
        assert pilot.trace(501, 23)["delivery_state"] == "delivery_unknown"
        assert ("test-endpoint-501", 23, "assistant") not in state["timeline"]
        pilot.db.close()
        reopened = create()
        reopened.ingest(update(23, message=23, text=ASK))
        settle(reopened)
        assert len(calls) == len(state["deliveries"]) == 4


def test_daily_command_requires_original_private_identity_and_public_reply(tmp_path, monkeypatch):
    with fixture(tmp_path) as (state, _, create):
        pilot = create()
        calls = intercept(monkeypatch, pilot, lambda body: {**ANSWER, "text": "/flow/input/synthetic"})
        for extra in ({"forward_origin": {}}, {"from": {"id": 502, "is_bot": False}},
                      {"chat": {"type": "group", "id": 501}}, {"reply_to_message": {}}):
            pilot.ingest(update(30, message=30, text=ASK, **extra))
        assert not calls
        pilot.ingest(update(31, message=31, text=ASK))
        settle(pilot)
        assert len(calls) == 1 and "无法核实" in state["deliveries"][-1]["text"]
        pilot.ingest(update(32, message=32, text=DRAFT))
        state["verified"].clear()
        settle(pilot)
        assert pilot.trace(501, 32)["terminal_state"] == "binding_changed"
        assert len(state["deliveries"]) == 1


def task_card(task, ident):
    return {"schemaVersion": "agentbridge.interaction.v1", "interactionId": ident,
            "taskId": task, "type": "business_input", "state": "pending",
            "title": "工作日志", "expiresAt": "2100-01-01T00:00:00Z",
            "presentation": {"owner": "agentbridge", "url": "https://cards.example.test/flow/input/synthetic/present/test1",
                             "individualized": True, "presentationId": "test1",
                             "modelMustNotCollectValues": True}}


def test_only_explicit_selection_can_present_card_and_cannot_replay_unknown(tmp_path, monkeypatch):
    with fixture(tmp_path) as (state, _, create):
        task, ident = str(uuid4()), str(uuid4())
        pilot = create()
        card = {"state": "waiting_user", "taskId": task, "interaction": task_card(task, ident),
                "nativeCardSource": {"type": "business_input", "taskId": task, "interactionId": ident,
                                     "sourceRef": str(uuid4()), "runId": None}}
        calls = intercept(monkeypatch, pilot, lambda body: card)
        pilot.ingest(update(40, message=40, text=DRAFT))
        settle(pilot)
        assert "reply_markup" not in state["deliveries"][-1]
        state["lost_delivery"] = True
        pilot.ingest(update(41, message=41, text=PREPARE))
        settle(pilot)
        assert "reply_markup" in state["deliveries"][-1]
        assert state["deliveries"][-1]["text"] == "请核对工作日志填写卡，尚未提交。"
        assert pilot.trace(501, 41)["delivery_state"] == "delivery_unknown"
        state["lost_delivery"] = False
        pilot.ingest(update(42, message=42, text=PREPARE))
        settle(pilot)
        assert len(calls) == 3 and sum("reply_markup" in d for d in state["deliveries"]) == 1
        assert not state["admissions"]


@pytest.mark.parametrize("kind", ["nanobot", "pi"])
def test_host_binds_daily_result_and_preview_to_authenticated_endpoint(kind, tmp_path, monkeypatch):
    meta = {"io.agentbridge/host-context": {"agentHost": kind, "hostInstanceId": "tested"}}
    record = dict(user_subject="alpha", endpoint_key="telegram:8001:501", endpoint_id=str(uuid4()),
                  session_key="session", credential_ref="credential")
    request = dict(hostType=kind, instance="tested", endpointKey=record["endpoint_key"], subject="alpha",
                   conversation="session", endpoint=record["endpoint_id"], userDir=str(tmp_path))
    db = sqlite3.connect(":memory:")
    db.row_factory = sqlite3.Row
    runs = SimpleNamespace(db=db, lookup=lambda *args, **kw: None)
    host = SimpleNamespace(runs=runs, coordinator=True, instance="tested",
                           worker_payload=lambda *args: request, card_origins=("https://cards.example.test",))
    task, ident = str(uuid4()), str(uuid4())
    waiting = {"status": "waiting", "state": "waiting", "taskId": task, "interactionId": ident,
               "endpointId": record["endpoint_id"], "lookupOnly": False}
    snapshot = {"task": {"taskId": task, "userSubject": "alpha", "agentHost": kind, "status": "waiting_user",
                         "originEndpointId": record["endpoint_id"], "activeConversationRef": "session",
                         "currentInteractionId": ident}, "interaction": task_card(task, ident),
                "endpoint": {"endpointId": record["endpoint_id"]}}
    snapshot["interaction"]["presentation"]["endpointId"] = record["endpoint_id"]
    calls = []

    async def call_tool(name, args, **options):
        calls.append((name, args))
        if name == "agentbridge_host_daily_work":
            assert args["agent_host"] == kind and args["endpoint_key"] == record["endpoint_key"]
            assert options["read_timeout_seconds"].total_seconds() >= 90
            result = ANSWER if args["daily_work_request"] == ASK else waiting
        else:
            assert name == "agentbridge_host_task_snapshot"
            result = snapshot
        return SimpleNamespace(isError=False, structuredContent=result)

    @asynccontextmanager
    async def session(*args, **kw):
        yield SimpleNamespace(call_tool=call_tool), meta, "L3"

    monkeypatch.setattr(telegram_tasks, "open_host_session", session)
    monkeypatch.setattr(telegram_tasks, "verify_telegram_binding", AsyncMock(return_value=True))
    monkeypatch.setattr(telegram_reception, "validate", AsyncMock(return_value=None))
    monkeypatch.setattr(telegram_timeline, "_central_publish", AsyncMock(return_value={"recorded": True}))
    from nanobot_agentbridge import session_pool
    monkeypatch.setattr(session_pool, "open_host_session", session)
    from nanobot_agentbridge import telegram_identity
    monkeypatch.setattr(telegram_identity, "verify_telegram_binding", AsyncMock(return_value=True))

    def send(message, text):
        body = {"operation": "daily_work", "messageId": message, "text": text}
        return asyncio.run(telegram_tasks.navigate(host, record, body))

    assert send(20, ASK) == ANSWER
    body = {"role": "assistant", "messageId": 20, "text": ANSWER["text"], "projectionMode": "daily_work_v1",
            "deliveredMessageIds": [701]}
    assert asyncio.run(telegram_timeline.publish_timeline(host, record, body)) == {"recorded": True}
    for delta in ({"text": "forged"}, {"messageId": 21}, {"runId": "fake"}, {"role": "user"},
                  {"deliveredMessageIds": []}):
        with pytest.raises(web.HTTPForbidden):
            asyncio.run(telegram_timeline.publish_timeline(host, record, {**body, **delta}))
    with pytest.raises(web.HTTPForbidden):
        send(20, PREPARE)
    with pytest.raises(web.HTTPForbidden):
        send(20, ASK)
    assert send(21, DRAFT) == {"state": "unavailable"}
    assert len(calls) == 2
    result = send(22, PREPARE)
    assert result["state"] == "waiting_user" and result["nativeCardSource"]["taskId"] == task
    assert calls[-1][0] == "agentbridge_host_task_snapshot"
    with pytest.raises(web.HTTPForbidden):
        send(22, PREPARE)
    snapshot["interaction"]["presentation"]["endpointId"] = "different"
    assert send(25, PREPARE) == {"state": "unavailable"}
    snapshot["interaction"]["presentation"]["endpointId"] = record["endpoint_id"]
    snapshot["interaction"]["interactionId"] = "different"
    assert send(23, PREPARE) == {"state": "unavailable"}
    with pytest.raises(web.HTTPBadRequest):
        send(24, "今天工作汇总并提交")
    db.close()


def test_pi_daily_dispatch_validates_original_message_without_recursive_lease(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / "integrations/pi-agentbridge"))
    from pi_agentbridge.channel_delivery import dispatch
    from starlette.exceptions import HTTPException

    pairing = "a" * 64
    token = tmp_path / "fixture"
    token.write_text(uuid4().hex)
    token.chmod(0o600)
    record = dict(user_subject="alpha", endpoint_key="telegram:8001:501", endpoint_id=str(uuid4()),
                  session_key="session", credential_ref="tg-" + pairing,
                  workspaceEndpointId=str(uuid4()), workspaceEndpointKey="workspace:tested:alpha", tokenFile=str(token))
    request = dict(instance="tested", endpointKey=record["endpoint_key"], subject="alpha",
                   conversation="session", endpoint=record["endpoint_id"], userDir=str(tmp_path))
    meta = {"io.agentbridge/host-context": {"agentHost": "pi", "hostInstanceId": "tested"}}
    locks, queries = {}, []

    async def call_tool(name, args, **options):
        if name == "agentbridge_host_identity_profile":
            result = {"identity": {"userSubject": "alpha"}, "host": {"hostInstanceId": "tested"},
                      "telegramIdentityVerified": True}
        elif name == "agentbridge_host_telegram_endpoint":
            result = {"endpointId": record["endpoint_id"], "endpointKey": record["endpoint_key"],
                      "conversationRef": "session", "pairingRef": pairing, "generationScoped": True, "receptionFloor": 1}
        elif name == "agentbridge_host_telegram_media_source":
            result = {"recorded": True, "pairingRef": pairing, "sourceEndpointId": record["endpoint_id"],
                      "receivedAt": args["received_at"]}
        else:
            assert name == "agentbridge_host_daily_work" and args["agent_host"] == "pi"
            queries.append(args["daily_work_request"])
            result = ANSWER
        return SimpleNamespace(isError=False, structuredContent=result)

    @asynccontextmanager
    async def borrow(binding, *, lane):
        assert binding is record
        lock = locks.setdefault(lane, asyncio.Lock())
        # Fail immediately on self-deadlock instead of waiting for the channel timeout.
        assert not lock.locked(), f"recursive Pi session lease: {lane}"
        async with lock:
            yield SimpleNamespace(session=SimpleNamespace(call_tool=call_tool), meta=meta, level="L3")

    db = sqlite3.connect(":memory:")
    host = SimpleNamespace(instance="tested", coordinator=True, commands=None, cards=SimpleNamespace(origins=[]),
                           ledger=SimpleNamespace(db=db, lookup=lambda *_: None), worker_payload=lambda *_: request,
                           control_sessions=SimpleNamespace(borrow=borrow))

    async def exercise():
        for message, text in enumerate((ASK, DRAFT), 20):
            body = {"operation": "daily_work", "messageId": message, "text": text}
            with pytest.raises(HTTPException) as error:
                await dispatch(host, record, "telegram-task", body)
            assert error.value.status_code == 403
            source = {"messageId": message, "receivedAt": "2025-01-01T12:00:00+00:00"}
            assert (await dispatch(host, record, "telegram-received-source", source))["accepted"]
            assert await dispatch(host, record, "telegram-task", body) == ANSWER
        assert queries == [ASK, DRAFT]

    try:
        asyncio.run(exercise())
    finally:
        db.close()
