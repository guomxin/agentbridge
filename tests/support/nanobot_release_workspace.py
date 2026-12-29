"""Two disposable Workspace accounts served by the candidate NanoBot worker."""

from contextlib import ExitStack, contextmanager, suppress
import json
import os
from pathlib import Path
import re
import secrets
import signal
import socket
import subprocess
import sys
from tempfile import TemporaryDirectory
import threading
import time
from types import SimpleNamespace
from unittest.mock import patch

import uvicorn

from agentbridge.mcp.central import _request_meta
from agentbridge.mcp.resource_budget import BoundedMcpProtocol
from agentbridge.workspace.application import WorkspaceApplication
from agentbridge.workspace.host_instances import LEGACY_INSTANCE_ID
from agentbridge.workspace.nanobot_gateway import NanoBotGatewayClient
from agentbridge.workspace.stores import _host_dispatch_payload_hash
from tests.authorization_fixtures import grant_permissions
from tests.support.host_release_echo import _PROMPT
from tests.support.interaction_acceptance import free_port
from tests.support.nanobot_mcp_fixture import NanoBotMcpFixture, private_file
from tests.test_workspace import PASSWORD

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts/native"))
import nanobot_release as native
from common import external, private_file as checked_private_file, read, run, sha

INSTANCE = "nanobot-release"
ORIGIN = "https://synthetic-credentials.invalid"


def _archive(root, spec, options):
    commit = run(["git", "rev-parse", "HEAD"])
    if options.commit != commit:
        raise ValueError("NanoBot candidate changed before observation")
    digest = sha(options.wheel.read_bytes())
    if options.wheel_sha256 != digest:
        raise ValueError("NanoBot observation wheel differs from Full")
    pub = SimpleNamespace(commit=commit, release=commit[:12])
    archive = native.archive_bridge(pub, {**spec, "runtimeDir": str(root)},
                                    {"wheel": options.wheel, "sha256": digest})
    if sha((archive / "agentbridge.whl").read_bytes()) != digest:
        raise ValueError("Archived NanoBot wheel differs from Full")
    native.set_current(root, archive)
    return archive


def _echo_context(data):
    """Only the pinned adapter's routing metadata. No page, file or model request."""
    if not isinstance(data, dict) or set(data) != {
        "endpointKey", "requestKey", "runId", "message", "hasExtras", "skillProtocol",
        "inputBudget", "contextProtocol", "proposalProtocol", "mediaCapability",
    }:
        return False
    media = data["mediaCapability"]
    return (
        data["hasExtras"] is False
        and type(data["skillProtocol"]) is int and data["skillProtocol"] == 1
        and type(data["contextProtocol"]) is int and data["contextProtocol"] == 1
        and type(data["proposalProtocol"]) is int and data["proposalProtocol"] == 1
        and type(data["inputBudget"]) is int and data["inputBudget"] == 240_000
        and isinstance(media, dict) and set(media) == {"version", "model", "images", "protocol"}
        and type(media["version"]) is int and media["version"] == 1
        and media["model"] == "openai-codex/gpt-6.2-sol"
        and media["images"] is True and media["protocol"] == "responses"
    )


def _echo_probe(store, version, subject, arguments):
    """Match only the L3 worker's private-web routing check for this accepted echo."""
    if (not arguments or set(arguments) != {"action", "data", "ctx"}
            or arguments["action"] != "open" or not arguments["ctx"]):
        return False
    meta = _request_meta(arguments["ctx"])
    protocol = meta.get("io.agentbridge/conversation-version")
    data = arguments["data"]
    if (meta.get("io.agentbridge/host-context") != {
            "version": "1", "agentHost": "nanobot", "hostInstanceId": INSTANCE, "hostVersion": version}
            or type(protocol) is not int or protocol != 1
            or not _echo_context(data)
            or not all(isinstance(data[k], str) and data[k] for k in ("endpointKey", "requestKey", "runId", "message"))
            or data["endpointKey"].startswith("telegram:") or data["requestKey"].startswith("shared:")
            or not re.fullmatch(re.escape(_PROMPT) + r"AB-[0-9a-f]{32}", data["message"])):
        return False
    with store._connect() as db:
        return db.execute("""
            SELECT 1 FROM agent_host_dispatches d JOIN user_timeline t
              ON t.user_subject=d.user_subject AND t.source_endpoint_id=d.origin_endpoint_id
             AND t.dedupe_key='message:' || d.message_key AND t.role='user'
            WHERE d.user_subject=? AND d.agent_host='nanobot' AND d.instance_id=? AND d.host_binding_ref=?
              AND d.idempotency_key=? AND d.accepted_run_id=? AND d.state='accepted'
              AND d.message_key='workspace:user:' || d.idempotency_key AND d.request_sent_at IS NOT NULL
              AND d.attachment_refs_json='[]' AND d.had_tool_activity=0 AND t.text=? AND d.payload_hash=?
        """, (subject, INSTANCE, data["endpointKey"], data["requestKey"], data["runId"],
              data["message"], _host_dispatch_payload_hash(data["message"], []))).fetchone() is not None


def _central(stack, root, spec):
    review = native.reviewed_contract(spec)
    if (not review["approved"] or review["required"] not in {"L2", "L3"}
            or (review["required"] == "L3") != bool(spec.get("coordinatorPython"))):
        raise ValueError("NanoBot Workspace observation requires a matching reviewed contract")
    listener = stack.enter_context(socket.socket())
    listener.bind(("127.0.0.1", 0))
    listener.listen(32)
    port = listener.getsockname()[1]
    mcp = NanoBotMcpFixture(root / "mcp", f"http://127.0.0.1:{port}", port,
                            trusted_card_origin=ORIGIN)
    stack.callback(mcp.close)
    mcp.service.host_contract.approve_compatibility(
        implementation_name="nanobot", implementation_version=spec["adapterVersion"],
        accepted_level=review["required"], evidence_digest=review["evidence"],
        approved_by="isolated-release-observation")
    # The reusable MCP fixture grants one synthetic OA read by default. Echo needs none.
    grant_permissions(mcp.service.user_grants, mcp.subjects["a"], [])
    mcp.service.text_only = True
    mcp.service.denied_business_attempts = []

    # Observe requests before a missing grant can reject a tool without reaching invoke().
    grants = mcp.identities.user_grants
    require = grants.require_tool
    probed = set()
    probe_lock = threading.Lock()

    def metadata_only(subject, tool, arguments=None):
        if tool == "agentbridge_host_conversation" and review["required"] == "L3":
            with probe_lock:
                if subject not in probed and _echo_probe(
                        mcp.service.workspace, spec["adapterVersion"], subject, arguments):
                    probed.add(subject)
                    return require(subject, tool, arguments)
        if tool not in {"agentbridge_host_register", "agentbridge_host_identity_profile",
                        "agentbridge_server_profile", "agentbridge_skill_catalog"}:
            mcp.service.denied_business_attempts.append({"tool": tool})
            raise PermissionError("Only host metadata is available during Workspace observation")
        require(subject, tool, arguments)

    grants.require_tool = metadata_only
    server = uvicorn.Server(uvicorn.Config(mcp.app, http=BoundedMcpProtocol, ws="none",
                                            access_log=False, log_level="error"))
    thread = threading.Thread(target=server.run, kwargs={"sockets": [listener]}, daemon=True)
    thread.start()
    stack.callback(thread.join, 8)
    stack.callback(setattr, server, "should_exit", True)
    deadline = time.monotonic() + 10
    while not server.started:
        if not thread.is_alive() or time.monotonic() >= deadline:
            raise RuntimeError("Isolated NanoBot MCP failed to start")
        time.sleep(.05)
    return mcp


def _enroll(app, mcp, version, model_config):
    for instance, kind, revision, subjects in [
        (LEGACY_INSTANCE_ID, "openclaw", 1, []),
        (INSTANCE, "nanobot", 0, list(mcp.subjects.values())),
    ]:
        app.hosts.save_instance(instance, host_type=kind, display_name=instance, route_ref=instance,
            adapter_version=version if instance == INSTANCE else "legacy", state="enabled",
            subjects=subjects, expected_revision=revision, actor="fixture", reason="隔离工作台验收")
    accounts, bindings = [], []
    for label, subject in mcp.subjects.items():
        link = app.start_enrollment()
        mcp.service.confirm_workspace_link(user_subject=subject, token_id=mcp.tokens[label],
            agent_host="nanobot", endpoint_key="fixture-" + label, client_type="web",
            external_subject=subject, conversation_ref="fixture-" + label, link_code=link["link_code"])
        enrolled = app.complete_enrollment(enrollment_token=link["enrollment_token"],
                                            username="nanouser" + label, password=PASSWORD)
        app.logout(enrolled["session"]["session_token"])
        account = app.store.get_account(enrolled["account"]["accountId"])
        accounts.append(account)
        binding = app.store.current_host(account["account_id"])
        bindings.append({**binding, "tokenFile": mcp.meta["tokenFiles"][label],
                         "modelConfigFile": str(model_config)})
    return accounts, bindings


def _stop_worker(worker):
    # Include any per-turn SDK or coordinator process still alive on a failed observation.
    with suppress(ProcessLookupError):
        os.killpg(worker.pid, signal.SIGTERM)
    with suppress(subprocess.TimeoutExpired):
        worker.wait(timeout=8)
    with suppress(ProcessLookupError):
        os.killpg(worker.pid, signal.SIGKILL)
    worker.wait(timeout=5)


def _start_worker(stack, root, spec, port, gateway):
    # Only the worker argv is used. Neither the tunnel nor a channel consumer is started.
    pilot = dict(runtimeDir=str(root), enginePython=spec["enginePython"], instanceId=INSTANCE,
                 listenPort=port, remotePort=port, tunnelIdentityFile=str(root / "unused-key"))
    mac = {"tunnel": {"host": "unused.invalid", "knownHostsFile": str(root / "unused-hosts")}}
    job = native.jobs(pilot, mac)["ai.agentbridge.nanobot." + INSTANCE + ".worker"]
    worker = subprocess.Popen(job["ProgramArguments"], cwd=job["WorkingDirectory"], umask=job["Umask"],
        env={"HOME": str(root), "TMPDIR": str(root), "PATH": "/usr/bin:/bin", "LANG": "en_US.UTF-8"},
        start_new_session=True, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    stack.callback(_stop_worker, worker)
    deadline = time.monotonic() + 30
    while worker.poll() is None and time.monotonic() < deadline:
        ready = gateway.readiness()
        if ready["available"]:
            if ready["adapterVersion"] != spec["adapterVersion"] or "chat" not in ready["capabilities"]:
                raise ValueError("NanoBot release worker identity or capabilities differ")
            return
        time.sleep(.1)
    raise RuntimeError("Archived NanoBot worker failed to start")


@contextmanager
def workspace(home: Path, spec: dict, options):
    """Use the reviewed model and Full wheel. Keep all business and channel state local."""
    home = external(home)
    if home.is_relative_to(Path(spec["runtimeDir"]).resolve()) or any(home.iterdir()):
        raise ValueError("NanoBot observation requires an empty temporary directory")
    config = checked_private_file(spec["modelConfigFile"])
    oauth = checked_private_file(spec["modelOAuthTokenFile"])
    defaults = read(config)["agents"]["defaults"]
    if (defaults["provider"] != "openai_codex" or defaults["model"] != "openai-codex/gpt-6.2-sol"
            or defaults.get("fallbackModels") or defaults.get("fallback_models")):
        raise ValueError("Expected the reviewed NanoBot model")
    with TemporaryDirectory(dir=home) as tmp, patch.dict(os.environ), ExitStack() as stack:
        root = Path(tmp)
        os.environ.pop("AGENTBRIDGE_PI_ROUTES_FILE", None)
        os.environ.pop("AGENTBRIDGE_NANOBOT_ROUTES_FILE", None)
        archive = _archive(root, spec, options)
        mcp = _central(stack, root, spec)
        port = free_port()
        token = root / "service.token"
        private_file(token, secrets.token_urlsafe(36).encode())
        route = {"url": f"http://127.0.0.1:{port}", "instanceId": INSTANCE, "tokenFile": str(token),
                 "adapterVersion": spec["adapterVersion"],
                 "subjects": {subject: "cred-" + label for label, subject in mcp.subjects.items()}}
        routes = root / "routes.json"
        private_file(routes, json.dumps({"routes": {INSTANCE: route}}).encode())
        os.environ["AGENTBRIDGE_NANOBOT_ROUTES_FILE"] = str(routes)
        app = WorkspaceApplication(service=mcp.service, host_routes=NanoBotGatewayClient.from_environment())
        stack.callback(app.close)
        accounts, bindings = _enroll(app, mcp, spec["adapterVersion"], config)
        host = {
            "instanceId": INSTANCE, "listenPort": port, "serviceTokenFile": str(token),
            "mcpUrl": mcp.meta["endpoint"], "stateDir": str(root / "state"),
            "modelOAuthTokenFile": str(oauth), "bindings": bindings, "trustedCardOrigins": [ORIGIN],
        }
        if spec.get("coordinatorPython"):
            host.update(enableSkills=True, enableSkillTrials=True, coordinatorProgram=str(archive / "coordinator"))
        private_file(archive / "host.json", json.dumps(host).encode())
        _start_worker(stack, root, spec, port, app.host_routes[INSTANCE])
        yield app, accounts, defaults["model"]
        if mcp.service.denied_business_attempts or mcp.calls:
            raise RuntimeError("NanoBot echo attempted a business operation")
