"""Exercise the loopback central server, enrollment, worker launcher and cleanup offline."""
from argparse import Namespace
import asyncio
from contextlib import nullcontext
from copy import deepcopy
import json
import os
from pathlib import Path
import socket
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock
from urllib.parse import urlsplit

import httpx
import pytest

pytest.importorskip("fcntl", reason="Native releases require POSIX")
from tests.support import nanobot_release_workspace as release


# No model, business services or Telegram consumer. This worker supports readiness only.
READY_WORKER = """
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
from pathlib import Path
import sys
host = json.loads(Path(sys.argv[-1]).read_text())
class Ready(BaseHTTPRequestHandler):
    def do_POST(self):
        if self.path != '/v1/ready' or self.headers['Authorization'] != 'Bearer ' + Path(host['serviceTokenFile']).read_text():
            return self.send_error(403)
        self.send_response(200)
        self.end_headers()
        self.wfile.write(json.dumps({'instance':host['instanceId'], 'available':True,
            'adapterVersion':'0.3.9' if 'coordinatorProgram' in host else '0.2.0'}).encode())
HTTPServer(('127.0.0.1',host['listenPort']), Ready).serve_forever()
"""


@pytest.fixture
def runtime(tmp_path, monkeypatch):
    home = tmp_path / "empty"
    home.mkdir(mode=0o700)
    pilot = tmp_path / "pilot"
    pilot.mkdir(mode=0o700)
    config = pilot / "model.json"
    release.private_file(config, json.dumps({"agents": {"defaults": {
        "provider": "openai_codex", "model": "openai-codex/gpt-5.6-sol"}}}).encode())
    release.private_file(pilot / "oauth", b"synthetic")
    wheel = tmp_path / "full.whl"
    wheel.write_bytes(b"test wheel")
    spec = dict(runtimeDir=str(pilot), enginePython=sys.executable, coordinatorPython=sys.executable,
                requiredLevel="L3", adapterVersion="0.3.9", modelConfigFile=str(config),
                modelOAuthTokenFile=str(pilot / "oauth"), telegram={"botId": "unused"},
                centralMcpUrl="https://unused.invalid", serviceTokenFile=str(pilot / "never-used"))
    options = Namespace(commit="a" * 40, wheel=wheel, wheel_sha256=release.sha(wheel.read_bytes()))

    def archive(pub, local, artifact):
        root = Path(local["runtimeDir"])
        assert root.is_relative_to(home.resolve()) and pub.commit == options.commit
        target = root / "releases" / pub.release
        adapter = target / "nanobot_agentbridge"
        adapter.mkdir(parents=True)
        (adapter / "__init__.py").touch()
        (adapter / "server.py").write_text(READY_WORKER)
        (target / "agentbridge.whl").write_bytes(artifact["wheel"].read_bytes())
        return target

    monkeypatch.setattr(release, "run", lambda args: "a" * 40)
    monkeypatch.setattr(release.native, "archive_bridge", archive)
    for name in ("NANOBOT_ROUTES_FILE", "PI_ROUTES_FILE", "SESSION_KEY_FILE"):
        monkeypatch.setenv("AGENTBRIDGE_" + name, "unused")
    return home, spec, options


@pytest.mark.parametrize("level", ["L2", "L3"])
def test_isolated_workspace_and_worker(runtime, level):
    home, spec, options = runtime
    if level == "L2":
        spec.update(requiredLevel=level, adapterVersion="0.2.0")
        del spec["coordinatorPython"]
    original = deepcopy(spec)
    with release.workspace(home, spec, options) as (app, accounts, model):
        assert model == "openai-codex/gpt-5.6-sol" and app.service.text_only
        assert all(len({a[field] for a in accounts}) == 2 for field in ("username", "account_id", "user_subject"))
        root = Path(os.environ["AGENTBRIDGE_NANOBOT_ROUTES_FILE"]).parent
        host = json.loads((root / "current/host.json").read_text())
        assert "telegramPilot" not in host and "AGENTBRIDGE_PI_ROUTES_FILE" not in os.environ
        assert ("coordinatorProgram" in host) == (level == "L3")
        assert host["modelOAuthTokenFile"] == spec["modelOAuthTokenFile"]
        assert Path(host["serviceTokenFile"]).is_relative_to(root)
        assert urlsplit(host["mcpUrl"]).hostname == "127.0.0.1"
        assert len({b["tokenFile"] for b in host["bindings"]}) == 2
        for account, binding in zip(accounts, host["bindings"], strict=True):
            assert binding["modelConfigFile"] == spec["modelConfigFile"]
            assert binding["user_subject"] == account["user_subject"]
            assert app.service.user_grants.get(account["user_subject"])["permissions"] == []
            assert app.store.current_host(account["account_id"])["endpoint_id"] == binding["endpoint_id"]
            assert [item["instance_id"] for item in app.hosts.choices(account["account_id"])["items"]] == [release.INSTANCE]
            assert app.login(username=account["username"], password=release.PASSWORD)
    assert app._dispatch_stop.is_set() and not list(home.iterdir())
    for port in (host["listenPort"], urlsplit(host["mcpUrl"]).port):
        with socket.socket() as check:
            assert check.connect_ex(("127.0.0.1", port)) != 0
    assert spec == original
    for name in ("NANOBOT_ROUTES_FILE", "PI_ROUTES_FILE", "SESSION_KEY_FILE"):
        assert os.environ["AGENTBRIDGE_" + name] == "unused"


def test_attempted_business_operation_invalidates_observation(runtime):
    with pytest.raises(RuntimeError, match="business operation"), release.workspace(*runtime) as (app, _, _):
        with pytest.raises(PermissionError):
            app.service.invoke(capability_name="oa.workflow.pending.list")
    assert not list(runtime[0].iterdir())


def test_mcp_business_tool_is_detected_even_if_denied_before_invoke(runtime):
    with pytest.raises(RuntimeError, match="business operation"), release.workspace(*runtime) as (app, _, _):
        root = Path(os.environ["AGENTBRIDGE_NANOBOT_ROUTES_FILE"]).parent
        host = json.loads((root / "current/host.json").read_text())
        binding = host["bindings"][0]
        with httpx.Client(trust_env=False, headers={
            "Authorization": "Bearer " + Path(binding["tokenFile"]).read_text(),
            "Accept": "application/json, text/event-stream",
        }) as client:
            def call(name):
                result = client.post(host["mcpUrl"], json={"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                    "params": {"name": name, "arguments": {}}})
                result.raise_for_status()
                return result.json()["result"]

            assert not call("agentbridge_server_profile")["isError"]
            assert call("oa_workflow_pending_list")["isError"]
        assert app.service.denied_business_attempts == [{"tool": "oa_workflow_pending_list"}]
    assert not list(runtime[0].iterdir())


def _worker_probe(binding, marker, meta):
    """Use the adapter's actual open request so new scope fields cannot go unnoticed."""
    from nanobot_agentbridge.shared_conversation import shared_turn

    session = AsyncMock()
    session.call_tool.return_value = SimpleNamespace(isError=False, structuredContent={"mode": "legacy"})
    result = asyncio.run(shared_turn(
        session, meta, level="L3", version=1, endpoint=binding["endpoint_key"],
        key=f"web-{marker}", run=f"run-{marker}", message=release._PROMPT + "AB-" + str(marker) * 32,
        extras=False, generate=None,
        media_capability={"version": 1, "model": "openai-codex/gpt-5.6-sol", "images": True, "protocol": "responses"},
    ))
    assert result is None
    session.call_tool.assert_awaited_once()
    call = session.call_tool.await_args
    assert call.args[0] == "agentbridge_host_conversation" and call.kwargs == {"meta": meta}
    return call.args[1]


@pytest.mark.parametrize("invalid", [False, True])
def test_private_conversation_probe_only_matches_original_accepted_echo(runtime, invalid, monkeypatch):
    monkeypatch.syspath_prepend(str(release.ROOT / "integrations/nanobot-agentbridge"))
    outcome = pytest.raises(RuntimeError, match="business operation") if invalid else nullcontext()
    with outcome, release.workspace(*runtime) as (app, accounts, _):
        root = Path(os.environ["AGENTBRIDGE_NANOBOT_ROUTES_FILE"]).parent
        host = json.loads((root / "current/host.json").read_text())
        vectors = json.loads((release.ROOT / "schemas/agent-host/v1/test-vectors.json").read_text())
        profile = vectors["profiles"][0]["value"]
        version = runtime[1]["adapterVersion"]
        profile.update(hostInstanceId=release.INSTANCE, implementation={"name": "nanobot", "version": version})
        meta = {"io.agentbridge/host-context": {"version": "1", "agentHost": "nanobot",
                "hostInstanceId": release.INSTANCE, "hostVersion": version}, "io.agentbridge/conversation-version": 1}
        name = "agentbridge_host_conversation"
        with httpx.Client(trust_env=False, headers={"Accept": "application/json, text/event-stream"}) as client:
            def call(tool, arguments, binding, metadata=meta):
                response = client.post(host["mcpUrl"], headers={
                    "Authorization": "Bearer " + Path(binding["tokenFile"]).read_text()},
                    json={"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                          "params": {"name": tool, "arguments": arguments, "_meta": metadata}})
                response.raise_for_status()
                return response.json()["result"]

            def rejected(request, binding, metadata=meta):
                denied = app.service.denied_business_attempts
                before = len(denied)
                assert call(name, request, binding, metadata)["isError"]
                assert denied[before:] == [{"tool": name}]

            for i, (account, binding) in enumerate(zip(accounts, host["bindings"], strict=True)):
                registration = {**meta, "io.agentbridge/host-profile": profile}
                registered = call("agentbridge_host_register", {}, binding, registration)
                assert registered["structuredContent"]["acceptedLevel"] == "L3"
                request = _worker_probe(binding, i, meta)
                data = request["data"]
                app.store.accept_chat_request(account_id=account["account_id"], user_subject=account["user_subject"],
                    message=data["message"], idempotency_key=data["requestKey"], attachments=[], tasks=app.service.tasks,
                    attachment_store=app.service.timeline_attachments, media_base_url=app.service.trusted_card_base_url)
                dispatch = app.store.claim_next_host_dispatch(account_id=account["account_id"], claim_owner="test")
                claim = {"dispatch_id": dispatch["dispatch_id"], "claim_token": dispatch["claim_token"]}
                app.store.record_host_dispatch_attempt(**claim)
                if invalid:
                    rejected(request, binding)
                app.store.mark_host_dispatch_accepted(**claim, run_id=data["runId"])
                if invalid:
                    for change in ({"endpointKey": "telegram:1:1"}, {"requestKey": "shared:x"}, {"runId": "other"},
                                   {"message": release._PROMPT + "AB-" + "a" * 32}, {"hasExtras": True},
                                   {"skillProtocol": True}, {"unexpected": 1}, {"contextProtocol": True},
                                   {"proposalProtocol": True}, {"proposalProtocol": 2},
                                   {"inputBudget": 88000.0}, {"inputBudget": 87999}, {"mediaCapability": {}}):
                        rejected(dict(request, data={**data, **change}), binding)
                    for missing in ("inputBudget", "contextProtocol", "proposalProtocol", "mediaCapability"):
                        rejected(dict(request, data={k: v for k, v in data.items() if k != missing}), binding)
                    for change in ({"version": True}, {"images": 1}, {"model": "unreviewed"},
                                   {"protocol": "chat"}, {"content": "not an echo"}):
                        media = {**data["mediaCapability"], **change}
                        rejected(dict(request, data={**data, "mediaCapability": media}), binding)
                    rejected(dict(request, action="check"), binding)
                    rejected(request, host["bindings"][1-i])
                    rejected(request, binding, {**meta, "io.agentbridge/conversation-version": True})
                    context = dict(meta["io.agentbridge/host-context"], hostInstanceId="other")
                    rejected(request, binding, {**meta, "io.agentbridge/host-context": context})
                assert call(name, request, binding)["structuredContent"] == {"mode": "legacy"}
                if invalid:
                    rejected(request, binding)


def test_mismatched_worker_exits_before_observation(runtime, monkeypatch):
    monkeypatch.setattr(release.NanoBotGatewayClient, "readiness", lambda self: {
        "available": True, "adapterVersion": "unreviewed", "capabilities": ["chat"]})
    with pytest.raises(ValueError, match="worker identity"), release.workspace(*runtime):
        pytest.fail("Unexpected worker")
    assert not list(runtime[0].iterdir())
    assert os.environ["AGENTBRIDGE_SESSION_KEY_FILE"] == "unused"


@pytest.mark.parametrize("wrong", ["home", "model", "contract", "commit", "wheel"])
def test_rejects_unreviewed_inputs_before_launch(runtime, wrong, monkeypatch):
    home, spec, options = runtime
    if wrong == "home":
        home = Path(spec["runtimeDir"])
    elif wrong == "model":
        path = Path(spec["modelConfigFile"])
        config = json.loads(path.read_text())
        config["agents"]["defaults"]["provider"] = "custom"
        path.write_text(json.dumps(config))
    elif wrong == "contract":
        spec["adapterVersion"] = "unknown"
    elif wrong == "commit":
        options.commit = "b" * 40
    else:
        options.wheel.write_bytes(b"changed")
    monkeypatch.setattr(release, "_start_worker", lambda *args: pytest.fail("Unexpected worker"))
    with pytest.raises(ValueError), release.workspace(home, spec, options):
        pytest.fail("Expected input rejection")
    assert not list(runtime[0].iterdir())
