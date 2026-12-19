"""The dedicated NanoBot OAuth provider must only receive centrally checked text."""
import asyncio
import sys
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path
from types import SimpleNamespace

import pytest

MODEL = "openai-codex/gpt-5.6-sol"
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

    def run():
        return asyncio.run(bridge.conversation_completion(config, "中央约束", HISTORY, "本次问题", check))

    route.run, route.events, route.defaults = run, events, defaults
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
