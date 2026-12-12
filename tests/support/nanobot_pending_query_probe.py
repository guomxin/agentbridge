"""Run with the isolated NanoBot SDK interpreter. MCP stays in memory, provider calls are trapped."""

import asyncio
from importlib.metadata import version
import json
import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from unittest.mock import patch
from uuid import uuid4


ROOT = Path(__file__).resolve().parents[2]
STATUS = "oa_session_status"
LOGIN = "oa_session_login"
IDENTITY = "agentbridge_host_identity_profile"
ENSURE = "agentbridge_host_task_ensure"
LEASE = "agentbridge_host_coordinator_lease_acquire"
PENDING = "oa_workflow_pending_list"
PROMPT = "请帮我看看我的 ＯＡ 待办事项列表。"


def no_network(event, args):
    if event in {"socket.connect", "socket.getaddrinfo", "socket.bind"}:
        raise PermissionError("This SDK probe only permits in-memory MCP")


class ModelRequested(Exception):
    """The ordinary route reached provider creation. Never send a model request."""


async def probe(home):
    from mcp import types
    from mcp.server.lowlevel import Server
    from mcp.shared.memory import create_connected_server_and_client_session
    from nanobot.config.schema import Config
    from nanobot_agentbridge import runtime
    from nanobot_agentbridge.skills import SkillRun
    from nanobot_agentbridge.task_context import TaskContext, pending_query_for_run
    from agentbridge.core import pending_query_intent

    assert version("nanobot-ai") == "0.4.2"
    assert Path(runtime.__file__).resolve().is_relative_to(ROOT / "integrations/nanobot-agentbridge")
    assert Path(pending_query_intent.__file__).resolve().is_relative_to(ROOT / "agentbridge")
    config = Config()
    server = Server("synthetic-oa-pending")
    calls = []
    host = {"io.agentbridge/host-context": {"agentHost": "nanobot", "hostInstanceId": "office"}}
    binding = runtime.Conversation("alice", "fixture-tg", "private-501")
    lease = {"hostInstanceId": "office", "version": 3}
    tools = [STATUS, LOGIN, IDENTITY, ENSURE, LEASE, PENDING]
    read_hint = True
    expired = False
    shortcuts = ordinary_turns = 0

    @server.list_tools()
    async def definitions():
        return [types.Tool(name=name, inputSchema={"type": "object"},
                           annotations=types.ToolAnnotations(readOnlyHint=read_hint if name == PENDING else False))
                for name in tools]

    @server.call_tool()
    async def respond(name, arguments):
        meta = server.request_context.meta
        calls.append((name, arguments, meta.model_dump(by_alias=True) if meta else {}))
        if name == STATUS:
            return {"status": "expired" if expired else "active", "userSubject": binding.subject, "systemId": "oa"}
        if name == LOGIN:
            return {"status": "failed", "error": {"code": "SYNTHETIC_LOGIN_UNAVAILABLE"}}
        if name == IDENTITY:
            return {"identity": {"userSubject": binding.subject}, "host": {"hostInstanceId": "office"},
                    "telegramIdentityVerified": paired}
        if name == ENSURE:
            return {"task": {"taskId": task_id}, "endpoint": {"endpointId": binding.endpoint},
                    "coordinatorLease": lease}
        if name == LEASE:
            return {"coordinatorLease": lease}
        if name == PENDING:
            return receipt
        raise AssertionError("Unexpected MCP operation")

    async def run(message=PROMPT, *, ordinary=False, channel="telegram", media=None, original=None,
                  granted=True, active_skill=False):
        nonlocal shortcuts, ordinary_turns
        calls.clear()
        emitted = []
        request = {"subject": binding.subject, "endpoint": binding.endpoint, "conversation": binding.conversation,
                   "instance": "office", "endpointKey": "telegram:8001:501", "workspaceEndpointId": "fixture-web",
                   "workspaceEndpointKey": "workspace:office:alice", "controlledPrepares": {},
                   "runId": uuid4().hex, "userDir": str(home)}
        context = TaskContext(session, request, host)
        skill = SkillRun(session, context.get)
        skill.pending = active_skill

        async def emit(delta):
            emitted.append(delta)

        async def deliver(*args, **kwargs):
            raise AssertionError("No credential should be requested")

        with patch.object(runtime, "CheckedProvider", side_effect=ModelRequested) as provider:
            try:
                answer = await runtime.run_readonly(
                    config, session, binding, message, emit, channel=channel, media=media,
                    user_request=original if original is not None else message, deliver_private=deliver,
                    credential_login=True, coordinator_tool=(request, context), business_context=context.get,
                    skill_run=skill, allowed_tools=[STATUS, LOGIN] + ([PENDING] if granted else []),
                )
            except ModelRequested:
                assert ordinary and not calls and not emitted
                provider.assert_called_once()
                ordinary_turns += 1
                return
            provider.assert_not_called()
        assert not ordinary and emitted == [answer] and "synthetic-title" not in answer
        expected = [STATUS, IDENTITY]
        if paired:
            expected.extend([ENSURE, LEASE, LOGIN if expired else PENDING])
        assert [name for name, _, _ in calls] == expected
        assert calls[1][2]["io.agentbridge/telegram-identity"] == {"botId": "8001", "senderId": "501"}
        if paired:
            assert calls[2][1]["endpoint_key"] == request["endpointKey"]
            assert calls[3][1]["task_id"] == task_id and calls[3][1]["expected_version"] == 3
            assert calls[4][1] == {}
            if expired:
                assert calls[4][2]["io.agentbridge/continue-after-login"] is True
            assert calls[4][2]["io.agentbridge/task"] == {
                "taskId": task_id, "coordinatorLeaseVersion": "3", "hostRunId": request["runId"],
                "endpointId": binding.endpoint, "conversationRef": binding.conversation,
            }
        shortcuts += 1
        return answer, pending_query_for_run(home, request["runId"], binding.endpoint)

    async with create_connected_server_and_client_session(server) as session:
        for size, coverage, expected in [(2, "complete", "本次查到 2 项 OA 待办。"),
                                         (0, "complete", "当前没有 OA 待办。"),
                                         (1, "partial", "本次读到 1 项 OA 待办，结果尚不完整。")]:
            paired, task_id = True, uuid4().hex
            receipt = {"status": "succeeded", "userSubject": binding.subject, "operationId": uuid4().hex,
                       "capability": "oa.workflow.pending.list", "result": {
                           "items": [{"affair_id": str(index), "title": "synthetic-title"} for index in range(size)],
                           "coverage": {"status": coverage}}}
            answer, view = await run()
            assert answer == expected
            assert view == ({"taskId": task_id, "version": 3, "count": size, "complete": coverage == "complete"}
                            if size else None)

        paired, task_id, expired = True, uuid4().hex, True
        answer, view = await run()
        assert "未能确认" in answer and view is None
        expired = False
        valid = receipt
        for conflict in ({"userSubject": "someone-else"}, {"capability": "oa.workflow.sent.list"},
                         {"taskId": "other-task"}, {"interaction": {"type": "credential"}}):
            task_id, receipt = uuid4().hex, {**valid, **conflict}
            answer, view = await run()
            assert "未能确认" in answer and view is None, list(conflict)

        task_id = uuid4().hex
        receipt = {**valid, "result": {"items": [], "coverage": {"status": "complete", "hasMore": True}}}
        answer, view = await run()
        assert "当前没有" not in answer and ("不完整" in answer or "未能确认" in answer) and view is None

        task_id = uuid4().hex
        receipt = {"status": "failed", "error": {"code": "SYNTHETIC_FAILURE"}}
        answer, view = await run("我有哪些 OA 待办？")
        assert "未能确认" in answer and view is None
        paired = False
        answer, view = await run()
        assert "未能确认" in answer and view is None

        paired = True
        for text in ("查一下张三的OA待办", "查询昨天OA待办", "查看OA待办并审批", "我有哪些 OA 待办（仅会议）",
                     "查询OA待办前两项", "不要查看OA待办", "我的OA待办有几项", "我的 OA 待办有哪些需要审批？"):
            await run(text, ordinary=True)
        for options in ({"media": ["synthetic.png"]}, {"channel": "workspace"}, {"original": "另有内容"},
                        {"granted": False}, {"active_skill": True}):
            await run(ordinary=True, **options)
        read_hint = False
        await run(ordinary=True)
    print(json.dumps({"sdk": version("nanobot-ai"), "mcp": "in-memory", "shortcuts": shortcuts,
                      "ordinaryTurnsInterceptedBeforeProvider": ordinary_turns, "modelRequests": 0, "passed": True}))


if __name__ == "__main__":
    os.umask(0o077)
    sys.addaudithook(no_network)
    sys.path[:0] = [str(ROOT), str(ROOT / "integrations/nanobot-agentbridge")]
    with TemporaryDirectory(prefix="nanobot-pending-query-") as directory:
        os.environ.update(HOME=directory, XDG_CONFIG_HOME=directory, XDG_CACHE_HOME=directory)
        asyncio.run(probe(Path(directory)))
