"""Durable authorization for a watch and its explicitly selected recipients."""
from __future__ import annotations

from hashlib import sha256
import json
import re

from .business_watches import BusinessWatchError


def _hash(data):
    return sha256(json.dumps(data, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def authority(db, owner):
    """The opaque OA login and grant revision on the original history row."""
    row = db.execute("""SELECT s.session_id,s.authority_generation,s.expected_principal_ref,
        s.downstream_principal_ref,g.revision FROM sessions s JOIN user_business_grants g USING(user_subject)
        WHERE s.user_subject=? AND s.system_id='oa' AND s.state='active'
            AND NOT EXISTS (SELECT 1 FROM workspace_accounts w
                WHERE w.user_subject=s.user_subject AND w.state!='active')""", (owner,)).fetchone()
    return _hash(tuple(row)) if row else None


def endpoint_proof(db, owner, eid):
    from .oa_daily_digest import check_digest_telegram_endpoint
    if not db.execute("SELECT 1 FROM sqlite_master WHERE name='mcp_identity_tokens'").fetchone():
        return None
    row = db.execute("""SELECT e.* FROM client_endpoints e
        JOIN mcp_identity_tokens t ON t.token_id=e.token_id AND t.user_subject=e.user_subject
        WHERE e.user_subject=? AND e.endpoint_id=? AND e.state='active' AND t.state='active'
            AND julianday(t.expires_at)>julianday('now')""", (owner, eid)).fetchone()
    if not row:
        return None
    if row["client_type"] == "telegram":
        try:
            return check_digest_telegram_endpoint(db, owner, eid)["_binding_hash"]
        except (PermissionError, ValueError):
            return None
    channel = row["client_type"]
    if row["agent_host"] != "openclaw" or channel not in ("openclaw-weixin", "wechat", "weixin"):
        return None
    sender, route = row["external_subject"], json.loads(row["route_json"])
    if (not sender or not isinstance(route, dict) or route.get("channel") != channel
            or route.get("accountId") != row["account_id"] or route.get("to") not in (sender, channel + ":" + sender)
            or route.get("threadId") or "direct_status" not in json.loads(row["capabilities_json"])
            or not re.fullmatch(r"agent:[^:]+:" + re.escape(channel) + r":(?:direct|dm):" + re.escape(sender),
                                row["conversation_ref"])):
        return None
    return _hash([owner, eid, row["token_id"], row["endpoint_key"], sender, route])


def choice_id(eid, stamp):
    """Opaque open-form guard. A choice never grants permission by itself."""
    return _hash(["watch-recipient", eid, stamp])


def recipients(db, owner, endpoints, choices=None):
    result = {eid: endpoint_proof(db, owner, eid) for eid in endpoints}
    if len(result) != len(endpoints) or not all(result.values()):
        raise BusinessWatchError("WATCH_ENDPOINT_DENIED", "提醒端点已失效，请重新选择本人已绑定的私聊。", status=403)
    if choices is not None and choices != {eid: choice_id(eid, stamp) for eid, stamp in result.items()}:
        raise BusinessWatchError("WATCH_ENDPOINT_CHANGED", "提醒端点已变化，请重新选择并确认。", status=409)
    return result


def changed():
    raise BusinessWatchError("WATCH_AUTHORITY_CHANGED", "关注授权已变化，请重新核对并恢复关注。", status=409)


# Each owner-approved configuration has its own private idempotency receipts.
# Public keys reject NUL in both the service and the store. No keys, routes
# or credentials are added to watch sources, snapshots or public responses.
_PREFIX = "\x00watch-approval-v1:"


def _receipt(db, owner, wid, suffix=""):
    row = db.execute("""SELECT request_hash FROM business_watch_create_requests
        WHERE user_subject=? AND idempotency_key=? AND watch_id=?""",
        (owner, _PREFIX + wid + ":" + suffix, wid)).fetchone()
    return row[0] if row else None


def check_authority(db, owner, wid):
    current = authority(db, owner)
    stamp = _receipt(db, owner, wid)
    if stamp is None:
        # Existing confirmed watches remain usable when the OA and grant
        # ledgers show continuous authority since creation. Never infer a
        # recipient from a legacy endpoint id that can have been rebound.
        legacy = db.execute("""SELECT 1 FROM business_watches w
            JOIN user_business_grants g USING(user_subject) JOIN sessions s USING(user_subject)
            WHERE w.watch_id=? AND w.user_subject=? AND s.system_id='oa'
              AND g.updated_at<=w.created_at AND s.created_at<=w.created_at
              AND NOT EXISTS (SELECT 1 FROM session_events e WHERE e.session_id=s.session_id
                              AND e.event_type='state_changed' AND e.created_at>w.created_at)""",
            (wid, owner)).fetchone()
        if legacy and current:
            return
    if not current or current != stamp:
        changed()


def unavailable(db, owner, wid, endpoints):
    return [eid for eid in endpoints if not (stamp := _receipt(db, owner, wid, eid))
            or stamp != endpoint_proof(db, owner, eid)]


def approve(db, watch, *, new=False, resume=False, selecting=False, expected=None):
    owner, wid = watch["user_subject"], watch["watch_id"]
    proof = authority(db, owner)
    if not proof or (expected and expected[0] != proof):
        changed()
    if not new and not resume:
        check_authority(db, owner, wid)
    current = recipients(db, owner, watch["endpoints"])
    if ((expected and expected[1] != current) or
            (not new and not selecting and any(_receipt(db, owner, wid, eid) != stamp
                                               for eid, stamp in current.items()))):
        raise BusinessWatchError("WATCH_ENDPOINT_CHANGED", "提醒端点已变化，请重新选择并确认。", status=409)
    # The generation changes on each confirmed settings change, never on an
    # ordinary observation. A later A -> B -> A cannot revive the earlier A.
    records = {"": proof, "revision": _hash([wid, watch["version"]]), **current}
    db.executemany("""INSERT OR REPLACE INTO business_watch_create_requests
        (user_subject,idempotency_key,request_hash,watch_id,created_at) VALUES(?,?,?,?,?)""",
        ((owner, _PREFIX + wid + ":" + key, stamp, wid, watch["updated_at"]) for key, stamp in records.items()))


def delivery_generation(db, owner, wid, eid):
    stamp = _receipt(db, owner, wid, eid)
    if not stamp or stamp != endpoint_proof(db, owner, eid):
        return None
    check_authority(db, owner, wid)
    controls = list(map(tuple, db.execute("""SELECT scope,version FROM business_watch_controls WHERE
        scope IN ('global','system') OR (scope='user' AND target=?) ORDER BY scope""", (owner,))))
    return _hash([eid, stamp, _receipt(db, owner, wid, "revision"), controls])


def invalidate_destination(db, owner, eid, *, rebind=False):
    """A pause is prospective. Also retire submitted proofs on identity loss."""
    if not db.execute("SELECT 1 FROM sqlite_master WHERE name='business_watch_create_requests'").fetchone():
        return
    db.execute("""UPDATE notification_outbox SET payload_json=json_set(payload_json,'$.payload.invalidated',1)
        WHERE user_subject=? AND endpoint_id=? AND state IN ('pending','delivering','deferred')
            AND payload_type='task_event' AND json_extract(payload_json,'$.eventType') IN
            ('business_watch.changed','business_watch.completed')""", (owner, eid))
    # Keep previously delivered service-event receipts intact. A pause can
    # never authorize a queued scheduled message on a later resume.
    db.execute("""UPDATE notification_outbox SET payload_json=json_set(payload_json,'$.serviceInvalidated',1),
        state=CASE WHEN state='delivering' THEN state ELSE 'failed' END
        WHERE user_subject=? AND endpoint_id=? AND state IN ('pending','deferred','delivering')
            AND payload_type='timeline_message' AND json_type(payload_json,'$.targetEndpointBinding')='text'""",
        (owner, eid))
    if rebind:
        db.execute("""DELETE FROM business_watch_create_requests WHERE user_subject=?
            AND idempotency_key=?||watch_id||':'||?""", (owner, _PREFIX, eid))
        # These settings bind to the original private route. Re-registering
        # its old credential must not make the original consent current again.
        for table in ("oa_digest_settings", "taihua_log_reminders"):
            if db.execute("SELECT 1 FROM sqlite_master WHERE name=?", (table,)).fetchone():
                db.execute(f"""UPDATE {table} SET telegram_binding='revoked'
                    WHERE user_subject=? AND telegram_endpoint_id=?""", (owner, eid))
