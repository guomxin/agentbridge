"""Bound host skills recover only definite rejections and deliver original scoped output."""
import asyncio
from copy import deepcopy
import json
from pathlib import Path
import sys
from types import SimpleNamespace

import pytest
from mcp.types import CallToolResult, TextContent

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "integrations/nanobot-agentbridge"))
sys.path.insert(0, str(ROOT / "integrations/pi-agentbridge"))
from nanobot_agentbridge.skill_scope import SkillRun
from nanobot_agentbridge.draft_actions import DraftActions, AUTHORING
from nanobot_agentbridge.plan_submission import PlanSubmission
from pi_agentbridge.central import CentralTools
from agentbridge.core.business_skills import skill_bundle
from agentbridge.core.skill_execution import effective_skill_execution
from tests.support.adapter_versions import PI_ADAPTER_VERSION


def reply(value, **kwargs):
    return CallToolResult(content=[TextContent(type="text", text=json.dumps(value, ensure_ascii=False))],
                          structuredContent=value, **kwargs)


def bundle(profile="preview"):
    folder = ROOT / "agentbridge/business_skills/oa-work-log"
    manifest = json.loads((folder / "manifest.json").read_text())
    manifest["resources"] = ["references/required.md", "references/optional.md"]
    manifest["required_resources"][profile] = ["references/required.md"]
    snapshot = {"manifest": manifest, "resources": {"SKILL.md": (folder / "SKILL.md").read_text(),
                "references/required.md": "合成必读依据", "references/optional.md": "合成可选依据"}}
    binding = {"snapshot": snapshot, "profile": profile, "settings": {"source_id": ""}}
    return {"status": "succeeded", "skill_id": "oa-work-log", "version": manifest["version"],
            "profile": profile, "binding_id": "binding-owner-original", "settings": binding["settings"],
            "execution": effective_skill_execution(binding), **skill_bundle(binding)}


class Session:
    def __init__(self, payload=None):
        self.payload = payload or bundle()
        self.calls = []
        self.failure = None

    async def call_tool(self, name, arguments, **kwargs):
        self.calls.append((name, deepcopy(arguments), deepcopy(kwargs)))
        if self.failure:
            failure, self.failure = self.failure, None
            if isinstance(failure, BaseException):
                raise failure
            return reply(failure)
        if name == AUTHORING:
            return reply({"binding_id": self.payload["binding_id"], "version": self.payload["version"],
                          "path": arguments["data"]["path"], "content": "合成可选依据"})
        if name == "agentbridge_task_plan_catalog":
            return reply({"catalogRevision": "synthetic", "capabilities": [], "transforms": ["oa.history.work_log"]})
        return reply(self.payload)


async def task():
    return {"io.agentbridge/host-context": {"version": "1", "agentHost": "pi", "hostInstanceId": "pi-test", "hostVersion": PI_ADAPTER_VERSION},
            "io.agentbridge/task": {"taskId": "original-task", "coordinatorLeaseVersion": "1"}}


async def load(scope, profile="preview", **updates):
    return await scope.call("agentbridge_skill_get", {"skill_id": "oa-work-log", "profile": profile,
                           "expected_version": bundle(profile)["version"], **updates})


@pytest.mark.parametrize("profile", ["preview", "fill"])
@pytest.mark.parametrize("host", ["nanobot", "pi"])
def test_bound_resources_catalog_and_original_write_scope(profile, host):
    async def check():
        session = Session(bundle(profile)); scope = SkillRun(session, task)
        loaded = (await load(scope, profile)).structuredContent
        assert "合成必读依据" in loaded["content"] and "合成可选依据" not in loaded["content"]
        assert loaded["optional_resources"] == ["references/optional.md"]
        assert loaded["binding_id"] == scope.binding
        assert scope.permits("agentbridge_task_plan_catalog")
        assert (await scope.call("agentbridge_task_plan_catalog", {})).structuredContent["transforms"]
        assert session.calls[-1][2]["meta"] == await task()
        for safe_read in ("agentbridge_skill_catalog", "agentbridge_server_profile"):
            await scope.call(safe_read, {})
            assert session.calls[-1][2]["meta"] == await task()
        action = DraftActions({}, None, scope, complete=None, error=str, host_type=host, allow_drafts=False)
        data = {"binding_id": scope.binding, "path": "references/optional.md"}
        assert json.loads(await action.execute(action="resource", data=data))["content"] == "合成可选依据"
        assert session.calls[-1][2]["meta"]["agentbridge/skill"]["bindingId"] == scope.binding
        before = len(session.calls)
        for invalid in ({**data, "binding_id": "another-owner"}, {**data, "path": "../secret"},
                        {**data, "path": "references/required.md"}):
            assert "不属于" in await action.execute(action="resource", data=invalid)
        assert "未开放" in await action.execute(action="save", data={"proposal": {}})
        assert len(session.calls) == before
        pin = scope.private_prepare_scope("taihua.work_log.create.prepare")
        assert bool(pin) == (profile == "fill")
        assert not scope.private_prepare_scope("oa.leave.prepare")
        assert (await load(scope, "fill" if profile == "preview" else "preview")).isError
        assert scope.selection[1] == profile
    asyncio.run(check())


@pytest.mark.parametrize("code", ["SKILL_VERSION_CHANGED", "SKILL_DEPENDENCY_UNAVAILABLE"])
def test_definite_first_rejection_can_be_corrected(code):
    async def check():
        session = Session(); scope = SkillRun(session, task)
        session.failure = {"status": "rejected", "error": {"code": code, "message": "never copy arbitrary diagnostics"}}
        first = await load(scope, expected_version="old", source_id="wrong")
        assert first.structuredContent["error"]["code"] == code
        assert "arbitrary" not in first.content[0].text
        assert scope.selection is None and not scope.pending
        assert (await load(scope, source_id="corrected")).structuredContent["status"] == "succeeded"
        assert len(session.calls) == 2
    asyncio.run(check())


@pytest.mark.parametrize("failure", [TimeoutError("private diagnostic"), {"status": "unknown"}, {"status": "succeeded"},
    {**bundle(), "execution": {"effects": [{}]}}, {"status": "rejected", "error": ["malformed"]}])
def test_unknown_first_load_blocks_further_loads_and_business(failure):
    async def check():
        session = Session(); scope = SkillRun(session, task); session.failure = failure
        assert (await load(scope)).structuredContent["error"]["code"] == "SKILL_LOAD_UNCONFIRMED"
        assert (await load(scope, expected_version="new")).structuredContent["status"] == "unconfirmed"
        assert (await scope.call("oa_workflow_pending_list", {})).isError
        assert not scope.private_prepare_scope("taihua.work_log.create.prepare")
        assert len(session.calls) == 1 and scope.pending and not scope.binding
        assert (await scope.call("agentbridge_skill_catalog", {})).structuredContent
    asyncio.run(check())


def test_successful_binding_survives_read_rejection_and_fixed_source_cannot_change():
    async def check():
        payload = bundle(); payload["settings"]["source_id"] = "original-source"
        payload["execution"]["capabilities"] = ["database.logs.query"]
        session = Session(payload); scope = SkillRun(session, task)
        await load(scope, source_id="original-source")
        session.failure = {"status": "rejected", "error": {"code": "SKILL_VERSION_CHANGED"}}
        await load(scope, source_id="original-source")
        assert scope.binding == payload["binding_id"] and not scope.pending
        before = len(session.calls)
        assert (await scope.call("database_execute", {"source_id": "other", "capability": "database.logs.query"})).isError
        assert (await load(scope, source_id="other")).isError
        assert len(session.calls) == before
        await load(scope, source_id="original-source")
        assert session.calls[-1][2]["meta"]["agentbridge/skill"]["bindingId"] == scope.binding
    asyncio.run(check())


def test_pi_resource_does_not_enter_draft_only_mode():
    async def check():
        session = Session(); scope = SkillRun(session, task); await load(scope)
        central = CentralTools(session, {}, {AUTHORING: {}, "agentbridge_task_plan_catalog": {}}, "L3", "owner", contextual_reads=set())
        central.skill = scope
        central.private_tools[AUTHORING] = DraftActions({}, None, scope, complete=None, error=str, host_type="pi", allow_drafts=False)
        value = await central.call(AUTHORING, {"action": "resource", "data": {
            "binding_id": scope.binding, "path": "references/optional.md"}})
        assert json.loads(value)["content"] == "合成可选依据"
        assert "未开放" in await central.call(AUTHORING, {"action": "save", "data": {"proposal": {}}})
        assert not central.authoring and "agentbridge_task_plan_catalog" in central.visible_tools()
        assert json.loads(await central.call("agentbridge_task_plan_catalog", {}))["transforms"]
    asyncio.run(check())


@pytest.mark.parametrize("changed", [{"binding_id": "other-owner"}, {"version": "other-version"}, {"path": "references/other.md"}])
def test_resource_receipt_must_match_original_binding_version_and_path(changed):
    async def check():
        class WrongResource(Session):
            async def call_tool(self, name, arguments, **kwargs):
                if name == AUTHORING:
                    return reply({"binding_id": "binding-owner-original", "version": bundle()["version"],
                                  "path": "references/optional.md", "content": "do-not-deliver", **changed})
                return await super().call_tool(name, arguments, **kwargs)
        scope = SkillRun(WrongResource(), task); await load(scope)
        action = DraftActions({}, None, scope, complete=None, error=str, host_type="pi", allow_drafts=False)
        out = await action.execute(action="resource", data={"binding_id": scope.binding, "path": "references/optional.md"})
        assert "do-not-deliver" not in out and "未确认" in out
    asyncio.run(check())


@pytest.mark.parametrize("host", ["nanobot", "pi"])
@pytest.mark.parametrize("private_meta", [False, True])
def test_original_completed_private_draft_is_delivered_without_raw_envelopes(tmp_path, host, private_meta):
    async def check():
        plan = {"taskId": "original-task", "planId": "original-plan", "state": "succeeded", "steps": [],
                "resultProjection": {"schemaVersion": "agentbridge.plan-result-projection.v1", "visibility": "user_private",
                    "kind": "private_draft", "result": {"draft": "合成原草稿，尚未提交。", "included_count": 2,
                    "source_incomplete": False, "presentation": {"url": "private-do-not-copy"}}}}
        class Plans:
            async def call_tool(self, name, args, **kw):
                assert kw["meta"]["io.agentbridge/task"]["taskId"] == "original-task"
                if name.endswith("_get"):
                    assert args == {"plan_id": "original-plan"}
                return reply({"plan": plan}, **({"_meta": {"io.agentbridge/interaction": {"secret": "withheld"}}} if private_meta else {}))
        context = SimpleNamespace(session=Plans(), get=task, delegated=False)
        definition = SimpleNamespace(inputSchema={"properties": {"goal": {}, "steps": {}}})
        submission = PlanSubmission({"runId": "original-run", "userDir": str(tmp_path)}, context,
                                    definition, None, set(), host_type=host, govern=None)
        out = json.loads(await submission.execute(goal="合成预览", steps=[{"kind": "transform", "transformName": "synthetic"}]))
        assert out["计划状态"] == "succeeded"
        assert ("result" in out) is not private_meta
        if not private_meta:
            assert out["result"]["draft"] == plan["resultProjection"]["result"]["draft"]
        assert "private-do-not-copy" not in json.dumps(out) and "withheld" not in json.dumps(out)
    asyncio.run(check())
