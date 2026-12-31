"""Retire or replace one untouched shared input card, never a submit decision."""

import json
from contextlib import nullcontext
from datetime import datetime, timezone

from .conversation_quality import direct
from . import actionable_results as actions
from . import conversation_worklog, conversations
from .business_content_identity import principal_binding, read_content_identity, validated_identity
from .business_draft_profiles import profile_for_source
from .business_drafts import BusinessDraftError, BusinessDraftService
from .capability_runtime import CapabilityRejected
from .controlled_write_executor import TRUSTED_WRITE_INTERACTION_TTL_SECONDS
from .conversation_resume import _original, _validate
from .conversation_tasks import _authorize, _pending_scopes, _require
from .field_submissions import FieldSubmissionIntegrityError, FieldSubmissionStateError
from .interactions import _interaction_from_row
from .store_transactions import store_transaction
from .task_expiry import current_batch_input, unsubmitted_input
from .write_catalog import _TRUSTED_WRITE_DEFINITIONS, resolve_write_function


def _card(db, task, *, current_item=False):
    if task["kind"] == "controlled":
        # Only untouched, centrally prepared form inputs are eligible. Imported,
        # edited, expired, dispatched or authorized work stays on its original path.
        card = unsubmitted_input(db, task)
        if (card and not card[1] and not card[0]["edited"] and not card[0]["batch_id"] and not card[0]["plan_id"]
                and db.execute("""SELECT 1 FROM conversation_actions WHERE task_id=? AND kind='card'
                     UNION ALL SELECT 1 FROM conversation_task_turns l JOIN conversation_tool_calls c ON c.turn=l.turn
                     WHERE l.task_id=? AND c.state IN ('running','done')""",
                     (task["task_id"], task["task_id"])).fetchone()):
            return card
        return None
    if task["kind"] == "batch" and current_item:
        return unsubmitted_input(db, task) or current_batch_input(db, task)
    if task["kind"] in ("single", "batch", "fill"):
        return unsubmitted_input(db, task)
    return None


def describe(db, task):
    """Read-only projection. The caller separately verifies access to this task."""
    card = _card(db, task)
    pending = bool(card and not card[1])
    if not card and task["kind"] == "batch":
        card = current_batch_input(db, task)
    expired = bool(card and card[1])
    return {
        "status": "expired" if expired and task["status"] != "partially_succeeded" else task["status"],
        "canRestore": expired,
        "canCancel": pending,
        "canModify": pending and task["kind"] == "fill",
    }


def _oa_fields(service, source, profile, still_active):
    """Read the original instance using the same controlled preflight as the trusted page."""
    schema = source["form_schema"]
    target = validated_identity(profile, schema.get("_agentbridge_content_identity"))
    definition = _TRUSTED_WRITE_DEFINITIONS[profile.prepare]
    args = {"affair_id": schema["_agentbridge_resume_arguments"]["affair_id"]}
    _require(target and target["identity"]["affair_id"] == args["affair_id"])

    def read(adapter, worker, session):
        _require(still_active() and principal_binding(session) == schema["_agentbridge_content_principal"])
        preflight = resolve_write_function(definition["preflight_function"])
        result = preflight(adapter, worker, args, definition["preflight_profile"])
        identity = read_content_identity(
            adapter, worker, profile=profile, arguments=args, preflight_result=result
        )
        _require(
            identity == target
            and isinstance(result.get("review"), dict)
            and result.get("review_fingerprint")
            and result["review_fingerprint"] == schema.get("_agentbridge_review_fingerprint")
        )
        BusinessDraftService._require_complete_review(result["review"])
        return {**schema, "review": result["review"]}

    try:
        return BusinessDraftService(service)._read_downstream(source, read)
    except Exception as exc:
        # Adapters have their own contract and session errors. Never forward
        # their messages or the trusted materials to a shared transcript.
        raise PermissionError("Cannot verify the original OA materials") from exc


def _authority(service, task, source):
    subject, tid = task["subject"], task["task_id"]
    service.require_task_result_access(user_subject=subject, task_id=tid)
    profile = profile_for_source(source)
    scopes = set(
        service.interaction_required_scopes(
            user_subject=subject, interaction_id=task["current_interaction_id"]
        )
    )
    plan = service.task_plans.get_for_task(user_subject=subject, parent_task_id=tid)
    if task["kind"] == "fill":
        _require(plan and plan["coordinator_lease_version"] == task["lease_version"])
        service.validate_task_plan_authority(plan)
        service.task_plan_runtime.validate_versions(plan)
        scopes.update(plan["authority_snapshot"]["requiredScopes"])
        for step in plan["steps"]:
            if step.get("capability_name"):
                scopes.update(service.planning_required_scopes(step["capability_name"]))
    elif task["kind"] == "controlled":
        _require(not plan and task["request_hash"] == profile.prepare == source["capability_name"])
        scopes.update(service.planning_required_scopes(profile.prepare))
    else:
        _require(not plan)
        command = service.tasks.get_task(tid, user_subject=subject)["summary"]["command"]
        scopes.update(_pending_scopes(service, command))
    return profile, scopes, plan


def _remaining(db, task, command, source):
    """Keep collision checks on the current item and every pending successor."""
    items = command["selectedItems"]
    if task["kind"] != "batch":
        _require(len(items) == 1 and command["operationId"] == source["create_operation_id"])
        return items
    batch = db.execute("""SELECT b.total_count,i.* FROM task_batches b JOIN task_batch_items i
        ON i.batch_id=b.batch_id AND i.ordinal=b.current_ordinal WHERE b.parent_task_id=? AND b.user_subject=?
          AND i.interaction_id=? AND i.operation_id=? AND b.capability_name=?""",
        (task["task_id"], task["subject"], task["current_interaction_id"], source["create_operation_id"],
         source["capability_name"])).fetchone()
    _require(batch and 1 <= batch["ordinal"] <= len(items) == batch["total_count"])
    selected = items[batch["ordinal"] - 1]
    _require((batch["ordinal"] > 1 or command["operationId"] == batch["operation_id"])
             and selected["source_fingerprint"] == batch["source_fingerprint"]
             and selected["resource_ref"] == batch["resource_ref"]
             and selected["display_summary"] == json.loads(batch["display_summary_json"])
             and source["form_schema"]["_agentbridge_resume_arguments"]["batch_id"] == batch["batch_id"])
    return items[batch["ordinal"] - 1:]


def _verify(db, service, task, source, profile, token, scopes, plan, *, renewed=None):
    subject, tid = task["subject"], task["task_id"]
    original = conversations.endpoints(db, subject)[task["endpoint"]]["credential"]
    if plan:
        snapshot = plan["authority_snapshot"]
        _require(snapshot["userSubject"] == subject and snapshot["tokenId"] == original)
        current = db.execute(
            """SELECT authority_snapshot_json FROM task_plans WHERE plan_id=? AND parent_task_id=?
               AND user_subject=? AND revision=? AND plan_hash=? AND coordinator_lease_version=?
               AND julianday(?)>julianday('now')""",
            (
                plan["plan_id"],
                tid,
                subject,
                plan["revision"],
                plan["plan_hash"],
                task["lease_version"],
                snapshot["expiresAt"],
            ),
        ).fetchone()
        _require(current and json.loads(current[0]) == snapshot)
    for key in {token, original}:
        _authorize(service, subject, key, scopes)
    session = db.execute(
        "SELECT * FROM sessions WHERE session_id=? AND user_subject=? AND system_id=?",
        (source["session_id"], subject, source["system_id"]),
    ).fetchone()
    frozen = source["form_schema"].get("_agentbridge_content_principal")
    _require(
        session and session["state"] == "active" and frozen and principal_binding(dict(session)) == frozen
    )
    for name in {source["capability_name"], profile.prepare, profile.commit}:
        service.user_grants.require_capability(subject, name)
        spec = service.registry.get(name)
        service.governance_policies.assert_write_allowed(
            user_subject=subject,
            system_id=source["system_id"],
            capability_name=name,
            capability_version=spec.version,
        )
    _require(source["capability_version"] == service.registry.get(source["capability_name"]).version)
    if task["kind"] == "controlled":
        from . import conversation_tool_prepare
        _require(task["request_hash"] == profile.prepare == source["capability_name"])
        _require(profile.prepare in conversation_tool_prepare.FORMS)
        for credential in {token, original}:
            conversation_tool_prepare.check(service, subject, credential, profile.prepare)
    elif task["kind"] != "fill":
        task_row = service.tasks._select_owned_task(db, tid, subject)
        command = json.loads(task_row["summary_json"])["command"]
        remaining = _remaining(db, task, command, source)
        selected = remaining[0]
        display = selected["display_summary"]
        identity = actions._oa_identity(dict(session))
        if renewed:
            _require(identity and renewed[0] == identity["sessionId"])
            identity = dict(identity, authorityGeneration=renewed[1])
        _require(
            command["oaIdentity"] == identity
            and selected["resource_ref"]
            == source["form_schema"]["_agentbridge_resume_arguments"]["affair_id"]
            and display["prepare_capability"] == profile.prepare
            and display["commit_capability"] == profile.commit
            and display["prepare_version"] == service.registry.get(profile.prepare).version
            and display["commit_version"] == service.registry.get(profile.commit).version
        )
        _require(
            not actions.oa_preparation_conflicts(
                service,
                user_subject=subject,
                session=dict(session),
                connection=db,
                selections=actions._selection_items({"selectedItems": remaining}, [], []),
                exclude_task_id=tid,
            )
        )
    return original


def _replace(db, service, task, source, schema, plan, hours):
    tid, subject = task["task_id"], task["subject"]
    old, op = source["submission_id"], source["create_operation_id"]
    fields = service.field_submissions
    keys = {
        k: source[k]
        for k in (
            "user_subject",
            "system_id",
            "session_id",
            "capability_name",
            "capability_version",
            "create_operation_id",
            "supersession_key",
        )
    }
    _require(
        source["supersession_key"]
        and not db.execute(
            """SELECT 1 FROM field_submissions WHERE user_subject=? AND capability_name=?
           AND supersession_key=? AND submission_id!=? AND state IN ('pending','submitted')""",
            (subject, source["capability_name"], source["supersession_key"], old),
        ).fetchone()
    )
    if plan:
        conversation_worklog.apply_refresh(db, task, source, schema, hours=hours)
    new = fields.create(
        **keys,
        form_schema=schema,
        card_base_url=service.trusted_card_base_url,
        ttl_seconds=TRUSTED_WRITE_INTERACTION_TTL_SECONDS,
        connection=db,
    )
    card = service._business_input_interaction(new, connection=db)
    iid = card["interactionId"]
    now = datetime.now(timezone.utc).isoformat()
    if plan:
        key = plan["plan_id"]
        _require(
            db.execute(
                """UPDATE task_plan_steps SET interaction_id=?, state='waiting_user', error_code=NULL,
               error_message=NULL, updated_at=?, finished_at=NULL
               WHERE plan_id=? AND step_key=? AND operation_id=?""",
                (iid, now, key, plan["current_step_key"], op),
            ).rowcount
            == 1
        )
        _require(
            db.execute(
                """UPDATE task_plans SET state='waiting_user', terminal_reason=NULL, updated_at=?, finished_at=NULL
               WHERE plan_id=? AND parent_task_id=? AND commit_operation_id IS NULL""",
                (now, key, tid),
            ).rowcount
            == 1
        )
    if task["kind"] == "batch":
        batch = service.tasks._select_owned_batch_for_task(db, tid, subject)
        _require(
            db.execute(
                """UPDATE task_batch_items SET interaction_id=?, state='waiting_user', error_code=NULL,
               updated_at=?, finished_at=NULL WHERE batch_id=? AND ordinal=? AND interaction_id=?""",
                (iid, now, batch["batch_id"], batch["current_ordinal"], task["current_interaction_id"]),
            ).rowcount
            == 1
        )
        db.execute(
            """UPDATE task_batches SET state='waiting_user',failed_count=0,version=version+1,
                      updated_at=?,finished_at=NULL WHERE batch_id=?""",
            (now, batch["batch_id"]),
        )
        service.tasks._sync_batch_task_summary(
            db,
            service.tasks._select_owned_task(db, tid, subject),
            service.tasks._select_owned_batch_for_task(db, tid, subject),
            now=now,
            task_status="waiting_user",
            current_operation_id=op,
            current_interaction_id=iid,
        )
    elif task["status"] != "waiting_user":
        service.tasks._update_task_state(
            db,
            task_id=tid,
            status="waiting_user",
            current_operation_id=op,
            current_interaction_id=iid,
            now=now,
        )
    record = _interaction_from_row(service.interactions._select(db, iid))
    service.tasks.link_interaction(
        task_id=tid, user_subject=subject, interaction_record=record, interaction=card, connection=db
    )
    # Enforce the exact same binding checks as opening the new trusted page.
    BusinessDraftService(service)._authority(db, new, record, tid)


def handle(service, subject, token, claim, task, action, still_active, *, hours=None):
    """Only an explicit command can change an untouched field card."""
    try:
        return _handle(service, subject, token, claim, task, action, still_active, hours)
    except (
        BusinessDraftError,
        CapabilityRejected,
        FieldSubmissionIntegrityError,
        FieldSubmissionStateError,
    ) as exc:
        raise PermissionError("Invalid original card or authority") from exc


def _handle(service, subject, token, claim, task, action, still_active, hours):
    _require(subject == task["subject"] == claim.row["subject"])
    if task["kind"] == "controlled" and action != "取消":
        return None
    with service.tasks._connect() as db:
        db.execute("BEGIN")
        current = _card(db, task, current_item=action == "恢复")
    if not current:
        return None
    row, _ = current
    source = service.field_submissions.get(row["submission_id"])
    expired = source["state"] == "expired"
    if expired and action != "恢复":
        return direct("核对卡已过期，未提交。", "reselect", "card_expired")
    if not expired and action == "恢复":
        return direct("核对卡仍有效，请在原任务中继续核对。", "decline", "card_active")
    if action == "修改" and hours is None:
        return direct("请在原任务的核对卡上修改，尚未提交。", "decline", "card_edit_required")
    if action == "修改" and row["edited"]:
        return direct("核对卡已有本人保存的修改。请在原卡调整工时，未替换原卡。", "decline", "card_protected")
    if action not in {"取消", "恢复", "修改"}:
        return None
    _require(source["state"] in {"pending", "expired"} and still_active())
    if hours is not None:
        _require(
            action == "修改"
            and not expired
            and task["kind"] == "fill"
            and type(hours) in (int, float)
            and 0.5 <= hours <= 16
            and hours * 2 == int(hours * 2)
        )
    profile, scopes, plan = _authority(service, task, source)
    _original(service, claim, task, token, scopes, allow_expired=expired)
    with service.tasks._connect() as db:
        db.execute("BEGIN")
        original = _verify(db, service, task, source, profile, token, scopes, plan)
        if plan and action != "取消":
            conversation_worklog.check_refresh(db, task)
    _require(still_active())
    if action != "取消":
        schema = (
            conversation_worklog.refresh_fields(service, subject, task, source, hours=hours)
            if plan
            else _oa_fields(service, source, profile, still_active)
        )
    _require(still_active())
    lock = service.task_plan_runtime._plan_lock(plan["plan_id"]) if plan else nullcontext()
    with lock, store_transaction(service.tasks) as db:
        _validate(db, service, claim, task, allow_expired=expired)
        current = _card(db, task, current_item=action == "恢复")
        _require(
            current
            and current[0]["submission_id"] == source["submission_id"]
            and current[1] == expired
            and current[0]["batch_version"] == row["batch_version"]
            and current[0]["edited"] == row["edited"]
        )
        fields = service.field_submissions
        checked = fields._expire_if_needed(db, fields._select(db, source["submission_id"]))
        fields._verify_integrity(checked, include_values=False)
        _require(
            all(
                checked[key] == source[key]
                for key in (
                    "state",
                    "schema_hash",
                    "session_id",
                    "supersession_key",
                    "expires_at",
                    "create_operation_id",
                )
            )
        )
        if getattr(claim, "action_id", ""):
            from .conversation_tool_operations import verify_refresh
            verify_refresh(db, service, claim.action_id, task["task_id"], hours)
        else:
            from .conversation_context import selected_task
            selected_task(db, claim.row, task, action, record=False)
        _require(original == _verify(db, service, task, source, profile, token, scopes, plan))
        if action == "取消":
            from .conversation_task_cancellation import issue

            return direct(issue(db, claim.row, task, source), "continue", "cancel_requested")
        _replace(db, service, task, source, schema, plan, hours)
    saved = "旧卡修改未自动带入。请在新卡核对可恢复的保留内容。" if row["edited"] else ""
    return direct(
        "原任务已"
        + ("修改工时" if hours is not None else "恢复")
        + "，请使用新核对卡。旧卡已失效，未提交。"
        + saved,
        "continue",
        "hours_changed" if hours is not None else "card_restored",
    )
