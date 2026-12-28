"""Upload one authorized source-task document, fencing ambiguous Telegram sends on disk."""

import base64
from hashlib import sha256
from pathlib import PurePosixPath
import re

from agentbridge.workspace.gateway import GatewayRequestError

from .channel_steps import Request, run_sync
from .telegram_errors import TelegramUnavailable


_MAX_BYTES = 32 * 1024 * 1024
_TYPES = {
    ".csv": ("text/csv", "text/csv; charset=utf-8"),
    ".json": ("application/json", "application/json; charset=utf-8"),
    ".pdf": ("application/pdf",),
    ".jpg": ("image/jpeg",),
    ".jpeg": ("image/jpeg",),
    ".png": ("image/png",),
    ".webp": ("image/webp",),
}


def document_receipt(result, bot, chat, size):
    from .telegram_errors import numeric

    document = result.get("document") if isinstance(result, dict) else None
    sender = result.get("from") if isinstance(result, dict) else None
    destination = result.get("chat") if isinstance(result, dict) else None
    if (
        isinstance(document, dict)
        and isinstance(document.get("file_id"), str)
        and document["file_id"]
        and numeric(result.get("message_id"))
        and isinstance(sender, dict)
        and sender.get("id") == bot
        and isinstance(destination, dict)
        and destination.get("id") == chat
        and destination.get("type") == "private"
        and document.get("file_size", size) == size
    ):
        return result["message_id"]
    return None


def _shared_body(file):
    if not isinstance(file, dict):
        return None
    fields = ("id", "filename", "contentType", "contentBase64", "sha256")
    if not all(isinstance(file.get(k), str) for k in fields):
        return None
    name, encoded = file["filename"], file["contentBase64"]
    if (not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", file["id"])
            or not 0 < len(name) <= 255 or PurePosixPath(name).name != name
            or "\\" in name or not name.isprintable()
            or file["contentType"] not in _TYPES.get(PurePosixPath(name).suffix.lower(), ())
            or len(encoded) > 4 * ((_MAX_BYTES + 2) // 3)):
        return None
    try:
        data = base64.b64decode(encoded, validate=True)
    except ValueError:
        return None
    if 0 < len(data) <= _MAX_BYTES and sha256(data).hexdigest() == file["sha256"]:
        return data
    return None


def _upload_shared_file(pilot, chat, message, file, data):
    key = (pilot.bot_id, chat, sha256(file["id"].encode()).hexdigest())
    with pilot.db:
        reserved = pilot.db.execute(
            "INSERT OR IGNORE INTO telegram_shared_files VALUES(?,?,?,'sending',NULL)", key
        ).rowcount
    if not reserved:
        return None
    receipt = None
    try:
        result = pilot.api.send_document(chat, file["filename"], file["contentType"], data)
        receipt = document_receipt(result, pilot.bot_id, chat, len(data))
    except (TelegramUnavailable, OSError, ValueError):
        pass
    with pilot.db:
        if receipt and (receipt == message or pilot.db.execute(
                """SELECT 1 FROM telegram_reply_parts WHERE bot=? AND chat=? AND receipt=?
                   UNION ALL SELECT 1 FROM telegram_shared_files WHERE bot=? AND chat=? AND receipt=?""",
                (pilot.bot_id, chat, receipt) * 2).fetchone()):
            receipt = None
        pilot.db.execute(
            "UPDATE telegram_shared_files SET state=?,receipt=? WHERE bot=? AND chat=? AND file_hash=?",
            ("attachment_sent" if receipt else "delivery_unknown", receipt, *key),
        )
    return receipt


def deliver_shared_files(pilot, chat, message, binding, digest, answer_hash, count):
    """Claim one file at a time after the complete text receipt. Never replay an uncertain upload."""
    if type(count) is not int or not 1 <= count <= 32:
        return
    row = pilot._record(chat, message)
    if not row or row["state"] != "delivered" or row["binding_hash"] != digest or not pilot._shared(chat, message):
        return

    def request(kind, **fields):
        return pilot.gateway._request("telegram-received-source", {
            "binding": binding, "messageId": message,
            "conversation": {"kind": kind, "runId": row["run_id"], "answerHash": answer_hash, **fields},
        }, timeout=45)

    try:
        for _ in range(count):
            if pilot._binding(chat) != (binding, digest):
                return
            claim = request("fileClaim")
            if claim.get("allowed") is not True:
                return
            file = claim.get("file")
            data = _shared_body(file)
            if data is None or pilot._binding(chat) != (binding, digest):
                return
            receipt = _upload_shared_file(pilot, chat, message, file, data)
            if not receipt or pilot._binding(chat) != (binding, digest):
                return
            ack = request("fileAck", fileId=file["id"], sha256=file["sha256"], messageId=receipt)
            if ack.get("allowed") is not True:
                return
    except (TelegramUnavailable, GatewayRequestError):
        return


def deliver_file(pilot, chat, binding, digest, event):
    return run_sync(pilot, file_steps(pilot, chat, binding, digest, event))


def file_steps(pilot, chat, binding, digest, event):
    artifact = event["artifactId"]
    key = (pilot.bot_id, chat, artifact)
    request = {
        "binding": binding,
        "deliveryId": event["deliveryId"],
        "runId": f"artifact:{artifact}",
        "attempt": event["attempt"],
    }

    def acknowledge(delivered, outcome=None):
        yield Request(
            "telegram-notification-receipt",
            {
                **request,
                "delivered": delivered,
                **({"artifactOutcome": outcome} if outcome else {}),
            },
        )

    row = pilot.db.execute(
        "SELECT state FROM telegram_artifact_deliveries WHERE bot=? AND chat=? AND artifact=?", key
    ).fetchone()
    if row is None:
        # All network calls before the durable send boundary are idempotent reads.
        response = yield Request("telegram-artifact-file", {**request, "withBody": True}, timeout=45, lane="slow", stage="issue")
        file = response.get("file") or {}
        if response.get("allowed") is not True or response.get("artifactId") != artifact:
            yield from acknowledge(False)
            return
        name, mime, size = file.get("filename"), file.get("contentType"), file.get("size")
        if (
            not isinstance(name, str)
            or not name
            or len(name) > 240
            or PurePosixPath(name).name != name
            or "\\" in name
            or any(ord(c) < 32 or ord(c) == 127 for c in name)
            or mime not in {"application/pdf", "text/csv"}
            or type(size) is not int
            or not 0 < size <= 32 * 1024 * 1024
        ):
            yield from acknowledge(False)
            return
        try:
            data = base64.b64decode(file["contentBase64"], validate=True)
        except (KeyError, TypeError, ValueError):
            yield from acknowledge(False)
            return
        if len(data) != size:
            yield from acknowledge(False)
            return
        active, current_digest = pilot._binding(chat)
        if active != binding or current_digest != digest:
            return
        permitted = yield Request("telegram-artifact-file", {**request, "withBody": False}, stage="begin")
        if (permitted.get("allowed") is not True or permitted.get("artifactId") != artifact
                or pilot._binding(chat) != (binding, digest)):
            yield from acknowledge(False)
            return
        with pilot.db:
            reserved = pilot.db.execute(
                "INSERT OR IGNORE INTO telegram_artifact_deliveries(bot,chat,artifact,state) VALUES(?,?,?,'sending')",
                key,
            ).rowcount
        if not reserved:
            return
        receipt = None
        try:
            result = pilot.api.send_document(chat, name, mime, data)
            receipt = document_receipt(result, pilot.bot_id, chat, size)
        except TelegramUnavailable:
            pass
        with pilot.db:
            duplicate = (
                receipt
                and pilot.db.execute(
                    "SELECT 1 FROM telegram_artifact_deliveries WHERE bot=? AND chat=? AND receipt=?",
                    (pilot.bot_id, chat, receipt),
                ).fetchone()
            )
            state = "attachment_sent" if receipt and not duplicate else "delivery_unknown"
            pilot.db.execute(
                "UPDATE telegram_artifact_deliveries SET state=?,receipt=? WHERE bot=? AND chat=? AND artifact=?",
                (state, receipt if state == "attachment_sent" else None, *key),
            )
    else:
        state = row["state"]
    if state != "sending":
        yield from acknowledge(state == "attachment_sent", state)
