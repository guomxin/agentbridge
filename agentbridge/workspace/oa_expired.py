"""Private, ledger-only context for expired OA input cards.

The old task never acquires an outcome or any new actions. A later task can
prove a completed step. A list can only prove what its rows showed at the time.
"""

from datetime import timedelta

from agentbridge.adapters.seeyon_pending_verification import VERIFICATION_METHOD, _consistent_complete_collection
from agentbridge.core import actionable_results as actions, conversation_pending, task_expiry
from agentbridge.core.business_content_identity import principal_binding, validated_identity
from agentbridge.core.business_draft_profiles import profile_for_source
from agentbridge.core.business_drafts import BusinessDraftError
from agentbridge.core.field_submissions import FieldSubmissionIntegrityError, _submission_from_row
from agentbridge.core.oa_pending_reconciliation import _scope
from agentbridge.core.operations import _operation_from_row


def _completed(service, db, subject, task_id, authorization, profile, identity, principal):
    """Require the exact independent commit, including its item in a batch."""
    rows = db.execute(
        """SELECT o.*, t.task_id, b.batch_id, i.state AS item_state, i.resource_ref
           FROM operations o JOIN task_operations l USING(operation_id,user_subject)
           JOIN agent_tasks t USING(task_id,user_subject)
           LEFT JOIN task_batches b ON b.parent_task_id=t.task_id AND b.user_subject=t.user_subject
           LEFT JOIN task_batch_items i ON i.batch_id=b.batch_id AND i.operation_id=o.operation_id
           WHERE o.user_subject=? AND o.operation_id=? AND o.capability_name=? AND o.status='succeeded'
             AND t.task_id!=? AND (t.status='succeeded' OR (b.batch_id IS NOT NULL AND i.state='succeeded'))""",
        (subject, authorization["commit_operation_id"], profile.commit, task_id),
    ).fetchall()
    if len(rows) != 1:
        return
    op = _operation_from_row(rows[0])
    if (authorization["state"] != "consumed" or not authorization["consumed_at"]
            or authorization["capability_version"] != op["capability_version"]
            or actions._hash({"authorization_id": authorization["authorization_id"]}) != op["input_hash"]
            or (op["batch_id"] and (op["item_state"] != "succeeded"
                                    or op["resource_ref"] != identity["identity"]["affair_id"]))):
        return
    scope = _scope(service, op, connection=db)
    if (not scope or scope["content_identity"] != identity
            or actions._principal(scope["binding"]) != principal):
        return
    service.require_task_result_access(user_subject=subject, task_id=op["task_id"])
    observed = actions._date(op["result"]["execution"]["readback"]["last_observed_at"])
    if (actions._date(authorization["created_at"]) <= actions._date(op["created_at"])
            <= actions._date(authorization["consumed_at"]) <= observed
            <= actions._date(op["finished_at"]) <= actions._now()):
        return {"status": "verified_in_other_task", "method": VERIFICATION_METHOD, "observedAt": observed.isoformat()}


def _listed(service, db, subject, task, affair, created, principal):
    # Never fall back to an older matching row if the latest query was partial,
    # changed, cleared, unbound to the current account, or no longer shows it.
    source = db.execute(
        """SELECT p.* FROM conversation_pending p WHERE p.subject=? AND p.profile='query'
           AND p.operation=(SELECT operation_id FROM operations WHERE user_subject=?
             AND capability_name='oa.workflow.pending.list' AND status='succeeded'
             ORDER BY finished_at DESC,rowid DESC LIMIT 1)""", (subject, subject),
    ).fetchone()
    if not source or source["authority"] != conversation_pending._authority(service, db, subject):
        return
    op, pending = actions._source(db, subject, source["task"], source["operation"], fresh=False)
    coverage = pending["coverage"]
    if (op["input_summary"] != {} or pending.get("collection") != "pending"
            or actions._hash(pending) != source["source_hash"] or coverage.get("hasMore") is not False
            or not _consistent_complete_collection(pending, pending["items"])):
        return
    # OA lists lack process IDs. Compare the entire frozen selection (including
    # affair, sender, date and workflow) and never call it a process verification.
    _, command = actions._load_command(db, subject, task["task_id"], task["summary"]["command"]["commandKey"])
    match = actions._select(service, pending, [affair])
    if (command["kind"] != actions.COMMAND_KIND or command["operationIdSource"] == source["operation"]
            or not match or command["selectedItems"][:1] != match
            or command["oaIdentity"]["principalRef"] != principal):
        return
    observed = actions._date(coverage["observedAt"])
    now = actions._now()
    if not created < actions._date(op["created_at"]) <= observed <= actions._date(op["finished_at"]) <= now:
        return
    expires = observed + timedelta(seconds=actions.SOURCE_TTL_SECONDS)
    return {"status": "listed" if expires > now else "historical_list", "method": "oa.workflow.pending.list",
            "observedAt": observed.isoformat(), "expiresAt": expires.isoformat()}


def _evidence(service, db, subject, task, field, profile, batch_id):
    schema = field["form_schema"]
    identity = validated_identity(profile, schema.get("_agentbridge_content_identity"))
    session = actions._oa_session(db, subject)
    principal = actions._principal(session)
    if (not identity or not principal or session.get("state") != "active"
            or schema.get("_agentbridge_content_principal") != principal_binding(session)):
        return
    affair = identity["identity"]["affair_id"]
    context = schema["_agentbridge_business_draft_context"]
    if (schema["_agentbridge_resume_arguments"]["affair_id"] != affair
            or context["taskId"] != task["task_id"] or (context["batch"] or {}).get("batchId") != batch_id):
        return
    if batch_id and not db.execute(
        "SELECT 1 FROM task_batch_items WHERE batch_id=? AND ordinal=1 AND resource_ref=?",
        (batch_id, affair),
    ).fetchone():
        return
    service.validate_skill_task(subject, task["task_id"], connection=db)
    service.user_grants.require_capability(subject, "oa.workflow.pending.list")
    service.user_grants.require_capability(subject, profile.prepare)
    service.user_grants.require_capability(subject, profile.commit)
    # Any later unresolved authorization blocks a list-only inference. No
    # assessment credential, recovery child or retry is ever issued on a GET.
    auth = db.execute(
        """SELECT authorization_id, state, created_at, consumed_at, commit_operation_id, capability_version
           FROM write_authorizations WHERE user_subject=? AND system_id='oa' AND state IN ('approved','consumed')
           AND created_at>? AND json_extract(plan_json,'$.target.affair_id')=?
           ORDER BY created_at DESC,rowid DESC LIMIT 1""", (subject, field["created_at"], affair),
    ).fetchone()
    if auth:
        return _completed(service, db, subject, task["task_id"], auth, profile, identity, principal)
    return _listed(service, db, subject, task, affair, actions._date(field["created_at"]), principal)


def presentation(service, subject, task):
    if task["status"] != "expired" or not task.get("current_interaction_id"):
        return
    result = None
    try:
        with service.tasks._connect() as db:
            db.execute("BEGIN")
            proof = task_expiry.unsubmitted_input(db, {**task, "subject": subject,
                "kind": "batch" if task["summary"].get("batch") else "single"})
            if not proof or not proof[1] or proof[0]["state"] != "expired":
                return
            row = service.field_submissions._select(db, proof[0]["submission_id"])
            if row["system_id"] != "oa":
                return
            service.field_submissions._verify_integrity(row, include_values=False)
            field = _submission_from_row(row, include_values=False)
            profile = profile_for_source(field)
            if profile.view_kind != "approval":
                return
            batch_id = proof[0]["batch_id"]
            result = {"card": "expired_unsubmitted", "scope": "first_item" if batch_id else "single"}
            evidence = _evidence(service, db, subject, task, field, profile, batch_id)
            if evidence:
                result["evidence"] = evidence
    except (BusinessDraftError, FieldSubmissionIntegrityError, ValueError, PermissionError, KeyError,
            TypeError, AttributeError, OverflowError):
        # Old or damaged evidence cannot promote an expired card to a result.
        pass
    return result
