"""Gateway admission uses the existing Workspace owner and native Telegram proofs."""

from hashlib import sha256
import json
from pathlib import Path
import time

import pytest

from agentbridge.core import conversations as conv
from agentbridge.core import conversation_turns as turns
from agentbridge.core.mcp_identities import McpIdentityTokenStore
from agentbridge.workspace.application import WorkspaceApplication
from tests.test_workspace import _create_account, _service

ROOT = Path(__file__).resolve().parents[1]
OWNER = "gateway-owner"
TG = "telegram:*:10101"
ROUTE = sha256(b"bot-one").hexdigest()
HOST = dict(
    agentHost="openclaw",
    hostInstanceId="openclaw-gateway",
    hostVersion=json.loads((ROOT / "integrations/openclaw-agentbridge/package.json").read_text())["version"],
)


@pytest.fixture
def gateway(tmp_path, monkeypatch):
    key = tmp_path / "test-session.key"
    key.write_bytes(bytes(range(32)))
    key.chmod(0o600)
    monkeypatch.setenv("AGENTBRIDGE_SESSION_KEY_FILE", str(key))
    svc = _service(str(tmp_path))
    store = svc.workspace
    account = _create_account(
        svc, user_subject=OWNER, username="gateway-user", endpoint_key="telegram:default:10110"
    )
    identity = McpIdentityTokenStore(svc.db_path).issue(
        user_subject=OWNER, expected_principal_ref=OWNER, ttl_seconds=3600
    )
    token = identity["token_id"]
    profile = json.loads((ROOT / "schemas/agent-host/v1/test-vectors.json").read_text())["profiles"][0]["value"]
    profile.update(
        hostInstanceId=HOST["hostInstanceId"],
        implementation={"name": "openclaw", "version": HOST["hostVersion"]},
    )
    svc.host_contract.negotiate(user_subject=OWNER, token_id=token, profile=profile)
    svc.tasks.ensure_endpoint(
        user_subject=OWNER,
        token_id=token,
        agent_host="openclaw",
        endpoint_key=TG,
        client_type="telegram",
        external_subject="10101",
        account_id="default",
        conversation_ref="agent:main:telegram:direct:10101",
        capabilities=["continuous_flow_v1"],
        route={"channel": "telegram", "to": "10101", "accountId": "default"},
    )
    assert not conv.workspace(store, account)["endpoints"]
    conv.advertise(store, OWNER, token, HOST)
    assert [e["channel"] for e in conv.workspace(store, account)["endpoints"]] == ["web"]
    conv.advertise(store, OWNER, token, HOST, dict(endpointKey=TG, routeRef=ROUTE))
    endpoints = conv.workspace(store, account)["endpoints"]
    assert len(endpoints) == 2 and all(e["instanceId"] == "openclaw-default" for e in endpoints)
    assert not any("routeRef" in e or "credential" in e for e in endpoints)
    view = conv.workspace(
        store,
        account,
        dict(action="create", title="OpenClaw", endpointIds=[e["id"] for e in endpoints], expectedRevision=0),
    )
    return svc, account, token, view


@pytest.mark.parametrize("revoked", [False, True])
def test_notification_registration_uses_only_the_account_owned_gateway_route(gateway, revoked):
    svc, account, token, _ = gateway
    svc.tasks.ensure_endpoint(
        user_subject=OWNER, token_id=token, agent_host="openclaw", endpoint_key="web:legacy:other",
        client_type="web", external_subject=OWNER, conversation_ref="other-web",
    )
    if revoked:
        with svc.tasks._connect() as db:
            db.execute("DELETE FROM conversation_gateway_routes WHERE subject=?", (OWNER,))
    svc.claim_host_notifications(
        user_subject=OWNER, agent_host="openclaw", host_instance_id=HOST["hostInstanceId"],
        endpoint_key=TG, notification_token_id=token,
    )
    with svc.tasks._connect() as db:
        registered = db.execute("SELECT source FROM telegram_notification_consumers WHERE subject=?", (OWNER,))
        assert [row[0] for row in registered] == ([] if revoked else [account["endpoint_id"]])


def test_native_telegram_is_pinned_to_real_bot_and_owner(gateway):
    service, account, token, view = gateway
    store = service.workspace
    scope = dict(endpointKey=TG, requestKey="tg:*:10101:7", routeRef=ROUTE)

    def call(action, **data):
        return turns.host_call(store, OWNER, token, HOST, action, {**scope, **data})

    intake = dict(kind="text", inputHash=sha256(b"question").hexdigest(), receivedAt=int(time.time()) + 1)
    assert call("receive", routeRef="unrelated", **intake)["mode"] == "stop"
    assert call("receive", **intake)["mode"] == "shared"
    assert call("open", runId="r", message="other", hasExtras=False)["mode"] == "stop"
    opened = call("open", runId="r", message="question", hasExtras=False)
    assert opened["mode"] == "shared" and opened["history"] == []
    proof = dict(runId="r", turnId=opened["turnId"], snapshotId=opened["snapshotId"])
    assert call("check", attempt=1, **proof)["allowed"]
    assert call("finish", answer="answer", **proof)["allowed"]
    assert call("deliver", runId="r", answerHash=sha256(b"answer").hexdigest())["allowed"]
    assert [m["text"] for m in conv.workspace(store, account)["messages"]] == ["question", "answer"]
    conv.advertise(store, OWNER, token, HOST, dict(endpointKey=TG, routeRef=sha256(b"other-bot").hexdigest()))
    changed = conv.workspace(store, account)
    assert not changed["messages"] and not changed["conversations"][0]["available"]
    assert not call("deliver", runId="r", answerHash=sha256(b"answer").hexdigest()).get("allowed")


def test_gateway_late_denial_does_not_wait_for_native_history(gateway):
    service, account, token, view = gateway

    class FakeSocket:
        def call(self, method, params, **kwargs):
            assert method == "system.info"
            return {}

        def send_stream(self, **kwargs):
            key = kwargs["idempotency_key"]
            assert key.startswith("shared:")
            scope = dict(endpointKey=kwargs["endpoint_key"], requestKey=key, runId=key)
            yield dict(type="accepted", runId=key)
            opened = turns.host_call(
                service.workspace,
                OWNER,
                token,
                HOST,
                "open",
                {**scope, "message": kwargs["message"], "hasExtras": False},
            )
            assert opened["mode"] == "shared"
            proof = {**scope, "turnId": opened["turnId"], "snapshotId": opened["snapshotId"]}
            assert turns.host_call(service.workspace, OWNER, token, HOST, "stop", proof)["allowed"]
            yield dict(type="progress", kind="conversation", runId=key)
            pytest.fail("Waiting for native history after authoritative stop")

    app = WorkspaceApplication(service=service, gateway=FakeSocket())
    try:
        stream = app.send_chat_stream(
            account,
            message="shared question",
            conversation={"id": view["activeId"], "revision": view["revision"]},
        )
        result = list(stream)
        assert result[-1]["state"] == "error" and any(e["type"] == "accepted" for e in result)
        assert conv.workspace(service.workspace, account)["messages"] == []
        conv.workspace(
            service.workspace,
            account,
            dict(action="close", conversationId=view["activeId"], expectedRevision=view["revision"]),
        )
        assert app.chat_history(account)["messages"] == []
    finally:
        app.close()


def test_delayed_gateway_projection_cannot_recreate_closed_shared_messages(gateway):
    from agentbridge.core.telegram_timeline_projection import append

    service, account, token, view = gateway
    store = service.workspace
    data = dict(
        endpointKey=TG,
        requestKey="tg:*:10101:7",
        routeRef=ROUTE,
        kind="text",
        inputHash=sha256(b"test").hexdigest(),
        receivedAt=int(time.time()) + 1,
    )
    assert turns.host_call(store, OWNER, token, HOST, "receive", data)["mode"] == "shared"
    conv.workspace(store, account, dict(action="close", conversationId=view["activeId"], expectedRevision=1))
    for role, receipt, source in (("user", 7, None), ("assistant", 55, 7)):
        with pytest.raises(PermissionError, match="Shared intake"):
            append(
                service,
                subject=OWNER,
                host="openclaw",
                instance=HOST["hostInstanceId"],
                token=token,
                endpoint_key=TG,
                sender="10101",
                account="default",
                conversation="agent:main:telegram:direct:10101",
                route={"channel": "telegram", "to": "10101", "accountId": "default"},
                message_key=f"telegram:v2:{'e' * 64}:{role}:{receipt}",
                role=role,
                text="not for backfill",
                task_id=None,
                source_message_id=source,
            )
