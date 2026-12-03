"""Only an exact pre-create rejection releases an admission; uncertainty never replays."""
import asyncio
from copy import deepcopy
import hashlib
import json
from pathlib import Path
import sqlite3
import sys
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from mcp.types import CallToolResult, TextContent

ROOT = Path(__file__).resolve().parents[1]
for package in ("nanobot-agentbridge", "pi-agentbridge", "reference-host"):
    sys.path.insert(0, str(ROOT / "integrations" / package))
from agentbridge.core.plan_admission import admission_rejection, rejected_admission
from agentbridge.core.task_plan_validation import PlanValidationError
from nanobot_agentbridge.plan_submission import PlanSubmission
from reference_host.bound_plans import begin_write_plan
from tests import test_central_mcp as transport

ERROR = {"code": "PLAN_ARGUMENT_SCHEMA_INVALID", "message": "步骤参数不属于目录合同。", "stepKey": "draft"}


def response(data, **kw):
    return CallToolResult(content=[TextContent(type="text", text=json.dumps(data))], structuredContent=data, **kw)


@pytest.mark.parametrize("host", ["nanobot", "pi"])
@pytest.mark.parametrize("failure", ["definite", "timeout", "text_error", "unknown", "foreign_task", "foreign_key", "has_plan", "private"])
def test_plan_retry_requires_exact_unaccepted_receipt(tmp_path, host, failure):
    async def check():
        calls = []
        good = {"taskId": "task-original", "planId": "plan-original", "state": "succeeded", "steps": []}
        rejection = rejected_admission("task-original", host + ":run", ERROR)
        if failure == "foreign_task": rejection["admission"]["taskId"] = "other"
        if failure == "foreign_key": rejection["admission"]["idempotencyKey"] = "other"
        if failure == "has_plan": rejection["plan"] = good
        if failure == "unknown": rejection = {"status": "unknown"}
        class Session:
            async def call_tool(self, name, params, **kw):
                calls.append(name)
                if len(calls) == 1:
                    if failure == "timeout": raise TimeoutError("lost receipt")
                    return response(rejection, **({"isError": True} if failure == "text_error" else
                        {"_meta": {"private": "not-a-public-rejection"}} if failure == "private" else {}))
                return response({"plan": good})
        async def context(): return {"io.agentbridge/task": {"taskId": "task-original"}}
        task = SimpleNamespace(session=Session(), get=context, delegated=False)
        tool = PlanSubmission({"runId": "run", "userDir": str(tmp_path)}, task,
            SimpleNamespace(inputSchema={"properties": {"goal": {}, "steps": {}}}), None, set(), host_type=host, govern=None)
        first = await tool.execute(goal="invalid", steps=[{"kind": "transform", "transformName": "draft"}])
        corrected = {"goal": "corrected", "steps": [{"kind": "transform", "transformName": "draft"}]}
        second = await tool.execute(**corrected)
        if failure == "definite":
            assert json.loads(first)["retryAllowed"] is True
            assert json.loads(second)["计划状态"] == "succeeded"
            assert calls.count("agentbridge_task_plan_prepare") == 2
            await tool.execute(**corrected)
            assert calls.count("agentbridge_task_plan_prepare") == 2
        elif failure == "has_plan":
            assert json.loads(first)["计划状态"] == "succeeded" and "已登记其他计划" in second
            assert calls == ["agentbridge_task_plan_prepare", "agentbridge_task_plan_get"]
        else:
            assert "待核对" in first and "已登记其他计划" in second
            assert calls == ["agentbridge_task_plan_prepare"]
    asyncio.run(check())


def test_corrected_admission_cannot_reuse_prior_rejection_as_final_receipt(tmp_path):
    async def check():
        calls = 0
        class Session:
            async def call_tool(self, *args, **kw):
                nonlocal calls
                calls += 1
                if calls == 1:
                    return response(rejected_admission("task-original", "pi:run", ERROR))
                raise TimeoutError("corrected receipt lost")
        async def context(): return {"io.agentbridge/task": {"taskId": "task-original"}}
        task = SimpleNamespace(session=Session(), get=context, delegated=False)
        scope = SimpleNamespace(selection=("oa-work-log", "preview", "version", None), binding="original", capabilities=set(),
            permits=lambda _: True, work_log_profile="preview", work_log_receipt=None)
        tool = PlanSubmission({"runId": "run", "userDir": str(tmp_path)}, task,
            SimpleNamespace(inputSchema={"properties": {"goal": {}, "steps": {}}}), scope, set(), host_type="pi", govern=None)
        assert json.loads(await tool.execute(goal="invalid", steps=[{"kind": "transform"}]))["retryAllowed"]
        assert scope.work_log_receipt
        assert "待核对" in await tool.execute(goal="corrected", steps=[{"kind": "transform"}])
        assert scope.work_log_receipt is None
        await tool.execute(goal="corrected", steps=[{"kind": "transform"}])
        assert calls == 2
    asyncio.run(check())


@pytest.mark.parametrize("existing,late_error", [(False, False), (True, False), (False, True)])
def test_mcp_admission_only_certifies_prevalidation_without_any_original_plan(existing, late_error):
    with transport.CentralMcpFixture() as (service, _store, token, client):
        error = PlanValidationError(**{"code": ERROR["code"], "message": ERROR["message"], "step_key": "draft"})
        if late_error:
            service.task_plan_required_scopes.return_value = frozenset()
            service.prepare_task_plan.side_effect = error
        else:
            service.task_plan_required_scopes.side_effect = error
        service.task_plans.get_for_task.return_value = {"plan_id": "already-accepted"} if existing else None
        raw = transport.CentralMcpTests._request(client, "tools/call", request_id=703, token=token, params={
            "name": "agentbridge_task_plan_prepare", "arguments": {"goal": "synthetic", "steps": [
                {"stepKey": "draft", "kind": "transform", "transformName": "missing.synthetic"}], "idempotency_key": "pi:run"},
            "_meta": {"io.agentbridge/host-context": {"version": "1", "agentHost": "openclaw", "hostInstanceId": "openclaw-gateway", "hostVersion": "0.4.65"},
                      "io.agentbridge/task": {"taskId": "task-original-12345678", "coordinatorLeaseVersion": "1"}}}).json()["result"]
        service.task_plan_required_scopes.assert_called_once()
        if existing or late_error:
            assert raw["isError"] and not raw.get("structuredContent")
        else:
            assert not raw["isError"], raw
            assert admission_rejection(raw["structuredContent"], task_id="task-original-12345678", idempotency_key="pi:run")
        if not late_error: service.prepare_task_plan.assert_not_called()


@pytest.mark.parametrize("kind", ["definite", "timeout", "foreign_key", "private", "empty", "journal_changed"])
def test_sidecar_releases_only_matching_empty_admission(tmp_path, kind):
    async def check():
        proposal = {"goal": "synthetic", "steps": [{"kind": "capability", "capabilityName": "taihua.work_log.create.prepare"}]}
        digest = hashlib.sha256(json.dumps(proposal, sort_keys=True, ensure_ascii=False).encode()).hexdigest()
        with sqlite3.connect(tmp_path / "plans.sqlite3") as db:
            db.execute("CREATE TABLE plans(run TEXT PRIMARY KEY,task TEXT,digest TEXT,plan TEXT)")
            db.execute("INSERT INTO plans VALUES('run','task-original',?,NULL)", (digest,))
        with sqlite3.connect(tmp_path / "journal.sqlite3") as journal:
            journal.executescript("CREATE TABLE write_plan_scope(run TEXT PRIMARY KEY,plan TEXT); CREATE TABLE write_scope(run TEXT PRIMARY KEY,argument_digest TEXT); CREATE TABLE coordinated(run TEXT PRIMARY KEY,endpoint TEXT,central_task TEXT,local_task TEXT,interaction TEXT,phase TEXT);")
            journal.execute("INSERT INTO coordinated VALUES('run','ep','task-original','local',NULL,?)", ("waiting" if kind == "journal_changed" else "starting",))
            journal.execute("INSERT INTO write_scope VALUES('run',?)", (digest,))
            journal.commit()
            data = rejected_admission("task-original", "pi:run", ERROR)
            if kind == "foreign_key": data["admission"]["idempotencyKey"] = "other"
            if kind == "empty": data = {}
            async def call(*args, **kw):
                if kind == "timeout": raise TimeoutError()
                return SimpleNamespace(payload=lambda: data, is_error=False, private_meta={"private": 1} if kind == "private" else {})
            async def renew(_): return {"version": 1}
            driver = SimpleNamespace(req={"runId": "run", "task": {"taskId": "task-original"}, "userDir": str(tmp_path),
                "endpoint": "ep", "tool": "taihua_work_log_create_prepare", "checkedSkillPin": None},
                implementation=SimpleNamespace(name="pi"), journal=journal, renew_coordinator_lease=renew,
                host_context=lambda: {}, client=lambda _: SimpleNamespace(call_tool=call), state=SimpleNamespace(finish_task=Mock()))
            governed = {"taihua_work_log_create_prepare": {"prepareCapability": "taihua.work_log.create.prepare"}}
            if kind == "definite":
                assert await begin_write_plan(driver, "local", proposal, governed) == data
                assert journal.execute("SELECT COUNT(*) FROM coordinated").fetchone()[0] == 0
                assert journal.execute("SELECT COUNT(*) FROM write_scope").fetchone()[0] == 0
                assert journal.execute("SELECT COUNT(*) FROM write_plan_scope").fetchone()[0] == 0
            else:
                with pytest.raises((RuntimeError, TimeoutError)):
                    await begin_write_plan(driver, "local", proposal, governed)
                assert journal.execute("SELECT COUNT(*) FROM coordinated").fetchone()[0] == 1
                assert journal.execute("SELECT COUNT(*) FROM write_scope").fetchone()[0] == 1
                assert journal.execute("SELECT COUNT(*) FROM write_plan_scope").fetchone()[0] == 1
                driver.state.finish_task.assert_not_called()
            # A lost sidecar reply cannot remove the adapter's nonreplay admission.
            with sqlite3.connect(tmp_path / "plans.sqlite3") as db:
                assert db.execute("SELECT plan FROM plans WHERE run='run'").fetchone() == (None,)
    asyncio.run(check())
