"""Route new shared cards to the initiating private chat or its pinned Web mirror."""

import json
import time

from . import conversation_mirrors as mirrors
from . import conversations as conv, conversation_context as context
from . import conversation_heads as heads
from .commit_notifications import mark_transaction_change
from . import conversation_task_views as views
from . import telegram_notification_delivery as delivery
from .conversation_controls import enabled
from .endpoint_instances import endpoint_instances, instance_key

WAITING = "task.interaction.waiting"
TERMINAL = {
    "task.completed",
    "task.failed",
    "task.canceled",
    "task.operation.outcome_unknown",
    "task.operation.succeeded",
    "task.operation.failed",
    "task.interaction.expired",
}


def _destination(db, tid):
    if not enabled("presentation-use") or not enabled("task-actions"):
        return
    # Later references (including a different host) cannot move or reissue this card.
    origin = db.execute(
        """SELECT t.*,a.created_at task_created FROM conversation_task_turns l
        JOIN conversation_business_tasks b ON l.task_id=b.task_id
        JOIN agent_tasks a ON a.task_id=b.task_id AND a.user_subject=b.subject
            AND a.origin_endpoint_id=b.endpoint AND a.agent_host=b.host
        JOIN conversations c ON c.id=b.conversation AND c.subject=b.subject AND c.epoch=b.epoch
        JOIN conversation_directory d ON d.conversation=c.id AND d.archived=0
        JOIN conversation_turns t ON t.id=l.turn AND t.subject=c.subject AND t.conversation=c.id AND t.epoch=c.epoch
        WHERE l.task_id=? AND b.kind IN ('single','batch','fill','login')
        ORDER BY t.ticket LIMIT 1""",
        (tid,),
    ).fetchone()
    if not origin:
        origin = db.execute(
            """SELECT t.*,a.created_at task_created FROM conversation_actions act
            JOIN conversation_business_tasks b ON act.task_id=b.task_id
            JOIN agent_tasks a ON a.task_id=b.task_id AND a.user_subject=b.subject
                AND a.origin_endpoint_id=b.endpoint AND a.agent_host=b.host
            JOIN conversations c ON c.id=b.conversation AND c.subject=b.subject AND c.epoch=b.epoch
            JOIN conversation_directory d ON d.conversation=c.id AND d.archived=0
            JOIN conversation_turns t ON t.id=act.turn AND t.subject=c.subject AND t.conversation=c.id AND t.epoch=c.epoch
            WHERE act.task_id=? AND act.kind IN ('card','login') AND t.channel='web'
              AND b.kind IN ('single','batch','fill','login','controlled')
            ORDER BY t.ticket LIMIT 1""",
            (tid,),
        ).fetchone()
    if not origin or origin["state"] != "answered":
        return
    subject, eid = origin["subject"], origin["endpoint"]
    members = conv.members(db, origin["conversation"])
    if eid not in members:
        return
    if origin["channel"] == "web":
        source = mirrors._source(db, origin["id"]) if enabled("shared-mirror") else None
        if not source or members.get(source["destination"]) != source["generation"]:
            return
        eid = source["destination"]
    else:
        from .conversation_inbox import bound
        pointer = conv.cursor(db, subject, eid)
        if origin["channel"] != "telegram" or (
            not heads.enabled(db, subject) and
            pointer["active"] != origin["conversation"] and not bound(db, origin, pointer)
        ):
            return
    consumer = db.execute(
        """SELECT * FROM telegram_notification_consumers
        WHERE endpoint_id=? AND subject=? AND protocol=? AND julianday(activated_at)<=julianday(?)""",
        (eid, subject, delivery.MODE, origin["task_created"]),
    ).fetchone()
    if not consumer or (consumer["host"], consumer["instance"]) != instance_key(
        origin["host"], origin["instance"]
    ):
        return
    if (
        origin["channel"] == "web"
        and not db.execute(
            """SELECT 1 FROM workspace_query_destinations
        WHERE question_id=? AND source=? AND endpoint_id=? AND token_id=? AND pair_proof=? AND endpoint_hash=?""",
            (
                origin["id"],
                consumer["source"],
                eid,
                consumer["token_id"],
                consumer["pair_proof"],
                consumer["endpoint_hash"],
            ),
        ).fetchone()
    ):
        return
    return origin, consumer


def _target(db, tid, endpoint, *, interaction=None, terminal=False, read_result=False):
    if not enabled("presentation-use") or not enabled("task-actions"):
        return
    original = _destination(db, tid)
    if original and original[1]["endpoint_id"] == endpoint:
        return original
    return next(views.destinations(db, tid, endpoint=endpoint, interaction=interaction, terminal=terminal,
                                   read_result=read_result), None)


def live_chat(db, subject, tid, endpoint, *, web=None, interaction=None, decision=False, read_result=False):
    if decision and interaction and heads.enabled(db, subject):
        interaction = views.decision_source(db, subject, tid, endpoint, interaction)
    destination = _target(db, tid, endpoint, interaction=interaction, read_result=read_result)
    if not destination:
        return False
    origin, consumer = destination
    if (
        endpoint != consumer["endpoint_id"]
        or subject != origin["subject"]
        or web is not None
        and web != consumer["source"]
    ):
        return False
    if "action_id" in origin.keys() and (not origin["delivery_id"] or not context.can_send(db, origin["id"])):
        return False
    pair = delivery.pair(db, subject, consumer["source"], endpoint, endpoint_instances(db, subject))
    return bool(
        pair and pair[1] == consumer["pair_proof"] and pair[0]["_binding_hash"] == consumer["endpoint_hash"]
    )


def allowed(db, service, row):
    from . import conversation_decisions as decisions

    if row["kind"] == "public_status" and (
        heads.paused(db, row["subject"], row["endpoint_id"])
        or mirrors.owns_terminal(db, row["subject"], row["task_id"], row["endpoint_id"])
    ):
        return False
    pair = _target(db, row["task_id"], row["endpoint_id"], interaction=row["interaction_id"],
                   terminal=row["kind"] == "public_status")
    if not pair:
        return False
    origin, consumer = pair
    if not context.can_send(db, origin["id"]):
        return False
    if any(
        row[k] != consumer[k]
        for k in (
            "subject",
            "host",
            "instance",
            "source",
            "endpoint_id",
            "token_id",
            "pair_proof",
            "endpoint_hash",
        )
    ):
        return False
    routes = conv.endpoints(db, row["subject"])
    if "action_id" in origin.keys() and row["kind"] == "trusted_interaction":
        from . import conversation_tasks as tasks

        if origin["delivery_id"] != row["delivery_id"]:
            return False
        task = db.execute(tasks._JOIN + " WHERE b.task_id=?", (row["task_id"],)).fetchone()
        try:
            tasks._check(db, service, task)
            scopes = service.interaction_required_scopes(user_subject=row["subject"], interaction_id=row["interaction_id"])
            for eid in {task["endpoint"], row["endpoint_id"]}:
                tasks._authorize(service, row["subject"], routes[eid]["credential"], scopes)
        except (KeyError, PermissionError, ValueError):
            return False
    return (
        conv.available(db, origin["conversation"], routes)
        and routes[row["endpoint_id"]]["credential"] == row["token_id"]
        and decisions.permitted(db, service, origin, {"audience": "telegram"})
    )


def answered(db, turn):
    """The first wait is emitted during preparation, before an answer is committed."""
    from . import conversation_actions as actions, conversation_presentation as presentation

    items = actions.rows(db, turn)
    if items:
        row = db.execute("""SELECT t.*,json_extract(c.options,'$.paired') paired
            FROM conversation_turns t JOIN conversation_turn_contexts c ON c.turn=t.id
            WHERE t.id=? AND t.state='answered'""", (turn,)).fetchone()
        if not row:
            return
        if row["channel"] == "telegram":
            if not row["paired"]:
                return
            views.pin(db, row, items)
            if not presentation.origin(db, row):
                return
        elif row["channel"] == "web":
            if not enabled("shared-mirror") or not mirrors._source(db, turn):
                return
        else:
            return
        tasks = [i["task_id"] for i in items if i["kind"] in ("card","login") and i["interaction_id"]]
    else:
        tasks = [r[0] for r in db.execute("SELECT task_id FROM conversation_task_turns WHERE turn=?", (turn,))]
    for tid in tasks:
        event = db.execute("""SELECT e.* FROM task_events e JOIN agent_tasks a ON a.task_id=e.task_id
            WHERE e.task_id=? AND e.event_type=? AND json_extract(e.payload_json,'$.interactionId')=a.current_interaction_id
            ORDER BY e.rowid DESC LIMIT 1""", (tid, WAITING)).fetchone()
        if event:
            publish(db, tid, event["event_id"], WAITING, json.loads(event["payload_json"]), event["created_at"], turn=turn)


def publish(db, tid, event_id, kind, payload, created_at, *, turn=None):
    if ((kind != WAITING and kind not in TERMINAL) or
            not enabled("presentation-use") or not enabled("task-actions")):
        return
    if kind in ("task.operation.succeeded", "task.operation.failed"):
        # Preparation and individual batch operations are not final outcomes.
        task = db.execute("""SELECT b.kind,a.status FROM conversation_business_tasks b
            JOIN agent_tasks a USING(task_id) WHERE b.task_id=?""", (tid,)).fetchone()
        if not task or task["kind"] not in ("single","controlled") or task["status"] != kind.rsplit(".", 1)[-1]:
            return
    if kind == WAITING and not turn and (payload or {}).get("interactionId"):
        views.refresh(db, tid, payload["interactionId"])
    elif kind in TERMINAL:
        db.execute("""UPDATE conversation_actions SET state=(SELECT status FROM agent_tasks WHERE task_id=?),updated=?
            WHERE task_id=? AND kind IN ('card','login') AND state='waiting' AND EXISTS
            (SELECT 1 FROM agent_tasks WHERE task_id=? AND status IN ('succeeded','failed','canceled','outcome_unknown','expired'))""",
            (tid, time.time(), tid, tid))
    destinations = list(views.destinations(db, tid, interaction=(payload or {}).get("interactionId"),
                                           terminal=kind in TERMINAL))
    if pair := _destination(db, tid):
        destinations.append(pair)
    for origin, consumer in destinations:
        if (turn and origin["id"] != turn) or (kind != WAITING and origin["channel"] == "web"):
            continue  # The web mirror already tracks terminal changes.
        if context.can_send(db, origin["id"]):
            _send(db, tid, event_id, kind, payload, created_at, origin, consumer)


def _send(db, tid, event_id, kind, payload, created_at, origin, consumer):
    if kind in TERMINAL and (
        heads.paused(db, origin["subject"], consumer["endpoint_id"])
        or mirrors.owns_terminal(db, origin["subject"], tid, consumer["endpoint_id"])
    ):
        return
    if kind in TERMINAL and db.execute("""SELECT 1 FROM telegram_notification_deliveries d
        JOIN task_events e USING(event_id) WHERE d.task_id=? AND d.kind='public_status'
        AND d.endpoint_id=?
        AND e.event_type IN ('task.completed','task.failed','task.operation.succeeded','task.operation.failed')
        AND d.state NOT IN ('revoked','failed')""", (tid, consumer["endpoint_id"])).fetchone():
        return
    subject, eid = origin["subject"], consumer["endpoint_id"]
    event = dict(taskId=tid, eventId=event_id, eventType=kind, payload=payload)
    if consumer["host"] == "nanobot":
        target = db.execute(
            "SELECT account_id,external_subject FROM client_endpoints WHERE endpoint_id=?", (eid,)
        ).fetchone()
        grant = delivery.grant_generation(db, subject, consumer["instance"], *target)
        if grant:
            event["pairGeneration"] = grant["generation"]
    item = origin if kind == WAITING and "action_id" in origin.keys() else None
    if item and item["delivery_id"]:
        return
    delivery.enqueue(
        db,
        item=item,
        subject=subject,
        source=consumer["source"],
        endpoint=eid,
        event=event,
        ownership=endpoint_instances(db, subject),
        created_at=created_at,
    )
    mark_transaction_change(db, user_subject=subject, topics=("notifications",))
