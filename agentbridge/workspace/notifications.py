"""Account service records. Every page and body uses live account authorization.

The original timeline/checks and monotonic watch events serve as the history
index, including on older databases. Reading never creates a chat or outbox row.
"""
from datetime import datetime, timedelta, timezone
from hashlib import sha256
import json
import re

from agentbridge.core import oa_observation_notice, service_events
from agentbridge.core.business_content_identity import principal_binding
from agentbridge.core.business_watch_notifications import _summary
from agentbridge.core.business_watch_service import WATCH_PERMISSION
from agentbridge.core.oa_digest_settings import _workspace_account

LIMIT = 100
WINDOW = timedelta(days=30)
FEEDS = ("digest", "log", "watch")


def _items(db, service, account, start, end, feed=None):
    owner, aid = account["user_subject"], account["account_id"]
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

    # Only authenticated sources that were actually published to this account.
    endpoints = json.dumps([v[0] for v in service_events.web_endpoints(db, owner, aid)])
    limit = -1 if feed else LIMIT + 1
    if feed in (None, "detail", "log") and sessions.get("taihua") and "taihua.work_log.my.read" in permissions:
        for row in db.execute("""
            SELECT t.entry_id,c.checked_at FROM taihua_log_checks c
            JOIN user_timeline t ON t.entry_id=c.timeline_entry_id AND t.user_subject=c.user_subject
            WHERE c.user_subject=? AND t.source_endpoint_id IN (SELECT value FROM json_each(?))
              AND c.checked_at BETWEEN ? AND ? AND c.account_id=? AND c.status='published'
              AND t.entry_type='chat_message' AND t.role='assistant' AND t.dedupe_key='message:taihua-log:'||c.local_date
            ORDER BY c.checked_at DESC,t.entry_id DESC LIMIT ?
        """, (owner, endpoints, since["taihua"], end, aid, limit)):
            yield row[0], {"kind": "log", "at": row[1]}
    if not sessions.get("oa") or "oa.workflow.read" not in permissions:
        return
    if feed in (None, "detail"):
        yield from oa_observation_notice.items(db, owner, aid, sessions["oa"], since["oa"], end)
    if feed in (None, "detail", "digest"):
        # The original publisher predates oa_digest_runs. A trial, private-only
        # delivery or a user message that imitates a schedule is never a source.
        for row in db.execute("""
            SELECT t.entry_id,coalesce(d.published_at,t.created_at) AS published FROM user_timeline t
            LEFT JOIN oa_digest_runs d ON d.user_subject=t.user_subject
                AND d.local_date=json_extract(t.payload_json,'$.oaDailyDigest.localDate')
            WHERE t.user_subject=? AND t.source_endpoint_id IN (SELECT value FROM json_each(?))
              AND published BETWEEN ? AND ? AND (d.user_subject IS NULL OR d.timeline_entry_id=t.entry_id)
              AND t.entry_type='chat_message' AND t.role='assistant'
              AND t.dedupe_key GLOB 'message:oa-daily-digest:scheduled:*'
              AND t.dedupe_key='message:oa-daily-digest:scheduled:'||json_extract(t.payload_json,'$.oaDailyDigest.localDate')
              AND json_type(t.payload_json,'$.oaDailyDigest.trial')='false'
              AND (? OR coalesce(json_extract(t.payload_json,'$.oaDailyDigest.includesWatch'),
                                 instr(t.text,'项关注中，本期记录到'))=0)
            ORDER BY published DESC,t.entry_id DESC LIMIT ?
        """, (owner, endpoints, since["oa"], end, WATCH_PERMISSION in permissions, limit)):
            yield row[0], {"kind": "digest", "at": row[1]}
    if feed not in (None, "detail", "watch") or WATCH_PERMISSION not in permissions:
        return
    # The bell groups by process. In the archive every A -> B -> A is separate.
    for row in db.execute("""
        WITH ranked AS (
            SELECT w.watch_id,w.title,c.event_id,c.created_at,c.event_type,c.sequence,
                row_number() OVER (PARTITION BY w.target_key ORDER BY c.created_at DESC,
                                   c.sequence DESC,c.event_id DESC) AS rank
            FROM business_watches w JOIN business_watch_changes c
              ON w.watch_id=c.watch_id AND w.user_subject=c.user_subject
            WHERE w.user_subject=? AND w.principal_ref=? AND w.system_instance=?
              AND c.created_at BETWEEN ? AND ?
        )
        SELECT * FROM ranked WHERE rank=1 OR ? ORDER BY created_at DESC,sequence DESC,event_id DESC LIMIT ?
    """, (owner, sessions["oa"], service.business_watch.system_instance, since["oa"], end, bool(feed), limit)):
        yield row["event_id"], {"kind": "watch", "at": row["created_at"], "watchId": row["watch_id"],
                                "title": row["title"][:160], "ended": row["event_type"] == "watch.completed"}


def _alerts(db, account):
    # Coalesce consecutive expiry reports, keeping the first event id stable
    # until recovery. Never return raw downstream failure reasons.
    for row in db.execute("""
        SELECT s.system_id,e.event_id,e.created_at,s.state FROM sessions s JOIN session_events e
          ON s.session_id=e.session_id AND s.user_subject=e.user_subject AND s.system_id=e.system_id
        WHERE s.user_subject=? AND s.state IN ('expired','quarantined') AND s.system_id IN ('oa','taihua')
          AND e.new_state=s.state AND coalesce(e.previous_state,'')<>s.state
          AND e.created_at >= (SELECT created_at FROM workspace_accounts WHERE account_id=?)
        ORDER BY e.created_at DESC,e.rowid DESC
    """, (account["user_subject"], account["account_id"])):
        yield tuple(row)
    # An inconclusive connection check preserves the session. The first
    # unresolved event owns the read receipt, even across multiple probes.
    # Operator-only diagnostics must never create a new user notification.
    for system, event, at in db.execute("""
        SELECT s.system_id,e.event_id,e.created_at FROM sessions s
        JOIN workspace_accounts a ON a.user_subject=s.user_subject
        JOIN session_events e ON e.rowid=(
            SELECT x.rowid FROM session_events x
            WHERE x.session_id=s.session_id AND x.user_subject=s.user_subject AND x.system_id=s.system_id
              AND x.event_type='check_deferred' AND x.new_state='active'
              AND (x.source IN ('keepalive','login_reuse','session_status','session_reuse') OR x.source LIKE 'capability:%')
              AND x.created_at>max(a.created_at,coalesce(s.last_verified_at,''),coalesce(s.last_keepalive_at,''),
                  coalesce((SELECT max(r.created_at) FROM session_events r
                           WHERE r.session_id=s.session_id AND r.event_type='session_recovered'),''))
            ORDER BY x.created_at,x.rowid LIMIT 1)
        WHERE s.user_subject=? AND a.account_id=? AND s.system_id IN ('oa','taihua') AND s.state='active'
    """, (account["user_subject"], account["account_id"])):
        yield system, event, at, "deferred"
    # A revoke remains relevant while its permission is absent. Do not include
    # administrator identity, grant names or raw authorization reasons.
    for row in db.execute("""
        SELECT e.event_id,e.created_at,e.before_json,e.after_json,g.permissions_json
        FROM user_business_grant_events e JOIN user_business_grants g USING(user_subject)
        WHERE e.user_subject=? AND e.created_at >= (SELECT created_at FROM workspace_accounts WHERE account_id=?)
        ORDER BY e.revision DESC""", (account["user_subject"], account["account_id"])):
        removed = set(json.loads(row[2])) - set(json.loads(row[3])) - set(json.loads(row[4]))
        for system, permission in (("oa", "oa.workflow.read"), ("taihua", "taihua.work_log.my.read")):
            if permission in removed:
                yield system, system + ":" + row[0], row[1], "access"


def _visibility(db, account):
    subject = account["user_subject"]
    current = [tuple(row) for row in db.execute("""SELECT s.system_id,s.session_id,s.state,
        s.authority_generation,g.revision FROM sessions s LEFT JOIN user_business_grants g USING(user_subject)
        WHERE s.user_subject=? AND system_id IN ('oa','taihua') ORDER BY s.system_id""", (subject,))]
    endpoints = [r[0] for r in service_events.web_endpoints(db, subject, account["account_id"])]
    return sha256(json.dumps([current, endpoints]).encode()).hexdigest()


def _page(db, service, account, now, *, feed=None, before=None, detail=None):
    aid = account["account_id"]
    start = "" if feed or detail else (now - WINDOW).isoformat()
    items, sources, alerts = [], {}, {}
    if not feed:
        for system, source, at, reason in _alerts(db, account):
            alerts.setdefault((system, reason), {"kind": "system", "at": at, "system": system,
                                        "reason": reason, "detail": True,
                                        "id": service_events.notice_id(aid, "system", source)})
    found = before is None
    for source, item in _items(db, service, account, start, now.isoformat(), feed or ("detail" if detail else None)):
        key = service_events.notice_id(aid, item["kind"], source)
        if not found:
            found = key == before
            continue
        if detail and key != detail:
            continue
        items.append({**item, "id": key, "detail": True})
        sources[key] = source
        if detail or (feed and len(items) > LIMIT):
            break
    if not found:
        raise ValueError("通知列表已更新，请重新打开。")
    if not feed:
        items.sort(key=lambda item: (item["at"], item["id"]), reverse=True)
    page = {"accountId": aid, "items": items[:LIMIT], "hasMore": len(items) > LIMIT}
    if alerts:
        page["alerts"] = list(alerts.values())
    return page, sources


def _body(db, service, account, item, source):
    subject = account["user_subject"]
    if item["kind"] == "observation":
        return oa_observation_notice.body(item["title"], source), []
    if item["kind"] == "system":
        label = "OA" if item["system"] == "oa" else "泰华"
        if item["reason"] == "access":
            return f"{label} 的读取权限已变更，相关通知暂不可查看。请联系管理员核对权限。", []
        if item["reason"] == "deferred":
            return f"{label} 暂时无法核验连接，原登录状态已保留。请稍后再检查登录状态。", []
        if item["reason"] == "quarantined":
            return f"{label} 的登录身份无法核对，相关通知暂不可查看。请检查账号绑定。", []
        return f"{label} 登录已失效。请检查当前账号并重新登录。", []
    if item["kind"] == "watch":
        event = db.execute("""SELECT diff_json,change_types_json,observed_at,w.rules_json
            FROM business_watch_changes c JOIN business_watches w USING(user_subject,watch_id)
            WHERE c.event_id=? AND c.user_subject=? AND c.watch_id=?""", (source, subject, item["watchId"])).fetchone()
        rules = [rule for rule in json.loads(event[1]) if rule in json.loads(event[3])]
        if not rules:
            return "关注规则已变化，请查看最新关注状态。", []
        return _summary(item, {"diff": json.loads(event[0]), "observed_at": event[2]}, rules), []
    row = db.execute("""SELECT t.text,e.body_hash FROM user_timeline t
        LEFT JOIN service_events e ON e.entry=t.entry_id
        WHERE t.entry_id=? AND t.user_subject=?""", (source, subject)).fetchone()
    if not row or not row[0] or (row[1] and row[1] != service_events.body_hash(row[0])):
        raise ValueError("通知原文暂不可用。")
    numbers = service_events.visible_numbers(service, db, subject, account["account_id"],
                                             item["id"], source, row[0]) if item["kind"] == "digest" else []
    return row[0], numbers


def _valid(key):
    return isinstance(key, str) and re.fullmatch("[a-f0-9]{64}", key)


def inbox(app, account, *, mark=False, body=None, feed=None, detail=None, before=None):
    if mark:
        if (not isinstance(body, dict) or set(body) not in ({"ids"}, {"ids", "feed"})
                or not isinstance(body.get("ids"), list) or not 1 <= len(body["ids"]) <= LIMIT
                or any(not _valid(i) for i in body["ids"])
                or ("feed" in body and (body["feed"] not in FEEDS or len(body["ids"]) != 1))):
            raise ValueError("请选择当前通知列表中的消息。")
        if "feed" in body:
            feed, detail = body["feed"], body["ids"][0]
    if ((feed is not None and feed not in FEEDS)
            or (detail is not None and not _valid(detail))
            or (before is not None and (not feed or detail or not _valid(before)))):
        raise ValueError("请选择有效的通知。")
    with app.store._connect() as db:
        db.execute("BEGIN IMMEDIATE" if mark else "BEGIN")
        _workspace_account(db, account)
        now, aid = datetime.now(timezone.utc), account["account_id"]
        page, sources = _page(db, app.service, account, now, feed=feed, before=before, detail=detail)
        visible = page["items"] + page.get("alerts", [])
        if mark:
            ids = set(body["ids"])
            if not ids.issubset({item["id"] for item in visible}):
                raise ValueError("通知已变化，请刷新后重试。")
            db.executemany("""INSERT INTO workspace_notification_reads(account_id,notice_id,read_at)
                            VALUES (?,?,?) ON CONFLICT(account_id,notice_id) DO NOTHING""",
                           [(aid, key, now.isoformat()) for key in ids])
            if feed:
                page, _ = _page(db, app.service, account, now)
                visible = page["items"] + page.get("alerts", [])
        seen = {r[0] for r in db.execute("""
            SELECT notice_id FROM workspace_notification_reads
            WHERE account_id=? AND notice_id IN (SELECT value FROM json_each(?))
        """, (aid, json.dumps([item["id"] for item in visible])))}
        for item in visible:
            item["read"] = item["id"] in seen
        page["visibility"] = _visibility(db, account)
        if detail and not mark:
            target = next((i for i in visible if i["id"] == detail), None)
            if not target:
                raise ValueError("通知已不可用，请重新打开通知列表。")
            text, numbers = _body(db, app.service, account, target, sources.get(detail))
            return {"accountId": aid, "item": {**target, "text": text, "numbers": numbers},
                    "visibility": page["visibility"]}
        return page
