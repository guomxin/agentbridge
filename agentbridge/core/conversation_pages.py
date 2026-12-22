"""Session-scoped web cursors. A cursor selects a view, never owns an accepted dispatch."""

from contextlib import contextmanager
from contextvars import ContextVar
import re
import secrets
import time

from . import conversations as conv
from .conversation_controls import enabled

_surface = ContextVar("conversation_surface", default="web")


def surface(key="web"):
    return _surface.get() if key == "web" else key


def _valid(db, subject, login):
    return (
        db.execute(
            """SELECT 1 FROM workspace_sessions s JOIN workspace_accounts a USING(account_id)
        WHERE a.user_subject=? AND a.state='active' AND s.session_id=? AND s.revoked_at IS NULL
        AND julianday(s.expires_at)>julianday('now') AND julianday(s.idle_expires_at)>julianday('now')""",
            (subject, login),
        ).fetchone()
        is not None
    )


@contextmanager
def activate(db, subject, login, page, *, register=False, resume=None):
    if page is None:
        yield
        return
    if (
        not enabled("pages")
        or not isinstance(page, str)
        or not re.fullmatch("[a-f0-9-]{32,36}", page)
        or not login
        or not _valid(db, subject, login)
    ):
        conv.changed()
    key = "page:" + page
    row = db.execute("SELECT subject,login FROM conversation_pages WHERE surface=?", (key,)).fetchone()
    if not row and register:
        now = time.time()
        db.execute(
            """DELETE FROM conversation_cursors WHERE surface IN (
            SELECT p.surface FROM conversation_pages p WHERE touched<? AND NOT EXISTS(
            SELECT 1 FROM conversation_bound_turns b JOIN conversation_turns t ON t.id=b.turn
            WHERE b.surface=p.surface AND t.state IN ('queued','running')))""",
            (now - 86400 * 30,),
        )
        db.execute(
            """DELETE FROM conversation_pages WHERE touched<? AND NOT EXISTS(
            SELECT 1 FROM conversation_cursors WHERE surface=conversation_pages.surface)""",
            (now - 86400 * 30,),
        )
        db.execute("INSERT INTO conversation_pages VALUES(?,?,?,?)", (key, subject, login, now))
        cid = conv.cursor(db, subject)["active"]
        if (
            isinstance(resume, str)
            and db.execute(
                "SELECT 1 FROM conversations WHERE id=? AND subject=?", (resume, subject)
            ).fetchone()
        ):
            cid = resume
        if cid:
            routes = conv.endpoints(db, subject)
            if not conv.available(db, cid, routes) or not any(
                routes[e]["channel"] == "web" for e in conv.members(db, cid)
            ):
                cid = None
        db.execute(
            "INSERT INTO conversation_cursors VALUES(?,?,?,?,?,NULL)",
            (subject, key, cid, 1 + secrets.randbits(48), int(now)),
        )
    elif not row or tuple(row) != (subject, login):
        conv.changed()
    else:
        db.execute(
            "UPDATE conversation_pages SET touched=? WHERE surface=? AND touched<?",
            (time.time(), key, time.time() - 3600),
        )
    mark = _surface.set(key)
    try:
        yield
    finally:
        _surface.reset(mark)


def live(db, row, pointer):
    if row["channel"] == "web":
        bound = db.execute(
            """SELECT p.login FROM conversation_bound_turns b
            LEFT JOIN conversation_pages p ON b.surface=p.surface AND p.subject=? WHERE b.turn=?""",
            (row["subject"], row["id"]),
        ).fetchone()
        if bound:
            return _valid(db, row["subject"], bound[0])
    if pointer["active"] != row["conversation"]:
        from .conversation_inbox import bound
        return bound(db, row, pointer)
    return pointer["revision"] == row["cursor_revision"]


def pending(db, subject, cid):
    return [
        dict(state=r["state"], instance=r["instance"], ticket=r["ticket"])
        for r in db.execute(
            """SELECT t.* FROM conversation_turns t JOIN conversation_bound_turns b
              ON b.turn=t.id JOIN conversations c ON t.conversation=c.id AND t.epoch=c.epoch
              WHERE t.subject=? AND t.conversation=? AND t.state IN ('queued','running')
              ORDER BY t.ticket""",
            (subject, cid),
        )
    ]
