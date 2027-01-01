"""Central contract at each host/entry combination, without live bots or providers.

Only the endpoint inventory and host protocol messages are simulated. Registration,
credentials, ingress, the conversation head, result checks and publication use the
same stores as the service.
"""
from hashlib import sha256
import json
import os
import time
from uuid import uuid4

import pytest

from agentbridge.admin.stores import AdminAuditStore
from agentbridge.core import conversation_heads as heads
from agentbridge.core import conversation_turns as turns
from agentbridge.core import conversations as conv
from agentbridge.core.endpoint_instances import instance_key
from agentbridge.core.mcp_identities import McpIdentityTokenStore
from agentbridge.core.store_transactions import store_transaction
from agentbridge.workspace.host_provision import WorkspaceHostProvision
from tests.authorization_fixtures import PERMISSIONS, grant_permissions
from tests.support.adapter_versions import ROOT, adapter_version
from tests.support.native_tool_scenarios import CHANNELS, HOSTS, MODEL, OWNER, base
from tests.test_workspace import FakeGateway


MESSAGE = "请查看当前服务支持的业务范围"
PROFILE = "agentbridge_server_profile"
ROUTE = dict(model=MODEL, mode="nativeStep", protocol="chat")


def _hash(text):
    return sha256(text.encode()).hexdigest()


def _deploy_pi(service, tmp_path, monkeypatch, *, subjects=None):
    # Pi also verifies the operator-configured deployment ceiling and subject.
    token_file = tmp_path / "fixture-service"
    token_file.write_text(os.urandom(24).hex())
    token_file.chmod(0o600)
    spec = dict(instanceId="pi-fixture", adapterVersion=adapter_version("pi"), requiredLevel="L3",
                tokenFile=str(token_file), url="http://127.0.0.1:1", subjects=subjects or {OWNER: "fixture"})
    routes = tmp_path / "fixture-routes.json"
    routes.write_text(json.dumps({"routes": {"pi-route": spec}}))
    routes.chmod(0o600)
    monkeypatch.delenv("AGENTBRIDGE_NANOBOT_ROUTES_FILE", raising=False)
    monkeypatch.setenv("AGENTBRIDGE_PI_ROUTES_FILE", str(routes))
    provision = WorkspaceHostProvision(service, AdminAuditStore(service.db_path), FakeGateway())
    provision.save({"username": "fixture", "role": "admin"}, "", dict(
        instance_id=spec["instanceId"], route_ref="pi-route", display_name="Pi", state="enabled",
        subjects=list(spec["subjects"]), expected_revision=0, reason="fixture"))


def _register(service, name, *, owner=None, label="fixture"):
    owner = OWNER if owner is None else owner
    host = (base._openclaw_host() if name == "openclaw" else
            dict(agentHost=name, hostInstanceId=f"{name}-fixture", hostVersion=adapter_version(name)))
    store = McpIdentityTokenStore(service.db_path)
    label = f"workspace-pi:pi-fixture:{label}" if name == "pi" else None
    token = store.issue(user_subject=owner, expected_principal_ref=owner, label=label, ttl_seconds=3600)["token_id"]
    service.set_task_plan_authority_resolver(
        lambda credential, scopes: store.resolve_client(credential, required_scopes=scopes))
    profile = json.loads((ROOT / "schemas/agent-host/v1/test-vectors.json").read_text())["profiles"][0]["value"]
    profile.update(hostInstanceId=host["hostInstanceId"], endpointTypes=["web_private", "telegram_private"],
                   implementation=dict(name=name, version=host["hostVersion"]))
    service.host_contract.approve_compatibility(
        implementation_name=name, implementation_version=host["hostVersion"], accepted_level="L3",
        evidence_digest="synthetic-contract", approved_by="isolated-test")
    result = service.negotiate_host(user_subject=owner, token_id=token, profile=profile)
    assert result["acceptedLevel"] == "L3"
    return host, token


def _enqueue_web(db, service, route, cid, account, key, message=MESSAGE, *, files=None, turn_limits=None, owner=None):
    owner = OWNER if owner is None else owner
    dispatch, duplicate = service.workspace._create_host_dispatch_in_connection(
        db, account_id=account["account_id"], user_subject=owner, agent_host=route["hostType"],
        instance_id=route["instanceId"], host_binding_ref=route["key"], origin_endpoint_id=route["id"],
        conversation_ref=f"conv:{key}", message_key=f"conversation:{key}", payload_hash=_hash(message),
        idempotency_key=key, attachment_refs=[], deadline_seconds=60,
    )
    assert not duplicate
    db.execute(
        """UPDATE agent_host_dispatches SET state='dispatching', accepted_run_id=?, request_sent_at=datetime('now')
           WHERE dispatch_id=?""", (key, dispatch["dispatch_id"]))
    view = base._signed_web_view(db, service, owner, cid)
    turns.enqueue_web(db, owner, cid, dispatch, message, context=view, files=files, turn_limits=turn_limits)


@pytest.fixture(params=HOSTS)
def host_name(request):
    return request.param


@pytest.fixture(params=CHANNELS)
def entry(request, host_name, tmp_path, monkeypatch):
    channel = request.param
    key_file = tmp_path / "test-session.key"
    key_file.write_bytes(os.urandom(32))
    key_file.chmod(0o600)
    monkeypatch.setenv("AGENTBRIDGE_SESSION_KEY_FILE", str(key_file))
    service = base._service(str(tmp_path))
    grant_permissions(service.user_grants, OWNER, PERMISSIONS)
    if host_name == "pi":
        _deploy_pi(service, tmp_path, monkeypatch)
    host, token = _register(service, host_name)
    _, instance = instance_key(host_name, host["hostInstanceId"])
    approval = dict(subject=OWNER, host=host_name, instance=host["hostInstanceId"], version=host["hostVersion"],
                    channel=channel, **ROUTE)
    monkeypatch.setenv("AGENTBRIDGE_CONVERSATION_TOOL_ROUTES", json.dumps([approval]))
    if channel == "web":
        account = base._create_account(service, user_subject=OWNER, username="tooltest",
                                       endpoint_key=f"web:{host_name}:tooltest")
        eid, endpoint = account["endpoint_id"], account["endpoint_key"]
        key = turns.web_key(uuid4().hex)
    else:
        eid = f"{host_name}-private"
        endpoint = "telegram:alias:7" if host_name == "openclaw" else "telegram:3:7"
        key = "tg:" + endpoint.removeprefix("telegram:") + ":42"
    route = dict(id=eid, instanceId=instance, channel=channel, hostType=host_name,
                 key=endpoint, credential=token, generation="fixture-only", label=f"{host_name}·{channel}")
    scope = dict(endpointKey=endpoint, requestKey=key, runId=key)
    if host_name == "openclaw" and channel == "telegram":
        scope["routeRef"] = route["routeRef"] = uuid4().hex
    routes = {eid: route}
    monkeypatch.setattr(conv, "endpoints", lambda db, subject: routes if subject == OWNER else {})
    with store_transaction(service.workspace) as db:
        conv.initialize(db)
        heads.initialize(db)
        cid = conv.create(db, OWNER, "入口验证", routes, [eid])
        conv.point(db, OWNER, "web", cid)
        heads.activate(db, OWNER, routes)
        if channel == "web":
            _enqueue_web(db, service, route, cid, account, key)

    def call(action, **kwargs):
        return turns.host_call(service.workspace, OWNER, token, host, action, {**scope, **kwargs}, service=service)

    if channel == "telegram":
        received = call("receive", kind="text", headProtocol=1, inputHash=_hash(MESSAGE), receivedAt=int(time.time()) + 2)
        assert received["mode"] == "shared"
    return call


def _open(call, **kwargs):
    opened = call("open", message=MESSAGE, hasExtras=False, skillProtocol=1,
                  contextProtocol=1, proposalProtocol=1, **kwargs)
    assert opened["mode"] == "shared" and opened["history"] == []
    return opened


def _pin(reply):
    return {k: reply[k] for k in ("turnId", "snapshotId")}


def _proof(reply, step):
    view = reply["toolSession"]
    assert view["version"] == 1 and view["step"] == step and view["prompt"] == MESSAGE
    data = json.dumps(view, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return dict(**_pin(reply), attempt=step, step=step, catalogRevision=view["catalogRevision"],
                loadedHash=_hash(view["system"]), payloadDigest=_hash(data))


def test_existing_client_keeps_its_shared_path(entry):
    opened = _open(entry)
    assert "toolSession" not in opened and "directReply" not in opened
    pin = _pin(opened)
    assert entry("check", **pin, attempt=1, loadedHash=None)["allowed"] is True
    answer = "普通共享会话"
    assert entry("finish", **pin, answer=answer)["allowed"] is True
    assert entry("deliver", answerHash=_hash(answer))["allowed"] is True


def test_native_step_across_all_entries(entry):
    opened = _open(entry, toolProtocol=1, toolRoute=ROUTE)
    assert "proposals" not in opened and opened["streamable"] is False
    assert PROFILE in {tool["name"] for tool in opened["toolSession"]["tools"]}
    proof = _proof(opened, 1)
    assert entry("check", **proof)["allowed"] is True
    call = dict(nativeId="call_1", key=PROFILE, args={})
    group_request = dict(**proof, batchId=uuid4().hex, calls=[dict(**call, callId=uuid4().hex)])
    result = entry("toolStep", **group_request)
    assert result["mode"] == "continue"
    assert result["turnId"] == opened["turnId"] and result["snapshotId"] != opened["snapshotId"]
    assert entry("toolStatus", **group_request) == result
    assert entry("finish", **proof, answer="旧快照回答").get("allowed") is not True
    group, = result["toolSession"]["groups"]
    assert group["calls"] == [call]
    item, = group["results"]
    assert item["nativeId"] == "call_1" and json.loads(item["content"]) == {"domains": ["业务助手"]}
    proof = _proof(result, 2)
    assert entry("check", **proof)["allowed"] is True
    answer = "当前可使用业务助手。"
    assert entry("finish", **proof, answer=answer)["allowed"] is True
    assert entry("deliver", answerHash=_hash(answer))["allowed"] is True


def test_route_revocation_stops_publication_and_delivery(entry, monkeypatch):
    opened = _open(entry, toolProtocol=1, toolRoute=ROUTE)
    proof = _proof(opened, 1)
    assert entry("check", **proof)["allowed"] is True
    monkeypatch.delenv("AGENTBRIDGE_CONVERSATION_TOOL_ROUTES")
    answer = "撤销准入后不得显示"
    assert entry("finish", **proof, answer=answer).get("allowed") is not True
    assert entry("deliver", answerHash=_hash(answer)).get("allowed") is not True
