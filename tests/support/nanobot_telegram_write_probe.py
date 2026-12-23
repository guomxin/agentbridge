"""Simulated private sender, actual host gateway + SDK/MCP + original Workspace approval."""

import argparse
from pathlib import Path
from datetime import datetime, timezone
import time
import json
import sqlite3
import sys

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
from tests.support.business_draft_acceptance import OWNER
from tests.support.nanobot_controlled_write_probe import ORIGIN, run
from tests.test_action_matrix_acceptance import decide, effects


def exercise(*, fixture, binding, instance, gateway, model, capability="oa.leave.prepare"):
    parsed = gateway._request("telegram-route", {"botId": "8001", "senderId": "501"})
    tg = parsed["binding"]
    assert (
        tg
        and tg["user_subject"] == OWNER
        and tg["endpoint_id"] != binding["endpoint_id"]
    )
    other = gateway._request("telegram-route", {"botId": "8001", "senderId": "777"})
    assert not other["binding"]
    message_id = 37
    received = gateway._request("telegram-received-source", {"binding": tg, "messageId": message_id,
        "receivedAt": datetime.fromtimestamp(int(time.time()), timezone.utc).isoformat()})
    assert received["accepted"] is True
    req = {"idempotency_key": f"tg:8001:501:{message_id}"}
    request = "请帮我保存请假草稿，使用我的工作台核验。" if capability == "oa.leave.prepare" else "请汇总我的已办和已发，形成工作日志并请我核验。"
    decided = False
    for event in gateway.send_dispatch(req, tg, request, [], None):
        assert ORIGIN not in json.dumps(event)
        if event["type"] == "accepted":
            run_id = event["runId"]
        if (
            event.get("kind") != "private_interaction"
            or event.get("status") != "waiting_private"
            or decided
        ):
            continue
        decided = True
        tg_card = gateway.private_card(req, tg, run_id)
        assert (
            tg_card["available"]
            and tg_card["url"].startswith(ORIGIN + "/")
            and (tg_card.get("interaction") or {}).get("type") == "business_input"
        )
        with sqlite3.connect(fixture.service.db_path) as db:
            id_, resource = db.execute(
                "SELECT interaction_id,resource_id FROM interactions WHERE user_subject=? AND interaction_type='business_input' ORDER BY rowid DESC LIMIT 1",
                (OWNER,),
            ).fetchone()
        view = fixture.service.present_interaction(
            user_subject=OWNER,
            agent_host="nanobot",
            endpoint_key=binding["endpoint_key"],
            interaction_id=id_,
        )
        task = view["interaction"]["taskId"]
        assert (
            view["endpoint"]["endpointId"] == binding["endpoint_id"]
            and task
            and effects(fixture) == 0
        )
        entry = fixture.service.tasks.get_task(task, user_subject=OWNER)
        assert entry["origin_endpoint_id"] == tg["endpoint_id"]
        assert decide(fixture, {"input_id": resource, "capability": capability})
    assert model.results and "已核验" in model.results[-1] and effects(fixture) == 1
    return {
        "telegram_input": "synthetic private sender",
        "workspace_approved": True,
        "original_telegram_endpoint": True,
        "telegram_private_card_available": True,
        "link_in_telegram_messages": False,
        "central_verified": True,
        "effects": 1,
        "real_bot": False,
        "real_business": False,
    }


def unified(*, fixture, binding, instance, gateway, model):
    """Use the real shared-turn path. Only the downstream and private sender are synthetic."""
    from hashlib import sha256
    from uuid import uuid4

    from agentbridge.core import conversations, conversation_execution, telegram_notification_delivery as delivery
    from agentbridge.core.business_drafts import BusinessDraftService

    service = fixture.service
    fixture.oa.data["affairs"].clear()
    fixture.oa.add_affair("nanobot-private-leave", profile="leave")
    tg = gateway._request("telegram-route", {"botId": "8001", "senderId": "501"})["binding"]
    assert tg and tg["user_subject"] == OWNER and tg["endpoint_id"] != binding["endpoint_id"]
    assert not gateway._request("telegram-route", {"botId": "8001", "senderId": "777"})["binding"]

    def receive(number, intent):
        source = dict(binding=tg, messageId=number, conversation=intent,
                      receivedAt=datetime.fromtimestamp(int(time.time()), timezone.utc).isoformat())
        result = gateway._request("telegram-received-source", source)
        assert result["accepted"] is True
        return result["conversation"]

    # Authenticate the actual deployed adapter before the account grants this
    # pairing access to future conversations. Do not synthesize a membership.
    assert receive(36, dict(kind="command", command="/threads"))["mode"] == "stop"
    login = service.workspace.create_session(fixture.account["account_id"])
    account = dict(fixture.account, session_id=login["session_id"])
    page = uuid4().hex

    def web(action, **params):
        body = dict(webPage=page, action=action, **params)
        return conversations.workspace(service.workspace, account, body, service=service)

    status = web("page", headProtocol=1)
    members = [binding["endpoint_id"], tg["endpoint_id"]]
    assert status["access"] == "empty" and {e["id"] for e in status["endpoints"]} == set(members)
    assert web("template", desktop=1, endpointIds=members, mode="off")["saved"]
    with service.tasks._connect() as db:
        token = conversations.endpoints(db, OWNER)[tg["endpoint_id"]]["credential"]
    consumer = (service, OWNER, "nanobot", instance, tg["endpoint_key"], token)
    delivery.activate(*consumer)

    def send(number, question):
        intent = dict(kind="text", inputHash=sha256(question.encode()).hexdigest())
        assert receive(number, intent)["mode"] == "shared"
        req = {"idempotency_key": f"tg:8001:501:{number}", "requireShared": True}
        events = list(gateway.send_dispatch(req, tg, question, [], None))
        public = json.dumps(events)
        assert ORIGIN not in public and "/flow/" not in public
        assert events[0]["type"] == "accepted" and events[-1]["state"] == "final"
        answer = events[-1]["text"].strip()
        proof = dict(runId=events[0]["runId"], answerHash=sha256(answer.encode()).hexdigest())
        for data in (dict(kind="deliver", **proof), dict(kind="present", messageIds=[number + 1], complete=True, **proof)):
            result = gateway._request("telegram-received-source", dict(binding=tg, messageId=number, conversation=data))
            assert result["allowed"] is True
        return answer

    send(37, "查询我的 OA 待办")
    listed = web("read")
    assert len(listed["messages"][-1]["oaRows"]["rows"]) == 1
    assert all(e["activeId"] == listed["activeId"] for e in listed["endpoints"])
    # Telegram timestamps are integral seconds. Make the first display
    # unambiguously earlier than the follow-up without forging its timestamp.
    time.sleep(1.01)
    send(39, "办理第 1 项待办")
    view = web("read")
    assert view["activeId"] == listed["activeId"] and view["revision"] == listed["revision"]
    task = view["messages"][-1]["task"]
    assert task["card"]["action"] == "open" and effects(fixture) == 0
    tid = task["taskId"]
    entry = service.tasks.get_task(tid, user_subject=OWNER)
    assert entry["origin_endpoint_id"] == tg["endpoint_id"]

    # The trusted interaction travels separately, never in a chat event.
    (item,) = delivery.claim(*consumer, 10, 30)
    assert item["notificationKind"] == "trusted_interaction" and item["sourceTaskId"] == tid
    assert "url" not in str(item)
    fields = dict(subject=OWNER, host="nanobot", instance=instance, endpoint_key=tg["endpoint_key"], token_id=token,
                  pairing_ref=item["pairingRef"], delivery_id=item["deliveryId"], attempt_count=item["attemptCount"])
    private = delivery.handle(service, **fields, action="issue")["interaction"]
    assert private["type"] == "business_input" and private["presentation"]["url"].startswith(ORIGIN + "/")
    assert private["presentation"]["endpointId"] == tg["endpoint_id"]
    assert delivery.handle(service, **fields, action="begin")["allowed"]
    assert not delivery.handle(service, **fields, action="begin")["allowed"]
    with service.tasks._connect() as db:
        iid, source = db.execute("""SELECT interaction_id, resource_id FROM interactions
            WHERE user_subject=? AND interaction_type='business_input' AND interaction_id=?""",
            (OWNER, entry["current_interaction_id"])).fetchone()
    workspace = service.present_interaction(user_subject=OWNER, agent_host="nanobot",
        endpoint_key=binding["endpoint_key"], interaction_id=iid, continuous_flow=True)
    assert workspace["endpoint"]["endpointId"] == binding["endpoint_id"]
    assert workspace["interaction"]["taskId"] == tid and private["interactionId"] == iid
    pid = workspace["interaction"]["presentation"]["presentationId"]
    assert pid != private["presentation"]["presentationId"]
    drafts = BusinessDraftService(service)
    csrf = drafts.open(source, presentation_id=pid)["csrfToken"]
    form = dict(source_submission_id=source, presentation_id=pid, csrf_token=csrf, csrf_cookie=csrf)
    saved = drafts.save(**form, expected_revision=1, values={"opinion": "同意"})
    checked = drafts.preview(**form, expected_revision=saved["revision"])
    assert effects(fixture) == 0
    decision = dict(**form, expected_revision=checked["revision"], preview_id=checked["preview"]["previewId"],
                    request_key="nanobot-workspace-decision")
    receipt = drafts.approve(**decision)["receipt"]
    assert drafts.approve(**decision)["receipt"] == receipt
    conversation_execution.cycle(service)
    conversation_execution.cycle(service)
    auth = service.write_authorizations.get(receipt["authorizationId"])
    op = service.operations.get(auth["commit_operation_id"])
    assert op["status"] == "succeeded" and op["result"]["verification"]["confirmed"]
    assert effects(fixture) == 1 and not model.results and not model.failures
    return dict(telegram_input="synthetic private sender", workspace_approved=True, original_telegram_endpoint=True,
                telegram_private_card_available=True, link_in_telegram_messages=False, unified_intake=True,
                central_verified=True, effects=1, real_bot=False, real_business=False)


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    p.add_argument("--nanobot-python", type=Path, required=True)
    print(
        json.dumps(
            run(p.parse_args().nanobot_python, False, browser=True, exercise=unified)
        )
    )
