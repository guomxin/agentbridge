"""Three-host six-endpoint regression suite on the modularized Workspace + unified streaming baseline.

Covers OpenClaw (0.4.155), NanoBot (0.3.21), and Pi (0.1.29) across Web and Telegram:
1. Six-endpoint unified conversation history continuity, streamable gate, host_delta TTFT,
   zero persisted shared deltas, and honest Admin SLO aggregation.
2. Read-only skill / directReply / Telegram turns strictly suppress streaming deltas.
3. Three-host work-log fill card creation (#21), repeat-fill deduplication (#24),
   and original-card recovery (#28) with strict zero opens/authorizations/commits.
4. Cross-host switching + aborted/denied streamable turn cleanup in _EphemeralDeltaHub.
5. Modularized WorkspaceApplication composition and backwards-compatible export contract.
"""
from __future__ import annotations

import asyncio
from datetime import date
from hashlib import sha256
import inspect
import json
from pathlib import Path
import sys
import threading
import time
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "integrations/nanobot-agentbridge"))

from nanobot_agentbridge.shared_conversation import STOPPED, shared_turn

from agentbridge.admin.stores import AdminAuditStore
from agentbridge.core import conversation_worklog as worklog
from agentbridge.core import conversations as conv
from agentbridge.core import conversation_turns as turns
from agentbridge.core.store_transactions import store_transaction
from agentbridge.core.workspace_sync_diagnostics import unified_conversation_summary
from agentbridge.workspace import application as workspace_application
from agentbridge.workspace.application import (
    WorkspaceApplication,
    WorkspaceArtifactError,
    WorkspaceChatResult,
    _EphemeralDeltaHub,
    _public_business_execution,
    _validated_chat_attachments,
    _workspace_gateway_failure_text,
)
from agentbridge.workspace.business_actions import WorkspaceBusinessActionsMixin
from agentbridge.workspace.dispatch_pipeline import WorkspaceDispatchMixin
from agentbridge.workspace.host_provision import WorkspaceHostProvision
from agentbridge.workspace.projections import WorkspaceProjectionsMixin
from agentbridge.workspace import work_log_recovery
from tests import test_plan_write_boundaries as boundaries
from tests.test_workspace import FakeGateway, _create_account, _service


OWNER = "six-endpoint-owner"
TODAY = date(2026, 8, 31)
FILL = boundaries.PlanWriteBoundaryTests.repeat_request
SIX_ENDPOINTS = (
    ("openclaw", "web", "openclaw-default", "web:openclaw:owner"),
    ("openclaw", "telegram", "openclaw-default", "telegram:*:10101"),
    ("nanobot", "web", "nanobot-office", "workspace:nanobot-office:owner"),
    ("nanobot", "telegram", "nanobot-office", "telegram:9038136879:10101"),
    ("pi", "web", "pi-office", "workspace:pi-office:owner"),
    ("pi", "telegram", "pi-office", "telegram:8808539623:10101"),
)


class _CentralConversationSession:
    """In-process MCP bridge wrapping real Central conversation_turns.host_call."""

    def __init__(self, store, *, subject: str, token: str, host_context: dict, service=None):
        self.store = store
        self.subject = subject
        self.token = token
        self.host_context = host_context
        self.service = service
        self.calls: list[tuple[str, dict]] = []

    async def call_tool(self, name: str, arguments: dict, *, meta: dict):
        assert name == "agentbridge_host_conversation"
        action = arguments["action"]
        data = arguments["data"]
        self.calls.append((action, dict(data)))
        reply = turns.host_call(
            self.store,
            self.subject,
            self.token,
            self.host_context,
            action,
            data,
            service=self.service,
        )
        return SimpleNamespace(isError=False, structuredContent=reply)


def _setup_six_endpoint_chat(tmp_path, monkeypatch):
    service = _service(str(tmp_path))
    store = service.workspace
    account = _create_account(
        service,
        user_subject=OWNER,
        username="sixuser",
        endpoint_key="telegram:*:10101",
    )
    routes = {}
    for idx, (host, channel, instance_id, key) in enumerate(SIX_ENDPOINTS, start=1):
        eid = account["endpoint_id"] if (host, channel) == ("openclaw", "web") else f"ep-{host}-{channel}-{idx}"
        routes[eid] = {
            "id": eid,
            "instanceId": instance_id,
            "channel": channel,
            "hostType": host,
            "key": key,
            "credential": f"cred-{host}-{channel}",
            "generation": f"gen-{host}",
            "label": f"{host}·{channel}",
            **({"routeRef": "oc-route-ref"} if (host, channel) == ("openclaw", "telegram") else {}),
        }
    monkeypatch.setattr(conv, "endpoints", lambda _db, subj: routes if subj == OWNER else {})
    with store_transaction(store) as db:
        cid = conv.create(db, OWNER, "三宿主六端统一会话", routes, list(routes))
        conv.point(db, OWNER, "web", cid)
        db.execute(
            "INSERT OR REPLACE INTO account_conversation_heads VALUES(?,?,1,1,?,'web',NULL,0)",
            (OWNER, cid, int(time.time()) - 5),
        )
        db.execute("UPDATE conversation_cursors SET changed=changed-5")
    return service, store, account, routes, cid


def _host_ctx(host: str, instance_id: str) -> dict:
    return {
        "hostInstanceId": "openclaw-gateway" if host == "openclaw" else instance_id,
        "agentHost": host,
    }


def _enqueue_turn(store, account, routes, *, host: str, channel: str, seq: int, prompt: str, dispatch_id: str | None = None):
    route = next(ep for ep in routes.values() if ep["hostType"] == host and ep["channel"] == channel)
    req_key = f"shared:{host}:{channel}:{seq}" if channel == "web" else f"tg:{route['key'][9:]}:{seq}"
    if channel == "web":
        if dispatch_id is None:
            with store._connect() as db:
                db.execute("BEGIN IMMEDIATE")
                dispatch, _ = store._create_host_dispatch_in_connection(
                    db,
                    account_id=account["account_id"],
                    user_subject=OWNER,
                    agent_host=host,
                    instance_id=route["instanceId"],
                    host_binding_ref=route["key"],
                    origin_endpoint_id=route["id"],
                    conversation_ref=f"conv:{host}:{seq}",
                    message_key=f"conversation:{req_key}",
                    payload_hash=sha256(prompt.encode()).hexdigest(),
                    idempotency_key=req_key,
                    attachment_refs=[],
                    deadline_seconds=60,
                )
                db.execute(
                    "UPDATE agent_host_dispatches SET claim_token=?, state='dispatching', request_sent_at=? WHERE dispatch_id=?",
                    (f"tok-{seq}", "2026-12-25T00:00:00+00:00", dispatch["dispatch_id"]),
                )
                dispatch_id = dispatch["dispatch_id"]
        else:
            with store._connect() as db:
                db.execute(
                    "UPDATE agent_host_dispatches SET request_sent_at=COALESCE(request_sent_at, ?) WHERE dispatch_id=?",
                    ("2026-12-25T00:00:00+00:00", dispatch_id),
                )
        with store_transaction(store) as db:
            cid = db.execute("SELECT active FROM conversation_cursors WHERE subject=? AND surface='web'", (OWNER,)).fetchone()[0]
            turns.enqueue_web(
                db,
                OWNER,
                cid,
                {
                    "dispatch_id": dispatch_id,
                    "origin_endpoint_id": route["id"],
                    "instance_id": route["instanceId"],
                    "idempotency_key": req_key,
                },
                prompt,
            )
    else:
        receive_data = {
            "endpointKey": route["key"],
            "requestKey": req_key,
            "runId": f"run-{host}-{channel}-{seq}",
            "kind": "text",
            "headProtocol": 1,
            "inputHash": sha256(prompt.encode()).hexdigest(),
            "receivedAt": int(time.time()),
        }
        if route.get("routeRef"):
            receive_data["routeRef"] = route["routeRef"]
        reply = turns.host_call(
            store,
            OWNER,
            route["credential"],
            _host_ctx(host, route["instanceId"]),
            "receive",
            receive_data,
        )
        assert reply["mode"] == "shared"
    return route, req_key


def test_six_endpoint_unified_continuity_streamable_gate_and_ttft_summary(tmp_path, monkeypatch):
    """All 6 endpoints share one authoritative history; only streamable web adapters emit deltas & TTFT."""
    service, store, account, routes, _cid = _setup_six_endpoint_chat(tmp_path, monkeypatch)
    seen_history_lengths: dict[tuple[str, str], int] = {}
    streamed_by_lane: dict[tuple[str, str], list[str]] = {}

    for seq, (host, channel, _inst, _key) in enumerate(SIX_ENDPOINTS, start=1):
        prompt = f"第{seq}轮来自{host}-{channel}的普通问题"
        route, req_key = _enqueue_turn(store, account, routes, host=host, channel=channel, seq=seq, prompt=prompt)
        run_id = req_key if host == "openclaw" else f"run-{host}-{channel}-{seq}"
        host_ctx = _host_ctx(host, route["instanceId"])
        session = _CentralConversationSession(
            store, subject=OWNER, token=route["credential"], host_context=host_ctx, service=service
        )
        meta = {"io.agentbridge/host-context": host_ctx}

        if host == "openclaw":
            # OpenClaw 0.4.155 uses non-streaming complete() and never sends firstTokenAt.
            extra_route = {"routeRef": route["routeRef"]} if route.get("routeRef") else {}
            opened = turns.host_call(
                store, OWNER, route["credential"], host_ctx, "open",
                {"endpointKey": route["key"], "requestKey": req_key, "runId": run_id, **extra_route,
                 "message": prompt, "hasExtras": False, "skillProtocol": 1, "inputBudget": 88000, "contextProtocol": 1},
                service=service,
            )
            assert opened["mode"] == "shared"
            assert (opened.get("streamable") is True) == (channel == "web")
            seen_history_lengths[(host, channel)] = len(opened["history"])
            checked = turns.host_call(
                store, OWNER, route["credential"], host_ctx, "check",
                {"endpointKey": route["key"], "requestKey": req_key, "runId": run_id, **extra_route,
                 "turnId": opened["turnId"], "snapshotId": opened["snapshotId"], "attempt": 1},
                service=service,
            )
            assert checked["allowed"] is True
            finished = turns.host_call(
                store, OWNER, route["credential"], host_ctx, "finish",
                {"endpointKey": route["key"], "requestKey": req_key, "runId": run_id, **extra_route,
                 "turnId": opened["turnId"], "snapshotId": opened["snapshotId"],
                 "answer": f"回答{seq}:{host}-{channel}"},
                service=service,
            )
            assert finished["allowed"] is True
            streamed_by_lane[(host, channel)] = []
            continue

        deltas: list[str] = []

        async def generate(system, history, check, page=None, *, on_delta=None):
            seen_history_lengths[(host, channel)] = len(history)
            await check()
            if on_delta is not None:
                await on_delta(f"首段{seq}")
                await on_delta(f":{host}-{channel}")
            return f"首段{seq}:{host}-{channel}"

        answer = asyncio.run(
            shared_turn(
                session,
                meta,
                level="L3",
                version=1,
                endpoint=route["key"],
                key=req_key,
                run=run_id,
                message=prompt,
                extras=False,
                generate=generate,
                require_shared=True,
                on_delta=deltas.append,
            )
        )
        assert answer == f"首段{seq}:{host}-{channel}"
        streamed_by_lane[(host, channel)] = deltas

    # Every lane saw the exact cumulative unified history from all preceding hosts & channels.
    assert [seen_history_lengths[(h, c)] for h, c, _, _ in SIX_ENDPOINTS] == [0, 1, 2, 3, 4, 5]

    # Only NanoBot Web and Pi Web streamed deltas; all Telegram lanes and OpenClaw stayed non-streaming.
    assert streamed_by_lane[("nanobot", "web")] == ["首段3", ":nanobot-web"]
    assert streamed_by_lane[("pi", "web")] == ["首段5", ":pi-web"]
    for non_stream_lane in (
        ("openclaw", "web"),
        ("openclaw", "telegram"),
        ("nanobot", "telegram"),
        ("pi", "telegram"),
    ):
        assert streamed_by_lane[non_stream_lane] == []

    # Admin unified summary reports real host_delta TTFT for NanoBot/Web & Pi/Web, None for OpenClaw & all Telegram.
    with store._connect() as db:
        summary = unified_conversation_summary(db)
    by_key = {(row["host"], row["channel"]): row for row in summary["by_entry"]}
    assert summary["total_turns"] == 6
    for host in ("nanobot", "pi"):
        row = by_key[(host, "web")]
        assert row["ttft_samples"] == 1
        assert isinstance(row["ttft_p50_ms"], int) and row["ttft_p50_ms"] >= 0
    for lane in (("openclaw", "web"), ("openclaw", "telegram"), ("nanobot", "telegram"), ("pi", "telegram")):
        assert by_key[lane]["ttft_samples"] == 0
        assert by_key[lane]["ttft_p50_ms"] is None
        assert by_key[lane]["ttft_p95_ms"] is None


@pytest.mark.parametrize("host", ["nanobot", "pi"])
def test_workspace_dispatch_streams_ordinary_web_and_blocks_non_streamable_deltas(tmp_path, monkeypatch, host):
    """Verify modularized WorkspaceDispatchMixin streams ordinary turns in RAM only and revokes non-streamable."""
    service, store, account, routes, _cid = _setup_six_endpoint_chat(tmp_path, monkeypatch)
    app = WorkspaceApplication(service=service, gateway=FakeGateway())
    try:
        route = next(ep for ep in routes.values() if ep["hostType"] == host and ep["channel"] == "web")
        with store._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            dispatch, _ = store._create_host_dispatch_in_connection(
                db,
                account_id=account["account_id"],
                user_subject=OWNER,
                agent_host=host,
                instance_id=route["instanceId"],
                host_binding_ref=route["key"],
                origin_endpoint_id=account["endpoint_id"],
                conversation_ref="conv-six-stream",
                message_key=f"conversation:shared:{host}:1",
                payload_hash="1" * 64,
                idempotency_key=f"shared:{host}:web:1",
                attachment_refs=[],
                deadline_seconds=60,
            )
            db.execute(
                "UPDATE agent_host_dispatches SET claim_token='tok-six', state='dispatching' WHERE dispatch_id=?",
                (dispatch["dispatch_id"],),
            )
        dispatch = store.get_host_dispatch(dispatch["dispatch_id"], user_subject=OWNER)
        _enqueue_turn(store, account, routes, host=host, channel="web", seq=1, prompt="验证流式边界", dispatch_id=dispatch["dispatch_id"])

        host_ctx = {"hostInstanceId": route["instanceId"], "agentHost": host}
        run_id = f"run-live-{host}"
        opened = turns.host_call(
            store, OWNER, route["credential"], host_ctx, "open",
            {"endpointKey": route["key"], "requestKey": dispatch["idempotency_key"], "runId": run_id,
             "message": "验证流式边界", "hasExtras": False, "skillProtocol": 1, "inputBudget": 88000, "contextProtocol": 1},
            service=service,
        )
        assert opened["mode"] == "shared" and opened.get("streamable") is True
        turns.host_call(
            store, OWNER, route["credential"], host_ctx, "check",
            {"endpointKey": route["key"], "requestKey": dispatch["idempotency_key"], "runId": run_id,
             "turnId": opened["turnId"], "snapshotId": opened["snapshotId"], "attempt": 1},
            service=service,
        )

        saw_preview = threading.Event()
        release_final = threading.Event()

        class FakeAdapterClient:
            def readiness(self):
                return {"available": True, "recoverable": False, "capabilities": ["shared_text_v1"]}

            def send_dispatch(self, *_args, **_kwargs):
                yield {"type": "accepted", "runId": run_id}
                yield {"type": "chat", "runId": run_id, "state": "delta", "text": f"实时预览-{host}"}
                saw_preview.wait(timeout=2.0)
                turns.host_call(
                    store, OWNER, route["credential"], host_ctx, "finish",
                    {"endpointKey": route["key"], "requestKey": dispatch["idempotency_key"], "runId": run_id,
                     "turnId": opened["turnId"], "snapshotId": opened["snapshotId"],
                     "answer": f"权威终稿-{host}", "firstTokenAt": time.time(), "firstTokenSource": "host_delta"},
                    service=service,
                )
                release_final.wait(timeout=2.0)
                yield {"type": "chat", "runId": run_id, "state": "final", "text": f"权威终稿-{host}"}

        app.store.dispatch_binding = lambda _d: {"instance_id": route["instanceId"], "agent_host": host}
        app._bound_client = lambda _b: FakeAdapterClient()
        app._host_dispatch_payload = lambda _d, for_host=True: ("验证流式边界", [])

        observed: list[dict] = []

        def reader():
            for ev in app._stream_host_dispatch(user_subject=OWNER, dispatch_id=dispatch["dispatch_id"]):
                observed.append(ev)
                if ev.get("state") == "delta" and ev.get("provisional"):
                    saw_preview.set()
                    release_final.set()

        t = threading.Thread(target=reader, daemon=True)
        t.start()
        time.sleep(0.05)
        app._process_host_dispatch(dispatch)
        t.join(timeout=3.0)
        assert not t.is_alive()

        assert any(ev.get("state") == "delta" and ev.get("provisional") is True and ev.get("text") == f"实时预览-{host}" for ev in observed)
        assert any(ev.get("state") == "final" and ev.get("text") == f"权威终稿-{host}" for ev in observed)
        assert app._ephemeral_deltas.latest(dispatch["dispatch_id"], after_seq=0) is None

        # Durable dispatch ledger MUST retain zero shared deltas and zero shared text.
        persisted = app.store.list_host_dispatch_events(dispatch["dispatch_id"], after_sequence=0, limit=50)
        assert [ev for ev in persisted if ev["event_name"] == "host_chat_delta"] == []
        blob = json.dumps(persisted, ensure_ascii=False)
        assert f"实时预览-{host}" not in blob and f"权威终稿-{host}" not in blob
    finally:
        app.close()


@pytest.mark.parametrize(("agent_host", "host_version", "instance_id"), [
    ("openclaw", "0.4.155", "openclaw-gateway"),
    ("nanobot", "0.3.21", "nanobot-office"),
    ("pi", "0.1.29", "pi-office"),
])
def test_three_host_work_log_fill_repeat_dedupe_and_original_card_recovery_zero_writes(
    tmp_path, monkeypatch, agent_host, host_version, instance_id
):
    """#21 fill -> #24 repeat-fill -> #28 find-original across all 3 hosts: 1 pending card, 0 opens/auths/commits."""
    runner = boundaries.PlanWriteBoundaryTests()
    runner.setUp()
    try:
        service = runner.service
        account = _create_account(
            service, user_subject="user-a", username="alice", endpoint_key="telegram:*:alice"
        )
        with service.workspace._connect() as db:
            db.execute(
                "INSERT OR REPLACE INTO agent_host_compatibility VALUES (?,?, 'L3', 'isolated', 'regression', 'now')",
                (agent_host, host_version),
            )
        if agent_host == "openclaw":
            ep_id = account["endpoint_id"]
            conv_ref = account["openclaw_session_key"]
        else:
            token_file = tmp_path / f"{agent_host}-service.token"
            token_file.write_text("p" * 40, encoding="utf-8")
            token_file.chmod(0o600)
            routes_file = tmp_path / f"{agent_host}-routes.json"
            routes_file.write_text(json.dumps({
                "routes": {
                    f"{agent_host}-route": {
                        "url": "http://127.0.0.1:49991",
                        "instanceId": instance_id,
                        "tokenFile": str(token_file),
                        "adapterVersion": host_version,
                        "requiredLevel": "L3",
                        "subjects": {"user-a": f"{agent_host}-cred-a"},
                    }
                }
            }), encoding="utf-8")
            routes_file.chmod(0o600)
            env_var = "AGENTBRIDGE_PI_ROUTES_FILE" if agent_host == "pi" else "AGENTBRIDGE_NANOBOT_ROUTES_FILE"
            monkeypatch.setenv(env_var, str(routes_file))
            monkeypatch.delenv(
                "AGENTBRIDGE_NANOBOT_ROUTES_FILE" if agent_host == "pi" else "AGENTBRIDGE_PI_ROUTES_FILE",
                raising=False,
            )
            provision = WorkspaceHostProvision(service, AdminAuditStore(service.db_path), FakeGateway())
            admin_actor = {"username": "fixture-admin", "role": "admin"}
            provision.save(
                admin_actor,
                "",
                dict(
                    instance_id=instance_id,
                    route_ref=f"{agent_host}-route",
                    display_name=agent_host,
                    state="enabled",
                    subjects=["user-a"],
                    expected_revision=0,
                    reason="regression",
                ),
            )
            bound = provision.bind(
                admin_actor,
                "",
                dict(
                    instance_id=instance_id,
                    account_id=account["account_id"],
                    expected_revision=1,
                    reason="regression",
                ),
            )
            ep_id = bound["endpoint_id"]
            conv_ref = bound["session_key"]
        profile = json.loads((ROOT / "schemas/agent-host/v1/test-vectors.json").read_text())["profiles"][0]["value"]
        profile.update(
            hostInstanceId=instance_id,
            implementation={"name": agent_host, "version": host_version},
        )
        service.host_contract.negotiate(
            user_subject="user-a", token_id=runner.origin["token_id"], profile=profile
        )
        registration = service.require_host_registration(
            user_subject="user-a",
            agent_host=agent_host,
            host_instance_id=instance_id,
            host_version=host_version,
            minimum_level="L3",
        )
        service.skills.save(
            "user:user-a",
            {"oa-work-log": {"profiles": ["fill", "preview"]}},
            expected_revision=0,
            actor="fixture",
            reason="regression",
        )
        task, _ = service.tasks.ensure_task(
            user_subject="user-a",
            agent_host=agent_host,
            origin_endpoint_id=ep_id,
            host_task_key=f"worklog-{agent_host}",
            active_conversation_ref=conv_ref,
            title="合成工作日志",
        )
        lease = service.acquire_host_coordinator_lease(
            user_subject="user-a", task_id=task["task_id"], registration=registration
        )
        binding_id = service.skills.bind("user-a", "oa-work-log", "fill")
        service.skills.attach("user-a", task["task_id"], binding_id)
        skill_binding = service.skills.for_task("user-a", task["task_id"])
        opts = {
            "today": TODAY,
            "token": runner.origin["token_id"],
            "lease_version": lease["version"],
            "still_active": lambda: True,
        }

        with patch.object(service.adapter, "invoke_capability", side_effect=runner.read):
            # #21 fill: creates exactly 1 pending fill card (stops before open/auth/commit).
            first = worklog.start(service, "user-a", task, skill_binding, FILL, **opts)
            assert first["status"] == "requires_user_action"
            plan_id = first["plan"]["planId"]
            assert runner.read_calls == 2
            assert runner.write.created_payload is None

            # #24 repeat-fill: reuses exact original waiting plan with ZERO duplicate cards and ZERO extra OA reads.
            second = worklog.start(service, "user-a", task, skill_binding, FILL, **opts)
            assert second["plan"]["planId"] == plan_id
            assert second["plan"]["state"] == "waiting_user"
            assert runner.read_calls == 2
            assert runner.write.created_payload is None

            # #28 find-original & status lookup: recovers exact original waiting card without preparing a new one.
            find_req = work_log_recovery.request("请找回我2026年8月30日的工作日志填写卡。")
            status_req = work_log_recovery.request("请查一下我2026年8月30日的工作日志原卡状态，只查原任务状态，不重做，不提交。")
            assert find_req == ("2026-08-30", None)
            assert status_req == ("2026-08-30", None)
            assert work_log_recovery.lookup_only("请查一下我2026年8月30日的工作日志原卡状态，只查原任务状态，不重做，不提交。")

            future_ts = (service.field_submissions.clock()).isoformat()
            with service.tasks._connect() as db:
                db.row_factory = None
            with service.workspace._connect() as db:
                matches = work_log_recovery.candidates(db, "user-a", ep_id, future_ts, find_req)
                assert len(matches) == 1
                assert matches[0]["plan_id"] == plan_id
                assert work_log_recovery._current_form(service, db, "user-a", matches[0]) == "waiting"

                # Strict authority invariant: 1 plan, 1 pending interaction, 1 pending submission, 0 opens/auths/commits.
                plans = db.execute("SELECT COUNT(*) FROM task_plans WHERE user_subject='user-a'").fetchone()[0]
                interactions = db.execute("SELECT COUNT(*) FROM task_interactions WHERE user_subject='user-a'").fetchone()[0]
                submissions = db.execute("SELECT COUNT(*) FROM field_submissions WHERE user_subject='user-a'").fetchone()[0]
                auths = db.execute("SELECT COUNT(*) FROM write_authorizations WHERE user_subject='user-a'").fetchone()[0]
                assert (plans, interactions, submissions, auths) == (1, 1, 1, 0)

            # Modularized WorkspaceApplication task_detail projection exposes exact original plan/interaction.
            app = WorkspaceApplication(service=service, gateway=FakeGateway())
            try:
                detail = app.task_detail(account, task["task_id"])
                assert detail["task"]["task_id"] == task["task_id"]
                assert detail["plan"]["planId"] == plan_id
                assert len(detail["interactions"]) == 1
            finally:
                app.close()
    finally:
        runner.doCleanups()


def test_modularized_workspace_application_structure_and_export_contract():
    """Guard the modular split of workspace/application.py so regressions don't re-monolithize it."""
    assert issubclass(WorkspaceApplication, WorkspaceBusinessActionsMixin)
    assert issubclass(WorkspaceApplication, WorkspaceProjectionsMixin)
    assert issubclass(WorkspaceApplication, WorkspaceDispatchMixin)

    # Backwards-compatible re-exports from agentbridge.workspace.application remain intact.
    for symbol in (
        WorkspaceApplication,
        WorkspaceArtifactError,
        WorkspaceChatResult,
        _EphemeralDeltaHub,
        _public_business_execution,
        _validated_chat_attachments,
        _workspace_gateway_failure_text,
    ):
        assert symbol is not None
    assert hasattr(WorkspaceApplication, "_handle_shared_progress_item")
    assert hasattr(WorkspaceApplication, "_handle_shared_delta_item")
    assert hasattr(WorkspaceApplication, "_handle_legacy_shared_item")

    app_lines = len(Path(inspect.getfile(workspace_application)).read_text(encoding="utf-8").splitlines())
    assert app_lines < 600, f"application.py grew back to {app_lines} lines"


def test_cross_host_conversation_switch_revokes_inflight_streamable_turn(tmp_path, monkeypatch):
    """Switching the unified conversation head mid-turn stops late deltas, rejects finish, and clears RAM hub."""
    from agentbridge.core import conversation_heads as heads

    service, store, account, routes, cid1 = _setup_six_endpoint_chat(tmp_path, monkeypatch)
    with store_transaction(store) as db:
        cid2 = str(uuid4())
        db.execute(
            "INSERT INTO conversations(id,subject,title,created) VALUES(?,?,?,?)",
            (cid2, OWNER, "切换后的新会话", time.time()),
        )
        for eid in routes:
            db.execute("INSERT OR IGNORE INTO conversation_members(conversation,endpoint) VALUES(?,?)", (cid2, eid))
    app = WorkspaceApplication(service=service, gateway=FakeGateway())
    try:
        route = next(ep for ep in routes.values() if ep["hostType"] == "pi" and ep["channel"] == "web")
        with store._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            dispatch, _ = store._create_host_dispatch_in_connection(
                db,
                account_id=account["account_id"],
                user_subject=OWNER,
                agent_host="pi",
                instance_id=route["instanceId"],
                host_binding_ref=route["key"],
                origin_endpoint_id=route["id"],
                conversation_ref="conv-switch",
                message_key="conversation:shared:pi:web:9",
                payload_hash="9" * 64,
                idempotency_key="shared:pi:web:9",
                attachment_refs=[],
                deadline_seconds=60,
            )
            db.execute(
                "UPDATE agent_host_dispatches SET claim_token='tok-sw', state='dispatching' WHERE dispatch_id=?",
                (dispatch["dispatch_id"],),
            )
        dispatch = store.get_host_dispatch(dispatch["dispatch_id"], user_subject=OWNER)
        _enqueue_turn(store, account, routes, host="pi", channel="web", seq=9, prompt="切换前提问", dispatch_id=dispatch["dispatch_id"])

        host_ctx = _host_ctx("pi", route["instanceId"])
        run_id = "run-pi-switch"
        opened = turns.host_call(
            store, OWNER, route["credential"], host_ctx, "open",
            {"endpointKey": route["key"], "requestKey": dispatch["idempotency_key"], "runId": run_id,
             "message": "切换前提问", "hasExtras": False, "skillProtocol": 1, "inputBudget": 88000, "contextProtocol": 1},
            service=service,
        )
        assert opened["mode"] == "shared" and opened.get("streamable") is True
        assert turns.host_call(
            store, OWNER, route["credential"], host_ctx, "check",
            {"endpointKey": route["key"], "requestKey": dispatch["idempotency_key"], "runId": run_id,
             "turnId": opened["turnId"], "snapshotId": opened["snapshotId"], "attempt": 1},
            service=service,
        )["allowed"] is True

        # First delta streams while still on cid1.
        suppressed, first_rec = app._handle_shared_delta_item(
            dispatch, run_id, accepted=True, item={"text": "切换前首段"}, suppressed=False, first_text_recorded=False
        )
        assert not suppressed and first_rec is True
        assert app._ephemeral_deltas.latest(dispatch["dispatch_id"], after_seq=0)["text"] == "切换前首段"

        # User switches unified conversation head to cid2 mid-stream.
        with store_transaction(store) as db:
            prepared = heads.prepare(db, OWNER, "web", "switch-mid-stream", 1, {"t": cid2})
            heads.move(db, prepared, cid2, "select")

        # Subsequent delta MUST be revoked & suppressed; late finish MUST be rejected.
        suppressed2, _ = app._handle_shared_delta_item(
            dispatch, run_id, accepted=True, item={"text": "切换后不应泄漏"}, suppressed=suppressed, first_text_recorded=first_rec
        )
        assert suppressed2 is True
        revoked_entry = app._ephemeral_deltas.latest(dispatch["dispatch_id"], after_seq=0)
        assert revoked_entry is not None and revoked_entry["reset"] is True and revoked_entry["text"] == ""
        late_finish = turns.host_call(
            store, OWNER, route["credential"], host_ctx, "finish",
            {"endpointKey": route["key"], "requestKey": dispatch["idempotency_key"], "runId": run_id,
             "turnId": opened["turnId"], "snapshotId": opened["snapshotId"], "answer": "切换后不应入库"},
            service=service,
        )
        assert late_finish.get("allowed") is not True and late_finish.get("mode") == "stop"
        app._ephemeral_deltas.clear(dispatch["dispatch_id"])
        assert app._ephemeral_deltas.latest(dispatch["dispatch_id"], after_seq=0) is None
    finally:
        app.close()
