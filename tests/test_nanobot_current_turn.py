"""A resumed provider may derive the next user input from its private state."""
import asyncio
from dataclasses import dataclass
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path
import sys
from types import SimpleNamespace

import pytest


@dataclass(frozen=True)
class Context:
    conversation_state: tuple | None
    compaction: object = "prior"
    on_native_compaction: object = "prior"
    response_preset: str = "keep"
    session_id: str = "conversation"


@dataclass
class Response:
    provider_state: object
    provider_compaction_state: object
    finish_reason: str = "stop"
    content: str = "answer"


@pytest.mark.parametrize("multipart", [True, False])
@pytest.mark.parametrize("material", ["confirmed_page", None])
def test_ephemeral_receipts_do_not_resume_or_become_continuations(monkeypatch, multipart, material):
    root = Path(__file__).resolve().parents[1] / "integrations/nanobot-agentbridge"
    monkeypatch.syspath_prepend(str(root))
    history = {"role": "user", "content": "old question"}
    present = {"role": "user", "content": [{"type": "text", "text": "current"}] if multipart else "current"}
    messages = [{"role": "system", "content": "base"}, history, present]
    ctx = Context(conversation_state=(history, present))

    async def invoke(*, messages, provider_context):
        # Responses uses the cached history plus its unmodified pending delta when resuming.
        actual = provider_context.conversation_state or messages
        assert provider_context.response_preset == "keep" and provider_context.session_id == "conversation"
        assert "current" in str(actual)
        if material:
            assert material in str(actual) and "old question" not in str(actual)
            assert provider_context.compaction is None and provider_context.on_native_compaction is None
        else:
            assert provider_context is ctx and "old question" in str(actual)
        return Response(actual, actual)

    class Provider:
        chat_stream = staticmethod(invoke)

        async def chat_stream_with_retry(self, **kwargs):
            # The SDK dispatches through the per-attempt hook installed by CheckedProvider.
            return await self.chat_stream(**kwargs)

    factory = SimpleNamespace(make_provider=lambda _: Provider())
    monkeypatch.setitem(sys.modules, "nanobot.providers.factory", factory)
    spec = spec_from_file_location("nanobot_agentbridge.test_provider", root / "nanobot_agentbridge/provider.py")
    module = module_from_spec(spec)
    spec.loader.exec_module(module)
    checked = module.CheckedProvider(None)
    checked.skill_context = "confirmed guidance"
    checked.turn_material = material
    result = asyncio.run(checked.chat_stream_with_retry(messages=messages, provider_context=ctx))
    assert result.content == "answer"
    assert (result.provider_state is None) == bool(material)
    assert (result.provider_compaction_state is None) == bool(material)
    assert "confirmed_page" not in str(messages) and "confirmed_page" not in str(ctx)
    assert ctx.conversation_state == (history, present)
