"""Pi native protocol qualification. Model replies are synthetic. No user configuration is read."""

import asyncio
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
from unittest.mock import AsyncMock

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "integrations/pi-agentbridge"))
sys.path.insert(0, str(ROOT / "integrations/nanobot-agentbridge"))
from nanobot_agentbridge.turn_transport import WorkerFailure
from pi_agentbridge.runtime import PiRuntime


NODE = shutil.which("node")
SDK = Path(os.getenv("PI_SDK_DIR", Path.home() /
                     ".local/share/agentbridge/tools/pi-1.6.0/node_modules/@earendil-works/pi-coding-agent"))
pytestmark = pytest.mark.skipif(not NODE, reason="Pi requires Node")


def write_private(path, value):
    path.write_text(json.dumps(value, ensure_ascii=False))
    path.chmod(0o600)
    return str(path)


def isolated_model(tmp_path, provider="test-pi", api="openai-completions", base="http://127.0.0.1:1/v1"):
    model = {"id": "fixture", "input": ["text"], "contextWindow": 64000, "maxTokens": 8000}
    config = {"providers": {provider: {"api": api, "baseUrl": base, "apiKey": "fixture", "models": [model]}}}
    return {"provider": provider, "id": model["id"],
            "authFile": write_private(tmp_path / "auth.json", {}),
            "modelsFile": write_private(tmp_path / "models.json", config)}


# Batch 1. Check the pinned SDK independently of our implementation. Replace fetch
# before loading the SDK, then assert every physical request follows an approval.
PROBE = """
import {pathToFileURL} from 'node:url';
import assert from 'node:assert/strict';
globalThis.fetch = () => { throw Error("Unexpected network"); };
const {ModelRuntime} = await import(pathToFileURL(process.argv[1]));
const runtime = await ModelRuntime.create({
  authPath: "auth.json", modelsPath: "models.json", allowModelNetwork: false,
});
const model = runtime.getModel("test-pi", "fixture");
const tools = [{name:"yuque_document_search", description:"Search",
                parameters:{type:"object",properties:{query:{type:"string"}}}}];
const context = {systemPrompt:"Approved", tools,
                 messages:[{role:"user", content:"Compare", timestamp:1}]};
const seen = [], packets = [];
let mode = "pair", approvals = 0;
const send = () => runtime.completeSimple(model, context, {
  transport:"sse", maxRetries:0, cacheRetention:"none", disableContinuation:true,
  onProviderStreamEvent: event => packets.push(event),
  onPayload: payload => {
    if (mode === "denied") throw Error("Revoked");
    assert.equal(payload.tools[0].function.name, tools[0].name);
    approvals++;
    return payload;
  },
  fetch: async (_url, opts) => {
    assert.equal(approvals,seen.length+1);
    seen.push(JSON.parse(opts.body));
    if (mode === "rate") return new Response("Limited", {status:429});
    const calls = [0,1].map(index => ({id:"call_"+index, index, type:"function",
        function:{name:tools[0].name, arguments:JSON.stringify({query:String(index)})}}));
    const choices = [{index:0, delta:mode==="pair" ? {tool_calls:calls} : {content:"Done"},
                      finish_reason:mode==="pair" ? "tool_calls":"stop"}];
    return new Response("data: "+JSON.stringify({choices})+"\\n\\ndata: [DONE]\\n\\n",
                        {headers:{"Content-Type":"text/event-stream"}});
  },
});
const first = await send();
assert.equal(first.stopReason,"toolUse");
assert.deepEqual(first.content.map(c=>[c.id,c.arguments.query]),[["call_0","0"],["call_1","1"]]);
assert(packets.length > 0);
context.messages.push(first);
const reverseResults = new Map([["call_1","B"],["call_0","A"]]);
for (const {name,id} of first.content) context.messages.push({
  role:"toolResult", toolCallId:id, toolName:name, content:[{type:"text",text:reverseResults.get(id)}],
  isError:false, timestamp:2,
});
mode="answer";
assert.equal((await send()).stopReason,"stop");
assert.deepEqual(seen[1].messages.filter(m => m.role==="tool").map(m=>[m.tool_call_id,m.content]),
                 [["call_0","A"],["call_1","B"]]);
mode="rate";
assert.equal((await send()).stopReason,"error");
mode="denied";
assert.equal((await send()).stopReason,"error");
assert.equal(approvals,3);
assert.equal(seen.length,3);
"""


@pytest.mark.skipif(not (SDK / "dist/index.js").is_file(), reason="Optional pinned Pi SDK unavailable")
def test_pi_real_sdk_proof_approval_group_pairing_retry_and_revocation(tmp_path):
    assert json.loads((SDK / "package.json").read_text())["version"] == "1.6.0"
    isolated_model(tmp_path)
    subprocess.run([NODE, "--input-type=module", "-e", PROBE, str(SDK / "dist/index.js")],
                   cwd=tmp_path, env={"HOME": str(tmp_path), "PATH": "/usr/bin:/bin"},
                   timeout=30, check=True)

TOOL = {"name": "yuque_document_search", "description": "Search",
        "parameters": {"type": "object", "properties": {"query": {"type": "string"}}}}


def snapshot():
    return {"version": 1, "step": 1, "catalogRevision": "r1", "system": "系统提示",
            "history": [{"prompt": "历史问题", "answer": "历史答案"}],
            "prompt": "比较", "tools": [TOOL], "groups": []}


def invoke(runtime, native, check):
    return asyncio.run(runtime.invoke(
        "chat", system=native["system"], message=native["prompt"], history=native["history"],
        native=native, conversation_check=check,
    ))


# Real SDK and worker. The only substitution is the final physical send.
TRANSPORT = r"""
import fs from "node:fs";
import * as zlib from "node:zlib";
globalThis.fetch = async (_url, options) => {
  if (options.redirect !== "error") throw Error();
  const raw = options.body instanceof Uint8Array ? zlib.zstdDecompressSync(options.body).toString() : options.body;
  const sent = new URL("../sent", import.meta.url);
  fs.appendFileSync(sent, JSON.stringify(JSON.parse(raw))+"\n");
  fs.appendFileSync(new URL("../pids", import.meta.url), process.pid+"\n");
  const data = JSON.parse(fs.readFileSync(new URL("../reply", import.meta.url)));
  if ("exitCode" in data) process.exit(data.exitCode);
  if (data.delay) await new Promise(resolve => setTimeout(resolve, data.delay));
  if (data.networkError) throw new Error("synthetic-private-network");
  if (data.throttleFirst && fs.readFileSync(sent, "utf8").trim().split("\n").length === 1)
    return new Response("Limited", {status:429});
  if (data.status) return new Response("Failed", {status:data.status});
  const body = (data.events ?? data).map(event => "data: "+JSON.stringify(event)+"\n\n").join("")+"data: [DONE]\n\n";
  return new Response(body, {headers:{"Content-Type":"text/event-stream"}});
};
export const {ModelRuntime} = await import(sdk);
"""


def recorded_runtime(tmp_path, protocol):
    (tmp_path / "dist").mkdir()
    write_private(tmp_path / "package.json", {
        "name": "@earendil-works/pi-coding-agent", "version": "1.6.0", "type": "module",
    })
    source = f"const sdk={json.dumps((SDK / 'dist/index.js').as_uri())};\n" + TRANSPORT
    (tmp_path / "dist/index.js").write_text(source)
    if protocol == "responses":
        import base64
        model = isolated_model(tmp_path, "openai-codex", "openai-codex-responses")
        config = json.loads(Path(model["modelsFile"]).read_text())
        claims = json.dumps({"https://api.openai.com/auth": {"chatgpt_account_id": "fixture"}})
        config["providers"]["openai-codex"]["apiKey"] = "x." + base64.b64encode(claims.encode()).decode() + ".x"
        write_private(tmp_path / "models.json", config)
    else:
        model = isolated_model(tmp_path)
    runtime = PiRuntime({"nodePath": NODE, "sdkDir": tmp_path, "model": model}, tmp_path)
    asyncio.run(runtime.check())
    assert runtime.native_protocol == protocol
    return runtime


def packets(protocol, args, *, key=TOOL["name"], offset=0, answer="完成"):
    if protocol == "chat":
        delta = {"tool_calls": [
            {"index": i, "id": f"call_{offset + i}", "type": "function", "function": {"name": key, "arguments": a}}
            for i, a in enumerate(args)]} if args else {"content": answer}
        return [{"choices": [{"index": 0, "delta": delta, "finish_reason": "tool_calls" if args else "stop"}]}]
    events = []
    for i, a in enumerate(args):
        item = {"type": "function_call", "id": f"fc_{offset + i}", "call_id": f"call_{offset + i}", "name": key}
        events.extend([
            {"type": "response.output_item.added", "output_index": i, "item": {**item, "arguments": ""}},
            {"type": "response.output_item.done", "output_index": i, "item": {**item, "arguments": a}},
        ])
    if not args:
        message = {"type": "message", "id": "msg_0", "role": "assistant", "content": []}
        text = {"type": "output_text", "text": answer, "annotations": []}
        events.extend([
            {"type": "response.output_item.added", "output_index": 0, "item": message},
            {"type": "response.output_item.done", "output_index": 0, "item": {**message, "content": [text]}},
        ])
    return events + [{"type": "response.completed", "response": {"status": "completed", "output": []}}]


@pytest.mark.skipif(not (SDK / "dist/index.js").is_file(), reason="Optional pinned Pi SDK unavailable")
@pytest.mark.parametrize("protocol", ["chat", "responses"])
def test_pi_native_steps_use_single_approved_physical_send_and_pair_results(tmp_path, protocol):
    runtime = recorded_runtime(tmp_path, protocol)
    check = AsyncMock()
    view = snapshot()
    write_private(tmp_path / "reply", packets(protocol, ['{"query":"A"}', '{"query":"B"}']))
    calls = invoke(runtime, view, check)["nativeCalls"]
    assert calls == [{"nativeId": f"call_{i}", "key": TOOL["name"], "args": {"query": value}}
                     for i, value in enumerate("AB")]
    view.update(step=2, groups=[{"calls": calls, "results": [
        {"nativeId": f"call_{i}", "content": value} for i, value in enumerate("甲乙")]}], tools=[])
    write_private(tmp_path / "reply", packets(protocol, []))
    assert invoke(runtime, view, check)["text"] == "完成"
    assert check.await_count == 2
    first, second = map(json.loads, (tmp_path / "sent").read_text().splitlines())
    assert first["store"] is second["store"] is False
    assert first["tool_choice"] == "auto" and "tool_choice" not in second and "tools" not in second
    messages = second["messages" if protocol == "chat" else "input"]
    assert [m["content"] for m in messages[:4]] == ["系统提示", "历史问题", "历史答案", "比较"]
    if protocol == "chat":
        assert first["tools"][0]["function"] == TOOL
        assert [c["id"] for c in messages[4]["tool_calls"]] == ["call_0", "call_1"]
        assert [(m["tool_call_id"], m["content"]) for m in messages[5:]] == [("call_0", "甲"), ("call_1", "乙")]
    else:
        assert (first.get("tools") or first["input"][0]["tools"])[0]["name"] == TOOL["name"]
        assert [m["call_id"] for m in messages[4:6]] == ["call_0", "call_1"]
        assert [(m["call_id"], m["output"]) for m in messages[6:]] == [("call_0", "甲"), ("call_1", "乙")]
    with pytest.raises(PermissionError):
        invoke(runtime, view, AsyncMock(side_effect=PermissionError()))
    assert len((tmp_path / "sent").read_text().splitlines()) == 2


@pytest.mark.skipif(not (SDK / "dist/index.js").is_file(), reason="Optional pinned Pi SDK unavailable")
@pytest.mark.parametrize("protocol", ["chat", "responses"])
def test_pi_worker_refuses_repairs_collisions_incomplete_or_retried_calls(tmp_path, protocol):
    runtime = recorded_runtime(tmp_path, protocol)
    check = AsyncMock()
    duplicate = packets(protocol, ['{}', '{}'])
    unfinished = packets(protocol, ['{}'])
    if protocol == "chat":
        duplicate[0]["choices"][0]["delta"]["tool_calls"][1]["id"] = "call_0"
        unfinished[0]["choices"][0]["finish_reason"] = None
    else:
        for event in duplicate[2:4]:
            event["item"]["call_id"] = "call_0"
        unfinished.pop()
    replies = [
        {"status": 429}, duplicate, unfinished,
        packets(protocol, ['{"query":"lost"']),
        packets(protocol, ['{"query":"A","query":"B"}']),
    ]
    for reply in replies:
        write_private(tmp_path / "reply", reply)
        with pytest.raises((ValueError, WorkerFailure)):
            invoke(runtime, snapshot(), check)
    # Only the explicit HTTP 429 authorizes two additional model attempts.
    assert check.await_count == len(replies) + 2
    assert len((tmp_path / "sent").read_text().splitlines()) == len(replies) + 2


def _after_two():
    groups = [{"calls": [{"nativeId": str(i), "key": TOOL["name"], "args": {"query": str(i)}}],
               "results": [{"nativeId": str(i), "content": "synthetic-private-result"}]} for i in range(2)]
    return dict(snapshot(), step=3, groups=groups)


def _streamed_call(key, index, raw):
    added, done, complete = packets("responses", [raw], key=key, offset=index)
    del added["item"]["arguments"]
    delta = dict(type="response.function_call_arguments.delta", output_index=0, item_id=f"fc_{index}", delta=raw)
    end = dict(type="response.function_call_arguments.done", output_index=0, item_id=f"fc_{index}", arguments=raw)
    return [added, delta, end, done, complete]


@pytest.mark.skipif(not (SDK / "dist/index.js").is_file(), reason="Optional pinned Pi SDK unavailable")
def test_pi_after_two_tools_checks_streamed_arguments_even_when_added_has_no_prefix(tmp_path):
    runtime = recorded_runtime(tmp_path, "responses")
    check = AsyncMock()
    raw = '{"query":"C"}'
    added, delta, end, done, complete = _streamed_call(TOOL["name"], 2, raw)
    write_private(tmp_path / "reply", [added, delta, end, done, complete])
    assert invoke(runtime, _after_two(), check)["nativeCalls"] == [
        {"nativeId": "call_2", "key": TOOL["name"], "args": {"query": "C"}}]
    for events, category in (([added, dict(delta, delta="{}"), end, done, complete], "invalid_data"),
                             ([added, delta, end, complete], "model_incomplete"),
                             ([added, delta, end, done], "model_incomplete")):
        write_private(tmp_path / "reply", events)
        with pytest.raises(WorkerFailure) as failure:
            invoke(runtime, _after_two(), check)
        assert failure.value.category == category
    assert check.await_count == len((tmp_path / "sent").read_text().splitlines()) == 4


@pytest.mark.skipif(not (SDK / "dist/index.js").is_file(), reason="Optional pinned Pi SDK unavailable")
@pytest.mark.parametrize("reply,category,diagnostic", [
    ({"exitCode": 0}, "model_incomplete", "terminal=missing exit=0"),
    ({"exitCode": 17}, "process_exit", "terminal=missing exit=17"),
    (packets("responses", [])[:-1], "model_incomplete", "terminal=failed exit=1"),
    ([{"type": "response.failed", "response": {"error": {"message": "synthetic-private-provider"}}}],
     "model_provider", "terminal=failed exit=1 provider_frames=1 http=200"),
    ({"networkError": True}, "transport", "terminal=failed exit=1"),
    ({"status": 429}, "rate_limited", "terminal=failed exit=1"),
    ({"delay": 10000, "events": packets("responses", [])}, "timeout", "terminal=missing exit=-9"),
])
def test_pi_after_two_tools_no_replay_on_fault(tmp_path, monkeypatch, caplog, reply, category, diagnostic):
    runtime = recorded_runtime(tmp_path, "responses")
    check = AsyncMock()
    write_private(tmp_path / "reply", reply)
    if category == "timeout":
        # Expire the existing outer budget only after the physical send.
        timeout = asyncio.timeout
        budget = None
        def shortened(seconds):
            nonlocal budget
            budget = timeout(seconds)
            return budget
        async def expire():
            budget.reschedule(asyncio.get_running_loop().time() + 0.3)
        check.side_effect = expire
        monkeypatch.setattr(asyncio, "timeout", shortened)
    with pytest.raises(WorkerFailure) as failure:
        invoke(runtime, _after_two(), check)
    assert (failure.value.stage, failure.value.category) == ("model_after_tool", category)
    assert check.await_count == len((tmp_path / "sent").read_text().splitlines()) == (3 if category == "rate_limited" else 1)
    assert diagnostic in caplog.text and "step=3" in caplog.text and "elapsed_ms=" in caplog.text
    assert "synthetic-private" not in caplog.text


@pytest.mark.skipif(not (SDK / "dist/index.js").is_file(), reason="Optional pinned Pi SDK unavailable")
@pytest.mark.parametrize("trial", range(3))
def test_pi_web_two_tools_then_delayed_final(tmp_path, trial):
    """Fresh Web host path and SDK. Only central service and model transport are simulated."""
    from contextlib import asynccontextmanager
    from types import SimpleNamespace
    from unittest.mock import Mock
    from pi_agentbridge.server import Host

    runtime = recorded_runtime(tmp_path, "responses")
    tools = [TOOL, dict(TOOL, name="yuque_document_get")]
    groups, receipts = [], []
    answer = f"完整答复 {trial}"

    async def central(name, args, **kwargs):
        action, data = args["action"], args["data"]
        receipts.append(action)
        index = len(groups)
        if action in ("open", "toolStep"):
            if action == "toolStep":
                call, = data["calls"]
                assert call["key"] == tools[index]["name"] and call["nativeId"] == f"call_{index}"
                assert call["args"] == {"query": str(index)}
                groups.append({"calls": [{k: call[k] for k in ("key", "nativeId", "args")}],
                               "results": [{"nativeId": call["nativeId"], "content": f"回包 {index}"}]})
            view = dict(snapshot(), step=len(groups)+1, groups=list(groups), tools=tools)
            result = dict(mode="shared" if action == "open" else "continue", history=[], streamable=False,
                          turnId="turn", snapshotId=f"snapshot-{len(groups)}", toolSession=view)
        else:
            if action == "check":
                reply = (_streamed_call(tools[index]["name"], index, json.dumps({"query": str(index)}))
                         if index < 2 else {"delay": 50, "events": packets("responses", [], answer=answer)})
                write_private(tmp_path / "reply", reply)
            else:
                assert action == "finish" and data["answer"] == answer and data["attempt"] == 3
            result = {"allowed": True}
        return SimpleNamespace(isError=False, structuredContent=result)

    @asynccontextmanager
    async def bound(_):
        yield SimpleNamespace(session=SimpleNamespace(call_tool=central), meta={}, level="L3",
                              conversation_version=1, tool_protocol=1)

    host = SimpleNamespace(bound_session=bound, ledger=Mock(), runtime=runtime, invoke_model=runtime.invoke)
    emit = Mock()
    record = dict(user_subject="owner", endpoint_key="workspace:test:owner")
    assert asyncio.run(Host.execute(host, record, f"run-{trial}", [], emit, "比较", [],
                                    request_key=f"shared:web-{trial}")) == answer
    emit.assert_called_once_with("delta", answer)
    assert receipts == ["open", "check", "toolStep", "check", "toolStep", "check", "finish"]
    sent = (tmp_path / "sent").read_text().splitlines()
    assert len(sent) == 3
    assert len(set((tmp_path / "pids").read_text().splitlines())) == 1
    assert [(m["call_id"], m["output"]) for m in json.loads(sent[-1])["input"]
            if m.get("type") == "function_call_output"] == [("call_0", "回包 0"), ("call_1", "回包 1")]


def test_pi_payload_has_one_source_of_declarations_and_no_foreign_state():
    probe = """
import {pathToFileURL} from 'node:url';
import assert from 'node:assert/strict';
const {sharedPayload} = await import(pathToFileURL(process.argv[1]));
const native = {...JSON.parse(process.argv[2]), protocol:"responses"};
const request = {...native, native, tools:[], message:native.prompt, shared:true};
const model = {id:"fixture",api:"openai-codex-responses",provider:"openai-codex"};
const tool = {type:"function",...native.tools[0]};
const extra = {type:"additional_tools",role:"developer",tools:[tool]};
const base = {model:"fixture",stream:true,tools:[tool],input:[{role:"user",content:"private"}],
              prompt_cache_key:"private",instructions:"private"};
const render = changes => sharedPayload(request, model, {...base,...changes});
assert(!JSON.stringify(render({})).includes("private"));
assert.equal(render({tools:[],input:[extra]}).input[0].tools[0].name, tool.name);
for (const changes of [
  {store:true},{previous_response_id:"old"},{conversation:"old"},{tools:[tool,tool]},
  {input:[extra]},{tools:[],input:[extra,extra]},{tools:[{...tool,name:"shell"}]},
  {tools:[{...tool,parameters:{type:"string"}}]},
]) assert.throws(()=>render(changes));
native.materials = [{text:"第 2 页",image:"/9j/QQ=="}, {text:"表格",image:""}];
assert.throws(()=>render({}));
model.input = ["text", "image"];
const current = render({}).input.at(-1).content;
assert.deepEqual(current.map(p=>p.text), [native.prompt,"第 2 页",undefined,"表格"]);
assert.equal(current[2].image_url,"data:image/jpeg;base64,/9j/QQ==");
delete native.materials;
const group = {calls:[{nativeId:"A",key:tool.name,args:{}}],results:[{nativeId:"B",content:"ok"}]};
native.groups.push(group);
assert.throws(()=>render({}));
group.results[0].nativeId = "A";
native.groups.push(group);
assert.throws(()=>render({}));
"""
    subprocess.run([NODE, "--input-type=module", "-e", probe,
                    str(ROOT / "integrations/pi-agentbridge/pi_agentbridge/worker.mjs"), json.dumps(snapshot())],
                   check=True, timeout=10)


@pytest.mark.parametrize("legacy", [None, "central", "adapter", "worker", "route"])
def test_pi_host_negotiates_with_compatible_workers_only(legacy, monkeypatch):
    from contextlib import asynccontextmanager
    from types import SimpleNamespace
    from unittest.mock import Mock

    from nanobot_agentbridge import shared_conversation as adapter
    from pi_agentbridge.server import Host

    if legacy == "adapter":
        monkeypatch.delattr(adapter, "NATIVE_PROTOCOL")
    session = AsyncMock()
    calls = [{"nativeId": "a", "key": TOOL["name"], "args": {"query": "A"}}]
    group = {"calls": calls, "results": [{"nativeId": "a", "content": "甲"}]}
    first = snapshot()
    second = dict(first, step=2, tools=[], groups=[group])
    opened = dict(mode="shared", history=[], streamable=False, turnId="turn", snapshotId="start", toolSession=first)
    replies = [opened, {"allowed": True}, dict(mode="final_only", turnId="turn", snapshotId="next", toolSession=second),
               {"allowed": True}, {"allowed": True}]
    session.call_tool.side_effect = [SimpleNamespace(isError=False, structuredContent=r) for r in replies]

    @asynccontextmanager
    async def bound(_):
        yield SimpleNamespace(session=session, meta={}, level="L3", conversation_version=1,
                              tool_protocol=None if legacy == "central" else 1)

    async def invoke_model(mode, **kwargs):
        assert mode == "chat" and "emit" not in kwargs and "central" not in kwargs
        assert kwargs["history"] == first["history"] and kwargs["message"] == first["prompt"]
        await kwargs["conversation_check"]()
        return {"nativeCalls": calls} if kwargs["native"] == first else {"text": "完成"}

    runtime = SimpleNamespace(model={"provider": "test-pi", "id": "fixture"}, images=False,
                              native_protocol={"worker": None, "route": "responses"}.get(legacy, "chat"))
    host = SimpleNamespace(bound_session=bound, ledger=Mock(), runtime=runtime, invoke_model=invoke_model)
    record = dict(user_subject="owner", endpoint_key="workspace:test:owner")
    emit = Mock()
    answer = asyncio.run(Host.execute(host, record, "run", [{"prompt": "private"}], emit, "比较", [],
                                      request_key="shared:web"))
    host.ledger.exclude_from_history.assert_called_once_with("run")
    emit.assert_called_once_with("delta", answer)
    actions = [call.args[1]["action"] for call in session.call_tool.await_args_list]
    data = [call.args[1]["data"] for call in session.call_tool.await_args_list]
    if legacy:
        assert "toolRoute" not in data[0] and "toolProtocol" not in data[0]
        assert actions == ["open", "stop"] and answer == adapter.STOPPED
    else:
        assert data[0]["toolProtocol"] == 1
        assert data[0]["toolRoute"] == {"mode": "nativeStep", "model": "test-pi/fixture", "protocol": "chat"}
        assert actions == ["open", "check", "toolStep", "check", "finish"]
        assert [data[i]["attempt"] for i in [1, 3]] == [1, 2]
        assert data[4]["snapshotId"] == "next" and answer == "完成"


@pytest.mark.skipif(not (SDK / "dist/index.js").is_file(), reason="Optional pinned Pi SDK unavailable")
@pytest.mark.parametrize("protocol", ["chat", "responses"])
@pytest.mark.parametrize("device,document,limit", [("A31", 23, 10), ("B62", 58, 15)])
@pytest.mark.parametrize("channel", ["web", "telegram"])
def test_native_pi_yuque(tmp_path, monkeypatch, protocol, device, document, limit, channel):
    """B08. Re-evaluate the synthetic decision on the actual SDK bytes after each send."""
    from tests.test_native_nanobot_yuque import PROMPT, _decide, _exercise

    runtime = recorded_runtime(tmp_path, protocol)
    route = dict(model=runtime.model["provider"] + "/fixture", protocol=protocol, mode="nativeStep")

    async def generate(system, history, check, *, native):
        results = [item["content"] for group in native["groups"] for item in group["results"]]
        decision = _decide(results)
        if isinstance(decision, str):
            reply = packets(protocol, [], answer=decision)
        else:
            item, = decision
            reply = packets(protocol, [json.dumps(item["args"])], key=item["key"], offset=len(results))
        write_private(tmp_path / "reply", reply)
        event = await runtime.invoke("chat", system=system, history=history, message=PROMPT, native=native,
                                     conversation_check=check)
        raw = (tmp_path / "sent").read_text().splitlines()
        assert len(raw) == len(results) + 1 and "private-marker" not in raw[-1]
        body = json.loads(raw[-1])
        assert body["store"] is False and "previous_response_id" not in body
        if protocol == "chat":
            entries = [(m["tool_call_id"], m["content"]) for m in body["messages"] if m["role"] == "tool"]
        else:
            entries = [(m["call_id"], m["output"]) for m in body["input"] if m.get("type") == "function_call_output"]
        assert entries == [(f"call_{i}", result) for i, result in enumerate(results)]
        parsed = event.get("nativeCalls", event.get("text"))
        assert parsed == _decide([value for _, value in entries])
        return parsed

    _exercise(tmp_path, monkeypatch, "pi", route, device, document, limit, generate, channel)
    assert len((tmp_path / "sent").read_text().splitlines()) == 4


@pytest.mark.skipif(not (SDK / "dist/index.js").is_file(), reason="Optional pinned Pi SDK unavailable")
def test_rate_limit_rechecks_then_reuses_only_the_model_request(tmp_path):
    runtime = recorded_runtime(tmp_path, "responses")
    check = AsyncMock()
    write_private(tmp_path / "reply", {"throttleFirst": True, "events": packets("responses", [], answer="完成")})
    assert invoke(runtime, _after_two(), check)["text"] == "完成"
    sent = (tmp_path / "sent").read_text().splitlines()
    assert check.await_count == len(sent) == 2 and sent[0] == sent[1]


@pytest.mark.skipif(not (SDK / "dist/index.js").is_file(), reason="Optional pinned Pi SDK unavailable")
@pytest.mark.parametrize("protocol", ["chat", "responses"])
def test_tool_free_native_preview_with_inline_material(tmp_path, protocol):
    runtime = recorded_runtime(tmp_path, protocol)
    events = packets(protocol, [], answer="核对完成")
    if protocol == "responses":
        events[1:1] = [
            dict(type="response.content_part.added", output_index=0, content_index=0, item_id="msg_0",
                 part=dict(type="output_text", text="", annotations=[])),
            dict(type="response.output_text.delta", output_index=0, content_index=0, item_id="msg_0", delta="核对完成"),
        ]
    write_private(tmp_path / "reply", events)
    view = dict(snapshot(), tools=[], materials=[dict(text="样本", image="")])
    check, emit = AsyncMock(), AsyncMock()
    result = asyncio.run(runtime.invoke("chat", system=view["system"], message=view["prompt"],
        native=view, history=view["history"], conversation_check=check, emit=emit, streamable=True))
    assert result["text"] == "核对完成"
    check.assert_awaited_once()
    emit.assert_awaited_once_with("delta", "核对完成")
