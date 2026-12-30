"""A user-authorized completion notice to the Telegram origin of a confirmed OA read."""
from hashlib import sha256
import time

from agentbridge.workspace.stores import WorkspaceConflictError
from . import conversation_actions as actions, conversation_confirmed_read as confirmed
from . import conversation_context as context, conversation_decisions as decisions
from . import conversation_heads as heads, conversations as conv
from . import conversation_read_groups as groups, conversation_tool_catalog as catalog
from . import workspace_query_delivery as query, workspace_text_delivery as text
from .conversation_controls import enabled
from .endpoint_instances import endpoint_instances
from .session_secrets import SessionSecretError
from .telegram_notification_delivery import MODE


KIND = "oa_notice"
MESSAGE = "本次整理已完成，请在工作台原会话查看。"
_DIGEST = sha256(MESSAGE.encode()).hexdigest()
_READS = confirmed.SOURCES - {"inspect_material"}


def _origin(db, tid, *, pinned):
    """The private question owns the destination, even if another host did the local read."""
    if not enabled("shared-mirror") or not context.can_send(db, tid):
        return
    row = db.execute("""
        SELECT t.*,w.account_id,d.sync_revision,m.generation,b.generation AS binding,u.source,u.token_id,
               u.pair_proof,u.endpoint_hash,p.turn AS pinned
        FROM conversation_turns t JOIN conversations c
          ON c.id=t.conversation AND c.subject=t.subject AND c.epoch=t.epoch
        JOIN workspace_accounts w ON w.user_subject=t.subject AND w.state='active'
        JOIN conversation_directory d ON d.conversation=c.id
        JOIN conversation_members m ON m.conversation=c.id AND m.endpoint=t.endpoint
        JOIN conversation_turn_bindings b ON b.turn=t.id
        JOIN conversation_turn_contexts ctx ON ctx.turn=t.id
        JOIN telegram_notification_consumers u ON u.endpoint_id=t.endpoint AND u.subject=t.subject
          AND u.host=t.host AND u.instance=t.instance AND u.protocol=?
        LEFT JOIN conversation_mirror_settings s ON s.conversation=c.id AND s.instance=t.instance
        LEFT JOIN conversation_mirrors p ON p.turn=t.id
        WHERE t.id=? AND t.channel='telegram' AND t.state='answered' AND d.archived=0
          AND t.ticket>d.sync_after AND COALESCE(s.mode,d.sync) IN ('all','results')
          AND json_extract(ctx.options,'$.receivedPaused') IS NOT 1
          AND (p.turn IS NULL OR (p.mode=? AND p.destination=t.endpoint AND p.generation=m.generation
              AND p.paused=0 AND p.policy=d.sync_revision))""", (MODE, tid, KIND)).fetchone()
    if not row or (pinned and not row["pinned"]):
        return
    subject, eid = row["subject"], row["endpoint"]
    routes = conv.endpoints(db, subject)
    route = routes.get(eid)
    if (not conv._matches(route, row["binding"]) or not heads.access(db, row["conversation"], routes)
            or route["channel"] != "telegram" or route["credential"] != row["token_id"]
            or heads.paused(db, subject, eid)):
        return
    if row["pinned"] and not db.execute("""SELECT 1 FROM workspace_query_destinations
        WHERE question_id=? AND subject=? AND source=? AND host=? AND instance=? AND endpoint_id=?
        AND token_id=? AND pair_proof=? AND endpoint_hash=? AND question_hash IS NULL""",
        (tid, subject, row["source"], row["host"], row["instance"], eid, row["token_id"],
         row["pair_proof"], row["endpoint_hash"])).fetchone():
        return
    return row


def _candidate(db, service, row, action):
    if (not service or row["channel"] != "telegram" or action["turn"] != row["id"]
            or action["kind"] != "confirm" or action["state"] != "waiting"
            or action["expires"] <= time.time()):
        return
    call = db.execute("SELECT name FROM conversation_tool_calls WHERE turn=? AND call_id=?",
                      (row["id"], action["call_id"])).fetchone()
    if not call or call[0] not in _READS:
        return
    origin = _origin(db, row["id"], pinned=False)
    if (not origin or origin["subject"] != row["subject"]
            or not decisions.permitted(db, service, origin, {"audience": "web"})):
        return
    ownership = endpoint_instances(db, origin["subject"])
    pair = query.pair(db, origin["subject"], origin["source"], origin["endpoint"], ownership)
    if (pair and pair[1] == origin["pair_proof"] and pair[0]["_binding_hash"] == origin["endpoint_hash"]
            and query.registered(db, origin["subject"], origin["host"],
                                 (origin["host"], origin["instance"]), origin["token_id"])):
        return origin, ownership


def offer(db, service, row, action):
    return bool(_candidate(db, service, row, action))


def _scope(origin, aid, version):
    return dict(version=1, binding=conv.digest(
        KIND, origin["id"], aid, version, origin["subject"], origin["account_id"],
        origin["conversation"], origin["epoch"], origin["endpoint"], origin["generation"],
        origin["source"], origin["token_id"], origin["pair_proof"], origin["endpoint_hash"],
        origin["sync_revision"]))


def capture(db, service, row, action):
    """Only called on an explicit, authenticated opt-in to this individual confirmation."""
    candidate = _candidate(db, service, row, action)
    if not candidate:
        conv.changed()
    origin, ownership = candidate
    if not origin["pinned"]:
        destination = (origin["endpoint"], origin["host"], origin["token_id"])
        if not query._pin_destination(db, row["id"], row["subject"], origin["source"], [destination], ownership):
            conv.changed()
        db.execute("INSERT INTO conversation_mirrors VALUES(?,?,?,?,?,'',0)",
                   (row["id"], origin["endpoint"], origin["generation"], origin["sync_revision"], KIND))
        # _pin_destination is INSERT OR IGNORE. Never accept a different previous pin.
        if not _origin(db, row["id"], pinned=True):
            conv.changed()
    return _scope(origin, action["action_id"], action["revision"] + 2)


def _authorized(db, service, turn):
    child = db.execute("SELECT * FROM conversation_turns WHERE id=? AND channel='web' AND state='answered'",
                       (turn,)).fetchone()
    if not child:
        return
    # The child can never be a normal mirror source. Only the original verified
    # TG request may authorize this one fixed status through its web decision.
    options = context.options_for(db, child)
    target = options.get("confirmedItem")
    if not target or options["turnLimits"] != {"noFetch": True, "noSend": True}:
        return
    parent = confirmed._parent(db, child, target)
    origin = _origin(db, parent["id"], pinned=True)
    if not origin or not decisions.permitted(db, service, child, {"audience": "web"}):
        return
    if not decisions.permitted(db, service, parent, {"audience": "telegram"}):
        return
    items = {a["action_id"]: a for a in actions.rows(db, origin["id"])}
    frozen = groups.snapshot(db, parent, items[target[0]], at=child["created"])
    group = frozen.get("confirmedItems", [target])
    if (target not in group or options.get("confirmedQuestion") != catalog.digest(parent["prompt"])
            or any(frozen.get(k) != options.get(k) for k in ("confirmedItems", "confirmedSteps", "confirmedIdentity"))):
        return
    opted_in = False
    for aid, version in group:
        a = items[aid]
        if (a["revision"] != version or a["kind"] != "confirm" or a["state"] != "completed"
                or not a["output"] or a["expires"] <= time.time()
                or ([aid, version] != target and confirmed._parent(db, child, [aid, version])["id"] != origin["id"])):
            return
        value = actions._result(service, a)
        if (value["source"] not in _READS or value["expires"] <= time.time()
                or not actions.current_oa_result(db, service, origin, a, value)):
            return
        if value.get("oaNotice") == _scope(origin, aid, version):
            opted_in = True
    if opted_in:
        return origin


def _checked(db, service, turn):
    try:
        return _authorized(db, service, turn)
    except (KeyError, ValueError, TypeError, PermissionError, SessionSecretError, WorkspaceConflictError):
        return None


def completed(db, service, turn):
    """One (original question, local answer, part) ledger key across all opted-in siblings."""
    if origin := _checked(db, service, turn):
        text._record(db, {"question_id": origin["id"]}, turn, KIND, origin["id"], MESSAGE)


def current(db, service, row):
    """No title, result, answer, link or presentation rights travel with this status."""
    if (row["kind"] != KIND or row["source_hash"] != _DIGEST or row["part_hash"] != _DIGEST
            or row["part_index"] != 1 or row["part_count"] != 1
            or row["request_id"] != row["question_id"]):
        return
    origin = _checked(db, service, row["entry_id"])
    if (origin and origin["id"] == row["question_id"] and origin["endpoint"] == row["endpoint_id"]
            and origin["subject"] == row["subject"] and origin["source"] == row["source"]
            and origin["host"] == row["host"] and origin["instance"] == row["instance"]
            and origin["token_id"] == row["token_id"]):
        return MESSAGE
