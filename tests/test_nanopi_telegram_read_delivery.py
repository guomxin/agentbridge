"""A delivered direct answer can replace only its own successful read status."""
import asyncio
import hashlib
import json
import sqlite3
from types import SimpleNamespace
from uuid import uuid4

import pytest

from agentbridge.core.workspace_sync_diagnostics import message_latency
from agentbridge.workspace.nanobot_gateway import NanoBotGatewayClient
from tests.support.channel_idle import close
from tests.support.nanobot_telegram_setup import INSTANCE
from tests.test_nanobot_telegram_pairing import pair_fixture  # noqa: F401
from tests.test_nanobot_workspace_chat_mirror import mirror  # noqa: F401
from tests.test_pi_telegram_result_cards import Bot, Gateway, TelegramPilot
from tests.test_workspace_query_projection import register
from nanobot_agentbridge import telegram_pending_read as pending
from nanobot_agentbridge.task_context import TaskContext
from nanobot_agentbridge.telegram_timeline import _central_publish


def original_endpoint(mirror, pair_fixture):
    service, links, _, subject, *_ = mirror
    token = pair_fixture[0].tokens["a"]
    register(service, subject, "nanobot", INSTANCE, token)
    endpoint = links.ensure_endpoint(subject, token, INSTANCE, "8001", "501")
    return service, subject, token, endpoint


def test_inherited_pairing_observes_only_frozen_inbound_ids(mirror, pair_fixture):
    service, subject, token, endpoint = original_endpoint(mirror, pair_fixture)
    record = {"endpoint_key": endpoint["endpointKey"], "endpoint_id": endpoint["endpointId"],
              "session_key": endpoint["conversationRef"]}
    calls = []

    async def send(name, args, meta):
        assert name == "agentbridge_host_timeline_append"
        calls.append(args)
        try:
            reply = service.append_host_timeline_message(**args, user_subject=subject, token_id=token,
                                                         host_instance_id=INSTANCE)
        except ValueError:
            return SimpleNamespace(isError=True, structuredContent={})
        return SimpleNamespace(isError=False, structuredContent=reply)

    def append(number, role):
        body = {"messageId": number, "role": role, "text": "合成测试",
                "projectionMode": "telegram_received_v2" if role == "user" else "host_result_v2"}
        assert asyncio.run(_central_publish(SimpleNamespace(call_tool=send), {}, INSTANCE, record,
                                           body, "nanobot")) == {"recorded": True}
        assert calls[-1]["source_message_id"] == number and "received_at" not in calls[-1]

    def samples():
        with service.tasks._connect() as db:
            row, = [r for r in message_latency(db)["rows"] if r["host"] == "nanobot" and r["entry"] == "telegram"]
        return row["sample_count"], row["unmeasured_count"]

    append(8, "user")
    append(9, "user")
    append(10, "assistant")
    assert samples() == (0, 2)
    append(8, "assistant")
    assert samples() == (1, 1)
    # A modified scope can resemble an existing question while contradicting
    # its frozen message key. Such entries must never be matched by time.
    with service.tasks._connect() as db:
        db.execute("""UPDATE telegram_history_receipts SET scope_json=json_set(scope_json,'$[9]',9)
            WHERE role='assistant' AND json_extract(scope_json,'$[9]')=8""")
    assert samples() == (0, 2)
    with service.tasks._connect() as db:
        db.execute("""UPDATE telegram_history_receipts SET scope_json=json_set(scope_json,'$[9]',8)
            WHERE role='assistant' AND json_extract(scope_json,'$[9]')=9""")
        db.execute("UPDATE telegram_history_receipts SET authority=? WHERE role='assistant'", ("a"*64,))
    assert samples() == (0, 2)
    # An old receipt cannot be upgraded by a retried admission or measured by proximity.
    with service.tasks._connect() as db:
        db.execute("UPDATE telegram_history_receipts SET scope_json=json_set(scope_json,'$[9]',NULL) WHERE role='user'")
    body = {"messageId": 9, "role": "user", "text": "合成测试", "projectionMode": "telegram_received_v2"}
    assert asyncio.run(_central_publish(SimpleNamespace(call_tool=send), {}, INSTANCE, record, body, "nanobot"))["recorded"]
    assert calls[-1]["projection_receipt_only"] and "source_message_id" not in calls[-1]
    with service.tasks._connect() as db:
        assert db.execute("SELECT count(*) FROM telegram_history_receipts").fetchone()[0] == 4
        assert all(json.loads(r[0])[9] is None for r in db.execute(
            "SELECT scope_json FROM telegram_history_receipts WHERE role='user'"))
    assert samples() == (0, 2)


@pytest.mark.parametrize("size", [0, 2])
def test_direct_read_matches_real_central_task_event_and_answer(mirror, pair_fixture, tmp_path, size):
    service, subject, _, endpoint = original_endpoint(mirror, pair_fixture)
    request = {"endpointKey": endpoint["endpointKey"], "endpoint": endpoint["endpointId"],
               "runId": uuid4().hex, "subject": subject, "userDir": str(tmp_path)}
    task, _ = service.tasks.ensure_task(user_subject=subject, agent_host="nanobot", host_task_key=request["runId"],
        origin_endpoint_id=request["endpoint"], active_conversation_ref=endpoint["conversationRef"], title="合成查询")
    ctx = TaskContext(None, request, {})
    ctx.meta = {"io.agentbridge/task": {"taskId": task["task_id"]}}
    with sqlite3.connect(ctx.db) as db:
        db.execute("INSERT INTO tasks VALUES(?,?,?,1)", (request["runId"], request["endpoint"], task["task_id"]))
    service.adapter.invoke_capability = lambda *_: {
        "collection": "pending", "count": size, "matched_count": size,
        "coverage": {"status": "complete", "hasMore": False, "matchedCount": size},
        "items": [{"affair_id": str(i)} for i in range(size)]}
    result = service.invoke(user_subject=subject, capability_name="oa.workflow.pending.list", arguments={},
                            task_id=task["task_id"], idempotency_key=uuid4().hex)
    assert result["status"] == "succeeded", result.get("error")
    assert result.get("taskObservation", {}).get("taskStatus") == "succeeded", list(result)

    async def read():
        ctx.observe_read("oa_workflow_pending_list", SimpleNamespace(structuredContent=result, isError=False, meta=None))

    args = (tmp_path, request["runId"], request["endpoint"])
    asyncio.run(read())
    model = pending.lookup_answer(*args, "合成模型答复")
    if size:
        assert model["pendingRead"]["requiresCard"] is True
    else:
        assert not model
    answer = asyncio.run(ctx.direct_pending_query("查询我的 OA 待办", read))
    proof = pending.lookup_answer(*args, answer)["pendingRead"]
    assert proof["requiresCard"] is False
    assert not pending.lookup_answer(*args, "不同答复")
    assert not pending.lookup_answer(*args[:2], "other", answer)
    claim = service.claim_host_notifications(user_subject=subject, agent_host="nanobot",
        endpoint_key=request["endpointKey"], host_instance_id=INSTANCE)
    terminal, = [n for n in claim["notifications"] if n["event"]["eventType"] == "task.operation.succeeded"]
    assert pending.terminal_operation(terminal["task"], terminal["event"]) == result["operationId"] == proof["operationId"]
    for changes in ({"currentInteractionId": "card"}, {"summary": {"planRepair": {}}},
                    {"status": "outcome_unknown"}, {"currentOperationId": "other"}):
        assert not pending.terminal_operation({**terminal["task"], **changes}, terminal["event"])
    for changes in ({"capability": "oa.leave.approve"}, {"status": "unknown"}, {"errorCode": "unknown"},
                    {"risk": "high"}, {"operationId": "other"}, {"capabilityEffect": "controlled_write"}):
        event = terminal["event"]
        assert not pending.terminal_operation(terminal["task"], {**event, "payload": {**event["payload"], **changes}})
    for changes in ({"warnings": ["warning"]}, {"error": {"code": "unknown"}}, {"taskObservation": {}},
                    {"result": {**result["result"], "total": size+1}},
                    {"result": {**result["result"], "count": -1}},
                    {"result": {**result["result"], "coverage": {"status": "partial"}}}):
        assert not pending.confirmed_operation({**result, **changes}, task["task_id"], subject)


@pytest.mark.parametrize("host", ["nanobot", "pi"])
@pytest.mark.parametrize("case", ["early", "late", "unknown_delivery", "other_task", "wrong_proof", "write",
                                  "failed", "card", "card_unknown", "card_unavailable", "card_other_task"])
def test_terminal_requires_original_confirmed_direct_reply(tmp_path, host, case):
    gateway, bot = Gateway(), Bot()
    gateway.host_type = host
    binding = {"user_subject": "first", "endpoint_id": "first", "session_key": "session",
               "endpoint_key": "telegram:8801:501", "credential_ref": "synthetic"}
    answer = "本次查到 2 项 OA 待办。"
    card = case.startswith("card")
    if card:
        answer = "合成助手答复"
    task = "other-source" if case == "card_other_task" else "original-task"
    proof = {"taskId": task, "operationId": "read", "digest": hashlib.sha256(answer.encode()).hexdigest(),
             "requiresCard": card}
    if case == "wrong_proof":
        proof["digest"] = "different"
    client = object.__new__(NanoBotGatewayClient)
    client._request = lambda *_: {"runId": "original-run", "state": "completed", "answer": answer,
                                  "hasResultView": card, "pendingRead": proof}
    gateway.dispatch_evidence = client.dispatch_evidence
    pilot = TelegramPilot(tmp_path / "channel.db", api=bot, bot_id=8801, instance="office",
                          gateway=gateway, bindings=lambda: {"501": binding},
                          sender_subject=lambda _: "first", allow_pairing=True)
    try:
        pilot.timeline.advance = lambda: None
        if case == "card_unavailable":
            gateway.permitted = False
        if case == "card_unknown":
            original = bot.call

            def missing_receipt(method, **kwargs):
                reply = original(method, **kwargs)
                return {} if kwargs.get("reply_markup") else reply

            bot.call = missing_receipt
        receipts = []
        pilot.terminal._ack_receipt = lambda *args: receipts.append(args[-1])
        _, digest = pilot._binding(501)
        with pilot.db:
            pilot.db.execute("INSERT INTO messages VALUES(8801,501,33,'first',?,'working','original-run',NULL)", (digest,))
            pilot.direct_replies.admit(501, 33, digest)
        event = {"runId": "original-run", "deliveryId": "notice", "attempt": 1,
                 "status": "failed" if case == "failed" else "succeeded",
                 "taskId": "other" if case == "other_task" else task}
        if case != "write":
            event["pendingReadOperation"] = "read"

        def notify():
            pilot.terminal._consume(501, binding, digest, {"deliveries": [event]})

        if case == "early" or card:
            notify()
            assert not receipts
        pilot.reconcile()
        if card:
            assert not receipts
            pilot.result_cards.pending[-1].result(timeout=3)
            pilot.reconcile()
            assert bot.cards == int(case != "card_unavailable")
        if case == "unknown_delivery":
            pilot._state(501, 33, "delivery_unknown")
        if case != "early" and not card:
            notify()
        assert receipts == [True]
        assert bot.replies == (1 if case in ("early", "late", "card") else 2)
        notify()
        assert receipts == [True, True]
        assert bot.replies == (1 if case in ("early", "late", "card") else 2)
    finally:
        close(pilot)
