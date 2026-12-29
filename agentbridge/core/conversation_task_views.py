"""An explicit continuation may mint one endpoint's view of one existing step.

The task, coordinator and interaction remain at their origin. A request is
bound before sending the answer. Receipt retries and subsequent task events
cannot move it to another endpoint or silently substitute the next step.
"""

import time

from . import conversation_heads as heads
from . import conversations as conv
from . import telegram_notification_delivery as delivery
from .endpoint_instances import instance_key


def initialize(db):
    db.executescript("""
        CREATE TABLE IF NOT EXISTS conversation_task_views(
            task_id TEXT NOT NULL, interaction TEXT NOT NULL, endpoint TEXT NOT NULL,
            turn TEXT NOT NULL UNIQUE, proof TEXT NOT NULL, expires TEXT NOT NULL,
            PRIMARY KEY(task_id, interaction, endpoint));
    """)


def _consumer(db, row):
    consumer = db.execute("""SELECT * FROM telegram_notification_consumers
        WHERE subject=? AND endpoint_id=? AND protocol=?
        AND julianday(activated_at)<=julianday(?, 'unixepoch')""",
        (row["subject"], row["endpoint"], delivery.MODE, row["created"])).fetchone()
    if consumer and (consumer["host"], consumer["instance"]) == instance_key(row["host"], row["instance"]):
        return consumer


def _proof(db, row, consumer, iid):
    subject, cid, eid = row["subject"], row["conversation"], row["endpoint"]
    if not consumer:
        return
    routes = conv.endpoints(db, subject)
    if not heads.access(db, cid, routes, eid) or routes[eid]["credential"] != consumer["token_id"]:
        return
    grant = db.execute("SELECT revision FROM user_business_grants WHERE user_subject=?", (subject,)).fetchone()
    if not grant:
        return
    return conv.digest(subject, cid, row["epoch"], row["id"], iid, routes[eid]["generation"], grant[0],
                       *(consumer[k] for k in ("source", "endpoint_id", "host", "instance",
                                                 "token_id", "pair_proof", "endpoint_hash", "activated_at")))


def request(db, service, row, revision):
    from .conversation_tasks import _authorize

    if not revision or row["channel"] != "telegram" or not heads.enabled(db, row["subject"]):
        return
    item = db.execute("""SELECT b.task_id,i.interaction_id,i.expires_at
        FROM conversation_task_turns l JOIN conversation_business_tasks b USING(task_id)
        JOIN agent_tasks t ON b.task_id=t.task_id AND b.subject=t.user_subject
            AND b.endpoint=t.origin_endpoint_id AND b.host=t.agent_host
        JOIN agent_task_coordinator_leases k ON k.task_id=t.task_id AND k.user_subject=t.user_subject
            AND k.state='active' AND k.agent_host=b.host AND k.host_instance_id=b.instance AND k.version=b.lease_version
        JOIN interactions i ON i.interaction_id=t.current_interaction_id AND i.user_subject=t.user_subject
        JOIN task_interactions a ON a.interaction_id=i.interaction_id AND a.task_id=t.task_id
            AND a.user_subject=t.user_subject
        WHERE l.turn=? AND b.subject=? AND b.conversation=? AND b.epoch=?
        AND NOT EXISTS(SELECT 1 FROM conversation_actions x WHERE x.turn=l.turn)
        AND (b.endpoint!=? OR b.kind='controlled')
        AND b.kind IN ('single','batch','fill','controlled') AND i.interaction_type IN ('business_input','execution_authorization')
        AND t.status='waiting_user' AND a.last_state='pending' AND julianday(i.expires_at)>julianday('now')""",
        (row["id"], row["subject"], row["conversation"], row["epoch"], row["endpoint"])).fetchone()
    if not item:
        return
    tid, iid, expires = item
    if revision != conv.digest(tid, iid)[:16]:
        return
    consumer = _consumer(db, row)
    proof = _proof(db, row, consumer, iid)
    if not proof:
        return
    scopes = service.interaction_required_scopes(user_subject=row["subject"], interaction_id=iid)
    original = db.execute("SELECT endpoint FROM conversation_business_tasks WHERE task_id=?", (tid,)).fetchone()
    _authorize(service, row["subject"], conv.endpoints(db, row["subject"])[original[0]]["credential"], scopes)
    _authorize(service, row["subject"], consumer["token_id"], scopes)
    db.execute("""INSERT INTO conversation_task_views VALUES(?,?,?,?,?,?)
        ON CONFLICT(task_id, interaction, endpoint) DO UPDATE SET
            turn=excluded.turn, proof=excluded.proof, expires=excluded.expires
        WHERE conversation_task_views.proof != excluded.proof
           OR NOT EXISTS (SELECT 1 FROM conversation_turns t
                          WHERE t.id=conversation_task_views.turn AND t.state='answered')""",
               (tid, iid, row["endpoint"], row["id"], proof, expires))


def pin(db, row, items):
    """Fix action positions and the receiving consumer before any Telegram send."""
    from . import conversation_actions as actions, conversation_presentation as presentation

    presentation.freeze(db, row["id"], items)
    consumer = _consumer(db, row)
    for item in items:
        if item["kind"] == "file" or db.execute("""SELECT 1 FROM conversation_item_receipts
            WHERE action_id=? AND turn=? AND endpoint=? AND generation=? AND kind=?""",
            (item["action_id"], row["id"], row["endpoint"], row["paired"], item["kind"])).fetchone():
            continue
        proof = None
        if item["kind"] in ("card", "login") and (iid := item["interaction_id"]):
            proof = _proof(db, row, consumer, iid)
            if not proof:
                continue
        actions.ensure_receipt(db, item, row["endpoint"], row["paired"], proof=proof)


def refresh(db, tid, iid):
    """The original coordinator can supersede a step without moving its destination."""
    from . import conversation_actions as actions

    step = db.execute("""SELECT i.expires_at FROM interactions i JOIN agent_tasks t
        ON t.current_interaction_id=i.interaction_id AND i.user_subject=t.user_subject
        WHERE t.task_id=? AND i.interaction_id=?""", (tid, iid)).fetchone()
    if not step:
        return
    previous = db.execute("""SELECT t.*,a.action_id,a.interaction_id,r.proof,r.generation,r.delivery_id
        FROM conversation_actions a JOIN conversation_turns t ON t.id=a.turn
        LEFT JOIN conversation_item_receipts r ON r.action_id=a.action_id AND r.revision=a.revision
            AND r.turn=t.id AND r.endpoint=t.endpoint
        WHERE a.task_id=? AND a.kind IN ('card','login') AND a.state IN ('waiting','expired')
            AND a.interaction_id!=?""",
        (tid, iid)).fetchall()
    for row in previous:
        # Only the task's newly issued current interaction can replace an expired card.
        db.execute("""UPDATE conversation_actions SET revision=revision+1,state='waiting',interaction_id=?,expires=?,updated=?
            WHERE action_id=?""", (iid, delivery.actions._date(step[0]).timestamp(), time.time(), row["action_id"]))
        db.execute("""UPDATE telegram_notification_deliveries SET state='revoked'
            WHERE delivery_id=? AND state IN ('pending','leased','retry_wait')""", (row["delivery_id"],))
        db.execute("""UPDATE conversation_item_receipts SET state='revoked',updated=?
            WHERE action_id=? AND state='pending'""", (time.time(), row["action_id"]))
        if row["channel"] != "telegram" or not row["proof"]:
            continue
        consumer = _consumer(db, row)
        if _proof(db, row, consumer, row["interaction_id"]) == row["proof"]:
            item = next(a for a in actions.rows(db, row["id"]) if a["action_id"] == row["action_id"])
            actions.ensure_receipt(db, item, row["endpoint"], row["generation"], proof=_proof(db, row, consumer, iid))


def _bound(db, tid, endpoint, interaction, terminal, as_of, *, read_result=False):
    from . import conversation_presentation as presentation

    for row in db.execute("""SELECT t.*,r.proof,r.delivery_id,r.action_id,r.revision,a.interaction_id,
            q.current_interaction_id
        FROM conversation_actions a JOIN conversation_item_receipts r ON r.action_id=a.action_id
            AND r.turn=a.turn AND r.revision=a.revision AND r.kind=a.kind
        JOIN conversation_business_tasks b ON b.task_id=a.task_id
        JOIN agent_tasks q ON q.task_id=b.task_id AND q.user_subject=b.subject
            AND q.origin_endpoint_id=b.endpoint AND q.agent_host=b.host
        JOIN conversations c ON c.id=b.conversation AND c.subject=b.subject AND c.epoch=b.epoch
        JOIN conversation_directory d ON d.conversation=c.id AND d.archived=0
        JOIN conversation_turns t ON t.id=r.turn AND t.subject=c.subject AND t.conversation=c.id AND t.epoch=c.epoch
        JOIN conversation_members m ON m.conversation=c.id AND m.endpoint=t.endpoint AND m.generation=r.generation
        JOIN interactions i ON i.interaction_id=a.interaction_id AND i.user_subject=q.user_subject
        JOIN task_interactions x ON x.interaction_id=i.interaction_id AND x.task_id=q.task_id AND x.user_subject=b.subject
        WHERE a.task_id=? AND a.kind IN ('card','login') AND t.state='answered'
        AND t.channel='telegram' AND t.endpoint=r.endpoint
        AND (? IS NULL OR t.endpoint=?) AND (b.kind IN ('single','batch','fill','controlled')
            AND i.interaction_type IN ('business_input','execution_authorization')
            OR b.kind='login' AND i.interaction_type='credential' AND t.endpoint=b.endpoint)
        AND (? OR (a.interaction_id=? AND (a.state='waiting' OR
            (? AND a.kind='card' AND r.state='presented' AND a.state=q.status
             AND q.status IN ('succeeded','failed','outcome_unknown','canceled')))
            AND r.state NOT IN ('revoked','expired','rejected')
            AND r.expires>? AND julianday(i.expires_at)>julianday(COALESCE(?,'now'))
            AND EXISTS(SELECT 1 FROM agent_task_coordinator_leases k WHERE k.task_id=b.task_id
                AND k.state='active' AND k.agent_host=b.host AND k.host_instance_id=b.instance
                AND k.user_subject=b.subject AND k.version=b.lease_version)))""",
        (tid, endpoint, endpoint, terminal, interaction, read_result,
         delivery.actions._date(as_of).timestamp() if as_of else time.time(), as_of)):
        # Combined approval replaces the pending input with a decided
        # authorization in the same transaction. Only its proven parent
        # can supply the decision endpoint; a different wait cannot.
        current = row["current_interaction_id"]
        if not terminal and current != interaction and (
                not current or decision_source(db, row["subject"], tid, row["endpoint"], current) != interaction):
            continue
        consumer = _consumer(db, row)
        if (row["proof"] == _proof(db, row, consumer, row["interaction_id"])
                and presentation.origin(db, row)):
            yield row, consumer


def destinations(db, tid, *, endpoint=None, interaction=None, terminal=False, as_of=None, read_result=False):
    """Recheck the original membership and the requesting endpoint on every use."""
    yield from _bound(db, tid, endpoint, interaction, terminal, as_of, read_result=read_result)
    for row in db.execute("""SELECT t.*,v.proof,v.interaction
        FROM conversation_task_views v JOIN conversation_task_turns l ON l.turn=v.turn AND l.task_id=v.task_id
        JOIN conversation_business_tasks b ON b.task_id=l.task_id
        JOIN agent_tasks a ON a.task_id=b.task_id AND a.user_subject=b.subject
            AND a.origin_endpoint_id=b.endpoint AND a.agent_host=b.host
        JOIN conversations c ON c.id=b.conversation AND c.subject=b.subject AND c.epoch=b.epoch
        JOIN conversation_directory d ON d.conversation=c.id AND d.archived=0
        JOIN conversation_turns t ON t.id=l.turn AND t.subject=c.subject AND t.conversation=c.id AND t.epoch=c.epoch
        WHERE v.task_id=? AND t.state='answered' AND t.endpoint=v.endpoint AND t.channel='telegram'
        AND (? IS NULL OR v.endpoint=?) AND (? OR (v.interaction=?
          AND julianday(v.expires)>julianday(COALESCE(?,'now'))))""",
        (tid, endpoint, endpoint, terminal, interaction, as_of)):
        consumer = _consumer(db, row)
        if terminal and heads.paused(db, row["subject"], row["endpoint"]):
            continue
        if row["proof"] == _proof(db, row, consumer, row["interaction"]):
            yield row, consumer


def unclaimed_decision(db, subject, tid, endpoint, interaction, decided_at):
    """Historical evidence of the deciding card, never used to serve or
    execute an expired view. All current memberships still have to match."""
    original = decision_source(db, subject, tid, endpoint, interaction)
    if not decided_at or original == interaction:
        return False
    return any(row["subject"] == subject and row["created"] <= delivery.actions._date(decided_at).timestamp()
               for row, _ in destinations(db, tid, endpoint=endpoint, interaction=original, as_of=decided_at))


def decision_source(db, subject, tid, endpoint, iid):
    """A combined review and decision (or a chained OA warning confirmation)
    creates a new authorization interaction. Only immutable draft receipts and
    verified parent-operation links can prove which original step authorized it."""
    import json
    from .write_authorizations import _json_hash

    current = iid
    for _ in range(5):
        child = db.execute("""SELECT w.prepare_operation_id,w.plan_json,w.plan_hash
            FROM interactions a JOIN task_interactions l
              ON l.user_subject=a.user_subject AND l.interaction_id=a.interaction_id AND l.task_id=?
            JOIN write_authorizations w ON w.user_subject=a.user_subject AND w.authorization_id=a.resource_id
            WHERE a.user_subject=? AND a.interaction_type='execution_authorization' AND a.interaction_id=?""",
            (tid, subject, current)).fetchone()
        if not child or _json_hash(child["plan_json"]) != child["plan_hash"]:
            break
        try:
            plan = json.loads(child["plan_json"])
        except ValueError:
            break
        parent_id = plan.get("_business_draft_parent_authorization") or plan.get("_validation_parent_authorization")
        if not parent_id:
            break
        parent = db.execute("""SELECT a.interaction_id FROM write_authorizations w
            JOIN interactions a ON a.user_subject=w.user_subject AND a.resource_id=w.authorization_id
              AND a.interaction_type='execution_authorization'
            JOIN task_interactions l ON l.user_subject=a.user_subject AND l.interaction_id=a.interaction_id
              AND l.task_id=?
            WHERE w.user_subject=? AND w.authorization_id=? AND w.commit_operation_id=?""",
            (tid, subject, parent_id, child["prepare_operation_id"])).fetchone()
        if not parent or parent[0] == current:
            break
        current = parent[0]
    receipt = db.execute("""SELECT i.interaction_id FROM business_draft_decisions d
        JOIN interactions i ON i.user_subject=d.user_subject AND i.resource_id=d.source_submission_id
            AND i.interaction_type='business_input'
        JOIN task_interactions l ON l.user_subject=d.user_subject AND l.interaction_id=i.interaction_id
            AND l.task_id=d.task_id
        JOIN interactions a ON a.user_subject=d.user_subject AND a.resource_id=d.authorization_id
            AND a.interaction_type='execution_authorization' AND a.interaction_id=d.interaction_id
        JOIN write_authorizations w ON w.user_subject=a.user_subject AND w.authorization_id=a.resource_id
            AND w.decided_at IS NOT NULL AND w.state!='pending' AND w.decided_endpoint_id IS d.endpoint_id
        WHERE d.task_id=? AND d.user_subject=? AND (? IS NULL OR d.endpoint_id=?) AND d.interaction_id=?""",
        (tid, subject, endpoint, endpoint, current)).fetchone()
    return receipt[0] if receipt else current
