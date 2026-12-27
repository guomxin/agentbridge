"""Bind file locators to one answered turn. Never return transport payloads to the model."""
import base64
from datetime import datetime
from hashlib import sha256
import re
import time
from uuid import uuid4

from . import conversation_tool_catalog as catalog, conversation_tool_store as store


def initialize(db):
    db.execute("""CREATE TABLE IF NOT EXISTS conversation_tool_files(
        id TEXT PRIMARY KEY, turn TEXT NOT NULL, ordinal INTEGER NOT NULL, sealed BLOB NOT NULL,
        expires REAL NOT NULL, state TEXT NOT NULL, receipt TEXT, UNIQUE(turn, ordinal))""")
    db.execute("""CREATE UNIQUE INDEX IF NOT EXISTS conversation_tool_file_receipts
               ON conversation_tool_files(turn,receipt) WHERE receipt IS NOT NULL""")


def _load(service, subject, entry, db=None):
    if entry["kind"] == "database":
        from agentbridge.database.independent import IndependentDatabase
        from agentbridge.database.reports import Reports
        return Reports(IndependentDatabase(service.home)).web_download(subject, entry["source"], entry["ref"])
    return service.document_downloads.ready_payload(entry["ref"], user_subject=subject, connection=db)


def stage(service, row, state, *, kind, payload, reference):
    if kind not in ("oa", "smartlight", "database") or not reference:
        raise PermissionError
    files = state["private"].setdefault("delivery", {})
    batch = []
    if kind == "database":
        if payload.get("report_id") != reference:
            raise PermissionError
        batch.append(dict(kind=kind, ref=reference, source=payload["source_id"],
                          expires=datetime.fromisoformat(payload["download_expires_at"]).timestamp()))
    else:
        for file in payload.get("files") or [payload["file"]]:
            batch.append(dict(kind=kind, ref=file["downloadId"],
                              expires=datetime.fromisoformat(file["expiresAt"]).timestamp()))
    if not batch or len(batch) > 20:
        raise PermissionError
    for item in batch:
        raw = _load(service, row["subject"], item)
        name = raw["filename"]
        if (item["expires"] <= time.time() or not raw["body"] or not isinstance(name, str)
                or not re.fullmatch(r"[^/\\\x00-\x1f]{1,255}", name) or name in (".", "..")):
            raise PermissionError
        fingerprint = sha256(raw["body"]).hexdigest()
        if kind == "database" and fingerprint != payload["sha256"]:
            raise PermissionError
        item.update(filename=name, digest=fingerprint, size=len(raw["body"]))
        key = catalog.digest([kind, item["ref"]])
        if key in files and files[key]["digest"] != fingerprint:
            raise PermissionError
        files[key] = item
    return dict(fileCount=len(batch), delivery="pending", message="文件已备妥，须在原渠道核验领取。尚未确认送达。")


def save(db, service, row, state):
    tid = row["id"]
    for i, entry in enumerate(state["private"].get("delivery", {}).values()):
        fid = uuid4().hex
        value = dict(entry, host=state["binding"], channel=row["channel"])
        blob = store.seal(service, f"file/{tid}/{fid}", value)
        db.execute("INSERT INTO conversation_tool_files VALUES(?,?,?,?,?,'ready',NULL)",
                   (fid, tid, i, blob, entry["expires"]))


def _entry(service, row, item):
    value = store.unseal(service, dict(turn=f"file/{row['id']}/{item['id']}", sealed=item["sealed"]))
    if (value["channel"] != row["channel"] or value["expires"] != item["expires"]
            or value["expires"] <= time.time()):
        raise PermissionError
    return value


def buttons(db, service, row):
    if not service or row["channel"] != "web":
        return {}
    result = []
    for f in db.execute("""SELECT * FROM conversation_tool_files WHERE turn=? AND expires>?
                           ORDER BY ordinal""", (row["id"], time.time())):
        try:
            item = _entry(service, row, f)
        except Exception:
            continue
        result.append(dict(id=f["id"], name=item["filename"], bytes=item["size"]))
    return {"toolFiles": result} if result else {}


def count(db, row):
    if row["channel"] != "telegram":
        return {}
    n = db.execute("""SELECT count(*) FROM conversation_tool_files
                      WHERE turn=? AND expires>? AND state='ready'""", (row["id"], time.time())).fetchone()[0]
    return {"fileCount": n} if n else {}


def _materialize(db, service, row, file, host):
    # _current() checks the accepted owner, membership, source grants and evidence first.
    value = _entry(service, row, file)
    record = store.run(db, row["id"])
    if not record or not any(catalog.digest(r) == record["route_hash"]
                             for r in catalog.approved(row["subject"], host)):
        raise PermissionError
    raw = _load(service, row["subject"], value, db)
    body = raw["body"]
    if (sha256(body).hexdigest() != value["digest"] or raw["filename"] != value["filename"]
            or value["expires"] <= time.time()):
        raise PermissionError
    return dict(id=file["id"], filename=value["filename"], sha256=value["digest"],
                contentType=raw["content_type"], contentBase64=base64.b64encode(body).decode("ascii"))


def telegram(db, service, row, host, action, data):
    denied = {"allowed": False}
    if (row["channel"] != "telegram" or row["state"] != "answered" or data.get("runId") != row["run"]
            or data.get("answerHash") != sha256(row["answer"].encode()).hexdigest()):
        return denied
    from .conversation_presentation import origin_status
    if origin_status(db, row) != "complete":
        return denied
    if action == "fileAck":
        message = str(data.get("messageId"))
        if not re.fullmatch("[1-9][0-9]{0,18}", message) or not isinstance(data.get("fileId"), str):
            return denied
        # A receipt must identify a distinct file message, not the user's
        # question, the answer or any prior delivery on this paired surface.
        last = db.execute("SELECT max(message_id) FROM conversation_presentations WHERE turn=?",
                          (row["id"],)).fetchone()[0]
        if (not last or int(message) <= last or db.execute("""
                SELECT 1 FROM conversation_presentations WHERE surface=? AND message_id=?
                UNION ALL SELECT 1 FROM conversation_tool_files f JOIN conversation_turns t ON f.turn=t.id
                WHERE t.subject=? AND t.endpoint=? AND f.receipt=? AND f.id!=?""",
                (row["endpoint"], int(message), row["subject"], row["endpoint"], message, data["fileId"])).fetchone()):
            return denied
        f = db.execute("SELECT * FROM conversation_tool_files WHERE id=? AND turn=?",
                       (data["fileId"], row["id"])).fetchone()
        if not f or f["state"] not in ("claimed", "sent"):
            return denied
        try:
            value = _entry(service, row, f)
        except Exception:
            return denied
        if data.get("sha256") != value["digest"]:
            return denied
        if f["state"] == "sent":
            return {"allowed": f["receipt"] == message}
        ok = db.execute("""UPDATE OR IGNORE conversation_tool_files SET state='sent',receipt=?
                         WHERE id=? AND state='claimed'""", (message, f["id"])).rowcount
        return {"allowed": ok == 1}
    # No automatic retries after an ambiguous send, including for a later batch member.
    f = db.execute("""SELECT * FROM conversation_tool_files WHERE turn=? AND state!='sent'
                      ORDER BY ordinal LIMIT 1""", (row["id"],)).fetchone()
    if action != "fileClaim" or not f or f["state"] != "ready":
        return denied
    try:
        payload = _materialize(db, service, row, f, host)
    except Exception:
        return denied
    if db.execute("UPDATE conversation_tool_files SET state='claimed' WHERE id=? AND state='ready'",
                  (f["id"],)).rowcount != 1:
        return denied
    return {"allowed": True, "file": payload}


def workspace(db, service, subject, routes, body):
    from . import conversations as conv, conversation_turns as turns
    cursor = conv.cursor(db, subject)
    if (not isinstance(body.get("id"), str) or body.get("conversationId") != cursor["active"]
            or type(body.get("expectedRevision")) is not int or body["expectedRevision"] != cursor["revision"]):
        conv.changed()
    try:
        f = db.execute("SELECT * FROM conversation_tool_files WHERE id=?", (body["id"],)).fetchone()
        row = db.execute("""SELECT * FROM conversation_turns WHERE id=? AND subject=?
                         AND conversation=? AND state='answered' AND channel='web'""",
                         (f["turn"], subject, cursor["active"])).fetchone()
        if not row or not turns._current(db, row, routes, service=service):
            conv.changed()
        route = routes[row["endpoint"]]
        host = _entry(service, row, f)["host"]
        catalog.verify(service, subject, host, route["credential"])
        if body.get("action") == "toolFileAck":
            if f["state"] not in ("issued", "received") or body.get("sha256") != _entry(service, row, f)["digest"]:
                conv.changed()
            db.execute("UPDATE conversation_tool_files SET state='received' WHERE id=?", (f["id"],))
            return {"received": True}
        payload = _materialize(db, service, row, f, host)
        if not turns._current(db, row, routes, service=service):
            conv.changed()
        db.execute("UPDATE conversation_tool_files SET state='issued' WHERE id=? AND state='ready'", (f["id"],))
        return payload
    except Exception:
        conv.changed()
