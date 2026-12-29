"""Signed web projections and independent, page-local acknowledgements."""

import hmac
import re
import time

from . import conversations as conv


def _seal(db, subject, cid, epoch, revision, view):
    key = db.execute("SELECT secret FROM conversation_context_keys WHERE singleton=1").fetchone()[0]
    from .conversation_pages import surface
    scope = conv.digest("web:2" if surface()=="web" else surface(), subject, cid, epoch, revision, view["window"], view["seen"],
                        view.get("page"), view.get("sequence"), view["taskRevision"],
                        *([view["items"]] if "items" in view else []))
    return hmac.digest(key, scope.encode(), "sha256").hex()


def signed(db, subject, cid, epoch, revision, **view):
    return dict(view, viewProtocol=2, viewId=_seal(db, subject, cid, epoch, revision, view))


def validate(db, subject, cid, epoch, revision, view):
    if (not isinstance(view, dict) or view.get("viewProtocol") != 2
            or type(view.get("window")) is not int or type(view.get("taskRevision")) is not int
            or not isinstance(view.get("seen"), list) or len(view["seen"]) > 100
            or not isinstance(view.get("viewId"), str) or not view["viewId"].isascii()
            or not hmac.compare_digest(view["viewId"], _seal(db, subject, cid, epoch, revision, view))):
        conv.changed()
    return view["seen"]


def presented(db, subject, routes, body):
    """Only the intersection of a signed window and rendered rows can be quoted."""
    status = conv.cursor(db, subject)
    cid = status["active"]
    if not cid or body.get("expectedRevision") != status["revision"] or not conv.available(db, cid, routes):
        conv.changed()
    epoch = db.execute("SELECT epoch FROM conversations WHERE id=? AND subject=?", (cid, subject)).fetchone()[0]
    view = body.get("context")
    seen = validate(db, subject, cid, epoch, status["revision"], view)
    page, sequence, displayed = "", 0, {}
    if "render" in body:
        info = body["render"]
        if (not isinstance(info, dict) or set(info) - {"items"} != {"page", "sequence", "visible"}
                or "page" in view):
            conv.changed()
        page, sequence, visible = info["page"], info["sequence"], info["visible"]
        if (not isinstance(page, str) or not re.fullmatch("[a-f0-9-]{32,36}", page)
                or type(sequence) is not int or not 0 < sequence < 2**53
                or not isinstance(visible, list) or len(visible) > len(seen)
                or any(type(n) is not int for n in visible)):
            conv.changed()
        keys = set(visible)
        seen = [pair for pair in seen if pair[0] in keys]
        if [pair[0] for pair in seen] != visible:
            conv.changed()
        items = [item for item in view.get("items", ()) if item[0] in keys]
        if conv.digest(info.get("items", [])) != conv.digest(items):
            conv.changed()
        for item in items:
            displayed.setdefault(item[0], []).append(item)
        view = signed(db, subject, cid, epoch, status["revision"], seen=seen, window=view["window"],
                      taskRevision=view["taskRevision"], page=page, sequence=sequence,
                      **({"items": items} if items else {}))
    elif view["window"] or "page" in view:
        # A legacy client cannot tell which subset of a history modal it showed.
        return {"recorded": False}
    if seen:
        when = time.time()
        generation = str(status["revision"])
        for ticket, version in seen:
            item = db.execute("""SELECT id,ticket,subject,conversation,epoch FROM conversation_turns WHERE ticket=? AND subject=?
                AND conversation=? AND epoch=? AND state='answered'""", (ticket, subject, cid, epoch)).fetchone()
            if not item:
                conv.changed()
            if ticket in displayed:
                from . import conversation_web_items
                conversation_web_items.presented(db, item, status["revision"], displayed[ticket])
            db.execute("""INSERT OR IGNORE INTO conversation_renderings
                VALUES(?,?,?,?,?,?,?,?)""",
                (item["id"], generation, page, sequence, view["window"], view["viewId"], version, when))
            db.execute("""INSERT INTO conversation_presentations VALUES(?,'web',?,0,?,?)
                ON CONFLICT(turn,surface,message_id) DO UPDATE SET presented=excluded.presented,
                  version=excluded.version,generation=excluded.generation
                WHERE version!=excluded.version""", (item["id"], generation, when, version))
    return {"recorded": True, **({"rendered": view} if page else {})}


def capture(db, row, view, options):
    if not isinstance(view, dict) or set(view) - {
        "seen", "viewId", "focus", "reply", "detached", "skipMemory", "quotation",
        "viewProtocol", "window", "page", "sequence", "taskRevision", "items", "confirmedItem",
    }:
        conv.changed()
    args = (db, row["subject"], row["conversation"], row["epoch"], row["cursor_revision"])
    seen = validate(*args, view)
    options["presentedBefore"] = row["created"]
    options["webView"] = view["viewId"]
    if view["window"]:
        options["historyOnly"] = True
    if view.get("page"):
        options.update(viewPage=view["page"], viewSequence=view["sequence"])
    if "quotation" in view:
        quote = view["quotation"]
        earlier = dict(validate(*args, quote))
        target = view.get("reply")
        if (not view.get("page") or quote.get("page") != view["page"] or view["window"]
                or not quote["window"] or type(target) is not int or target not in earlier
                or target in dict(seen) and dict(seen)[target] != earlier[target]):
            conv.changed()
        # A history reply pins just the selected record, never all other rows
        # in its window. The current page remains an independent source.
        options["webQuote"] = quote["viewId"]
        options["quoteSequence"] = quote["sequence"]
        seen = sorted({**dict(seen), target: earlier[target]}.items())
    if "focus" in view and "reply" in view:
        conv.changed()
    for key in ("focus", "reply"):
        if key in view and (type(view[key]) is not int or view[key] not in dict(seen)):
            conv.changed()
    if "skipMemory" in view:
        if view["skipMemory"] is not True:
            conv.changed()
        options["skipMemory"] = True
    rendered = []
    for ticket, ver in seen:
        params = [row["subject"], row["conversation"], row["epoch"], ticket, ver, row["created"]]
        sql = """SELECT 1 FROM conversation_renderings r
                 JOIN conversation_turns t ON t.id=r.turn
                 WHERE t.subject=? AND t.conversation=? AND t.epoch=? AND t.ticket=?
                   AND r.version=? AND r.presented<?"""
        if view.get("page"):
            # A changed item re-signs the page without changing the answer.
            # The unique rendering keeps the first sequence for that answer.
            receipt = view["quotation"] if "quotation" in view and ticket == view["reply"] else view
            sql += " AND r.page=? AND r.generation=? AND r.window=? AND r.sequence<=?"
            params.extend((receipt["page"], str(row["cursor_revision"]), receipt["window"], receipt["sequence"]))
        if db.execute(sql + " LIMIT 1", params).fetchone():
            rendered.append(ticket)
    options["webRendered"] = rendered
    if "detached" in view:
        if view["detached"] is not True or "reply" in view or "focus" in view:
            conv.changed()
        return seen, None, "detached"
    if view["window"]:
        # A lone old window cannot establish current context, even if the
        # browser retained an old signature while a new list was displayed.
        return [], None, "unavailable" if "reply" in view else "unavailable_view"
    key = "reply" if "reply" in view else "focus" if "focus" in view else None
    return seen, view.get(key), key
