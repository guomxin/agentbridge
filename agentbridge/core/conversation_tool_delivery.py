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
    if entry["kind"] == "authoring":
        from . import conversation_tool_drafts
        return conversation_tool_drafts.payload(service, subject, entry)
    if entry["kind"] == "database":
        from agentbridge.database.independent import IndependentDatabase
        from agentbridge.database.reports import Reports
        return Reports(IndependentDatabase(service.home)).web_download(subject, entry["source"], entry["ref"])
    return service.document_downloads.ready_payload(entry["ref"], user_subject=subject, connection=db)


def stage(service, row, state, *, kind, payload, reference):
    limits = state.get("limits", {})
    if limits.get("noSend") or limits.get("previewOnly") or limits.get("noFetch") and kind != "database":
        raise PermissionError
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
    # Independent deliveries can continue after a lost acknowledgement for
    # a different request. A batch, an ordered request and all legacy files
    # keep strict ordering. No transport handle leaves the sealed envelope.
    independent = state.get("actionId")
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
        if independent:
            item["fileGroup"] = independent
        key = catalog.digest([kind, item["ref"]])
        if key in files and files[key]["digest"] != fingerprint:
            raise PermissionError
        files[key] = item
    message = "文件已备妥，须在原渠道核验领取。尚未确认送达。"
    return dict(fileCount=len(batch), delivery="pending", message=message)


def save(db, service, row, state):
    from .conversation_context import can_send
    tid = row["id"]
    files = state["private"].get("delivery")
    if not files:
        return
    from . import conversation_actions as actions, conversations as conv
    origin = db.execute("SELECT * FROM conversation_actions WHERE action_id=?", (state.get("actionId"),)).fetchone()
    if origin:
        endpoint, gen = ("web", conv.cursor(db, row["subject"])["revision"]) if row["channel"] == "web" else (
            row["endpoint"], conv.turn_generation(db, tid, conv.endpoints(db, row["subject"])[row["endpoint"]]))
    start = db.execute("SELECT coalesce(max(ordinal),-1)+1 FROM conversation_tool_files WHERE turn=?", (tid,)).fetchone()[0]
    tg_queued = []
    for i, entry in enumerate(files.values()):
        if not can_send(db, tid, file=entry["kind"] != "database"):
            raise PermissionError
        fid = uuid4().hex
        value = dict(entry, host=state["binding"], channel=row["channel"])
        if entry["kind"] == "database" and state["private"].get("reportOrigins"):
            value["reportOrigins"] = state["private"]["reportOrigins"]
        blob = store.seal(service, f"file/{tid}/{fid}", value)
        db.execute("INSERT INTO conversation_tool_files VALUES(?,?,?,?,?,'ready',NULL)",
                   (fid, tid, start+i, blob, entry["expires"]))
        if origin:
            aid = actions._new(db, row, origin["call_id"], "file", "ready", entry["digest"],
                               item=i+1, expires=entry["expires"])
            item = next(a for a in actions.rows(db, tid) if a["action_id"] == aid)
            actions.ensure_receipt(db, item, endpoint, gen, file_id=fid)
            if row["channel"] == "telegram":
                try:
                    raw = _load(service, row["subject"], entry, db)
                    tg_queued.append((fid, entry, raw))
                except Exception:
                    pass
    if origin:
        if tg_queued:
            from . import workspace_media_delivery
            workspace_media_delivery.queue_tool_files(db, service, row, origin, tg_queued)
        proof = store.evidence(db, store.run(db, tid), row["answer"])
        db.execute("""UPDATE conversation_turn_contexts SET options=json_set(options,'$.toolEvidence',?)
                   WHERE turn=?""", (proof, tid))


def _entry(service, row, item, *, for_ack=False):
    value = store.unseal(service, dict(turn=f"file/{row['id']}/{item['id']}", sealed=item["sealed"]))
    if (value["channel"] != row["channel"] or value["expires"] != item["expires"]
            or not for_ack and value["expires"] <= time.time()):
        raise PermissionError
    return value


def media_job(db, file):
    """A transport request id is not a new grant. Follow the original call and its file receipt."""
    if not db.execute("SELECT 1 FROM sqlite_master WHERE name='workspace_media_deliveries'").fetchone():
        return
    return db.execute("""SELECT d.* FROM conversation_item_receipts r
        JOIN conversation_actions a USING(action_id,turn,revision)
        JOIN conversation_actions p ON p.turn=a.turn AND p.call_id=a.call_id AND p.item=0
        JOIN conversation_turns t ON t.id=a.turn AND t.endpoint=r.endpoint
        JOIN workspace_media_deliveries d ON d.question_id='toolfile:'||p.action_id AND d.attachment_id=r.file_id
        WHERE r.kind='file' AND r.file_id=? AND r.turn=? ORDER BY d.ordinal LIMIT 1""",
        (file["id"], file["turn"])).fetchone()


def retire_media_job(db, job, *, prior_claim=False):
    """Fence the unsent queue before direct delivery, including an older direct permit."""
    if not job or prior_claim and job["state"] == "superseded":
        return True
    return db.execute("""UPDATE workspace_media_deliveries SET state='superseded'
        WHERE delivery_id=? AND ((state='pending' AND attempt=0 AND issued=0)
                               OR (? AND state='leased'))""", (job["delivery_id"], prior_claim)).rowcount == 1


def _delivery_status(db, row, file):
    now = time.time()
    if row["channel"] == "web":
        if file["state"] == "received":
            return "received", "工作台已收到文件。"
        if file["state"] == "issued":
            return "issued", "文件已领取，尚未收到浏览器回执。"
    else:
        receipt = db.execute("""SELECT * FROM conversation_item_receipts
            WHERE turn=? AND endpoint=? AND file_id=? AND kind='file'""",
            (row["id"], row["endpoint"], file["id"])).fetchone()
        if (file["state"] == "sent" and receipt and receipt["state"] == "received"
                and receipt["message_id"] and str(receipt["message_id"]) == file["receipt"]):
            return "received", "原 Telegram 私聊已收到文件。"
        job = media_job(db, file)
        if file["state"] == "claimed":
            if receipt and now < receipt["updated"] + 120:
                return "claimed", "原端已领取文件，尚未收到投递回执。"
        elif job and job["state"] == "sending":
            if now < datetime.fromisoformat(job["due"]).timestamp():
                return "sending", "文件已开始投递，尚未收到原端回执。"
        elif job and job["state"] == "leased":
            return "claimed", "队列已领取文件，尚未开始投递。"
        elif job and job["state"] in ("rejected", "unavailable"):
            return "failed", "原端文件投递失败。"
        elif file["state"] == "ready" and now < file["expires"]:
            if job and job["state"] == "pending":
                return "queued", "文件已生成，已排队等待投递到原端。"
            if not job:
                return "ready", "文件已生成，可领取。"
        if file["state"] != "ready" or job and job["state"] != "pending":
            return "unknown", "文件投递结果未知，请核对原端，勿重复发送。"
    if now >= file["expires"]:
        return "expired", "文件领取已过期。"
    return "ready", "文件已生成，可领取。"


def buttons(db, service, row, *, action=None):
    if not service or not action and row["channel"] != "web":
        return {}
    result = []
    status = {}
    sql = "SELECT * FROM conversation_tool_files WHERE turn=?"
    params = [row["id"]]
    if not action:
        sql += " AND id NOT IN (SELECT file_id FROM conversation_item_receipts WHERE file_id IS NOT NULL)"
    if action:
        sql += """ AND id IN (SELECT file_id FROM conversation_item_receipts
                  WHERE action_id=? AND revision=? AND file_id IS NOT NULL)"""
        params.extend((action["action_id"], action["revision"]))
    for f in db.execute(sql + " ORDER BY ordinal", params):
        if action:
            status["deliveryState"], status["summary"] = _delivery_status(db, row, f)
        if f["expires"] <= time.time():
            continue
        try:
            item = _entry(service, row, f)
        except Exception:
            continue
        result.append(dict(id=f["id"], name=item["filename"], bytes=item["size"]))
    if result:
        status["toolFiles"] = result
    return status


def count(db, row):
    if row["channel"] != "telegram":
        return {}
    n = db.execute("""SELECT count(*) FROM conversation_tool_files
                      WHERE turn=? AND expires>? AND state='ready'""", (row["id"], time.time())).fetchone()[0]
    return {"fileCount": n} if n else {}


def _materialize(db, service, row, file, host):
    from .conversation_context import can_send
    value = _entry(service, row, file)
    if not can_send(db, row["id"], file=value["kind"] != "database"):
        raise PermissionError
    record = store.run(db, row["id"])
    if not record or not any(catalog.matches_prior_route(r, record["route_hash"])
                             for r in catalog.approved(row["subject"], host)):
        raise PermissionError
    if value.get("reportOrigins"):
        from . import conversation_tool_resume
        if not conversation_tool_resume.origins_current(db, service, row, value["reportOrigins"]):
            raise PermissionError
    raw = _load(service, row["subject"], value, db)
    body = raw["body"]
    if (sha256(body).hexdigest() != value["digest"] or raw["filename"] != value["filename"]
            or value["expires"] <= time.time()):
        raise PermissionError
    return dict(id=file["id"], filename=value["filename"], sha256=value["digest"],
                contentType=raw["content_type"], contentBase64=base64.b64encode(body).decode("ascii"))


def _next_claim(db, service, row):
    blocked = set()
    for file in db.execute("""SELECT * FROM conversation_tool_files WHERE turn=? AND state!='sent'
                              ORDER BY ordinal""", (row["id"],)):
        # An expired envelope still authenticates ordering. Only materialize
        # a live candidate, and keep expired predecessors in their own group.
        group = _entry(service, row, file, for_ack=True).get("fileGroup")
        if file["state"] == "ready" and file["expires"] > time.time():
            job = media_job(db, file)
            if job and (job["state"] != "pending" or job["attempt"] or job["issued"]):
                # Pre-upgrade leases may already carry bytes or an outstanding permit.
                if not group:
                    return
                blocked.add(group)
                continue
            if not blocked or group and group not in blocked:
                return file, job
            if not group:
                return
        elif group:
            blocked.add(group)
        else:
            return


def telegram(db, service, row, host, action, data):
    denied = {"allowed": False}
    if (row["channel"] != "telegram" or row["state"] != "answered" or data.get("runId") != row["run"]
            or data.get("answerHash") != sha256(row["answer"].strip().encode()).hexdigest()):
        return denied
    from .conversation_presentation import origin_status
    if origin_status(db, row) != "complete":
        return denied
    from .conversation_context import options_for
    paired = options_for(db, row).get("paired")
    def receipt(file, *, ack=False):
        if not db.execute("SELECT 1 FROM conversation_actions WHERE turn=?", (row["id"],)).fetchone():
            return True
        return db.execute("""SELECT 1 FROM conversation_item_receipts r JOIN conversation_actions a
            USING(action_id,turn,revision) WHERE r.turn=? AND r.endpoint=? AND r.generation=? AND r.file_id=?
            AND r.kind='file' AND ((? AND r.state IN ('issued','received','unknown','expired'))
                OR (NOT ? AND r.expires>? AND r.state='pending'))""",
            (row["id"], row["endpoint"], paired, file["id"], ack, ack, time.time())).fetchone()

    if action == "fileAck":
        message = str(data.get("messageId"))
        if (not re.fullmatch("[1-9][0-9]{0,18}", message) or int(message) >= 2**53
                or not isinstance(data.get("fileId"), str)):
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
        if not f or f["state"] not in ("claimed", "sent") or not receipt(f, ack=True):
            return denied
        try:
            value = _entry(service, row, f, for_ack=True)
        except Exception:
            return denied
        if (data.get("sha256") != value["digest"]
                or not retire_media_job(db, media_job(db, f), prior_claim=True)):
            return denied
        if f["state"] == "sent":
            return {"allowed": f["receipt"] == message}
        if db.execute("""SELECT 1 FROM conversation_item_receipts
                WHERE endpoint=? AND generation=? AND message_id=?""", (row["endpoint"], paired, int(message))).fetchone():
            return denied
        ok = db.execute("""UPDATE OR IGNORE conversation_tool_files SET state='sent',receipt=?
                         WHERE id=? AND state='claimed'""", (message, f["id"])).rowcount
        if ok:
            db.execute("""UPDATE conversation_item_receipts SET state='received',updated=?,message_id=?
                          WHERE file_id=? AND endpoint=? AND generation=?""",
                       (time.time(), int(message), f["id"], row["endpoint"], paired))
        return {"allowed": ok == 1}
    # No automatic retries after an ambiguous send, including for a later batch member.
    if action != "fileClaim":
        return denied
    try:
        candidate = _next_claim(db, service, row)
        if not candidate:
            return denied
        f, job = candidate
        if not receipt(f):
            return denied
        payload = _materialize(db, service, row, f, host)
    except Exception:
        return denied
    # host_call holds BEGIN IMMEDIATE. Retire the untouched queue job in the
    # same transaction as the direct permit, including for older queue readers.
    if not retire_media_job(db, job):
        return denied
    if db.execute("UPDATE conversation_tool_files SET state='claimed' WHERE id=? AND state='ready'",
                  (f["id"],)).rowcount != 1:
        return denied
    db.execute("""UPDATE conversation_item_receipts SET state='issued',updated=? WHERE
                  file_id=? AND endpoint=? AND generation=?""", (time.time(), f["id"], row["endpoint"], paired))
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
                         AND conversation=? AND state='answered'""",
                         (f["turn"], subject, cursor["active"])).fetchone()
        if not row or not turns._current(db, row, routes, service=service):
            conv.changed()
        receipt = None
        if db.execute("SELECT 1 FROM conversation_actions WHERE turn=?", (row["id"],)).fetchone():
            from . import conversation_actions, conversation_web_items
            action = conversation_web_items.verify(db, service, subject, body)
            receipt = conversation_actions.ensure_receipt(db, action, "web", str(cursor["revision"]))
            if receipt["file_id"] != f["id"] or receipt["turn"] != row["id"]:
                conv.changed()
        elif row["channel"] != "web":
            conv.changed()
        route = routes[row["endpoint"]]
        host = _entry(service, row, f)["host"]
        catalog.verify(service, subject, host, route["credential"])
        ack = body.get("action") == "toolFileAck"
        if ack:
            if ((receipt or f)["state"] not in ("issued", "received")
                    or body.get("sha256") != _entry(service, row, f)["digest"]):
                conv.changed()
            payload = {"received": True}
        else:
            payload = _materialize(db, service, row, f, host)
            if not turns._current(db, row, routes, service=service):
                conv.changed()
        state = "received" if ack else "issued"
        if receipt:
            db.execute("""UPDATE conversation_item_receipts SET state=?,updated=? WHERE action_id=? AND turn=?
                AND revision=? AND endpoint='web' AND generation=? AND state!='received'""",
                (state, time.time(), action["action_id"], row["id"], action["revision"], str(cursor["revision"])))
        if row["channel"] == "web":
            db.execute("UPDATE conversation_tool_files SET state=? WHERE id=? AND state!='received'", (state, f["id"]))
        return payload
    except Exception:
        conv.changed()
