"""Route only authenticated, completely delivered OA lists in one private chat."""

import json
import time
from datetime import timedelta
from . import actionable_results as actions

from . import conversation_context as context, conversations as conv
from . import conversation_mirrors as mirrors, conversation_pending as pending
from .conversation_controls import enabled
from .conversation_oa_selection import selection


def _lists(db, service, subject, routes, eid, incoming, *, reply=None, before=None):
    from .conversation_decisions import permitted

    if not service or not enabled("presentation-use") or not enabled("task-actions"):
        return
    for row in db.execute(
        """SELECT t.*,p.task,p.operation,p.source_hash,d.reply_hash,g.messages,g.generation,g.version
        FROM conversation_delivery_groups g JOIN conversation_turns t ON t.id=g.turn
        JOIN conversation_pending p ON p.turn=t.id AND p.subject=t.subject AND p.profile='query'
        JOIN conversation_task_turns l ON l.turn=t.id AND l.task_id=p.task
        JOIN conversation_decisions d ON d.turn=t.id
        JOIN conversations c ON c.id=t.conversation AND c.subject=t.subject AND c.epoch=t.epoch
        JOIN conversation_directory f ON f.conversation=c.id AND f.archived=0
        JOIN conversation_members m ON m.conversation=c.id AND m.endpoint=g.surface AND m.generation=g.generation
        WHERE g.surface=? AND t.subject=? AND t.state='answered' AND (? IS NULL OR g.presented<=?)
        AND (? IS NULL OR EXISTS(SELECT 1 FROM conversation_presentations a
            WHERE a.turn=t.id AND a.surface=g.surface AND a.message_id=?))
        ORDER BY g.presented DESC""",
        (eid, subject, before, before, reply, reply),
    ):
        if row["channel"] == "web" and (not enabled("shared-mirror") or not mirrors._source(db, row["id"])):
            continue
        if not conv.available(db, row["conversation"], routes):
            continue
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
        try:
            items = pending._rows(db, row, fresh=False)
            visible = pending._visible(row, items)
            if not visible:
                continue
            if reply is None:
                # A closed list cannot compete with a new selection. Quoting it
                # explicitly still resolves to the original task and receipt.
                prior = actions._source_preparations(db, subject, row["task"], row["operation"])
                if all(
                    prior.get(actions._target_key(row["operation"], items[n - 1]), {}).get("state")
                    in {"canceled", "succeeded", "verified_complete"}
                    for n in visible
                ):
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
    result = next(_lists(db, service, subject, routes, eid, message_id, reply=target), None)
    if not result:
        return
    cid = result[0]["conversation"]
    if cid == status["active"] or _busy(db, subject, eid, cid, ""):
        return
    # This is a user reply, never a cursor change from an unsolicited delivery.
    conv.point(db, subject, eid, cid, message_id)
    return cid


def numbered(db, service, row, prompt):
    """A receive contains a hash only. Decide once on open, before claiming any work."""
    choice = selection(prompt)
    if not choice or not choice.numbers or choice.code or choice.candidate or choice.recent:
        return row
    entry = db.execute(
        "SELECT selection,options FROM conversation_turn_contexts WHERE turn=?", (row["id"],)
    ).fetchone()
    if not entry or entry["selection"] not in (None, "incomplete"):
        return row
    opts = json.loads(entry["options"])
    incoming = opts.get("inbound")
    if not incoming or any(opts.get(k) for k in ("awaitingPick", "priorPick", "menuParent")):
        return row
    subject, eid = row["subject"], row["endpoint"]
    routes = conv.endpoints(db, subject)
    lists = list(_lists(db, service, subject, routes, eid, incoming, before=row["created"]))
    if not lists or all(x["conversation"] == row["conversation"] for x, _ in lists):
        return row
    eligible = [x for x, fresh in lists if fresh] or [x for x, _ in lists]
    if len(eligible) == 1 and eligible[0]["conversation"] == row["conversation"]:
        return row

    # Never carry a web draft, task gate or a guessed number across two valid lists.
    def clarify():
        db.execute(
            """UPDATE conversation_turn_contexts SET options=json_set(options,'$.listConflict',1)
            WHERE turn=?""",
            (row["id"],),
        )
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
    if db.execute(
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
    conv.point(db, subject, eid, cid, incoming, preserve=row["id"])
    db.execute(
        """UPDATE conversation_turns SET conversation=?,epoch=?,cursor_revision=? WHERE id=?""",
        (cid, source["epoch"], conv.cursor(db, subject, eid)["revision"], row["id"]),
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
    return db.execute("SELECT * FROM conversation_turns WHERE id=?", (row["id"],)).fetchone()
