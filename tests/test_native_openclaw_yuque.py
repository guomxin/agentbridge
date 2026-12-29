"""B08 through OpenClaw hooks, provider, MCP and the real Central → Yuque adapter.

All endpoints, credentials and storage are isolated. For Responses the installed
OpenAI client handles HTTP retries and the plugin validates raw SSE. Model selection,
authentication, HTTP responses and Telegram/Gateway events are synthetic.
"""

import asyncio
from contextlib import nullcontext
from hashlib import sha256
import json
import os
from pathlib import Path
from urllib.parse import parse_qs, urlparse
from uuid import uuid4

import pytest
from starlette.testclient import TestClient

from agentbridge.core.mcp_identities import McpIdentityTokenStore
from agentbridge.mcp.central import create_central_mcp_server, validate_central_mcp_server_config
from tests.authorization_fixtures import authorized_service, grant_permissions
from tests.support.native_tool_scenarios import OWNER, QUESTIONS, READ, SEARCH, base
from tests.test_native_six_endpoints import _enqueue_web


PROMPT = dict(QUESTIONS)["B08"]
BOOKS = "yuque_public_books_list"
PROBE = Path(__file__).parent / "support" / "native_openclaw_yuque.mjs"
RUNTIME_MODEL = "openai/gpt-5.6-luna"
SDK_MODULE = "AGENTBRIDGE_TEST_OPENCLAW_SSRF_MODULE"


class YuqueWorker:
    def __init__(self, device, number):
        self.device = device
        self.doc = dict(id=number, slug=f"doc-{number}", title=f"{device} 安装手册", type="Doc")
        self.queries = []
        self.read = []

    def restore_session_state(self, state):
        assert state == {"cookies": []}

    def capture_session_state(self):
        return {"cookies": []}

    def request(self, method, url):
        assert method == "GET"
        parsed = urlparse(url)
        assert parsed.hostname == "synthetic-fixture.yuque.com"
        query = parse_qs(parsed.query)
        if parsed.path == "/api/modules/org_wiki/wiki/show":
            book = dict(id=5, slug="equipment", name="设备库")
            block = dict(type="bookStacks", data=[dict(books=[book])])
            data = dict(wiki=dict(login="private-area"), layouts=[dict(placements=[dict(blocks=[block])])])
        elif parsed.path == "/api/zsearch":
            assert query["scope"] == ["private-area/equipment"]
            term, = query["q"]
            self.queries.append(term)
            hit = {"title": self.device} if term == "安装手册" else self.doc
            data = dict(data=dict(hits=[dict(**hit, abstract="private-snippet")], totalHits=1))
        elif parsed.path == "/api/docs":
            assert query["book_id"] == ["5"]
            data = {"data": [self.doc]}
        else:
            assert parsed.path == "/api/docs/" + self.doc["slug"]
            self.read.append(parsed.path)
            data = dict(data=dict(**self.doc, content=f"<h1>安装</h1><p>预留 {self.doc['id']} 厘米。</p>",
                                  user={"name": "private-author"}))
        return {"status": 200, "url": url, "json": data}


def _results(body, stage, runtime):
    assert body["stream"] is True and body["tool_choice"] == "auto"
    serialized = json.dumps(body)
    assert all(term not in serialized for term in (
        "private-", "toolSession", "endpointKey", "turnId", "snapshotId", "payloadDigest", OWNER,
    ))
    if runtime:
        assert body["model"] == RUNTIME_MODEL.split("/")[1]
        assert body["store"] is False and not {"previous_response_id", "conversation", "messages"} & body.keys()
        assert body["instructions"] and body["input"][0] == {"role": "user", "content": PROMPT}
        assert all(t["type"] == "function" and t["strict"] is False for t in body["tools"])
        assert {BOOKS, READ, SEARCH} <= {t["name"] for t in body["tools"]}
        assert [m["type"] for m in body["input"][1:]] == ["function_call", "function_call_output"] * stage
        calls = [m for m in body["input"] if m.get("type") == "function_call"]
        answers = [m for m in body["input"] if m.get("type") == "function_call_output"]
        assert [m["call_id"] for m in calls] == [m["call_id"] for m in answers] == [f"call_{i}" for i in range(stage)]
        assert [m["name"] for m in calls] == [BOOKS, SEARCH, SEARCH, READ][:stage]
        history = [m["output"] for m in answers]
    else:
        assert body["model"] == "test-model"
        assert {BOOKS, READ, SEARCH} <= {tool["function"]["name"] for tool in body["tools"]}
        assert body["messages"][1] == {"role": "user", "content": PROMPT}
        answers = [msg for msg in body["messages"] if msg["role"] == "tool"]
        assert [m["tool_call_id"] for m in answers] == [f"native-{i}" for i in range(stage)]
        history = [m["content"] for m in answers]
    return json.loads(history[-1])["result"] if history else None


def _responses(stage, decision, *, incomplete):
    """Keep output item ids distinct from call ids, including on argument fragments."""
    events = []

    def emit(kind, **data):
        events.append(dict(type="response." + kind, sequence_number=len(events), **data))

    response = dict(id=f"resp_{stage}", object="response", model=RUNTIME_MODEL.split("/")[1])
    emit("created", response=dict(response, status="in_progress", output=[]))
    if isinstance(decision, str):
        message = dict(type="message", role="assistant", id=f"msg_{stage}")
        part = dict(type="output_text", annotations=[], text=decision)
        location = dict(output_index=0, item_id=message["id"], content_index=0)
        emit("output_item.added", output_index=0, item=dict(message, content=[], status="in_progress"))
        emit("content_part.added", **location, part=dict(part, text=""))
        emit("output_text.delta", **location, delta=decision)
        emit("output_text.done", **location, text=decision)
        emit("content_part.done", **location, part=part)
        item = dict(message, content=[part], status="completed")
    else:
        call = dict(type="function_call", id=f"fc_{stage}", call_id=f"call_{stage}", name=decision["name"])
        arguments = decision["arguments"]
        emit("output_item.added", output_index=0, item=dict(call, arguments="", status="in_progress"))
        for fragment in (arguments[:1], arguments[1:]):
            emit("function_call_arguments.delta", output_index=0, item_id=call["id"], delta=fragment)
        emit("function_call_arguments.done", output_index=0, item_id=call["id"], **decision)
        item = dict(call, arguments=arguments, status="completed")
    emit("output_item.done", output_index=0, item=item)
    # Even a complete, well-formed call must not run on an incomplete response.
    status = "incomplete" if incomplete else "completed"
    emit(status, response=dict(response, status=status, output=[item]))
    return "".join(f"event: {e['type']}\ndata: {json.dumps(e)}\n\n" for e in events)


def _model(body, stage, *, stop, runtime):
    """The model learns the next query, document and answer only from tool messages."""
    result = _results(body, stage, runtime)
    if not stage:
        key, args = BOOKS, {}
    elif stage == 1:
        key, args = SEARCH, {"book": result["items"][0]["slug"], "query": "安装手册"}
    elif stage == 2:
        hit, = result["items"]
        key, args = SEARCH, {"book": hit["book"]["slug"], "query": hit["title"] + " 安装"}
    elif stage == 3:
        hit, = result["items"]
        key, args = READ, {"book": hit["book"]["slug"], "document": hit["slug"]}
    else:
        assert stage == 4
        doc = result["document"]
        assert "安装" in result["content"]
        text = f"《{doc['book']['name']}》{doc['title']} #{doc['id']} 安装章节，{result['content'].splitlines()[-1]}"
    if stage < 4:
        decision = dict(name=key, arguments=json.dumps(args, ensure_ascii=False))
    else:
        decision = text
    if runtime:
        return _responses(stage, decision, incomplete=stop and stage == 2)
    if stage < 4:
        part = dict(index=0, type="function", id=f"native-{stage}", function=decision)
        delta, reason = dict(content="private-stream", tool_calls=[part]), "tool_calls"
    else:
        delta, reason = dict(content=text), "stop"
    if stop and stage == 2:
        reason = "length"
    frame = {"choices": [{"index": 0, "delta": delta, "finish_reason": reason}]}
    return "data: " + json.dumps(frame) + "\n\ndata: [DONE]\n\n"


async def _run(client, identity, options, service, scenario):
    env = {"PATH": os.environ["PATH"]}
    if options["runtime"]:
        env[SDK_MODULE] = os.environ[SDK_MODULE]
    proc = await asyncio.create_subprocess_exec(
        "node", str(PROBE), stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, limit=512_000, env=env)
    actions, sends = [], 0
    throttled = None
    try:
        async with asyncio.timeout(20):
            proc.stdin.write(json.dumps(options).encode() + b"\n")
            while line := await proc.stdout.readline():
                request = json.loads(line)
                if "report" in request:
                    proc.stdin.close()
                    assert await proc.wait() == 0
                    if options["runtime"] and request["report"].get("missingOpenAI"):
                        pytest.skip("The configured OpenClaw installation lacks the OpenAI SDK")
                    return request["report"], actions, sends
                if request.get("webPublication"):
                    assert options["runtime"] and options["channel"] == "web" and actions[-1] == "finish"
                    with service.workspace._connect() as db:
                        dispatch, = db.execute("SELECT dispatch FROM conversation_turns WHERE subject=?", (OWNER,)).fetchall()
                    reply = base.turns.gateway_result(
                        service.workspace, {"user_subject": OWNER, "dispatch_id": dispatch["dispatch"]},
                        options["key"], service=service, ended=True)
                elif "model" in request:
                    assert actions[-1] == "check" and actions.count("check") == sends + 1
                    stage = actions.count("toolStep")
                    body = request["model"]
                    reply = _model(body, stage, stop=scenario == "stop", runtime=options["runtime"])
                    if scenario in {"retry", "retry-revoked"} and stage == 2:
                        if throttled is None:
                            throttled = body
                            reply = {"status": 429}
                            if scenario == "retry-revoked":
                                grant_permissions(service.user_grants, OWNER, [])
                        else:
                            assert scenario == "retry" and throttled == body and sends == 3
                    sends += 1
                else:
                    rpc = request["rpc"]
                    tool = rpc["params"]["name"]
                    assert tool in {"agentbridge_host_register", "agentbridge_host_identity_profile",
                                    "agentbridge_host_conversation"}
                    action = rpc["params"]["arguments"].get("action")
                    if action == "check":
                        data = rpc["params"]["arguments"]["data"]
                        assert data["step"] == actions.count("toolStep") + 1
                        assert data["attempt"] == actions.count("check") + 1
                    if action:
                        actions.append(action)
                    response = client.post("/mcp", headers={
                        "Authorization": "Bearer " + identity["token"],
                        "Accept": "application/json, text/event-stream", "MCP-Protocol-Version": "2025-06-18",
                    }, json=rpc)
                    assert response.status_code == 200
                    reply = response.json()
                    if "result" not in reply or reply["result"].get("isError"):
                        pytest.fail(f"MCP rejected {tool} {action}")
                    if scenario == "revoked" and action == "toolStep" and sends == 2:
                        grant_permissions(service.user_grants, OWNER, [])
                proc.stdin.write(json.dumps(reply).encode() + b"\n")
                await proc.stdin.drain()
            pytest.fail(f"OpenClaw exited before delivery after {actions}")
    finally:
        if proc.returncode is None:
            proc.kill()
            await proc.wait()


CASES = [
    ("success", "A31", 23), ("success", "B62", 58), ("stop", "C17", 39), ("revoked", "D33", 51),
]


@pytest.mark.parametrize("channel", ["web", "telegram"])
@pytest.mark.parametrize("scenario,device,number", CASES)
def test_openclaw_native_yuque(tmp_path, monkeypatch, channel, scenario, device, number):
    _exercise(tmp_path, monkeypatch, channel, scenario, device, number, runtime=False)


@pytest.mark.skipif(not Path(urlparse(os.getenv(SDK_MODULE, "")).path).is_file(), reason="OpenClaw SDK path required")
@pytest.mark.parametrize("channel", ["web", "telegram"])
@pytest.mark.parametrize("scenario,device,number", CASES + [("retry", "R29", 32), ("retry-revoked", "R41", 44)])
def test_openclaw_runtime_yuque(tmp_path, monkeypatch, channel, scenario, device, number):
    _exercise(tmp_path, monkeypatch, channel, scenario, device, number, runtime=True)


def _exercise(tmp_path, monkeypatch, channel, scenario, device, number, *, runtime):
    key_file = tmp_path / "session.key"
    key_file.touch(mode=0o600)
    key_file.write_bytes(os.urandom(32))
    monkeypatch.setenv("AGENTBRIDGE_SESSION_KEY_FILE", str(key_file))
    service = authorized_service(home=tmp_path, base_url="http://127.0.0.1:8000/seeyon",
                                 yuque_base_url="https://synthetic-fixture.yuque.com", yuque_organization_id=7)
    grant_permissions(service.user_grants, OWNER, ["yuque.content.read"])
    identities = McpIdentityTokenStore(service.db_path)
    identity = identities.issue(user_subject=OWNER, expected_principal_ref=OWNER, ttl_seconds=3600)
    session = service.sessions.get_or_create(user_subject=OWNER, system_id="yuque", expected_principal_ref=OWNER)
    service.sessions.activate(session["session_id"], observed_principal_ref=OWNER)
    service.session_states.save(session["session_id"], {"cookies": []})
    worker = YuqueWorker(device, number)
    monkeypatch.setitem(service._worker_factories_by_system, "yuque", lambda *_: nullcontext(worker))
    host = base._openclaw_host()
    service.host_contract.approve_compatibility(
        implementation_name="openclaw", implementation_version=host["hostVersion"], accepted_level="L3",
        evidence_digest="synthetic-contract", approved_by="isolated-test")
    approval = dict(subject=OWNER, host="openclaw", instance=host["hostInstanceId"], version=host["hostVersion"],
                    channel=channel, mode="nativeStep", model=RUNTIME_MODEL if runtime else "agentbridge-shared/test-model",
                    protocol="responses" if runtime else "chat", yuque=True)
    monkeypatch.setenv("AGENTBRIDGE_CONVERSATION_TOOL_ROUTES", json.dumps([approval]))
    if channel == "web":
        account = base._create_account(service, user_subject=OWNER, username="tooltest",
                                       endpoint_key="web:openclaw:tooltest")
        eid, endpoint = account["endpoint_id"], account["endpoint_key"]
    else:
        eid, endpoint = "openclaw-private", "telegram:default:7"
    key = base.turns.web_key(uuid4().hex)
    route = dict(id=eid, instanceId="openclaw-default", channel=channel, hostType="openclaw",
                 key=endpoint, credential=identity["token_id"], generation="fixture-only", label="OpenClaw")
    if channel == "telegram":
        route["routeRef"] = sha256(b'["default","7","42"]').hexdigest()
    routes = {eid: route}
    monkeypatch.setattr(base.conv, "endpoints", lambda db, subject: routes if subject == OWNER else {})
    with base.store_transaction(service.workspace) as db:
        base.conv.initialize(db)
        base.heads.initialize(db)
        cid = base.conv.create(db, OWNER, "语雀探测", routes, [eid])
        base.conv.point(db, OWNER, "web", cid)
        base.heads.activate(db, OWNER, routes)
        if channel == "web":
            _enqueue_web(db, service, route, cid, account, key, message=PROMPT)

    config = validate_central_mcp_server_config(host="127.0.0.1", port=8790, public_base_url="http://testserver",
                                                tls_cert=None, tls_key=None)
    app = create_central_mcp_server(service=service, identity_store=identities, config=config,
                                    auth_card_base_url="https://cards.invalid")
    options = dict(endpoint=endpoint, key=key, message=PROMPT, channel=channel, runtime=runtime)
    with TestClient(app.streamable_http_app()) as client:
        report, actions, sends = asyncio.run(_run(client, identity, options, service, scenario))
    prefix = (["receive"] if channel == "telegram" else []) + ["open"]
    success = scenario in {"success", "retry"}
    retry = scenario in {"retry", "retry-revoked"}
    prefix += ["check", "toolStep"] * 2 + (["check"] if retry else [])
    if success:
        assert report == {"answer": f"《设备库》{device} 安装手册 #{number} 安装章节，预留 {number} 厘米。", "stopped": False}
        publication = ["present"] if runtime and channel == "telegram" else []
        assert actions == prefix + ["check", "toolStep"] * 2 + ["check", "finish", "deliver"] + publication
        assert worker.queries == ["安装手册", device + " 安装"] and worker.read == [f"/api/docs/doc-{number}"]
        assert sends == 5 + int(retry)
    else:
        assert report["stopped"] and sends == (2 if scenario == "revoked" else 3)
        assert actions == prefix + ["check", "stop"]
        assert worker.queries == ["安装手册"] and worker.read == []
    with service.workspace._connect() as db:
        turn, = db.execute("SELECT id,state,answer FROM conversation_turns WHERE subject=?", (OWNER,)).fetchall()
        assert turn["state"] == ("answered" if success else "stopped")
        assert turn["answer"] == (report["answer"] if success else None)
        assert db.execute("SELECT sealed FROM conversation_tool_runs WHERE turn=?", (turn["id"],)).fetchone()[0] is None
