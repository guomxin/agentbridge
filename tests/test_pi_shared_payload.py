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
export const SettingsManager = {inMemory: settings => settings};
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
