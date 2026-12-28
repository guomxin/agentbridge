"""Timeout must survive SDK retry policy and the shared-turn cleanup boundary."""
import asyncio
from pathlib import Path
import sys
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "integrations/nanobot-agentbridge"))
from nanobot_agentbridge.shared_conversation import shared_turn
from nanobot_agentbridge.turn_transport import WorkerFailure


@pytest.mark.parametrize("raised", [False, True])
def test_sdk_does_not_reissue_a_timed_out_stream(monkeypatch, raised):
    responses = []

    class Provider:
        async def chat_stream(self, **kwargs):
            responses.append("request")
            if raised:
                raise TimeoutError("opaque")
            return SimpleNamespace(finish_reason="error", error_kind="timeout",
                                   content="opaque", error_should_retry=True)

        async def chat_stream_with_retry(self, **kwargs):
            try:
                response = await self.chat_stream(**kwargs)
            except TimeoutError:
                # SDK 0.4.2 also converts raw exceptions to retryable responses.
                response = SimpleNamespace(error_should_retry=True)
            if response.error_should_retry:
                return await self.chat_stream(**kwargs)
            return response

    from importlib.util import module_from_spec, spec_from_file_location
    spec = spec_from_file_location("nanobot_agentbridge._provider_probe",
                                   Path(__file__).resolve().parents[1] /
                                   "integrations/nanobot-agentbridge/nanobot_agentbridge/provider.py")
    module = module_from_spec(spec)
    monkeypatch.setitem(sys.modules, "nanobot.providers.factory", SimpleNamespace(make_provider=lambda _: Provider()))
    monkeypatch.setitem(sys.modules, "nanobot.providers.base", SimpleNamespace(LLMResponse=SimpleNamespace))
    spec.loader.exec_module(module)
    with pytest.raises(WorkerFailure) as error:
        asyncio.run(module.CheckedProvider(None).chat_stream_with_retry())
    assert responses == ["request"]
    assert error.value.category == "timeout"


def test_shared_timeout_cannot_become_a_successful_stop_message():
    actions = []

    async def rpc(_, args, **kwargs):
        actions.append(args["action"])
        return SimpleNamespace(isError=False, structuredContent=dict(
            mode="shared", turnId="turn", snapshotId="snapshot", history=[], allowed=True))

    async def generate(system, history, check):
        await check()
        raise TimeoutError("non-public")

    with pytest.raises(TimeoutError):
        asyncio.run(shared_turn(SimpleNamespace(call_tool=rpc), {}, level="L3", version=1,
                                endpoint="web", key="shared:test", run="run", message="body",
                                extras=False, generate=generate, report_timeout=True))
    assert actions == ["open", "check", "stop"]
