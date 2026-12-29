"""Private adapter protocol, shared text projection and delivery barriers."""
import asyncio
from contextlib import asynccontextmanager
from importlib.util import module_from_spec, spec_from_file_location
import json
from pathlib import Path
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest


ROOT = Path(__file__).resolve().parents[1] / "integrations"
sys.path.insert(0, str(ROOT / "pi-agentbridge"))
sys.path.insert(0, str(ROOT / "nanobot-agentbridge"))
from nanobot_agentbridge.shared_conversation import shared_turn, STOPPED, SYSTEM, VERSION_META
from pi_agentbridge.ledger import Ledger
from pi_agentbridge.server import Host
from tests.test_nanobot_credential_timeout_and_task_meta import nanobot_modules as nanobot_modules


HISTORY = [{"prompt": "中央问题", "answer": "中央回答"}]
OPENED = dict(mode="shared", history=HISTORY, turnId="turn", snapshotId="snapshot")
ALLOWED = {"allowed": True}
HOST_META = {"io.agentbridge/host-context": {"hostInstanceId": "fixture"}}


class Session:
    def __init__(self, *replies):
        self.replies = iter(replies)
        self.calls = []

    async def call_tool(self, name, arguments, *, meta):
        assert name == "agentbridge_host_conversation"
        assert meta == {**HOST_META, VERSION_META: 1}
        self.calls.append((arguments["action"], arguments["data"]))
        value = next(self.replies)
        if isinstance(value, Exception):
            raise value
        return SimpleNamespace(isError=False, structuredContent=value)

    @property
    def actions(self):
        return [action for action, data in self.calls]


def run(session, **options):
    defaults = dict(level="L3", version=1, endpoint="telegram:1:2", key="tg:1:2:3", run="run",
                    message="当前问题", extras=False, generate=AsyncMock())
    return asyncio.run(shared_turn(session, HOST_META, **{**defaults, **options}))


@pytest.mark.parametrize(("options", "expected"), [
    ({"version": None}, None),
    ({}, None),
    ({"version": None, "require_shared": True}, STOPPED),
    ({"require_shared": True}, STOPPED),
    ({"key": "shared:web"}, STOPPED),
    ({"key": "shared:web", "level": "L2", "version": None}, STOPPED),
    ({"version": True}, STOPPED),
    ({"version": 2}, STOPPED),
])
def test_only_unmarked_legacy_requests_can_resume_local_processing(options, expected):
    assert run(Session({"mode": "legacy"}), **options) == expected


def test_one_snapshot_and_recheck_for_every_retry():
    session = Session({"mode": "wait"}, OPENED, ALLOWED, ALLOWED, ALLOWED)

    async def generate(system, history, check):
        assert system == SYSTEM and history == HISTORY
        await check()
        await check()
        return "确认结果"

    assert run(session, generate=generate) == "确认结果"
    scope = dict(endpointKey="telegram:1:2", requestKey="tg:1:2:3", runId="run")
    turn = dict(scope, turnId="turn", snapshotId="snapshot")
    assert session.calls == [
        ("open", dict(scope, message="当前问题", hasExtras=False, skillProtocol=1, inputBudget=240000, contextProtocol=1, proposalProtocol=1)),
        ("open", dict(scope, message="当前问题", hasExtras=False, skillProtocol=1, inputBudget=240000, contextProtocol=1, proposalProtocol=1)),
        ("check", dict(turn, attempt=1)),
        ("check", dict(turn, attempt=2)),
        ("finish", dict(turn, answer="确认结果")),
    ]


def test_wait_timeout_releases_only_queued_turn(monkeypatch):
    session = Session({"mode": "wait"}, ALLOWED)
    monkeypatch.setattr(asyncio, "sleep", AsyncMock(side_effect=TimeoutError()))
    assert run(session) == STOPPED
    assert session.actions == ["open", "stop"]
    assert session.calls[-1][1] == dict(endpointKey="telegram:1:2", requestKey="tg:1:2:3", runId="run")


@pytest.mark.parametrize(("opened", "extras", "expected"), [
    ({"mode": "stop", "reason": "请重新加入会话"}, False, "请重新加入会话"),
    ({"mode": "other"}, False, STOPPED),
    (TimeoutError("private"), False, STOPPED),
    (OPENED, True, STOPPED),
    (dict(OPENED, history=[dict(HISTORY[0], tool="private")]), False, STOPPED),
    (dict(OPENED, history=HISTORY * 21), False, STOPPED),
    (dict(OPENED, history=[dict(prompt="a"*64000, answer="a")]), False, STOPPED),
])
def test_failure_and_unexpected_context_never_invoke_model(opened, extras, expected):
    generate = AsyncMock()
    session = Session(opened, ALLOWED)
    assert run(session, generate=generate, extras=extras) == expected
    generate.assert_not_called()
    assert session.calls[0][1]["hasExtras"] is extras
    assert session.actions == (["open", "stop"] if isinstance(opened, dict) and opened.get("mode") == "shared" else ["open"])


@pytest.mark.parametrize("failure", ["unchecked", "denied", "timeout", "too_long", "revoked"])
def test_model_output_discarded_even_when_provider_swallows_denial(failure):
    session = Session(OPENED, {"allowed": failure != "denied"},
                      TimeoutError("private") if failure == "timeout" else {"allowed": False}, ALLOWED)

    async def generate(system, history, check):
        if failure != "unchecked":
            try:
                await check()
            except PermissionError:
                with pytest.raises(PermissionError):
                    await check()
        return "隐" * 40001 if failure == "too_long" else "不可见"

    assert run(session, generate=generate) == STOPPED
    assert session.actions[-1] == "stop" and "answer" not in session.calls[-1][1]
    assert session.actions.count("check") == int(failure != "unchecked")
    assert ("finish" in session.actions) == (failure in {"timeout", "revoked"})


def test_nanobot_uses_stateless_provider_and_rechecks_each_attempt(monkeypatch):
    observed = []

    class Provider:
        _extra_body = {}

        def _model_api_capabilities(self, model, effort):
            return SimpleNamespace(preferred_api="chat_completions")

        def _hosted_web_search_enabled(self):
            return False

        async def chat_stream(self, **kwargs):
            observed.append(kwargs)
            return SimpleNamespace(finish_reason="stop", tool_calls=[], content="确认结果")

        async def chat_stream_with_retry(self, **kwargs):
            await self.chat_stream(**kwargs)
            return await self.chat_stream(**kwargs)

    monkeypatch.setitem(sys.modules, "nanobot.providers.factory", SimpleNamespace(make_provider=lambda config: Provider()))
    monkeypatch.setitem(sys.modules, "nanobot.providers.openai_compat_provider", SimpleNamespace(OpenAICompatProvider=Provider))
    spec = spec_from_file_location("test_provider", ROOT / "nanobot-agentbridge/nanobot_agentbridge/provider.py")
    provider = module_from_spec(spec)
    spec.loader.exec_module(provider)
    defaults = SimpleNamespace(fallback_models=["fallback"])
    config = SimpleNamespace(agents=SimpleNamespace(defaults=defaults), resolve_preset=lambda: SimpleNamespace(model="fixture"))

    async def check():
        observed.append("check")

    assert asyncio.run(provider.conversation_completion(config, SYSTEM, HISTORY, "现在", check)) == "确认结果"
    expected = dict(model="fixture", tools=None, messages=[
        {"role": "system", "content": SYSTEM}, {"role": "user", "content": "中央问题"},
        {"role": "assistant", "content": "中央回答"}, {"role": "user", "content": "现在"}])
    assert observed == ["check", expected, "check", expected]
    assert not defaults.fallback_models


@pytest.mark.parametrize("authorized", [True, False])
@pytest.mark.parametrize("telegram", [True, False])
def test_pi_excludes_shared_and_denied_turns_from_later_model_history(tmp_path, authorized, telegram):
    session = Session(OPENED, ALLOWED, {"allowed": authorized}, ALLOWED)
    record = dict(user_subject="owner", endpoint_id="entry", session_key="session", credential_ref="pair",
                  endpoint_key="telegram:1:2" if telegram else "workspace:test:user")

    @asynccontextmanager
    async def bound(_):
        yield SimpleNamespace(session=session, level="L3", conversation_version=1, meta=HOST_META)

    async def exercise():
        ledger = Ledger(tmp_path, "pi-test")
        calls = []

        async def model(mode, **args):
            calls.append((mode, args))
            await args["conversation_check"]()
            return {"text": "确认结果"}

        host = SimpleNamespace(bound_session=bound, ledger=ledger, invoke_model=model,
                               telegram=SimpleNamespace(verified=AsyncMock(return_value=True)))

        async def submit(key, execute):
            run_id = ledger.accept("owner", "binding", key, key, key, execute)["id"]
            await ledger.active[run_id]
            return ledger.events(run_id, 0)

        try:
            await submit("私有问题", AsyncMock(return_value="私有回答"))
            events = await submit("共享问题", lambda run_id, history, emit: Host.execute(
                host, record, run_id, history, emit, "共享问题", [], require_shared=telegram,
                request_key="tg:1:2:3" if telegram else "shared:web"))
            assert session.actions == ["open", "check", "finish"] + ([] if authorized else ["stop"])
            [(mode, args)] = calls
            assert mode == "chat" and args["history"] == HISTORY and args["system"] == SYSTEM
            assert "central" not in args and "emit" not in args
            expected = "确认结果" if authorized else STOPPED
            assert [e["text"] for e in events if e["kind"] == "delta"] == [expected]
            await ledger.close()
            ledger = Ledger(tmp_path, "pi-test")
            replay = AsyncMock()
            receipt = ledger.accept("owner", "binding", "共享问题", "共享问题", "共享问题", replay)
            assert receipt["state"] == "completed" and receipt["answer"] == expected
            replay.assert_not_called()
            next_private = AsyncMock(return_value="继续")
            await submit("下一条", next_private)
            assert next_private.await_args.args[1] == [{"prompt": "私有问题", "answer": "私有回答", "usage": None}]
            replay.assert_not_called()
        finally:
            await ledger.close()

    asyncio.run(exercise())


@pytest.mark.usefixtures("nanobot_modules")
def test_nanobot_private_telegram_after_restart_uses_only_legacy_sdk_turns(tmp_path, monkeypatch):
    # The central test environment and isolated NanoBot worker use different MCP versions.
    from mcp.client import streamable_http
    monkeypatch.setattr(streamable_http, "streamable_http_client", AsyncMock(), raising=False)
    from nanobot_agentbridge import provider, worker
    from nanobot_agentbridge.runs import RunCoordinator

    session = Session(OPENED, ALLOWED, ALLOWED, {"mode": "legacy"})
    file = tmp_path / "test-config.json"
    file.write_text("{}")
    file.chmod(0o600)
    config = SimpleNamespace(agents=SimpleNamespace(defaults=SimpleNamespace()), tools=SimpleNamespace(),
                             bind_source_path=lambda _: None)
    monkeypatch.setattr(worker, "Config", SimpleNamespace(model_validate=lambda _: config))
    monkeypatch.setattr(worker, "set_config_path", lambda _: None)
    frames = []
    monkeypatch.setattr(worker, "print", lambda raw, **kwargs: frames.append(json.loads(raw)), raising=False)
    legacy = AsyncMock(return_value="私有回答")
    monkeypatch.setattr(worker, "run_readonly", legacy)

    @asynccontextmanager
    async def bound(request):
        request.update(conversationVersion=1, telegramIdentityVerified=True)
        yield session, HOST_META, "L3"

    async def completion(config, system, history, prompt, check):
        assert system == SYSTEM and history == HISTORY and prompt == "共享问题"
        await check()
        assert not any(frame["kind"] == "delta" for frame in frames)
        return "共享回答"

    monkeypatch.setattr(worker, "authenticated_session", bound)
    monkeypatch.setattr(provider, "conversation_completion", completion)

    async def exercise():
        binding = dict(subject="owner", endpoint="entry", conversation="original")

        async def execute(run_id, emit):
            await worker.run(dict(binding, instance="test", userDir=str(tmp_path), endpointKey="telegram:1:2",
                modelConfigFile=str(file), runId=run_id, requestKey="tg:1:2:3", message="共享问题", requireShared=True))
            assert frames[-1]["kind"] == "final"
            return frames[-1]["text"]

        admission = dict(binding, request_key="tg:1:2:3", public_prompt="共享问题", payload_digest="shared:test")
        coordinator = RunCoordinator(tmp_path / "runs")
        try:
            accepted = coordinator.accept(**admission, execute=execute)
            await coordinator._tasks[accepted["run_id"]]
            legacy.assert_not_called()
            await coordinator.close()
            coordinator = RunCoordinator(tmp_path / "runs")
            replay = AsyncMock()
            receipt = coordinator.accept(**admission, execute=replay)
            assert receipt == dict(run_id=accepted["run_id"], state="completed", answer="共享回答")
            with pytest.raises(ValueError, match="IDEMPOTENCY_PAYLOAD_MISMATCH"):
                coordinator.accept(**{**admission, "payload_digest": "test"}, execute=replay)
            await worker.run(dict(binding, instance="test", userDir=str(tmp_path), endpointKey="telegram:1:2",
                modelConfigFile=str(file), runId="next", requestKey="tg:1:2:4", message="私有问题"))
            replay.assert_not_called()
            assert session.actions == ["open", "check", "finish", "open"]
            assert frames[-1] == {"kind": "final", "text": "私有回答"}
            assert legacy.await_count == 1 and legacy.await_args.args[3] == "私有问题"
            assert not (tmp_path / "workspace").exists()
        finally:
            await coordinator.close()

    asyncio.run(exercise())


def test_shared_skill_material_alone_is_hashed_and_revalidated_on_retry():
    from hashlib import sha256

    material = "中央说明和已授权的日志正文。"
    session = Session(dict(OPENED, skillSystem=material), ALLOWED, ALLOWED, ALLOWED)

    async def generate(system, history, check):
        assert (system, history) == (material, HISTORY)
        await check()
        await check()
        return "已总结材料"

    assert run(session, generate=generate) == "已总结材料"
    for action, data in session.calls[1:3]:
        assert action == "check" and data["loadedHash"] == sha256(material.encode()).hexdigest()
    assert material not in str(session.calls)


def test_central_reply_skips_model_and_is_committed_before_delivery():
    generate = AsyncMock()
    response = dict(OPENED, history=[], directReply="请指定唯一来源。")
    session = Session(response, ALLOWED)
    assert run(session, generate=generate) == response["directReply"]
    assert session.actions == ["open", "finish"]
    assert run(Session(response, {"allowed": False}, ALLOWED), generate=generate) == STOPPED
    assert run(Session(dict(response, skillSystem="mixed"), ALLOWED), generate=generate) == STOPPED
    assert run(Session(dict(OPENED, skillSystem=""), ALLOWED), generate=generate) == STOPPED
    generate.assert_not_called()
@pytest.mark.parametrize("overflow", [
    {"inputBytes": 100},
    {"history":[{"prompt":"输入"*21000, "answer":"正文"*20000}]},
    {"skillSystem":"原文"*40001},
])
def test_shared_turn_bounds_the_actual_payload_before_the_model(overflow):
    session = Session({**OPENED,**overflow}, ALLOWED)
    generate = AsyncMock()
    assert run(session, generate=generate) == STOPPED
    generate.assert_not_awaited()
    assert session.actions == ["open", "stop"]


@pytest.mark.parametrize("host", ["nanobot", "pi"])
@pytest.mark.parametrize("event", ["lost", "offline", "refused", "denied", "incomplete", "deliver", "receive"])
def test_private_receipt_recovery_cannot_repeat_delivery_or_intake(host, event, tmp_path, monkeypatch):
    from agentbridge.workspace.gateway import GatewayRequestError
    from agentbridge.workspace.nanobot_gateway import NanoBotGatewayClient, PiGatewayClient
    import copy

    base = dict(url="http://127.0.0.1:12345", token_file=tmp_path / "unused", instance_id="isolated")
    client = PiGatewayClient(**base, adapter_version="test") if host == "pi" else NanoBotGatewayClient(**base)
    intent = dict(kind=event if event in ("receive", "deliver") else "present",
                  complete=event != "incomplete", messageIds=[17, 18], runId="turn", answerHash="a" * 64)
    request = dict(messageId=11, binding={"generation": 1}, conversation=intent)
    calls = []

    def exchange(action, payload, *, timeout):
        calls.append((action, copy.deepcopy(payload)))
        if event == "refused":
            return {"allowed": False}
        if event == "lost" and len(calls) == 2:
            return {"allowed": True}
        code = "GATEWAY_CONNECTION_CLOSED" if event != "denied" else "BINDING_UNAVAILABLE"
        raise GatewayRequestError(code, "synthetic")

    monkeypatch.setattr(client, "_exchange", exchange)
    action = "telegram-received-source"
    if event in ("lost", "refused"):
        assert client._request(action, request)["allowed"] is (event == "lost")
    else:
        with pytest.raises(GatewayRequestError):
            client._request(action, request)
    assert calls == [(action, request)] * (2 if event in ("lost", "offline") else 1)


def test_shared_turn_streams_only_when_streamable_and_reports_host_delta_ttft():
    streamed = []
    session = Session(dict(OPENED, streamable=True), ALLOWED, ALLOWED)

    async def generate(system, history, check, *, on_delta=None):
        assert on_delta is not None
        # Any delta before check() must be ignored and must not stamp firstTokenAt.
        await on_delta("未核验前")
        assert streamed == []
        await check()
        await on_delta("   ")
        await on_delta("第一段")
        await on_delta("第二段")
        return "   第一段第二段"

    answer = run(
        session,
        endpoint="workspace:pilot:user",
        key="shared:web-1",
        generate=generate,
        on_delta=streamed.append,
    )
    assert answer == "   第一段第二段"
    assert streamed == ["   ", "第一段", "第二段"]
    finish_action, finish_data = session.calls[-1]
    assert finish_action == "finish"
    assert isinstance(finish_data.get("firstTokenAt"), float)
    assert finish_data.get("firstTokenSource") == "host_delta"


@pytest.mark.parametrize(("endpoint", "opened"), [
    ("workspace:pilot:user", OPENED),
    ("workspace:pilot:user", dict(OPENED, streamable=False)),
    ("telegram:1:2", dict(OPENED, streamable=True)),
    ("workspace:pilot:user", dict(OPENED, streamable=True, skillSystem="中央核准业务说明")),
    ("workspace:pilot:user", dict(OPENED, streamable=True, history=[], directReply="固定答复")),
])
def test_shared_turn_never_streams_non_streamable_or_telegram_turns(endpoint, opened):
    streamed = []
    session = Session(opened, ALLOWED, ALLOWED)

    async def generate(system, history, check):
        await check()
        return "普通回答"

    answer = run(
        session,
        endpoint=endpoint,
        key="shared:web-guard" if not endpoint.startswith("telegram:") else "tg:1:2:3",
        generate=generate,
        on_delta=streamed.append,
    )
    assert answer in ("普通回答", "固定答复")
    assert streamed == []
    finish_action, finish_data = session.calls[-1]
    assert finish_action == "finish"
    assert "firstTokenAt" not in finish_data
    assert "firstTokenSource" not in finish_data


@pytest.mark.usefixtures("nanobot_modules")
def test_nanobot_worker_streams_shared_web_deltas_without_duplicate_emit(tmp_path, monkeypatch):
    from mcp.client import streamable_http
    monkeypatch.setattr(streamable_http, "streamable_http_client", AsyncMock(), raising=False)
    from nanobot_agentbridge import provider, worker

    session = Session(dict(OPENED, streamable=True), ALLOWED, ALLOWED)
    file = tmp_path / "test-config.json"
    file.write_text("{}")
    file.chmod(0o600)
    config = SimpleNamespace(agents=SimpleNamespace(defaults=SimpleNamespace()), tools=SimpleNamespace(),
                             bind_source_path=lambda _: None)
    monkeypatch.setattr(worker, "Config", SimpleNamespace(model_validate=lambda _: config))
    monkeypatch.setattr(worker, "set_config_path", lambda _: None)
    frames = []
    monkeypatch.setattr(worker, "print", lambda raw, **kwargs: frames.append(json.loads(raw)), raising=False)

    @asynccontextmanager
    async def bound(request):
        request.update(conversationVersion=1)
        yield session, HOST_META, "L3"

    async def completion(cfg, system, history, prompt, check, *, on_delta=None):
        assert on_delta is not None
        await check()
        await on_delta("流式甲")
        await on_delta("流式乙")
        return "流式甲流式乙"

    monkeypatch.setattr(worker, "authenticated_session", bound)
    monkeypatch.setattr(provider, "conversation_completion", completion)

    asyncio.run(worker.run(dict(
        subject="owner", endpoint="entry", conversation="original",
        instance="test", userDir=str(tmp_path), endpointKey="workspace:test:user",
        modelConfigFile=str(file), runId="run-stream-nb", requestKey="shared:nb-1",
        message="共享流式问题", requireShared=True,
    )))
    deltas = [f["text"] for f in frames if f["kind"] == "delta"]
    finals = [f["text"] for f in frames if f["kind"] == "final"]
    assert deltas == ["流式甲", "流式乙"]
    assert finals == ["流式甲流式乙"]
    assert session.calls[-1][0] == "finish"
    assert session.calls[-1][1]["firstTokenSource"] == "host_delta"


def test_pi_host_streams_shared_web_deltas_and_excludes_from_private_history(tmp_path):
    session = Session(dict(OPENED, streamable=True), ALLOWED, ALLOWED)
    record = dict(user_subject="owner", endpoint_id="entry", session_key="session",
                  credential_ref="pair", endpoint_key="workspace:test:user")

    @asynccontextmanager
    async def bound(_):
        yield SimpleNamespace(session=session, level="L3", conversation_version=1, meta=HOST_META)

    async def exercise():
        ledger = Ledger(tmp_path, "pi-stream-test")
        calls = []

        async def model(mode, **args):
            calls.append((mode, args))
            assert args.get("streamable") is True
            await args["conversation_check"]()
            await args["emit"]("delta", "流式首段")
            await args["emit"]("delta", "流式续段")
            return {"text": "流式首段流式续段"}

        host = SimpleNamespace(bound_session=bound, ledger=ledger, invoke_model=model,
                               telegram=SimpleNamespace(verified=AsyncMock(return_value=True)))
        try:
            run_id = ledger.accept("owner", "binding", "shared:pi-stream", "shared:pi-stream", "共享流式",
                                   lambda r, h, emit: Host.execute(
                                       host, record, r, h, emit, "共享流式", [],
                                       require_shared=True, request_key="shared:pi-stream"))["id"]
            await ledger.active[run_id]
            events = ledger.events(run_id, 0)
            assert [e["text"] for e in events if e["kind"] == "delta"] == ["流式首段", "流式续段"]
            assert session.calls[-1][0] == "finish"
            assert session.calls[-1][1]["firstTokenSource"] == "host_delta"
            assert isinstance(session.calls[-1][1]["firstTokenAt"], float)
        finally:
            await ledger.close()

    asyncio.run(exercise())


def test_pi_runtime_and_worker_mjs_streamable_gate_and_throttling(tmp_path):
    import shutil
    from pi_agentbridge.runtime import PiRuntime

    node = shutil.which("node")
    assert node is not None
    sdk_dir = tmp_path / "fake-pi-sdk"
    (sdk_dir / "dist").mkdir(parents=True)
    (sdk_dir / "package.json").write_text(json.dumps({"name": "@earendil-works/pi-coding-agent", "version": "1.6.0"}))
    (sdk_dir / "dist" / "index.js").write_text("""
export const ModelRuntime = {
  async create() {
    return {
      getModel(provider, id) { return { provider, id, api: "openai-completions", input: ["text"] }; },
      hasConfiguredAuth() { return true; },
    };
  },
};
export const createExtensionRuntime = () => ({});
export const SettingsManager = {
  inMemory() { return { setRetryEnabled() {} }; },
};
export const SessionManager = {
  inMemory() { return { appendMessage() {} }; },
};
export async function createAgentSession({ model }) {
  const listeners = [];
  const messages = [];
  let lastText = "";
  const session = {
    agent: {},
    messages,
    getActiveToolNames() { return []; },
    setActiveToolsByName() {},
    subscribe(fn) { listeners.push(fn); },
    async prompt(msg) {
      if (session.agent.onPayload) {
        await session.agent.onPayload({ model: model.id, stream: true, messages: [{ role: "user", content: msg }] }, model);
      }
      for (const piece of ["首", "片1", "片2", "尾"]) {
        lastText += piece;
        for (const fn of listeners) fn({ type: "message_update", assistantMessageEvent: { type: "text_delta", delta: piece } });
      }
      const assistant = { role: "assistant", stopReason: "stop", content: [{ type: "text", text: lastText }], usage: { input: 1, output: 2, totalTokens: 3, cacheRead: 0, cacheWrite: 0, cost: { input: 0, output: 0, cacheRead: 0, cacheWrite: 0, total: 0 } } };
      messages.push(assistant);
      for (const fn of listeners) fn({ type: "message_end", message: assistant });
      for (const fn of listeners) fn({ type: "agent_settled", aborted: false });
    },
    async waitForIdle() {},
    getLastAssistantText() { return lastText; },
    dispose() {},
  };
  return { session };
}
""", encoding="utf-8")
    auth_file = tmp_path / "auth.json"
    auth_file.write_text("{}")
    auth_file.chmod(0o600)
    state_dir = tmp_path / "state"
    state_dir.mkdir(mode=0o700)
    runtime = PiRuntime(
        {"nodePath": node, "sdkDir": str(sdk_dir), "model": {"provider": "custom", "id": "fake", "authFile": str(auth_file)}},
        state_dir,
    )

    async def exercise():
        # Streamable shared web turn emits first chunk immediately and coalesces the rest before final.
        streamed = []
        checks = 0

        async def check():
            nonlocal checks
            checks += 1

        res = await runtime.invoke(
            "chat", subject="owner", run="run-s1", history=[], system=SYSTEM, message="你好",
            conversation_check=check, streamable=True, emit=lambda k, t: streamed.append((k, t)),
        )
        assert checks == 1 and res["text"] == "首片1片2尾"
        assert streamed[0] == ("delta", "首")
        assert "".join(t for _, t in streamed) == "首片1片2尾"
        assert len(streamed) == 2

        # Non-streamable shared turn suppresses ALL deltas inside worker.mjs.
        suppressed = []
        res2 = await runtime.invoke(
            "chat", subject="owner", run="run-s2", history=[], system=SYSTEM, message="你好",
            conversation_check=check, streamable=False, emit=lambda k, t: suppressed.append((k, t)),
        )
        assert res2["text"] == "首片1片2尾"
        assert suppressed == []

        # Streamable + page or streamable without conversation_check must be rejected.
        with pytest.raises(ValueError, match="Invalid streamable"):
            await runtime.invoke(
                "chat", subject="owner", run="run-s3", history=[], system=SYSTEM, message="你好",
                conversation_check=None, streamable=True,
            )

    asyncio.run(exercise())


def test_nanobot_and_pi_wait_for_events_wakes_promptly_and_refreshes_answer(tmp_path):
    import time
    from nanobot_agentbridge.runs import RunCoordinator

    async def exercise():
        nb_dir = tmp_path / "nb-runs"
        pi_dir = tmp_path / "pi-runs"
        pi_dir.mkdir(mode=0o700)
        coordinator = RunCoordinator(nb_dir)
        ledger = Ledger(pi_dir, "pi-wait-test")
        binding = dict(subject="owner", endpoint="ep", conversation="conv")
        try:
            gate = asyncio.Event()

            async def nb_exec(_run_id, emit):
                await asyncio.sleep(0.03)
                emit("首段")
                await gate.wait()
                return "完整答复"

            accepted = coordinator.accept(
                **binding, request_key="k1", payload_digest="d1", public_prompt="hi", execute=nb_exec
            )
            run_id = accepted["run_id"]
            initial = coordinator.events(run_id, after=0, **binding)
            cursor = initial[-1]["sequence"]

            t0 = time.monotonic()
            snap, evs = await coordinator.wait_for_events(run_id, after=cursor, wait_ms=250, **binding)
            elapsed = time.monotonic() - t0
            assert elapsed < 0.2 and snap["state"] == "accepted"
            assert [e["text"] for e in evs] == ["首段"]
            cursor = evs[-1]["sequence"]

            async def release():
                await asyncio.sleep(0.03)
                gate.set()

            asyncio.create_task(release())
            t1 = time.monotonic()
            snap2, evs2 = await coordinator.wait_for_events(run_id, after=cursor, wait_ms=250, **binding)
            assert time.monotonic() - t1 < 0.2
            assert snap2["state"] == "completed" and snap2["answer"] == "完整答复"
            assert any(e["kind"] == "completed" for e in evs2)

            # Now test Pi Ledger.wait_for_events identically.
            pi_gate = asyncio.Event()

            async def pi_exec(_run, _history, emit):
                await asyncio.sleep(0.03)
                emit("delta", "皮首段")
                await pi_gate.wait()
                return "皮完整答复"

            row = ledger.accept("owner", "pi-bind", "pk1", "pd1", "hi", pi_exec)
            p_run = row["id"]
            p_init = ledger.events(p_run, 0)
            p_cursor = p_init[-1]["sequence"]

            tp0 = time.monotonic()
            p_row, p_evs = await ledger.wait_for_events("pi-bind", "pk1", p_run, p_cursor, wait_ms=250)
            assert time.monotonic() - tp0 < 0.2 and p_row["state"] == "accepted"
            assert [e["text"] for e in p_evs] == ["皮首段"]
            p_cursor = p_evs[-1]["sequence"]

            async def release_pi():
                await asyncio.sleep(0.03)
                pi_gate.set()

            asyncio.create_task(release_pi())
            tp1 = time.monotonic()
            p_row2, p_evs2 = await ledger.wait_for_events("pi-bind", "pk1", p_run, p_cursor, wait_ms=250)
            assert time.monotonic() - tp1 < 0.2
            assert p_row2["state"] == "completed" and p_row2["answer"] == "皮完整答复"
            assert any(e["kind"] == "completed" for e in p_evs2)
        finally:
            await coordinator.close()
            await ledger.close()

    asyncio.run(exercise())


@pytest.mark.usefixtures("nanobot_modules")
def test_nanobot_and_pi_events_http_wait_ms_validation_and_long_poll(tmp_path, monkeypatch):
    from types import ModuleType
    from starlette.exceptions import HTTPException
    from nanobot_agentbridge.runs import RunCoordinator

    try:
        from aiohttp import web
    except ModuleNotFoundError:
        class _HTTPException(Exception):
            pass

        class _HTTPBadRequest(_HTTPException):
            pass

        class _HTTPForbidden(_HTTPException):
            pass

        class _HTTPNotFound(_HTTPException):
            pass

        class _HTTPConflict(_HTTPException):
            pass

        class _HTTPUnauthorized(_HTTPException):
            pass

        class _HTTPServiceUnavailable(_HTTPException):
            pass

        web = SimpleNamespace(
            HTTPException=_HTTPException,
            HTTPBadRequest=_HTTPBadRequest,
            HTTPForbidden=_HTTPForbidden,
            HTTPNotFound=_HTTPNotFound,
            HTTPConflict=_HTTPConflict,
            HTTPUnauthorized=_HTTPUnauthorized,
            HTTPServiceUnavailable=_HTTPServiceUnavailable,
            Application=object,
            Request=object,
            Response=object,
            json_response=lambda *a, **kw: None,
        )
        aiohttp_mod = ModuleType("aiohttp")
        aiohttp_mod.web = web
        monkeypatch.setitem(sys.modules, "aiohttp", aiohttp_mod)
    from mcp.client import streamable_http
    monkeypatch.setattr(streamable_http, "streamable_http_client", AsyncMock(), raising=False)
    from nanobot_agentbridge.server import Host as NanoBotHost

    async def exercise():
        nb_dir = tmp_path / "nb-http"
        pi_dir = tmp_path / "pi-http"
        pi_dir.mkdir(mode=0o700)
        coordinator = RunCoordinator(nb_dir)
        ledger = Ledger(pi_dir, "pi-http-test")
        record = {
            "user_subject": "owner",
            "endpoint_id": "ep1",
            "endpoint_key": "workspace:test:owner",
            "session_key": "sess1",
            "credential_ref": "cred1",
        }
        key = ("owner", "ep1", "workspace:test:owner", "sess1", "cred1")
        try:
            nb_gate = asyncio.Event()

            async def nb_exec(_run_id, emit):
                await asyncio.sleep(0.02)
                emit("热流")
                await nb_gate.wait()
                return "热流终答"

            entry = coordinator.accept(
                subject="owner", endpoint="ep1", conversation="sess1",
                request_key="req-nb", payload_digest="dig-nb", public_prompt="hi", execute=nb_exec,
            )
            nb_host = SimpleNamespace(
                bindings={key: record},
                telegram_routes=SimpleNamespace(get=lambda _k: None),
                enrollment=SimpleNamespace(resolve_web=AsyncMock(return_value=None)),
                runs=coordinator,
                card_origins=[],
                coordinator=None,
            )
            with pytest.raises(web.HTTPBadRequest):
                await NanoBotHost.action(nb_host, "events", {
                    "binding": record, "requestKey": "req-nb", "runId": entry["run_id"], "after": 0, "waitMs": -1,
                })
            with pytest.raises(web.HTTPBadRequest):
                await NanoBotHost.action(nb_host, "events", {
                    "binding": record, "requestKey": "req-nb", "runId": entry["run_id"], "after": 0, "waitMs": True,
                })
            first = await NanoBotHost.action(nb_host, "events", {
                "binding": record, "requestKey": "req-nb", "runId": entry["run_id"], "after": 0, "waitMs": 200,
            })
            assert first["longPoll"] is True
            cursor = first["events"][-1]["sequence"]
            second = await NanoBotHost.action(nb_host, "events", {
                "binding": record, "requestKey": "req-nb", "runId": entry["run_id"], "after": cursor, "waitMs": 200,
            })
            assert second["longPoll"] is True
            assert [e["text"] for e in second["events"] if e["kind"] == "delta"] == ["热流"]
            cursor = second["events"][-1]["sequence"]
            nb_gate.set()
            third = await NanoBotHost.action(nb_host, "events", {
                "binding": record, "requestKey": "req-nb", "runId": entry["run_id"], "after": cursor, "waitMs": 200,
            })
            assert third["longPoll"] is True and third["answer"] == "热流终答"

            # Same check for Pi Host.action("events", ...)
            pi_gate = asyncio.Event()

            async def pi_exec(_run_id, _hist, emit):
                await asyncio.sleep(0.02)
                emit("delta", "皮热流")
                await pi_gate.wait()
                return "皮热流终答"

            p_bind = json.dumps(key, ensure_ascii=False)
            p_row = ledger.accept("owner", p_bind, "req-pi", "dig-pi", "hi", pi_exec)
            pi_host = SimpleNamespace(
                bindings={key: record},
                telegram=SimpleNamespace(verified=AsyncMock(return_value=None)),
                ledger=ledger,
                cards=SimpleNamespace(waiting=lambda _r: None),
                coordinator=None,
                level="L3",
            )
            with pytest.raises(HTTPException) as exc:
                await Host.action(pi_host, "events", {
                    "binding": record, "requestKey": "req-pi", "runId": p_row["id"], "after": 0, "waitMs": -5,
                })
            assert exc.value.status_code == 400
            with pytest.raises(HTTPException) as exc2:
                await Host.action(pi_host, "events", {
                    "binding": record, "requestKey": "req-pi", "runId": p_row["id"], "after": 0, "waitMs": False,
                })
            assert exc2.value.status_code == 400
            pf1 = await Host.action(pi_host, "events", {
                "binding": record, "requestKey": "req-pi", "runId": p_row["id"], "after": 0, "waitMs": 200,
            })
            assert pf1["longPoll"] is True
            p_cursor = pf1["events"][-1]["sequence"]
            pf2 = await Host.action(pi_host, "events", {
                "binding": record, "requestKey": "req-pi", "runId": p_row["id"], "after": p_cursor, "waitMs": 200,
            })
            assert pf2["longPoll"] is True
            assert [e["text"] for e in pf2["events"] if e["kind"] == "delta"] == ["皮热流"]
            p_cursor = pf2["events"][-1]["sequence"]
            pi_gate.set()
            pf3 = await Host.action(pi_host, "events", {
                "binding": record, "requestKey": "req-pi", "runId": p_row["id"], "after": p_cursor, "waitMs": 200,
            })
            assert pf3["longPoll"] is True and pf3["answer"] == "皮热流终答"
        finally:
            await coordinator.close()
            await ledger.close()

    asyncio.run(exercise())


def test_shared_turn_single_step_proposal_direct_synthesize_and_guards():
    from hashlib import sha256
    from nanobot_agentbridge.shared_conversation import PROPOSAL_TOOL_NAME, ProposalCall, SYSTEM_WITH_PROPOSAL

    proposal_bundle = {
        "version": 1,
        "toolName": PROPOSAL_TOOL_NAME,
        "actions": [
            {"action": "oa_pending_lookup", "effect": "read"},
            {"action": "taihua_log_query", "effect": "read"},
        ],
        "tool": {
            "name": PROPOSAL_TOOL_NAME,
            "description": "受控单步提案",
            "parameters": {"type": "object", "required": ["action", "arguments"], "properties": {}},
        },
        "promptHint": "hint",
    }

    # 1. Ordinary chat with proposals + streamable=True streams immediately and keeps firstTokenAt.
    opened_stream = dict(OPENED, streamable=True, proposals=proposal_bundle)
    session_chat = Session(opened_stream, ALLOWED, ALLOWED)
    deltas = []

    async def gen_ordinary(system, history, check, *, on_delta=None, proposal_tool=None):
        assert system == SYSTEM_WITH_PROPOSAL
        assert proposal_tool == proposal_bundle["tool"]
        assert on_delta is not None
        await check()
        await on_delta("你好")
        return "你好"

    assert run(
        session_chat, endpoint="workspace:nanobot-office:u1", key="shared:web-1",
        generate=gen_ordinary, on_delta=deltas.append,
    ) == "你好"
    assert deltas == ["你好"]
    assert session_chat.actions == ["open", "check", "finish"]
    assert "firstTokenAt" in session_chat.calls[-1][1]

    # 2. Proposal -> Central returns mode="direct" with rotated snapshot S2 -> single model call, finishes on S2.
    session_direct = Session(
        opened_stream,
        ALLOWED,
        {"mode": "direct", "turnId": "turn", "snapshotId": "snapshot-2", "directReply": "已查完：0条匹配"},
        ALLOWED,
    )

    async def gen_propose_direct(system, history, check, *, on_delta=None, proposal_tool=None):
        assert proposal_tool == proposal_bundle["tool"]
        await check()
        return ProposalCall(action="oa_pending_lookup", arguments={"title_keyword": "验收样本甲"})

    assert run(
        session_direct, endpoint="workspace:nanobot-office:u1", key="shared:web-2",
        generate=gen_propose_direct, on_delta=deltas.append,
    ) == "已查完：0条匹配"
    assert session_direct.actions == ["open", "check", "propose", "finish"]
    assert session_direct.calls[2][1]["snapshotId"] == "snapshot"
    assert session_direct.calls[3][1]["snapshotId"] == "snapshot-2"
    assert "firstTokenAt" not in session_direct.calls[3][1]

    # 3. Proposal -> Central returns mode="synthesize" -> check(attempt=2, S2, loadedHash) + tool-free synth pass.
    synth_sys = "中央核准日志证据：蓝湾资料"
    synth_bytes = 2048 + len("当前问题".encode()) + len(synth_sys.encode())
    session_synth = Session(
        opened_stream,
        ALLOWED,
        {
            "mode": "synthesize",
            "turnId": "turn",
            "snapshotId": "snapshot-2",
            "history": [],
            "skillSystem": synth_sys,
            "inputBytes": synth_bytes,
            "streamable": False,
        },
        ALLOWED,
        ALLOWED,
    )
    gen_calls = []

    async def gen_propose_synth(system, history, check, *, on_delta=None, proposal_tool=None):
        gen_calls.append((system, history, on_delta is not None, proposal_tool is not None))
        await check()
        if len(gen_calls) == 1:
            return ProposalCall(action="taihua_log_query", arguments={"date": "2026-08-30", "purpose": "review"})
        return "总结：推进了蓝湾资料。"

    assert run(
        session_synth, endpoint="workspace:nanobot-office:u1", key="shared:web-3",
        generate=gen_propose_synth, on_delta=deltas.append,
    ) == "总结：推进了蓝湾资料。"
    assert session_synth.actions == ["open", "check", "propose", "check", "finish"]
    assert session_synth.calls[3][1]["attempt"] == 2
    assert session_synth.calls[3][1]["snapshotId"] == "snapshot-2"
    assert session_synth.calls[3][1]["loadedHash"] == sha256(synth_sys.encode("utf-8")).hexdigest()
    assert gen_calls == [
        (SYSTEM_WITH_PROPOSAL, HISTORY, True, True),
        (synth_sys, [], False, False),
    ]

    # 4. Security guards: unoffered action, unchanged snapshot, or 2nd proposal in synthesize -> STOPPED!
    session_unoffered = Session(opened_stream, ALLOWED, ALLOWED)

    async def gen_unoffered(system, history, check, *, on_delta=None, proposal_tool=None):
        await check()
        return ProposalCall(action="authorize", arguments={})

    assert run(session_unoffered, generate=gen_unoffered) == STOPPED
    assert session_unoffered.actions == ["open", "check", "stop"]

    session_same_snap = Session(
        opened_stream,
        ALLOWED,
        {"mode": "direct", "turnId": "turn", "snapshotId": "snapshot", "directReply": "伪造未轮换"},
        ALLOWED,
    )
    assert run(session_same_snap, generate=gen_propose_direct) == STOPPED
    assert session_same_snap.actions == ["open", "check", "propose", "stop"]

    session_loop = Session(
        opened_stream,
        ALLOWED,
        {
            "mode": "synthesize",
            "turnId": "turn",
            "snapshotId": "snapshot-2",
            "history": [],
            "skillSystem": synth_sys,
            "inputBytes": synth_bytes,
            "streamable": False,
        },
        ALLOWED,
        ALLOWED,
    )

    async def gen_recursive(system, history, check, *, on_delta=None, proposal_tool=None):
        await check()
        return ProposalCall(action="taihua_log_query", arguments={})

    assert run(session_loop, generate=gen_recursive) == STOPPED
    assert session_loop.actions == ["open", "check", "propose", "check", "stop"]
