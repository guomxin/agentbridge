"""One-time cancellation of an unsubmitted card from the authenticated Workspace only."""
import hmac
import time
from datetime import datetime

from . import conversation_context as context
from . import conversation_controls as controls
from . import conversation_tasks as tasks
from . import conversations as conv
from .field_submissions import _submission_from_row

_DISABLED = "共享任务操作已暂停。请在工作台核对原任务。"


def _generation(routes, turn, task):
    return conv.digest(*(routes[key]["generation"] for key in (turn["endpoint"], task["endpoint"])))


def issue(db, row, task, source):
    """Reissue supersedes any previous challenge. The chat text contains no credential."""
    if not controls.enabled("task-actions"):
        return _DISABLED
    routes = conv.endpoints(db, row["subject"])
    tid = task["task_id"]
    expires = min(time.time() + 300, datetime.fromisoformat(source["expires_at"]).timestamp())
    version = conv.digest(context._task_version(db, tid), source["schema_hash"], source["expires_at"])
    db.execute("""UPDATE conversation_task_cancellations SET state='superseded'
        WHERE subject=? AND conversation=? AND epoch=? AND task_id=? AND state='pending'""",
        (row["subject"], row["conversation"], row["epoch"], tid))
    db.execute("""INSERT INTO conversation_task_cancellations VALUES(?,?,?,?,?,?,?,?,?,'pending')""",
        (row["id"], row["subject"], row["conversation"], row["epoch"], tid, task["current_interaction_id"],
         version, _generation(routes, row, task), expires))
    name = {"single": "OA 单项", "batch": "OA 批量", "fill": "日志填报", "controlled": "未提交核对卡"}[task["kind"]]
    return (f"待确认取消{name}，版本 {version[:8]}。请在工作台本会话中确认，最长 5 分钟且不超过原卡有效期。"
            "确认后原核对卡失效，取消不可撤销。当前尚未取消，不会提交业务。")


def _pending(db, turn):
    return db.execute("""SELECT * FROM conversation_task_cancellations
        WHERE turn=? AND state='pending' AND expires>?""", (turn, time.time())).fetchone()


def _proof(db, record, revision):
    key = db.execute("SELECT secret FROM conversation_context_keys WHERE singleton=1").fetchone()[0]
    return hmac.digest(key, conv.digest("cancel", tuple(record), revision).encode(), "sha256").hex()


def projection(db, turn, task, revision):
    if not task.get("canCancel") or not controls.enabled("task-actions"):
        return None
    record = _pending(db, turn["id"])
    if not record or record["task_id"] != task["taskId"]:
        return None
    source = _source(db, task["taskId"], record)
    if not source:
        return None
    return dict(proof=_proof(db, record, revision), expires=record["expires"], version=record["version"][:8])


def _source(db, tid, record):
    source = db.execute("""SELECT f.* FROM field_submissions f JOIN interactions i ON i.resource_id=f.submission_id
        JOIN agent_tasks t ON t.current_interaction_id=i.interaction_id AND t.user_subject=f.user_subject
        WHERE t.task_id=? AND t.current_interaction_id=? AND t.user_subject=? AND f.state='pending'""",
        (tid, record["interaction"], record["subject"])).fetchone()
    if source and record["version"] == conv.digest(
            context._task_version(db, tid), source["schema_hash"], source["expires_at"]):
        return source


def decide(db, subject, routes, body, service):
    """The Workspace POST is authenticated, CSRF-protected and already holds BEGIN IMMEDIATE."""
    from . import conversation_lifecycle as cards

    action = None
    if body.get("action") == "cancelItem":
        from . import conversation_web_items
        action = conversation_web_items.verify(db, service, subject, body)
    status = conv.cursor(db, subject)
    cid, ticket = status["active"], body.get("ticket")
    proof = body.get("proof")
    accept = body["decision"] == "confirm" if action else body.get("confirm")
    if (not controls.enabled("task-actions") or not cid or cid != body.get("conversationId")
            or status["revision"] != body.get("expectedRevision") or not conv.available(db, cid, routes)
            or type(ticket) is not int or not 0 < ticket < 2**63 or type(accept) is not bool
            or not isinstance(proof, str) or not proof.isascii()):
        conv.changed()
    turn = db.execute("""SELECT t.* FROM conversation_turns t JOIN conversations c
        ON t.subject=c.subject AND t.conversation=c.id AND t.epoch=c.epoch
        WHERE t.subject=? AND t.conversation=? AND t.ticket=? AND t.state='answered'""",
        (subject, cid, ticket)).fetchone()
    record = action or (turn and _pending(db, turn["id"]))
    if not record or not action and not hmac.compare_digest(proof, _proof(db, record, status["revision"])):
        conv.changed()
    tid = record["task_id"]
    task = db.execute(tasks._JOIN + """ WHERE b.task_id=? AND b.subject=? AND b.conversation=? AND b.epoch=?""",
                      (tid, subject, cid, turn["epoch"])).fetchone()
    if not task or not action and (context._link(db, turn["id"]) != tid
            or record["generation"] != _generation(routes, turn, task)):
        conv.changed()
    if accept:
        try:
            tasks._check(db, service, task)
            checked = cards._card(db, task)
            if not checked or checked[1]:
                conv.changed()
            source = (service.field_submissions._select(db, checked[0]["submission_id"])
                      if action else _source(db, tid, record))
            if not source or checked[0]["submission_id"] != source["submission_id"]:
                conv.changed()
            service.field_submissions._verify_integrity(source, include_values=False)
            card = _submission_from_row(source, include_values=False)
            profile, scopes, plan = cards._authority(service, task, card)
            token = routes[turn["endpoint"]]["credential"]
            cards._verify(db, service, task, card, profile, token, scopes, plan)
            registration = db.execute("""SELECT r.host_version, r.registration_id,
                    julianday(l.expires_at)<=julianday('now') AS expired
                FROM agent_task_coordinator_leases l
                JOIN agent_host_registrations r ON r.user_subject=l.user_subject AND r.agent_host=l.agent_host
                  AND r.host_instance_id=l.host_instance_id
                WHERE l.task_id=? AND l.user_subject=? AND l.agent_host=? AND l.host_instance_id=?
                  AND l.version=? AND l.state='active' AND r.token_id=?""",
                (tid, subject, task["host"], task["instance"], task["lease_version"],
                 routes[task["endpoint"]]["credential"])).fetchone()
            if not registration or registration["expired"] is None:
                conv.changed()
            verified = service.require_host_registration(user_subject=subject, agent_host=task["host"],
                host_instance_id=task["instance"], host_version=registration["host_version"],
                minimum_level="L3", touch_last_seen=False)
            if verified["registrationId"] != registration["registration_id"]:
                conv.changed()
            if registration["expired"]:
                # The card can outlive a short coordinator lease. Renew only
                # the verified original owner, atomically with cancellation.
                service.host_contract.acquire_coordinator_lease(
                    task_id=tid, user_subject=subject, host_instance_id=task["instance"],
                    agent_host=task["host"], expected_version=task["lease_version"], connection=db)
        except (ValueError, KeyError, PermissionError):
            conv.changed()
    if action:
        now = time.time()
        if db.execute("""UPDATE conversation_actions SET state=?,revision=revision+1,sealed=NULL,updated=?
                WHERE action_id=? AND revision=? AND state='waiting' AND expires>?""",
                ("canceled" if accept else "rejected", now, action["action_id"], action["revision"], now)).rowcount != 1:
            conv.changed()
        if accept:
            db.execute("""UPDATE conversation_actions SET state='canceled',revision=revision+1,sealed=NULL,updated=?
                WHERE task_id=? AND interaction_id=? AND kind IN ('card','cancellation') AND state='waiting'""",
                (now, tid, task["current_interaction_id"]))
    elif db.execute("""UPDATE conversation_task_cancellations SET state=?
            WHERE turn=? AND state='pending' AND expires>?""",
            ("confirmed" if accept else "declined", turn["id"], time.time())).rowcount != 1:
        conv.changed()
    if accept:
        if plan:
            service.task_plans.cancel(plan["plan_id"], user_subject=subject, reason="user_canceled", connection=db)
        service.field_submissions.supersede(card["submission_id"], user_subject=subject,
                                            pending_only=True, connection=db)
        service.tasks.cancel_task(task_id=tid, user_subject=subject, reason="user_canceled_unsubmitted_task",
                                  causation_ref=task["current_interaction_id"], connection=db)
        if action:
            from .conversation_actions import record_effect
            target = conv.digest(tid, task["current_interaction_id"])
            record_effect(db, subject, action["action_id"], target, "agentbridge_task_cancel",
                          action["request_hash"], state="completed")
    return {"canceled": accept}
