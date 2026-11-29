"""Regression tests for Codex's 2026-11-29 sync hardening review findings."""
from __future__ import annotations

import asyncio
from datetime import timedelta
import json
import sys
from unittest.mock import patch
from uuid import uuid4

import pytest

from agentbridge.adapters.yuque_content import redact_sensitive_text
from agentbridge.core import actionable_results as actions
from agentbridge.core import quick_queries
from agentbridge.core import workspace_query_delivery as query_delivery
from agentbridge.core import workspace_text_delivery as text_delivery
from agentbridge.core.chat_mirror import PUBLIC_TEXT_MAX_CHARACTERS, public_mirror_text
from agentbridge.core.telegram_result_views import ResultViewService
from agentbridge.core.workspace_sync_diagnostics import snapshot as sync_snapshot
from tests.support.latency_acceptance import OWNER
from tests.test_sync_batch3_regressions import INSTANCE, migration_setup, mirror, pair_fixture  # noqa: F401
from tests.test_workspace_query_projection import openclaw  # noqa: F401
from tests.test_workspace_text_delivery import admit, control, text_claim


def test_central_public_mirror_and_redaction_block_chinese_prefixed_strong_credentials():
    for public in ("我的账号：状态正常", "第二账号：正常", "abuser: nope"):
        assert public_mirror_text(public, maximum=PUBLIC_TEXT_MAX_CHARACTERS) == public
        redacted, cats = redact_sensitive_text(public)
        assert redacted == public and cats == []

    for secret, raw_value in (
        ("账号：secret123", "secret123"),
        ("用户名：alice01", "alice01"),
        ("我的密码：s3cr3t123", "s3cr3t123"),
        ("登录密码: abc12345", "abc12345"),
        ("用户密码=xyz999", "xyz999"),
        ("请记住密钥: sk-1234567890", "sk-1234567890"),
        ("管理员口令：654321", "654321"),
        ("测试账密：u/p", "u/p"),
        ("请使用token: tok-987654", "tok-987654"),
        ("我的password=pw-12345", "pw-12345"),
    ):
        assert public_mirror_text(secret, maximum=PUBLIC_TEXT_MAX_CHARACTERS) is None, secret
        redacted, cats = redact_sensitive_text(secret)
        assert raw_value not in redacted and cats, (secret, redacted, cats)


def test_nanobot_run_governed_forwards_pairing_ref_to_coordinator(tmp_path, monkeypatch):
    import importlib
    import types

    for mod_name in ("nanobot", "nanobot.agent", "nanobot.agent.tools", "nanobot.agent.tools.base"):
        if mod_name not in sys.modules:
            mod = types.ModuleType(mod_name)
            if mod_name.endswith(".base"):
                mod.Tool = type("Tool", (), {})
            monkeypatch.setitem(sys.modules, mod_name, mod)
    mod = importlib.import_module("nanobot_agentbridge.coordinated_tools")
    run_governed = mod.run_governed

    captured = tmp_path / "captured.json"
    launcher = tmp_path / "fake-coordinator"
    launcher.write_text(
        f"#!{sys.executable}\n"
        "import json, pathlib, sys\n"
        f"pathlib.Path({str(captured)!r}).write_text(sys.stdin.read())\n"
        'print(json.dumps({"outcome": "verified"}))\n',
        encoding="utf-8",
    )
    launcher.chmod(0o700)

    class FakeContext:
        delegated = False

        async def get(self):
            return {"io.agentbridge/task": {"taskId": "task-1", "coordinatorLeaseVersion": "1"}}

    pairing = "a" * 64
    base_request = {
        "runId": "run-1",
        "subject": "user-1",
        "endpoint": "ep-tg",
        "endpointKey": "telegram:8001:501",
        "conversation": "conv-tg",
        "instance": "nanobot-office",
        "mcpUrl": "http://127.0.0.1:8781/mcp",
        "caFile": None,
        "tokenFile": str(tmp_path / "token"),
        "userDir": str(tmp_path),
        "trustedCardOrigins": ["https://fixture.invalid"],
        "workspaceEndpointId": "ep-web",
        "workspaceEndpointKey": "web-key",
        "pairingRef": pairing,
        "coordinatorProgram": str(launcher),
    }

    for plan in (False, True):
        ctx = FakeContext()
        reply = asyncio.run(run_governed(base_request, ctx, "oa_leave_prepare", {"days": 1}, None, plan=plan))
        assert "核验" in reply
        sent = json.loads(captured.read_text(encoding="utf-8"))
        assert sent["pairingRef"] == pairing
        assert sent["workspaceEndpointId"] == "ep-web"
        assert (sent.get("mode") == "durable_plan") is plan

    workspace_request = {k: v for k, v in base_request.items() if k != "pairingRef"}
    asyncio.run(run_governed(workspace_request, FakeContext(), "oa_leave_prepare", {"days": 1}, None))
    sent = json.loads(captured.read_text(encoding="utf-8"))
    assert "pairingRef" not in sent


def _complete_oa_task(service, owner, endpoint, *, task_id=None, command_key=None, items=None):
    if task_id is None:
        task, _ = service.tasks.ensure_task(
            user_subject=owner,
            agent_host=endpoint["agent_host"],
            host_task_key="tg-read-" + uuid4().hex,
            origin_endpoint_id=endpoint["endpoint_id"],
            active_conversation_ref=endpoint["conversation_ref"],
            title="OA 待办查询",
        )
        task_id = task["task_id"]
    payload_items = items if items is not None else [
        {
            "affair_id": "aff-1",
            "title": "请假审批测试",
            "workflow_type": "leave",
            "can_process": True,
            "node_name": "部门审批",
            "sender": "张三",
        }
    ]
    op, _ = service.operations.create(
        user_subject=owner,
        capability_name="oa.workflow.pending.list",
        capability_version="1",
        input_summary={},
    )
    done = service.operations.mark_succeeded(
        op["operation_id"],
        {
            "items": payload_items,
            "coverage": {"status": "complete", "hasMore": False},
            "total": len(payload_items),
            "count": len(payload_items),
            "returned": len(payload_items),
        },
    )
    service.tasks.link_operation(task_id=task_id, user_subject=owner, operation=done)
    if command_key is not None:
        with service.tasks._connect() as db:
            row = db.execute("SELECT summary_json FROM agent_tasks WHERE task_id=?", (task_id,)).fetchone()
            summary = json.loads(row[0] or "{}")
            summary.setdefault("command", {})["state"] = "succeeded"
            db.execute("UPDATE agent_tasks SET summary_json=?, status='succeeded' WHERE task_id=?",
                       (json.dumps(summary), task_id))
    else:
        service.tasks.complete_task(task_id=task_id, user_subject=owner, reason="done")
    return task_id, done


def test_result_view_refresh_and_remaining_renewal_work_under_migrated_nanobot_and_fail_after_repair(
    mirror, pair_fixture,
):
    service, links, accounts, owner, _, token = migration_setup(mirror, pair_fixture)
    args = (accounts[owner], INSTANCE, 8001)
    challenge = links.begin(*args, migrate=True)
    proof = links.present(owner, INSTANCE, 8001, 501, challenge["code"], token_id=token, protocol=2)
    assert proof
    links.confirm(*args, challenge["challenge_id"], proof)
    endpoint_info = links.ensure_endpoint(owner, token, INSTANCE, 8001, 501, protocol=2)
    endpoint = service.tasks.get_endpoint(endpoint_info["endpointId"], user_subject=owner)
    with service.tasks._connect() as db:
        # Ensure OA tasks created after migration are strictly after confirmed_at.
        db.execute("UPDATE workspace_telegram_pilot_links SET confirmed_at=confirmed_at-10 WHERE owner=?", (owner,))

    task_id, done1 = _complete_oa_task(service, owner, endpoint)
    views = ResultViewService(service)
    def make_group(tid, op_rec, key):
        return [{
            "operationId": op_rec["operation_id"],
            "sourceTaskId": tid,
            "expiresAt": (actions._date(op_rec["finished_at"]) + timedelta(seconds=actions.SOURCE_TTL_SECONDS)).isoformat(),
            "targets": [{"targetKey": key, "enabled": True, "preparation": {}}],
        }]
    fake_group = make_group(task_id, done1, "k1")

    with patch.object(views, "_groups", return_value=fake_group), \
         patch.object(actions, "_reviewed_current_skill", return_value=None):
        # 1. Host-facing issue still requires pairingProtocol=2 on independent-paired NanoBot.
        with pytest.raises(actions.ActionableResultError) as denied:
            views.issue(owner, task_id, endpoint["endpoint_id"],
                        {"endpointId": endpoint["endpoint_id"], "tokenId": token, "hostInstanceId": INSTANCE})
        assert denied.value.code == "ACTION_ENDPOINT_INVALID"

        # 2. First host-facing issue with protocol=2 succeeds and records pairingRef.
        first = views.issue(
            owner, task_id, endpoint["endpoint_id"],
            {"endpointId": endpoint["endpoint_id"], "tokenId": token,
             "hostInstanceId": INSTANCE, "pairingProtocol": 2},
        )
        token_str = first["resultView"]["presentation"]["url"].rsplit("/", 1)[1]

        # 3. Server-side refresh() succeeds without host pairingProtocol when pairing is unchanged.
        req_key = uuid4().hex
        queued = views.refresh(token_str, {"requestKey": req_key})
        assert "resultView" not in queued
        _, done2 = _complete_oa_task(service, owner, endpoint, task_id=queued["taskId"], command_key=queued["commandKey"])
        refreshed_group = make_group(queued["taskId"], done2, "k2")
        with patch.object(views, "_groups", return_value=refreshed_group):
            completed = views.refresh(token_str, {"requestKey": req_key})
        assert "resultView" in completed
        renewed_token = completed["resultView"]["presentation"]["url"].rsplit("/", 1)[1]

        # 4. Server-side remaining_query() renewal path also succeeds via renewed_from=context.
        rem_key = uuid4().hex
        rem_task_id, done3 = _complete_oa_task(service, owner, endpoint)
        rem_group = make_group(rem_task_id, done3, "k3")
        with patch.object(views, "_status", return_value={"state": "partially_succeeded"}), \
             patch("agentbridge.core.oa_batch_remaining.queue_endpoint_remaining_query",
                   return_value={"taskId": rem_task_id, "commandKey": rem_key}), \
             patch.object(views, "query_status", return_value={"state": "succeeded", "entryAvailable": True}), \
             patch.object(views, "_groups", return_value=rem_group):
            rem_res = views.remaining_query(
                renewed_token, {"taskId": task_id, "requestKey": rem_key, "expectedBatchVersion": 1},
            )
        assert "resultView" in rem_res

        # 5. Revoking & re-pairing changes pairing generation; renewing the old ticket must fail.
        links.revoke(accounts[owner], INSTANCE, 8001)
        re_challenge = links.begin(*args)
        re_proof = links.present(owner, INSTANCE, 8001, 501, re_challenge["code"], token_id=token, protocol=2)
        assert re_proof
        links.confirm(*args, re_challenge["challenge_id"], re_proof)
        with patch.object(views, "_groups", return_value=refreshed_group), \
             pytest.raises(actions.ActionableResultError) as after_repair:
            views.refresh(token_str, {"requestKey": req_key})
        assert after_repair.value.code == "ACTION_ENDPOINT_INVALID"


def test_query_delivery_records_card_reason_and_diagnostics_distinguish_fallback_failure(openclaw):
    fixture, token, endpoint = openclaw
    service = fixture.service

    # Delivery 1: complete items, but ResultViewService.issue fails with ACTION_PREPARATION_BUSY.
    q1 = quick_queries.queue_query(service, fixture.account, {"requestKey": "card-reason-busy"})
    resp1 = actions.execute_preparation(service, OWNER, q1["taskId"], q1["commandKey"], runtime_context={
        "endpointId": fixture.account["endpoint_id"], "hostType": "openclaw", "hostInstanceId": "openclaw-gateway"})
    assert resp1["status"] == "succeeded"

    # Delivery 2: complete empty items -> legitimately no card ("no_pending_items").
    dispatch2 = admit(fixture)
    q2_text, = text_claim(service, endpoint, token)
    for action, kw in (("issue", {}), ("begin", {}), ("ack", {"outcome": "sent", "receipt": 11})):
        control(service, endpoint, token, q2_text, action, **kw)
    task2, _ = service.tasks.ensure_task(
        user_subject=OWNER, agent_host="openclaw", host_task_key=dispatch2["idempotency_key"],
        origin_endpoint_id=dispatch2["origin_endpoint_id"], active_conversation_ref=dispatch2["conversation_ref"],
        title="空待办查询",
    )
    op2, _ = service.operations.create(
        user_subject=OWNER, capability_name=query_delivery.CAPABILITY, capability_version="1", input_summary={},
    )
    done2 = service.operations.mark_succeeded(
        op2["operation_id"], {"items": [], "coverage": {"status": "complete", "hasMore": False}},
    )
    service.tasks.link_operation(task_id=task2["task_id"], user_subject=OWNER, operation=done2)
    service.tasks.complete_task(task_id=task2["task_id"], user_subject=OWNER, reason="done")

    # Send user text for q1 so its query delivery becomes claimable too.
    for t_item in text_claim(service, endpoint, token):
        for action, kw in (("issue", {}), ("begin", {}), ("ack", {"outcome": "sent", "receipt": 12})):
            control(service, endpoint, token, t_item, action, **kw)

    claimed = query_delivery.claim(service, OWNER, "openclaw", "openclaw-gateway", endpoint["endpoint_key"], token, 10, 30)
    assert len(claimed) == 2
    by_task = {item["sourceTaskId"]: item for item in claimed}

    def issue_and_send(item, *, fail_busy=False, receipt=20):
        scope = dict(subject=OWNER, host="openclaw", instance="openclaw-gateway", token_id=token,
                     endpoint_key=endpoint["endpoint_key"], pairing_ref=item["pairingRef"],
                     delivery_id=item["deliveryId"], attempt_count=item["attemptCount"])
        if fail_busy:
            with patch.object(ResultViewService, "issue",
                              side_effect=actions.ActionableResultError("ACTION_PREPARATION_BUSY", "busy")):
                issued = query_delivery.handle(service, **scope, action="issue")
        else:
            issued = query_delivery.handle(service, **scope, action="issue")
        assert issued["available"] and "resultView" not in issued and issued["publicText"]
        assert query_delivery.handle(service, **scope, action="begin")["allowed"]
        assert query_delivery.handle(service, **scope, action="ack", outcome="sent", receipt=receipt)["recorded"]

    issue_and_send(by_task[q1["taskId"]], fail_busy=True, receipt=21)
    issue_and_send(by_task[task2["task_id"]], fail_busy=False, receipt=22)

    with service.tasks._connect() as db:
        diag = sync_snapshot(db, OWNER, actions._now().isoformat())
    cards = {(r["card_issued"], r["card_reason"]): r["count"] for r in diag["ledgers"]["workspace_query_v2"]["card_issuance"]}
    assert cards[(0, "card_issue_busy")] == 1
    assert cards[(0, "no_pending_items")] == 1


def test_late_retry_after_settles_only_sending_timeout_never_host_confirmed_unknown(openclaw):
    fixture, token, endpoint = openclaw
    service = fixture.service
    dispatch = admit(fixture)
    q_item, = text_claim(service, endpoint, token)
    for action, kw in (("issue", {}), ("begin", {}), ("ack", {"outcome": "sent", "receipt": 1})):
        control(service, endpoint, token, q_item, action, **kw)

    # Multi-part assistant reply: part 1 times out during sending -> central marks sending_timeout.
    service.tasks.append_workspace_response(
        user_subject=OWNER, source_endpoint_id=dispatch["origin_endpoint_id"],
        message_key="workspace:assistant:" + dispatch["idempotency_key"], text="限流恢复" * 2000,
    )
    part1, = text_claim(service, endpoint, token)
    assert control(service, endpoint, token, part1, "issue")["available"]
    assert control(service, endpoint, token, part1, "begin")["allowed"]
    with service.tasks._connect() as db:
        db.execute("UPDATE workspace_text_deliveries SET due=? WHERE delivery_id=?",
                   ((actions._now() - timedelta(seconds=1)).isoformat(), part1["deliveryId"]))
    assert text_claim(service, endpoint, token) == []
    with service.tasks._connect() as db:
        assert tuple(db.execute("SELECT state, outcome FROM workspace_text_deliveries WHERE delivery_id=?",
                                (part1["deliveryId"],)).fetchone()) == ("unknown", "sending_timeout")

    # Wrong attempt cannot settle.
    wrong = {**part1, "attemptCount": part1["attemptCount"] + 1}
    assert not control(service, endpoint, token, wrong, "ack", outcome="retry_after", retry_after_seconds=2)["recorded"]

    # Same attempt late explicit retry_after settles to retry_wait and allows retry!
    assert control(service, endpoint, token, part1, "ack", outcome="retry_after", retry_after_seconds=2)["recorded"]
    with service.tasks._connect() as db:
        assert tuple(db.execute("SELECT state, outcome FROM workspace_text_deliveries WHERE delivery_id=?",
                                (part1["deliveryId"],)).fetchone()) == ("retry_wait", "retry_after")
        db.execute("UPDATE workspace_text_deliveries SET due=? WHERE delivery_id=?",
                   ((actions._now() - timedelta(seconds=1)).isoformat(), part1["deliveryId"]))

    retry_item, = text_claim(service, endpoint, token)
    assert retry_item["deliveryId"] == part1["deliveryId"] and retry_item["attemptCount"] == 2
    assert control(service, endpoint, token, retry_item, "issue")["available"]
    assert control(service, endpoint, token, retry_item, "begin")["allowed"]
    assert control(service, endpoint, token, retry_item, "ack", outcome="sent", receipt=50)["recorded"]

    # Part 2 is now unblocked; simulate sending_timeout confirmed as delivery_unknown -> retry_after MUST be refused!
    part2, = text_claim(service, endpoint, token)
    assert part2["partIndex"] == 2
    assert control(service, endpoint, token, part2, "issue")["available"]
    assert control(service, endpoint, token, part2, "begin")["allowed"]
    with service.tasks._connect() as db:
        db.execute("UPDATE workspace_text_deliveries SET due=? WHERE delivery_id=?",
                   ((actions._now() - timedelta(seconds=1)).isoformat(), part2["deliveryId"]))
    assert text_claim(service, endpoint, token) == []
    # Host explicitly confirms delivery_unknown -> locks out retry_after forever!
    assert control(service, endpoint, token, part2, "ack", outcome="delivery_unknown")["recorded"]
    assert not control(service, endpoint, token, part2, "ack", outcome="retry_after", retry_after_seconds=5)["recorded"]
    # Yet a verified positive Telegram receipt still reconciles cleanly.
    assert control(service, endpoint, token, part2, "ack", outcome="sent", receipt=51)["recorded"]
