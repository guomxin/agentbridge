"""Unit tests for NanoBot credential wait timeout decoupling and L3 OA task_meta binding."""

from __future__ import annotations

import asyncio
import importlib
from pathlib import Path
import sys
from types import ModuleType, SimpleNamespace

from mcp import types
import pytest

ORIGIN = "https://bridge.example.test"
ADAPTER_ROOT = Path(__file__).resolve().parents[1] / "integrations" / "nanobot-agentbridge"


def _make_nanobot_stubs() -> dict[str, ModuleType]:
    class ToolResult(str):
        is_error: bool
        error_code: str | None

        def __new__(
            cls, content: str, *, is_error: bool = False, error_code: str | None = None
        ):
            obj = str.__new__(cls, content)
            obj.is_error = is_error
            obj.error_code = error_code
            return obj

        @classmethod
        def error(cls, content: str, *, error_code: str | None = None):
            return cls(content, is_error=True, error_code=error_code)

    class Tool:
        pass

    class ToolRegistry:
        def __init__(self) -> None:
            self._tools: dict[str, Tool] = {}

        def register(self, tool: Tool) -> None:
            self._tools[tool.name] = tool

        def get_definitions(self) -> list[dict]:
            return []

        @property
        def tool_names(self) -> list[str]:
            return list(self._tools.keys())

    class Nanobot:
        pass

    class AgentLoop:
        pass

    class Config:
        pass

    def set_config_path(_path) -> None:
        return None

    def make_provider(*_args, **_kwargs):
        return None

    root = ModuleType("nanobot")
    root.Nanobot = Nanobot
    agent = ModuleType("nanobot.agent")
    loop = ModuleType("nanobot.agent.loop")
    loop.AgentLoop = AgentLoop
    tools = ModuleType("nanobot.agent.tools")
    tools_base = ModuleType("nanobot.agent.tools.base")
    tools_base.Tool = Tool
    tools_base.ToolResult = ToolResult
    tools_registry = ModuleType("nanobot.agent.tools.registry")
    tools_registry.ToolRegistry = ToolRegistry
    config = ModuleType("nanobot.config")
    config_schema = ModuleType("nanobot.config.schema")
    config_schema.Config = Config
    config_loader = ModuleType("nanobot.config.loader")
    config_loader.set_config_path = set_config_path
    providers = ModuleType("nanobot.providers")
    providers_factory = ModuleType("nanobot.providers.factory")
    providers_factory.make_provider = make_provider

    return {
        "nanobot": root,
        "nanobot.agent": agent,
        "nanobot.agent.loop": loop,
        "nanobot.agent.tools": tools,
        "nanobot.agent.tools.base": tools_base,
        "nanobot.agent.tools.registry": tools_registry,
        "nanobot.config": config,
        "nanobot.config.schema": config_schema,
        "nanobot.config.loader": config_loader,
        "nanobot.providers": providers,
        "nanobot.providers.factory": providers_factory,
    }


@pytest.fixture
def nanobot_modules(monkeypatch):
    if str(ADAPTER_ROOT) not in sys.path:
        monkeypatch.syspath_prepend(str(ADAPTER_ROOT))

    stubbed = False
    before_modules = set(sys.modules)
    try:
        importlib.import_module("nanobot")
    except ModuleNotFoundError:
        stubbed = True
        for name, mod in _make_nanobot_stubs().items():
            monkeypatch.setitem(sys.modules, name, mod)

    cards = importlib.import_module("nanobot_agentbridge.cards")
    runtime = importlib.import_module("nanobot_agentbridge.runtime")
    yield SimpleNamespace(cards=cards, runtime=runtime)

    if stubbed:
        for name in list(sys.modules):
            if name not in before_modules and (
                name == "nanobot"
                or name.startswith("nanobot.")
                or name == "nanobot_agentbridge"
                or name.startswith("nanobot_agentbridge.")
            ):
                sys.modules.pop(name, None)


def _card(ident: str, *, task_id: str | None = None, state: str = "pending", resume=None) -> dict:
    payload = {
        "schemaVersion": "agentbridge.interaction.v1",
        "interactionId": ident,
        "type": "credential",
        "state": state,
        "taskId": task_id,
        "presentation": {
            "owner": "agentbridge",
            "modelMustNotCollectValues": True,
            "url": f"{ORIGIN}/auth/synthetic",
        },
    }
    if resume is not None:
        payload["resume"] = resume
    return payload


def _request(tmp_path: Path, run_id: str = "run-1") -> dict:
    return {
        "endpointKey": "telegram:8001:501",
        "endpoint": "ep-alice",
        "userDir": str(tmp_path),
        "runId": run_id,
        "trustedCardOrigins": [ORIGIN],
    }


def test_credential_wait_budget_calculations(nanobot_modules):
    budget = nanobot_modules.cards.credential_wait_budget

    assert budget(run_started=100.0, now=105.0, run_budget=300.0) == pytest.approx(210.0)
    assert budget(run_started=100.0, now=160.0, run_budget=300.0) == pytest.approx(180.0)
    assert budget(run_started=100.0, now=140.0, run_budget=250.0) == pytest.approx(150.0)
    assert budget(run_started=100.0, now=335.0, run_budget=300.0) == 0.0
    assert budget(run_started=100.0, now=450.0, run_budget=300.0) == 0.0


def test_wait_for_credential_timeout_closes_waiting_card(nanobot_modules, tmp_path):
    cards_mod = nanobot_modules.cards
    ident = "cred-timeout-000001"
    request = _request(tmp_path, run_id="run-timeout")

    class Session:
        async def call_tool(self, name, args, meta=None):
            if name == "agentbridge_host_interaction_present":
                return SimpleNamespace(
                    isError=False,
                    structuredContent={
                        "endpoint": {"endpointId": "ep-alice"},
                        "interaction": _card(ident),
                    },
                )
            if name == "agentbridge_interaction_get":
                await asyncio.sleep(0.03)
                return SimpleNamespace(
                    isError=False,
                    meta={cards_mod.PRIVATE_INTERACTION: _card(ident, state="pending")},
                    structuredContent={},
                )
            raise AssertionError(f"Unexpected tool call: {name}")

    outcome = asyncio.run(
        cards_mod.wait_for_credential(
            Session(), request, {}, _card(ident), timeout_seconds=0.05
        )
    )
    assert outcome == "timed_out"
    assert cards_mod.CredentialCards(tmp_path).waiting_card("run-timeout", "ep-alice") is None


def test_wait_for_credential_zero_budget_fails_fast_without_present(nanobot_modules, tmp_path):
    cards_mod = nanobot_modules.cards
    ident = "cred-zero-000000002"
    request = _request(tmp_path, run_id="run-zero")
    called = []

    class Session:
        async def call_tool(self, name, args, meta=None):
            called.append(name)
            raise AssertionError(f"Should not call MCP when zero wait budget: {name}")

    outcome = asyncio.run(
        cards_mod.wait_for_credential(
            Session(), request, {}, _card(ident), timeout_seconds=0.0
        )
    )
    assert outcome == "timed_out"
    assert called == []
    assert not (tmp_path / "card-references.sqlite3").exists()


def test_wait_for_credential_resumes_outside_wait_timeout(nanobot_modules, tmp_path):
    cards_mod = nanobot_modules.cards
    ident = "cred-resume-0000003"
    request = _request(tmp_path, run_id="run-resume")

    class Session:
        async def call_tool(self, name, args, meta=None):
            if name == "agentbridge_host_interaction_present":
                return SimpleNamespace(
                    isError=False,
                    structuredContent={
                        "endpoint": {"endpointId": "ep-alice"},
                        "interaction": _card(ident, task_id="task-123"),
                    },
                )
            if name == "agentbridge_interaction_get":
                return SimpleNamespace(
                    isError=False,
                    meta={
                        cards_mod.PRIVATE_INTERACTION: _card(
                            ident,
                            task_id="task-123",
                            state="completed",
                            resume={"ready": True},
                        )
                    },
                    structuredContent={},
                )
            if name == "agentbridge_interaction_resume":
                assert args["interaction_id"] == ident
                assert args["idempotency_key"] == f"nanobot:run-resume:{ident}"
                assert (meta or {}).get("io.agentbridge/session-ready-only") is True
                # Exceeds wait timeout (0.04s) to verify resume runs outside asyncio.timeout(wait_seconds).
                await asyncio.sleep(0.08)
                return SimpleNamespace(isError=False, structuredContent={"status": "succeeded"})
            raise AssertionError(f"Unexpected tool call: {name}")

    context = {"io.agentbridge/task": {"taskId": "task-123"}}
    outcome = asyncio.run(
        cards_mod.wait_for_credential(
            Session(), request, context, _card(ident, task_id="task-123"), timeout_seconds=0.04
        )
    )
    assert outcome == "completed"
    journal = cards_mod.CredentialCards(tmp_path)
    with journal.connect() as db:
        state = db.execute(
            "SELECT state FROM credentials WHERE run_id=?", ("run-resume",)
        ).fetchone()[0]
    assert state == "completed"


def test_wait_for_credential_expired_returns_closed(nanobot_modules, tmp_path):
    cards_mod = nanobot_modules.cards
    ident = "cred-expired-000004"
    request = _request(tmp_path, run_id="run-expired")

    class Session:
        async def call_tool(self, name, args, meta=None):
            if name == "agentbridge_host_interaction_present":
                return SimpleNamespace(
                    isError=False,
                    structuredContent={
                        "endpoint": {"endpointId": "ep-alice"},
                        "interaction": _card(ident),
                    },
                )
            if name == "agentbridge_interaction_get":
                expired = _card(ident, state="expired")
                return SimpleNamespace(
                    isError=False,
                    meta={cards_mod.PRIVATE_INTERACTION: expired},
                    structuredContent={},
                )
            raise AssertionError(f"Unexpected tool call: {name}")

    outcome = asyncio.run(
        cards_mod.wait_for_credential(
            Session(), request, {}, _card(ident), timeout_seconds=1.0
        )
    )
    assert outcome == "closed"
    assert cards_mod.CredentialCards(tmp_path).waiting_card("run-expired", "ep-alice") is None


def test_project_result_maps_timed_out_explicitly(nanobot_modules):
    runtime_mod = nanobot_modules.runtime
    binding = runtime_mod.Conversation("alice", "ep-alice", "chat-1")
    result = SimpleNamespace(
        isError=False,
        meta={runtime_mod.PRIVATE_INTERACTION: _card("cred-proj-000000005")},
        structuredContent={},
        content=[],
    )

    async def deliver_timed_out(_binding, _card):
        return "timed_out"

    async def deliver_closed(_binding, _card):
        return "closed"

    timed_out_text = asyncio.run(
        runtime_mod.project_result(
            result, binding, deliver_timed_out, frozenset({ORIGIN})
        )
    )
    assert timed_out_text == "凭证卡等待超时已关闭，本次未执行业务操作，请重新发起请求。"
    assert getattr(timed_out_text, "is_error", False) is True

    closed_text = asyncio.run(
        runtime_mod.project_result(
            result, binding, deliver_closed, frozenset({ORIGIN})
        )
    )
    assert closed_text == "凭证卡已关闭或过期。"
    assert getattr(closed_text, "is_error", False) is True


@pytest.mark.parametrize("delivery_outcome", ["completed", "timed_out"])
def test_l3_oa_credential_prerequisite_binds_task_meta(nanobot_modules, delivery_outcome):
    runtime_mod = nanobot_modules.runtime
    task_meta = {
        "io.agentbridge/host-context": {"agentHost": "nanobot"},
        "io.agentbridge/task": {
            "taskId": "task-oa-l3",
            "coordinatorLeaseVersion": "1",
            "endpointId": "ep-alice",
            "conversationRef": "chat-1",
            "hostRunId": "run-l3",
        },
    }
    calls = []
    deliveries = []
    login_card = _card("cred-oa-l3-00000006", task_id="task-oa-l3")

    class Session:
        async def call_tool(self, name, arguments=None, meta=None):
            calls.append((name, arguments, meta))
            if name == "oa_session_status":
                return SimpleNamespace(
                    isError=False,
                    meta={},
                    structuredContent={
                        "userSubject": "alice",
                        "systemId": "oa",
                        "status": "login_required",
                    },
                    content=[],
                )
            if name == "oa_session_login":
                return SimpleNamespace(
                    isError=False,
                    meta={runtime_mod.PRIVATE_INTERACTION: login_card},
                    structuredContent={},
                    content=[],
                )
            if name == "oa_workflow_pending_list":
                return SimpleNamespace(
                    isError=False,
                    meta={},
                    structuredContent={"status": "succeeded", "items": []},
                    content=[
                        types.TextContent(
                            type="text", text='{"status": "succeeded", "items": []}'
                        )
                    ],
                )
            raise AssertionError(f"Unexpected tool call: {name}")

    class ObservedTask:
        def __init__(self):
            self.observed = []

        def observe_read(self, name, receipt):
            self.observed.append((name, receipt))

    async def business_context():
        return task_meta

    async def deliver_private(target, card, *, task_meta=None):
        deliveries.append((target, card["interactionId"], task_meta))
        return delivery_outcome

    binding = runtime_mod.Conversation("alice", "ep-alice", "chat-1")
    read_task = ObservedTask()
    registry = runtime_mod.CentralTools(
        business_context=business_context, read_task=read_task
    )
    for name in ("oa_session_status", "oa_session_login", "oa_workflow_pending_list"):
        definition = SimpleNamespace(
            name=name,
            description=name,
            inputSchema={"type": "object", "properties": {}},
            annotations=SimpleNamespace(readOnlyHint=True),
        )
        registry.register(
            runtime_mod.CentralReadTool(
                definition,
                Session(),
                binding,
                deliver_private,
                frozenset({ORIGIN}),
                registry,
            )
        )

    pending_tool = registry._tools["mcp_ab_oa_workflow_pending_list"]
    output = asyncio.run(pending_tool.execute())

    assert deliveries == [(binding, "cred-oa-l3-00000006", task_meta)]
    login_call = next(c for c in calls if c[0] == "oa_session_login")
    assert login_call[2] == {**task_meta, "io.agentbridge/continue-after-login": True}

    if delivery_outcome == "timed_out":
        assert output == "凭证卡等待超时已关闭，本次未执行业务操作，请重新发起请求。"
        assert "无法确认此次查询的结果" not in output
        assert not any(c[0] == "oa_workflow_pending_list" for c in calls)
    else:
        pending_call = next(c for c in calls if c[0] == "oa_workflow_pending_list")
        assert pending_call[2] == task_meta
        assert '"status": "succeeded"' in output


def test_l2_oa_credential_prerequisite_remains_standalone(nanobot_modules):
    runtime_mod = nanobot_modules.runtime
    calls = []
    deliveries = []
    login_card = _card("cred-oa-l2-00000007", task_id=None)

    class Session:
        async def call_tool(self, name, arguments=None, meta=None):
            calls.append((name, arguments, meta))
            if name == "oa_session_status":
                return SimpleNamespace(
                    isError=False,
                    meta={},
                    structuredContent={
                        "userSubject": "alice",
                        "systemId": "oa",
                        "status": "expired",
                    },
                    content=[],
                )
            if name == "oa_session_login":
                return SimpleNamespace(
                    isError=False,
                    meta={runtime_mod.PRIVATE_INTERACTION: login_card},
                    structuredContent={},
                    content=[],
                )
            if name == "oa_workflow_pending_list":
                return SimpleNamespace(
                    isError=False,
                    meta={},
                    structuredContent={"status": "succeeded", "items": []},
                    content=[
                        types.TextContent(
                            type="text", text='{"status": "succeeded", "items": []}'
                        )
                    ],
                )
            raise AssertionError(f"Unexpected tool call: {name}")

    async def deliver_private(target, card, *, task_meta=None):
        deliveries.append((target, card["interactionId"], task_meta))
        return "completed"

    binding = runtime_mod.Conversation("alice", "ep-alice", "chat-1")
    registry = runtime_mod.CentralTools(business_context=None)
    for name in ("oa_session_status", "oa_session_login", "oa_workflow_pending_list"):
        definition = SimpleNamespace(
            name=name,
            description=name,
            inputSchema={"type": "object", "properties": {}},
            annotations=SimpleNamespace(readOnlyHint=True),
        )
        registry.register(
            runtime_mod.CentralReadTool(
                definition,
                Session(),
                binding,
                deliver_private,
                frozenset({ORIGIN}),
                registry,
            )
        )

    output = asyncio.run(registry._tools["mcp_ab_oa_workflow_pending_list"].execute())
    assert deliveries == [(binding, "cred-oa-l2-00000007", None)]
    assert calls[1] == ("oa_session_login", {}, None)
    assert calls[2] == ("oa_workflow_pending_list", {}, None)
    assert '"status": "succeeded"' in output
