"""Revalidate both endpoints and resume an existing trusted interaction once."""

from . import conversation_pending
from . import conversations as conv
from .conversation_tasks import (
    _JOIN,
    _active,
    _authorize,
    _check,
    _pending_scopes,
    _reply,
    _require,
)
from .store_transactions import store_transaction
from .task_state_rules import ACTIVE_TASK_STATUSES


def _validate(db, service, claim, task):
    _active(db, claim)
    _check(db, service, task)
    _require(
        db.execute(
            """SELECT 1 FROM agent_tasks t JOIN agent_task_coordinator_leases l
            ON t.task_id=l.task_id WHERE t.task_id=? AND t.user_subject=? AND t.current_interaction_id IS ?
            AND t.status IN ('waiting_user','active','running') AND l.agent_host=?
            AND l.host_instance_id=? AND l.version=? AND l.state='active'""",
            (
                task["task_id"],
                task["subject"],
                task["current_interaction_id"],
                task["host"],
                task["instance"],
                task["lease_version"],
            ),
        ).fetchone()
    )


def _original(service, claim, task, token, scopes):
    subject, tid = task["subject"], task["task_id"]
    with service.tasks._connect() as db:
        original = conv.endpoints(db, subject)[task["endpoint"]]["credential"]
        registered = db.execute(
            """SELECT registration_id,host_version FROM agent_host_registrations
            WHERE user_subject=? AND agent_host=? AND host_instance_id=? AND token_id=?""",
            (subject, task["host"], task["instance"], original),
        ).fetchone()
    for credential in {token, original}:
        _authorize(service, subject, credential, scopes)
    _require(registered)
    registration = service.require_host_registration(
        user_subject=subject,
        agent_host=task["host"],
        host_instance_id=task["instance"],
        host_version=registered["host_version"],
        minimum_level="L3",
    )
    _require(registration["registrationId"] == registered["registration_id"])
    with store_transaction(service.tasks) as db:
        _validate(db, service, claim, task)
        # Renew only the frozen registration. The caller never takes over its lease.
        service.host_contract.acquire_coordinator_lease(
            task_id=tid,
            user_subject=subject,
            host_instance_id=task["instance"],
            agent_host=task["host"],
            expected_version=task["lease_version"],
            lease_seconds=600,
            connection=db,
        )
    service.validate_host_call_context(
        user_subject=subject,
        task_id=tid,
        endpoint_id=task["endpoint"],
        registration=registration,
        require_coordinator_lease=True,
        expected_lease_version=task["lease_version"],
    )
    return registration


def _recover_preparation(service, subject, token, claim, task, still_active):
    tid = task["task_id"]
    command = service.tasks.get_task(tid, user_subject=subject)["summary"]["command"]
    if command["state"] != "pending":
        return None
    scopes = _pending_scopes(service, command)
    registration = _original(service, claim, task, token, scopes)
    return conversation_pending.recover(
        service, subject, tid, registration, task["lease_version"], still_active=still_active
    )


def resume(service, subject, token, claim, action, code, still_active, *, day=None):
    row = claim.row
    with store_transaction(service.tasks) as db:
        _active(db, claim)
        query = _JOIN + " WHERE b.subject=? AND b.conversation=? AND b.epoch=?"
        params = (subject, row["conversation"], row["epoch"])
        if day:
            query += " AND b.kind='fill' AND b.log_date=?"
            params += (day,)
        elif code:
            query += " AND b.code=?"
            params += (code.upper(),)
        else:
            query += " AND b.kind IN ('single','batch','fill','preview') AND t.status IN ('active','running','waiting_user')"
        found = db.execute(query + " LIMIT 2", params).fetchall()
        if len(found) != 1:
            return {
                "reply": "请从当前共享会话中选择一项任务，发送「继续原任务」或「查看原任务」并附上该任务的八位编号。"
            }
        task = found[0]
        tid = task["task_id"]
        _check(db, service, task)
        db.execute("INSERT INTO conversation_task_turns VALUES(?,?)", (row["id"], tid))
    iid = task["current_interaction_id"]
    if action == "查看" or task["status"] not in ACTIVE_TASK_STATUSES or task["kind"] == "query":
        return _reply(service, claim, tid)
    service.require_task_result_access(user_subject=subject, task_id=tid)
    if not iid:
        message = None
        if task["kind"] in ("single", "batch") and task["status"] == "active":
            message = _recover_preparation(service, subject, token, claim, task, still_active)
        return _reply(service, claim, tid, message)
    args = {"user_subject": subject, "interaction_id": iid}
    _require(service.tasks.task_id_for_interaction(iid, user_subject=subject) == tid)
    scopes = service.interaction_required_scopes(**args)
    _, _, interaction = service._load_interaction(**args)
    readiness = interaction.get("resume") or {}
    # A chat command never supplies fields or authorizes a write. Only resume the
    # exact completed trusted interaction still bound to this original task.
    if (
        interaction["state"] != "completed"
        or readiness.get("ready") is not True
        or readiness.get("completed") is True
    ):
        return _reply(service, claim, tid)
    _original(service, claim, task, token, scopes)
    _require(still_active())
    # The last preflight and reservation are one transaction. A failed check
    # does not consume the interaction. After reservation only observation is safe.
    with store_transaction(service.tasks) as db:
        _validate(db, service, claim, task)
        claimed = db.execute(
            "INSERT OR IGNORE INTO conversation_resumptions VALUES(?,?,'started')", (tid, iid)
        ).rowcount
    if not claimed:
        return _reply(service, claim, tid)
    state = "uncertain"
    try:
        service.resume_interaction(**args)
        state = "observed"
    except Exception:  # noqa: BLE001 - the commit boundary may have been crossed
        state = "uncertain"
    finally:
        with store_transaction(service.tasks) as db:
            db.execute(
                "UPDATE conversation_resumptions SET state=? WHERE task_id=? AND interaction=?",
                (state, tid, iid),
            )
    return _reply(service, claim, tid)
