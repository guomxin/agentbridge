"""Account-wide inbox of existing publications, independent of the selected host.

Only metadata and read receipts live here. No business request, agent dispatch,
Telegram notification or OA read acknowledgement is made by this module.
"""
from datetime import datetime, timedelta, timezone
from hashlib import sha256
import json

from agentbridge.core.business_content_identity import principal_binding
from agentbridge.core.business_watch_service import WATCH_PERMISSION
from agentbridge.core.oa_digest_settings import _workspace_account

LIMIT = 100
WINDOW = timedelta(days=30)


def _items(db, service, account, start, end):
    owner = account["user_subject"]
    grant = db.execute("SELECT permissions_json FROM user_business_grants WHERE user_subject=?", (owner,)).fetchone()
    permissions = set(json.loads(grant[0])) if grant else set()
    sessions, since = {}, {}
    for r in db.execute("""
        SELECT system_id,expected_principal_ref,downstream_principal_ref,s.created_at,
               (SELECT max(e.created_at) FROM session_events e
                 WHERE e.session_id=s.session_id AND e.source='admin_rebind') AS rebound
        FROM sessions s WHERE user_subject=? AND state='active' AND system_id IN ('oa','taihua')
    """, (owner,)):
        sessions[r["system_id"]] = principal_binding(dict(r))
        since[r["system_id"]] = max(start, r["created_at"], r["rebound"] or "")

    # Require a real publication to this web account. A Telegram-only run,
    # a test digest or an ordinary chat that mimics a reminder is not one.
    params = owner, account["endpoint_id"]
    if sessions.get("taihua") and "taihua.work_log.my.read" in permissions:
        for row in db.execute("""
            SELECT t.entry_id, c.checked_at FROM taihua_log_checks c
            JOIN user_timeline t ON t.entry_id=c.timeline_entry_id AND t.user_subject=c.user_subject
            WHERE c.user_subject=? AND t.source_endpoint_id=? AND c.checked_at BETWEEN ? AND ?
              AND c.account_id=? AND c.status='published' AND t.role='assistant'
        """, (*params, since["taihua"], end, account["account_id"])):
            yield row[0], {"kind": "log", "at": row[1]}
    if not sessions.get("oa") or "oa.workflow.read" not in permissions:
        return
    # Both the original OA publisher and the self-service scheduler use
    # the reserved day key. Original publications predate oa_digest_runs.
    for row in db.execute("""
        SELECT t.entry_id,t.created_at FROM user_timeline t
        WHERE t.user_subject=? AND t.source_endpoint_id=? AND t.created_at BETWEEN ? AND ?
          AND t.entry_type='chat_message' AND t.role='assistant'
          AND t.dedupe_key GLOB 'message:oa-daily-digest:scheduled:*'
          AND t.dedupe_key='message:oa-daily-digest:scheduled:' || json_extract(t.payload_json,'$.oaDailyDigest.localDate')
          AND json_type(t.payload_json,'$.oaDailyDigest.trial')='false'
        ORDER BY t.created_at DESC,t.entry_id DESC LIMIT ?
    """, (*params, since["oa"], end, LIMIT+1)):
        yield row[0], {"kind": "digest", "at": row[1]}
    if WATCH_PERMISSION not in permissions:
        return
    # As in Today, collapse changes per process. A new event has its own
    # receipt, even if the title, node and business state are unchanged.
    for row in db.execute("""
        WITH ranked AS (
            SELECT w.watch_id,w.title,c.event_id,c.created_at,c.event_type,
                row_number() OVER (PARTITION BY w.target_key ORDER BY c.created_at DESC,
                                   c.sequence DESC,c.event_id DESC) AS rank
            FROM business_watches w JOIN business_watch_changes c
              ON w.watch_id=c.watch_id AND w.user_subject=c.user_subject
            WHERE w.user_subject=? AND w.principal_ref=? AND w.system_instance=?
              AND c.created_at BETWEEN ? AND ?
        )
        SELECT * FROM ranked WHERE rank=1 ORDER BY created_at DESC,event_id DESC LIMIT ?
    """, (owner, sessions["oa"], service.business_watch.system_instance, start, end, LIMIT+1)):
        yield row["event_id"], {"kind": "watch", "at": row["created_at"], "watchId": row["watch_id"],
                                "title": row["title"][:160], "ended": row["event_type"] == "watch.completed"}


def inbox(app, account, *, mark=False, body=None):
    if mark:
        if (not isinstance(body, dict) or set(body) != {"ids"} or not isinstance(body["ids"], list)
                or not 1 <= len(body["ids"]) <= LIMIT
                or any(not isinstance(i, str) or len(i) != 64 for i in body["ids"])):
            raise ValueError("请选择当前通知列表中的消息。")
    with app.store._connect() as db:
        db.execute("BEGIN IMMEDIATE" if mark else "BEGIN")
        _workspace_account(db, account)
        now = datetime.now(timezone.utc)
        start, end = (now - WINDOW).isoformat(), now.isoformat()
        aid = account["account_id"]
        items = []
        for source, item in _items(db, app.service, account, start, end):
            item["id"] = sha256(json.dumps([aid, item["kind"], source]).encode()).hexdigest()
            items.append(item)
        items.sort(key=lambda item: (item["at"], item["id"]), reverse=True)
        visible = items[:LIMIT]
        if mark:
            # Never advance a watermark past unread messages received while
            # the dialog was open. Reject stale and foreign IDs atomically.
            ids = set(body["ids"])
            if not ids.issubset({item["id"] for item in visible}):
                raise ValueError("通知已变化，请刷新后重试。")
            db.executemany("""INSERT INTO workspace_notification_reads(account_id,notice_id,read_at)
                            VALUES (?,?,?) ON CONFLICT(account_id,notice_id) DO NOTHING""",
                           [(aid, key, end) for key in ids])
            db.execute("DELETE FROM workspace_notification_reads WHERE account_id=? AND read_at<?", (aid, start))
        seen = {r[0] for r in db.execute("""
            SELECT notice_id FROM workspace_notification_reads
            WHERE account_id=? AND notice_id IN (SELECT value FROM json_each(?))
        """, (aid, json.dumps([item["id"] for item in visible])))}
        for item in visible:
            item["read"] = item["id"] in seen
        return {"accountId": aid, "items": visible, "hasMore": len(items) > LIMIT}
