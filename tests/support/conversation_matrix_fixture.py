"""Fixture for the working-tree Pi/NanoBot shared conversation matrix.

Real Workspace, MCP, SDK workers and private-message consumers. The only model
and Telegram Bot API destinations are local synthetic servers.
"""

import json
import os
import secrets
import shutil
import sqlite3
import subprocess
import sys
import threading
import time
from contextlib import ExitStack, contextmanager
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from zipfile import ZipFile

import uvicorn

from agentbridge.admin.application import AdminControlPlane
from agentbridge.core.endpoint_instances import endpoint_instances
from agentbridge.core.workspace_query_delivery import registered
from agentbridge.mcp.resource_budget import BoundedMcpProtocol
from agentbridge.workspace.application import WorkspaceApplication
from agentbridge.workspace.nanobot_gateway import NanoBotGatewayClient, PiGatewayClient
from agentbridge.workspace.server import create_workspace_http_server, validate_workspace_server_config
from tests.support.adapter_versions import NANOBOT_ADAPTER_VERSION, PI_ADAPTER_VERSION, ROOT
from tests.support.channel_idle import close
from tests.support.interaction_acceptance import free_port
from tests.support.nanobot_b4_contract import stop, wait_for
from tests.support.nanobot_b4_files import login
from tests.support.nanobot_mcp_fixture import NanoBotMcpFixture
from tests.support.nanobot_sdk_probe import MODEL, model_server
from tests.support.nanobot_telegram_loopback import TelegramAPI, TelegramPilot, update
from tests.support.pi_sdk_probe import host_fixture, private
from tests.support.workspace_host_acceptance import add_fixture_signin
from tests.test_workspace import PASSWORD, FakeGateway, _create_account

BOTS = {"pi": 8801, "nanobot": 8001}
VERSIONS = {"pi": PI_ADAPTER_VERSION, "nanobot": NANOBOT_ADAPTER_VERSION}
ORIGIN = "https://trusted-card.invalid"


def serve(stack, server):
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
    thread.start()
    stack.callback(thread.join, 3)
    stack.callback(server.server_close)
    stack.callback(server.shutdown)
    return server.server_port


def peer(owner):
    return int(owner) if owner.isdecimal() else 501


class Bot:
    def __init__(self, stack, directory, gateway, owner):
        bot = BOTS[gateway.host_type]
        self.peer = peer(owner)
        self.updates, self.sent, self.polled = [], {}, set()
        self.media_files={}

        class Api(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(handler):
                path=handler.path.rsplit("/",1)[-1]
                if not handler.path.startswith("/file/bot"+api._token+"/docs/") or path not in self.media_files:
                    return handler.send_error(404)
                body=self.media_files[path]
                handler.send_response(200)
                handler.send_header("Content-Length",str(len(body)))
                handler.end_headers()
                handler.wfile.write(body)

            def do_POST(handler):
                body = json.loads(handler.rfile.read(int(handler.headers["Content-Length"])))
                method = handler.path.split("/")[-1]
                if method == "getMe":
                    result = {"id": bot, "is_bot": True, "username": f"fixture_{bot}_bot"}
                elif method=="getFile":
                    key=body["file_id"]
                    name=next(name for name in self.media_files if name.split(".")[0]==key)
                    result={"file_id":key,"file_unique_id":key,"file_size":len(self.media_files[name]),"file_path":"docs/"+name}
                elif method == "getWebhookInfo":
                    result = {"url": ""}
                elif method == "getUpdates":
                    result = [item for item in self.updates if item["update_id"] >= body.get("offset", 0)]
                    self.polled.update(item["update_id"] for item in result)
                elif method == "sendChatAction":
                    result = True
                elif method == "sendMessage":
                    assert body["chat_id"] == self.peer
                    receipt = max(4000, max(self.sent,default=0)+1, self.updates[-1]["message"]["message_id"]+1)
                    self.sent[receipt] = body
                    result = {
                        "message_id": receipt,
                        "chat": {"id": self.peer, "type": "private"},
                        "from": {"id": bot, "is_bot": True},
                    }
                    if body.get("reply_parameters"):
                        result["reply_to_message"] = {"message_id": body["reply_parameters"]["message_id"]}
                else:
                    return handler.send_error(404)
                raw = json.dumps({"ok": True, "result": result}).encode()
                handler.send_response(200)
                handler.send_header("Content-Type", "application/json")
                handler.send_header("Content-Length", str(len(raw)))
                handler.end_headers()
                handler.wfile.write(raw)

        port = serve(stack, ThreadingHTTPServer(("127.0.0.1", 0), Api))
        api = TelegramAPI(
            secrets.token_hex(16), connection_factory=lambda: HTTPConnection("127.0.0.1", port, timeout=8)
        )
        stack.callback(api.close)
        self.pilot = TelegramPilot(
            directory / f"tg-{bot}.sqlite",
            api=api,
            bot_id=bot,
            instance=gateway.instance_id,
            gateway=gateway,
            bindings=dict,
            allow_pairing=True,
            sender_subject=lambda chat: owner if chat == self.peer else None,
        )
        stack.callback(close, self.pilot)
        self.pilot.verify()

    def send(self, message, *, when_working=None, reply_to=None, document=None):
        number = max(101 + len(self.updates), max(self.sent,default=0)+1)
        extra = {}
        if reply_to is not None:
            extra["reply_to_message"] = {"message_id": reply_to, "chat":{"type":"private","id":self.peer},
                    "from":{"id":self.pilot.bot_id,"is_bot":True},"text":self.sent[reply_to]["text"]}
        item=update(number,self.peer,number,text=message,**extra)
        if document:
            from tests.support.shared_media_samples import telegram_document
            item["message"].pop("text")
            item["message"].update(caption=message,document=telegram_document(self,document))
        self.updates.append(item)
        deadline = time.monotonic() + 35
        while time.monotonic() < deadline:
            self.pilot.poll_once()
            state = self.pilot._record(self.peer, number)
            if state and state["state"] == "working" and when_working:
                when_working()
                when_working = None
            if state and state["state"] not in {"accepting", "working"}:
                break
            time.sleep(0.08)
        assert number in self.polled and state and state["state"] == "delivered", state and state["state"]
        self.last_receipt = state["receipt"]
        reply = self.sent[state["receipt"]]
        assert reply["reply_parameters"]["message_id"] == number and reply["chat_id"] == self.peer
        return reply["text"]


def register(directory, central, port, host):
    """Provision an independent L3 credential and route for each host and principal."""
    instance = host + "-office"
    service = private(directory / f"{host}.token", secrets.token_urlsafe(38))
    pilot = {"botId": str(BOTS[host]), "username": f"fixture_{BOTS[host]}_bot"}
    if host == "pi":
        pilot["allowedSenders"] = {central.subjects["a"]: str(peer(central.subjects["a"]))}
    route = {
        "instanceId": instance,
        "url": f"http://127.0.0.1:{port}",
        "tokenFile": service,
        "subjects": {s: f"{host}-subject-{label}" for label, s in central.subjects.items()},
        "adapterVersion": VERSIONS[host],
        "telegram": pilot,
        "requiredLevel": "L3",
    }
    os.environ[f"AGENTBRIDGE_{host.upper()}_ROUTES_FILE"] = private(
        directory / f"{host}-routes.json", {"routes": {instance: route}}
    )
    with sqlite3.connect(central.service.db_path) as db:
        db.execute(
            "INSERT OR REPLACE INTO agent_host_compatibility VALUES (?,?,'L3','isolated-only','fixture',CURRENT_TIMESTAMP)",
            (host, VERSIONS[host]),
        )
    return route


def accounts(stack, directory, central, gateway):
    control = AdminControlPlane(
        service=central.service, identity_store=central.identities, workspace_gateway=gateway
    )
    actor = control.accounts.create(
        username="fixture_admin",
        password=secrets.token_urlsafe(34) + "aA1!",
        role="admin",
        must_change_password=False,
    )

    def action(host, operation, **params):
        return control.configure_workspace_host(
            actor=actor,
            request_ip="127.0.0.1",
            action=operation,
            body={"instance_id": host + "-office", "reason": "会话隔离测试", **params},
        )

    bindings = {host: {} for host in BOTS}
    files = {host: {} for host in BOTS}
    for host in BOTS:
        action(
            host,
            "save",
            route_ref=host + "-office",
            display_name="Pi" if host == "pi" else "NanoBot",
            state="enabled",
            subjects=list(central.subjects.values()),
            expected_revision=0,
        )
    for who, subject in central.subjects.items():
        account = _create_account(
            central.service,
            user_subject=subject,
            username="pilot" + who,
            client_type="web",
            endpoint_key="web:synthetic:" + who,
        )
        control.workspace_hosts.directory.choices(account["account_id"])
        for host in BOTS:
            web = action(host, "bind", account_id=account["account_id"], expected_revision=1)
            bindings[host][who] = {
                k: web[k]
                for k in ("user_subject", "endpoint_id", "endpoint_key", "session_key", "credential_ref")
            }
            issued = central.identities.issue(
                user_subject=subject,
                expected_principal_ref=subject,
                ttl_seconds=7200,
                label=f"workspace-{host}:{host}-office:{web['credential_ref']}",
            )
            stack.callback(central.identities.revoke, issued["token_id"])
            files[host][who] = private(directory / f"{host}-{who}.token", issued["token"])
        control.workspace_hosts.directory.set_default(account["account_id"], "pi-office", expected_revision=1)
    return bindings, files


def start_nano(stack, directory, python, gateway, route, url, bindings, files, options, model):
    version = subprocess.check_output(
        [python, "-I", "-c", 'from importlib.metadata import version;print(version("nanobot-ai"))'], text=True
    ).strip()
    assert version == "0.4.2"
    release = directory / "nanobot"
    package = "nanobot_agentbridge"
    shutil.copytree(
        ROOT / "integrations/nanobot-agentbridge" / package,
        release / package,
        ignore=shutil.ignore_patterns("__pycache__"),
    )
    # The stock subprocess imports its central library from a sibling ZIP.
    # Stage working-tree Python modules only, without making a release or using git archive.
    with ZipFile(release / "agentbridge.whl", "x") as archive:
        for path in (ROOT / "agentbridge").rglob("*"):
            if path.suffix in {".py", ".json"}:
                archive.write(path, str(path.relative_to(ROOT)))
    port = serve(stack, model_server(model))
    api = {"preferredApi": "chat_completions", "supportedApis": ["chat_completions"]}
    config = private(
        directory / "model-nano.json",
        {
            "providers": {
                "custom": {
                    "apiKey": secrets.token_hex(32),
                    "apiBase": f"http://127.0.0.1:{port}/v1",
                    "api": api,
                }
            },
            "agents": {"defaults": {"provider": "custom", "model": MODEL, "api": api}},
        },
    )
    spec = private(
        directory / "host-nano.json",
        dict(
            instanceId="nanobot-office",
            mcpUrl=url,
            listenPort=int(route["url"].rsplit(":", 1)[1]),
            stateDir=str(directory / "nano-state"),
            serviceTokenFile=route["tokenFile"],
            enableSkills=True,
            **options,
            bindings=[
                dict(binding, tokenFile=files[who], modelConfigFile=config)
                for who, binding in bindings.items()
            ],
        ),
    )
    launch = (
        'import sys;r=sys.argv.pop(1);sys.path[:0]=[r,r+"/agentbridge.whl"];'
        "from nanobot_agentbridge.server import main;main()"
    )
    process = subprocess.Popen(
        [python, "-I", "-B", "-c", launch, str(release), "--config", spec],
        start_new_session=True,
        cwd=directory,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    stack.callback(stop, process)
    wait_for(process, lambda: gateway.readiness()["available"])


@contextmanager
def fixture(directory, node, sdk, nano, models, *, skills=False, writes=False, continuity=False):
    with ExitStack() as stack:
        gateway_host = None
        if "openclaw" in models:
            from tests.support.conversation_matrix_gateway import Gateway

            gateway_host = Gateway(directory, node)
        options = {"trusted_card_origin": ORIGIN}
        if writes:
            from tests.support.conversation_matrix_writes import WriteSuite, isolated_service

            card_port = free_port()
            options = {
                "service_class": isolated_service,
                "trusted_card_origin": f"http://127.0.0.1:{card_port}",
            }
        port = free_port()
        central = NanoBotMcpFixture(
            directory / "central",
            f"http://127.0.0.1:{port}",
            port,
            subjects={"a": "21111", "b": "21112"} if gateway_host else None,
            **options,
        )
        stack.callback(central.close)
        if continuity:
            from tests.support.conversation_matrix_continuity import Continuity
            suite = Continuity(stack, central, card_port, node)
        else:
            suite = WriteSuite(stack, central, card_port) if writes else None
        if skills:
            from tests.support.conversation_matrix_skills import SkillSuite

            suite = SkillSuite(stack, central)
        ports = {host: free_port() for host in BOTS}
        routes = {host: register(directory, central, ports[host], host) for host in BOTS}
        if gateway_host:
            legacy = gateway_host.client
        else:
            legacy = FakeGateway()
            legacy.diagnostics = lambda: {"configured": True}
        bindings, files = accounts(stack, directory, central, legacy)
        daemon = uvicorn.Server(
            uvicorn.Config(
                central.app,
                host="127.0.0.1",
                port=port,
                http=BoundedMcpProtocol,
                ws="none",
                access_log=False,
                log_level="error",
            )
        )
        thread = threading.Thread(target=daemon.run, daemon=True)
        thread.start()
        stack.callback(thread.join, 5)
        stack.callback(setattr, daemon, "should_exit", True)
        gateways = {**PiGatewayClient.from_environment(), **NanoBotGatewayClient.from_environment()}
        for host in BOTS:
            coord = directory / (host + "-coordinator")
            coord.write_text(
                "#!"
                + sys.executable
                + " -I\nimport sys\nsys.path[:0]="
                + repr([str(ROOT / "integrations/reference-host"), str(ROOT)])
                + ("\nsys.argv[1:]=['--host-type','pi']" if host == "pi" else "")
                + "\nfrom reference_host.bound_coordinator import main\nmain()\n"
            )
            coord.chmod(0o700)
            options = {
                "coordinatorProgram": str(coord),
                "trustedCardOrigins": [ORIGIN],
                "telegramPilot": routes[host]["telegram"],
            }
            if host == "pi":
                stack.enter_context(
                    host_fixture(
                        directory,
                        node,
                        sdk,
                        {**central.meta, "tokenFiles": files[host]},
                        bindings[host],
                        port=ports[host],
                        token_file=routes[host]["tokenFile"],
                        model=models[host],
                        options={**options, "requiredLevel": "L3"},
                    )
                )
            else:
                start_nano(
                    stack,
                    directory,
                    nano,
                    gateways[host + "-office"],
                    routes[host],
                    central.meta["endpoint"],
                    bindings[host],
                    files[host],
                    options,
                    models[host],
                )
        native = gateway_host.start(stack, central, models["openclaw"]) if gateway_host else None
        workspace = stack.enter_context(ExitStack())
        users = {}

        def start_workspace():
            workspace.close()
            app = WorkspaceApplication(service=central.service, gateway=legacy, host_routes=gateways)
            workspace.callback(app.close)
            port = free_port()
            base = f"http://127.0.0.1:{port}"
            settings = validate_workspace_server_config(
                host="127.0.0.1", port=port, public_base_url=base, tls_cert=None, tls_key=None
            )
            web = create_workspace_http_server(config=settings, application=app)
            add_fixture_signin(web, base, {"pilota": PASSWORD, "pilotb": PASSWORD})
            serve(workspace, web)
            from tests.support.conversation_matrix import UnifiedPage
            users.update({who: UnifiedPage(workspace.enter_context(login(base, "pilot" + who)))
                          for who in central.subjects})
            return app, base

        app, base = start_workspace()
        if continuity:
            suite.restart_workspace = start_workspace
        bots = {}
        for host, bot in BOTS.items():
            instance = host + "-office"
            gateway = gateways[instance]
            owner = central.subjects["a"]
            user = users["a"]
            if native and host == "nanobot":
                # Disable inherited OpenClaw pairing. This fixture verifies a fresh
                # two-ended grant on the same Telegram account for each bot.
                user.post("/api/hosts/telegram/revoke", json={"instance_id": instance}).raise_for_status()
            challenge = (
                user.post("/api/hosts/telegram/begin", json={"instance_id": instance})
                .raise_for_status()
                .json()
            )
            answer = gateway.present_telegram_challenge(bot, peer(owner), challenge["code"])
            paired = (
                user.post(
                    "/api/hosts/telegram/confirm",
                    json={
                        "instance_id": instance,
                        "challenge_id": challenge["challenge_id"],
                        "confirmation_code": answer,
                    },
                )
                .raise_for_status()
                .json()
            )
            assert paired["state"] == "linked"
            assert gateway.resolve_telegram_sender(bot, peer(owner))["user_subject"] == owner
            bots[host] = Bot(stack, directory, gateway, owner)
        with app.store._connect() as db:
            owner = central.subjects["a"]
            scopes = list(endpoint_instances(db, owner).values())
            for host in BOTS:
                scope = (host, host + "-office")
                assert registered(db, owner, host, scope, None) and scopes.count(scope) == 2
        if native:
            bots["openclaw"] = native
        # Telegram timestamps are whole seconds. Only posts after pairing are valid.
        time.sleep(1.01)
        yield base + "/fixture-signin", users, bots, suite
