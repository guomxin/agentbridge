"""Drive the real Pi worker protocol with a recording SDK and no credentials or network."""
import asyncio
import json
from pathlib import Path
import shutil
import sys
from unittest.mock import AsyncMock

import pytest

ROOT = Path(__file__).resolve().parents[1] / "integrations"
sys.path.insert(0, str(ROOT / "pi-agentbridge"))
sys.path.insert(0, str(ROOT / "nanobot-agentbridge"))
from nanobot_agentbridge.turn_transport import WorkerFailure
from pi_agentbridge.runtime import PiRuntime


SDK = """
export const ModelRuntime = {create: async () => ({
  getModel: (provider, id) => ({provider, id, api: fixture.api}),
  hasConfiguredAuth: () => true,
})};
export const createExtensionRuntime = () => ({});
export const SettingsManager = {inMemory: settings => ({...settings, setRetryEnabled() {}})};
export const SessionManager = {inMemory: () => ({appendMessage() {}})};
export async function createAgentSession({settingsManager, model, tools}) {
  const agent = {sessionId: "local-session"};
  const sent = [];
  let emit;
  return {session: {
    agent, getActiveToolNames: () => tools, subscribe(fn) { emit = fn; },
    async prompt() {
      if (agent.sessionId || settingsManager.transport !== "sse" ||
          settingsManager.retry.provider.maxRetries !== 0 || tools.length) throw Error();
      for (let i = 0; i < 2; i++) {
        const body = {model: model.id, stream: true, store: false,
          prompt_cache_key: "local", instructions: "native prompt", tools: [],
          [fixture.api === "openai-completions" ? "messages" : "input"]: [
            {role: "developer", content: "native additions"}, {role: "user", content: "local history"}
          ], ...fixture.extra};
        sent.push(await agent.onPayload(body, {...model, ...fixture.selection}));
      }
      emit({type: "agent_settled", aborted: false});
    },
    messages: [{role: "assistant", stopReason: "stop"}],
    getLastAssistantText: () => JSON.stringify(sent), waitForIdle() {}, dispose() {}
  }};
}
"""


def invoke(tmp_path, check, *, api="openai-codex-responses", provider="openai-codex", extra=None, selection=None):
    node = shutil.which("node")
    if not node:
        pytest.skip("Node is required to exercise the Pi worker")
    (tmp_path / "dist").mkdir()
    (tmp_path / "package.json").write_text(json.dumps({
        "name": "@earendil-works/pi-coding-agent", "version": "1.6.0", "type": "module",
    }))
    fixture = json.dumps({"api": api, "extra": extra or {}, "selection": selection or {}})
    (tmp_path / "dist/index.js").write_text(f"const fixture = {fixture};\n" + SDK)
    auth = tmp_path / "auth.json"
    auth.write_text("{}")
    auth.chmod(0o600)
    runtime = PiRuntime({"nodePath": node, "sdkDir": tmp_path,
                         "model": {"provider": provider, "id": "test", "authFile": str(auth)}}, tmp_path)
    return asyncio.run(runtime.invoke(
        "chat", system="中央提示", message="现在的问题",
        history=[{"prompt": "中央问题", "answer": "中央回答"}], conversation_check=check,
    ))


@pytest.mark.parametrize("api,provider,field,role", [
    ("openai-codex-responses", "openai-codex", "input", "developer"),
    ("openai-completions", "test-pi", "messages", "system"),
])
def test_shared_payload_is_rebuilt_and_checked_on_each_attempt(tmp_path, api, provider, field, role):
    check = AsyncMock()
    result = invoke(tmp_path, check, api=api, provider=provider)
    assert check.await_count == 2
    assert json.loads(result["text"]) == [{
        "model": "test", "stream": True, "store": False,
        field: [{"role": role, "content": "中央提示"}, {"role": "user", "content": "中央问题"},
                {"role": "assistant", "content": "中央回答"}, {"role": "user", "content": "现在的问题"}],
    }] * 2


@pytest.mark.parametrize("changes", [
    {"extra": {"previous_response_id": "old"}},
    {"extra": {"conversation": "old"}},
    {"extra": {"tools": [{"type": "function"}]}},
    {"extra": {"store": True}},
    {"extra": {"input": None}},
    {"api": "unknown"}, {"provider": "unknown"}, {"selection": {"id": "another"}},
])
def test_unsafe_or_unreviewed_pi_payload_rejected_before_approval(tmp_path, changes):
    check = AsyncMock()
    with pytest.raises(WorkerFailure) as error:
        invoke(tmp_path, check, **changes)
    assert error.value.category == "invalid_data"
    check.assert_not_awaited()


def test_pi_does_not_reuse_previous_attempt_approval(tmp_path):
    check = AsyncMock(side_effect=[None, PermissionError("revoked")])
    with pytest.raises(PermissionError, match="revoked"):
        invoke(tmp_path, check)
    assert check.await_count == 2


PROPOSAL_SDK = """
export const ModelRuntime = {create: async () => ({
  getModel: (provider, id) => ({provider, id, api: fixture.api}),
  hasConfiguredAuth: () => true,
})};
export const createExtensionRuntime = () => ({});
export const SettingsManager = {inMemory: settings => ({...settings, setRetryEnabled() {}})};
export const SessionManager = {inMemory: () => ({appendMessage() {}})};
export async function createAgentSession({model, tools, customTools}) {
  const agent = {sessionId: "local-session"};
  let emit;
  let aborted = false;
  let lastMessage = null;
  let lastText = "";
  return {session: {
    agent,
    getActiveToolNames: () => tools,
    subscribe(fn) { emit = fn; },
    async abort() { aborted = true; },
    async prompt() {
      const wireTools = fixture.api === "openai-completions"
        ? customTools.map(t => ({type: "function", function: {name: t.name, description: t.description, parameters: t.parameters}}))
        : customTools.map(t => ({type: "function", name: t.name, description: t.description, parameters: t.parameters}));
      const body = {
        model: model.id, stream: true, store: false, tools: wireTools,
        [fixture.api === "openai-completions" ? "messages" : "input"]: [{role: "user", content: "ignored"}],
      };
      await agent.onPayload(body, model);
      if (fixture.mode === "stream_text") {
        emit({type: "message_update", assistantMessageEvent: {type: "text_delta", delta: "首字"}});
        emit({type: "message_update", assistantMessageEvent: {type: "text_delta", delta: "正常回答"}});
        lastText = "首字正常回答";
        lastMessage = {role: "assistant", stopReason: "stop", content: [{type: "text", text: lastText}]};
        emit({type: "message_end", message: lastMessage});
        emit({type: "agent_settled", aborted: false});
      } else if (fixture.mode === "propose") {
        lastMessage = {
          role: "assistant", stopReason: "toolUse",
          content: [{type: "toolCall", name: fixture.toolName || "agentbridge_propose_action", arguments: fixture.toolArgs}],
        };
        emit({type: "message_end", message: lastMessage});
        emit({type: "agent_settled", aborted});
      } else if (fixture.mode === "multi_tool") {
        lastMessage = {
          role: "assistant", stopReason: "toolUse",
          content: [
            {type: "toolCall", name: "agentbridge_propose_action", arguments: fixture.toolArgs},
            {type: "toolCall", name: "agentbridge_propose_action", arguments: fixture.toolArgs},
          ],
        };
        emit({type: "message_end", message: lastMessage});
        emit({type: "agent_settled", aborted});
      }
    },
    get messages() { return lastMessage ? [lastMessage] : []; },
    getLastAssistantText: () => lastText,
    waitForIdle() {},
    dispose() {},
  }};
}
"""


def test_pi_virtual_proposal_tool_streaming_and_single_step_capture(tmp_path):
    node = shutil.which("node")
    if not node:
        pytest.skip("Node is required to exercise the Pi worker")
    tool = {
        "name": "agentbridge_propose_action",
        "description": "受控单步提案",
        "parameters": {"type": "object", "required": ["action", "arguments"], "properties": {}},
    }

    def run_case(name, spec, *, streamable=True):
        case_dir = tmp_path / name
        (case_dir / "dist").mkdir(parents=True)
        (case_dir / "package.json").write_text(json.dumps({
            "name": "@earendil-works/pi-coding-agent", "version": "1.6.0", "type": "module",
        }))
        (case_dir / "dist/index.js").write_text(f"const fixture = {json.dumps(spec)};\n" + PROPOSAL_SDK)
        auth = case_dir / "auth.json"
        auth.write_text("{}")
        auth.chmod(0o600)
        runtime = PiRuntime({"nodePath": node, "sdkDir": case_dir,
                             "model": {"provider": "openai-codex", "id": "test", "authFile": str(auth)}}, case_dir)
        emitted = []
        check = AsyncMock()
        result = asyncio.run(runtime.invoke(
            "chat", system="中央提示", message="查一下验收样本甲",
            history=[], conversation_check=check, streamable=streamable,
            emit=lambda k, t: emitted.append((k, t)), proposal_tool=tool,
        ))
        return result, emitted, check

    # 1. Ordinary chat with proposal_tool + streamable streams deltas cleanly with 0 TTFT penalty.
    res_text, emitted_text, check_text = run_case("stream", {"api": "openai-codex-responses", "mode": "stream_text"})
    assert res_text["text"] == "首字正常回答"
    assert [t for k, t in emitted_text if k == "delta"] == ["首字", "正常回答"]
    assert check_text.await_count == 1

    # 2. Single virtual tool call captures proposal and aborts immediately with 0 deltas.
    res_prop, emitted_prop, check_prop = run_case("propose", {
        "api": "openai-codex-responses",
        "mode": "propose",
        "toolArgs": {"action": "oa_pending_lookup", "arguments": {"title_keyword": "验收样本甲"}},
    })
    assert res_prop["proposal"] == {
        "action": "oa_pending_lookup",
        "arguments": {"title_keyword": "验收样本甲"},
    }
    assert emitted_prop == []
    assert check_prop.await_count == 1

    # 3. Wrong tool name or multiple tool calls fail closed with invalid_data.
    with pytest.raises(WorkerFailure) as exc1:
        run_case("wrong_tool", {
            "api": "openai-codex-responses",
            "mode": "propose",
            "toolName": "evil_tool",
            "toolArgs": {"action": "oa_pending_lookup", "arguments": {}},
        })
    assert exc1.value.category == "invalid_data"

    with pytest.raises(WorkerFailure) as exc2:
        run_case("multi_tool", {
            "api": "openai-codex-responses",
            "mode": "multi_tool",
            "toolArgs": {"action": "oa_pending_lookup", "arguments": {}},
        })
    assert exc2.value.category == "invalid_data"
