"""Batch 4/5. Compare the complete Central catalog with each SDK's serialized request.

Use the pinned optional SDKs; no provider, Gateway account or real endpoint is called.
"""

import asyncio
from importlib.util import find_spec
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
from unittest.mock import AsyncMock

import httpx
import pytest

from agentbridge.core import conversation_tool_authoring as authoring, conversation_tool_catalog as catalog
from tests.support.native_tool_scenarios import OWNER, QUESTIONS, workspace
from tests.test_native_tool_protocol import Host

ROOT = Path(__file__).resolve().parents[1]
NODE = shutil.which("node")
ENTRY = os.getenv("AGENTBRIDGE_TEST_OPENCLAW_SSRF_MODULE") or shutil.which("openclaw")
PROMPT = dict(QUESTIONS)["B01"]
CALL = {"nativeId": "call_0", "key": "oa_workflow_history_query",
        "args": {"collection": "sent", "temporal": {"kind": "previous_calendar_month"}}}


@pytest.fixture
def view(tmp_path, monkeypatch):
    """Exercise the production catalog path, including optional and nested object schemas."""
    with workspace(tmp_path) as lab:
        bridge = Host(lab, monkeypatch)
        route = {**bridge.rule, **dict.fromkeys(catalog.SWITCHES, True)}
        monkeypatch.setenv(catalog.ROUTES, json.dumps([route]))
        session = bridge.open(PROMPT)["toolSession"]
        tools = session["tools"]
        assert tools == catalog.definitions(bridge.service, OWNER, bridge.token, route)
        assert len(tools) == len({t["name"] for t in tools})
        assert {CALL["key"], "database_execute", "oa_certificate_search", "oa_observation_progress",
                "smartlight_alarm_analysis", "taihua_work_log_team_list", "yuque_document_read"} <= {
                    tool["name"] for tool in tools}
        # The same grants must not silently lose any tools on a different host.
        for host in ("pi", "nanobot"):
            common = [t for t in tools if t["name"] not in authoring.OPENCLAW_KEYS]
            assert common == catalog.definitions(bridge.service, OWNER, bridge.token, {**route, "host": host})
        yield session


def test_full_catalog_matches_documented_batches_and_excludes_private_calls(view):
    document = (ROOT / "docs/测试与验收/统一会话业务工具准入清单.md").read_text(encoding="utf-8")
    rows = [line.split("|") for line in document.splitlines() if line.startswith("| T")]
    assert [row[1].strip() for row in rows] == [f"T{i:03d}" for i in range(1, 121)]
    aliases = {"smartlight_leakage_analysis", "smartlight_leakage_summary"}
    expected = {row[3].strip(" `") for row in rows
                if row[-3].strip() in {"2", "3", "4", "5", "6", "9"}}
    expected.remove("agentbridge_skill_authoring")
    expected.update(authoring.KEYS, authoring.OPENCLAW_KEYS)
    index = {tool["name"]: tool for tool in view["tools"]}
    assert set(index) == (expected - aliases) | {"discover", "describe", "read_result", "resolve_object"}

    section = document.split("## 内部调用隔离清单", 1)[1].split("## 防止漏接或越权", 1)[0]
    internal = set(re.findall(r"`([a-z_0-9]+)`", section))
    assert len(internal) == 74
    assert internal.isdisjoint(index)
    for key in internal | aliases:
        with pytest.raises(ValueError):
            catalog.validate(index, key, {})


@pytest.mark.parametrize("field", ["resultRef", "version", "taskRef", "sampleRef"])
def test_optional_reference_bounds_match_the_offered_contract(view, field):
    from agentbridge.core import conversation_tool_preferences as prefs, conversation_tool_scope as scope

    index = {t["name"]: scope.refresh_schema(t) for t in view["tools"]}
    if field == "resultRef":
        key, args = "yuque_document_read", {"document": "128"}
        valid = ["a", "a" * 256]
        invalid = ["", " ", "a" * 257]
    elif field == "version":
        key, args = catalog.DETAIL, {"skill_id": "example"}
        valid = ["v", "1" * 128]
        invalid = ["", "1" * 129]
    else:
        key = prefs.FEEDBACK
        index[key] = prefs.TOOLS[key]
        args = {"skill_id": "example", "version": "1", "profile": "default", "rating": "useful"}
        valid = ["a" * 32]
        invalid = ["a" * 31, "g" * 32, "a" * 33]
    catalog.validate(index, key, args)
    for value in valid:
        catalog.validate(index, key, {**args, field: value})
    for value in [None, 1, *invalid]:
        with pytest.raises(ValueError):
            catalog.validate(index, key, {**args, field: value})


@pytest.mark.parametrize("field", ["listRef", "rowRef"])
def test_approval_references_require_the_offered_shape_before_resolution(field):
    from agentbridge.core import conversation_tool_proposal as proposal

    key = "oa_annual_leave_quota_approval_prepare"
    index = {key: proposal._definition(key)}
    args = dict(listRef="a" * 32, rowRef="b" * 32, mode="preview")
    catalog.validate(index, key, args)
    with pytest.raises(ValueError):
        catalog.validate(index, key, {**args, field: "x" * 32})


def _verify(body, tools, protocol):
    assert not body.get("store") and "previous_response_id" not in body
    assert body["tool_choice"] == "auto"
    if protocol == "chat":
        assert body["tools"] == [{"type": "function", "function": tool} for tool in tools]
        return
    extra = [item["tools"] for item in body["input"] if item.get("type") == "additional_tools"]
    assert bool(body.get("tools")) != bool(extra)
    actual = body.get("tools") or extra[0]
    assert len(extra) <= 1 and all(fn.get("strict") is not True for fn in actual)
    assert [{k: v for k, v in fn.items() if k != "strict"} for fn in actual] == [
        {"type": "function", **tool} for tool in tools]


# The OpenClaw provider's HTTP guard is the last boundary after the pinned
# OpenAI SDK has serialized a request. A 429 exercises the real internal retry.
_OPENCLAW = r"""
import fs from "node:fs";
import assert from "node:assert/strict";
import {nativeRequest} from "./lib/conversation-native.js";
import {runtimeNativeReply, loadRuntimeSdk} from "./lib/conversation-runtime.js";
const RUNTIME_MODEL = "openai/test-reviewed";
globalThis.fetch = assert.fail;
const {view, digest, call} = JSON.parse(fs.readFileSync(0, "utf8"));
const model = RUNTIME_MODEL.split("/")[1];
const request = nativeRequest(view, view.prompt, model, "responses");
assert.equal(request.proof.payloadDigest, digest);
const chat = nativeRequest(view, view.prompt, model, "chat");
assert.equal(chat.proof.payloadDigest, digest);
const sdk = await loadRuntimeSdk(process.argv[1]);
const api = {runtime: {version:"2026.7.1", config:{current:()=>({})}, llm:{complete:assert.fail}},
             logger:{info:()=>{}}};
const item = {type:"function_call", id:"fc_1", call_id:call.nativeId, name:call.key,
              status:"completed", arguments:JSON.stringify(call.args)};
const frames = [
  {type:"response.output_item.added", output_index:0, item:{...item,arguments:"",status:"in_progress"}},
  {type:"response.function_call_arguments.delta",output_index:0,item_id:item.id,delta:item.arguments},
  {type:"response.function_call_arguments.done",output_index:0,item_id:item.id,arguments:item.arguments},
  {type:"response.output_item.done",output_index:0,item},
  {type:"response.completed",response:{model,id:"resp",status:"completed",output:[item]}},
];
let checks = 0, sends = 0;
Object.assign(sdk, {
  resolveDefaultAgentId:()=>"isolated", resolveProviderRequestHeaders:()=>({}),
  getModelProviderRequestTransport:()=>undefined, shouldUseEnvHttpProxyForUrl:()=>false,
  async prepareSimpleCompletionModelForAgent() {
    return {selection:{provider:"openai",modelId:model,agentDir:"fixture"},
      model:{provider:"openai",id:model,api:"openai-chatgpt-responses",baseUrl:"https://chatgpt.com/backend-api/codex"},
      auth:{apiKey:"fixture",mode:"oauth",profileId:"isolated",source:"profile:isolated"}};
  },
  async fetchWithSsrFGuard(options) {
    assert.equal(++sends, checks);
    assert.equal(options.init.body, request.body);
    const response = sends === 1 ? new Response(null,{status:429,headers:{"retry-after-ms":"1"}})
      : new Response(frames.map(f=>"event: "+f.type+"\r\ndata: "+JSON.stringify(f)+"\r\n\r\n").join(""),
                     {headers:{"content-type":"text/event-stream"}});
    return {response, release:async()=>{}};
  },
});
const ticket = {nativeReply:(_,send)=>send(request.body, request.allowed, async()=>{checks++})};
const result = await runtimeNativeReply(api,RUNTIME_MODEL,ticket,()=>true,async()=>sdk);
assert.deepEqual(result.calls,[call]);
assert.equal(checks,2);
assert.equal(sends,2);
process.stdout.write(JSON.stringify([JSON.parse(request.body),JSON.parse(chat.body)]));
"""


@pytest.mark.skipif(not NODE or not ENTRY, reason="Optional OpenClaw Gateway SDK unavailable")
def test_openclaw_login_responses_retry_and_chat_projection(tmp_path, view):
    data = dict(view=view, digest=catalog.digest(view), call=CALL)
    env = {"HOME": str(tmp_path), "PATH": os.environ["PATH"], "OPENCLAW_STATE_DIR": str(tmp_path / "state"),
           "OPENCLAW_CONFIG_PATH": str(tmp_path / "isolated.json")}
    wire = subprocess.run([NODE, "--input-type=module", "-e", _OPENCLAW, ENTRY],
                          cwd=ROOT / "integrations/openclaw-agentbridge", env=env, input=json.dumps(data),
                          text=True, stdout=subprocess.PIPE, timeout=30, check=True)
    responses, chat = json.loads(wire.stdout)
    assert all(fn["strict"] is False for fn in responses["tools"])
    _verify(responses, view["tools"], "responses")
    _verify(chat, view["tools"], "chat")


@pytest.mark.parametrize("protocol", ["responses", "chat"])
def test_pi_combined_request(tmp_path, view, protocol):
    from tests import test_native_pi_tools as pi

    if not NODE or not (pi.SDK / "dist/index.js").is_file():
        pytest.skip("Optional Pi SDK unavailable")
    case = tmp_path / "pi"
    case.mkdir()
    runtime = pi.recorded_runtime(case, protocol)
    pi.write_private(case / "reply", pi.packets(protocol, [json.dumps(CALL["args"])], key=CALL["key"]))
    check = AsyncMock()
    assert pi.invoke(runtime, view, check)["nativeCalls"] == [CALL]
    check.assert_awaited_once()
    _verify(json.loads((case / "sent").read_text()), view["tools"], protocol)


@pytest.mark.skipif(not find_spec("nanobot"), reason="Optional NanoBot 0.4.2 SDK unavailable")
@pytest.mark.parametrize("protocol", ["responses", "chat"])
def test_nanobot_combined_request(view, monkeypatch, protocol):
    from tests import test_native_nanobot_yuque as nano

    monkeypatch.syspath_prepend(str(ROOT / "integrations/nanobot-agentbridge"))
    monkeypatch.setattr(nano, "PROMPT", PROMPT)
    monkeypatch.setattr(nano, "_decide", lambda _: [CALL])
    route = dict(mode="nativeStep", protocol=protocol, model=nano.MODELS[protocol])
    generate = nano._sdk(monkeypatch, route, [])
    transport = httpx.AsyncHTTPTransport.handle_async_request
    wire = []

    async def capture(self, request):
        wire.append(json.loads(request.content))
        return await transport(self, request)

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", capture)
    check = AsyncMock()
    assert asyncio.run(generate(view["system"], view["history"], check, native=view)) == [CALL]
    check.assert_awaited_once()
    body, = wire
    _verify(body, view["tools"], protocol)
