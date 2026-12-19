"""The installed embedded OpenClaw Gateway with its native Telegram channel.

Both network edges terminate on this computer. The Gateway and its plugins
receive no inherited credentials and the parent launcher denies all egress.
"""

import json
import os
import secrets
import sqlite3
import subprocess
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qsl, unquote, urlsplit

import httpx

from agentbridge.workspace.gateway import OpenClawGatewayClient
from tests.support.adapter_versions import ROOT
from tests.support.conversation_matrix_fixture import serve
from tests.support.interaction_acceptance import free_port
from tests.support.nanobot_b4_contract import stop, wait_for
from tests.support.nanobot_sdk_probe import model_server
from tests.support.pi_sdk_probe import private

PLUGIN = ROOT / "integrations/openclaw-agentbridge"
PLUGIN_ID = "agentbridge-interactions"
ADAPTER = json.loads((PLUGIN / "package.json").read_text())["version"]
SDK = "2026.7.1"
PROVIDER = "agentbridge-shared"
MODEL = "labmodel"


class NativeTelegram:
    """Only the remote Bot API is simulated. OpenClaw owns getUpdates and reply delivery."""

    def __init__(self, stack, owner):
        self.bot = {"id": 8807, "is_bot": True, "first_name": "Fixture", "username": "context_fixture_bot"}
        self.chat = {"id": int(owner), "type": "private", "first_name": "Lab"}
        self.token = str(self.bot["id"]) + ":" + secrets.token_urlsafe(24)
        self.sequence = 0
        self.media_files={}
        self.offset = int(time.time())
        self.updates = []
        self.observed = set()
        self.replies = {}
        self.ready = threading.Event()
        self.changed = threading.Condition()
        self.failures = 0

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_POST(handler):
                url = urlsplit(handler.path)
                prefix = "/bot" + self.token + "/"
                if not unquote(url.path).startswith(prefix):
                    return handler.send_error(403)
                method = unquote(url.path)[len(prefix) :]
                raw = handler.rfile.read(int(handler.headers.get("Content-Length", "0")))
                if raw and "json" in handler.headers.get("Content-Type", ""):
                    body = json.loads(raw)
                else:
                    body = dict(parse_qsl(raw.decode() or url.query))
                try:
                    with self.changed:
                        reply = self.dispatch(method, body)
                except (ValueError, KeyError, AssertionError):
                    self.failures += 1
                    return handler.send_error(400)
                data = json.dumps({"ok": True, "result": reply}).encode()
                handler.send_response(200)
                handler.send_header("Content-Type", "application/json")
                handler.send_header("Content-Length", str(len(data)))
                handler.end_headers()
                try:
                    handler.wfile.write(data)
                except (BrokenPipeError, ConnectionResetError):
                    pass

            def do_GET(handler):
                path=unquote(urlsplit(handler.path).path)
                if not path.startswith("/file/bot"):
                    return handler.do_POST()
                name=path.rsplit("/",1)[-1]
                if not path.startswith("/file/bot"+self.token+"/docs/") or name not in self.media_files:
                    return handler.send_error(404)
                body=self.media_files[name]
                handler.send_response(200)
                handler.send_header("Content-Length",str(len(body)))
                handler.send_header("Content-Type","application/pdf" if name.endswith(".pdf") else "image/png")
                handler.end_headers()
                handler.wfile.write(body)

        port = serve(stack, ThreadingHTTPServer(("127.0.0.1", 0), Handler))
        self.config = {
            "enabled": True,
            "botToken": self.token,
            "apiRoot": f"http://127.0.0.1:{port}",
            "dmPolicy": "allowlist",
            "allowFrom": [owner],
            "groupPolicy": "disabled",
            "commands": {"native": False, "nativeSkills": False},
            "streaming": {"mode": "off"},
            "replyToMode": "all",
            "dmHistoryLimit": 0,
            "historyLimit": 0,
        }

    def dispatch(self, method, data):
        if "chat_id" in data:
            assert int(data["chat_id"]) == self.chat["id"]
        if method == "getFile":
            key=data["file_id"]
            name=next(name for name in self.media_files if name.split(".")[0]==key)
            return {"file_id":key,"file_unique_id":key,"file_path":"docs/"+name,"file_size":len(self.media_files[name])}
        if method == "getMe":
            return self.bot
        if method == "getUpdates":
            self.ready.set()
            offset = int(data.get("offset", 0))
            self.updates = [u for u in self.updates if u["update_id"] >= offset]
            self.offset = max(offset, self.offset)
            if not self.updates and int(data.get("timeout", 0)) > 0:
                self.changed.wait(0.5)
            self.observed.update(u["update_id"] for u in self.updates)
            return self.updates.copy()
        if method == "getWebhookInfo":
            return {"url": "", "pending_update_count": len(self.updates)}
        if method == "getMyCommands":
            return []
        if method in {
            "deleteWebhook",
            "setMyCommands",
            "deleteMyCommands",
            "sendChatAction",
            "setMessageReaction",
            "answerCallbackQuery",
        }:
            return True
        assert method in {"sendMessage", "editMessageText", "editMessageReplyMarkup", "deleteMessage"}
        assert int(data["chat_id"]) == self.chat["id"]
        if method == "sendMessage":
            self.sequence += 1
            number = self.sequence
            result = {"message_id": number, "chat": self.chat, "from": self.bot, "date": int(time.time())}
            params = data.get("reply_parameters") or {}
            if isinstance(params, str):
                params = json.loads(params)
            result["reply_to_message"] = {
                "message_id": int(data.get("reply_to_message_id") or params.get("message_id") or 0)
            }
        else:
            number = int(data["message_id"])
            result = self.replies[number]
        if method == "deleteMessage":
            del self.replies[number]
            return True
        if "text" in data:
            result["text"] = data["text"]
        self.replies[number] = result
        self.changed.notify_all()
        return result

    def send(self, text, *, reply_to=None, document=None):
        with self.changed:
            self.sequence += 1
            message_id = self.sequence
            update_id = self.offset
            self.offset += 1
            self.updates.append(
                {
                    "update_id": update_id,
                    "message": {
                        "message_id": message_id,
                        "date": int(time.time()),
                        "chat": self.chat,
                        "from": {"id": self.chat["id"], "first_name": "Lab", "is_bot": False},
                        "text": text,
                        **({"reply_to_message":self.replies[reply_to]} if reply_to else {}),
                    },
                }
            )
            if document:
                from tests.support.shared_media_samples import telegram_document
                record=self.updates[-1]["message"]
                record.pop("text")
                record.update(caption=text,document=telegram_document(self,document))
            self.changed.notify_all()

            def responses():
                # Legacy Web turns may also have an independent, unthreaded
                # mirror here. Never count a mirror as a reply to this update.
                return [
                    record
                    for n, record in self.replies.items()
                    if n > message_id and record["reply_to_message"]["message_id"] == message_id
                ]

            assert self.changed.wait_for(responses, timeout=45)
            self.changed.wait(0.25)
            replies = responses()
            assert not self.failures and update_id in self.observed and len(replies) == 1
            reply = replies[0]
            self.last_receipt = reply["message_id"]
            assert reply["reply_to_message"]["message_id"] == message_id
            return reply["text"]


def settings(port, secret, telegram, workspace, mcp, owner, model_port):
    plugin = {
        "mcpUrl": mcp,
        "autoPoll": False,
        "syncTimeline": True,
        "allowedCardOrigins": ["http://127.0.0.1:1"],
        "identityBindings": [
            {"channel": "telegram", "senderId": owner, "tokenEnv": "AB_GATEWAY_FIXTURE_USER"}
        ],
        "conversationModel": MODEL,
    }
    provider = {
        "baseUrl": f"http://127.0.0.1:{model_port}/v1",
        "api": "openai-completions",
        "apiKey": secrets.token_hex(24),
        "models": [
            {
                "id": MODEL,
                "name": MODEL,
                "input": ["text", "image"],
                "reasoning": False,
                "contextWindow": 128000,
                "maxTokens": 4096,
                "cost": {"input": 0, "output": 0, "cacheRead": 0, "cacheWrite": 0},
            }
        ],
    }
    config = {
        "gateway": {
            "mode": "local",
            "bind": "loopback",
            "port": port,
            "auth": {"mode": "token", "token": secret},
            "controlUi": {"enabled": False},
        },
        "browser": {"enabled": False},
        "cron": {"enabled": False},
        "session": {"dmScope": "per-channel-peer"},
        "channels": {"telegram": telegram},
        "skills": {"allowBundled": []},
        "agents": {
            "list": [{"id": "main", "default": True, "skills": []}],
            "defaults": {
                "workspace": str(workspace),
                "skipBootstrap": True,
                "contextInjection": "never",
                "heartbeat": {"every": "0m"},
                "model": {"primary": PROVIDER + "/" + MODEL, "fallbacks": []},
                "memorySearch": {"enabled": False},
            },
        },
        "plugins": {
            "slots": {"memory": "none", "contextEngine": PLUGIN_ID},
            "load": {"paths": [str(PLUGIN)]},
            "allow": [PLUGIN_ID, "telegram"],
            "entries": {
                "telegram": {"enabled": True},
                PLUGIN_ID: {
                    "enabled": True,
                    "hooks": {"allowConversationAccess": True, "allowPromptInjection": True},
                    "config": plugin,
                },
            },
        },
        "tools": {"allow": ["read"], "fs": {"workspaceOnly": True}, "elevated": {"enabled": False}},
        "models": {"mode": "replace", "providers": {PROVIDER: provider}},
    }
    if os.environ.get("AB_MATRIX_RUNTIME") == "1":
        del plugin["conversationModel"]
        del config["plugins"]["slots"]["contextEngine"]
        del config["models"]["providers"][PROVIDER]
        config["models"]["providers"]["lab"] = provider
        config["agents"]["defaults"]["model"]["primary"] = plugin["conversationRuntimeModel"] = "lab/" + MODEL
    return config


class Gateway:
    def __init__(self, directory, node):
        self.node = node
        self.home = directory / "openclaw"
        self.home.mkdir()
        self.port = free_port()
        self.secret = secrets.token_urlsafe(36)
        self.client = OpenClawGatewayClient(
            url=f"ws://127.0.0.1:{self.port}",
            node_executable=node,
            token_file=private(self.home / "gateway-token", self.secret),
            state_dir=self.home / "workspace-gateway",
        )

    def start(self, stack, central, model):
        executable = Path(os.environ["AB_MATRIX_OPENCLAW"])
        assert executable.name == "openclaw.mjs"
        assert json.loads((executable.parent / "package.json").read_text())["version"] == SDK
        central.service.text_only = True
        central.service.denied_business_attempts = []
        with sqlite3.connect(central.service.db_path) as db:
            db.execute(
                "INSERT OR REPLACE INTO agent_host_compatibility VALUES ('openclaw',?,'L3','isolated-only','fixture',CURRENT_TIMESTAMP)",
                (ADAPTER,),
            )
        owner = central.subjects["a"]
        # The plugin resolves this private route with its own MCP identity. The
        # project web endpoint is independently established by Workspace sign-in.
        central.service.tasks.ensure_endpoint(
            user_subject=owner,
            token_id=central.tokens["a"],
            agent_host="openclaw",
            endpoint_key=f"telegram:*:{owner}",
            client_type="telegram",
            external_subject=owner,
            account_id="default",
            conversation_ref=f"agent:main:telegram:direct:{owner}",
            capabilities=["timeline_message", "trusted_interaction"],
            route={"channel": "telegram", "accountId": "default", "to": owner},
        )
        bot = NativeTelegram(stack, owner)
        model_port = serve(stack, model_server(model))
        work = self.home / "workspace"
        work.mkdir()
        (self.home / "state").mkdir()
        for name in ("MEMORY", "SOUL", "AGENTS"):
            (work / (name + ".md")).write_text("FILE_SENTINEL_" + name)
        config = settings(
            self.port, self.secret, bot.config, work, central.meta["endpoint"], owner, model_port
        )
        env = {
            **os.environ,
            "HOME": str(self.home),
            "OPENCLAW_HOME": str(self.home),
            "OPENCLAW_STATE_DIR": str(self.home / "state"),
            "OPENCLAW_CONFIG_PATH": private(self.home / "openclaw.json", config),
            "AB_GATEWAY_FIXTURE_USER": (central.home / "a.token").read_text().strip(),
        }
        for key in (
            "NO_RESPAWN",
            "DISABLE_BONJOUR",
            "SKIP_CRON",
            "SKIP_GMAIL_WATCHER",
            "DISABLE_LAN_DISCOVERY",
            "GATEWAY_ALLOW_MULTI",
        ):
            env["OPENCLAW_" + key] = "1"
        log = stack.enter_context((self.home / "gateway.log").open("wb"))
        process = subprocess.Popen(
            [self.node, str(executable), "gateway", "run", "--port", str(self.port), "--bind", "loopback"],
            env=env,
            cwd=work,
            start_new_session=True,
            stdin=subprocess.DEVNULL,
            stdout=log,
            stderr=log,
        )
        stack.callback(stop, process)

        def ready():
            if not bot.ready.is_set():
                return False
            try:
                return httpx.get(
                    f"http://127.0.0.1:{self.port}/healthz", trust_env=False, timeout=1
                ).is_success
            except httpx.HTTPError:
                return False

        wait_for(process, ready, timeout=50)
        print("OpenClaw", SDK, "native Telegram polling")
        return bot


def check_gateway_failures(user, bot, models, ends, previous, turn):
    """An explicit provider error must not become a turn, a retry or a leaked mirror."""
    from tests.support.conversation_matrix import (
        change,
        check_messages,
        marks,
        select_host,
        view,
        web_request,
    )

    active = change(user, previous, "create", title="模型失败复验", endpointIds=list(ends.values()))
    history = []
    active = turn(active, history, "nanobot-web", "D0")
    select_host(user, "openclaw")
    model = models["openclaw"]
    for channel, prompt in (("web", "INPUT_D1"), ("telegram", "INPUT_D2")):
        counts = {name: len(item.calls) for name, item in models.items()}
        model.reject = prompt
        try:
            if channel == "web":
                reply = (
                    user.post("/api/chat/send-stream", json=web_request(prompt, active))
                    .raise_for_status()
                    .text
                )
                assert '"error"' in reply
            else:
                reply = bot.send(prompt)
                assert reply
        finally:
            model.reject = None
        assert not marks(reply)
        assert model.failures == ["synthetic_gateway_rejection"]
        model.failures.clear()
        assert marks(model.calls[-1]) == ["INPUT_D0", "ANSWER_D0", prompt]
        for name, item in models.items():
            assert len(item.calls) == counts[name] + (name == "openclaw")
        check_messages(view(user), history)
    active = turn(active, history, "openclaw-telegram", "D3")
    active = turn(active, history, "openclaw-web", "D4", retry_body=web_request("INPUT_D4", active))
    active = turn(active, history, "pi-web", "D5")
    # Native Web mirrors are allowed only in independent mode. The confirmed
    # shared answer belongs to the originating update, never to a second chat.
    with bot.changed:
        for record in bot.replies.values():
            if not record["reply_to_message"]["message_id"]:
                assert all("_L" in tag for tag in marks(record.get("text", "")))
    print("OpenClaw Web and native Telegram provider rejection and recovery passed")
    return change(user, active, "close", conversationId=active["activeId"])
