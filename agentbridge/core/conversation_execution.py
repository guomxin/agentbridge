"""Dispatch only new, explicitly approved shared interactions. Never replay a claim."""

import logging
import threading

from . import conversations as conv, task_expiry
from .conversation_controls import enabled
from .conversation_task_scope import _available, managed
from .store_transactions import store_transaction


def enqueue(db, subject, tid, iid):
    """Called inside the decision transaction, never on a page read or receipt retry."""
    if not managed(db, subject, tid):
        return
    db.execute(
        """INSERT OR IGNORE INTO conversation_resumptions(task_id,interaction,state)
        SELECT t.task_id,i.interaction_id,'queued' FROM agent_tasks t
        JOIN conversation_business_tasks b ON b.task_id=t.task_id AND b.subject=t.user_subject
        JOIN conversations c ON c.id=b.conversation AND c.subject=b.subject AND c.epoch=b.epoch
        JOIN task_interactions l ON l.task_id=t.task_id AND l.user_subject=t.user_subject
        JOIN interactions i ON i.interaction_id=l.interaction_id AND i.user_subject=t.user_subject
        JOIN write_authorizations a ON a.authorization_id=i.resource_id AND a.user_subject=i.user_subject
        WHERE t.task_id=? AND t.user_subject=? AND t.current_interaction_id=? AND i.interaction_id=?
          AND t.current_operation_id=a.prepare_operation_id AND i.operation_id=a.prepare_operation_id
          AND i.interaction_type='execution_authorization' AND a.state='approved'
          AND a.consumed_at IS NULL AND a.commit_operation_id IS NULL
          AND b.kind IN ('single','batch','fill','controlled')""",
        (tid, subject, iid, iid),
    )


def unclaimed_paired_decision(db, task, authorization):
    from .conversation_notifications import live_chat

    subject, tid = task["user_subject"], task["task_id"]
    if not managed(db, subject, tid):
        return False
    row = db.execute(
        """SELECT b.conversation,r.interaction FROM conversation_business_tasks b
        JOIN conversation_resumptions r ON r.task_id=b.task_id
        JOIN interactions i ON i.interaction_id=r.interaction AND i.user_subject=b.subject
        JOIN business_draft_decisions d ON d.authorization_id=i.resource_id AND d.user_subject=b.subject
            AND d.task_id=b.task_id AND d.endpoint_id=?
        WHERE b.subject=? AND b.task_id=? AND b.endpoint=? AND i.resource_id=?
            AND i.interaction_type='execution_authorization' AND r.state IN ('queued','blocked')""",
        (
            authorization["decided_endpoint_id"],
            subject,
            tid,
            task["origin_endpoint_id"],
            authorization["authorization_id"],
        ),
    ).fetchone()
    if not row or not row[0]:
        return False
    routes = conv.endpoints(db, subject)
    endpoints = {task["origin_endpoint_id"], authorization["decided_endpoint_id"]}
    if not endpoints <= conv.members(db, row[0]).keys() or not conv.available(db, row[0], routes):
        return False
    channels = {routes[e]["channel"]: e for e in endpoints}
    from . import conversation_heads, conversation_task_views
    decider = authorization["decided_endpoint_id"]
    if (conversation_heads.enabled(db, subject) and routes[decider]["channel"] == "telegram"
            and conversation_task_views.unclaimed_decision(db, subject, tid, decider, row["interaction"],
                                                            authorization["decided_at"])):
        return True
    return channels.keys() == {"web", "telegram"} and live_chat(
        db, subject, tid, channels["telegram"], web=channels["web"]
    )


def authority(db, task):
    """The original registration and the deciding endpoint must still be members."""
    from .conversation_tasks import _require

    subject, cid = task["subject"], task["conversation"]
    routes = conv.endpoints(db, subject)
    _require(enabled("task-actions") and enabled("presentation-use") and cid)
    _require(conv.available(db, cid, routes))
    members = conv.members(db, cid)
    row = db.execute(
        """SELECT a.decided_endpoint_id FROM conversation_business_tasks b
        JOIN conversations c ON c.id=b.conversation AND c.epoch=b.epoch AND c.subject=b.subject
        JOIN agent_tasks t ON t.task_id=b.task_id AND t.user_subject=b.subject
        JOIN interactions i ON i.interaction_id=t.current_interaction_id AND i.user_subject=b.subject
        JOIN write_authorizations a ON a.authorization_id=i.resource_id AND a.user_subject=b.subject
        WHERE b.task_id=? AND b.subject=? AND b.conversation=? AND b.epoch=?
        AND i.interaction_id=? AND i.interaction_type='execution_authorization'
        AND i.operation_id=a.prepare_operation_id AND t.current_operation_id=i.operation_id
        AND a.state='approved' AND a.decided_at IS NOT NULL AND a.commit_operation_id IS NULL
        AND a.consumed_at IS NULL AND julianday(a.expires_at)>julianday('now')""",
        (task["task_id"], subject, cid, task["epoch"], task["current_interaction_id"]),
    ).fetchone()
    _require(row and task["endpoint"] in members)
    from . import conversation_heads
    if conversation_heads.enabled(db, subject):
        _require(row[0])
        endpoint = row[0]
    else:
        endpoint = row[0] or task["endpoint"]
    _require(endpoint in members)
    if routes[endpoint]["channel"] == "telegram":
        from .conversation_notifications import live_chat

        _require(live_chat(db, subject, task["task_id"], endpoint,
                           interaction=task["current_interaction_id"], decision=True))
    return routes[endpoint]["credential"]


def retry_item(db, service, subject, body):
    """Only an authenticated click on the current, unclaimed authorization can requeue it."""
    from . import conversation_web_items
    from .conversation_tasks import _JOIN, _check

    item = conversation_web_items.verify(db, service, subject, body)
    task = db.execute(_JOIN + """ WHERE b.task_id=? AND b.subject=? AND b.conversation=?
        AND t.status IN ('waiting_user','active','running')""", (item["task_id"], subject, body["conversationId"])).fetchone()
    if not task:
        conv.changed()
    try:
        authority(db, task)
        _check(db, service, task)
    except PermissionError:
        conv.changed()
    if not db.execute("""UPDATE conversation_resumptions SET state='queued'
            WHERE task_id=? AND interaction=? AND state='blocked'""",
            (item["task_id"], task["current_interaction_id"])).rowcount:
        conv.changed()
    return {"state": "queued"}


def execute(service, tid, iid):
    from .conversation_resume import _original, _perform, _validate
    from .conversation_tasks import _JOIN, _require

    with service.tasks._connect() as db:
        db.execute("BEGIN")
        task = db.execute(_JOIN + " WHERE b.task_id=? AND t.current_interaction_id=?", (tid, iid)).fetchone()
        _require(task)
        token = authority(db, task)
    subject = task["subject"]
    args = dict(user_subject=subject, interaction_id=iid)
    service.require_task_result_access(user_subject=subject, task_id=tid)
    _require(service.tasks.task_id_for_interaction(iid, user_subject=subject) == tid)
    scopes = service.interaction_required_scopes(**args)
    _, _, interaction = service._load_interaction(**args)
    _require(
        interaction["state"] == "completed"
        and interaction["resume"]["ready"]
        and not interaction["resume"]["completed"]
    )
    _original(service, None, task, token, scopes)
    with store_transaction(service.tasks) as db:
        _validate(db, service, None, task)
        _require(authority(db, task) == token)
        if not db.execute(
            """UPDATE conversation_resumptions SET state='started'
            WHERE task_id=? AND interaction=? AND state='queued'""",
            (tid, iid),
        ).rowcount:
            return
    _perform(service, tid, iid, args)


def cycle(service, *, expire=True, after=0):
    """Only unclaimed decisions survive a restart. Expiry observation cannot dispatch."""
    with service.tasks._connect() as db:
        if not _available(db):
            return 0
        detached = task_expiry.detached_candidates(db, after) if expire else []
        jobs = list(
            db.execute("""SELECT task_id,interaction FROM conversation_resumptions
            WHERE state='queued' ORDER BY rowid LIMIT 16""")
        )
        expired = (
            list(
                db.execute("""SELECT t.user_subject,i.interaction_id FROM conversation_business_tasks b
            JOIN agent_tasks t ON t.task_id=b.task_id AND t.user_subject=b.subject
            JOIN interactions i ON i.interaction_id=t.current_interaction_id AND i.user_subject=b.subject
            LEFT JOIN write_authorizations a ON i.interaction_type='execution_authorization'
                AND a.authorization_id=i.resource_id AND a.user_subject=b.subject
            WHERE t.status='waiting_user' AND b.conversation IS NOT NULL
            AND (julianday(i.expires_at)<=julianday('now') OR a.state IN ('rejected','expired','superseded'))
            AND a.commit_operation_id IS NULL AND NOT EXISTS (
                SELECT 1 FROM conversation_resumptions r WHERE r.task_id=t.task_id
                AND r.interaction=i.interaction_id AND r.state IN ('started','uncertain'))
            ORDER BY t.updated_at LIMIT 32""")
            )
            if expire
            else []
        )
    for tid, iid in jobs:
        try:
            execute(service, tid, iid)
        except Exception:
            # Nothing after 'started' can be returned to the dispatch queue.
            with store_transaction(service.tasks) as db:
                db.execute(
                    """UPDATE conversation_resumptions SET state='blocked'
                    WHERE task_id=? AND interaction=? AND state='queued'""",
                    (tid, iid),
                )
            logging.getLogger(__name__).warning("Shared authorization could not be dispatched")
    for subject, iid in expired:
        try:
            service.get_interaction(user_subject=subject, interaction_id=iid)
        except (KeyError, ValueError, PermissionError, RuntimeError):
            continue
    for task in detached:
        try:
            task_expiry.observe_detached(service, task)
        except (KeyError, ValueError, PermissionError, RuntimeError):
            logging.getLogger(__name__).warning("Detached card expiry could not be verified")
    return detached[-1]["position"] if detached else 0


class Worker:
    def __init__(self, service):
        self.service = service
        self.stop_event = threading.Event()
        self.thread = threading.Thread(target=self.run, name="shared-interactions", daemon=True)

    def run(self):
        iteration = after = 0
        while not self.stop_event.is_set():
            try:
                if iteration % 10 == 0:
                    after = cycle(self.service, after=after)
                else:
                    cycle(self.service, expire=False)
            except Exception:
                logging.getLogger(__name__).warning("Shared interaction check unavailable")
            iteration += 1
            self.stop_event.wait(1)

    def start(self):
        self.thread.start()

    def stop(self):
        self.stop_event.set()
        self.thread.join(timeout=10)
