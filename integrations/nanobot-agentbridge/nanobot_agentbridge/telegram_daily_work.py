"""Private daily summary, preview or explicit request for a card. No model or submission."""
from __future__ import annotations

from datetime import timedelta
from hashlib import sha256

from agentbridge.core.chat_mirror import public_mirror_text
from agentbridge.workspace.daily_work_intent import request
from .channel_steps import Request
from .telegram_errors import TelegramUnavailable, numeric
from .telegram_timeline import record_received, telegram_text_fits


_UNAVAILABLE = "暂时无法核实本次工作汇总或草稿，请在本人工作台核对。本次没有保存或提交。"
_CARD_UNKNOWN = "暂时无法核实工作日志填写卡，请先查看原任务。本次没有提交。"


def mark_interrupted(pilot):
    rows = pilot.db.execute("SELECT chat,message FROM messages WHERE bot=? AND state='daily_reading'",
                            (pilot.bot_id,)).fetchall()
    for chat, message in rows:
        pilot._state(chat, message, "admission_unknown")
        pilot._trace(chat, message, failure_stage="tool_wait", failure_category="process_restart",
                     terminal_state="admission_unknown", delivery_state="not_sent", recovery_allowed="reconcile_only")


def matches(msg):
    # Regular private chat, same-sender and original message checks run at intake.
    return not any(field in msg for field in (
        "forward_from", "forward_from_chat", "forward_date", "forward_sender_name", "is_automatic_forward",
        "reply_to_message", "external_reply", "quote", "caption", "media_group_id", "story", "contact",
        "location", "poll", "venue", "paid_media", "dice", "game", "invoice",
    )) and request(msg.get("text")) is not None


def _answer(value):
    if isinstance(value, dict) and value.get("state") == "daily_work" and not value.get("error"):
        text = public_mirror_text(value.get("text"), maximum=3000)
        if telegram_text_fits(text):
            return text
    return None


def _finish(pilot, chat, message, binding, digest, prepare, result):
    row = pilot._record(chat, message)
    if not row or row["state"] != "daily_reading" or row["binding_hash"] != digest:
        return
    if prepare and isinstance(result, dict) and result.get("state") == "waiting_user":
        pilot.navigation.handle(chat, message, binding, digest, None, "continue", None, daily_card=result)
        return
    try:
        current, proof = pilot._binding(chat)
    except TelegramUnavailable:
        pilot._state(chat, message, "binding_unavailable")
        pilot._trace(chat, message, failure_stage="binding", failure_category="transport",
                     terminal_state="binding_unavailable", delivery_state="not_sent", recovery_allowed="none")
        return
    if current != binding or proof != digest:
        pilot._state(chat, message, "binding_changed")
        pilot._trace(chat, message, failure_stage="binding", failure_category="binding_or_permission",
                     terminal_state="binding_changed", delivery_state="not_sent", recovery_allowed="none")
        return
    text = _answer(result)
    # Raw text, one confirmed send. Never interpret downstream titles as Markdown.
    pilot._send(chat, message, text or (_CARD_UNKNOWN if prepare else _UNAVAILABLE),
                projection_mode="daily_work_v1" if text else None)


def start(pilot, chat, message, binding, digest, text):
    # Only the network request runs on a worker. Replies, identity rechecks and all
    # channel SQLite access stay on the owner. The read never parks getUpdates.
    prepare = request(text).get("prepare") is True

    def steps():
        try:
            result = yield Request("telegram-task", {
                "operation": "daily_work", "binding": binding, "text": text, "messageId": message,
            }, timeout=120, lane="slow", stage="issue")
        except (RuntimeError, OSError, ValueError):
            result = None
        _finish(pilot, chat, message, binding, digest, prepare, result)

    pilot._state(chat, message, "daily_reading")
    pilot._trace(chat, message, last_confirmed_stage="tool_started")
    if not pilot.legacy_steps.submit(("daily_work", chat, message), steps()):
        _finish(pilot, chat, message, binding, digest, prepare, None)


def _db(host):
    runs = host.runs
    db = getattr(runs, "_db", None)
    return db if db is not None else runs.db


def _scope(record, key):
    return (record["user_subject"], key, record["endpoint_id"], record["session_key"], record["credential_ref"])


def verified_reply(host, record, key, text):
    # No model run backs a direct read. Require the exact output of the authenticated
    # central call, sealed before it crossed the private host-to-channel boundary.
    db = _db(host)
    if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='telegram_daily_answers'").fetchone():
        return False
    row = db.execute("SELECT * FROM telegram_daily_answers WHERE subject=? AND request_key=?",
                     (record["user_subject"], key)).fetchone()
    return bool(row and tuple(row) == (*_scope(record, key), sha256(text.encode()).hexdigest()))


async def read(host, record, body, endpoint, session, meta, level):
    from aiohttp import web
    from .telegram_reception import validate

    text, message = body.get("text"), body.get("messageId")
    intent = request(text)
    if (set(body) - {"binding", "operation", "text", "instance", "messageId"}
            or not intent or not numeric(message)):
        raise web.HTTPBadRequest()
    key = f"tg:{record['endpoint_key'].removeprefix('telegram:')}:{message}"
    await validate(host, record, key, opened=(session, meta, level))
    if (host.runs.lookup(key, subject=record["user_subject"], endpoint=record["endpoint_id"],
                         conversation=record["session_key"]) or not record_received(host, record, key, text)):
        raise web.HTTPForbidden()
    # Claim before making the RPC, including for the optional preparation step.
    # A dropped response or process restart must not call the tool a second time.
    db = _db(host)
    with db:
        db.execute("""CREATE TABLE IF NOT EXISTS telegram_daily_answers(
            subject TEXT NOT NULL, request_key TEXT NOT NULL, endpoint TEXT NOT NULL,
            conversation TEXT NOT NULL, credential_ref TEXT NOT NULL, answer_digest TEXT NOT NULL,
            PRIMARY KEY(subject, request_key))""")
        if not db.execute("INSERT OR IGNORE INTO telegram_daily_answers VALUES(?,?,?,?,?,'')",
                          _scope(record, key)).rowcount:
            raise web.HTTPForbidden()
    reply = await session.call_tool("agentbridge_host_daily_work",
                                    {**endpoint, "daily_work_request": text}, meta=meta,
                                    read_timeout_seconds=timedelta(seconds=100))
    result = None if reply.isError else reply.structuredContent
    if (intent.get("prepare") is True and isinstance(result, dict) and not result.get("error")
            and result.get("state") == result.get("status") == "waiting" and result.get("lookupOnly") is False):
        return result
    answer = _answer(result)
    if not answer:
        return {"state": "unavailable"}
    with db:
        db.execute("""UPDATE telegram_daily_answers SET answer_digest=?
                      WHERE subject=? AND request_key=? AND answer_digest=''""",
                   (sha256(answer.encode()).hexdigest(), record["user_subject"], key))
        if not verified_reply(host, record, key, answer):
            raise web.HTTPForbidden()
    return {"state": "daily_work", "text": answer}
