"""One navigation decision per authenticated subject. No shared read or write authority."""

import json
import time

from . import conversations as conv
from .commit_notifications import mark_transaction_change


def initialize(db):
    # Additive only. Do not convert a possibly incomplete route map while the
    # services are starting. Activation below runs in one authenticated transaction.
    db.executescript("""
        CREATE TABLE IF NOT EXISTS account_conversation_heads(
            subject TEXT PRIMARY KEY, active TEXT, epoch INTEGER, revision INTEGER NOT NULL,
            changed INTEGER NOT NULL, origin TEXT, source_message INTEGER, choosing INTEGER NOT NULL,
            CHECK((active IS NULL)=(epoch IS NULL)));
        CREATE TABLE IF NOT EXISTS conversation_head_upgrades(subject TEXT PRIMARY KEY);
        CREATE TABLE IF NOT EXISTS conversation_switches(
            subject TEXT NOT NULL, origin TEXT NOT NULL, request TEXT NOT NULL, fingerprint TEXT NOT NULL,
            expected INTEGER NOT NULL, previous TEXT, target TEXT, epoch INTEGER,
            revision INTEGER, reason TEXT NOT NULL, created REAL NOT NULL,
            PRIMARY KEY(subject,origin,request), UNIQUE(subject,revision));
        CREATE TABLE IF NOT EXISTS conversation_tg_watermarks(
            subject TEXT NOT NULL, endpoint TEXT NOT NULL, generation TEXT NOT NULL,
            message INTEGER NOT NULL, issued INTEGER NOT NULL, accepted REAL NOT NULL,
            PRIMARY KEY(subject,endpoint,generation));
        CREATE TABLE IF NOT EXISTS conversation_delivery_pauses(
            subject TEXT NOT NULL, endpoint TEXT NOT NULL, paused INTEGER NOT NULL,
            PRIMARY KEY(subject,endpoint));
        CREATE TABLE IF NOT EXISTS conversation_head_choices(
            subject TEXT NOT NULL, endpoint TEXT NOT NULL, code TEXT NOT NULL, revision INTEGER NOT NULL,
            PRIMARY KEY(subject,endpoint,code));
        CREATE TABLE IF NOT EXISTS conversation_turn_bindings(
            turn TEXT PRIMARY KEY, generation TEXT NOT NULL, surface TEXT NOT NULL, preference TEXT);
        CREATE INDEX IF NOT EXISTS conversation_switches_created
            ON conversation_switches(created);
        CREATE INDEX IF NOT EXISTS conversation_switches_subject_created
            ON conversation_switches(subject, created);
        INSERT OR IGNORE INTO conversation_head_upgrades
            SELECT subject FROM conversation_cursors c
            WHERE (c.active IS NOT NULL OR (c.surface!='web' AND c.surface NOT LIKE 'page:%')
                   OR EXISTS(SELECT 1 FROM conversations t WHERE t.subject=c.subject))
              AND NOT EXISTS(SELECT 1 FROM account_conversation_heads h WHERE h.subject=c.subject);
        INSERT OR IGNORE INTO conversation_delivery_pauses
            SELECT c.subject,c.surface,1 FROM conversation_cursors c
            JOIN conversation_head_upgrades u ON u.subject=c.subject
            WHERE c.surface!='web' AND c.surface NOT LIKE 'page:%' AND c.active IS NULL AND c.revision>0;
    """)


def enabled(db, subject):
    return bool(db.execute("""SELECT 1 FROM sqlite_master WHERE type='table'
              AND name='account_conversation_heads'""").fetchone() and
                db.execute("SELECT 1 FROM account_conversation_heads WHERE subject=?", (subject,)).fetchone())


def pending(db, subject):
    return bool(db.execute("SELECT 1 FROM conversation_head_upgrades WHERE subject=?", (subject,)).fetchone())


def waiting(db, subject):
    """A disconnected registration must not reopen unmanaged chat."""
    return pending(db, subject) or bool(db.execute(
        "SELECT 1 FROM conversation_hosts WHERE subject=? LIMIT 1", (subject,)).fetchone())


def paused(db, subject, eid):
    if not db.execute("""SELECT 1 FROM sqlite_master WHERE type='table'
                        AND name='conversation_delivery_pauses'""").fetchone():
        return False
    row = db.execute("SELECT paused FROM conversation_delivery_pauses WHERE subject=? AND endpoint=?",
                     (subject, eid)).fetchone()
    return bool(row and row[0])


def pause(db, subject, eid, value):
    db.execute("INSERT OR REPLACE INTO conversation_delivery_pauses VALUES(?,?,?)", (subject, eid, value))
    if value:
        from .business_watch_authority import invalidate_destination
        invalidate_destination(db, subject, eid)
        db.execute("""UPDATE conversation_mirrors SET paused=1 WHERE destination=? AND turn IN
                      (SELECT id FROM conversation_turns WHERE subject=?)""", (eid, subject))
        # A resume is prospective. Leave user-requested interaction cards and
        # any already started delivery intact, including unknown send results.
        if db.execute("SELECT 1 FROM sqlite_master WHERE name='telegram_notification_deliveries'").fetchone():
            db.execute("""UPDATE telegram_notification_deliveries SET state='revoked'
                WHERE subject=? AND endpoint_id=? AND kind='public_status'
                  AND state IN ('pending','leased','retry_wait','awaiting_card_receipt')
                  AND task_id IN (SELECT task_id FROM conversation_business_tasks WHERE subject=?)""",
                (subject, eid, subject))
    mark_transaction_change(db, user_subject=subject, topics=("conversation",))


def access(db, cid, routes, eid=None):
    if not conv.available(db, cid, routes):
        return False
    group = conv.members(db, cid)
    return (eid in group and conv._matches(routes.get(eid), group[eid])) if eid else any(
        routes.get(e, {}).get("channel") == "web" for e in group
    )


def activate(db, subject, routes):
    """One-time migration. The legacy cursor, membership and ledgers stay immutable."""
    if enabled(db, subject) or not routes:
        return
    from .conversation_pages import _valid

    selected = {}
    for row in db.execute("""SELECT p.surface,p.active,p.revision,p.changed,c.epoch,d.archived,w.login
            FROM conversation_cursors p LEFT JOIN conversation_pages w
            ON w.subject=p.subject AND w.surface=p.surface
            LEFT JOIN conversations c ON c.id=p.active AND c.subject=p.subject
            LEFT JOIN conversation_directory d ON d.conversation=c.id WHERE p.subject=?""", (subject,)):
        surface = row["surface"]
        if surface.startswith("page:") and not _valid(db, subject, row["login"]):
            continue
        web = surface == "web" or surface.startswith("page:")
        if not row["active"]:
            if not web and row["revision"]:
                pause(db, subject, surface, True)
            continue
        if row["archived"] == 0 and access(db, row["active"], routes, None if web else surface):
            selected[row["active"]] = row["epoch"]
    # Only the former current channel, matching pairing and epoch prove that an
    # unbound pre-upgrade intake was still valid. Never resurrect a stale run.
    from . import conversation_decisions as decisions
    for turn in db.execute("""SELECT t.* FROM conversation_turns t
          JOIN conversation_cursors p ON p.subject=t.subject AND p.surface=t.endpoint
            AND p.active=t.conversation AND p.revision=t.cursor_revision
          JOIN conversations c ON c.id=t.conversation AND c.subject=t.subject AND c.epoch=t.epoch
          WHERE t.subject=? AND t.channel='telegram' AND t.state IN ('queued','running')
            AND t.deadline>?""", (subject, time.time())):
        if access(db, turn["conversation"], routes, turn["endpoint"]):
            db.execute("INSERT OR IGNORE INTO conversation_turn_bindings VALUES(?,?,?,?)",
                       (turn["id"], routes[turn["endpoint"]]["generation"], turn["endpoint"],
                        json.dumps(decisions.preference(db, turn["conversation"]))))
            db.execute("INSERT OR IGNORE INTO conversation_bound_turns VALUES(?,?)",
                       (turn["id"], turn["endpoint"]))
    active, epoch = next(iter(selected.items())) if len(selected) == 1 else (None, None)
    # Use a new revision even if an old page selected the same conversation.
    maximum, changed = db.execute("""SELECT coalesce(max(revision),0),coalesce(max(changed),0)
        FROM conversation_cursors WHERE subject=?""", (subject,)).fetchone()
    revision = maximum + 1
    db.execute("INSERT INTO account_conversation_heads VALUES(?,?,?,?,?,NULL,NULL,?)",
               (subject, active, epoch, revision, changed, len(selected) > 1))
    db.execute("INSERT INTO conversation_switches VALUES(?,?,?,?,?,?,?,?,?,?,?)",
               (subject, "migration", "init", conv.digest(selected), maximum, None, active, epoch,
                revision, "migration", time.time()))
    db.execute("DELETE FROM conversation_head_upgrades WHERE subject=?", (subject,))
    db.execute("DELETE FROM conversation_choices WHERE subject=?", (subject,))


def cursor(db, subject, surface):
    row = db.execute("SELECT * FROM account_conversation_heads WHERE subject=?", (subject,)).fetchone()
    result = dict(row)
    if row["origin"] != surface:
        result["source_message"] = None
    return result


def selection(db, subject, routes):
    if not enabled(db, subject):
        return dict(activeId=None, epoch=None, revision=0, access="unavailable")
    status = cursor(db, subject, "web")
    cid = status["active"]
    state = "choose" if status["choosing"] else "empty"
    if cid:
        state = "active" if access(db, cid, routes) else "unavailable"
    visible = state == "active"
    result = dict(activeId=cid if visible else None, epoch=status["epoch"] if visible else None,
                  revision=status["revision"], access=state)
    if visible:
        # Changes within a topic do not move the account selection. Keep
        # the foreground read independent of message bodies and form data.
        scope = (cid, status["epoch"])
        turns = [tuple(row) for row in db.execute("""SELECT state, max(ticket)
                  FROM conversation_turns WHERE conversation=? AND epoch=?
                  AND state IN ('queued','running','answered') GROUP BY state ORDER BY state""", scope)]
        versions = [row[0] for row in db.execute("""SELECT t.version FROM conversation_business_tasks b
                    JOIN agent_tasks t ON t.task_id=b.task_id AND t.user_subject=b.subject
                    WHERE b.subject=? AND b.conversation=? AND b.epoch=? ORDER BY b.task_id""",
                    (subject, *scope))]
        revisions = db.execute(
            "SELECT title_revision, sync_revision FROM conversation_directory WHERE conversation=?",
            (cid,),
        ).fetchone()
        pauses = [eid for (eid,) in db.execute(
            "SELECT endpoint FROM conversation_delivery_pauses WHERE subject=? AND paused=1 ORDER BY endpoint",
            (subject,),
        ) if eid in routes and routes[eid]["channel"] == "telegram"]
        actions_state = [tuple(row) for row in db.execute(
            """SELECT a.action_id, a.state, a.revision FROM conversation_actions a
               JOIN conversation_turns t ON t.id=a.turn
               WHERE t.conversation=? AND t.epoch=? ORDER BY a.action_id""",
            scope,
        )]
        from .conversation_decisions import preference
        result["activity"] = conv.digest(turns, versions, tuple(revisions or (0, 0)), pauses, preference(db, cid), actions_state)
    return result


def approved(db, subject, routes):
    """A paired notification recipient does not by itself grant conversation access."""
    template = db.execute("SELECT members FROM conversation_templates WHERE subject=?", (subject,)).fetchone()
    # An invitation to one old conversation is not consent to read future ones.
    grants = json.loads(template[0]) if template else {}
    return [eid for eid, route in routes.items() if route["channel"] == "web"
            or conv._matches(route, grants.get(eid))]


def create(db, subject, routes, title=None, *, required=None):
    ids = approved(db, subject, routes)
    if required is not None and required not in ids:
        conv.changed()
    if not ids or required is None and not any(routes[e]["channel"] == "web" for e in ids):
        conv.changed()
    cid = conv.create(db, subject, title if title is not None else "新对话", routes, ids, activate_private=False)
    from .conversation_directory import template
    saved = template(db, subject, routes)
    if saved:
        db.execute("UPDATE conversation_directory SET sync=? WHERE conversation=?", (saved["mode"], cid))
    if title is None:
        db.execute("UPDATE conversation_directory SET source='placeholder' WHERE conversation=?", (cid,))
    return cid


def prepare(db, subject, origin, key, expected, payload):
    if not isinstance(key, str) or not 1 <= len(key) <= 128 or type(expected) is not int:
        conv.changed()
    fingerprint = conv.digest(expected, json.dumps(payload, sort_keys=True, separators=(",", ":")))
    row = db.execute("""SELECT fingerprint FROM conversation_switches
                      WHERE subject=? AND origin=? AND request=?""", (subject, origin, key)).fetchone()
    if row:
        if row[0] != fingerprint:
            conv.changed()
        return None
    old = cursor(db, subject, origin)
    if old["revision"] != expected:
        conv.changed()
    return subject, origin, key, fingerprint, expected, old["active"], old["epoch"]


def move(db, prepared, target, reason, message=None):
    subject, origin, key, fingerprint, expected, previous, old_epoch = prepared
    epoch = None
    if target:
        row = db.execute("""SELECT c.epoch FROM conversations c JOIN conversation_directory d
            ON d.conversation=c.id WHERE c.subject=? AND c.id=? AND d.archived=0""",
            (subject, target)).fetchone()
        if not row:
            conv.changed()
        epoch = row[0]
    now = time.time()
    changed = int(now)
    if message is not None:
        issued = db.execute("""SELECT issued FROM conversation_tg_watermarks
            WHERE subject=? AND endpoint=? AND message=? ORDER BY accepted DESC LIMIT 1""",
            (subject, origin, message)).fetchone()
        if not issued:
            conv.changed()
        changed = issued[0]
    revision = None
    if (previous, old_epoch) != (target, epoch):
        revision = expected + 1
        if not db.execute("""UPDATE account_conversation_heads
            SET active=?,epoch=?,revision=?,changed=max(changed,?),origin=?,source_message=?,choosing=0
            WHERE subject=? AND revision=?""", (target, epoch, revision, changed, origin,
                                                message, subject, expected)).rowcount:
            conv.changed()
    db.execute("INSERT INTO conversation_switches VALUES(?,?,?,?,?,?,?,?,?,?,?)",
               (subject, origin, key, fingerprint, expected, previous, target, epoch, revision, reason, now))
    mark_transaction_change(db, user_subject=subject, topics=("conversation",))


def accept_message(db, subject, route, number, issued):
    """Sequence numbers are local to a single private chat and pairing."""
    return bool(db.execute("""INSERT INTO conversation_tg_watermarks VALUES(?,?,?,?,?,?)
         ON CONFLICT(subject,endpoint,generation) DO UPDATE
         SET message=excluded.message,issued=max(conversation_tg_watermarks.issued,excluded.issued),
             accepted=excluded.accepted
         WHERE conversation_tg_watermarks.message<excluded.message
           AND conversation_tg_watermarks.issued<=excluded.issued+2""",
         (subject, route["id"], route["generation"], number, issued, time.time())).rowcount)
