"""Revalidate both endpoints and resume an existing trusted interaction once."""

from . import conversation_pending
from . import conversations as conv
from .conversation_tasks import (
    _active,
    _authorize,
    _check,
    _pending_scopes,
    _reply,
    _require,
)
from .store_transactions import store_transaction
from .task_state_rules import ACTIVE_TASK_STATUSES


def _validate(db, service, claim, task, *, allow_expired=False, review_endpoint=None):
    if claim is not None:
        _active(db, claim)
    renewed = None
    try:
        _check(db, service, task, dispatch=claim is None)
    except PermissionError:
        if not review_endpoint or claim is not None or task["kind"] not in ("single", "batch"):
            raise
        # Only a fresh owner click may renew access to an undecided original.
        from .conversation_task_import import _identity
        from .conversation_task_scope import review_binding
        from .conversation_tool_operations import renewed_review
        subject, tid, iid = task["subject"], task["task_id"], task["current_interaction_id"]
        stamp = conv.digest(_identity(db, subject, tid, "oa"), review_endpoint, iid)
        _require(review_binding(db, subject, tid, iid).get("oaReview") == stamp)
        _, renewed = renewed_review(db, service, task)
    _require(
        db.execute(
            """SELECT 1 FROM agent_tasks t JOIN agent_task_coordinator_leases l
            ON t.task_id=l.task_id WHERE t.task_id=? AND t.user_subject=? AND t.current_interaction_id IS ?
            AND (t.status IN ('waiting_user','active','running')
                 OR (? AND t.status IN ('expired','failed','partially_succeeded'))) AND l.agent_host=?
            AND l.host_instance_id=? AND l.version=? AND l.state='active'""",
            (
                task["task_id"],
                task["subject"],
                task["current_interaction_id"],
                allow_expired,
                task["host"],
                task["instance"],
                task["lease_version"],
            ),
        ).fetchone()
    )
    return renewed


def _original(service, claim, task, token, scopes, *, allow_expired=False):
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
        _validate(db, service, claim, task, allow_expired=allow_expired)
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
        service,
        subject,
        tid,
        registration,
        task["lease_version"],
        still_active=still_active,
    )


def resume(
    service,
    subject,
    token,
    claim,
    action,
    code,
    still_active,
    *,
    day=None,
    family=None,
    hours=None,
    explicit_resume=False,
    style=None,
    wording=None,
):
    from . import conversation_followups, conversation_lifecycle

    row = claim.row
    with store_transaction(service.tasks) as db:
        _active(db, claim)
        _require(row["subject"] == subject)
        from . import conversation_heads
        if (family == "oa" and action in ("继续", "续办") and "待办" not in claim.message
                and conversation_heads.enabled(db, subject)):
            family = None
        task = conversation_followups.choose(
            db, service, row, action, family=family, code=code, day=day,
            named_hours=wording and wording.named_hours,
        )
        tid = task["task_id"]
        db.execute("INSERT INTO conversation_task_turns VALUES(?,?)", (row["id"], tid))
        if (row.get("context", {}).get("selection") == "switch" and row["channel"] == "web"
                and row["request_key"].startswith("shared:")):
            db.execute("""UPDATE conversation_turn_contexts SET usage=json_object('taskSwitch', ?)
                WHERE turn=?""", (row["request_key"][7:], row["id"]))
    if action in ("材料", "拟写", "改写"):
        from . import conversation_opinions

        return conversation_opinions.prepare(
            service, token, claim, task, action, style, still_active, request=wording
        )
    decision = conversation_lifecycle.handle(
        service, subject, token, claim, task, action, still_active, hours=hours
    )
    if decision:
        return _reply(service, claim, tid, decision["reply"], outcome=decision["outcome"], reason=decision["reason"])
    if action in ("取消", "恢复", "修改"):
        return _reply(
            service, claim, tid, "当前任务不支持该操作，请核对原任务。", outcome="decline", reason="card_unsupported"
        )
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
    if (
        not explicit_resume
        and service.interactions.get(iid, user_subject=subject)["interaction_type"]
        == "execution_authorization"
    ):
        return _reply(service, claim, tid, "请核对授权和提交状态。本轮仅查看，未推进提交。")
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
        if task["kind"] == "fill":
            from .work_log_guard import unknown_day
            from .conversation_worklog import WorkLogRequestError

            if prior := unknown_day(db, subject, task["log_date"]):
                raise WorkLogRequestError(prior.message, outcome="lookup", reason="task_outcome_unknown")
        if interaction["type"] == "execution_authorization":
            from .conversation_execution import authority
            from .conversation_tasks import _authorize
            _authorize(service, subject, authority(db, task), scopes)
        claimed = db.execute(
            """INSERT INTO conversation_resumptions VALUES(?,?,'started')
               ON CONFLICT(task_id,interaction) DO UPDATE SET state='started'
               WHERE state IN ('queued','blocked')""", (tid, iid),
        ).rowcount
    if claimed:
        _perform(service, tid, iid, args)
    return _reply(service, claim, tid)


def _perform(service, tid, iid, args):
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
