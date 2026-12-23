"""Persistent barriers for implicit task actions. Browser intent never proves delivery."""
import re
import time

from . import conversations as conv
from .conversation_followups import Clarify
from .conversation_controls import enabled
from .store_transactions import store_transaction


def initialize(db):
    db.executescript("""
        CREATE TABLE IF NOT EXISTS conversation_task_focus(
            subject TEXT NOT NULL, conversation TEXT NOT NULL, epoch INTEGER NOT NULL, surface TEXT NOT NULL,
            state TEXT NOT NULL, task_id TEXT, origin TEXT, revision INTEGER NOT NULL, updated REAL NOT NULL,
            PRIMARY KEY(subject,conversation,epoch,surface));
        CREATE TABLE IF NOT EXISTS conversation_task_cancellations(
            turn TEXT PRIMARY KEY, subject TEXT NOT NULL, conversation TEXT NOT NULL, epoch INTEGER NOT NULL,
            task_id TEXT NOT NULL, interaction TEXT NOT NULL, version TEXT NOT NULL, generation TEXT NOT NULL,
            expires REAL NOT NULL, state TEXT NOT NULL);
        CREATE INDEX IF NOT EXISTS conversation_cancellation_owner ON
            conversation_task_cancellations(subject,conversation,epoch,task_id,state);
    """)


def erase(db, cid):
    for table in ("conversation_task_focus", "conversation_task_cancellations"):
        db.execute(f"DELETE FROM {table} WHERE conversation=?", (cid,))


def _scope(row):
    return row["subject"], row["conversation"], row["epoch"]


def _get(db, row):
    return db.execute("""SELECT * FROM conversation_task_focus
        WHERE subject=? AND conversation=? AND epoch=? AND surface='*'""", _scope(row)).fetchone()


def revision(db, row):
    gate = _get(db, row)
    return gate["revision"] if gate else 0


def _expired(db, row):
    return db.execute("""SELECT 1 FROM conversation_task_focus WHERE subject=? AND conversation=?
        AND epoch=? AND surface!='*' AND state='intent' AND updated<=? LIMIT 1""",
        (*_scope(row), time.time() - 900)).fetchone()


def set_state(db, row, state, tid=None, surface="*"):
    if surface == "*" and state in ("bound", "exited"):
        # Retain per-page high water marks. A delayed registration cannot
        # revive an intent already resolved by the owner's explicit choice.
        db.execute("""UPDATE conversation_task_focus SET state='resolved', task_id=NULL
            WHERE subject=? AND conversation=? AND epoch=? AND surface!='*'""", _scope(row))
    db.execute("""INSERT INTO conversation_task_focus VALUES(?,?,?,?,?,?,?,1,?)
        ON CONFLICT(subject,conversation,epoch,surface) DO UPDATE SET
        state=excluded.state,task_id=excluded.task_id,origin=excluded.origin,
        revision=revision+1,updated=excluded.updated""",
        (*_scope(row), surface, state, tid, row["id"], time.time()))


def _retire_closed(db, row):
    """Release only selections backed by a closed, owned business task.

    A finished read may still be an actionable list. Do not clear it, an
    unresolved outcome, an explicit exit or a pending menu.
    """
    gate = _get(db, row)
    if not gate or gate["state"] not in ("conflict", "intent", "bound"):
        return
    pages = db.execute("""SELECT f.surface, f.task_id, b.kind, a.status
        FROM conversation_task_focus f
        LEFT JOIN conversation_business_tasks b ON b.task_id=f.task_id AND b.subject=f.subject
            AND b.conversation=f.conversation AND b.epoch=f.epoch
        LEFT JOIN agent_tasks a ON a.task_id=b.task_id AND a.user_subject=b.subject
        WHERE f.subject=? AND f.conversation=? AND f.epoch=?
          AND ((f.surface!='*' AND f.state='intent') OR (f.surface='*' AND f.task_id IS NOT NULL))""",
        _scope(row)).fetchall()
    if not pages or not all(
        page["kind"] in ("single", "batch", "fill", "login", "controlled")
        and page["status"] in ("succeeded", "expired", "canceled", "superseded") for page in pages
    ):
        return
    db.execute("""UPDATE conversation_task_focus SET state='resolved',task_id=NULL
        WHERE subject=? AND conversation=? AND epoch=? AND surface!='*' AND state='intent'""", _scope(row))
    set_state(db, row, "open")


def capture(db, row, options):
    _retire_closed(db, row)
    gate = _get(db, row)
    if _expired(db, row) and (not gate or gate["state"] in ("bound", "intent")):
        set_state(db, row, "conflict")
        gate = _get(db, row)
    options["taskGate"] = [gate["revision"], gate["state"]] if gate else [0, "open"]


def waiting_for(db, row, parent):
    gate = _get(db, row)
    return (gate and gate["origin"] == parent and gate["state"] == "pending"
            and row["context"]["options"].get("taskGate") == [gate["revision"], "pending"])


def block(service, claim, *, exit_task=False):
    from .conversation_tasks import _active

    with store_transaction(service.tasks) as db:
        _active(db, claim)
        row = claim.row
        prior = _get(db, row)
        set_state(db, row, "exited" if exit_task else "reselect",
                  None if exit_task or not prior else prior["task_id"])


def check_revision(db, row):
    ctx = row.get("context")
    if not ctx:
        return
    frozen = ctx["options"].get("taskGate")
    if (not enabled("presentation-use") or (frozen and frozen[0] != revision(db, row))
            or (not frozen and revision(db, row))
            or (frozen and frozen[1] == "intent" and _expired(db, row))):
        raise Clarify("事项选择已变化，未操作。请重新核对原任务。", outcome="reselect", reason="task_focus_lost")


def guard(db, row, *, numbered=False):
    """Use both the intake and current barrier. A queued turn cannot inherit a later unlock."""
    ctx = row.get("context")
    check_revision(db, row)
    if not ctx or ctx["selected"]:
        return
    gate = _get(db, row)
    frozen = ctx["options"].get("taskGate")
    state = gate and gate["state"]
    if state == "intent" and row["channel"] == "telegram":
        from .conversation_followups import last_reference
        last = last_reference(db, row)
        if not last or last["task_id"] != gate["task_id"]:
            state = "conflict"
    if state == "conflict":
        raise Clarify("无法确定要接续的事项。请回复原清单或办理消息，本次未操作。", menu="task", outcome="clarify", reason="task_focus_conflict")
    if state == "pending" and not (numbered and row["channel"] == "web"):
        raise Clarify("请在原私聊单独选择一项。选择失效请重新发送「选择事项」或「选择清单」。未操作。")
    if state == "pending" and row["channel"] == "web":
        return
    if state in ("exited", "reselect") or frozen and frozen[1] not in ("open", "bound", "intent"):
        raise Clarify("上次选择已退出或失效，未操作。请重新选择或引用原事项。", outcome="reselect", reason="task_focus_lost")


def complete(db, row, tid):
    """Unblock only a checked selection, an explicit task reference or a fresh task."""
    if not tid:
        return
    gate = _get(db, row)
    if not gate:
        return
    entry = db.execute("""SELECT selected,selection,json_extract(options,'$.taskPick') AS picked,
        json_extract(options,'$.taskGate[0]') AS revision,resolved_task
        FROM conversation_turn_contexts WHERE turn=?""", (row["id"],)).fetchone()
    if not entry or entry["revision"] != gate["revision"]:
        return
    if (entry["picked"] or entry["selected"] or entry["resolved_task"] == tid
            or gate["state"] == "exited"):
        set_state(db, row, "bound", tid)


def workspace(db, subject, routes, body, service):
    from . import conversation_context as context, conversation_tasks as tasks

    status = conv.cursor(db, subject)
    cid = status["active"]
    page = body.get("page")
    view = body.get("context")
    if (not cid or status["revision"] != body.get("expectedRevision") or not conv.available(db, cid, routes)
            or not isinstance(page, str) or not re.fullmatch("[a-f0-9-]{32,36}", page)
            or not isinstance(view, dict)):
        conv.changed()
    epoch = db.execute("SELECT epoch FROM conversations WHERE id=? AND subject=?", (cid, subject)).fetchone()[0]
    seen = dict(context._validate(db, subject, cid, epoch, status["revision"], view))
    surface = "web:" + page
    row = dict(subject=subject, conversation=cid, epoch=epoch, id=None)
    n = view.get("focus")
    seq = body.get("intentSeq")
    if (not enabled("presentation-use") or view.get("page", page) != page or view.get("window")
            or "intentSeq" in body and (type(seq) is not int or not 0 < seq < 2**53)):
        conv.changed()
    prior = db.execute("""SELECT * FROM conversation_task_focus WHERE subject=? AND conversation=?
        AND epoch=? AND surface=?""", (*_scope(row), surface)).fetchone()
    seq = seq or (1 + (prior["revision"] if prior else 0))
    stamp = conv.digest(view["viewId"], n, view.get("detached"), body.get("releaseOnly", False))
    if prior and seq <= prior["revision"]:
        if seq == prior["revision"] and prior["origin"] == stamp:
            return {"recorded": True, "intentSeq": seq, "taskRevision": revision(db, row)}
        conv.changed()
    gate = _get(db, row)
    if (gate and gate["state"] in ("bound", "exited") and view["taskRevision"] < gate["revision"]
            and view.get("page")):
        conv.changed()
    expired = _expired(db, row)
    tid = None
    if view.get("detached") is True and n is None:
        state = "released"
    else:
        if type(n) is not int or n not in seen:
            conv.changed()
        turn = db.execute("""SELECT * FROM conversation_turns WHERE subject=? AND conversation=?
            AND epoch=? AND ticket=? AND state='answered'""", (*_scope(row), n)).fetchone()
        task = turn and tasks.describe(db, service, turn)
        if not task or seen[n] != context._version(db, turn, task["taskId"]):
            conv.changed()
        tid = task["taskId"]
        row["id"] = turn["id"]
        state = "intent"
    db.execute("""INSERT INTO conversation_task_focus VALUES(?,?,?,?,?,?,?,?,?)
        ON CONFLICT(subject,conversation,epoch,surface) DO UPDATE SET state=excluded.state,
        task_id=excluded.task_id,origin=excluded.origin,revision=excluded.revision,updated=excluded.updated""",
        (*_scope(row), surface, state, tid, stamp, seq, time.time()))
    clash = db.execute("""SELECT 1 FROM conversation_task_focus WHERE subject=? AND conversation=?
        AND epoch=? AND surface!='*' AND state='intent' AND task_id IS NOT ? LIMIT 1""",
        (*_scope(row), tid)).fetchone()
    if not tid and not body.get("releaseOnly"):
        set_state(db, row, "exited")
    elif clash or expired or gate and gate["state"] == "conflict":
        set_state(db, row, "conflict")
    elif gate and gate["state"] in ("pending", "reselect", "exited"):
        set_state(db, row, "reselect")
    elif not tid:
        set_state(db, row, "reselect")
    else:
        set_state(db, row, "intent", tid)
    return {"recorded": True, "intentSeq": seq, "taskRevision": revision(db, row)}
