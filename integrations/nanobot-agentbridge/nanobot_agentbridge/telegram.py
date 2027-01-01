"""Private-chat Telegram Bot API consumer for a single reviewed host instance.

Start with python -m nanobot_agentbridge.telegram --config /absolute/private/config.json.
The AgentBridge wheel supplies the same authenticated local host client as Workspace.
"""

from __future__ import annotations

import argparse
import fcntl
import hashlib
import http.client
import json
import os
import re
import socket
import sqlite3
import threading
import time
from copy import deepcopy
from functools import partial
from pathlib import Path

from urllib.parse import urlsplit

from agentbridge.core.chat_mirror import public_mirror_text
from agentbridge.workspace.gateway import GatewayRequestError
from agentbridge.workspace.nanobot_gateway import NanoBotGatewayClient

from .private_files import private_directory, private_text
from .telegram_credentials import bot_token
from .telegram_presentation import (
    format_ordinary_telegram_message,
    render_interaction_message,
    render_result_view_message,
)
from . import telegram_media
from .telegram_text import split_telegram_text
from .telegram_navigation import TelegramNavigation, command as navigation_command
from .telegram_timeline import TelegramTimeline, telegram_answer, telegram_text_fits
from .telegram_direct_replies import DirectReplies


from .telegram_errors import TelegramRejected, TelegramUnavailable, numeric


class TelegramAPI:
    _SAFE_RECONNECT_METHODS = frozenset({"getMe", "getWebhookInfo", "getUpdates", "getFile", "sendChatAction"})
    _DEFAULT_TIMEOUT = 8
    _SEND_TIMEOUT = 15
    _SEND_KEEPALIVE_MAX_IDLE_SECONDS = 25.0

    def __init__(self, token, connection_factory=None, *, private_sender=None):
        if (
            not isinstance(token, str)
            or not token
            or not all(c.isascii() and (c.isalnum() or c in "_-:") for c in token)
        ):
            raise ValueError("Invalid Telegram credential")
        self._token = token
        self._private_sender = private_sender
        self._custom_factory = connection_factory
        self._connect = connection_factory or (
            lambda: http.client.HTTPSConnection("api.telegram.org", timeout=self._DEFAULT_TIMEOUT)
        )
        self._lock = threading.Lock()
        self._conn = None
        self._last_used = 0.0
        self._updates_stopped = False

    def _open_connection(self, *, timeout: int):
        if self._custom_factory is not None:
            return self._custom_factory()
        return http.client.HTTPSConnection("api.telegram.org", timeout=timeout)

    def interrupt_updates(self):
        # Only the dedicated getUpdates transport calls this. Its reader holds
        # _lock while waiting, so shutdown the socket before joining the worker.
        self._updates_stopped = True
        stream = getattr(self._conn, "sock", None)
        if stream is not None:
            try:
                stream.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass

    def _close_conn(self) -> None:
        conn = self._conn
        self._conn = None
        if conn is not None:
            try:
                conn.close()
            except OSError:
                pass

    def close(self) -> None:
        with self._lock:
            self._close_conn()

    def call(self, method, **params):
        payload = json.dumps(params).encode()
        headers = {"Content-Type": "application/json", "Connection": "keep-alive"}
        return self._post(method, payload, headers, chat=params.get("chat_id"))

    def send_document(self, chat, filename, content_type, data):
        import httpx
        upload = httpx.Request("POST", "https://api.telegram.org",
                               data={"chat_id": str(chat)}, files={"document": (filename, data, content_type)})
        return self._post("sendDocument", upload.read(), {"Content-Type": upload.headers["Content-Type"],
                                                         "Connection": "keep-alive"}, chat=chat)

    def _post(self, method, payload, headers, *, chat=None):
        path = f"/bot{self._token}/{method}"
        target_timeout = (
            self._DEFAULT_TIMEOUT if method in self._SAFE_RECONNECT_METHODS else self._SEND_TIMEOUT
        )
        with self._lock:
            for attempt in range(2):
                if method == "getUpdates" and self._updates_stopped:
                    raise TelegramUnavailable("Update reader stopped")
                if (self._private_sender is not None and method not in {"getMe", "getWebhookInfo", "getUpdates", "getFile"}
                        and not self._private_sender(chat)):
                    raise TelegramUnavailable("Private channel destination is no longer authorized")
                # Avoid writing a non-idempotent sendMessage onto a socket nearing proxy/server idle close.
                if (
                    self._conn is not None
                    and method not in self._SAFE_RECONNECT_METHODS
                    and (time.monotonic() - self._last_used) >= self._SEND_KEEPALIVE_MAX_IDLE_SECONDS
                ):
                    self._close_conn()
                reused = self._conn is not None
                connection = self._conn if reused else self._open_connection(timeout=target_timeout)
                if reused and self._custom_factory is None:
                    connection.timeout = target_timeout
                    sock = getattr(connection, "sock", None)
                    if sock is not None:
                        try:
                            sock.settimeout(target_timeout)
                        except OSError:
                            pass
                self._conn = connection
                try:
                    connection.request("POST", path, payload, headers)
                    response = connection.getresponse()
                    raw = response.read(1_048_577)
                    will_close = getattr(response, "will_close", True)
                    if will_close:
                        self._close_conn()
                    else:
                        self._last_used = time.monotonic()
                    if len(raw) > 1_048_576:
                        raise TelegramUnavailable("Telegram request was not confirmed")
                    data = json.loads(raw)
                    # Only a complete, consistent Bot API rejection proves that no
                    # message was accepted. HTTP errors or broken receipts alone do not.
                    if (isinstance(data, dict) and data.get("ok") is False
                            and type(data.get("error_code")) is int
                            and 400 <= data["error_code"] < 500
                            and response.status == data["error_code"]):
                        parameters = data.get("parameters")
                        delay = parameters.get("retry_after") if isinstance(parameters, dict) else None
                        delay = delay if type(delay) is int and 1 <= delay <= 86400 else None
                        raise TelegramRejected(data["error_code"], delay)
                    if response.status != 200:
                        raise TelegramUnavailable("Telegram request was not confirmed")
                    if (
                        not isinstance(data, dict)
                        or data.get("ok") is not True
                        or "result" not in data
                    ):
                        raise TelegramUnavailable("Invalid Telegram receipt")
                    return data["result"]
                except (
                    http.client.RemoteDisconnected,
                    http.client.CannotSendRequest,
                    ConnectionResetError,
                    BrokenPipeError,
                ):
                    self._close_conn()
                    if attempt == 0 and reused and method in self._SAFE_RECONNECT_METHODS:
                        continue
                    raise TelegramUnavailable(
                        "Telegram request could not be reconciled"
                    ) from None
                except (OSError, ValueError, http.client.HTTPException):
                    self._close_conn()
                    raise TelegramUnavailable(
                        "Telegram request could not be reconciled"
                    ) from None


class TelegramPilot:
    def __init__(
        self, database, *, api, bot_id, instance, gateway, bindings, bot_username=None,
        allow_pairing=False, sender_subject=None, update_reader=None
    ):
        self.api, self.bot_id, self.instance = api, bot_id, instance
        self.gateway, self.bindings = gateway, bindings
        self.host_type = getattr(gateway, "host_type", "nanobot")
        if self.host_type not in {"nanobot", "pi"} or (self.host_type == "pi" and not callable(sender_subject)):
            raise ValueError("Pi Telegram requires a reviewed private sender")
        self.update_reader = update_reader
        self.wake = threading.Event()
        self.sender_subject = sender_subject
        self.bot_username = bot_username
        self.allow_pairing = allow_pairing
        self.next_notifications = 0.0
        self.next_workspace_images = 0.0
        self._typing_at: dict[int, float] = {}
        self._paired_bindings: dict[int, dict] = {}
        self._mirror_peers_cache: list[int] = []
        self._mirror_peers_at: float = 0.0
        self._mirror_peers_interval: float = 10.0
        self.db = sqlite3.connect(database)
        self.db.row_factory = sqlite3.Row
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS channel_meta(bot INTEGER PRIMARY KEY, next_update INTEGER, observed_at REAL);
            CREATE TABLE IF NOT EXISTS messages(
                bot INTEGER, chat INTEGER, message INTEGER, subject TEXT, binding_hash TEXT,
                state TEXT, run_id TEXT, receipt INTEGER, PRIMARY KEY(bot,chat,message));
            CREATE INDEX IF NOT EXISTS messages_waiting ON messages(bot,state);
            CREATE TABLE IF NOT EXISTS telegram_conversation_messages(
                bot INTEGER,chat INTEGER,message INTEGER,PRIMARY KEY(bot,chat,message));
            CREATE TABLE IF NOT EXISTS telegram_shared_files(
                bot INTEGER,chat INTEGER,file_hash TEXT NOT NULL,state TEXT NOT NULL,receipt INTEGER,
                PRIMARY KEY(bot,chat,file_hash),UNIQUE(bot,chat,receipt));
            UPDATE telegram_shared_files SET state='delivery_unknown' WHERE state='sending';
            CREATE TABLE IF NOT EXISTS telegram_inbound_sources(
                bot INTEGER,chat INTEGER,message INTEGER,binding_json TEXT NOT NULL,pairing TEXT NOT NULL,
                received_at TEXT NOT NULL,PRIMARY KEY(bot,chat,message));
            CREATE TABLE IF NOT EXISTS telegram_card_deliveries(
                bot INTEGER NOT NULL, chat INTEGER NOT NULL, dedupe_key TEXT NOT NULL,
                delivery TEXT, state TEXT NOT NULL, receipt INTEGER,
                PRIMARY KEY(bot,chat,dedupe_key));
            UPDATE telegram_card_deliveries SET state='delivery_unknown' WHERE state='sending';
            CREATE TABLE IF NOT EXISTS telegram_run_traces(
                bot INTEGER NOT NULL,
                chat INTEGER NOT NULL,
                message INTEGER NOT NULL,
                message_key_sha256 TEXT NOT NULL,
                request_key_sha256 TEXT NOT NULL,
                run_id TEXT,
                task_id TEXT,
                last_confirmed_stage TEXT NOT NULL,
                failure_stage TEXT,
                failure_category TEXT,
                terminal_state TEXT NOT NULL,
                delivery_state TEXT NOT NULL,
                delivery_receipt INTEGER,
                recovery_allowed TEXT NOT NULL,
                updated_at REAL NOT NULL,
                PRIMARY KEY(bot,chat,message));
        """)

        from .channel_work import ChannelDiagnostics, ChannelExecutor
        self.diagnostics = ChannelDiagnostics(self.db)
        self.control_executor = ChannelExecutor(self.wake.set)
        from .channel_steps import ChannelSteps
        self.legacy_steps = ChannelSteps(self)

        from .native_card_closures import NativeCardClosures
        self.native_card_closures = NativeCardClosures(self)
        from .native_cards import NativeCards
        self.native_cards = NativeCards(self)
        from .telegram_result_cards import PiResultCards
        self.result_cards = PiResultCards(self)

        self.navigation = TelegramNavigation(self)
        self.timeline = TelegramTimeline(self)
        self.direct_replies = DirectReplies(self)
        from .telegram_daily_work import mark_interrupted
        mark_interrupted(self)
        from .telegram_media_projection import MediaProjection
        self.media_projection = MediaProjection(self)
        # Only legacy reading rows have no independent source proof to retain.
        with self.db:
            self.db.execute("DELETE FROM messages WHERE bot=? AND state='reading_media'", (self.bot_id,))
        self.terminal = None
        if allow_pairing:
            from .notifications import TerminalMessages
            self.terminal = TerminalMessages(self)

    def _typing(self, chat: int) -> None:
        now = time.monotonic()
        if now - self._typing_at.get(chat, 0.0) < 4.0:
            return
        self._typing_at[chat] = now
        try:
            self.api.call("sendChatAction", chat_id=chat, action="typing")
        except TelegramUnavailable:
            pass

    def verify(self):
        me = self.api.call("getMe")
        if (
            not isinstance(me, dict)
            or me.get("is_bot") is not True
            or me.get("id") != self.bot_id
            or (
                self.bot_username is not None
                and me.get("username") != self.bot_username
            )
        ):
            raise ValueError("Telegram bot identity did not match the configured pilot")
        hook = self.api.call("getWebhookInfo")
        if not isinstance(hook, dict) or hook.get("url") != "":
            raise ValueError(
                "This pilot requires an independent polling bot without a webhook"
            )

    def _binding_snapshot(self, chat):
        """Capture local routing inputs on the sole channel owner."""
        subject = self.sender_subject(chat) if self.sender_subject is not None else None
        if self.sender_subject is not None and subject is None:
            # Preserve the private-sender gate before reading any configured
            # identity mapping, including in an asynchronous route check.
            return {"chat": chat, "subject": None, "permitted": False,
                    "static": None, "cached": None, "allow_pairing": self.allow_pairing}
        return {"chat": chat, "subject": subject,
                "permitted": self.sender_subject is None or subject is not None,
                "static": deepcopy(self.bindings().get(str(chat))),
                "cached": deepcopy(self._paired_bindings.get(chat)),
                "allow_pairing": self.allow_pairing}

    def _read_binding(self, snapshot):
        """Network-only check of one frozen route; no channel state is mutated."""
        chat = snapshot["chat"]
        binding, cached = deepcopy(snapshot["static"]), deepcopy(snapshot["cached"])
        if not snapshot["permitted"]:
            return {"binding": None, "cached": cached}
        used_cached_pair = False
        try:
            if not binding and snapshot["allow_pairing"]:
                if cached is not None:
                    binding = cached
                    used_cached_pair = True
                else:
                    binding = self.gateway.resolve_telegram_sender(self.bot_id, chat)
                    if binding:
                        cached = binding
            if not binding:
                return {"binding": None, "cached": cached}
            try:
                verified = self.gateway.verify_telegram_binding(binding)
            except GatewayRequestError as exc:
                if exc.code == self.host_type.upper() + "_BINDING_UNAVAILABLE" and used_cached_pair:
                    # Host process may have restarted and cleared in-memory routes; re-resolve once.
                    cached = None
                    binding = self.gateway.resolve_telegram_sender(self.bot_id, chat)
                    if not binding:
                        return {"binding": None, "cached": cached}
                    cached = binding
                    verified = self.gateway.verify_telegram_binding(binding)
                else:
                    raise
            if not verified:
                cached = None
                if used_cached_pair:
                    binding = self.gateway.resolve_telegram_sender(self.bot_id, chat)
                    if not binding:
                        return {"binding": None, "cached": cached}
                    if not self.gateway.verify_telegram_binding(binding):
                        return {"binding": None, "cached": cached}
                    cached = binding
                else:
                    return {"binding": None, "cached": cached}
        except GatewayRequestError as exc:
            if exc.code == self.host_type.upper() + "_BINDING_UNAVAILABLE":
                return {"binding": None, "cached": None}
            return {"binding": None, "cached": cached, "unavailable": True}
        if snapshot["subject"] is not None and binding.get("user_subject") != snapshot["subject"]:
            return {"binding": None, "cached": None}
        return {"binding": binding, "cached": cached}

    def _accept_binding(self, snapshot, result):
        """Consume this check once, rejecting changed local inputs before use."""
        if self._binding_snapshot(snapshot["chat"]) != snapshot:
            return None, None
        if not snapshot["permitted"]:
            return None, None
        chat, cached = snapshot["chat"], result["cached"]
        if cached is None:
            self._paired_bindings.pop(chat, None)
        else:
            self._paired_bindings[chat] = deepcopy(cached)
        if result.get("unavailable"):
            raise TelegramUnavailable("Central Telegram identity temporarily unavailable")
        binding = result["binding"]
        if not binding:
            return None, None
        digest = hashlib.sha256(
            json.dumps(
                [self.instance, self.bot_id, chat, binding],
                sort_keys=True,
                ensure_ascii=False,
            ).encode()
        ).hexdigest()
        return binding, digest

    def _binding(self, chat):
        snapshot = self._binding_snapshot(chat)
        return self._accept_binding(snapshot, self._read_binding(snapshot))

    def _key(self, chat, message):
        return f"tg:{self.bot_id}:{chat}:{message}"

    def _shared(self, chat, message):
        return self.db.execute(
            "SELECT 1 FROM telegram_conversation_messages WHERE bot=? AND chat=? AND message=?",
            (self.bot_id, chat, message),
        ).fetchone() is not None

    def _state(self, chat, message, state, *, run=None, receipt=None, public_answer=None, confirmed_part=None):
        with self.db:
            if confirmed_part:
                self.db.execute("INSERT INTO telegram_reply_parts VALUES(?,?,?,?,?,?)",
                                (self.bot_id, chat, message, *confirmed_part))
            self.db.execute(
                """UPDATE messages SET state=?,run_id=COALESCE(?,run_id),receipt=COALESCE(?,receipt)
                WHERE bot=? AND chat=? AND message=?""",
                (state, run, receipt, self.bot_id, chat, message),
            )
            if public_answer is not None and not self._shared(chat, message):
                self.timeline.queue(chat, message, "assistant", public_answer)

    def _record(self, chat, message):
        return self.db.execute(
            "SELECT * FROM messages WHERE bot=? AND chat=? AND message=?",
            (self.bot_id, chat, message),
        ).fetchone()

    def _trace(self, chat, message, *, run_id=None, task_id=None, last_confirmed_stage=None,
               failure_stage=None, failure_category=None, terminal_state=None,
               delivery_state=None, delivery_receipt=None, recovery_allowed=None, clear_failure=False):
        from .turn_transport import RECOVERY_MODES, sanitize_category, sanitize_stage, sanitize_task_id
        msg_hash = hashlib.sha256(f"{self.bot_id}:{chat}:{message}".encode()).hexdigest()
        req_hash = hashlib.sha256(self._key(chat, message).encode()).hexdigest()
        now = time.time()
        safe_stage = sanitize_stage(last_confirmed_stage, "intake") if last_confirmed_stage is not None else None
        safe_f_stage = sanitize_stage(failure_stage, "host") if failure_stage is not None else None
        safe_f_cat = sanitize_category(failure_category, "other") if failure_category is not None else None
        safe_task = sanitize_task_id(task_id)
        safe_rec = recovery_allowed if recovery_allowed in RECOVERY_MODES else None
        with self.db:
            existing = self.db.execute(
                "SELECT * FROM telegram_run_traces WHERE bot=? AND chat=? AND message=?",
                (self.bot_id, chat, message),
            ).fetchone()
            if existing is None:
                self.db.execute(
                    """INSERT INTO telegram_run_traces
                       (bot, chat, message, message_key_sha256, request_key_sha256,
                        run_id, task_id, last_confirmed_stage, failure_stage, failure_category,
                        terminal_state, delivery_state, delivery_receipt, recovery_allowed, updated_at)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (
                        self.bot_id, chat, message, msg_hash, req_hash,
                        run_id, safe_task, safe_stage or "intake",
                        None if clear_failure else safe_f_stage,
                        None if clear_failure else safe_f_cat,
                        terminal_state or "accepting",
                        delivery_state or "pending",
                        delivery_receipt,
                        safe_rec or "none",
                        now,
                    ),
                )
            else:
                next_f_stage = None if clear_failure else (safe_f_stage if safe_f_stage is not None else existing["failure_stage"])
                next_f_cat = None if clear_failure else (safe_f_cat if safe_f_cat is not None else existing["failure_category"])
                self.db.execute(
                    """UPDATE telegram_run_traces
                       SET run_id=COALESCE(?, run_id),
                           task_id=COALESCE(?, task_id),
                           last_confirmed_stage=COALESCE(?, last_confirmed_stage),
                           failure_stage=?,
                           failure_category=?,
                           terminal_state=COALESCE(?, terminal_state),
                           delivery_state=COALESCE(?, delivery_state),
                           delivery_receipt=COALESCE(?, delivery_receipt),
                           recovery_allowed=COALESCE(?, recovery_allowed),
                           updated_at=?
                       WHERE bot=? AND chat=? AND message=?""",
                    (
                        run_id, safe_task, safe_stage,
                        next_f_stage, next_f_cat,
                        terminal_state, delivery_state, delivery_receipt, safe_rec,
                        now, self.bot_id, chat, message,
                    ),
                )

    def trace(self, chat, message):
        from .turn_transport import lifecycle_state
        row = self.db.execute(
            """SELECT message_key_sha256, request_key_sha256, run_id, task_id,
                      last_confirmed_stage, failure_stage, failure_category,
                      terminal_state, delivery_state, delivery_receipt, recovery_allowed, updated_at
               FROM telegram_run_traces WHERE bot=? AND chat=? AND message=?""",
            (self.bot_id, chat, message),
        ).fetchone()
        if row is None:
            return None
        data = dict(row)
        data["lifecycle_state"] = lifecycle_state(
            last_confirmed_stage=data["last_confirmed_stage"],
            failure_stage=data["failure_stage"],
            terminal_state=data["terminal_state"],
            delivery_state=data["delivery_state"],
            has_run=bool(data["run_id"]),
        )
        return data

    def ingest(self, update):
        from .channel_work import started
        intake_timing = started()
        msg = update.get("message")
        if not isinstance(msg, dict):
            return
        chat, sender = msg.get("chat") or {}, msg.get("from") or {}
        if not isinstance(chat, dict) or not isinstance(sender, dict):
            return
        chat_id, message_id = chat.get("id"), msg.get("message_id")
        if (
            chat.get("type") != "private"
            or not numeric(chat_id)
            or sender.get("is_bot") is not False
            or not numeric(sender.get("id"))
            or sender["id"] != chat_id
            or not numeric(message_id)
            or any(
                k in msg
                for k in (
                    "sender_chat",
                    "business_connection_id",
                    "forward_origin",
                    "via_bot",
                    "message_thread_id",
                )
            )
            or (not any(k in msg for k in telegram_media.MEDIA_FIELDS) and not telegram_text_fits(msg.get("text")))
        ):
            return
        if self.sender_subject is not None and self.sender_subject(chat_id) is None:
            return
        if self._record(chat_id,message_id):
            return
        if any(k in msg for k in telegram_media.MEDIA_FIELDS):
            telegram_media.receive(self, msg, chat_id, message_id)
            return
        enrollment = re.fullmatch(r"/agentbridge link ([A-Z2-9]{8})", msg["text"].strip())
        if enrollment and "reply_to_message" not in msg:
            with self.db:
                accepted = self.db.execute("INSERT OR IGNORE INTO messages VALUES (?,?,?,?,?,'enrolling',NULL,NULL)",
                    (self.bot_id,chat_id,message_id,"","")).rowcount
            if accepted:
                try:
                    confirmed = self.gateway.confirm_telegram_enrollment(self.bot_id,chat_id,enrollment[1])
                except GatewayRequestError:
                    self._state(chat_id,message_id,"enrollment_unknown")
                    return
                if confirmed:
                    self._invalidate_mirror_peers()
                    self._send(chat_id,message_id,"身份已确认，请回到原工作台页面完成账号设置。")
                else:
                    self._state(chat_id,message_id,"enrollment_denied")
            return
        if self.allow_pairing and (match:=re.fullmatch(r"/start ([A-Za-z0-9_-]{32})",msg["text"])):
            self._invalidate_mirror_peers()
            self._pair(chat_id,message_id,match[1])
            return
        binding, digest = self._binding(chat_id)
        if binding is None:
            # A private sender admitted for pairing may ask for their own
            # status. Do not start a model turn, resolve a quote or show tools.
            if (self.allow_pairing and msg["text"].strip() in {"/start", "/agentbridge", "/agentbridge status", "/status"}
                    and not any(key in msg for key in ("reply_to_message", "quote", "external_reply"))):
                with self.db:
                    accepted = self.db.execute(
                        "INSERT OR IGNORE INTO messages VALUES (?,?,?,?,?,'unpaired',NULL,NULL)",
                        (self.bot_id, chat_id, message_id, "", ""),
                    ).rowcount
                if accepted:
                    self._send(chat_id, message_id, "本私聊尚未绑定。请在本人已登录的工作台发起配对，再按提示回到本私聊。")
            return
        from .telegram_reception import preflight
        if not preflight(self,msg,chat_id,message_id,binding,digest):
            return
        text = msg["text"].strip()
        shared = self._shared(chat_id, message_id)
        navigation = not shared and navigation_command(text, msg.get("reply_to_message"))
        plain = not shared and not navigation and not text.startswith("/") and "reply_to_message" not in msg
        ordinary = plain and public_mirror_text(text) is not None
        from . import telegram_daily_work
        daily = ordinary and telegram_daily_work.matches(msg)
        with self.db:
            inserted = self.db.execute(
                "INSERT OR IGNORE INTO messages VALUES (?,?,?,?,?,'accepting',NULL,NULL)",
                (self.bot_id, chat_id, message_id, binding["user_subject"], digest),
            ).rowcount
            if inserted and ordinary:
                if not daily:
                    self.direct_replies.admit(chat_id, message_id, digest)
                self.timeline.queue(chat_id, message_id, "user", text, projection_mode="telegram_received_v2")
        if not inserted:
            return
        self._trace(chat_id, message_id, last_confirmed_stage="intake", terminal_state="accepting", delivery_state="pending")
        self.diagnostics.record(self.diagnostics.message_key(self.bot_id, chat_id, message_id),
            1, "intake", intake_timing)
        if shared:
            self._dispatch_ordinary(chat_id, message_id, binding, text, [])
            return
        if ordinary:
            # Publish the durable intake independently of model admission.
            self.timeline.advance()
            if daily:
                telegram_daily_work.start(self, chat_id, message_id, binding, digest, text)
                return
            if "工作日志" in text:
                from agentbridge.workspace.work_log_recovery import request
                if request(text) and self.navigation.handle(
                        chat_id, message_id, binding, digest, None, "continue", None, work_log=text):
                    return
        if not ordinary:
            # Buttons, replies and slash commands never authorize or resume a business task.
            if navigation:
                self.navigation.handle(chat_id, message_id, binding, digest, msg.get("reply_to_message"), *navigation)
            elif plain:
                self.deliver(chat_id, message_id, "请在本人工作台的可信界面填写受保护的信息。")
            elif self.host_type == "pi" and text in {"/agentbridge", "/agentbridge status"}:
                status = self.gateway.readiness()
                state = "已就绪" if status.get("available") is True else "暂不可用"
                self.deliver(chat_id, message_id, f"Pi 私聊已绑定，宿主{state}。使用 /pending 查看本人待处理任务。")
            elif text == "/start":
                name = "Pi" if self.host_type == "pi" else "NanoBot"
                self.deliver(
                    chat_id, message_id, f"已连接 {name} 助手，可以直接提问、查询待办或发起业务办理。用 /pending 找回原卡，回复原消息并发送“继续”或“停止”可处理原任务。"
                )
            elif text == "/status" and isinstance(msg.get("reply_to_message"), dict):
                original = msg["reply_to_message"]
                prior = self.db.execute(
                    """SELECT m.state FROM messages m WHERE m.bot=? AND m.chat=? AND m.binding_hash=?
                       AND (m.receipt=? OR EXISTS (SELECT 1 FROM telegram_reply_parts p WHERE
                         (p.bot,p.chat,p.message)=(m.bot,m.chat,m.message) AND p.receipt=?))""",
                    (self.bot_id, chat_id, digest, original.get("message_id"), original.get("message_id")),
                ).fetchone()
                if prior and (original.get("from") or {}).get("id") == self.bot_id:
                    self.deliver(
                        chat_id, message_id, "原消息投递状态：" + prior["state"]
                    )
                else:
                    self._state(chat_id, message_id, "unrecognized_reply")
            else:
                self._state(chat_id, message_id, "unsupported")
            return
        self._dispatch_ordinary(chat_id, message_id, binding, text, [])

    def _dispatch_ordinary(self, chat_id, message_id, binding, text, attachments):
        from .turn_transport import recovery_policy
        key = self._key(chat_id, message_id)
        for attempt in (1, 2):
            try:
                # The same accepted run continues in the host after this observer closes.
                generator = self.gateway.send_dispatch(
                    {"idempotency_key": key, **({"requireShared": True} if self._shared(chat_id, message_id) else {})},
                    binding, text, attachments, None
                )
                try:
                    accepted = next(generator)
                finally:
                    generator.close()
                if accepted.get("type") != "accepted" or not accepted.get("runId"):
                    self._trace(chat_id, message_id, failure_stage="admission_request",
                                failure_category="invalid_data", recovery_allowed="reconcile_only")
                    return
                self._state(chat_id, message_id, "working", run=accepted["runId"])
                self._trace(chat_id, message_id, run_id=accepted["runId"], last_confirmed_stage="accepted",
                            terminal_state="working", clear_failure=True, recovery_allowed="none")
                self._typing(chat_id)
                return
            except GatewayRequestError as exc:
                details = exc.details or {}
                raw_stage = details.get("stage")
                if raw_stage == "connect":
                    f_stage, f_cat = "admission_connect", "transport"
                elif raw_stage in {"admission_bind", "reception"} and details.get("recoveryAllowed") == "pre_admission_retry":
                    f_stage, f_cat = raw_stage, "admission_unavailable"
                elif raw_stage == "bind":
                    f_stage = "admission_bind"
                    f_cat = "binding_or_permission" if exc.code.endswith("BINDING_UNAVAILABLE") else "admission_rejected"
                else:
                    f_stage = "admission_request"
                    f_cat = "transport" if exc.code == "GATEWAY_CONNECTION_CLOSED" else "upstream_http_5xx"
                rec = recovery_policy(last_confirmed_stage="intake", failure_stage=f_stage,
                                      failure_category=f_cat, terminal_state="admission_unknown", has_run=False)
                self._trace(chat_id, message_id, failure_stage=f_stage, failure_category=f_cat, recovery_allowed=rec)
                if attempt == 1 and rec == "pre_admission_retry":
                    # Only retry when proven unadmitted before run creation, after re-verifying active binding.
                    try:
                        current_binding, _ = self._binding(chat_id)
                    except TelegramUnavailable:
                        return
                    if current_binding != binding:
                        self._state(chat_id, message_id, "binding_changed")
                        self._trace(chat_id, message_id, failure_stage="binding",
                                    failure_category="binding_or_permission",
                                    terminal_state="binding_changed", recovery_allowed="none")
                        return
                    time.sleep(0.25)
                    continue
                return
            except RuntimeError:
                # On failure after admission, lookup is the only permitted next step.
                self._trace(chat_id, message_id, failure_stage="admission_request",
                            failure_category="runtime", recovery_allowed="reconcile_only")
                return

    def _pair(self,chat,message,code):
        # No business dispatch is created. A lost acknowledgement cannot replay
        # this one-time proof; the owner can request a new challenge in Workspace.
        with self.db:
            self.db.execute("INSERT INTO messages VALUES (?,?,?,?,?,'pairing',NULL,NULL)",
                            (self.bot_id,chat,message,"",""))
        try:
            proof=self.gateway.present_telegram_challenge(self.bot_id,chat,code)
        except GatewayRequestError:
            self._state(chat,message,"pairing_unknown")
            return
        if not isinstance(proof,str) or not re.fullmatch(r"[0-9]{8}",proof):
            self._state(chat,message,"pairing_denied")
            return
        self._send(chat,message,"请在本人已登录的 Workspace 中输入本次确认码 "+proof+"。若非本人发起，请忽略。")

    def deliver(self, chat, message, answer, *, ordinary=False):
        row = self._record(chat, message)
        binding, digest = self._binding(chat)
        if binding is None or digest != row["binding_hash"]:
            self._state(chat, message, "binding_changed")
            return
        if ordinary:
            self._send_public_reply(chat, message, answer, digest, binding=binding)
        else:
            self._send(chat, message, answer)

    def _confirmed_send(self, chat, message, answer, *, parse_mode=None, reply_markup=None, preserve_rejections=False):
        if self.sender_subject is not None and self.sender_subject(chat) is None:
            return None
        # Telegram sendMessage has no idempotency key. A lost reply after this
        # durable boundary leaves the receipt unknown and cannot trigger a resend.
        params = {
            "chat_id": chat,
            "text": answer,
            "reply_parameters": {
                "message_id": message,
                "allow_sending_without_reply": False,
            },
            "link_preview_options": {"is_disabled": True},
        }
        if parse_mode:
            params["parse_mode"] = parse_mode
        if reply_markup:
            params["reply_markup"] = reply_markup
        try:
            result = self.api.call("sendMessage", **params)
            if (
                not isinstance(result, dict)
                or not numeric(result.get("message_id"))
                or not isinstance(result.get("chat"), dict)
                or result["chat"].get("id") != chat or result["chat"].get("type") != "private"
                or not isinstance(result.get("from"), dict) or result["from"].get("id") != self.bot_id
                or not isinstance(result.get("reply_to_message"), dict)
                or result["reply_to_message"].get("message_id") != message
            ):
                raise TelegramUnavailable("Reply identity not confirmed")
        except TelegramRejected:
            if preserve_rejections:
                raise
            return None
        except TelegramUnavailable:
            return None
        return result["message_id"]

    def _send(self, chat, message, answer, *, projection_mode=None):
        self._state(chat, message, "sending")
        self._trace(chat, message, last_confirmed_stage="delivery_sending", delivery_state="sending")
        receipt = self._confirmed_send(chat, message, answer)
        if receipt and projection_mode and self.db.execute(
                "SELECT 1 FROM telegram_reply_parts WHERE bot=? AND chat=? AND receipt=?",
                (self.bot_id, chat, receipt)).fetchone():
            receipt = None
        if receipt:
            with self.db:
                if projection_mode:
                    self.db.execute("INSERT INTO telegram_reply_parts VALUES(?,?,?,?,?,?)",
                                    (self.bot_id, chat, message, 0, hashlib.sha256(answer.encode()).hexdigest(), receipt))
                    self.timeline.queue(chat, message, "assistant", answer, projection_mode=projection_mode)
                self._state(chat, message, "delivered", receipt=receipt)
            self._trace(chat, message, last_confirmed_stage="delivery_confirmed", terminal_state="delivered",
                        delivery_state="delivered", delivery_receipt=receipt, recovery_allowed="none")
        else:
            self._state(chat, message, "delivery_unknown", receipt=None)
            self._trace(chat, message, failure_stage="delivery_sending", failure_category="delivery_unknown",
                        terminal_state="delivery_unknown", delivery_state="delivery_unknown", recovery_allowed="none")

    def _deliver_card_once(self, chat, message, binding, binding_digest, dedupe_key, params, *, result_deadline=None, native_source=None):
        # Authority checks must not consume a send reservation.
        if self._binding(chat) != (binding, binding_digest):
            return "binding_changed"
        if result_deadline is not None:
            if time.time() >= result_deadline:
                return "expired"
        with self.db:
            inserted = self.db.execute(
                "INSERT OR IGNORE INTO telegram_card_deliveries VALUES(?,?,?,NULL,'sending',NULL)",
                (self.bot_id, chat, dedupe_key),
            ).rowcount
            if inserted:
                self.native_card_closures.arm(chat, binding_digest, dedupe_key, native_source)
        if not inserted:
            return "handled"
        status = "delivery_unknown"
        receipt = None
        try:
            receipt = self._confirmed_send(
                chat,
                message,
                params["text"],
                parse_mode=params.get("parse_mode"),
                reply_markup=params.get("reply_markup"),
            )
            if receipt is not None:
                status = "delivered"
        except TelegramUnavailable:
            pass
        with self.db:
            original = self._record(chat, message)
            if original and original["run_id"]:
                target = {"kind": "run", "id": original["run_id"], "requestKey": self._key(chat, message)}
                if dedupe_key.startswith("result_view:"):
                    target = {"kind": "result", "id": dedupe_key.split(":", 1)[1]}
                self.navigation.remember(chat, receipt, binding_digest, target)
            self.db.execute(
                "UPDATE telegram_card_deliveries SET state=?,receipt=? WHERE bot=? AND chat=? AND dedupe_key=?",
                (status, receipt, self.bot_id, chat, dedupe_key),
            )
        return "handled"

    def _send_public_reply(self, chat, message, answer, binding_digest, *, binding):
        from .channel_work import started
        timing = started()
        try:
            self._send_public_reply_parts(chat, message, answer, binding_digest, binding=binding)
        finally:
            row = self._record(chat, message)
            state = row["state"] if row else "unavailable"
            reason = {"delivered": "ok", "binding_changed": "binding_changed",
                      "delivery_unknown": "delivery_unknown", "rejected": "rejected"}.get(state, "unavailable")
            self.diagnostics.record(self.diagnostics.message_key(self.bot_id, chat, message),
                1, "reply", timing, reason)

    @staticmethod
    def _display_parts(answer, result):
        if result.get("allowed") is not True:
            return
        version = result.get("presentationVersion")
        display_digest = None
        if version == 3:
            tails = result.get("tails")
            if not isinstance(tails, list) or not all(isinstance(t, str) and 0 < len(t) <= 256 for t in tails):
                return
            if result.get("tailsOnly") is True and not tails:
                return
            answer = "\n\n".join(tails if result.get("tailsOnly") is True else [answer.strip(), *tails])
            display_digest = hashlib.sha256(answer.encode()).hexdigest()
            if display_digest != result.get("displayHash"):
                return
        parts = list(split_telegram_text(answer))
        if version is not None or len(parts) > 1:
            if (type(version) is not int or version not in (2, 3)
                    or type(result.get("partCount")) is not int or result["partCount"] != len(parts)):
                return
        return parts, display_digest

    def _send_public_reply_parts(self, chat, message, answer, binding_digest, *, binding=None):
        if self.direct_replies.send(chat, message, answer, binding_digest):
            return
        key = (self.bot_id, chat, message)
        shared = self._shared(chat, message)
        row = self._record(chat, message)
        if shared and row["state"] != "working":
            return
        prior = self.db.execute("""SELECT part,answer_digest,receipt FROM telegram_reply_parts
            WHERE bot=? AND chat=? AND message=? ORDER BY part""", key).fetchall()
        index = len(prior)
        receipt = prior[-1][2] if prior else message
        parts = None if shared else list(split_telegram_text(answer))
        content_digest = hashlib.sha256((answer.strip() if shared else answer).encode()).hexdigest()
        display_digest = None
        while parts is None or index < len(parts):
            if (shared and binding is None) or (not shared and index):
                try:
                    binding, digest = self._binding(chat)
                except TelegramUnavailable:
                    return
                if not binding or digest != binding_digest:
                    self._state(chat, message, "binding_changed")
                    return
            if shared:
                try:
                    result = self.gateway._request("telegram-received-source", {
                        "binding": binding, "messageId": message,
                        "conversation": {"kind": "deliver", "runId": row["run_id"],
                                         "answerHash": content_digest, "presentationVersion": 3},
                    })
                    # Pairing may change while Central prepares the display.
                    # Check after that call and keep the original target for
                    # every fragment, including a restart at a known prefix.
                    current, digest = self._binding(chat)
                except (TelegramUnavailable, GatewayRequestError):
                    return
                if not current or (current, digest) != (binding, binding_digest):
                    self._state(chat, message, "binding_changed")
                    return
                if result.get("stopped") is True and not index:
                    self._send(chat, message, "共享会话本轮已停止，未保存回答。请检查会话状态。")
                    return
                shown = self._display_parts(answer, result)
                if not shown or parts and shown != (parts, display_digest):
                    self._state(chat, message, "binding_changed")
                    return
                parts, display_digest = shown
            # Only the previously confirmed prefix may be skipped after restart.
            if prior:
                if index > len(parts) or any(i != n or d != (display_digest or content_digest)
                                             for n, (i, d, _) in enumerate(prior)):
                    self._state(chat, message, "delivery_unknown")
                    return
                prior = []
                if index == len(parts):
                    break
            formatted = format_ordinary_telegram_message(parts[index])
            self._state(chat, message, "sending")
            self._trace(chat, message, last_confirmed_stage="delivery_sending", delivery_state="sending")
            try:
                previous = receipt
                receipt = self._confirmed_send(
                    chat, message, formatted["text"], parse_mode=formatted.get("parse_mode"),
                    preserve_rejections=shared,
                )
            except TelegramRejected:
                self._state(chat, message, "rejected")
                self._trace(chat, message, failure_stage="delivery_sending", failure_category="rejected",
                            terminal_state="rejected", delivery_state="rejected", recovery_allowed="none")
                self._shared_receipt(binding, key, content_digest, display_digest, len(parts), index)
                return
            if not receipt or shared and receipt <= previous or self.db.execute(
                    "SELECT 1 FROM telegram_reply_parts WHERE bot=? AND chat=? AND receipt=?",
                    (self.bot_id, chat, receipt)).fetchone():
                self._state(chat, message, "delivery_unknown")
                self._trace(chat, message, failure_stage="delivery_sending", failure_category="delivery_unknown",
                            terminal_state="delivery_unknown", delivery_state="delivery_unknown", recovery_allowed="none")
                return
            final = index + 1 == len(parts)
            self._state(chat, message, "delivered" if final and not shared else "working",
                        receipt=receipt if final else None, confirmed_part=(index, display_digest or content_digest, receipt),
                        public_answer=answer if final else None)
            index += 1
            if shared and not final:
                self._shared_receipt(binding, key, content_digest, display_digest, len(parts), index)
        if shared:
            # The final fragment is durable. After interruption reconcile the
            # same ids only; never submit the Telegram send a second time.
            presented = self._shared_receipt(binding, key, content_digest, display_digest, len(parts), index)
            if presented is None:
                return
            self._state(chat, message, "delivered", receipt=receipt)
            if presented and result.get("fileCount"):
                from .telegram_files import deliver_shared_files
                deliver_shared_files(self, chat, message, binding, digest, content_digest, result["fileCount"])
        self._trace(chat, message, last_confirmed_stage="delivery_confirmed", terminal_state="delivered",
                    delivery_state="delivered", delivery_receipt=receipt, recovery_allowed="none")

    def _shared_receipt(self, binding, key, digest, display_digest, count, confirmed):
        _, chat, message = key
        ids = [row[0] for row in self.db.execute(
            """SELECT receipt FROM telegram_reply_parts
               WHERE bot=? AND chat=? AND message=? AND answer_digest=? ORDER BY part""", (*key, display_digest or digest))]
        if len(ids) != confirmed:
            return
        report = {"kind": "present", "runId": self._record(chat, message)["run_id"],
                  "answerHash": digest, "messageIds": ids, "complete": confirmed == count,
                  "presentationVersion": 3 if display_digest else 2, "partCount": count}
        if display_digest:
            report["displayHash"] = display_digest
        if confirmed < count:
            report["deliveryState"] = "partial" if confirmed else "failed"
        try:
            result = self.gateway._request("telegram-received-source", {
                "binding": binding, "messageId": message, "conversation": report,
            })
            return result.get("allowed") is True
        except (TelegramUnavailable, GatewayRequestError):
            return None  # Only the read-only proof and exact receipt may be repeated.

    def _deliver_active_card(self, chat, message, binding, digest, key, run_id, *, revision=0):
        self.native_cards.request(chat, message, binding, digest, key, run_id, revision=revision)

    def _deliver_result_view(self, chat, message, binding, digest, key, run_id):
        try:
            rv = self.gateway.result_view({"idempotency_key": key}, binding, run_id)
        except (RuntimeError, GatewayRequestError):
            return
        view = rv.get("resultView") if rv.get("available") else None
        if not isinstance(view, dict) or not view.get("sourceTaskId"):
            return
        self._send_result_view(chat, message, binding, digest, rv)

    def _send_result_view(self, chat, message, binding, digest, rv, *, deadline=None):
        view = rv["resultView"]
        count = rv.get("count")
        if type(count) is int and count > 0:
            summary = (
                f"已查询，发现 {count} 项 OA 待办，可从下方进入选择与办理。"
                if rv.get("complete")
                else f"已读取 {count} 项 OA 待办（结果尚不完整），可从下方查看或重新查询。"
            )
        else:
            summary = "OA 待办已查询，可从下方进入选择与办理。"
        rendered = render_result_view_message(view, summary=summary)
        return self._deliver_card_once(chat, message, binding, digest, f"result_view:{view['sourceTaskId']}",
                                       rendered, result_deadline=deadline)

    def reconcile(self):
        self.native_card_closures.poll()
        self.native_cards.drain()
        # Only the single owning consumer calls this. A surviving sending row
        # is from a prior process and may already have reached Telegram.
        with self.db:
            interrupted_sends = self.db.execute(
                "SELECT chat, message FROM messages WHERE bot=? AND state='sending'",
                (self.bot_id,),
            ).fetchall()
            self.db.execute(
                "UPDATE messages SET state='delivery_unknown' WHERE bot=? AND state='sending'",
                (self.bot_id,),
            )
        for item in interrupted_sends:
            self._trace(item["chat"], item["message"], failure_stage="delivery_sending",
                        failure_category="process_restart", terminal_state="delivery_unknown",
                        delivery_state="delivery_unknown", recovery_allowed="none")
        rows = self.db.execute(
            "SELECT * FROM messages WHERE bot=? AND state IN ('accepting','working') ORDER BY rowid",
            (self.bot_id,),
        ).fetchall()
        for row in rows:
            chat, message = row["chat"], row["message"]
            try:
                binding, digest = self._binding(chat)
            except TelegramUnavailable:
                continue
            if digest != row["binding_hash"] or binding is None:
                self._state(chat, message, "binding_changed")
                self._trace(chat, message, failure_stage="binding", failure_category="binding_or_permission",
                            terminal_state="binding_changed", delivery_state="not_sent", recovery_allowed="none")
                continue
            key = self._key(chat, message)
            try:
                evidence = self.gateway.dispatch_evidence(
                    {"idempotency_key": key}, binding, row["run_id"] or key
                )
            except RuntimeError:
                continue
            if not evidence.get("prompt_observed"):
                self._state(chat, message, "admission_unknown")
                prior = self.trace(chat, message) or {}
                f_stage = prior.get("failure_stage") or "admission_unknown"
                f_cat = prior.get("failure_category") or "process_restart"
                rec = prior.get("recovery_allowed") if prior.get("failure_stage") else "reconcile_only"
                self._trace(chat, message, failure_stage=f_stage, failure_category=f_cat,
                            terminal_state="admission_unknown", delivery_state="not_sent", recovery_allowed=rec)
                continue
            run_id = evidence["observed_run_id"]
            if row["run_id"] and row["run_id"] != run_id:
                self._state(chat, message, "admission_unknown")
                self._trace(chat, message, failure_stage="admission_unknown", failure_category="invalid_data",
                            terminal_state="admission_unknown", delivery_state="not_sent", recovery_allowed="none")
                continue
            self._state(chat, message, "working", run=run_id)
            diag = evidence.get("diagnostic") if isinstance(evidence.get("diagnostic"), dict) else {}
            self._trace(
                chat, message, run_id=run_id, task_id=diag.get("taskId"),
                last_confirmed_stage=diag.get("lastConfirmedStage") or "accepted",
                failure_stage=diag.get("failureStage"),
                failure_category=diag.get("failureCategory"),
                terminal_state=evidence["state"] if evidence["state"] in {"completed", "stopped", "unknown"} else "working",
                recovery_allowed=diag.get("recoveryAllowed"),
            )
            has_view = evidence.get("has_result_view")
            if self.result_cards and has_view and evidence["state"] in {"accepted", "completed"}:
                self.result_cards.remember(chat, message, run_id, digest)
            if evidence["state"] == "accepted":
                self._typing(chat)
                if evidence.get("has_private_card"):
                    self._deliver_active_card(chat, message, binding, digest, key, run_id,
                                              revision=evidence.get("card_revision", 0))
                if has_view and not self.result_cards:
                    self._deliver_result_view(chat, message, binding, digest, key, run_id)
            elif evidence["state"] == "completed":
                # A Pi chat may finish as soon as its private card is presented.
                # Do not close the original message underneath that in-flight
                # presentation. drain() rechecks the same binding and dedupe key.
                if (chat, message) in self.native_cards.pending:
                    continue
                answer = telegram_answer(evidence.get("final_text"))
                if self.direct_replies._row(chat, message):
                    with self.db:
                        self.direct_replies.remember_pending(chat, message, answer, evidence.get("pending_read"))
                        self.timeline.queue(chat, message, "assistant", answer,
                            projection_mode="host_result_v2", source_state="completed")
                self.deliver(chat, message, answer, ordinary=True)
                if has_view and not self.result_cards:
                    self._deliver_result_view(chat, message, binding, digest, key, run_id)
                if self.terminal:
                    self.terminal.flush_deferred(chat=chat, run_id=run_id)
            elif evidence["state"] in {"stopped", "unknown"}:
                from .telegram_timeline import terminal_answer
                answer = terminal_answer(evidence["state"])
                if self.direct_replies._row(chat, message):
                    with self.db:
                        self.timeline.queue(chat, message, "assistant", answer,
                            projection_mode="host_result_v2", source_state=evidence["state"])
                    self.deliver(chat, message, answer, ordinary=True)
                else:
                    self.deliver(chat, message, "原请求已停止或结果待核对。")
        if self.result_cards:
            self.result_cards.advance()
        self.native_cards.drain()
        if self.terminal:
            self.terminal.flush_deferred()
        self.timeline.advance()

    def _invalidate_mirror_peers(self):
        self._mirror_peers_at = 0.0
        self._mirror_peers_cache = []
        self.next_notifications = 0.0
        if self.terminal and self.terminal.idle is not None:
            self.terminal.idle.invalidate_discovery()

    def _discover_mirror_peers(self) -> list[int]:
        if self.terminal and self.terminal.idle is not None:
            try:
                peers = self.terminal.idle.discover()
            except GatewayRequestError:
                return list(self._mirror_peers_cache)
            if peers is None:
                return list(self._mirror_peers_cache)
            discovered = []
            for sender in peers.get("senderIds", []):
                if isinstance(sender, str) and re.fullmatch(r"[1-9][0-9]{0,15}", sender) and numeric(int(sender)):
                    discovered.append(int(sender))
            self._mirror_peers_cache = discovered
            self._mirror_peers_at = time.monotonic()
            return list(discovered)
        now = time.monotonic()
        if self._mirror_peers_at > 0.0 and (now - self._mirror_peers_at) < self._mirror_peers_interval:
            return list(self._mirror_peers_cache)
        try:
            peers = self.gateway._request("telegram-mirror-peers", {"botId": str(self.bot_id)})
            discovered = []
            for sender in peers.get("senderIds", []):
                if isinstance(sender, str) and re.fullmatch(r"[1-9][0-9]{0,15}", sender) and numeric(int(sender)):
                    discovered.append(int(sender))
            self._mirror_peers_cache = discovered
            self._mirror_peers_at = now
        except GatewayRequestError:
            pass
        return list(self._mirror_peers_cache)

    def _drain_deliveries(self):
        self.legacy_steps.drain()
        if self.terminal:
            self.terminal.flush_deferred()
            self.terminal.drain_polls()

    def _poll_notifications(self):
        due = time.monotonic() >= self.next_notifications
        if self.terminal and (due
                              or self.terminal.idle is not None and self.terminal.idle.ready()):
            active_now = bool(self.db.execute(
                "SELECT 1 FROM messages WHERE bot=? AND state IN ('accepting','working') LIMIT 1",
                (self.bot_id,)).fetchone())
            if due:
                self.next_notifications = time.monotonic() + (0.4 if active_now else 0.5)
            rows = self.db.execute("SELECT DISTINCT chat FROM messages WHERE bot=? AND run_id IS NOT NULL", (self.bot_id,))
            recipients = {row["chat"] for row in rows.fetchall()}
            previous_peers = set(self._mirror_peers_cache)
            peers = self._discover_mirror_peers()
            new_peers = set(peers) - previous_peers
            recipients.update(peers)
            sorted_recipients = sorted(recipients)
            use_long_poll = (not active_now and len(sorted_recipients) == 1
                             and isinstance(self.gateway, NanoBotGatewayClient))
            for chat in sorted_recipients:
                if chat in self.terminal.pending_polls:
                    continue
                # A completion wakeup advances its existing check; it must not
                # start another ordinary poll for every already-known peer.
                if (self.terminal.idle is not None and not due and chat not in new_peers
                        and ("poll", chat) not in self.terminal.idle.checks):
                    continue
                try:
                    checked = (self.terminal.idle.binding(("poll", chat), chat)
                               if self.terminal.idle is not None else self._binding(chat))
                    if checked is None:
                        continue
                    route, digest = checked
                except (TelegramUnavailable, GatewayRequestError):
                    continue
                if not route:
                    continue
                try:
                    self.terminal.schedule_poll(chat, route, digest, wait_seconds=6 if use_long_poll else 0)
                except (TelegramUnavailable, GatewayRequestError):
                    pass
                if self.host_type == "pi" and time.monotonic() >= self.next_workspace_images:
                    from .pi_workspace_images import poll_steps
                    self.next_workspace_images = time.monotonic() + 2
                    try:
                        self.legacy_steps.submit(("images", chat), poll_steps(self, chat, dict(route), digest))
                    except (TelegramUnavailable, GatewayRequestError):
                        pass

    def _channel_turn(self):
        # Each bounded incoming update gives completed work and idle discovery a
        # turn. Network wakeups cannot interrupt a synchronous ingest, but a
        # full getUpdates page cannot postpone them until all 100 updates finish.
        self._drain_deliveries()
        self._poll_notifications()
        self._drain_deliveries()

    def poll_once(self):
        self._channel_turn()
        if self.host_type == "pi":
            from .pi_workspace_images import recovery_steps
            self.legacy_steps.submit(("image-receipts", self.bot_id), recovery_steps(self))
        self.media_projection.drain()
        state = self.db.execute(
            "SELECT * FROM channel_meta WHERE bot=?", (self.bot_id,)
        ).fetchone()
        # Telegram can randomize update IDs after a week without updates. Our
        # durable message keys still prevent re-delivery when offset is reset.
        offset = (
            state["next_update"]
            if state and time.time() - state["observed_at"] < 6 * 86400
            else 0
        )
        has_active = bool(
            self.db.execute(
                "SELECT 1 FROM messages WHERE bot=? AND state IN ('accepting','working') LIMIT 1",
                (self.bot_id,),
            ).fetchone()
        )
        # The next read is submitted only on a later owner tick, after the
        # previous page has been processed and its durable offset committed.
        fetch = self.update_reader.poll if self.update_reader is not None else partial(self.api.call, "getUpdates")
        updates = fetch(
            offset=offset,
            timeout=0 if has_active else 1,
            limit=100,
            allowed_updates=["message"],
        )
        if not isinstance(updates, list):
            raise TelegramUnavailable("Update list invalid")
        can_advance = True
        for update in updates:
            number = update.get("update_id") if isinstance(update, dict) else None
            if type(number) is not int or number < offset:
                continue
            try:
                self.ingest(update)
            except TelegramUnavailable:
                # The failed update remains unacknowledged. Later users in this
                # batch may still finish; durable message keys handle their replay.
                can_advance = False
                continue
            finally:
                self._channel_turn()
            if not can_advance:
                continue
            offset = number + 1
            with self.db:
                self.db.execute(
                    "INSERT OR REPLACE INTO channel_meta VALUES (?,?,?)",
                    (self.bot_id, offset, time.time()),
                )
        self.reconcile()
        self.media_projection.drain()
        self._channel_turn()
        self.diagnostics.flush()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, required=True)
    filename = parser.parse_args().config
    os.umask(0o077)
    config = json.loads(private_text(filename))
    bot_id, instance = config["botId"], config["instanceId"]
    if not numeric(bot_id) or not isinstance(instance, str) or not instance.strip():
        raise ValueError("Invalid bot or instance identity")
    home = private_directory(Path(config["dataDir"]))
    token = bot_token(config)
    host_type = config.get("hostType", "nanobot")
    gateway_args = dict(url=config["hostUrl"], token_file=Path(config["hostTokenFile"]), instance_id=instance)
    sender_subject = None
    if host_type == "nanobot":
        gateway = NanoBotGatewayClient(**gateway_args)
    elif host_type == "pi":
        from agentbridge.workspace.nanobot_gateway import PiGatewayClient
        from .pi_channel import private_sender_policy

        sender_subject = private_sender_policy(filename, config)
        gateway = PiGatewayClient(**gateway_args, adapter_version=config["adapterVersion"])
        if gateway.readiness()["available"] is not True:
            raise ValueError("Pi host identity or readiness did not match")
    else:
        raise ValueError("Unknown Telegram host")

    def bindings():
        current = json.loads(private_text(filename))
        if any(
            current.get(key) != config.get(key)
            for key in (
                "botId",
                "botUsername",
                "allowWorkspacePairing",
                "instanceId",
                "hostUrl",
                "hostTokenFile",
                "botTokenFile",
                "botCredential",
                "dataDir",
            )
        ):
            return {}
        routes = current["bindings"]
        keys = (
            "user_subject",
            "endpoint_id",
            "endpoint_key",
            "session_key",
            "credential_ref",
        )
        seen = set()
        for uid, route in routes.items():
            if (
                not uid.isascii()
                or not uid.isdecimal()
                or str(int(uid)) != uid
                or not numeric(int(uid))
            ):
                raise ValueError("Invalid bound Telegram user")
            if not isinstance(route, dict) or any(
                not isinstance(route.get(k), str) or not route[k].strip() for k in keys
            ):
                raise ValueError("Incomplete Telegram host binding")
            if (
                route["endpoint_id"] in seen
                or route["endpoint_key"] != f"telegram:{bot_id}:{uid}"
            ):
                raise ValueError(
                    "Telegram endpoint must match the bot and the private sender"
                )
            seen.add(route["endpoint_id"])
        return routes

    bindings()
    with (home / "poll.lock").open("ab") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        consumer = TelegramPilot(
            home / "messages.sqlite3",
            api=TelegramAPI(token, private_sender=sender_subject),
            bot_id=bot_id,
            instance=instance,
            gateway=gateway,
            bindings=bindings,
            bot_username=config.get("botUsername"),
            allow_pairing=config.get("allowWorkspacePairing") is True, sender_subject=sender_subject,
        )
        try:
            consumer.verify()
            from .pi_telegram_updates import PiUpdateReader
            # Both hosts keep getUpdates on a dedicated read-only connection.
            # Offsets, intake and all sends remain on this sole owner thread.
            inbound_api = TelegramAPI(token, private_sender=lambda _: False)
            consumer.update_reader = PiUpdateReader(partial(inbound_api.call, "getUpdates"),
                                                    interrupt=inbound_api.interrupt_updates,
                                                    wake=consumer.wake.set)
            while True:
                consumer.wake.clear()
                started = time.monotonic()
                try:
                    consumer.poll_once()
                except TelegramUnavailable:
                    consumer.wake.wait(2)
                    continue
                elapsed = time.monotonic() - started
                if elapsed < 0.25:
                    consumer.wake.wait(0.25 - elapsed)
        finally:
            if consumer.update_reader is not None:
                consumer.update_reader.close()
                inbound_api.close()
            if consumer.terminal:
                consumer.terminal.close()
            consumer.result_cards.close()
            consumer.timeline.close()
            consumer.legacy_steps.close()
            consumer.media_projection.close()
            consumer.diagnostics.flush()
            consumer.api.close()
            consumer.db.close()


if __name__ == "__main__":
    main()
