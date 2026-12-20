"""Freeze the set of visible source turns at intake, separately from model history.

A cursor chooses a conversation. It cannot attest which question, task or card
the author of a draft was looking at. No field in a view confers authority.
"""

import hashlib
import hmac
import json
import time

from . import conversations as conv
from . import conversation_task_focus as task_focus


def initialize(db):
    task_focus.initialize(db)
    db.executescript("""
        CREATE TABLE IF NOT EXISTS conversation_context_keys(
            singleton INTEGER PRIMARY KEY CHECK(singleton=1), secret BLOB NOT NULL);
        INSERT OR IGNORE INTO conversation_context_keys VALUES(1,randomblob(32));
        CREATE TABLE IF NOT EXISTS conversation_turn_contexts(
            turn TEXT PRIMARY KEY, sources TEXT NOT NULL, selected INTEGER, selection TEXT,
            options TEXT NOT NULL, base_ticket INTEGER, resolved_task TEXT,
            completed REAL, version TEXT, usage TEXT);
        CREATE TABLE IF NOT EXISTS conversation_presentations(
            turn TEXT NOT NULL, surface TEXT NOT NULL, generation TEXT NOT NULL,
            message_id INTEGER NOT NULL, presented REAL NOT NULL, version TEXT NOT NULL,
            PRIMARY KEY(turn,surface,message_id));
        CREATE UNIQUE INDEX IF NOT EXISTS conversation_receipt_identity
            ON conversation_presentations(surface,generation,message_id) WHERE message_id>0;
    """)


def erase(db, cid):
    task_focus.erase(db, cid)
    for table in ("conversation_presentations", "conversation_turn_contexts"):
        db.execute(
            f"DELETE FROM {table} WHERE turn IN (SELECT id FROM conversation_turns WHERE conversation=?)",
            (cid,),
        )


def _task_version(db, task_id):
    if not task_id:
        return None
    # Merely opening an untouched input can create the initial editor row.
    # A save to identical text still increments revision and invalidates a view.
    r = db.execute(
        """SELECT t.current_interaction_id,t.current_operation_id,b.binding,
                  d.revision,d.version,d.state,d.preview_id
           FROM agent_tasks t JOIN conversation_business_tasks b ON b.task_id=t.task_id
           LEFT JOIN business_drafts d ON d.task_id=t.task_id AND d.user_subject=t.user_subject
             AND d.source_interaction_id=t.current_interaction_id AND
             (d.revision>1 OR d.state!='editing' OR d.preview_id IS NOT NULL)
           WHERE t.task_id=?""",
        (task_id,),
    ).fetchone()
    return tuple(r) if r else None


def _version(db, row, task_id):
    return conv.digest(row["id"], row["input_hash"], row["answer"], task_id, _task_version(db, task_id))[:32]


def _link(db, turn):
    link = db.execute("SELECT task_id FROM conversation_task_turns WHERE turn=?", (turn,)).fetchone()
    return link[0] if link else None


def _seal(db, subject, cid, epoch, revision, seen):
    key = db.execute("SELECT secret FROM conversation_context_keys WHERE singleton=1").fetchone()[0]
    scope = conv.digest("web", subject, cid, epoch, revision, seen)
    return hmac.digest(key, scope.encode(), "sha256").hex()


def web_view(db, status, subject, cid, epoch, visible):
    seen = [[r["ticket"], _version(db, r, task and task["taskId"])] for r, task in visible]
    return {"seen": seen, "viewId": _seal(db, subject, cid, epoch, status["revision"], seen)}


def _validate(db, subject, cid, epoch, revision, context):
    seen = context.get("seen")
    if (
        not isinstance(seen, list)
        or len(seen) > 100
        or not isinstance(context.get("viewId"), str)
        or not context["viewId"].isascii()
        or not hmac.compare_digest(context["viewId"], _seal(db, subject, cid, epoch, revision, seen))
    ):
        conv.changed()
    return seen


def presented(db, subject, routes, body):
    """Register only signed web views that the original client finished rendering."""
    status = conv.cursor(db, subject)
    cid = status["active"]
    if not cid or body.get("expectedRevision") != status["revision"] or not conv.available(db, cid, routes):
        conv.changed()
    epoch = db.execute("SELECT epoch FROM conversations WHERE id=? AND subject=?", (cid, subject)).fetchone()[
        0
    ]
    context = body.get("context")
    if not isinstance(context, dict):
        conv.changed()
    seen = _validate(db, subject, cid, epoch, status["revision"], context)
    if seen:
        # Only the last row can establish adjacency. Preserve the original
        # presentation time for previously displayed rows on periodic refresh.
        when = time.time()
        db.executemany(
            """INSERT INTO conversation_presentations(turn,surface,generation,message_id,presented,version)
               SELECT id,'web',?,0,?,? FROM conversation_turns
               WHERE ticket=? AND subject=? AND conversation=? AND epoch=? AND state='answered'
               ON CONFLICT(turn,surface,message_id) DO UPDATE SET
                 presented=excluded.presented,version=excluded.version,generation=excluded.generation
               WHERE version!=excluded.version""",
            [
                (str(status["revision"]), when, version, ticket, subject, cid, epoch)
                for ticket, version in seen
            ],
        )


def completed(db, row, answer):
    from . import conversation_documents, conversation_compaction
    conversation_documents.completed(db, row, answer)
    conversation_compaction.index(db, row, answer)
    current = dict(row, answer=answer)
    tid = _link(db, row["id"])
    task_focus.complete(db, row, tid)
    version = _version(db, current, tid)
    db.execute(
        "UPDATE conversation_turn_contexts SET completed=?,version=? WHERE turn=?",
        (time.time(), version, row["id"]),
    )


def receipt(db, row, data):
    """Acknowledge an entire, confirmed private send. Never initiate a send here."""
    ids = data.get("messageIds")
    if (
        row["channel"] != "telegram"
        or row["state"] != "answered"
        or row["run"] != data.get("runId")
        or hashlib.sha256(row["answer"].strip().encode()).hexdigest() != data.get("answerHash")
        or not isinstance(ids, list)
        or not 1 <= len(ids) <= 128
        or any(type(n) is not int or not 0 < n < 2**63 for n in ids)
        or ids != sorted(set(ids))
        or data.get("complete") is not True
    ):
        return False
    version = db.execute(
        "SELECT version FROM conversation_turn_contexts WHERE turn=?", (row["id"],)
    ).fetchone()
    if not version or not version[0]:
        return False
    endpoint = row["endpoint"]
    generation = db.execute(
        "SELECT generation FROM conversation_members WHERE conversation=? AND endpoint=?",
        (row["conversation"], endpoint),
    ).fetchone()[0]
    prior = db.execute(
        """SELECT turn,message_id FROM conversation_presentations
                     WHERE surface=? AND generation=? AND (turn=? OR message_id IN (SELECT value FROM json_each(?)))
                     ORDER BY message_id""",
        (endpoint, generation, row["id"], json.dumps(ids)),
    ).fetchall()
    if prior:
        return [(r[0], r[1]) for r in prior] == [(row["id"], n) for n in ids]
    when = time.time()
    db.executemany(
        "INSERT INTO conversation_presentations VALUES(?,?,?,?,?,?)",
        [(row["id"], endpoint, generation, n, when, version[0]) for n in ids],
    )
    return True


def _private(db, row, data, route):
    """Server receipt time is an upper bound, Telegram dates have one-second precision."""
    generation = conv.turn_generation(db, row["id"], route)
    stamp = data["receivedAt"]
    original = int(data["requestKey"].rsplit(":", 1)[1])
    target = data.get("replyTo")
    sources = db.execute(
        """SELECT t.ticket,p.* FROM conversation_turns t JOIN conversation_presentations p ON p.turn=t.id
           WHERE t.subject=? AND t.conversation=? AND t.epoch=? AND t.state='answered'
           AND (p.presented<? OR (p.surface=? AND p.generation=? AND p.message_id<?))
           ORDER BY t.ticket DESC,p.presented DESC LIMIT 500""",
        (
            row["subject"],
            row["conversation"],
            row["epoch"],
            stamp,
            route["id"],
            generation,
            original,
        ),
    ).fetchall()
    seen = {}
    selected = None
    for r in sources:
        if len(seen) >= 100 and r["ticket"] not in seen:
            break
        seen.setdefault(r["ticket"], r["version"])
        if (
            target is not None
            and r["surface"] == route["id"]
            and r["generation"] == generation
            and r["message_id"] == target
            and target < original
        ):
            selected = r["ticket"]
            seen[selected] = r["version"]
    if target and not selected:
        # Explicit original replies may refer to an older page. A platform
        # message number is meaningful only on its own, still-paired endpoint.
        pinned = db.execute("""SELECT t.ticket,p.version FROM conversation_presentations p
                  JOIN conversation_turns t ON t.id=p.turn
                  WHERE p.surface=? AND p.generation=? AND p.message_id=? AND p.message_id<?
                    AND t.subject=? AND t.conversation=? AND t.epoch=? AND t.state='answered' AND t.ticket<?""",
                  (route["id"],generation,target,original,row["subject"],
                   row["conversation"],row["epoch"],row["ticket"])).fetchone()
        if pinned:
            selected = pinned["ticket"]
            seen[selected] = pinned["version"]
    last = db.execute(
        """SELECT ticket FROM conversation_turns WHERE subject=? AND conversation=? AND epoch=?
                      AND ticket<? AND state='answered' ORDER BY ticket DESC LIMIT 1""",
        (row["subject"], row["conversation"], row["epoch"], row["ticket"]),
    ).fetchone()
    # Do not silently revert to A if B's delivery is uncertain or cannot be ordered.
    if target is not None and selected is None:
        return [], None, "unavailable"
    if last and last[0] not in seen and not selected:
        return sorted(seen.items()), None, "incomplete"
    return sorted(seen.items()), selected, "reply" if selected else None


def capture(db, turn, route, context=None, *, incoming=None):
    row = db.execute("SELECT * FROM conversation_turns WHERE id=?", (turn,)).fetchone()
    selection = selected = None
    from . import conversation_memory as memory
    options = {"memory": memory.intake(db, row),
               **memory.capture_project(db, row["subject"], row["conversation"])}
    if memory.settings(db, row["subject"])["writing"]:
        options["mayPropose"] = True
    if incoming is not None:
        seen, selected, selection = _private(db, row, incoming, route)
        options["presentedBefore"] = min(row["created"], incoming["receivedAt"])
    elif context is None:
        # An older web client can still send new questions. It cannot attest
        # which previous item an implicit business action refers to.
        seen, selection = [], "unavailable_view"
    else:
        if not isinstance(context, dict) or set(context) - {"seen", "viewId", "focus", "reply", "detached","skipMemory"}:
            conv.changed()
        seen = _validate(
            db, row["subject"], row["conversation"], row["epoch"], row["cursor_revision"], context
        )
        for key in ("focus", "reply"):
            if key not in context:
                continue
            n = context[key]
            if type(n) is not int or n not in dict(seen) or (selected and selected != n):
                conv.changed()
            selection, selected = key, n
        if "skipMemory" in context:
            if context["skipMemory"] is not True:
                conv.changed()
            options["skipMemory"]=True
        if "detached" in context:
            if context["detached"] is not True or selected:
                conv.changed()
            selection = "detached"
    task_focus.capture(db, row, options)
    if selection in (None, "reply") and seen:
        from . import conversation_task_choices

        conversation_task_choices.capture(db, row, route, incoming, seen, selected, options)
    from . import conversation_document_scope
    conversation_document_scope.capture(db, row, options, seen)
    db.execute(
        """INSERT INTO conversation_turn_contexts(turn,sources,selected,selection,options)
                  VALUES(?,?,?,?,?)""",
        (turn, json.dumps(seen), selected, selection, json.dumps(options)),
    )


def at_head(db, row):
    entry = db.execute("SELECT * FROM conversation_turn_contexts WHERE turn=?", (row["id"],)).fetchone()
    if not entry:
        return {"seen": {}, "selected": None, "selection": "unavailable_view", "options": {}}
    base = db.execute(
        """SELECT max(ticket) FROM conversation_turns
                      WHERE conversation=? AND epoch=? AND state='answered' AND ticket<?""",
        (row["conversation"], row["epoch"], row["ticket"]),
    ).fetchone()[0]
    db.execute("UPDATE conversation_turn_contexts SET base_ticket=? WHERE turn=?", (base or 0, row["id"]))
    return {
        "seen": dict(json.loads(entry["sources"])),
        "selected": entry["selected"],
        "selection": entry["selection"],
        "options": json.loads(entry["options"]),
    }


def previous_ticket(row):
    context = row.get("context")
    if context is None:
        return None
    if context["selection"] in ("incomplete", "unavailable", "unavailable_view", "detached"):
        return 0
    return context["selected"] or max(context["seen"], default=0)


def source(db, row, ticket, *, require_current=True):
    ctx = row["context"]
    if ticket not in ctx["seen"]:
        return None
    r = db.execute(
        """SELECT t.*,l.task_id FROM conversation_turns t
                      LEFT JOIN conversation_task_turns l ON l.turn=t.id
                      WHERE ticket=? AND t.subject=? AND t.conversation=? AND t.epoch=?
                        AND t.ticket<? AND t.state='answered'""",
        (ticket, row["subject"], row["conversation"], row["epoch"], row["ticket"]),
    ).fetchone()
    if not r or require_current and ctx["seen"][ticket] != _version(db, r, r["task_id"]):
        return None
    return r


def task_for_selection(db, row, *, accept_handoff=False):
    from .conversation_followups import Clarify

    ctx = row.get("context")
    if not ctx:
        return None
    options = ctx.get("options", {})
    if accept_handoff and not ctx["selected"] and options.get("awaitingPick"):
        raise Clarify("请先在发出候选的私聊里选择一项，再另发指令。本次未操作，请重新获取候选。", outcome="reselect", reason="task_menu")
    number = ctx["selected"] or (options.get("priorPick") if accept_handoff else None)
    if not number:
        return None
    selected = source(db, row, number)
    if not selected or not selected["task_id"] or options.get("stalePick"):
        raise Clarify("所选消息没有可用的原任务，或原卡已变化。请重新选择。", outcome="reselect", reason="task_changed")
    return selected["task_id"]


def selected_task(db, row, task, action, *, record=True):
    from .conversation_followups import Clarify

    ctx = row.get("context")
    if not ctx:
        return
    selected = ctx["selected"]
    for n in [selected] if selected else sorted(ctx["seen"], reverse=True):
        r = source(db, row, n, require_current=False)
        if r and r["task_id"] == task["task_id"]:
            options = ctx.get("options", {})
            stale = options.get("stalePick") and n == options.get("priorPick")
            if action not in ("查看", "材料") and (stale or not source(db, row, n)):
                raise Clarify("原卡版本已变化，未覆盖修改。请先查看并重新选择原任务。", outcome="reselect", reason="card_changed")
            if record:
                db.execute(
                    "UPDATE conversation_turn_contexts SET resolved_task=? WHERE turn=?",
                    (task["task_id"], row["id"]),
                )
            return
    raise Clarify("未核实原任务的展示记录，请在共享会话查看并选择原任务。", outcome="reselect", reason="task_unseen")
