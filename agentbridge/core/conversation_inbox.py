"""Locate verified business receipts without transferring an unrelated conversation."""

import json
import time
from datetime import datetime, timedelta, timezone
from . import actionable_results as actions

from . import conversation_context as context, conversations as conv
from . import conversation_mirrors as mirrors, conversation_pending as pending
from .conversation_controls import enabled
from .conversation_oa_selection import scope_request, selection


def _delivered(db, service, subject, routes, eid, incoming, *, reply=None, before=None, kind="list"):
    from .conversation_decisions import permitted

    if not service or not enabled("presentation-use") or not enabled("task-actions"):
        return
    for row in db.execute(
        """SELECT t.*,l.task_id AS task,p.operation,p.source_hash,p.code,b.kind,
                  x.code AS candidate,x.consumed,d.reply_hash,g.messages,g.generation,g.version,g.surface,g.presented,g.answer_hash
        FROM conversation_delivery_groups g JOIN conversation_turns t ON t.id=g.turn
        JOIN conversation_task_turns l ON l.turn=t.id
        JOIN conversation_business_tasks b ON b.task_id=l.task_id AND b.subject=t.subject
             AND b.conversation=t.conversation AND b.epoch=t.epoch
        LEFT JOIN conversation_pending p ON p.turn=t.id AND p.task=l.task_id AND p.profile='query'
        LEFT JOIN conversation_candidates x ON x.turn=t.id AND x.source=l.task_id
        JOIN conversation_decisions d ON d.turn=t.id
        JOIN conversations c ON c.id=t.conversation AND c.subject=t.subject AND c.epoch=t.epoch
        JOIN conversation_directory f ON f.conversation=c.id AND f.archived=0
        JOIN conversation_members m ON m.conversation=c.id AND m.endpoint=g.surface AND m.generation=g.generation
        WHERE g.surface=? AND t.subject=? AND t.state='answered' AND (? IS NULL OR g.presented<=?)
        AND CASE ? WHEN 'list' THEN p.task IS NOT NULL
                   WHEN 'candidate' THEN x.code IS NOT NULL AND x.consumed IS NULL
                   WHEN 'active' THEN b.kind IN ('single','batch','fill','controlled')
                   ELSE b.kind IN ('query','single','batch','fill','login','controlled') END
        AND (? IS NULL OR EXISTS(SELECT 1 FROM conversation_presentations a
            WHERE a.turn=t.id AND a.surface=g.surface AND a.message_id=?))
        ORDER BY g.presented DESC""",
        (eid, subject, before, before, kind, reply, reply),
    ):
        if (kind == "active" and reply is None and row["channel"] == "telegram"
                and row["cursor_revision"] != conv.cursor(db, subject, eid)["revision"]):
            continue
        if kind == "active" and not db.execute(
            """SELECT 1 FROM agent_tasks WHERE task_id=? AND user_subject=?
               AND status IN ('active','waiting_user')""", (row["task"], subject),
        ).fetchone():
            continue
        if row["channel"] == "web" and (not enabled("shared-mirror") or not mirrors._source(db, row["id"])):
            continue
        if not conv.available(db, row["conversation"], routes):
            continue
        if incoming is None:
            # A different bot has its own message sequence. Only use the
            # complete receipt as a navigation hint, never as a selection.
            if not before or reply or kind != "list" or not context.presentation._verified(
                    db, row, row, row["generation"]):
                continue
            version = row["version"]
        else:
            version = context.presentation._eligible(
                db, row, eid, row["generation"], incoming, before or 0, reply
            )
        if (
            not version
            or version != row["version"]
            or version != context._version(db, row, row["task"])
            or not permitted(db, service, row, {"audience": "telegram"})
        ):
            continue
        yield row


def _open_rows(db, service, row, workflow=None, numbers=None):
    items = pending._rows(db, row, fresh=False)
    visible = pending._visible(row, items)
    if workflow:
        visible &= pending.matching_numbers(db, service, row, items, workflow)
    if numbers:
        visible &= set(numbers)
    prior = actions._source_preparations(db, row["subject"], row["task"], row["operation"])
    return any(
        prior.get(actions._target_key(row["operation"], items[n - 1]), {}).get("state")
        not in {"canceled", "succeeded", "verified_complete"}
        for n in visible
    )


def _lists(db, service, subject, routes, eid, incoming, *, before, workflow):
    for row in _delivered(db, service, subject, routes, eid, incoming, before=before):
        try:
            if not _open_rows(db, service, row, workflow):
                continue
            pending._rows(db, row, fresh=True)
            fresh = True
        except actions.ActionableResultError as exc:
            if exc.code != "ACTION_SOURCE_EXPIRED":
                continue
            fresh = False
        except (ValueError, PermissionError):
            continue
        yield row, fresh


_BOT_NAMES = {"pi": "Pi", "openclaw": "OpenClaw", "nanobot": "NanoBot"}


def other_bots(db, service, row, routes, before, workflow):
    """Only name a source the receiving endpoint can also access."""
    hints = {}
    for eid, route in routes.items():
        if (eid == row["endpoint"] or route["channel"] != "telegram"
                or route["hostType"] not in _BOT_NAMES):
            continue
        cursor = conv.cursor(db, row["subject"], eid)
        if cursor["revision"] and not cursor["active"]:
            continue
        for source in _delivered(db, service, row["subject"], routes, eid, None, before=before):
            cid = source["conversation"]
            if (source["ticket"] >= row["ticket"] or row["endpoint"] not in conv.members(db, cid)
                    or source["presented"] >= before or source["host"] != route["hostType"]):
                continue
            if db.execute("""SELECT 1 FROM conversation_pending p JOIN conversation_turns t ON t.id=p.turn
                    WHERE p.subject=? AND p.conversation=? AND p.epoch=? AND p.profile='query'
                    AND t.ticket>? AND t.state='answered'""",
                    (row["subject"], cid, source["epoch"], source["ticket"])).fetchone():
                continue
            try:
                if not _open_rows(db, service, source, workflow):
                    continue
            except (ValueError, PermissionError):
                continue
            hints.setdefault(source["host"], source["created"])
            break
    return hints


def origin_notice(hints):
    zone = timezone(timedelta(hours=8))
    labels = ["{}（{}）".format(_BOT_NAMES[host], datetime.fromtimestamp(stamp, zone).strftime("%m-%d %H:%M"))
              for host, stamp in sorted(hints.items(), key=lambda x: -x[1]) if host in _BOT_NAMES]
    return ("在" + "、".join(labels) + "找到了待办清单。请到对应的电报私聊回复原清单，"
            "或在这里发送「查询我的 OA 待办」，按新清单选择。本次未办理。")


def _busy(db, subject, eid, cid, exclude):
    return db.execute(
        """SELECT 1 FROM conversation_turns WHERE subject=? AND id!=?
        AND (endpoint=? OR conversation=?) AND state IN ('queued','running') AND deadline>?
        LIMIT 1""",
        (subject, exclude, eid, cid, time.time()),
    ).fetchone()


def quoted(db, service, subject, routes, eid, status, message_id, data):
    target = data.get("replyTo")
    if not target or data.get("kind") != "text" or (not status["active"] and status["revision"]):
        return
    result = next(_delivered(db, service, subject, routes, eid, message_id, reply=target, kind="quote"), None)
    if not result:
        return
    cid = result["conversation"]
    if cid == status["active"] or _busy(db, subject, eid, cid, ""):
        return
    return cid


def bind(db, turn, origin):
    # Only an authenticated inbound turn may borrow another conversation.
    db.execute("""UPDATE conversation_turn_contexts SET options=json_set(options,'$.businessFrom',?)
                  WHERE turn=? AND selection='reply'""", (origin, turn))


def bound(db, row, pointer):
    if row["channel"] != "telegram" or not pointer["active"] or pointer["revision"] != row["cursor_revision"]:
        return False
    return bool(db.execute(
        """SELECT 1 FROM conversation_turn_contexts t
           JOIN conversation_members m ON m.conversation=? AND m.endpoint=?
           JOIN conversation_directory d ON d.conversation=m.conversation AND d.archived=0
           WHERE t.turn=? AND t.selection='reply' AND json_extract(t.options,'$.businessFrom')=?
           AND json_extract(t.options,'$.paired')=m.generation""",
        (row["conversation"], row["endpoint"], row["id"], pointer["active"]),
    ).fetchone())


def _kind(prompt):
    if choice := selection(prompt):
        if choice.code or choice.recent or not choice.numbers:
            return None, None
        return ("candidate" if choice.candidate else "list"), None
    if scope := scope_request(prompt):
        return ("list", scope.workflow) if scope.workflow else (None, None)
    from .conversation_followups import parse, Clarify
    try:
        action = parse(prompt)
    except Clarify:
        return None, None
    if action and not action.code and action.action in ("继续", "续办", "查看", "材料", "拟写"):
        return "active", action.family
    return None, None


def _local_match(db, service, row, workflow):
    for source in db.execute(
        """SELECT p.*,t.answer,d.reply_hash FROM conversation_pending p
           JOIN conversation_turns t ON p.turn=t.id JOIN conversation_decisions d ON d.turn=t.id
           WHERE p.subject=? AND p.conversation=? AND p.epoch=? AND p.profile='query' AND t.state='answered'
           AND t.ticket IN (SELECT json_extract(value,'$[0]') FROM conversation_turn_contexts c,
                            json_each(c.sources) WHERE c.turn=?)""",
        (row["subject"], row["conversation"], row["epoch"], row["id"]),
    ):
        try:
            if not pending.permitted(service, db, row["subject"], source["task"]):
                continue
            pending._rows(db, source, fresh=True)
            if _open_rows(db, service, source, workflow):
                return True
        except (ValueError, PermissionError):
            continue
    return False


def _has_open_local(db, service, row, kind, family):
    if kind == "list":
        for source in db.execute(
            """SELECT p.*,t.answer,d.reply_hash FROM conversation_pending p
               JOIN conversation_turns t ON p.turn=t.id JOIN conversation_decisions d ON d.turn=t.id
               WHERE p.subject=? AND p.conversation=? AND p.epoch=? AND p.profile='query'
               AND p.operation IS NOT NULL AND t.state='answered'
               AND t.ticket IN (SELECT json_extract(value,'$[0]') FROM conversation_turn_contexts c,
                                json_each(c.sources) WHERE c.turn=?)""",
            (row["subject"], row["conversation"], row["epoch"], row["id"]),
        ):
            try:
                if not pending.permitted(service, db, row["subject"], source["task"]):
                    continue
                if _open_rows(db, service, source, family):
                    return True
            except (actions.ActionableResultError, ValueError, PermissionError):
                continue
        return False
    if kind == "candidate":
        return bool(db.execute(
            """SELECT 1 FROM conversation_candidates x JOIN conversation_turns t ON x.turn=t.id
               WHERE x.subject=? AND x.conversation=? AND x.epoch=? AND x.consumed IS NULL
               AND t.state='answered'
               AND t.ticket IN (SELECT json_extract(value,'$[0]') FROM conversation_turn_contexts c,
                                json_each(c.sources) WHERE c.turn=?) LIMIT 1""",
            (row["subject"], row["conversation"], row["epoch"], row["id"]),
        ).fetchone())
    return bool(db.execute(
        """SELECT 1 FROM conversation_business_tasks b
           JOIN agent_tasks a ON a.task_id=b.task_id AND a.user_subject=b.subject
           JOIN conversation_task_turns l ON l.task_id=b.task_id
           JOIN conversation_turns t ON t.id=l.turn
           WHERE b.subject=? AND b.conversation=? AND b.epoch=?
           AND b.kind IN ('single','batch','fill','controlled')
           AND a.status IN ('active','waiting_user')
           AND (? IS NULL OR (?='log' AND b.kind='fill') OR (?!='log' AND b.kind IN ('single','batch')))
           AND t.ticket IN (SELECT json_extract(value,'$[0]') FROM conversation_turn_contexts c,
                            json_each(c.sources) WHERE c.turn=?) LIMIT 1""",
        (row["subject"], row["conversation"], row["epoch"], family, family, family, row["id"]),
    ).fetchone())


def locate(db, service, row, prompt):
    """A receive contains a hash only. Decide once on open, before claiming any work."""
    kind, family = _kind(prompt)
    if not kind:
        return row
    entry = db.execute(
        "SELECT selection,options FROM conversation_turn_contexts WHERE turn=?", (row["id"],)
    ).fetchone()
    if not entry or entry["selection"] not in (None, "incomplete"):
        return row
    opts = json.loads(entry["options"])
    incoming = opts.get("inbound")
    if (not incoming or any(opts.get(k) for k in ("awaitingPick", "priorPick", "menuParent"))
            or opts.get("taskGate", [0, "open"])[1] not in ("open", "bound")):
        return row
    subject, eid = row["subject"], row["endpoint"]
    routes = conv.endpoints(db, subject)
    before = row["created"]
    from . import conversation_heads
    if conversation_heads.enabled(db, subject):
        # The authenticated head has already chosen a conversation. Its
        # frozen context contains eligible receipts from all member routes.
        # Never relocate implicit instructions to another conversation.
        newest = next(_delivered(db, service, subject, routes, eid, incoming,
                                 before=min(before, opts["presentedBefore"]), kind=kind), None)
        if newest and newest["conversation"] != row["conversation"]:
            conflict = newest["presented"] >= conv.cursor(db, subject, eid)["changed"]
            if not conflict and _has_open_local(db, service, row, kind, family):
                if kind == "list":
                    try:
                        conflict = _open_rows(db, service, newest, family)
                    except (actions.ActionableResultError, ValueError, PermissionError):
                        conflict = False
                else:
                    conflict = True
            if conflict:
                db.execute("""UPDATE conversation_turn_contexts SET options=json_set(options,'$.listConflict',?)
                           WHERE turn=?""", (kind, row["id"]))
        return row
    if kind == "list":
        # Explicit references to this view outrank older deliveries in other
        # conversations. The local resolver still checks competing lists.
        if (family and any(word in prompt for word in ("上面", "这份", "刚才", "刚刚", "最近", "最新"))
                and _local_match(db, service, row, family)):
            return row
        lists = list(_lists(db, service, subject, routes, eid, incoming, before=before, workflow=family))
        if not any(fresh for _, fresh in lists) and not _local_match(db, service, row, family):
            hints = other_bots(db, service, row, routes, min(before, opts["presentedBefore"]), family)
            if hints:
                db.execute("""UPDATE conversation_turn_contexts SET options=json_set(options,'$.businessOrigins',json(?))
                              WHERE turn=?""", (json.dumps(hints), row["id"]))
                return row
    else:
        # One current delivery per active task. A consumed preview is never a new instruction.
        unique = {}
        for item in _delivered(db, service, subject, routes, eid, incoming, before=before, kind=kind):
            if kind == "active" and family and family != ("log" if item["kind"] == "fill" else "oa"):
                continue
            unique.setdefault(item["task"] if kind == "active" else item["id"], item)
        lists = [(item, True) for item in unique.values()]
    if not lists or all(x["conversation"] == row["conversation"] for x, _ in lists):
        return row
    eligible = [x for x, fresh in lists if fresh] or [x for x, _ in lists]
    if len(eligible) == 1 and eligible[0]["conversation"] == row["conversation"]:
        return row

    # Never carry a web draft, task gate or a guessed number across two valid lists.
    def clarify():
        db.execute(
            """UPDATE conversation_turn_contexts SET options=json_set(options,'$.listConflict',?)
            WHERE turn=?""",
            (kind, row["id"]),
        )
        return row

    if kind == "active" and any(item["conversation"] == row["conversation"] for item in eligible):
        return row
    if len(eligible) != 1:
        return clarify()
    source = eligible[0]
    cid = source["conversation"]
    if (
        source["ticket"] >= row["ticket"]
        or _busy(db, subject, eid, cid, row["id"])
        or db.execute(
            """SELECT 1 FROM conversation_turns WHERE subject=? AND ticket>?
                AND (endpoint=? OR conversation=?)""",
            (subject, row["ticket"], eid, cid),
        ).fetchone()
        or db.execute(
            """SELECT 1 FROM conversation_pending p JOIN conversation_turns t ON t.id=p.turn
                WHERE p.subject=? AND t.conversation=? AND t.epoch=? AND p.profile='query'
                AND t.ticket>? AND t.state='answered'""",
            (subject, cid, source["epoch"], source["ticket"]),
        ).fetchone()
    ):
        return clarify()
    # Do not route a digit to a different conversation when a current web list is also fresh.
    if kind == "list" and family and _local_match(db, service, row, family):
        return clarify()
    if kind == "list" and not family and db.execute(
        """SELECT 1 FROM conversation_pending p JOIN operations o ON p.operation=o.operation_id
        JOIN conversation_turns t ON p.turn=t.id WHERE p.subject=? AND p.conversation=? AND p.epoch=?
        AND p.profile='query' AND t.state='answered' AND julianday(o.finished_at)>julianday(?)
        AND t.ticket IN (SELECT json_extract(value,'$[0]') FROM conversation_turn_contexts c,
                         json_each(c.sources) WHERE c.turn=?)""",
        (
            subject,
            row["conversation"],
            row["epoch"],
            (actions._now() - timedelta(seconds=actions.SOURCE_TTL_SECONDS)).isoformat(),
            row["id"],
        ),
    ).fetchone():
        return clarify()
    # Rebind just this still-empty queue slot. Rebuild all context from the destination.
    db.execute(
        """UPDATE conversation_turns SET conversation=?,epoch=? WHERE id=?""",
        (cid, source["epoch"], row["id"]),
    )
    db.execute("DELETE FROM conversation_turn_contexts WHERE turn=?", (row["id"],))
    context.capture(
        db,
        row["id"],
        routes[eid],
        incoming=dict(
            requestKey=row["request_key"],
            receivedAt=opts["presentedBefore"],
            replyTo=json.loads(source["messages"])[-1],
        ),
    )
    bind(db, row["id"], row["conversation"])
    return db.execute("SELECT * FROM conversation_turns WHERE id=?", (row["id"],)).fetchone()


def web_origins(db, service, row, routes):
    """Offer navigation only. A different page never inherits a signed selection."""
    from .conversation_decisions import permitted

    if not service or not enabled("presentation-use") or not enabled("task-actions"):
        return
    kind, family = _kind(row["prompt"])
    if not kind or not db.execute(
        """SELECT 1 FROM conversation_turn_contexts WHERE turn=?
           AND (selection IS NULL OR (selection='unavailable_view' AND sources='[]' AND selected IS NULL))
           AND json_extract(options,'$.decision.reason') IN
               ('pending_unavailable','pending_unseen','task_unavailable','task_receipt')
           AND json_extract(options,'$.decision.onlyCurrent')=0""", (row["id"],)
    ).fetchone():
        return
    found = {}
    for source in db.execute(
        """SELECT t.*,l.task_id AS task,b.kind,g.version,p.source_hash,p.operation,p.code,d.reply_hash
           FROM conversation_turns t JOIN conversation_presentations g ON g.turn=t.id AND g.surface='web'
           JOIN conversation_members m ON m.conversation=t.conversation AND m.endpoint=?
           JOIN conversations c ON c.id=t.conversation AND c.epoch=t.epoch AND c.subject=t.subject
           JOIN conversation_directory f ON f.conversation=c.id AND f.archived=0
           JOIN conversation_task_turns l ON l.turn=t.id JOIN conversation_decisions d ON d.turn=t.id
           JOIN conversation_business_tasks b ON b.task_id=l.task_id AND b.subject=t.subject
           LEFT JOIN conversation_pending p ON p.turn=t.id AND p.task=l.task_id AND p.profile='query'
           LEFT JOIN conversation_candidates x ON x.turn=t.id AND x.source=l.task_id
           WHERE t.subject=? AND t.conversation!=? AND t.state='answered' AND g.presented<?
           AND CASE ? WHEN 'list' THEN p.task IS NOT NULL
                      WHEN 'candidate' THEN x.code IS NOT NULL AND x.consumed IS NULL
                      ELSE b.kind IN ('single','batch','fill') END
           ORDER BY g.presented DESC""",
        (row["endpoint"], row["subject"], row["conversation"], row["created"], kind),
    ):
        cid = source["conversation"]
        if (cid in found or not conv.available(db, cid, routes)
                or not permitted(db, service, source, {"audience": "web"})
                or source["version"] != context._version(db, source, source["task"])):
            continue
        if kind == "list":
            try:
                numbers = None if family else selection(row["prompt"]).numbers
                if not _open_rows(db, service, source, family, numbers):
                    continue
            except (ValueError, PermissionError):
                continue
        if kind == "active":
            if family and family != ("log" if source["kind"] == "fill" else "oa"):
                continue
            if not db.execute(
                "SELECT 1 FROM agent_tasks WHERE task_id=? AND user_subject=? AND status IN ('active','waiting_user')",
                (source["task"], row["subject"]),
            ).fetchone():
                continue
        found[cid] = source["created"]
        if len(found) == 5:
            break
    return [{"id": cid, "created": when} for cid, when in found.items()]
