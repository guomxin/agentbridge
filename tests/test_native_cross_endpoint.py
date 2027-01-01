"""B08 cross-endpoint continuity with all six endpoints on one authorized conversation.

The inventory, host messages and Yuque responses are synthetic. Every invocation
uses the registered host's own credential and the real central queue and receipts.
"""
from itertools import count
import json
import os
import time
from uuid import uuid4

import pytest

from agentbridge.core import conversation_heads as heads, conversation_turns as turns, conversations as conv
from agentbridge.core.endpoint_instances import instance_key
from agentbridge.core.store_transactions import store_transaction
from tests.authorization_fixtures import PERMISSIONS, grant_permissions
from tests.support.native_tool_scenarios import CHANNELS, HOSTS, OWNER, QUESTIONS, READ, SEARCH, base
from tests.test_native_six_endpoints import ROUTE, _deploy_pi, _enqueue_web, _hash, _register


ENDS = [f"{name}-{channel}" for name in HOSTS for channel in CHANNELS]
PROMPT = dict(QUESTIONS)["B08"]
TITLE = "银杉 X47 安装手册"
FOLLOW_UP = "继续核对刚才查到的设备型号"
DERIVED = "此前核验的机型为 X47。"


@pytest.fixture
def conversation(tmp_path, monkeypatch):
    key = tmp_path / "session.key"
    key.touch(mode=0o600)
    key.write_bytes(os.urandom(32))
    monkeypatch.setenv("AGENTBRIDGE_SESSION_KEY_FILE", str(key))
    service = base._service(str(tmp_path))
    grant_permissions(service.user_grants, OWNER, PERMISSIONS)
    session = service.sessions.get_or_create(user_subject=OWNER, system_id="yuque", expected_principal_ref=OWNER)
    service.sessions.activate(session["session_id"], observed_principal_ref=OWNER)
    _deploy_pi(service, tmp_path, monkeypatch)
    account = base._create_account(service, user_subject=OWNER, username="tooltest", endpoint_key="web:office")
    identities = {name: _register(service, name) for name in HOSTS}
    routes, approvals = {}, []
    for index, (name, (host, token)) in enumerate(identities.items(), 1):
        _, instance = instance_key(name, host["hostInstanceId"])
        for channel in CHANNELS:
            eid = f"{name}-{channel}"
            bot = "alias" if name == "openclaw" else str(index)
            endpoint = f"telegram:{bot}:7" if channel == "telegram" else f"workspace:{instance}:{OWNER}"
            routes[eid] = dict(id=eid, instanceId=instance, channel=channel, hostType=name,
                               key=endpoint, credential=token, generation=uuid4().hex, label=eid)
            if name == "openclaw" and channel == "telegram":
                routes[eid]["routeRef"] = uuid4().hex
            approvals.append(dict(subject=OWNER, host=name, instance=host["hostInstanceId"],
                                  version=host["hostVersion"], channel=channel, yuque=True, **ROUTE))
    monkeypatch.setenv("AGENTBRIDGE_CONVERSATION_TOOL_ROUTES", json.dumps(approvals))
    monkeypatch.setattr(conv, "endpoints", lambda db, subject: routes if subject == OWNER else {})
    with store_transaction(service.workspace) as db:
        conv.initialize(db)
        heads.initialize(db)
        cid = conv.create(db, OWNER, "跨端接续", routes, list(routes))
        conv.point(db, OWNER, "web", cid)
        heads.activate(db, OWNER, routes)
        assert conv.cursor(db, OWNER)["active"] == cid

    numbers = count(50)

    def start(eid, prompt, *, attachment=None, direct=False, capture_open=False, turn_limits=None,
              expect_denied=False, active=False):
        from agentbridge.core import conversation_media as media
        route = routes[eid]
        host, token = identities[route["hostType"]]
        endpoint = route["key"]
        private = route["channel"] == "telegram"
        request = f"tg:{endpoint[9:]}:{next(numbers)}" if private else turns.web_key(uuid4().hex)
        scope = dict(endpointKey=endpoint, requestKey=request, runId=request)
        if "routeRef" in route:
            scope["routeRef"] = route["routeRef"]

        def op(action, **kwargs):
            data = {**scope, **kwargs}
            if action == "receive":
                data.pop("runId")
            return turns.host_call(service.workspace, OWNER, token, host, action, data, service=service)

        message = prompt
        if private:
            kind = dict(kind="media", count=1) if attachment else dict(kind="text")
            if turn_limits:
                message = f"/once {','.join(turn_limits)} {prompt}"
                kind = dict(kind="limitedText", bodyHash=_hash(prompt), turnLimits=turn_limits)
            received = op("receive", **kind, headProtocol=1, inputHash=_hash(message),
                          receivedAt=int(time.time()) + 2)
            assert received["mode"] == "shared"
            if attachment:
                item, = media.prepare([attachment])
                assert op("mediaPart", **attachment, ordinal=0, part=0, parts=1, size=len(item["body"]),
                          sha256=media._hash(item["body"]))["allowed"]
        else:
            with store_transaction(service.workspace) as db:
                files = media.prepare(attachment if isinstance(attachment, list) else [attachment]) if attachment else None
                current = conv.cursor(db, OWNER)["active"] if active else cid
                _enqueue_web(db, service, route, current, account, request, message=prompt, files=files, turn_limits=turn_limits)
        opened = op("open", message=message, hasExtras=False, skillProtocol=1,
                    contextProtocol=1, proposalProtocol=1, toolProtocol=1, toolRoute=ROUTE)
        if expect_denied:
            assert opened["mode"] != "shared" and "toolSession" not in opened
            return op, opened
        assert opened["mode"] == "shared" and opened["history"] == []
        if capture_open:
            return op, opened
        if direct:
            assert "toolSession" not in opened
            answer = opened["directReply"]
            assert op("finish", turnId=opened["turnId"], snapshotId=opened["snapshotId"], answer=answer)["allowed"]
            if private:
                assert op("present", answerHash=_hash(answer), messageIds=[next(numbers)], complete=True,
                          presentationVersion=2, partCount=1)["allowed"]
            else:
                from agentbridge.core import conversation_context
                with store_transaction(service.workspace) as db:
                    view = base._signed_web_view(db, service, OWNER, cid)
                    conversation_context.presented(db, OWNER, routes, dict(context=view,
                        expectedRevision=conv.cursor(db, OWNER)["revision"]))
            return answer
        view = opened["toolSession"]
        assert view["prompt"] == prompt and view["groups"] == []
        return op, opened

    # Telegram messages in both directions use the same ordered sequence.
    start.next_message = numbers.__next__

    def visible():
        with service.workspace._connect() as db:
            return [m["text"] for m in conv.view(db, OWNER, routes, service=service)["messages"]]

    return service, start, visible


def _checked(op, reply):
    view = reply["toolSession"]
    wire = json.dumps(view, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)
    proof = dict(turnId=reply["turnId"], snapshotId=reply["snapshotId"], step=view["step"],
                 attempt=view["step"], catalogRevision=view["catalogRevision"],
                 loadedHash=_hash(view["system"]), payloadDigest=_hash(wire))
    assert op("check", **proof)["allowed"] is True
    return proof


def _step(op, reply, key, args):
    assert key in {item["name"] for item in reply["toolSession"]["tools"]}
    call = dict(key=key, args=args, callId=uuid4().hex, nativeId=uuid4().hex)
    advanced = op("toolStep", **_checked(op, reply), batchId=uuid4().hex, calls=[call])
    assert advanced["mode"] == "continue" and advanced["snapshotId"] != reply["snapshotId"]
    result, = advanced["toolSession"]["groups"][-1]["results"]
    assert result["nativeId"] == call["nativeId"] and "private-marker" not in result["content"]
    value = json.loads(result["content"])
    assert value["status"] == "succeeded"
    return advanced, value["result"]


def _finish(op, reply, answer):
    assert op("finish", **_checked(op, reply), answer=answer)["allowed"] is True
    assert op("deliver", answerHash=_hash(answer))["allowed"] is True


@pytest.mark.parametrize("source", ENDS)
@pytest.mark.parametrize("destination", ENDS)
def test_history_and_revocation_at_each_destination(conversation, monkeypatch, source, destination):
    service, start, visible = conversation
    calls = []
    doc = dict(id=173, title=TITLE, slug="x47", book=dict(slug="fixtures", name="设备库"),
               ignored="private-marker")

    def invoke(**kwargs):
        assert kwargs["user_subject"] == OWNER and kwargs["origin_endpoint_id"] == source
        assert kwargs["host_type"] == source.split("-")[0]
        name, arguments = kwargs["capability_name"], kwargs["arguments"]
        calls.append((name, arguments))
        if name == "yuque.document.search":
            return dict(status="succeeded", result=dict(items=[doc]))
        assert name == "yuque.document.read"
        return dict(status="succeeded", result=dict(document=doc, content="安装间隙为 12 厘米。"))

    monkeypatch.setattr(service, "invoke", invoke)
    first, reply = start(source, PROMPT)
    assert reply["toolSession"]["history"] == []
    reply, matches = _step(first, reply, SEARCH, {"query": "安装手册"})
    item, = matches["items"]
    reply, read = _step(first, reply, READ, {"book": item["book"]["slug"], "document": item["slug"]})
    answer = f"《{read['document']['title']}》编号 {read['document']['id']}，{read['content']}"
    assert answer == f"《{TITLE}》编号 173，安装间隙为 12 厘米。"
    _finish(first, reply, answer)

    follow, continued = start(destination, FOLLOW_UP)
    assert continued["toolSession"]["history"] == [{"prompt": PROMPT, "answer": answer}]
    assert "x47" in continued["toolSession"]["system"] and "fixtures" in continued["toolSession"]["system"]
    assert "private-marker" not in json.dumps(continued)
    _finish(follow, continued, DERIVED)
    assert visible() == [PROMPT, answer, FOLLOW_UP, DERIVED]

    grant_permissions(service.user_grants, OWNER, set(PERMISSIONS) - {"yuque.content.read"})
    assert visible() == []
    assert first("deliver", answerHash=_hash(answer)).get("allowed") is not True
    assert follow("deliver", answerHash=_hash(DERIVED)).get("allowed") is not True
    fresh, opened = start(destination, "请查看当前服务支持的业务范围")
    assert opened["toolSession"]["history"] == [] and "X47" not in json.dumps(opened)
    assert not {READ, SEARCH}.intersection(tool["name"] for tool in opened["toolSession"]["tools"])
    _finish(fresh, opened, "可以查看业务助手。")
    assert calls == [("yuque.document.search", {"query": "安装手册"}),
                     ("yuque.document.read", {"book": "fixtures", "document": "x47"})]


def test_source_scope_does_not_grant_destination_scope(conversation, monkeypatch):
    service, start, visible = conversation
    resolve = service._task_plan_authority_resolver
    calls = []

    def read(**kwargs):
        calls.append(kwargs["host_type"])
        return dict(status="succeeded", result=dict(document=dict(id=73, slug="fixture-73"), content="语雀节选"))

    monkeypatch.setattr(service, "invoke", read)
    op, opened = start("openclaw-web", PROMPT)
    reply, _ = _step(op, opened, READ, {"document": "73"})
    _finish(op, reply, "仅限语雀来源的回答")
    with service.workspace._connect() as db:
        target = conv.endpoints(db, OWNER)["pi-telegram"]["credential"]

    def narrowed(token, scopes):
        if token == target and "yuque:read" in scopes:
            raise PermissionError
        return resolve(token, scopes)

    service.set_task_plan_authority_resolver(narrowed)
    follow, opened = start("pi-telegram", FOLLOW_UP)
    assert opened["toolSession"]["history"] == [] and "fixture-73" not in json.dumps(opened)
    assert not any(t["name"].startswith("yuque_") for t in opened["toolSession"]["tools"])
    _finish(follow, opened, "请提供本次可以读取的资料")
    assert "仅限语雀来源的回答" in visible() and calls == ["openclaw"]
