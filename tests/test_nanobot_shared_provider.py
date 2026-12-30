"""The dedicated NanoBot OAuth provider must only receive centrally checked text."""
import asyncio
import sys
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path
from types import SimpleNamespace

import pytest

MODEL = "openai-codex/gpt-6.2-sol"
HISTORY = [{"prompt": "问题", "answer": "答复"}]


@pytest.fixture
def sdk(monkeypatch):
    events = []

    class OAuth:
        provider_name = "openai_codex"

        def __init__(self):
            self._extra_body = {}
            self.retry = {}

        def get_default_model(self):
            return MODEL

        async def chat_stream_with_retry(self, **options):
            await self.chat_stream(**options)
            return await self.chat_stream(**{**options, **self.retry})

        async def chat_stream(self, **options):
            events.append(options)
            return SimpleNamespace(finish_reason="stop", tool_calls=[], content="回答", provider_state="native")

    class Compat(OAuth):
        preferred_api = "chat_completions"
        search = False

        def _model_api_capabilities(self, model, effort):
            return SimpleNamespace(preferred_api=self.preferred_api)

        def _hosted_web_search_enabled(self):
            return self.search

    route = SimpleNamespace(provider=OAuth(), compat=Compat())
    for module, attributes in [
        ("factory", {"make_provider": lambda _: route.provider}),
        ("openai_compat_provider", {"OpenAICompatProvider": Compat}),
        ("openai_codex_provider", {"OpenAICodexProvider": OAuth}),
    ]:
        monkeypatch.setitem(sys.modules, "nanobot.providers." + module, SimpleNamespace(**attributes))
    path = Path(__file__).resolve().parents[1] / "integrations/nanobot-agentbridge/nanobot_agentbridge/provider.py"
    spec = spec_from_file_location("isolated_nanobot_provider", path)
    bridge = module_from_spec(spec)
    spec.loader.exec_module(bridge)
    defaults = SimpleNamespace(model=MODEL, fallback_models=["other"])
    config = SimpleNamespace(agents=SimpleNamespace(defaults=defaults), resolve_preset=lambda: defaults)

    async def check():
        events.append("check")
        if getattr(route.provider, "revoked", False) and len(events) > 1:
            raise PermissionError()

    def run(*, on_delta=None, page=None, proposal_tool=None):
        kwargs = {}
        if on_delta is not None:
            kwargs["on_delta"] = on_delta
        if page is not None:
            kwargs["page"] = page
        if proposal_tool is not None:
            kwargs["proposal_tool"] = proposal_tool
        return asyncio.run(bridge.conversation_completion(config, "中央约束", HISTORY, "本次问题", check, **kwargs))

    route.run, route.events, route.defaults, route.bridge = run, events, defaults, bridge
    return route


def test_oauth_rechecks_every_stateless_attempt(sdk):
    assert sdk.run() == "回答"
    expected = {"model": MODEL, "tools": None, "tool_choice": "none", "messages": [
        {"role": "system", "content": "中央约束"}, {"role": "user", "content": "问题"},
        {"role": "assistant", "content": "答复"}, {"role": "user", "content": "本次问题"},
    ]}
    assert sdk.events == ["check", expected, "check", expected]
    assert sdk.defaults.fallback_models == []


def test_oauth_retry_cannot_bypass_revocation(sdk):
    sdk.provider.revoked = True
    with pytest.raises(PermissionError):
        sdk.run()
    assert len(sdk.events) == 3 and sdk.events[-1] == "check"


@pytest.mark.parametrize("retry", [
    {"provider_context": {"session_id": "other"}}, {"model": "other"}, {"tools": ["native"]},
    {"tool_choice": "auto"}, {"messages": [{"role": "system", "content": "extra"}]},
])
def test_oauth_rejects_altered_retry_before_request(sdk, retry):
    sdk.provider.retry = retry
    with pytest.raises(ValueError, match="Unexpected"):
        sdk.run()
    assert len(sdk.events) == 2


@pytest.mark.parametrize("alter", ["body", "provider", "model"])
def test_oauth_rejects_overrides_and_unreviewed_routes(sdk, alter):
    if alter == "body":
        sdk.provider._extra_body = {"previous_response_id": "other"}
    elif alter == "provider":
        sdk.provider.provider_name = "custom"
    else:
        sdk.defaults.model = "other"
    with pytest.raises(ValueError, match="Unsupported"):
        sdk.run()
    assert not sdk.events


@pytest.mark.parametrize("search", [True, False])
def test_generic_responses_and_hosted_tools_remain_blocked(sdk, search):
    sdk.provider = sdk.compat
    sdk.provider.search = search
    if not search:
        sdk.provider.preferred_api = "responses"
    with pytest.raises(ValueError, match="chat completions"):
        sdk.run()
    assert not sdk.events


def test_streamable_oauth_emits_first_delta_immediately_throttles_and_blocks_retry(sdk):
    # All chunks in this burst arrive inside one window, even on a busy runner.
    # Override the isolated provider's clock only, leaving asyncio's clock alone.
    sdk.bridge.time = SimpleNamespace(monotonic=lambda: 10.0)
    emitted = []

    async def chat_stream_once(**options):
        sdk.events.append(options)
        cb = options["on_content_delta"]
        assert callable(cb)
        await cb("首")
        # Immediate first visible delta must already be delivered before later chunks.
        assert emitted == ["首"]
        await cb("段")
        await cb("后")
        await cb("续")
        return SimpleNamespace(finish_reason="stop", tool_calls=[], content="首段后续", provider_state="native")

    async def single_call(**options):
        return await sdk.provider.chat_stream(**options)

    sdk.provider.chat_stream = chat_stream_once
    sdk.provider.chat_stream_with_retry = single_call
    assert sdk.run(on_delta=emitted.append) == "首段后续"
    assert emitted[0] == "首"
    assert "".join(emitted) == "首段后续"
    # Coalesced rapid chunks into at most 2 emits (immediate first + flushed tail).
    assert len(emitted) == 2

    # Retrying after any delta has streamed MUST fail closed before a second request.
    emitted.clear()
    sdk.events.clear()

    async def retry_after_stream(**options):
        await sdk.provider.chat_stream(**options)
        return await sdk.provider.chat_stream(**options)

    sdk.provider.chat_stream_with_retry = retry_after_stream
    with pytest.raises(RuntimeError, match="Cannot retry after streaming"):
        sdk.run(on_delta=emitted.append)
    assert emitted == ["首"]
    assert sdk.events.count("check") == 1


@pytest.mark.parametrize("gap", [0.064, 0.066])
def test_streamable_flush_window_and_final_tail(sdk, gap):
    now = 10.0
    sdk.bridge.time = SimpleNamespace(monotonic=lambda: now)
    emitted = []

    async def burst():
        nonlocal now
        stream = sdk.bridge._DeltaCoalescer(emitted.append)
        await stream.push("首")
        now += gap
        await stream.push("段")
        assert emitted == (["首"] if gap < 0.065 else ["首", "段"])
        await stream.push("后续")
        await stream.close(flush=True)

    asyncio.run(burst())
    assert emitted == (["首", "段后续"] if gap < 0.065 else ["首", "段", "后续"])


def test_streamable_drops_tail_on_incomplete_and_rejects_media_page(sdk):
    sdk.bridge.time = SimpleNamespace(monotonic=lambda: 10.0)
    emitted = []

    async def incomplete_stream(**options):
        cb = options["on_content_delta"]
        await cb("首")
        await cb("残片")
        return SimpleNamespace(finish_reason="length", tool_calls=[], content="首残片", provider_state="native")

    async def single_call(**options):
        return await sdk.provider.chat_stream(**options)

    sdk.provider.chat_stream = incomplete_stream
    sdk.provider.chat_stream_with_retry = single_call
    with pytest.raises(RuntimeError, match="Incomplete shared reply"):
        sdk.run(on_delta=emitted.append)
    assert emitted == ["首"]

    with pytest.raises(ValueError, match="media pages cannot stream"):
        sdk.run(on_delta=emitted.append, page={"prompt": "x", "proof": {}})


@pytest.mark.parametrize("retry", [
    {"on_content_delta": lambda _x: None},
    {"on_thinking_delta": lambda _x: None},
    {"on_tool_call_delta": lambda _x: None},
])
def test_non_streamable_rejects_injected_stream_callbacks(sdk, retry):
    sdk.provider.retry = retry
    with pytest.raises(ValueError, match="Unexpected"):
        sdk.run()
    assert len(sdk.events) == 2


def test_virtual_proposal_tool_preserves_streaming_and_captures_single_proposal(sdk):
    tool = {
        "name": "agentbridge_propose_action",
        "description": "受控单步提案工具",
        "parameters": {
            "type": "object",
            "required": ["action", "arguments"],
            "properties": {
                "action": {"type": "string", "enum": ["oa_pending_lookup"]},
                "arguments": {"type": "object"},
            },
        },
    }
    emitted = []

    async def single_call(**options):
        return await sdk.provider.chat_stream(**options)

    # 1. Ordinary reply WITH proposal_tool + on_delta streams first token immediately (0ms TTFT impact).
    async def ordinary_stream(**options):
        sdk.events.append(options)
        assert options["tool_choice"] == "auto"
        assert len(options["tools"]) == 1
        assert options["tools"][0]["function"]["name"] == "agentbridge_propose_action"
        cb = options["on_content_delta"]
        await cb("普")
        assert emitted == ["普"]
        await cb("通回答")
        return SimpleNamespace(finish_reason="stop", tool_calls=[], content="普通回答", provider_state="native")

    sdk.provider.chat_stream = ordinary_stream
    sdk.provider.chat_stream_with_retry = single_call
    assert sdk.run(on_delta=emitted.append, proposal_tool=tool) == "普通回答"
    assert emitted[0] == "普" and "".join(emitted) == "普通回答"

    # 2. Model invokes single virtual proposal tool -> returns ProposalCall without flushing deltas.
    emitted.clear()

    async def propose_call(**options):
        sdk.events.append(options)
        return SimpleNamespace(
            finish_reason="tool_calls",
            tool_calls=[SimpleNamespace(
                name="agentbridge_propose_action",
                arguments='{"action":"oa_pending_lookup","arguments":{"title_keyword":"验收样本甲"}}',
            )],
            content="",
            provider_state="native",
        )

    sdk.provider.chat_stream = propose_call
    outcome = sdk.run(on_delta=emitted.append, proposal_tool=tool)
    assert outcome.action == "oa_pending_lookup"
    assert outcome.arguments == {"title_keyword": "验收样本甲"}
    assert emitted == []

    # 3. Wrong tool name, multiple tool calls, malformed args, or page+proposal_tool fail closed.
    for bad_calls, finish in [
        ([SimpleNamespace(name="other_tool", arguments={"action": "oa_pending_lookup", "arguments": {}})], "tool_calls"),
        ([
            SimpleNamespace(name="agentbridge_propose_action", arguments={"action": "oa_pending_lookup", "arguments": {}}),
            SimpleNamespace(name="agentbridge_propose_action", arguments={"action": "oa_pending_lookup", "arguments": {}}),
        ], "tool_calls"),
        ([SimpleNamespace(name="agentbridge_propose_action", arguments="not-json")], "tool_calls"),
        ([SimpleNamespace(name="agentbridge_propose_action", arguments={"action": "oa_pending_lookup", "arguments": {}})], "length"),
    ]:
        async def bad_stream(**options):
            return SimpleNamespace(finish_reason=finish, tool_calls=bad_calls, content="", provider_state="native")

        sdk.provider.chat_stream = bad_stream
        with pytest.raises(RuntimeError):
            sdk.run(proposal_tool=tool)

    with pytest.raises(ValueError, match="media pages cannot propose"):
        sdk.run(page={"prompt": "x", "proof": {}}, proposal_tool=tool)
    with pytest.raises(ValueError, match="Invalid shared proposal tool"):
        sdk.run(proposal_tool={"name": "other", "description": "x", "parameters": {}})
