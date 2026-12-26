"""Batch 3 regression tests: 429 budget attribution, bounded catalog concurrency, unified lifecycle, and card recovery."""
from __future__ import annotations

import asyncio
from pathlib import Path
import sys
from types import SimpleNamespace
from unittest.mock import patch

import httpx
import pytest
from mcp.server.auth.settings import AuthSettings
from mcp.server.fastmcp import FastMCP
from pydantic import AnyHttpUrl

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "integrations/nanobot-agentbridge"))
sys.path.insert(0, str(ROOT / "integrations/pi-agentbridge"))

from agentbridge.core.central_service import CentralCapabilityService
from agentbridge.core.mcp_identities import McpIdentityTokenStore
from agentbridge.core.planning_catalog import PLANNING_DISCOVERY_MAX_CHARS, planning_catalog_response_chars
from agentbridge.core.user_grants import PERMISSIONS
from agentbridge.mcp.central import StoredIdentityTokenVerifier
from agentbridge.mcp.resource_budget import McpIdentityBudget, bounded_mcp_app
from agentbridge.workspace.gateway import GatewayRequestError
from agentbridge.workspace.work_log_recovery import telegram_original
from nanobot_agentbridge.plan_catalog import PlanDetails
from nanobot_agentbridge.turn_transport import LIFECYCLE_STATES, lifecycle_state
from tests.test_mcp_resource_budget import serve


def test_mcp_identity_budget_attributes_subject_vs_global_429_and_bounded_catalog_avoids_burst(tmp_path):
    async def exercise():
        store = McpIdentityTokenStore(tmp_path / "identities.sqlite3")
        alice_token = store.issue(user_subject="alice", expected_principal_ref="alice")["token"]
        mcp = FastMCP(
            "batch3-budget-test",
            stateless_http=True,
            json_response=True,
            token_verifier=StoredIdentityTokenVerifier(store, resource="http://localhost/mcp"),
            auth=AuthSettings(
                issuer_url=AnyHttpUrl("http://localhost"),
                resource_server_url=AnyHttpUrl("http://localhost/mcp"),
                required_scopes=[],
            ),
        )
        peak = 0
        active = 0
        slots_full = asyncio.Event()
        release_slots = asyncio.Event()

        @mcp.tool()
        async def agentbridge_task_plan_catalog(name: str = "x") -> dict:
            nonlocal active, peak
            active += 1
            peak = max(peak, active)
            try:
                if name.startswith("hold-"):
                    if active == 8:
                        slots_full.set()
                    await release_slots.wait()
                else:
                    await asyncio.sleep(0.05)
                return {"name": name}
            finally:
                active -= 1

        async with serve(bounded_mcp_app(mcp, store)) as port:
            async with httpx.AsyncClient(timeout=30, trust_env=False) as client:
                async def post(name: str):
                    return await client.post(
                        f"http://127.0.0.1:{port}/mcp",
                        headers={"Authorization": f"Bearer {alice_token}", "Accept": "application/json, text/event-stream"},
                        json={"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                              "params": {"name": "agentbridge_task_plan_catalog", "arguments": {"name": name}}},
                    )

                # Hold all eight slots until the four overflow requests have returned.
                # Concurrent client starts alone don't guarantee overlap after authentication.
                held = [asyncio.create_task(post(f"hold-{i}")) for i in range(8)]
                try:
                    await asyncio.wait_for(slots_full.wait(), timeout=10)
                    rejected = await asyncio.gather(*(post(f"overflow-{i}") for i in range(4)))
                finally:
                    release_slots.set()
                    admitted = await asyncio.gather(*held)
                assert all(r.status_code == 200 for r in admitted)
                assert all(r.status_code == 429 for r in rejected)
                assert all(r.json().get("scope") == "subject" for r in rejected)
                assert all("alice" not in r.text for r in rejected)

                # Bounded concurrency (3 concurrent lanes x 2 slots = 6 <= 8) gets ZERO 429s!
                peak = 0
                lanes = [asyncio.Semaphore(2) for _ in range(3)]

                async def bounded_call(lane_idx: int, idx: int):
                    async with lanes[lane_idx]:
                        return await post(f"bounded-{lane_idx}-{idx}")

                bounded = await asyncio.gather(
                    *(bounded_call(i % 3, i) for i in range(18))
                )
                assert all(r.status_code == 200 for r in bounded)
                assert peak <= 6

        # Separate unit check for global capacity scope attribution (total=1).
        entered = asyncio.Event()

        async def slow_work(scope, receive, send):
            entered.set()
            await asyncio.Event().wait()

        mem_store = SimpleNamespace(resolve_client=lambda tok: {"user_subject": tok})
        budget = McpIdentityBudget(slow_work, identity_store=mem_store, per_subject=8, total=1)
        messages = []

        async def send(msg):
            messages.append(msg)

        async def receive():
            return {"type": "http.disconnect"}

        scope = {"type": "http", "path": "/mcp"}
        with patch("agentbridge.mcp.resource_budget.get_access_token", return_value=SimpleNamespace(client_id="alice")):
            first = asyncio.create_task(budget(scope, receive, send))
            await entered.wait()
        try:
            with patch("agentbridge.mcp.resource_budget.get_access_token", return_value=SimpleNamespace(client_id="bob")):
                await budget(scope, receive, send)
        finally:
            first.cancel()
            with pytest.raises(asyncio.CancelledError):
                await first
        assert messages[0]["status"] == 429
        import json
        body = json.loads(messages[1]["body"])
        assert body["error"] == "MCP_CAPACITY_EXCEEDED" and body["scope"] == "global"

    asyncio.run(exercise())


def test_planning_catalog_summary_marks_sectioned_transforms_within_budget(tmp_path, monkeypatch):
    key = tmp_path / "session.key"
    key.write_bytes(b"k" * 32)
    key.chmod(0o600)
    monkeypatch.setenv("AGENTBRIDGE_SESSION_KEY_FILE", str(key))
    service = CentralCapabilityService(home=tmp_path / "central", base_url="http://oa.test/seeyon")
    service.user_grants.save("u1", list(PERMISSIONS), expected_revision=0, actor="test", reason="batch3")
    scopes = service.user_grants.effective_scopes("u1")
    transforms = service.planning_catalog(granted_scopes=scopes, user_subject="u1", view="summary", kind="transform")
    assert planning_catalog_response_chars(transforms) <= PLANNING_DISCOVERY_MAX_CHARS
    by_name = {entry["name"]: entry for entry in transforms["entries"]}
    assert by_name["merge_work_items.v1"].get("requiresSectionedDetail") is True
    assert by_name["work_items_to_log_draft.v2"].get("requiresSectionedDetail") is True
    taihua = service.planning_catalog(granted_scopes=scopes, user_subject="u1", view="summary", system="taihua", kind="capability")
    assert planning_catalog_response_chars(taihua) <= PLANNING_DISCOVERY_MAX_CHARS
    prep = next(e for e in taihua["entries"] if e["name"] == "taihua.work_log.create.prepare")
    assert "requiresSectionedDetail" not in prep


def test_unified_lifecycle_states_cover_all_transitions():
    assert lifecycle_state(last_confirmed_stage="intake", failure_stage="admission_bind", has_run=False) == "unadmitted"
    assert lifecycle_state(last_confirmed_stage="accepted", has_run=True) == "admitted"
    assert lifecycle_state(last_confirmed_stage="tool_finished", has_run=True) == "tool_executed"
    assert lifecycle_state(last_confirmed_stage="answer_generated", terminal_state="completed", has_run=True) == "answer_generated"
    assert lifecycle_state(last_confirmed_stage="delivery_sending", delivery_state="sending", has_run=True) == "sent"
    assert lifecycle_state(last_confirmed_stage="delivery_confirmed", delivery_state="delivered", terminal_state="delivered", has_run=True) == "confirmed"
    assert lifecycle_state(last_confirmed_stage="delivery_sending", delivery_state="delivery_unknown", terminal_state="delivery_unknown", has_run=True) == "delivery_unknown"
    assert {
        "unadmitted", "admitted", "tool_executed", "answer_generated", "sent", "confirmed", "delivery_unknown", "failed"
    } == LIFECYCLE_STATES


def test_pi_accept_503_emits_pre_admission_retry_and_telegram_retries_once_without_replaying_ambiguous(tmp_path):
    from contextlib import asynccontextmanager
    from starlette.requests import Request
    from pi_agentbridge.ledger import Ledger
    from pi_agentbridge.server import Host, binding_key
    from tests.support.nanobot_telegram_loopback import fixture as telegram_fixture, update as tg_update

    host = object.__new__(Host)
    host.instance = "pi-b3"
    token_file = tmp_path / "service.token"
    token = "t" * 40
    token_file.write_text(token)
    token_file.chmod(0o600)
    host.service_token = str(token_file)
    host.coordinator = None
    host.runtime = SimpleNamespace(ready=True, images=False)
    host.cards = SimpleNamespace(waiting=lambda _run: None)
    host.telegram = SimpleNamespace(bot=None, current=None)
    host.spec = {"mcpUrl": "http://127.0.0.1"}
    host.level = "L3"
    state_dir = tmp_path / "state"
    state_dir.mkdir(mode=0o700)
    host.ledger = Ledger(state_dir, host.instance)
    host.runs = host.ledger
    binding = dict(
        user_subject="owner", endpoint_id="web", endpoint_key="workspace:pi-b3:user",
        session_key="s1", credential_ref="cred-1", tokenFile="fixture",
    )
    host.bindings = {binding_key(binding): binding}

    @asynccontextmanager
    async def flaky_bound(record, *, catalog=True):
        raise httpx.ConnectError("transient mcp down")
        yield  # pragma: no cover

    host.bound_session = flaky_bound
    import json
    payload = json.dumps({
        "instance": host.instance, "binding": binding, "requestKey": "req-b3-503", "message": "hello",
    }).encode()

    async def call_handle():
        sent = False
        async def receive():
            nonlocal sent
            if not sent:
                sent = True
                return {"type": "http.request", "body": payload, "more_body": False}
            return {"type": "http.request", "body": b"", "more_body": False}
        req = Request({
            "type": "http", "method": "POST", "path": "/v1/accept",
            "path_params": {"action": "accept"},
            "headers": [(b"authorization", f"Bearer {token}".encode()), (b"content-type", b"application/json")],
        }, receive=receive)
        return await host.handle(req)

    try:
        resp = asyncio.run(call_handle())
        assert resp.status_code == 503
        assert json.loads(resp.body) == {
            "error": "admission_unavailable", "stage": "admission_bind", "recoveryAllowed": "pre_admission_retry",
        }
    finally:
        host.ledger.db.close()
        host.ledger.lock.close()

    # Verify TelegramPilot retries ONCE on proven pre_admission_retry, and ZERO times on ambiguous request failure.
    tg_dir = tmp_path / "tg"
    tg_dir.mkdir(mode=0o700)
    with telegram_fixture(tg_dir) as (state, _gateway_state, create):
        pilot = create()
        original_send = pilot.gateway.send_dispatch
        attempts = {"pre": 0, "ambig": 0}

        def flaky_dispatch(dispatch, binding, message, attachments, progress):
            if message == "retry-safe":
                attempts["pre"] += 1
                if attempts["pre"] == 1:
                    raise GatewayRequestError(
                        "GATEWAY_ADMISSION_UNAVAILABLE", "宿主暂时无法受理此请求。",
                        {"stage": "admission_bind", "status": 503, "recoveryAllowed": "pre_admission_retry"},
                    )
                return original_send(dispatch, binding, message, attachments, progress)
            if message == "ambiguous-no-retry":
                attempts["ambig"] += 1
                raise GatewayRequestError("GATEWAY_RESPONSE_INVALID", "无法核对宿主收据。", {"stage": "request"})
            return original_send(dispatch, binding, message, attachments, progress)

        pilot.gateway.send_dispatch = flaky_dispatch
        state["updates"] = [
            tg_update(1, 501, 21, text="retry-safe"),
            tg_update(2, 501, 22, text="ambiguous-no-retry"),
        ]
        pilot.poll_once()
        assert attempts["pre"] == 2
        assert attempts["ambig"] == 1
        t_ok = pilot.trace(501, 21)
        assert t_ok["run_id"] is not None
        assert t_ok["failure_stage"] is None
        t_ambig = pilot.trace(501, 22)
        assert t_ambig["run_id"] is None
        assert t_ambig["lifecycle_state"] == "unadmitted"
        assert t_ambig["failure_stage"] == "admission_request"
        assert t_ambig["recovery_allowed"] == "reconcile_only"


def test_telegram_original_allows_fresh_endpoint_while_blocking_revoked_and_recovers_single_card(tmp_path, monkeypatch):
    key = tmp_path / "session.key"
    key.write_bytes(b"z" * 32)
    key.chmod(0o600)
    monkeypatch.setenv("AGENTBRIDGE_SESSION_KEY_FILE", str(key))
    service = CentralCapabilityService(home=tmp_path / "central", base_url="http://oa.test/seeyon")
    # Fresh endpoint with zero prior tasks: new fill falls through cleanly, reopen reports not_found.
    scope = dict(
        subject="fresh-user", token="tok-1", host="openclaw", host_instance="openclaw-gateway",
        endpoint_key="telegram:*:999", pairing_protocol=None,
        registration={"registrationId": "reg-1", "acceptedLevel": "L3"},
    )
    fill_text = "把我在 2026 年 8 月 30 日的 OA 已办和已发填成 1 小时工作日志，先给我填写卡核对，不提交。"
    assert telegram_original(service, text=fill_text, **scope) == {"status": "new"}
    assert telegram_original(service, text="请找回我的 2026 年 8 月 30 日工作日志填写卡。", **scope) == {"status": "not_found"}

    # Revoked endpoint MUST still fail closed with PermissionError.
    ep, _ = service.tasks.ensure_endpoint(
        user_subject="fresh-user", token_id="tok-1", agent_host="openclaw",
        endpoint_key="telegram:*:999", client_type="telegram", external_subject="999",
        account_id="default", conversation_ref="agent:main:telegram:direct:999", route={"to": "999"},
    )
    with service.tasks._connect() as db:
        db.execute("UPDATE client_endpoints SET state='revoked' WHERE endpoint_id=?", (ep["endpoint_id"],))
    with pytest.raises(PermissionError):
        telegram_original(service, text=fill_text, **scope)


def test_plan_details_respects_custom_max_concurrent_two():
    async def exercise():
        details = PlanDetails(max_concurrent=2)
        active = 0
        peak = 0
        gate = asyncio.Event()
        two_started = asyncio.Event()

        class DummySkill:
            binding = "b1"
            pending = False
            lock = asyncio.Lock()

            def permits(self, name):
                return name == "agentbridge_task_plan_catalog"

            async def task(self):
                return {"meta": "ok"}

            class session:
                @staticmethod
                async def call_tool(name, arguments, meta):
                    nonlocal active, peak
                    active += 1
                    peak = max(peak, active)
                    if active == 2:
                        two_started.set()
                    try:
                        await gate.wait()
                        return arguments["name"]
                    finally:
                        active -= 1

        skill = DummySkill()
        rev = "sha256:" + "a" * 64
        tasks = [
            asyncio.create_task(details.read(skill, {"view": "detail", "kind": "capability", "name": f"c{i}", "expected_revision": rev}))
            for i in range(5)
        ]
        await asyncio.wait_for(two_started.wait(), 1)
        assert peak == 2
        gate.set()
        res = await asyncio.gather(*tasks)
        assert res == [f"c{i}" for i in range(5)]
        assert peak == 2

    asyncio.run(exercise())


def test_oa_work_log_skill_version_upgrades_cleanly_over_existing_1_1_3_db(tmp_path):
    import sqlite3
    from agentbridge.core.business_skills import SkillRegistry, SkillStore

    db_path = tmp_path / "agentbridge.db"
    registry = SkillRegistry()
    current = registry.get("oa-work-log")
    assert current["manifest"]["version"] == "1.1.4"
    assert "requiresSectionedDetail=true" in current["resources"]["SKILL.md"]
    assert "section=input/output/planning" in current["resources"]["SKILL.md"]

    # Seed an existing DB with the pre-upgrade 1.1.3 content hash as present on production.
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            """CREATE TABLE skill_versions (
                skill_id TEXT NOT NULL, version TEXT NOT NULL, content_hash TEXT NOT NULL,
                payload_json TEXT NOT NULL, PRIMARY KEY(skill_id, version))"""
        )
        conn.execute(
            "INSERT INTO skill_versions VALUES (?, ?, ?, ?)",
            ("oa-work-log", "1.1.3", "6bc8db6d28660000000000000000000000000000000000000000000000000000", "{}"),
        )

    store = SkillStore(db_path, registry=registry)
    assert store.current("oa-work-log")["manifest"]["version"] == "1.1.4"
    with sqlite3.connect(db_path) as conn:
        rows = dict(conn.execute("SELECT version, content_hash FROM skill_versions WHERE skill_id='oa-work-log'").fetchall())
    assert "1.1.3" in rows
    assert rows["1.1.4"] == current["content_hash"]


def test_reconcile_backoff_skips_terminal_phases_backs_off_unknown_and_keeps_waiting(tmp_path, monkeypatch):
    import sqlite3
    from nanobot_agentbridge import recovery

    now = [100.0]
    backoff = recovery.ReconcileBackoff(base_seconds=16.0, max_seconds=600.0, clock=lambda: now[0])

    # Terminal non-reconcilable phases are always skipped immediately.
    for phase in ("expired", "canceled", "failed", "closed"):
        assert backoff.is_due("run-term", phase) is False

    # Waiting phase is never backed off.
    assert backoff.is_due("run-wait", "waiting") is True
    backoff.record_attempt("run-wait", "waiting")
    assert backoff.is_due("run-wait", "waiting") is True

    # Unresolved non-waiting phases back off exponentially 16 -> 32 -> ... -> 600.
    assert backoff.is_due("run-unk", "starting") is True
    backoff.record_attempt("run-unk", "starting")
    assert backoff.is_due("run-unk", "starting") is False
    now[0] += 15.9
    assert backoff.is_due("run-unk", "starting") is False
    now[0] += 0.2
    assert backoff.is_due("run-unk", "starting") is True

    backoff.record_attempt("run-unk", "starting")
    now[0] += 31.0
    assert backoff.is_due("run-unk", "starting") is False
    now[0] += 2.0
    assert backoff.is_due("run-unk", "starting") is True

    # Phase transition immediately resets backoff (e.g. starting -> verified).
    backoff.record_attempt("run-unk", "starting")
    assert backoff.is_due("run-unk", "starting") is False
    assert backoff.is_due("run-unk", "verified") is True

    # Pruning removes runs no longer present.
    backoff.record_attempt("run-stale", "unknown")
    backoff.prune({"run-unk"})
    assert "run-stale" not in backoff._state

    # End-to-end recover() loop check with SQLite coordinated table.
    user_dir = tmp_path / "user"
    user_dir.mkdir()
    with sqlite3.connect(user_dir / "coordinated-private.sqlite3") as db:
        db.execute("CREATE TABLE coordinated(run TEXT, endpoint TEXT, central_task TEXT, phase TEXT)")
        db.executemany(
            "INSERT INTO coordinated VALUES(?,?,?,?)",
            [
                ("run-exp", "ep-1", "task-exp", "expired"),
                ("run-unk", "ep-1", "task-unk", "starting"),
                ("run-wait", "ep-1", "task-wait", "waiting"),
            ],
        )

    record = {
        "user_subject": "u1",
        "endpoint_id": "ep-1",
        "endpoint_key": "workspace:nb:u1",
        "session_key": "s1",
    }
    reconciled = []

    async def fake_reconcile(host, rec, run, task, phase):
        reconciled.append((run, phase))

    sleeps = 0
    real_sleep = asyncio.sleep

    async def fake_sleep(_seconds):
        nonlocal sleeps
        sleeps += 1
        await real_sleep(0)
        if sleeps >= 2:
            raise asyncio.CancelledError()

    monkeypatch.setattr(recovery, "reconcile", fake_reconcile)
    monkeypatch.setattr(recovery.asyncio, "sleep", fake_sleep)

    host = SimpleNamespace(
        bindings={"k": record},
        telegram_routes=SimpleNamespace(known={}),
        commands=SimpleNamespace(recover_queries=lambda _r: None),
        worker_payload=lambda _r, _run: {"userDir": str(user_dir)},
        runs=SimpleNamespace(snapshot=lambda run, **kw: {"state": "unknown"}),
    )

    try:
        asyncio.run(recovery.recover(host))
    except asyncio.CancelledError:
        pass

    # Iteration 1 spawns run-unk and run-wait (never run-exp); iteration 2 backs off run-unk while keeping run-wait.
    assert reconciled.count(("run-exp", "expired")) == 0
    assert reconciled.count(("run-unk", "starting")) == 1
    assert reconciled.count(("run-wait", "waiting")) == 2

    # Verify Pi Coordinator.recover() enforces the same skip + backoff rules.
    from pi_agentbridge.coordinator import Coordinator

    reconciled.clear()
    sleeps = 0
    pi_db = sqlite3.connect(":memory:")
    binding_json = __import__("json").dumps(["u1", "ep-1", "workspace:pi:u1", "s1"])
    pi_db.execute("CREATE TABLE runs(id TEXT, binding TEXT, state TEXT)")
    pi_db.execute("INSERT INTO runs VALUES('run-exp', ?, 'unknown')", (binding_json,))
    pi_host = SimpleNamespace(
        ledger=SimpleNamespace(
            db=pi_db,
            snapshot=lambda run, **kw: {"binding": binding_json, "state": "unknown"},
        ),
        bindings={("u1", "ep-1", "workspace:pi:u1", "s1"): record},
        telegram=SimpleNamespace(),
        commands=SimpleNamespace(recover_queries=lambda _r: None),
        user_directory=lambda _r: user_dir,
    )
    coord = object.__new__(Coordinator)
    coord.host = pi_host
    coord.monitors = {}
    try:
        asyncio.run(coord.recover())
    except asyncio.CancelledError:
        pass
    finally:
        pi_db.close()

    assert reconciled.count(("run-exp", "expired")) == 0
    assert reconciled.count(("run-unk", "starting")) == 1
    assert reconciled.count(("run-wait", "waiting")) == 2
