"""Shared web -> one paired Telegram destination via the existing receipted text consumer."""

import json
import time
from uuid import uuid4
from hashlib import sha256

from . import conversations as conv, conversation_heads as heads, workspace_query_delivery as query, workspace_text_delivery as text
from .conversation_controls import enabled
from .chat_mirror import public_mirror_text
from .commit_notifications import mark_transaction_change
from .endpoint_instances import endpoint_instances


def initialize(db):
    db.executescript("""
        CREATE TABLE IF NOT EXISTS conversation_mirrors(
            turn TEXT PRIMARY KEY, destination TEXT NOT NULL, generation TEXT NOT NULL,
            policy INTEGER NOT NULL, mode TEXT NOT NULL, label TEXT NOT NULL,
            paused INTEGER NOT NULL DEFAULT 0);
        CREATE TABLE IF NOT EXISTS conversation_mirror_settings(
            conversation TEXT NOT NULL, instance TEXT NOT NULL, mode TEXT NOT NULL,
            PRIMARY KEY(conversation,instance));
        CREATE TABLE IF NOT EXISTS conversation_mirror_tasks(
            task TEXT PRIMARY KEY, turn TEXT NOT NULL, status TEXT NOT NULL, revision TEXT NOT NULL);
        CREATE INDEX IF NOT EXISTS conversation_mirror_endpoint ON conversation_mirrors(destination,paused);
    """)


def policy(db, subject, routes, body, item):
    mode = body.get("mode")
    if (
        not enabled("shared-mirror")
        or mode not in ("all", "results", "off")
        or type(body.get("syncRevision")) is not int
        or item["sync_revision"] != body["syncRevision"]
    ):
        conv.changed()
    members = conv.members(db, item["id"])
    if mode != "off" and not any(routes.get(e, {}).get("channel") == "telegram" for e in members):
        raise ValueError("请先在创建时选择本人已配对的 Telegram 入口。")
    modes = body.get("modes", {})
    if not isinstance(modes, dict):
        conv.changed()
    eligible = {routes[e]["instanceId"] for e in members if routes.get(e, {}).get("channel") == "telegram"}
    if set(modes) - eligible or any(m not in ("off", "all", "results") for m in modes.values()):
        conv.changed()
    db.execute("DELETE FROM conversation_mirror_settings WHERE conversation=?", (item["id"],))
    db.executemany(
        "INSERT INTO conversation_mirror_settings VALUES(?,?,?)",
        [(item["id"], i, m) for i, m in modes.items()],
    )
    db.execute(
        """UPDATE conversation_directory SET sync=?,sync_revision=sync_revision+1,
        sync_after=COALESCE((SELECT MAX(ticket) FROM conversation_turns),0) WHERE conversation=?""",
        (mode, item["id"]),
    )


def pin(db, turn, routes):
    from .conversation_context import can_send
    if not enabled("shared-mirror") or not can_send(db, turn):
        return
    row = db.execute(
        """SELECT t.*,c.title,COALESCE(s.mode,d.sync) mode,d.sync_revision FROM conversation_turns t
        JOIN conversations c ON c.id=t.conversation AND c.epoch=t.epoch
        JOIN conversation_directory d ON d.conversation=c.id
        LEFT JOIN conversation_mirror_settings s ON s.conversation=c.id AND s.instance=t.instance
        WHERE t.id=? AND t.channel='web' AND d.archived=0 AND COALESCE(s.mode,d.sync) IN ('all','results')
        AND t.ticket>d.sync_after""",
        (turn,),
    ).fetchone()
    if not row:
        return
    members = conv.members(db, row["conversation"])
    targets = [
        e
        for e in members
        if routes.get(e, {}).get("channel") == "telegram"
        and (routes[e]["hostType"], routes[e]["instanceId"]) == (row["host"], row["instance"])
    ]
    if len(targets) != 1:
        return
    eid = targets[0]
    pointer = conv.cursor(db, row["subject"], eid)
    if (heads.paused(db, row["subject"], eid) or
            (not heads.enabled(db, row["subject"]) and pointer["revision"] and not pointer["active"])):
        return
    candidate = (eid, row["host"], routes[eid]["credential"])
    if not query._pin_destination(
        db, turn, row["subject"], row["endpoint"], [candidate], endpoint_instances(db, row["subject"])
    ):
        return
    from .conversation_directory import title

    try:
        label = title(row["title"])
    except ValueError:
        label = "共享会话"
    db.execute(
        "INSERT INTO conversation_mirrors VALUES(?,?,?,?,?,?,0)",
        (turn, eid, members[eid], row["sync_revision"], row["mode"], label),
    )


def _source(db, turn):
    from .conversation_context import can_send
    if not can_send(db, turn):
        return
    return db.execute(
        """SELECT t.*,m.label,m.destination,m.generation,m.mode FROM conversation_mirrors m
        JOIN conversation_turns t ON t.id=m.turn JOIN conversations c ON c.id=t.conversation
        AND c.subject=t.subject AND c.epoch=t.epoch JOIN conversation_directory d ON c.id=d.conversation
        WHERE m.turn=? AND m.mode IN ('all','results') AND m.paused=0 AND d.archived=0 AND d.sync_revision=m.policy
        AND t.ticket>d.sync_after""",
        (turn,),
    ).fetchone()


def _stamp(db, tid, status):
    from .task_state_rules import ACTIVE_TASK_STATUSES
    if status not in ACTIVE_TASK_STATUSES:
        return status
    # Store only a version. Card text is recomputed at each send check.
    row = db.execute("""SELECT t.current_interaction_id,b.current_ordinal,b.succeeded_count,b.failed_count,
            l.last_state,r.state FROM agent_tasks t
        LEFT JOIN task_batches b ON b.parent_task_id=t.task_id
        LEFT JOIN task_interactions l ON l.task_id=t.task_id AND l.interaction_id=t.current_interaction_id
        LEFT JOIN conversation_resumptions r ON r.task_id=t.task_id AND r.interaction=t.current_interaction_id
        WHERE t.task_id=?""", (tid,)).fetchone()
    return status + "|" + conv.digest(*row)


def _content(db, source, kind, *, task_id=None):
    from . import conversation_media as media

    if kind == "status":
        from .conversation_turns import failure_notice
        if source["state"] == "stopped":
            return failure_notice(db, source) or text.STATUS["stopped"]
        return None
    if kind == "update":
        from .conversation_tasks import _STATUS

        task = db.execute(
            """SELECT w.status AS stamp,a.status,w.task FROM conversation_mirror_tasks w
            JOIN agent_tasks a ON a.task_id=w.task
            JOIN conversation_business_tasks b ON b.task_id=w.task AND b.subject=? AND b.conversation=?
            WHERE w.turn=? AND w.task=?""",
            (source["subject"], source["conversation"], source["id"], task_id),
        ).fetchone()
        if task and task["status"] in _STATUS and task["stamp"] == _stamp(db, task["task"], task["status"]):
            from . import conversation_cards
            from .conversation_tasks import _JOIN
            original = db.execute(_JOIN + " WHERE b.task_id=?", (task["task"],)).fetchone()
            if not original:
                return
            if result := conversation_cards.result_text(db, original):
                return result
            card = conversation_cards.describe(db, original, task["status"])
            return " · ".join(filter(None, ("办理进度", card["progress"], card["label"]))) + "。"
        return
    if source["state"] != "answered" or media.restricted(db, source["id"]):
        return None
    if (
        kind == "user"
        and db.execute(
            """SELECT 1 FROM conversation_task_turns l
        JOIN conversation_business_tasks b ON l.task_id=b.task_id
        WHERE l.turn=? AND b.kind!='query'""",
            (source["id"],),
        ).fetchone()
    ):
        return
    value = source["prompt" if kind == "user" else "answer"]
    if not public_mirror_text(value) or (kind == "user" and source["mode"] != "all"):
        return None
    return value


def project(db, turn):
    """Freeze parts once. A queue entry contains hashes and ranges, never a new copy of the text."""
    if not enabled("shared-mirror"):
        return
    source = _source(db, turn)
    if source is None:
        return
    if source["state"] == "answered":
        db.execute(
            """INSERT OR IGNORE INTO conversation_mirror_tasks
            SELECT a.task_id,l.turn,a.status,0 FROM conversation_task_turns l
            JOIN agent_tasks a ON a.task_id=l.task_id JOIN conversation_business_tasks b ON b.task_id=a.task_id
            WHERE l.turn=? AND b.kind!='query' AND b.endpoint=? AND a.status IN ('active','waiting_user')""",
            (turn, source["endpoint"]),
        )
        db.execute(
            """INSERT OR IGNORE INTO conversation_mirror_tasks
            SELECT a.task_id,act.turn,a.status,0 FROM conversation_actions act
            JOIN agent_tasks a ON a.task_id=act.task_id JOIN conversation_business_tasks b ON b.task_id=a.task_id
            WHERE act.turn=? AND act.kind IN ('card','login') AND b.kind!='query'
              AND b.endpoint=? AND a.status IN ('active','waiting_user')""",
            (turn, source["endpoint"]),
        )
        for entry in db.execute("SELECT task,status FROM conversation_mirror_tasks WHERE turn=?", (turn,)).fetchall():
            if "|" not in entry["status"]:
                db.execute("UPDATE conversation_mirror_tasks SET status=? WHERE turn=? AND task=?",
                           (_stamp(db, entry["task"], entry["status"]), turn, entry["task"]))
    pin = {"question_id": turn}
    for kind in ("user", "assistant", "status"):
        value = _content(db, source, kind)
        if (
            value
            and not db.execute(
                "SELECT 1 FROM workspace_text_deliveries WHERE question_id=? AND kind=?", (turn, kind)
            ).fetchone()
        ):
            text._record(db, pin, str(uuid4()), kind, turn, value)
    mark_transaction_change(db, user_subject=source["subject"], topics=("notifications", "conversation"))


def current(service, db, row):
    """Reauthorize at lease, issue and immediately before the adapter sends."""
    from . import conversation_decisions as decisions, conversation_oa_notice

    if not enabled("shared-mirror"):
        return None
    if row["kind"] == conversation_oa_notice.KIND:
        return conversation_oa_notice.current(db, service, row)
    source = _source(db, row["question_id"])
    shared_login_read = bool(
        source
        and source["channel"] == "telegram"
        and source["endpoint"] == row["endpoint_id"]
        and source["request_key"].startswith("shared-login-read:")
        and (
            heads.enabled(db, source["subject"])
            or conv.cursor(db, source["subject"], source["endpoint"])["active"] == source["conversation"]
        )
        and db.execute(
            """SELECT 1 FROM telegram_notification_consumers WHERE subject=?
            AND endpoint_id=? AND source=? AND token_id=?""",
            (row["subject"], row["endpoint_id"], row["source"], row["token_id"]),
        ).fetchone()
    )
    if (
        not source
        or (heads.paused(db, source["subject"], source["destination"]) and not shared_login_read)
        or source["destination"] != row["endpoint_id"]
        or source["subject"] != row["subject"]
        or (source["endpoint"] != row["source"] and not shared_login_read)
        or source["instance"] != row["instance"]
        or source["host"] != row["host"]
        or row["request_id"] != source["id"]
    ):
        return None
    routes = conv.endpoints(db, row["subject"])
    # A fixed failure notice contains no model text. Stopped runs cannot
    # authorize answer content, even when the original pairing is intact.
    from .conversation_turns import failure_notice
    status_only = row["kind"] == "status" and failure_notice(db, source) is not None
    if (
        not conv.available(db, source["conversation"], routes)
        or conv.members(db, source["conversation"]).get(source["destination"]) != source["generation"]
        or (not status_only and not decisions.permitted(db, service, source, {"audience": "telegram"}))
    ):
        return None
    task_id = None
    if row["kind"] == "update":
        task = db.execute("SELECT task,status FROM conversation_mirror_tasks WHERE turn=? AND revision=?",
                          (source["id"], row["entry_id"])).fetchone()
        if not task or _notification_started(db, source, task["task"], task["status"]):
            return None
        task_id = task["task"]
    value = _content(db, source, row["kind"], task_id=task_id)
    if not value or sha256(value.encode()).hexdigest() != row["source_hash"]:
        return None
    part = value[row["part_start"] : row["part_end"]]
    if sha256(part.encode()).hexdigest() != row["part_hash"]:
        return None
    kind = {"user": "提问", "assistant": "回复", "status": "状态", "update": "任务进度"}[row["kind"]]
    index = f" {row['part_index']}/{row['part_count']}" if row["part_count"] > 1 else ""
    # Never freeze a derived business label into an outbox entry. Keep the
    # original label if the owner has since renamed the conversation.
    label = source["label"]
    if not status_only:
        named = db.execute(
            """SELECT c.*,d.source FROM conversations c JOIN conversation_directory d ON c.id=d.conversation
               WHERE c.id=? AND c.subject=? AND c.epoch=? AND c.title=? AND d.source='auto'""",
            (source["conversation"], source["subject"], source["epoch"], label),
        ).fetchone()
        if named:
            from .conversation_directory import display_title
            label = display_title(db, service, named, {"audience": "telegram"})
    return f"「{label}」· 工作台{kind}{index}\n{part}"


def receipt(db, row):
    """Only a complete ordered answer may attest the source version for an incoming reply."""
    if row["kind"] != "assistant" or row["part_index"] != row["part_count"]:
        return
    turn = row["question_id"]
    source = _source(db, turn)
    if not source or source["state"] != "answered":
        return
    parts = list(
        db.execute(
            """SELECT * FROM workspace_text_deliveries WHERE question_id=? AND entry_id=?
        ORDER BY part_index""",
            (turn, row["entry_id"]),
        )
    )
    ids = [p["receipt"] for p in parts]
    answer = source["answer"]
    if (
        len(ids) != row["part_count"]
        or not all(ids)
        or sorted(set(ids)) != ids
        or any(
            p["state"] != "sent"
            or p["part_index"] != i + 1
            or p["part_count"] != len(ids)
            or p["source_hash"] != sha256(answer.encode()).hexdigest()
            or p["part_start"] != (parts[i - 1]["part_end"] if i else 0)
            or p["part_hash"] != sha256(answer[p["part_start"] : p["part_end"]].encode()).hexdigest()
            for i, p in enumerate(parts)
        )
        or parts[-1]["part_end"] != len(answer)
    ):
        return
    eid, generation = source["destination"], source["generation"]
    if db.execute(
        """SELECT 1 FROM conversation_presentations WHERE surface=? AND generation=?
        AND message_id IN (SELECT value FROM json_each(?))""",
        (eid, generation, json.dumps(ids)),
    ).fetchone():
        return
    version = db.execute("SELECT version FROM conversation_turn_contexts WHERE turn=?", (turn,)).fetchone()
    if not version or not version[0]:
        return
    when = time.time()
    db.executemany(
        "INSERT INTO conversation_presentations VALUES(?,?,?,?,?,?)",
        [(turn, eid, generation, n, when, version[0]) for n in ids],
    )
    db.execute(
        "INSERT INTO conversation_delivery_groups VALUES(?,?,?,?,?,?,?)",
        (
            turn,
            eid,
            generation,
            version[0],
            json.dumps(ids),
            sha256(answer.strip().encode()).hexdigest(),
            when,
        ),
    )


def reply_conflict(db, route, reply, cid):
    if not db.execute(
        "SELECT 1 FROM conversation_mirrors WHERE destination=? LIMIT 1", (route["id"],)
    ).fetchone():
        return
    result = db.execute(
        """SELECT t.conversation,d.kind,d.question_id FROM workspace_text_deliveries d
        JOIN conversation_mirrors m ON m.turn=d.question_id JOIN conversation_turns t ON t.id=m.turn
        WHERE m.destination=? AND d.receipt=? AND d.state='sent'""",
        (route["id"], reply),
    ).fetchone()
    if not result:
        return
    if result["conversation"] != cid:
        return "这条消息来自另一个会话。请用 /threads 选择原会话后再回复，当前会话未改变。"
    if (
        result["kind"] != "assistant"
        or not db.execute(
            """SELECT 1 FROM conversation_presentations
        WHERE turn=? AND surface=? AND message_id=?""",
            (result["question_id"], route["id"], reply),
        ).fetchone()
    ):
        return "请回复已完整送达的原答复，或先在工作台查看原文。本次未操作。"


def owns_terminal(db, subject, tid, endpoint):
    """The original web projection owns this task and destination, even
    when a later private request to see the card added a second view."""
    return bool(db.execute("""SELECT 1 FROM conversation_mirror_tasks w
        JOIN conversation_mirrors m ON m.turn=w.turn
        JOIN workspace_query_destinations p ON p.question_id=w.turn AND p.endpoint_id=m.destination
        WHERE w.task=? AND p.subject=? AND m.destination=? AND m.paused=0""", (tid, subject, endpoint)).fetchone())


def _notification_started(db, source, task, status):
    # A pre-upgrade sender may already have crossed the send boundary. An
    # unknown receipt owns this exact outcome too. A later verified correction
    # (for example, unknown -> succeeded) is a different fact.
    return bool(db.execute("""SELECT 1 FROM telegram_notification_deliveries d
        JOIN task_events e ON e.event_id=d.event_id AND e.task_id=d.task_id
        WHERE d.subject=? AND d.task_id=? AND d.endpoint_id=? AND d.kind='public_status'
        AND d.state IN ('sending','sent','unknown') AND CASE e.event_type
            WHEN 'task.completed' THEN 'succeeded' WHEN 'task.operation.succeeded' THEN 'succeeded'
            WHEN 'task.failed' THEN 'failed' WHEN 'task.operation.failed' THEN 'failed'
            WHEN 'task.canceled' THEN 'canceled' WHEN 'task.interaction.expired' THEN 'expired'
            WHEN 'task.operation.outcome_unknown' THEN 'outcome_unknown' END=?""",
        (source["subject"], task, source["destination"], status)).fetchone())


def has_terminal_changes(db, subject, endpoint):
    if not enabled("shared-mirror"):
        return False
    if not db.execute("SELECT 1 FROM sqlite_master WHERE name='conversation_mirror_tasks'").fetchone():
        return False
    return bool(
        db.execute(
            """SELECT 1 FROM conversation_mirror_tasks w
            JOIN workspace_query_destinations p ON w.turn=p.question_id
            JOIN agent_tasks a ON w.task=a.task_id
            WHERE a.status NOT IN ('active','running','waiting_user')
              AND a.status!=w.status AND p.subject=? AND p.endpoint_key=?
            LIMIT 1""",
            (subject, endpoint),
        ).fetchone()
    )


def changes(db, subject, endpoint):
    if not enabled("shared-mirror"):
        return
    if not db.execute("SELECT 1 FROM sqlite_master WHERE name='conversation_mirror_tasks'").fetchone():
        return
    for item in db.execute(
        """SELECT w.*,a.status latest FROM conversation_mirror_tasks w
        JOIN workspace_query_destinations p ON w.turn=p.question_id
        JOIN agent_tasks a ON w.task=a.task_id
        WHERE a.status!=w.status AND p.subject=? AND p.endpoint_key=?""",
        (subject, endpoint),
    ).fetchall():
        latest = _stamp(db, item["task"], item["latest"])
        if latest == item["status"]:
            continue
        revision = str(uuid4())
        if not db.execute(
            """UPDATE conversation_mirror_tasks SET status=?,revision=?
            WHERE task=? AND status=?""",
            (latest, revision, item["task"], item["status"]),
        ).rowcount:
            continue
        source = _source(db, item["turn"])
        # The private card already signals each new decision. Mirror the final
        # result once, without flooding the chat with internal transitions.
        from .task_state_rules import ACTIVE_TASK_STATUSES
        if item["latest"] in ACTIVE_TASK_STATUSES:
            continue
        if not source or _notification_started(db, source, item["task"], item["latest"]):
            continue
        value = _content(db, source, "update", task_id=item["task"])
        if value:
            text._record(db, {"question_id": item["turn"]}, revision, "update", item["turn"], value)
