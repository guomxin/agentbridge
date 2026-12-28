"""Native NanoBot qualification. Run this file with NanoBot 0.4.2 for SDK-only probes."""
import asyncio
from copy import deepcopy
from importlib.metadata import version
import json
from pathlib import Path
import sys
from types import SimpleNamespace
from unittest.mock import patch

BRIDGE = Path(__file__).resolve().parents[1] / "integrations/nanobot-agentbridge"
sys.path.insert(0, str(BRIDGE))

TOOL = {"name": "yuque_document_search", "description": "Search the selected book.",
        "parameters": {"type": "object", "properties": {"query": {"type": "string"}},
                       "required": ["query"], "additionalProperties": False}}
CALLS = [{"nativeId": f"call_{i}", "key": TOOL["name"], "args": {"query": query}}
         for i, query in enumerate(("alpha", "beta"))]
RESULTS = [{"nativeId": call["nativeId"], "content": "matched " + call["args"]["query"]}
           for call in CALLS]
MODEL = "openai-codex/gpt-5.6-sol"


async def _sdk_baseline():
    """Trace actual 0.4.2 parsers and serializers using synthetic objects only."""
    from nanobot.providers.openai_compat_provider import OpenAICompatProvider as Chat
    from nanobot.providers.openai_codex_provider import OpenAICodexProvider as Responses
    from nanobot.providers.openai_responses.parsing import consume_responses_events

    assert version("nanobot-ai") == "0.4.2"
    tools = [{"type": "function", "function": TOOL}]
    calls = [{"type": "function", "id": c["nativeId"], "function": {
        "name": c["key"], "arguments": json.dumps(c["args"])}} for c in CALLS]
    # Simulate reversed service completion. Replay in provider-request order.
    done = {r["nativeId"]: r["content"] for r in reversed(RESULTS)}
    messages = [
        {"role": "system", "content": "isolation"}, {"role": "user", "content": "lookup"},
        {"role": "assistant", "content": None, "tool_calls": calls},
        *[{"role": "tool", "tool_call_id": c["id"], "content": done[c["id"]]} for c in calls],
    ]
    chat = Chat(default_model="agentbridge-sdk-probe", provider_name="custom")
    data = chat._build_kwargs(messages, tools, None, 100, 0.0, None, "auto")
    assert data["messages"] == messages and data["tools"] == tools
    chunks = [{"choices": [{"delta": {"tool_calls": [
        {**tc, "index": i} for i, tc in enumerate(calls)]}, "finish_reason": "tool_calls"}]}]
    parsed = Chat._parse_chunks(chunks)
    assert [c.id for c in parsed.tool_calls] == ["call_0", "call_1"]
    # The SDK repairs duplicate IDs. The bridge must check the raw stream as well.
    chunks[0]["choices"][0]["delta"]["tool_calls"][1]["id"] = "call_0"
    assert Chat._parse_chunks(chunks).tool_calls[1].id != "call_0"
    oauth = Responses(default_model=MODEL)
    args = dict(state=None, provider=oauth._responses_state_provider(), model="gpt-5.6-sol",
                tools=tools, tool_choice="auto")
    body = oauth._responses.prepare(messages, **args).body
    assert body["store"] is False and "previous_response_id" not in body
    assert [x.get("call_id") for x in body["input"]] == [None, "call_0", "call_1", "call_0", "call_1"]
    assert [x["output"] for x in body["input"][-2:]] == ["matched alpha", "matched beta"]

    async def events():
        for i, call in enumerate(calls):
            yield {"type": "response.output_item.done", "item": {
                "type": "function_call", "id": f"fc_{i}", "call_id": call["id"], **call["function"]}}
        yield {"type": "response.completed", "response": {"status": "completed"}}

    _, parsed, _, _, _ = await consume_responses_events(events())
    assert [x.id for x in parsed] == ["call_0|fc_0", "call_1|fc_1"]
    await chat.aclose()
    await oauth.aclose()


def _view(step=1):
    return {
        "version": 1, "step": step, "catalogRevision": "cat-1", "prompt": "find",
        "system": "authorized", "history": [{"prompt": "first", "answer": "second"}],
        "tools": [deepcopy(TOOL)], "groups": [] if step == 1 else [
            {"calls": deepcopy(CALLS), "results": deepcopy(RESULTS)}],
    }


async def _sdk_adapter(chat):
    """Pinned SDK, no network. The real transport sees only an isolated payload."""
    import httpx
    from openai import AsyncOpenAI
    from nanobot.providers import openai_codex_provider as codex
    from nanobot.providers.openai_responses import consume_responses_events
    from nanobot_agentbridge import native_provider as native

    model = "agentbridge-sdk-probe" if chat else MODEL
    route = dict(model=("custom/" + model if chat else model), mode="nativeStep",
                 protocol="chat" if chat else "responses")
    preset = SimpleNamespace(model=model, fallback_models=["private-legacy"])
    config = SimpleNamespace(agents=SimpleNamespace(defaults=preset), resolve_preset=lambda: preset)
    trace = []

    async def check():
        trace.append("check")

    async def chat_transport(request):
        body = json.loads(request.content)
        trace.append(body)
        if len(trace) == 2:
            return httpx.Response(429, json={"error": {"message": "retry synthetic model", "type": "rate_limit"}})
        if body["messages"][-1]["role"] == "tool":
            delta = {"content": "ok"}
            reason = "stop"
        else:
            delta = {"tool_calls": [{"index": index, "type": "function", "id": item["nativeId"],
                                     "function": {"name": item["key"], "arguments": json.dumps(item["args"])}}
                                    for index, item in enumerate(CALLS)]}
            reason = "tool_calls"
        chunk = {"id": "syn", "object": "chat.completion.chunk", "created": 1, "model": model,
                 "choices": [{"index": 0, "delta": delta, "finish_reason": reason}]}
        return httpx.Response(200, headers={"content-type": "text/event-stream"},
                              text="data: " + json.dumps(chunk) + "\n\ndata: [DONE]\n\n")

    async def responses_transport(url, headers, body, **kwargs):
        trace.append(deepcopy(body))

        async def events():
            if body["input"][-1].get("type") == "function_call_output":
                yield {"type": "response.output_text.delta", "delta": "ok"}
            else:
                for index, item in enumerate(CALLS):
                    yield {"type": "response.output_item.done", "item": {
                        "type": "function_call", "id": f"fc_probe_{index}", "call_id": item["nativeId"],
                        "name": item["key"], "arguments": json.dumps(item["args"])}}
            yield {"type": "response.completed", "response": {"status": "completed"}}

        content, calls, reason, _, _ = await consume_responses_events(
            events(), on_tool_call_delta=kwargs["on_tool_call_delta"])
        return codex.LLMResponse(content=content, tool_calls=calls, finish_reason=reason)

    async def stalled_check():
        trace.append("stalled")
        raise TimeoutError

    for step in (1, 2, 3, 4):
        if chat:
            provider = native.OpenAICompatProvider(default_model=model, provider_name="custom")
            provider._client = AsyncOpenAI(api_key="fixture", max_retries=0, base_url="http://127.0.0.1/v1",
                                           http_client=httpx.AsyncClient(transport=httpx.MockTransport(chat_transport)))
        else:
            provider = native.OpenAICodexProvider(default_model=model)
        with (
            patch.object(native, "make_provider", return_value=provider),
            patch.object(provider, "_sleep_with_heartbeat"),
            patch.object(codex, "get_codex_token", return_value=SimpleNamespace(account_id="fixture", access="fixture")),
            patch.object(codex, "_request_codex", responses_transport),
        ):
            if step == 4:
                try:
                    await native.native_completion(config, route, _view(), stalled_check)
                except TimeoutError:
                    assert trace.pop() == "stalled" and "stalled" not in trace
                    continue
                raise AssertionError("Central timeout was lost at the SDK retry boundary")
            view = _view(step)
            if step == 2:
                view["materials"] = [{"text": "第 2 页", "image": "/9j/QQ=="}, {"text": "表格", "image": ""}]
            if step == 3:
                view["tools"] = []
            answer = await native.native_completion(config, route, view, check)
            assert answer == (CALLS if step == 1 else "ok")
    assert trace[::2] == ["check"] * (4 if chat else 3)
    assert not trace[-1].get("tools")
    req = trace[-3]
    assert req["tools"] and not req.get("store") and "previous_response_id" not in req
    current = (req.get("messages") or req.get("input"))[3 if chat else 2]["content"]
    assert [p.get("text") for p in current] == ["find", "第 2 页", None, "表格"]
    image = current[2]["image_url"]
    assert (image["url"] if chat else image) == "data:image/jpeg;base64,/9j/QQ=="
    if chat:
        assert [x["tool_call_id"] for x in req["messages"][-2:]] == ["call_0", "call_1"]
    else:
        assert [x["call_id"] for x in req["input"][-4:]] == ["call_0", "call_1", "call_0", "call_1"]


if __name__ == "__main__":
    asyncio.run(_sdk_baseline())
    asyncio.run(_sdk_adapter(True))
    asyncio.run(_sdk_adapter(False))
    print("NanoBot 0.4.2: Chat and Responses isolation + nativeStep transport passed")


class _Session:
    def __init__(self, *, waiting=False, corrupt=None, deny=None, direct=False, lost=False):
        self.events = []
        self.waiting = waiting
        self.lost = lost
        self.corrupt = corrupt
        self.deny = deny
        self.direct = direct

    async def call_tool(self, name, arguments, *, meta):
        assert name == "agentbridge_host_conversation"
        self.events.append(deepcopy(arguments))
        action, data = arguments["action"], arguments["data"]
        if action == "open":
            reply = dict(mode="shared", streamable=False, history=[], turnId="t", snapshotId="s1",
                         toolSession=_view())
            if self.corrupt in ("prompt", "fields", "proposals", "duplicate", "history"):
                if self.corrupt == "prompt":
                    reply["toolSession"]["prompt"] = "untrusted"
                elif self.corrupt == "fields":
                    reply["toolSession"]["previous_response_id"] = "foreign"
                elif self.corrupt == "proposals":
                    reply["proposals"] = {}
                elif self.corrupt == "duplicate":
                    reply["toolSession"]["tools"].append(TOOL)
                else:
                    reply["toolSession"]["history"][0]["injected"] = "previous run"
        elif action in ("toolStep", "toolStatus"):
            if action == "toolStep" and self.lost:
                raise TimeoutError()
            if action == "toolStep" and self.waiting:
                reply = dict(mode="waiting")
            elif self.direct:
                reply = dict(mode="direct", snapshotId="s2", turnId="t", directReply="verify login")
            else:
                view = _view(2)
                reply = dict(mode="continue", snapshotId="s2", turnId="t", toolSession=view)
                if self.corrupt == "result":
                    view["groups"][0]["results"].reverse()
                if self.corrupt == "arguments":
                    view["groups"][0]["calls"][0]["args"]["query"] = "replaced"
                if self.corrupt == "missing":
                    view["groups"][0]["results"].pop()
                if self.corrupt == "stale":
                    reply["snapshotId"] = "s1"
                if self.corrupt == "final":
                    reply["mode"] = "final_only"
                    view["tools"] = []
        else:
            reply = dict(allowed=action != "check" or data["attempt"] != self.deny)
        return SimpleNamespace(isError=False, structuredContent=reply)

    @property
    def actions(self):
        return [ev["action"] for ev in self.events]


def _run(session, *, generate=None, native=True, endpoint="web:1", message="find"):
    from nanobot_agentbridge.shared_conversation import shared_turn

    async def complete(system, history, check, *, native):
        assert native["history"] == history and native["system"] == system
        await check()
        return deepcopy(CALLS) if native["step"] == 1 else "ok"

    route = dict(model="custom/agentbridge-sdk-probe", protocol="chat", mode="nativeStep")
    return asyncio.run(shared_turn(
        session, {}, level="L3", version=1, key="shared:web", run="run", endpoint=endpoint,
        message=message, extras=False, generate=generate or complete, native_route=route if native else None,
        on_delta=lambda _: (_ for _ in ()).throw(AssertionError("unverified streaming")),
    ))


def test_nanobot_and_pi_open_full_once_and_check_body_at_every_step():
    from nanobot_agentbridge.shared_conversation import STOPPED
    raw = "/once noSend,previewOnly find"
    session = _Session()
    assert _run(session, endpoint="telegram:1:2", message=raw) == "ok"
    assert session.events[0]["data"]["message"] == raw
    assert session.actions == ["open", "check", "toolStep", "check", "finish"]
    for message in (raw + " changed", "/once noSend,noSend find", "/once previewOnly /status"):
        session = _Session()
        assert _run(session, endpoint="telegram:1:2", message=message) == STOPPED
        assert "check" not in session.actions
    assert _run(_Session(), endpoint="telegram:1:2", message=raw, native=False) == STOPPED


def test_native_waiting_lost_receipt_and_direct():
    from hashlib import sha256
    for opts in ({"waiting": True}, {"lost": True}, {"direct": True}, {"corrupt": "final"}):
        for endpoint in ("web:1", "telegram:1:2"):
            session = _Session(**opts)
            assert _run(session, endpoint=endpoint) == ("verify login" if session.direct else "ok")
            assert session.actions.count("toolStep") == 1
            assert session.actions[-1] == "finish"
            data = [item["data"] for item in session.events]
            assert data[0]["toolProtocol"] == 1 and data[0]["toolRoute"]["mode"] == "nativeStep"
            assert data[1]["attempt"] == 1 and data[1]["step"] == 1
            payload = json.dumps(_view(), ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()
            assert data[1]["payloadDigest"] == sha256(payload).hexdigest()
            assert data[1]["loadedHash"] == sha256(b"authorized").hexdigest()
            assert len({c["callId"] for c in data[2]["calls"]}) == 2
            assert data[2]["batchId"] and data[2]["snapshotId"] == "s1"
            if session.waiting or session.lost:
                assert session.actions[3] == "toolStatus" and data[2] == data[3]
            assert data[-1]["attempt"] == (1 if session.direct else 2)
            assert data[-1]["snapshotId"] == "s2"


def test_native_no_unpaired_tools_or_extra_material():
    from nanobot_agentbridge.shared_conversation import STOPPED

    for kind in ("prompt", "fields", "proposals", "duplicate", "history", "result", "arguments", "missing", "stale"):
        session = _Session(corrupt=kind)
        assert _run(session) == STOPPED
        assert session.actions[-1] == "stop" and "finish" not in session.actions
        assert session.actions.count("check") == int(kind in ("result", "arguments", "missing", "stale"))
    session = _Session()
    assert _run(session, native=False) == STOPPED
    assert session.actions == ["open", "stop"] and "toolProtocol" not in session.events[0]["data"]


def test_native_invalid_group_and_retry_denial_are_sticky():
    from nanobot_agentbridge.shared_conversation import STOPPED

    for bad in ([CALLS[0], CALLS[0]], [], [dict(CALLS[0], subject="private")],
                [dict(CALLS[0], key="unlisted")], [CALLS[0], dict(CALLS[1], nativeId="")]):
        async def generate(system, history, check, *, native):
            await check()
            return bad

        session = _Session()
        assert _run(session, generate=generate) == STOPPED
        assert session.actions == ["open", "check", "stop"]

    async def retry(system, history, check, *, native):
        for _ in range(3):
            try:
                await check()
            except Exception:
                pass
        return CALLS

    session = _Session(deny=2)
    assert _run(session, generate=retry) == STOPPED
    assert session.actions == ["open", "check", "check", "stop"]

    session = _Session(deny=2)
    assert _run(session) == STOPPED
    assert session.actions == ["open", "check", "toolStep", "check", "stop"]


def test_native_long_chain_uses_new_authorized_view_each_attempt():
    def calls(step):
        return [dict(call, nativeId=f"{step}_{call['nativeId']}") for call in CALLS]

    class LongSession(_Session):
        async def call_tool(self, name, arguments, *, meta):
            reply = await super().call_tool(name, arguments, meta=meta)
            if arguments["action"] == "toolStep":
                step = arguments["data"]["step"] + 1
                view = _view(step)
                view["groups"][0]["calls"] = calls(step - 1)
                for call, result in zip(calls(step - 1), view["groups"][0]["results"], strict=True):
                    result["nativeId"] = call["nativeId"]
                view["groups"][0]["results"][0]["content"] = f"new evidence {step}"
                reply.structuredContent.update(toolSession=view, snapshotId=f"s{step}")
            return reply

    async def generate(system, history, check, *, native):
        await check()
        n = native["step"]
        if n > 1:
            assert native["groups"][0]["results"][0]["content"] == f"new evidence {n}"
        return "done" if n == 17 else calls(n)

    session = LongSession()
    assert _run(session, generate=generate) == "done"
    assert session.actions.count("check") == 17 and session.actions.count("toolStep") == 16
