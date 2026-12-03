"""Real NanoBot SDK with loopback model and synthetic central receipts; no downstream access."""
import asyncio
import json
from pathlib import Path
import sys
import tempfile
import threading
from types import SimpleNamespace
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT), str(ROOT / "integrations/nanobot-agentbridge")]

from mcp import types
from nanobot.config.loader import set_config_path
from nanobot.config.schema import Config
from nanobot_agentbridge.runtime import Conversation, run_readonly
from nanobot_agentbridge.skill_scope import SkillRun
from tests.support.nanobot_sdk_probe import model_server

AUTHORING = "agentbridge_skill_authoring"
CATALOG = "agentbridge_task_plan_catalog"
GET = "agentbridge_skill_get"
PLAN = "agentbridge_task_plan_prepare"


def receipt(data):
    return types.CallToolResult(content=[types.TextContent(type="text", text=json.dumps(data, ensure_ascii=False))],
                                structuredContent=data)


class Central:
    def __init__(self, case):
        self.case = case
        self.calls = []
        names = {AUTHORING, CATALOG, GET, PLAN, "agentbridge_skill_catalog", "agentbridge_server_profile",
                 "oa_workflow_pending_list", "taihua_work_log_create_prepare"}
        catalog = json.loads((ROOT / "integrations/openclaw-agentbridge/lib/agentbridge-tools.json").read_text())
        self.tools = [types.Tool.model_validate(t) for t in catalog["tools"] if t["name"] in names]
        self.plan = {"planId": "original-plan", "taskId": "original-task", "state": "succeeded", "steps": [],
                     "resultProjection": {"schemaVersion": "agentbridge.plan-result-projection.v1", "kind": "private_draft",
                         "visibility": "user_private", "result": {"draft": "合成原草稿，尚未提交。", "included_count": 1}}}

    async def list_tools(self, cursor=None):
        return types.ListToolsResult(tools=self.tools)

    async def call_tool(self, name, arguments, **kwargs):
        self.calls.append(name)
        if name == "agentbridge_skill_catalog":
            return receipt({"items": [{"id": "oa-work-log", "name": "合成日志助手", "version": "1.1.2",
                "selection": {"use_when": "工作日志"}, "profiles": {"preview": {"available": True}}}]})
        if name == GET:
            if self.case == "unknown":
                raise TimeoutError("synthetic lost first receipt")
            mode = "fill" if self.case == "fill" else "preview"
            capabilities = ["oa.workflow.pending.list"] + (["taihua.work_log.create.prepare"] if mode == "fill" else [])
            return receipt({"status": "succeeded", "skill_id": "oa-work-log", "version": "1.1.2", "profile": mode,
                            "binding_id": "original-binding", "settings": {}, "content": "合成主说明及必读依据",
                            "loaded_resources": ["SKILL.md", "references/required.md"],
                            "optional_resources": ["references/optional.md"],
                            "execution": {"capabilities": capabilities, "effects": ["read", "controlled_write"] if mode == "fill" else ["read"], "allow_batch": False}})
        if name == CATALOG:
            return receipt({"catalogRevision": "synthetic", "transforms": ["synthetic.draft"]})
        if name == AUTHORING:
            assert kwargs["meta"]["agentbridge/skill"]["bindingId"] == "original-binding"
            assert arguments == {"action": "resource", "data": {"binding_id": "original-binding", "path": "references/optional.md"}}
            return receipt({"binding_id": "original-binding", "version": "1.1.2", "path": "references/optional.md", "content": "合成可选依据"})
        if name in {PLAN, "agentbridge_task_plan_get"}:
            assert kwargs["meta"]["io.agentbridge/task"]["taskId"] == "original-task"
            return receipt({"plan": self.plan})
        raise AssertionError("Unexpected synthetic central call: " + name)


class Model:
    def __init__(self, case):
        self.case, self.failures = case, []

    def reply(self, data):
        names = {tool["function"]["name"].removeprefix("mcp_ab_") for tool in data["tools"]}
        assert names <= {AUTHORING, CATALOG, GET, PLAN, "agentbridge_skill_catalog", "agentbridge_server_profile",
                         "oa_workflow_pending_list", "taihua_work_log_create_prepare"}
        results = [m for m in data["messages"] if m["role"] == "tool"]
        if not results:
            name, args = GET, {"skill_id": "oa-work-log", "profile": "fill" if self.case == "fill" else "preview", "expected_version": "1.1.2"}
        elif self.case == "unknown":
            assert "SKILL_LOAD_UNCONFIRMED" in str(results[-1]["content"])
            assert PLAN not in names and "oa_workflow_pending_list" not in names
            return "首次加载尚未核对，已停止。", None
        elif self.case == "fill":
            assert "taihua_work_log_create_prepare" in names and "oa_leave_prepare" not in names
            return "已生成填写卡，请核对。", None
        elif len(results) == 1:
            assert "合成主说明及必读依据" in str(results[-1]["content"])
            assert CATALOG in names and "taihua_work_log_create_prepare" not in names
            name, args = CATALOG, {}
        elif len(results) == 2:
            name, args = AUTHORING, {"action": "resource", "data": {"binding_id": "original-binding", "path": "references/optional.md"}}
        elif len(results) == 3:
            assert "合成可选依据" in str(results[-1]["content"]) and PLAN in names
            name, args = PLAN, {"goal": "合成预览", "steps": [{"kind": "transform", "stepKey": "draft", "transformName": "synthetic.draft"}]}
        else:
            assert "合成原草稿，尚未提交。" in str(results[-1]["content"])
            return "自行改写后的草稿。", None
        assert name in names
        return None, {"id": uuid4().hex, "type": "function", "function": {"name": "mcp_ab_" + name, "arguments": json.dumps(args)}}


async def run(case, root):
    session = Central(case); model = Model(case); server = model_server(model)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    root.mkdir(); config_path = root / "config.json"; set_config_path(config_path)
    config = Config.model_validate({"agents": {"defaults": {"workspace": str(root / "workspace"), "model": "synthetic", "provider": "custom", "maxToolIterations": 8}},
        "providers": {"custom": {"apiBase": f"http://127.0.0.1:{server.server_port}/v1", "apiKey": "synthetic"}}})
    config.bind_source_path(config_path); config.tools.restrict_to_workspace = True
    async def get():
        return {"io.agentbridge/task": {"taskId": "original-task", "coordinatorLeaseVersion": "1"}}
    async def finish():
        return None
    visible = []
    async def emit(delta):
        visible.append(delta)
    context = SimpleNamespace(get=get, session=session, observe_read=lambda *_: None, finish_confirmed_read=finish, delegated=False)
    request = {"runId": "run-" + case, "userDir": str(root), "controlledPrepares": {
        "taihua_work_log_create_prepare": {"prepareCapability": "taihua.work_log.create.prepare", "commitCapability": "taihua.work_log.create"}}}
    try:
        answer = await run_readonly(config, session, Conversation("synthetic-owner", "synthetic-endpoint", case),
            "使用工作日志助手处理合成材料。", emit, coordinator_tool=(request, context),
            skill_run=SkillRun(session, get), business_context=get, allowed_tools=[t.name for t in session.tools])
        assert not model.failures
        if case == "unknown":
            assert session.calls == ["agentbridge_skill_catalog", GET] and "停止" in answer
        elif case == "preview":
            assert session.calls == ["agentbridge_skill_catalog", GET, CATALOG, AUTHORING, PLAN, "agentbridge_task_plan_get"]
            assert answer == "合成原草稿，尚未提交。"
            assert "自行改写" not in "".join(visible)
        else:
            assert session.calls == ["agentbridge_skill_catalog", GET]
            assert "尚未确认" in answer and "已生成填写卡，请核对" not in "".join(visible)
        return {"case": case, "real_sdk": True, "central": "synthetic", "calls": session.calls, "passed": True}
    finally:
        server.shutdown(); server.server_close()


if __name__ == "__main__":
    with tempfile.TemporaryDirectory(prefix="bound-skill-sdk-") as directory:
        for case in ("preview", "fill", "unknown"):
            print(json.dumps(asyncio.run(run(case, Path(directory) / case))), flush=True)
