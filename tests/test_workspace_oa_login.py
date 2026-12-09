"""Workspace login uses the original L3 run, including when the model is already gone."""
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
from unittest.mock import Mock, patch

import pytest
from starlette.testclient import TestClient

from agentbridge.core.mcp_identities import McpIdentityTokenStore
from agentbridge.core.workspace_oa_login import META, reconcile
from agentbridge.mcp.central import create_central_mcp_server, validate_central_mcp_server_config
from tests.test_nanobot_credential_timeout_and_task_meta import nanobot_modules  # noqa: F401
from tests.test_pi_workspace import pi, private_json  # noqa: F401


@pytest.fixture
def managed(pi):
    svc = pi.service
    subject = "user-a"
    account = pi.accounts["a"]
    directory = svc.workspace.hosts
    instance = "nano-office"
    version = "0.3.0"
    directory.save_instance(instance, host_type="nanobot", display_name="NanoBot", route_ref="nano-route",
        adapter_version=version, state="enabled", subjects=[subject], expected_revision=0, actor="test", reason="fixture")
    endpoint, _ = svc.tasks.ensure_endpoint(user_subject=subject, agent_host="nanobot", account_id=account["account_id"],
        token_id="fixture", client_type="web", external_subject=account["account_id"], endpoint_key="workspace:nano-office:alice",
        conversation_ref="nano-office-conversation")
    directory.bind(account["account_id"], instance, endpoint_id=endpoint["endpoint_id"], credential_ref="alice")
    pi.spec["requiredLevel"] = "L3"
    private_json(pi.route_file, pi.manifest)
    ids = McpIdentityTokenStore(svc.db_path)
    svc.sessions.get_or_create(user_subject=subject, system_id="oa", expected_principal_ref="Alice")
    hosts = {}
    for name, instance, version, label in [("nanobot", instance, version, "fixture"),
                                           ("pi", "pi-office", "0.1.7", "workspace-pi:pi-office:pi-a")]:
        token = ids.issue(user_subject=subject, expected_principal_ref="Alice", label=label)
        with svc.tasks._connect() as db:
            db.execute("INSERT OR REPLACE INTO agent_host_compatibility VALUES (?,?, 'L3','test','fixture','now')",
                       (name, version))
            binding = directory.resolve(db, account["account_id"], instance_id=instance, existing=True)
        vector = json.loads((Path(__file__).parents[1] / "schemas/agent-host/v1/test-vectors.json").read_text())
        profile = {**vector["profiles"][0]["value"], "implementation":{"name":name, "version":version},
                   "hostInstanceId":instance}
        assert svc.negotiate_host(user_subject=subject, token_id=token["token_id"], profile=profile)["acceptedLevel"] == "L3"
        hosts[name] = (token, version, binding)
    config = validate_central_mcp_server_config(host="127.0.0.1", port=8790, public_base_url="http://testserver",
                                              tls_cert=None, tls_key=None)
    server = create_central_mcp_server(service=svc, identity_store=ids, config=config,
                                       auth_card_base_url=svc.trusted_card_base_url)
    with TestClient(server.streamable_http_app()) as client:
        def ensure(host, run):
            token, version, binding = hosts[host]
            original = svc.ensure_host_task(user_subject=subject, token_id=token["token_id"], agent_host=host,
                host_task_key=run, endpoint_key=binding["endpoint_key"], client_type="web",
                account_id=account["account_id"], external_subject=account["account_id"], conversation_ref=binding["session_key"],
                title="隔离工作台任务", task_scope="independent", host_instance_id=binding["instance_id"], host_version=version)
            task = original["task"]["taskId"]
            meta = {"io.agentbridge/host-context":{"version":"1", "agentHost":host,
                    "hostInstanceId":binding["instance_id"], "hostVersion":version}, META:True,
                    "io.agentbridge/task":{"taskId":task, "hostRunId":run,"endpointId":binding["endpoint_id"],
                    "coordinatorLeaseVersion":str(original["coordinatorLease"]["version"]), "conversationRef":binding["session_key"]}}
            return task, meta

        def request(host, run, name, arguments=None):
            task, meta = ensure(host, run)
            result = client.post("/mcp", headers={"Authorization":"Bearer " + hosts[host][0]["token"],
                "Accept":"application/json, text/event-stream", "MCP-Protocol-Version":"2025-06-18"},
                json={"jsonrpc":"2.0", "id":1, "method":"tools/call",
                      "params":{"name":name, "arguments":arguments or {}, "_meta":meta}}).json()["result"]
            assert not result.get("isError"), result.get("content", [{}])[0].get("text", "")[:100]
            return task, result["structuredContent"]
        yield pi, ids, request, ensure


def test_shared_login_survives_model_exit_and_resumes_exact_read_once(managed):
    pi, identities, request, _ = managed
    svc, account = pi.service, pi.accounts["a"]
    subject = account["user_subject"]
    expected = {"keyword":"会议", "limit":7}
    nano, first = request("nanobot", "nano-login", "oa_session_login")
    other, second = request("pi", "pi-login", "oa_session_login")
    read, query = request("pi", "pi-read", "oa_workflow_pending_list", expected)
    assert len({nano, other, read}) == 3
    for reply in (first, second, query):
        assert reply["workspaceLogin"] == "waiting" and "http" not in str(reply)
    def detail(task):
        return pi.app.task_detail(account, task)
    details = [detail(task) for task in (nano, other, read)]
    assert all(d["task"]["status"] == "waiting_user" for d in details)
    assert len({d["interaction"]["interactionId"] for d in details}) == 3
    assert len({d["interaction"]["presentation"]["url"] for d in details}) == 1
    with pytest.raises((KeyError, PermissionError)):
        pi.app.task_detail(pi.accounts["b"], nano)
    ids = [d["interaction"]["interactionId"] for d in details]
    ident = svc.interactions.get(ids[0], user_subject=subject)["resume_spec"]["challengeId"]
    csrf = svc.challenges.issue_csrf(ident)
    svc.challenges.claim(ident, csrf_token=csrf, csrf_cookie=csrf)
    session = svc.sessions.find(user_subject=subject, system_id="oa")
    svc.sessions.activate(session["session_id"], observed_principal_ref="Alice")
    svc.challenges.complete(ident, result={"principal":"Alice"})
    from tests.test_workspace import _service
    restarted = _service(str(svc.home))
    restarted._invoke_adapter = Mock(return_value={"collection":"pending", "items":[]})
    with ThreadPoolExecutor(2) as pool:
        list(pool.map(lambda _:reconcile(restarted, identities), range(2)))
    assert restarted._invoke_adapter.call_count == 1
    assert restarted._invoke_adapter.call_args.kwargs["arguments"] == expected
    assert [detail(task)["task"]["status"] for task in (nano, other, read)] == ["succeeded"] * 3
    assert detail(nano)["interaction"]["presentation"] == {}
    with patch.object(svc, "_invoke_adapter") as repeated:
        same_task, receipt = request("pi", "pi-read", "oa_workflow_pending_list", expected)
    repeated.assert_not_called()
    assert same_task == read and receipt["status"] == detail(read)["task"]["status"] == "succeeded"
    assert sum(entry.get("task_id") == read and entry.get("entry_type") == "chat_message"
               for entry in svc.tasks.list_timeline(user_subject=subject)) == 1


def test_expired_login_reopens_only_on_new_request(managed):
    pi, identities, request, _ = managed
    svc, account = pi.service, pi.accounts["a"]
    task, _ = request("nanobot", "first", "oa_session_login")
    with svc.challenges._connect() as db:
        db.execute("UPDATE auth_challenges SET expires_at='2000-01-01T00:00:00Z'")
    reconcile(svc, identities)
    expired = pi.app.task_detail(account, task)
    assert expired["expiredOaLoginInstance"] == "nano-office"
    assert expired["task"]["status"] == "expired" and expired["interaction"]["presentation"] == {}
    new, reply = request("nanobot", "second", "oa_session_login")
    assert new != task and reply["workspaceLogin"] == "waiting"


@pytest.mark.parametrize("change", ["token_revoked", "session_expired"])
def test_login_completion_rechecks_identity_before_read(managed, change):
    pi, identities, request, _ = managed
    svc = pi.service
    subject = "user-a"
    task, _ = request("pi", "original-read", "oa_workflow_pending_list")
    interaction = svc.tasks.get_task(task, user_subject=subject)["current_interaction_id"]
    record = svc.interactions.get(interaction, user_subject=subject)
    challenge = record["resume_spec"]["challengeId"]
    csrf = svc.challenges.issue_csrf(challenge)
    svc.challenges.claim(challenge, csrf_token=csrf, csrf_cookie=csrf)
    svc.sessions.activate(record["session_id"], observed_principal_ref="Alice")
    svc.challenges.complete(challenge, result={"principal":"Alice"})
    if change == "token_revoked":
        identities.revoke(record["resume_spec"]["workspaceLogin"]["tokenId"])
    else:
        svc.sessions.mark_expired(record["session_id"])
    with patch.object(svc, "_invoke_adapter") as read:
        reconcile(svc, identities)
        reconcile(svc, identities)
    read.assert_not_called()
    assert svc.tasks.get_task(task, user_subject=subject)["status"] == "failed"


@pytest.mark.parametrize("status", ["succeeded", "unknown"])
def test_live_login_probe_closes_explicit_task_without_business_read(managed, status):
    pi, _, request, _ = managed
    svc = pi.service
    with patch.object(svc, "start_login", return_value={"status":status}), patch.object(svc, "_invoke_adapter") as read:
        task, receipt = request("nanobot", "verified-session", "oa_session_login")
    expected = "succeeded" if status == "succeeded" else "failed"
    assert receipt["status"] == expected
    assert svc.tasks.get_task(task, user_subject="user-a")["status"] == expected
    read.assert_not_called()


@pytest.mark.parametrize("name", ["oa_session_login", "oa_workflow_pending_list"])
@pytest.mark.parametrize("host", ["nanobot", "pi"])
def test_workspace_adapters_hand_off_wait_to_original_card(managed, nanobot_modules, monkeypatch, host, name):
    import asyncio
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    from nanobot_agentbridge.task_context import TaskContext

    pi, _, request, ensure = managed
    run = host + "-" + name
    calls = []
    class Session:
        async def call_tool(self, tool_name, arguments, meta):
            task, data = request(host, run, tool_name, arguments)
            assert meta[META] and meta["io.agentbridge/task"]["taskId"] == task
            calls.append(tool_name)
            return SimpleNamespace(isError=False, meta={}, structuredContent=data, content=[])

    # First task establishment follows the same host_run key as this SDK turn.
    session = Session()
    task, _ = ensure(host, run)
    ctx = TaskContext(session, {"userDir":str(pi.service.home)}, {}, host_type=host)
    ctx.meta = {"io.agentbridge/task":{"taskId":task}}
    ctx.get = AsyncMock(return_value=ctx.meta)
    if host == "nanobot":
        module = nanobot_modules.runtime
        registry = module.CentralTools(business_context=ctx.get, read_task=ctx)
        registry.workspace_oa = True
        tool = module.CentralReadTool(SimpleNamespace(name=name), session, module.Conversation("user-a","test","test"),
                                      None, frozenset(), registry)
        call = tool.execute
    else:
        monkeypatch.syspath_prepend(str(Path(__file__).parents[1]/"integrations/pi-agentbridge"))
        from pi_agentbridge.central import CentralTools
        central = CentralTools(session, {}, {name:{}}, "L3", "user-a", contextual_reads={"oa_workflow_pending_list"})
        central.workspace_oa, central.task_context = True, ctx
        async def call():
            return await central.call(name, {})
    first = asyncio.run(call())
    assert "OA 登录卡" in first and "http" not in first
    assert ("继续查询待办" in first) == (name == "oa_workflow_pending_list")
    assert "OA 登录卡" in asyncio.run(call())
    assert calls == [name]
