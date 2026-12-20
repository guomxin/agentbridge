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
        ("open", dict(scope, message="当前问题", hasExtras=False, skillProtocol=1, inputBudget=88000, contextProtocol=1)),
        ("open", dict(scope, message="当前问题", hasExtras=False, skillProtocol=1, inputBudget=88000, contextProtocol=1)),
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
    {"history":[{"prompt":"输入"*13000, "answer":"正文"*12000}]},
    {"skillSystem":"原文"*16500},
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
