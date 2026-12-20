"""Persistent barriers for implicit task actions. Browser intent never proves delivery."""
import re
import time

from . import conversations as conv
from .conversation_followups import Clarify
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


def set_state(db, row, state, tid=None, surface="*"):
    db.execute("""INSERT INTO conversation_task_focus VALUES(?,?,?,?,?,?,?,1,?)
        ON CONFLICT(subject,conversation,epoch,surface) DO UPDATE SET
        state=excluded.state,task_id=excluded.task_id,origin=excluded.origin,
        revision=revision+1,updated=excluded.updated""",
        (*_scope(row), surface, state, tid, row["id"], time.time()))


def capture(db, row, options):
    gate = _get(db, row)
    if gate:
        options["taskGate"] = [gate["revision"], gate["state"]]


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


def guard(db, row):
    """Use both the intake and current barrier. A queued turn cannot inherit a later unlock."""
    ctx = row.get("context")
    if not ctx or ctx["selected"]:
        return
    gate = _get(db, row)
    frozen = ctx["options"].get("taskGate")
    state = gate and gate["state"]
    if state == "conflict":
        raise Clarify("不同页面选中了不同事项，未操作。请明确选择原任务。", menu="task", outcome="clarify", reason="task_focus_conflict")
    if state == "pending":
        raise Clarify("请在原私聊单独选择一项。选择失效请重新发送「选择事项」或「选择清单」。未操作。")
    if state in ("exited", "reselect") or frozen and frozen[1] != "bound":
        raise Clarify("上次选择已退出或失效，未操作。请重新选择或核对原任务编号。", outcome="reselect", reason="task_focus_lost")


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
    if view.get("detached") is True and n is None:
        set_state(db, row, "exited", surface=surface)
        if not body.get("releaseOnly"):
            set_state(db, row, "exited")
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
        set_state(db, row, "intent", tid, surface)
        clash = db.execute("""SELECT 1 FROM conversation_task_focus WHERE subject=? AND conversation=?
            AND epoch=? AND surface!='*' AND task_id<>? AND updated>? LIMIT 1""",
            (*_scope(row), tid, time.time() - 900)).fetchone()
        if clash:
            set_state(db, row, "conflict")
    db.execute("""DELETE FROM conversation_task_focus WHERE subject=? AND conversation=? AND epoch=?
        AND surface!='*' AND updated<?""", (*_scope(row), time.time() - 900))
    return {"recorded": True}
