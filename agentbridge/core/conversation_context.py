"""Freeze the set of visible source turns at intake, separately from model history.

A cursor chooses a conversation. It cannot attest which question, task or card
the author of a draft was looking at. No field in a view confers authority.
"""

import json
import time

from . import conversations as conv
from . import conversation_task_focus as task_focus, conversation_presentation as presentation
from . import conversation_web_views as web
from .conversation_controls import enabled

presented = web.presented
_validate = web.validate
receipt = presentation.receipt


def initialize(db):
    task_focus.initialize(db)
    presentation.initialize(db)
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
        CREATE INDEX IF NOT EXISTS conversation_presentations_presented
            ON conversation_presentations(presented);
        CREATE INDEX IF NOT EXISTS conversation_turn_contexts_completed
            ON conversation_turn_contexts(completed) WHERE completed IS NOT NULL;
    """)


def erase(db, cid):
    task_focus.erase(db, cid)
    for table in ("conversation_delivery_groups", "conversation_renderings", "conversation_presentations", "conversation_turn_contexts"):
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


def web_view(db, status, subject, cid, epoch, visible, *, before=None):
    seen = [[r["ticket"], _version(db, r, task and task["taskId"])] for r, task in visible]
    revision = task_focus.revision(db, dict(subject=subject, conversation=cid, epoch=epoch))
    return web.signed(db, subject, cid, epoch, status["revision"], seen=seen,
                      window=before or 0, taskRevision=revision)


def completed(db, row, answer):
    from . import conversation_documents, conversation_compaction
    conversation_documents.completed(db, row, answer)
    conversation_compaction.index(db, row, answer)
    current = dict(row, answer=answer)
    tid = _link(db, row["id"])
    task_focus.complete(db, row, tid)
    if tid:
        db.execute("UPDATE conversation_turn_contexts SET resolved_task=COALESCE(resolved_task,?) WHERE turn=?",
                   (tid, row["id"]))
        from . import conversation_heads
        if conversation_heads.enabled(db, row["subject"]):
            step = _editable_step(db, row["subject"], tid)
            if step:
                db.execute("""UPDATE conversation_turn_contexts SET options=json_set(options,'$.originalStep',?)
                    WHERE turn=?""", (step, row["id"]))
    version = _version(db, current, tid)
    db.execute(
        "UPDATE conversation_turn_contexts SET completed=?,version=? WHERE turn=?",
        (time.time(), version, row["id"]),
    )


def capture(db, turn, route, context=None, *, incoming=None):
    row = db.execute("SELECT * FROM conversation_turns WHERE id=?", (turn,)).fetchone()
    selection = selected = None
    from . import conversation_memory as memory
    options = {"memory": memory.intake(db, row),
               **memory.capture_project(db, row["subject"], row["conversation"])}
    if memory.settings(db, row["subject"])["writing"]:
        options["mayPropose"] = True
    if incoming is not None:
        seen, selected, selection = presentation.private(db, row, incoming, route, options)
    elif context is None:
        # An older web client can still send new questions. It cannot attest
        # which previous item an implicit business action refers to.
        seen, selection = [], "unavailable_view"
    else:
        seen, selected, selection = web.capture(db, row, context, options)
    if not enabled("presentation-use"):
        seen, selected, selection = [], None, "unavailable" if selected else "unavailable_view"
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
    if not enabled("presentation-use") or ticket not in ctx["seen"]:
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


def _editable_step(db, subject, tid):
    step = db.execute("""SELECT i.interaction_id,i.operation_id FROM agent_tasks t
        JOIN interactions i ON t.current_interaction_id=i.interaction_id AND t.user_subject=i.user_subject
        JOIN field_submissions f ON i.resource_id=f.submission_id AND f.user_subject=t.user_subject
        WHERE t.task_id=? AND t.user_subject=? AND t.status='waiting_user'
        AND i.interaction_type='business_input' AND f.state='pending'
        AND julianday(f.expires_at)>julianday('now')""", (tid, subject)).fetchone()
    return conv.digest(subject, tid, *step) if step else None


def _reopen(db, row, ticket):
    """A saved revision may be *viewed* on another device. A completed
    interaction, changed batch item or stale selection is never substituted."""
    prior = source(db, row, ticket, require_current=False)
    if not prior or not prior["task_id"]:
        return
    step = _editable_step(db, row["subject"], prior["task_id"])
    proof = db.execute("""SELECT json_extract(options,'$.originalStep') FROM conversation_turn_contexts
         WHERE turn=? AND resolved_task=? AND version=?""",
         (prior["id"], prior["task_id"], row["context"]["seen"][ticket])).fetchone()
    if not step or not proof or not proof[0]:
        return
    if step == proof[0]:
        return prior
    # An explicit new continuation can request the current, undecided
    # step of the same batch. Never retarget a quote, old button or menu.
    if (not row["context"]["selection"] and not row["context"]["options"].get("priorPick")
            and db.execute("""SELECT 1 FROM task_batches b JOIN task_batch_items i ON i.batch_id=b.batch_id
                JOIN agent_tasks t ON t.task_id=b.parent_task_id AND t.user_subject=b.user_subject
                WHERE b.parent_task_id=? AND b.user_subject=? AND b.current_ordinal>1
                AND i.ordinal=b.current_ordinal AND i.state='waiting_user'
                AND t.current_interaction_id=i.interaction_id
                AND b.succeeded_count=b.current_ordinal-1""",
                (prior["task_id"], row["subject"])).fetchone()):
        return prior


def task_for_selection(db, row, *, accept_handoff=False, reopening=False):
    from .conversation_followups import Clarify

    ctx = row.get("context")
    if not ctx:
        return None
    options = ctx.get("options", {})
    if accept_handoff and not ctx["selected"] and options.get("awaitingPick") and row["channel"] != "web":
        raise Clarify("请先在发出候选的私聊里选择一项，再另发指令。本次未操作，请重新获取候选。", outcome="reselect", reason="task_menu")
    number = ctx["selected"] or (options.get("priorPick") if accept_handoff else None)
    if not number:
        return None
    selected = source(db, row, number)
    if not selected and reopening and ctx["selection"] == "reply":
        selected = _reopen(db, row, number)
    if not selected or not selected["task_id"] or options.get("stalePick"):
        raise Clarify("所选消息没有可用的原任务，或原卡已变化。请重新选择。", outcome="reselect", reason="task_changed")
    return selected["task_id"]


def selected_task(db, row, task, action, *, record=True):
    from .conversation_followups import Clarify

    ctx = row.get("context")
    if not ctx:
        return
    task_focus.check_revision(db, row)
    selected = ctx["selected"]
    for n in [selected] if selected else sorted(ctx["seen"], reverse=True):
        r = source(db, row, n, require_current=False)
        if r and r["task_id"] == task["task_id"]:
            options = ctx.get("options", {})
            stale = options.get("stalePick") and n == options.get("priorPick")
            if action not in ("查看", "材料") and (stale or (not source(db, row, n) and
                    not (action in ("继续", "续办") and _reopen(db, row, n)))):
                raise Clarify("原卡版本已变化，未覆盖修改。请先查看并重新选择原任务。", outcome="reselect", reason="card_changed")
            if record:
                db.execute(
                    "UPDATE conversation_turn_contexts SET resolved_task=? WHERE turn=?",
                    (task["task_id"], row["id"]),
                )
            return
    raise Clarify("未核实原任务的展示记录，请在共享会话查看并选择原任务。", outcome="reselect", reason="task_unseen")
