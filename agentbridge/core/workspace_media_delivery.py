"""Per-original Workspace media delivery, with an explicit handoff from legacy senders."""
import base64
from datetime import datetime, timedelta, timezone
import hashlib
import json
from uuid import uuid4

from agentbridge.workspace.telegram_pair_migration import permits_delivery

from . import actionable_results as actions, workspace_query_delivery as query
from .endpoint_instances import endpoint_instances, instance_key
from .store_transactions import store_transaction

MODE='workspace_media_v2'
TABLE='workspace_media_deliveries'
_IMAGE_MIMES = frozenset({"image/png", "image/jpeg", "image/webp"})
_DOCUMENT_AND_IMAGE_MIMES = _IMAGE_MIMES | frozenset({
    "application/pdf", "text/plain", "text/csv", "text/html", "text/yaml",
    "application/yaml", "text/markdown", "text/tab-separated-values",
    "application/json", "text/xml", "application/xml",
})
_TOOL_FILE_MIMES = {
    "openclaw": _DOCUMENT_AND_IMAGE_MIMES,
    "nanobot": _DOCUMENT_AND_IMAGE_MIMES,
    "pi": _DOCUMENT_AND_IMAGE_MIMES,
}
_TOOL_FILE_MAX_BYTES = 6 * 1024 * 1024
_JOIN='''SELECT d.*,p.subject,p.source,p.host,p.instance,p.endpoint_id,p.endpoint_key,
    p.token_id,p.pair_proof,p.endpoint_hash,p.question_hash
    FROM workspace_media_deliveries d JOIN workspace_query_destinations p USING(question_id)'''


def initialize(db):
    db.executescript('''CREATE TABLE IF NOT EXISTS workspace_media_deliveries(
        delivery_id TEXT PRIMARY KEY,question_id TEXT NOT NULL,dispatch_id TEXT NOT NULL,
        attachment_id TEXT NOT NULL,ordinal INTEGER NOT NULL,item_count INTEGER NOT NULL,
        resource_json TEXT NOT NULL,state TEXT NOT NULL,attempt INTEGER NOT NULL DEFAULT 0,
        due TEXT NOT NULL,issued INTEGER NOT NULL DEFAULT 0,receipt INTEGER,outcome TEXT,
        UNIQUE(question_id,ordinal));
        CREATE INDEX IF NOT EXISTS workspace_media_due ON workspace_media_deliveries(state,due);''')


def _manifest(image):
    return {name:image[key] for name,key in (
        ('fileName','filename'),('mimeType','content_type'),('byteSize','byte_size'),
        ('sha256','content_hash'),('expiresAt','expires_at'))}


def enqueue(db,dispatch,entry,images):
    pin=db.execute("SELECT * FROM workspace_query_destinations WHERE question_id=? AND selection='paired'",
                   (entry['entry_id'],)).fetchone()
    if not pin or (pin['subject'],pin['source'],pin['host'])!=(dispatch['user_subject'],dispatch['origin_endpoint_id'],dispatch['agent_host']):
        return
    for image in images:
        db.execute('''INSERT OR IGNORE INTO workspace_media_deliveries
            (delivery_id,question_id,dispatch_id,attachment_id,ordinal,item_count,resource_json,state,due)
            VALUES(?,?,?,?,?,?,?,'pending',?)''',
            (str(uuid4()),entry['entry_id'],dispatch['dispatch_id'],image['attachment_id'],image['ordinal'],len(images),
             json.dumps(_manifest(image),sort_keys=True),actions._now().isoformat()))


def target(db, service, row):
    from . import conversations as conv
    subject, source = row["subject"], row["endpoint"]
    if row["channel"] != "web":
        raise PermissionError
    members = conv.members(db, row["conversation"])
    routes = conv.endpoints(db, subject)
    choices = [r for eid, r in routes.items() if r["channel"] == "telegram" and
               r["hostType"] == row["host"] and r["instanceId"] == row["instance"]
               and conv._matches(r, members.get(eid))]
    if len(choices) != 1 or not conv._matches(routes.get(source), members.get(source)):
        raise PermissionError
    eid = choices[0]["id"]
    pair = query.pair(db, subject, source, eid, endpoint_instances(db, subject))
    if not pair or not query.registered(db, subject, row["host"], (row["host"], row["instance"]), pair[0]["token_id"]):
        raise PermissionError
    return dict(endpoint=eid, generation=members[eid], binding=pair[0]["_binding_hash"], proof=pair[1],
                token=pair[0]["token_id"], grant=service.user_grants.get(subject)["revision"])


def _original(item, ordinal):
    return dict(attachment_id=item["id"], ordinal=ordinal, filename=item["name"], byte_size=item["size"],
                content_type=item["mime"], content_hash=item["sha"],
                expires_at=datetime.fromtimestamp(item["expires"], timezone.utc).isoformat())


def _digest(frozen, job):
    from .conversation_tool_catalog import digest
    return digest([frozen, job["item_count"], job["ordinal"], job["attachment_id"], job["resource_json"]])


def queue_originals(db, service, row, action, frozen, files):
    from . import conversation_actions as ledger, conversation_media as media
    if not media.enabled("files") or target(db, service, row) != frozen:
        raise PermissionError
    qid, subject = "original:" + action["action_id"], row["subject"]
    candidates = [(frozen["endpoint"], row["host"], frozen["token"])]
    if not query._pin_destination(db, qid, subject, row["endpoint"], candidates, endpoint_instances(db, subject)):
        raise PermissionError
    dispatch = dict(user_subject=subject, origin_endpoint_id=row["endpoint"], agent_host=row["host"],
                    dispatch_id=row["dispatch"])
    enqueue(db, dispatch, dict(entry_id=qid), [_original(item, i) for i, item in enumerate(files)])
    jobs = db.execute(_JOIN + " WHERE d.question_id=? ORDER BY d.ordinal", (qid,)).fetchall()
    for job, item in zip(jobs, files, strict=True):
        media._read(db, item)
        digest = _digest(frozen, job)
        aid = ledger._new(db, row, action["call_id"], "original", "pending", digest, item=job["ordinal"] + 1,
                          expires=min(action["expires"], item["expires"]))
        child = next(a for a in ledger.rows(db, row["id"]) if a["action_id"] == aid)
        ledger.ensure_receipt(db, child, frozen["endpoint"], frozen["generation"], proof=job["delivery_id"])
        ledger.record_effect(db, subject, aid, [aid, job["ordinal"]], "original", digest)


def _shared_original(db, service, row, read_body):
    from . import conversation_media as media, conversation_decisions as decisions
    turn = db.execute("""SELECT t.*,a.request_hash FROM conversation_actions a JOIN conversation_turns t ON t.id=a.turn
        JOIN conversation_item_receipts r ON r.action_id=a.action_id JOIN conversation_actions p ON p.turn=a.turn
        AND p.call_id=a.call_id AND p.kind='confirm' AND p.state='completed'
        WHERE p.action_id=? AND a.kind='original' AND a.item=? AND r.endpoint=? AND r.proof=?
        AND a.state='pending' AND a.expires>? AND t.state='answered' AND t.subject=? AND t.dispatch=?""",
        (row["question_id"][9:], row["ordinal"] + 1, row["endpoint_id"], row["delivery_id"],
         actions._now().timestamp(), row["subject"], row["dispatch_id"])).fetchone()
    if not turn or not media.enabled("files") or not decisions.permitted(db, service, turn, {"audience": "web"}):
        return
    try:
        frozen = target(db, service, turn)
        item = media._source(db, turn, ref=row["attachment_id"])
        image = _manifest(_original(item, row["ordinal"]))
        if (row["resource_json"] != json.dumps(image, sort_keys=True)
                or turn["request_hash"] != _digest(frozen, row)):
            return
        if read_body:
            image["contentBase64"] = base64.b64encode(media._read(db, item)).decode("ascii")
        return image
    except (ValueError, PermissionError, KeyError):
        return


def tool_file_target(db, service, row):
    """Resolve the paired Telegram destination for a confirmed Telegram-originated tool file."""
    from . import conversations as conv
    if row["channel"] != "telegram":
        return None
    subject, eid = row["subject"], row["endpoint"]
    members = conv.members(db, row["conversation"])
    routes = conv.endpoints(db, subject)
    if not conv._matches(routes.get(eid), members.get(eid)):
        return None
    webs = [r for mid, r in routes.items() if r["channel"] == "web"
            and r["hostType"] == row["host"] and r["instanceId"] == row["instance"]
            and conv._matches(r, members.get(mid))]
    if len(webs) != 1:
        return None
    source = webs[0]["id"]
    ownership = endpoint_instances(db, subject)
    pair = query.pair(db, subject, source, eid, ownership)
    if not pair or not query.registered(db, subject, row["host"], (row["host"], row["instance"]), pair[0]["token_id"]):
        return None
    return dict(source=source, endpoint=eid, generation=members[eid], binding=pair[0]["_binding_hash"],
                proof=pair[1], token=pair[0]["token_id"])


def queue_tool_files(db, service, row, origin, items):
    """Queue eligible confirmed tool export files for automatic Telegram delivery via workspace_media_v2."""
    if not items or row["channel"] != "telegram":
        return
    if not db.execute("SELECT 1 FROM sqlite_master WHERE name='workspace_media_deliveries'").fetchone():
        return
    allowed_mimes = _TOOL_FILE_MIMES.get(row["host"], frozenset())
    now_ts = actions._now().timestamp()
    eligible = []
    for fid, entry, raw in items:
        body = raw.get("body") or b""
        mime = str(raw.get("content_type") or "").split(";", 1)[0].strip().lower()
        if (mime in allowed_mimes and 0 < len(body) <= _TOOL_FILE_MAX_BYTES
                and entry["expires"] > now_ts):
            eligible.append((fid, entry, mime, body))
    if not eligible:
        return
    dest = tool_file_target(db, service, row)
    if not dest:
        return
    qid, subject = "toolfile:" + origin["action_id"], row["subject"]
    ownership = endpoint_instances(db, subject)
    candidates = [(dest["endpoint"], row["host"], dest["token"])]
    if not query._pin_destination(db, qid, subject, dest["source"], candidates, ownership):
        return
    dispatch = dict(user_subject=subject, origin_endpoint_id=dest["source"], agent_host=row["host"],
                    dispatch_id=row["dispatch"] or row["id"])
    manifests = [
        dict(attachment_id=fid, ordinal=i, filename=entry["filename"], byte_size=entry["size"],
             content_type=mime, content_hash=entry["digest"],
             expires_at=datetime.fromtimestamp(entry["expires"], timezone.utc).isoformat())
        for i, (fid, entry, mime, _body) in enumerate(eligible)
    ]
    enqueue(db, dispatch, dict(entry_id=qid), manifests)


def _shared_tool_file(db, service, row, read_body):
    from . import conversation_decisions as decisions, conversation_tool_delivery as tool_delivery
    aid = row["question_id"][9:]
    f = db.execute("SELECT * FROM conversation_tool_files WHERE id=?", (row["attachment_id"],)).fetchone()
    if not f or f["state"] not in ("ready", "media") or f["expires"] <= actions._now().timestamp():
        return
    job = tool_delivery.media_job(db, f)
    if (not job or job["delivery_id"] != row["delivery_id"] or row["state"] == "retry_wait"
            or f["state"] == "media" and row["state"] != "leased"):
        return
    turn = db.execute(
        """SELECT t.* FROM conversation_turns t
           JOIN conversation_actions p ON p.turn=t.id
           WHERE t.id=? AND t.state='answered' AND t.channel='telegram'
             AND t.subject=? AND t.endpoint=? AND p.action_id=? AND p.state='completed'""",
        (f["turn"], row["subject"], row["endpoint_id"], aid),
    ).fetchone()
    if not turn or not decisions.permitted(db, service, turn, {"audience": "telegram"}):
        return
    try:
        dest = tool_file_target(db, service, turn)
        if not dest or (dest["source"], dest["endpoint"], dest["proof"], dest["binding"]) != (
            row["source"], row["endpoint_id"], row["pair_proof"], row["endpoint_hash"]
        ):
            return
        entry = tool_delivery._entry(service, turn, f)
        if (entry.get("fileGroup", aid) != aid or not db.execute("""
            SELECT 1 FROM conversation_item_receipts r JOIN conversation_actions a USING(action_id,turn,revision)
            WHERE r.turn=? AND r.endpoint=? AND r.generation=? AND r.file_id=? AND r.kind='file'
              AND r.state='pending' AND r.expires>? AND a.request_hash=?""",
            (turn["id"], row["endpoint_id"], dest["generation"], f["id"],
             actions._now().timestamp(), entry["digest"])).fetchone()):
            return
        material = tool_delivery._materialize(db, service, turn, f, entry["host"])
        mime = str(material["contentType"] or "").split(";", 1)[0].strip().lower()
        if mime not in _TOOL_FILE_MIMES.get(row["host"], frozenset()):
            return
        manifest = _manifest(dict(
            filename=material["filename"], content_type=mime, byte_size=entry["size"],
            content_hash=material["sha256"],
            expires_at=datetime.fromtimestamp(entry["expires"], timezone.utc).isoformat(),
        ))
        if row["resource_json"] != json.dumps(manifest, sort_keys=True):
            return
        # claim/issue/begin hold the writer lock. Reserve the file at the
        # first lease, or on resuming a pre-upgrade lease, before issuing bytes.
        if f["state"] == "ready" and not db.execute("""UPDATE conversation_tool_files SET state='media'
                WHERE id=? AND state='ready'""", (f["id"],)).rowcount:
            return
        if read_body:
            manifest["contentBase64"] = material["contentBase64"]
        return manifest
    except (ValueError, PermissionError, KeyError):
        return


def _receipt(db, did):
    row = db.execute(
        """SELECT d.question_id,d.attachment_id,d.state,d.receipt,p.endpoint_id
           FROM workspace_media_deliveries d JOIN workspace_query_destinations p USING(question_id)
           WHERE d.delivery_id=?""",
        (did,),
    ).fetchone()
    if not row or row["state"] not in ("sent", "rejected", "unavailable", "unknown"):
        return
    # Expiry closes issuance, not the outcome of a send already permitted.
    # Only settle() may promote the exact attempt to sent. Never reissue bytes.
    now_ts = actions._now().timestamp()
    if row["question_id"].startswith("toolfile:"):
        from . import conversation_tool_delivery
        file = db.execute("SELECT * FROM conversation_tool_files WHERE id=?", (row["attachment_id"],)).fetchone()
        job = file and conversation_tool_delivery.media_job(db, file)
        if not job or job["delivery_id"] != did or file["state"] == "claimed":
            return
        if row["state"] == "sent" and row["receipt"] is not None:
            db.execute(
                """UPDATE conversation_tool_files SET state='sent',receipt=?
                   WHERE id=? AND state IN ('ready','media')""",
                (str(row["receipt"]), row["attachment_id"]),
            )
            db.execute(
                """UPDATE conversation_item_receipts SET state='received',message_id=?,updated=?
                   WHERE file_id=? AND endpoint=? AND kind='file' AND state IN ('pending','issued','unknown','expired')""",
                (row["receipt"], now_ts, row["attachment_id"], row["endpoint_id"]),
            )
        else:
            db.execute("UPDATE conversation_tool_files SET state='media' WHERE id=? AND state='ready'",
                       (row["attachment_id"],))
            db.execute(
                """UPDATE conversation_item_receipts SET state=?,updated=?
                   WHERE file_id=? AND endpoint=? AND kind='file' AND state IN ('pending','issued')""",
                (row["state"], now_ts, row["attachment_id"], row["endpoint_id"]),
            )
        return
    params = (row["state"], row["receipt"], now_ts, did)
    db.execute("""UPDATE conversation_item_receipts SET state=?,message_id=?,updated=?
        WHERE proof=? AND kind='original' AND (state IN ('pending','unknown')
          OR (state='expired' AND ?='sent'))""", (*params, row["state"]))
    for table in ("conversation_actions", "conversation_effects"):
        db.execute(f"""UPDATE {table} SET state=?,updated=? WHERE action_id IN
            (SELECT action_id FROM conversation_item_receipts WHERE proof=? AND kind='original')""",
            (row["state"], params[2], did))


def _sent_consistent(db, row, message):
    """Only acknowledge an actual send once all of its owner-facing records agree."""
    if row["question_id"].startswith("toolfile:"):
        return db.execute("""SELECT 1 FROM conversation_item_receipts r
            JOIN conversation_tool_files f ON f.id=r.file_id AND f.turn=r.turn
            WHERE r.kind='file' AND r.file_id=? AND r.endpoint=? AND r.state='received'
              AND r.message_id=? AND f.state='sent' AND f.receipt=?""",
            (row["attachment_id"], row["endpoint_id"], message, str(message))).fetchone() is not None
    return db.execute("""SELECT 1 FROM conversation_item_receipts r
        JOIN conversation_actions a ON a.action_id=r.action_id AND a.turn=r.turn
        JOIN conversation_effects e ON e.action_id=a.action_id AND e.subject=?
        WHERE r.kind='original' AND r.proof=? AND r.endpoint=? AND r.message_id=?
          AND r.state='sent' AND a.state='sent' AND e.state='sent'""",
        (row["subject"], row["delivery_id"], row["endpoint_id"], message)).fetchone() is not None


def _handoff(db,row):
    """Acquire only an original item which no legacy sender ever claimed."""
    legacy=db.execute('''SELECT state,attempt_count FROM notification_outbox
        WHERE event_id=? AND endpoint_id=? AND payload_type='timeline_message' ''',
        (row['question_id'],row['endpoint_id'])).fetchall()
    if any(item['attempt_count'] or item['state'] not in {'pending','superseded'} for item in legacy):
        return False
    if row['host']=='pi':
        old=db.execute('''SELECT ordinal,state,attempt FROM pi_workspace_image_deliveries
            WHERE dispatch_id=? AND destination=?''',
            (row['dispatch_id'],row['endpoint_id'])).fetchall()
        own=next((item for item in old if item['ordinal']==row['ordinal']),None)
        started=any(item['attempt'] or item['state'] not in {'pending','superseded'} for item in old)
        # An earlier release may already have transferred this particular item.
        # Preserve that owner; otherwise an active old group must finish there.
        if started and (not own or own['state']!='superseded'):
            return False
        if not started:
            # Transfer every untouched original atomically so the legacy poller
            # cannot send its second image while v2 is still sending the first.
            db.execute('''UPDATE pi_workspace_image_deliveries SET state='superseded'
                WHERE dispatch_id=? AND destination=? AND attempt=0 AND state='pending' ''',
                (row['dispatch_id'],row['endpoint_id']))
    db.execute('''UPDATE notification_outbox SET state='superseded'
        WHERE event_id=? AND endpoint_id=? AND payload_type='timeline_message' AND attempt_count=0 AND state='pending' ''',
        (row['question_id'],row['endpoint_id']))
    return True


def _legacy_predecessor_pending(db,row):
    return row['host']=='pi' and db.execute('''SELECT 1 FROM pi_workspace_image_deliveries
        WHERE dispatch_id=? AND destination=? AND entry_id=? AND ordinal<?
            AND state IN ('pending','claimed','sending') LIMIT 1''',
        (row['dispatch_id'],row['endpoint_id'],row['question_id'],row['ordinal'])).fetchone() is not None


def _current(db,row,*,read_body,service):
    current=query.pair(db,row['subject'],row['source'],row['endpoint_id'],endpoint_instances(db,row['subject']))
    if not current or (current[1],current[0]['_binding_hash'])!=(row['pair_proof'],row['endpoint_hash']):
        return None
    if row["question_id"].startswith("original:"):
        return _shared_original(db, service, row, read_body)
    if row["question_id"].startswith("toolfile:"):
        return _shared_tool_file(db, service, row, read_body)
    image=db.execute('''SELECT i.*,q.payload_json,q.text FROM timeline_attachments i
        JOIN agent_host_dispatches d ON d.dispatch_id=? AND d.user_subject=i.user_subject
            AND d.message_key=i.message_key AND d.agent_host=? AND d.instance_id=? AND d.origin_endpoint_id=?
        JOIN user_timeline q ON q.entry_id=? AND q.user_subject=d.user_subject AND q.source_endpoint_id=d.origin_endpoint_id
            AND q.role='user' AND q.task_id IS NULL AND q.dedupe_key='message:'||d.message_key
        WHERE i.attachment_id=? AND i.ordinal=? AND i.user_subject=? AND i.state='ready'
            AND json_extract(d.attachment_refs_json,'$['||i.ordinal||']')=i.attachment_id
            AND json_extract(q.payload_json,'$.attachments['||i.ordinal||'].attachmentId')=i.attachment_id''',
        (row['dispatch_id'],row['host'],row['instance'],row['source'],row['question_id'],row['attachment_id'],row['ordinal'],row['subject'])).fetchone()
    if (not image or set(json.loads(image['payload_json']))-{'attachments'}
            or actions._hash(image['text'])!=row['question_hash']
            or actions._date(image['expires_at'])<=service.timeline_attachments.clock()
            or json.dumps(_manifest(image),sort_keys=True)!=row['resource_json']):
        return None
    if not read_body:
        return _manifest(image)
    # This transaction already holds the writer lock. Do not enter the store's
    # separate expiry-maintenance writer; verify the exact frozen bytes here.
    try:
        raw=service.timeline_attachments._cache_path(row['attachment_id']).read_bytes()
    except OSError:
        return None
    if len(raw)!=image['byte_size'] or hashlib.sha256(raw).hexdigest()!=image['content_hash']:
        return None
    return {**_manifest(image),'contentBase64':base64.b64encode(raw).decode('ascii')}


def claim(service,subject,host,instance,endpoint,token,limit,lease,*,pairing_protocol=None):
    scope=instance_key(host,instance)
    now=actions._now()
    with service.tasks._connect() as db:
        candidate = db.execute(
            """SELECT 1 FROM workspace_media_deliveries d
               JOIN workspace_query_destinations p USING(question_id)
               WHERE p.subject=? AND p.host=? AND p.instance=? AND p.endpoint_key=? AND p.token_id=?
                 AND d.state IN ('pending','leased','retry_wait','sending') AND d.due<=? LIMIT 1""",
            (subject, host, scope[1], endpoint, token, now.isoformat()),
        ).fetchone()
    if candidate is None:
        return []
    with store_transaction(service.tasks) as db:
        if (not query.registered(db,subject,host,scope,token) or
                not permits_delivery(db, host, subject, instance, endpoint, token, pairing_protocol)):
            return []
        expired = db.execute('''UPDATE workspace_media_deliveries SET state='unknown',outcome='sending_timeout'
            WHERE state='sending' AND due<=? AND question_id IN
            (SELECT question_id FROM workspace_query_destinations WHERE subject=? AND host=? AND instance=? AND endpoint_key=? AND token_id=?) RETURNING delivery_id,question_id''',
            (now.isoformat(),subject,host,scope[1],endpoint,token))
        for did, qid in expired.fetchall():
            if qid.startswith(("original:", "toolfile:")):
                _receipt(db, did)
        rows=db.execute(_JOIN+''' WHERE p.subject=? AND p.host=? AND p.instance=? AND p.endpoint_key=? AND p.token_id=?
            AND d.state IN ('pending','leased','retry_wait') AND d.due<=?
            AND NOT EXISTS(SELECT 1 FROM workspace_media_deliveries previous WHERE previous.question_id=d.question_id
                AND previous.ordinal<d.ordinal AND previous.state IN ('pending','leased','retry_wait','sending'))
            ORDER BY d.due,d.rowid LIMIT ?''',(subject,host,scope[1],endpoint,token,now.isoformat(),limit)).fetchall()
        result=[]
        for row in rows:
            if _legacy_predecessor_pending(db,row):
                continue
            if row["question_id"].startswith("toolfile:") and db.execute("""SELECT 1 FROM conversation_tool_files
                    WHERE id=? AND state IN ('claimed','sent')""", (row["attachment_id"],)).fetchone():
                # Pre-upgrade direct sends may still lack their acknowledgement.
                # A losing unstarted job cannot settle the direct receipt as failed.
                from . import conversation_tool_delivery
                if conversation_tool_delivery.retire_media_job(db, row, prior_claim=True):
                    continue
            if row['attempt']>=5 or not _current(db,row,read_body=False,service=service):
                db.execute("UPDATE workspace_media_deliveries SET state='unavailable' WHERE delivery_id=?",(row['delivery_id'],))
                if row["question_id"].startswith(("original:", "toolfile:")):
                    _receipt(db, row["delivery_id"])
                continue
            if not row["question_id"].startswith(("original:", "toolfile:")) and row['attempt']==0 and not _handoff(db,row):
                db.execute("UPDATE workspace_media_deliveries SET state='legacy' WHERE delivery_id=?",(row['delivery_id'],))
                continue
            due=(now+timedelta(seconds=max(5,min(300,lease)))).isoformat()
            db.execute("UPDATE workspace_media_deliveries SET state='leased',attempt=attempt+1,issued=0,due=? WHERE delivery_id=?",(due,row['delivery_id']))
            result.append({'deliveryMode':MODE,'deliveryId':row['delivery_id'],'attemptCount':row['attempt']+1,
                'pairingRef':row['pair_proof'],'itemIndex':row['ordinal']+1,'itemCount':row['item_count'],'requiresRouteCheck':True})
        return result


def handle(service,*,subject,host,instance,endpoint_key,token_id,pairing_ref,delivery_id,attempt_count,action,
           outcome=None,receipt=None,retry_after_seconds=None,pairing_protocol=None):
    key={'issue':'available','begin':'allowed','ack':'recorded'}[action]
    with store_transaction(service.tasks) as db:
        row=db.execute(_JOIN+' WHERE d.delivery_id=?',(delivery_id,)).fetchone()
        expected=(subject,host,instance_key(host,instance)[1],endpoint_key,token_id,pairing_ref,attempt_count)
        if not row or tuple(row[x] for x in ('subject','host','instance','endpoint_key','token_id','pair_proof','attempt'))!=expected:
            return {key:False}
        if action=='ack':
            shared = row["question_id"].startswith(("original:", "toolfile:"))
            if row["question_id"].startswith("toolfile:"):
                if row["state"] == "unknown" and outcome not in ("sent", "delivery_unknown"):
                    return {key: False}
                if outcome == "retry_after":
                    # This grant permits one begin. A definitive rate-limit
                    # rejection closes it rather than authorizing a second begin.
                    if type(retry_after_seconds) is not int or not 1 <= retry_after_seconds <= 86400:
                        return {key: False}
                    outcome, retry_after_seconds = "rejected", None
            if shared and row["state"] == "leased" and outcome == "delivery_unknown":
                # A lease or an issued payload alone is not permission to send.
                return {key: False}
            if shared and receipt is not None:
                existing = db.execute("""SELECT kind,file_id,proof FROM conversation_item_receipts
                    WHERE endpoint=? AND message_id=?""", (row["endpoint_id"], receipt)).fetchall()
                if row["question_id"].startswith("toolfile:"):
                    # File receipts use a per-item proof. Match the actual file, not that proof.
                    if (any(r["kind"] != "file" or r["file_id"] != row["attachment_id"] for r in existing)
                            or db.execute("""SELECT 1 FROM conversation_presentations
                                WHERE surface=? AND message_id=?""", (row["endpoint_id"], receipt)).fetchone()
                            or db.execute("""SELECT 1 FROM conversation_tool_files f
                               WHERE f.id=? AND ((f.receipt IS NOT NULL AND f.receipt<>?) OR EXISTS
                               (SELECT 1 FROM conversation_tool_files p WHERE p.turn=f.turn
                                AND p.id<>f.id AND p.receipt=?))""",
                               (row["attachment_id"], str(receipt), str(receipt))).fetchone()):
                        return {key: False}
                elif any(r["proof"] != delivery_id for r in existing):
                    return {key: False}
            verify = shared and outcome == "sent"
            if verify:
                db.execute("SAVEPOINT media_ack")
            settled = query.settle(db,row,outcome,receipt,retry_after_seconds,table=TABLE)
            if settled and shared:
                _receipt(db, delivery_id)
            if verify:
                if settled and not _sent_consistent(db, row, receipt):
                    db.execute("ROLLBACK TO media_ack")
                    settled = False
                db.execute("RELEASE media_ack")
            return {key: settled}
        if (any(x is not None for x in (outcome,receipt,retry_after_seconds)) or row['state']!='leased'
                or not permits_delivery(db, host, subject, instance, endpoint_key, token_id, pairing_protocol)
                or actions._date(row['due'])<=actions._now() or not query.registered(db,subject,host,(host,row['instance']),token_id)):
            return {key:False}
        if _legacy_predecessor_pending(db,row):
            return {key:False}
        resource=_current(db,row,read_body=True,service=service)
        if resource is None:
            return {key:False}
        if action=='begin':
            if not row['issued']:
                return {key:False}
            due=max(actions._date(row['due']),actions._now()+timedelta(seconds=120)).isoformat()
            db.execute("UPDATE workspace_media_deliveries SET state='sending',due=? WHERE delivery_id=?",(due,delivery_id))
            return {key:True}
        db.execute('UPDATE workspace_media_deliveries SET issued=1 WHERE delivery_id=?',(delivery_id,))
        return {key:True,'leaseExpiresAt':row['due'],'resource':resource}
