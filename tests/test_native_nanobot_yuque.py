"""B08 from real NanoBot L3 scope through central validation, execution and delivery.

Run pytest with NanoBot 0.4.2 on PYTHONPATH to also check Chat and Responses
HTTP payloads with real SDK providers. No model, OAuth or Yuque network calls.
"""
import asyncio
from hashlib import sha256
from importlib.util import find_spec
import json
import os
import time
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import httpx
import pytest

from agentbridge.core.endpoint_instances import instance_key
from tests.authorization_fixtures import PERMISSIONS, grant_permissions
from tests.support.native_tool_scenarios import OWNER, QUESTIONS, READ, SEARCH, base
from tests.test_native_six_endpoints import _deploy_pi, _enqueue_web, _register


PROMPT = dict(QUESTIONS)["B08"]
MODELS = {"chat": "custom/agentbridge-sdk-probe", "responses": "openai-codex/gpt-6.2-sol"}


def test_slow_preview_does_not_block_model_or_escape_turn(monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / "integrations/nanobot-agentbridge"))
    from nanobot_agentbridge import native_turn as native

    async def verify():
        ack, started, drained = asyncio.Event(), asyncio.Event(), asyncio.Event()
        previews = []

        async def call(session, meta, action, data):
            if action == "check":
                return {"allowed": True}
            previews.append((action, data["text"], data["attempt"]))
            started.set()
            await ack.wait()
            return {"allowed": True}

        async def generate(system, history, check, *, native, on_delta):
            await check()
            for part in "一二三":
                await on_delta(part)
            drained.set()
            return "一二三"

        monkeypatch.setattr(native, "_call", call)
        view = dict(version=1, step=1, catalogRevision="test", prompt="合计", system="核对",
                    tools=[], history=[], groups=[], materials=[dict(text="数量", image="")])
        reply = dict(mode="shared", answerOnly=True, history=[], streamable=False, toolSession=view)
        task = asyncio.create_task(native.native_turn(None, {}, {"endpointKey": "workspace:test"},
                                                      reply, "合计", generate))
        await asyncio.wait_for(started.wait(), 1)
        observed = drained.is_set(), task.done()
        ack.set()
        answer, _ = await task
        assert observed == (True, False)
        assert answer == "一二三" and previews == [("provisional", "一", 1)]

    asyncio.run(verify())


def _decide(results):
    """Only the synthetic Yuque side knows which device and document are relevant."""
    def call(key, **args):
        return [dict(nativeId=f"call_{len(results)}", key=key, args=args)]

    if not results:
        return call(SEARCH, query="安装手册")
    page = json.loads(results[-1])
    assert page["status"] == "succeeded"
    result = page["result"]
    if "content" in result:
        doc = result["document"]
        return f"《{doc['book']['name']}》的《{doc['title']}》#{doc['id']}，安装章节写明{result['content']}"
    item, = result["items"]
    if "slug" not in item:
        return call(SEARCH, query=item["title"] + " 安装")
    return call(READ, book=item["book"]["slug"], document=item["slug"])


def _sdk(monkeypatch, route, sends, *, answer_only=None):
    from nanobot.config.schema import Config
    from nanobot.providers import openai_codex_provider as codex
    from nanobot_agentbridge.native_provider import native_completion

    chat = route["protocol"] == "chat"
    model = route["model"].removeprefix("custom/")
    config = Config.model_validate({
        "agents": {"defaults": {"model": model, "provider": "custom" if chat else "openai_codex"}},
        "providers": {"custom": {"apiKey": "fixture", "apiBase": "http://127.0.0.1/v1"}},
    })

    async def transport(self, request):
        data = json.loads(request.content)
        assert "private-marker" not in request.content.decode()
        assert not data.get("store") and "previous_response_id" not in data
        sends.append(request.url.path)
        if chat:
            assert request.url.path.endswith("/chat/completions")
            assert data["messages"][1] == {"role": "user", "content": PROMPT}
            entries = [(m["tool_call_id"], m["content"]) for m in data["messages"] if m["role"] == "tool"]
        else:
            assert request.url.path.endswith("/responses") and data["parallel_tool_calls"] is True
            users = [entry for entry in data["input"] if entry.get("role") == "user"]
            assert users[-1]["content"][0]["text"] == PROMPT
            entries = [(m["call_id"], m["output"]) for m in data["input"] if m.get("type") == "function_call_output"]
        assert [i for i, _ in entries] == [f"call_{i}" for i in range(len(sends) - 1)]
        decision = answer_only or _decide([value for _, value in entries])
        answer = isinstance(decision, str)
        if not answer:
            item, = decision
            fn = dict(name=item["key"], arguments=json.dumps(item["args"]))
        if chat:
            delta = ({"content": decision} if answer else {"tool_calls": [
                dict(type="function", index=0, id=item["nativeId"], function=fn)]})
            events = [dict(id="fixture", object="chat.completion.chunk", created=1, model=model,
                           choices=[dict(index=0, delta=delta, finish_reason="stop" if answer else "tool_calls")])]
        else:
            event = (dict(type="response.output_text.delta", delta=decision) if answer else
                     dict(type="response.output_item.done", output_index=0, item=dict(
                         type="function_call", id=f"fc_{len(sends)}", call_id=item["nativeId"], **fn)))
            events = [event, dict(type="response.completed", response={"status": "completed"})]
        stream = "".join("data: " + json.dumps(event) + "\n\n" for event in events)
        return httpx.Response(200, headers={"content-type": "text/event-stream"},
                              text=stream + "data: [DONE]\n\n")

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", transport)
    monkeypatch.setattr(codex, "get_codex_token", lambda **_: SimpleNamespace(account_id="fixture", access="fixture"))

    async def generate(system, history, check, *, native, on_delta=None):
        return await native_completion(config, route, native, check, on_delta=on_delta)

    return generate


@pytest.mark.parametrize("protocol", ["adapter"] + (list(MODELS) if find_spec("nanobot") else []))
@pytest.mark.parametrize("device,document,limit", [("A31", 23, 10), ("B62", 58, 15)])
@pytest.mark.parametrize("channel", ["web", "telegram"])
def test_native_nanobot_yuque(tmp_path, monkeypatch, protocol, device, document, limit, channel):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / "integrations/nanobot-agentbridge"))
    wire = "chat" if protocol == "adapter" else protocol
    route = dict(model=MODELS[wire], protocol=wire, mode="nativeStep")
    sends = []

    async def generate(system, history, check, *, native):
        await check()
        assert {READ, SEARCH} <= {tool["name"] for tool in native["tools"]}
        assert "private-marker" not in json.dumps(native)
        return _decide([g["results"][0]["content"] for g in native["groups"]])

    if protocol != "adapter":
        generate = _sdk(monkeypatch, route, sends)
    _exercise(tmp_path, monkeypatch, "nanobot", route, device, document, limit, generate, channel)
    if protocol != "adapter":
        assert len(sends) == 4


def _exercise(tmp_path, monkeypatch, host_name, route, device, document, limit, generate, channel):
    """Shared real central B08 contract for the NanoBot and Pi provider probes."""
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / "integrations/nanobot-agentbridge"))
    from nanobot_agentbridge.shared_conversation import shared_turn

    seed = tmp_path / "session.key"
    seed.touch(mode=0o600)
    seed.write_bytes(os.urandom(32))
    monkeypatch.setenv("AGENTBRIDGE_SESSION_KEY_FILE", str(seed))
    service = base._service(str(tmp_path))
    grant_permissions(service.user_grants, OWNER, PERMISSIONS)
    if host_name == "pi":
        _deploy_pi(service, tmp_path, monkeypatch)
    host, token = _register(service, host_name)
    approval = dict(subject=OWNER, host=host_name, channel=channel, instance=host["hostInstanceId"],
                    version=host["hostVersion"], yuque=True, **route)
    monkeypatch.setenv("AGENTBRIDGE_CONVERSATION_TOOL_ROUTES", json.dumps([approval]))
    account = base._create_account(service, user_subject=OWNER, username="tooltest", endpoint_key=f"web:{host_name}:tooltest")
    eid, endpoint = account["endpoint_id"], account["endpoint_key"]
    key = base.turns.web_key(uuid4().hex)
    if channel == "telegram":
        eid, endpoint, key = host_name + "-private", "telegram:3:7", "tg:3:7:42"
    binding = dict(id=eid, instanceId=instance_key(host_name, host["hostInstanceId"])[1], channel=channel,
                   hostType=host_name, key=endpoint, credential=token, generation="test-only", label=host_name)
    routes = {eid: binding}
    monkeypatch.setattr(base.conv, "endpoints", lambda db, subject: routes if subject == OWNER else {})
    with base.store_transaction(service.workspace) as db:
        base.conv.initialize(db)
        base.heads.initialize(db)
        cid = base.conv.create(db, OWNER, f"{host_name} 工具隔离", routes, [eid])
        base.conv.point(db, OWNER, "web", cid)
        base.heads.activate(db, OWNER, routes)
        if channel == "web":
            _enqueue_web(db, service, binding, cid, account, key, message=PROMPT)
    if channel == "telegram":
        accepted = base._host_op(service, OWNER, token, host, endpoint, key, "receive",
                                 headProtocol=1, receivedAt=int(time.time()) + 2, kind="text",
                                 inputHash=sha256(PROMPT.encode()).hexdigest())
        assert accepted["mode"] == "shared"

    calls, actions = [], []
    doc = dict(id=document, title=f"{device} 安装手册", slug=f"doc-{document}",
               book=dict(slug="equipment", name="设备库"), ignored="private-marker")

    def invoke(**kwargs):
        assert kwargs["user_subject"] == OWNER and kwargs["host_type"] == host_name
        assert kwargs["host_run_id"] == key and kwargs["origin_endpoint_id"] == eid
        name, args = kwargs["capability_name"], kwargs["arguments"]
        calls.append((name, args))
        if name == "yuque.document.search":
            return dict(status="succeeded", result={"items": [
                {"title": device} if args["query"] == "安装手册" else doc]})
        assert name == "yuque.document.read"
        return dict(status="succeeded", result=dict(document=doc, content=f"预留 {limit} 厘米。"))

    monkeypatch.setattr(service, "invoke", invoke)

    async def call_tool(name, arguments, *, meta):
        assert name == "agentbridge_host_conversation"
        action = arguments["action"]
        actions.append(action)
        reply = base.turns.host_call(service.workspace, OWNER, token, host, action, arguments["data"], service=service)
        return SimpleNamespace(isError=False, structuredContent=reply)

    answer = asyncio.run(shared_turn(SimpleNamespace(call_tool=call_tool), {}, level="L3", version=1,
                                    endpoint=endpoint, key=key, run=key, message=PROMPT, extras=False,
                                    generate=generate, native_route=route))
    assert actions == ["open"] + ["check", "toolStep"] * 3 + ["check", "finish"]
    assert calls == [("yuque.document.search", {"query": "安装手册"}),
                     ("yuque.document.search", {"query": device + " 安装"}),
                     ("yuque.document.read", {"book": "equipment", "document": f"doc-{document}"})]
    assert answer == f"《设备库》的《{device} 安装手册》#{document}，安装章节写明预留 {limit} 厘米。"
    delivered = base._host_op(service, OWNER, token, host, endpoint, key, "deliver",
                              answerHash=sha256(answer.encode()).hexdigest())
    assert delivered["allowed"] is True


@pytest.mark.skipif(not find_spec("nanobot"), reason="Optional NanoBot SDK unavailable")
@pytest.mark.parametrize("protocol", ["chat", "responses"])
def test_tool_free_content_survives_sdk_callback_wrapping(monkeypatch, protocol):
    from unittest.mock import AsyncMock
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / "integrations/nanobot-agentbridge"))
    model = MODELS["chat"] if protocol == "chat" else "openai-codex/test-reviewed"
    generate = _sdk(monkeypatch, dict(model=model, protocol=protocol), [], answer_only="核对完成")
    callback, check = AsyncMock(), AsyncMock()
    view = dict(system="核对", prompt=PROMPT, history=[], tools=[], groups=[])
    assert asyncio.run(generate("核对", [], check, native=view, on_delta=callback)) == "核对完成"
    check.assert_awaited_once()
    callback.assert_awaited_once_with("核对完成")


@pytest.mark.parametrize("phase", ["generating", "draining", "provider_error"])
def test_stopping_shared_native_turn_reaps_blocked_preview(monkeypatch, phase):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / "integrations/nanobot-agentbridge"))
    from nanobot_agentbridge import native_turn as native

    async def verify():
        started, closed = asyncio.Event(), asyncio.Event()
        calls = []

        async def call(session, meta, action, data):
            calls.append(action)
            if action == "check":
                return {"allowed": True}
            started.set()
            try:
                await asyncio.Event().wait()
            finally:
                closed.set()

        async def generate(system, history, check, *, native, on_delta):
            await check()
            await on_delta("仅供预览")
            await started.wait()
            if phase == "generating":
                await asyncio.Event().wait()
            if phase == "provider_error":
                raise RuntimeError("provider closed")
            return "仅供预览"

        monkeypatch.setattr(native, "_call", call)
        view = dict(version=1, step=1, catalogRevision="test", prompt="合计", system="核对",
                    tools=[], history=[], groups=[], materials=[dict(text="数量", image="")])
        reply = dict(mode="shared", answerOnly=True, history=[], streamable=False, toolSession=view)
        job = asyncio.create_task(native.native_turn(None, {}, {"endpointKey": "workspace:test"},
                                                    reply, "合计", generate))
        await asyncio.wait_for(started.wait(), 1)
        await asyncio.sleep(0)
        if phase != "provider_error":
            job.cancel()
        done, pending = await asyncio.wait([job], timeout=0.5)
        assert job in done and not pending and closed.is_set()
        with pytest.raises(RuntimeError if phase == "provider_error" else asyncio.CancelledError):
            await job
        assert calls == ["check", "provisional"]

    asyncio.run(verify())
