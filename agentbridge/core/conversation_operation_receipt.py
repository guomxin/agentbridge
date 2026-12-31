"""Owner-only facts from an operation, its authorization boundary and original task."""
import json

from . import conversation_tasks as tasks
from .business_draft_profiles import BATCH_PREPARES, BY_PREPARE
from .task_state_rules import BATCH_ITEM_STATES, TASK_STATUSES
from .write_catalog import _TRUSTED_WRITE_COMMITS, _TRUSTED_WRITE_DEFINITIONS


def turn_number(db, turn):
    """Number the answered turns before this one. An in-progress turn can already have a card."""
    return db.execute("""SELECT count(*)+1 FROM conversation_turns WHERE subject=? AND conversation=?
        AND epoch=? AND ticket<? AND state='answered'""",
        (turn["subject"], turn["conversation"], turn["epoch"], turn["ticket"])).fetchone()[0]


def _verified(result):
    checks = result.get("verification")
    if not isinstance(checks, dict):
        return False
    flags = [checks[k] for k in ("matched", "confirmed") if k in checks]
    return (bool(flags) and all(flag is True for flag in flags)
            and result.get("verified", True) is True and result.get("status") not in ("unknown", "failed"))


def _outcome(name, result):
    """Only project typed adapter facts. Do not replay free text, identifiers, links or rollback inputs."""
    public = {}
    for k in ("workflow_approved", "workflow_confirmed", "workflow_acknowledged", "workflow_submitted",
              "pending_action_processed", "draft_saved", "workflow_revoked", "meeting_created",
              "meeting_sent", "meeting_room_application_created", "meeting_room_application_canceled"):
        if type(result.get(k)) is bool:
            public[k] = result[k]
    if name == "oa.meeting.reply":
        from agentbridge.adapters.seeyon_meeting_reply import ATTITUDES
        attitude = result["verification"].get("attitude")
        if isinstance(attitude, str) and attitude in ATTITUDES:
            public["meetingReply"] = ATTITUDES[attitude][1]
    if name == "smartlight.alarm.remark.update":
        alarm = result.get("alarm")
        if isinstance(alarm, dict) and isinstance(alarm.get("remark"), str):
            public["remarkCleared"] = alarm["remark"] == ""
    if name.startswith("smartlight.alarm.") and result.get("status") in ("updated", "succeeded", "already_completed"):
        public["outcome"] = result["status"]
    if name == "taihua.work_log.create" and result.get("status") == "created":
        public["outcome"] = "created"
    return public


def _read_result(service, subject, name, result):
    if name == "oa.template.list":
        result = service.user_grants.filter_templates(subject, result)
        return {"returned": len(result.get("items", ()))}
    summary = {k: result[k] for k in ("count", "total", "processed_count")
               if type(result.get(k)) is int and 0 <= result[k] <= 2**53 - 1}
    summary.update({k: result[k] for k in ("hasMore", "truncated") if type(result.get(k)) is bool})
    if isinstance(result.get("items"), list):
        summary["returned"] = len(result["items"])
    return summary


def _batch(db, service, subject, task_id, required):
    from .conversation_history_catalog import capability
    batch = db.execute("""SELECT * FROM task_batches WHERE user_subject=? AND parent_task_id=?
        AND system_id='oa'""", (subject, task_id)).fetchone()
    if not batch:
        return
    prepare = batch["capability_name"]
    tasks._require(prepare in BATCH_PREPARES)
    capability(service, subject, prepare, {}, required)
    rows = db.execute("""SELECT ordinal,state,display_summary_json,result_summary_json,
        operation_id,interaction_id,finished_at,error_code
        FROM task_batch_items WHERE batch_id=? ORDER BY ordinal""", (batch["batch_id"],))
    items = []
    for ordinal, state, display, summary, *evidence in rows:
        tasks._require(ordinal == len(items) + 1 and state in BATCH_ITEM_STATES)
        if prepare == "oa.workflow.pending.batch.prepare":
            fields = json.loads(display)
            profile = BY_PREPARE[fields["prepare_capability"]]
            tasks._require(profile.review_kind == fields["profile"] and profile.commit == fields["commit_capability"])
            for name in (profile.prepare, profile.commit):
                capability(service, subject, name, {}, required)
        else:
            capability(service, subject, _TRUSTED_WRITE_DEFINITIONS[prepare]["commit_capability"], {}, required)
        result = json.loads(summary)
        if state == "queued" and (ordinal <= batch["current_ordinal"] or any(evidence) or result):
            state = "unverified"
        if state == "succeeded":
            state = "approved" if result.get("workflowApproved") is True else "verified"
            if not _verified(result):
                state = "unverified"
        items.append(dict(ordinal=ordinal, state=state))
    tasks._require(len(items) == batch["total_count"])
    return items


def _task(db, service, row, oid, required):
    # Reveal card positions only within this conversation and epoch. A global ticket, task key
    # or free-form task title may also identify a private conversation elsewhere.
    task = db.execute(tasks._JOIN + """ JOIN task_operations p ON p.task_id=b.task_id AND p.user_subject=b.subject
        WHERE p.operation_id=? AND b.subject=? AND b.conversation=? AND b.epoch=?""",
        (oid, row["subject"], row["conversation"], row["epoch"])).fetchone()
    if not task or task["kind"] not in ("controlled", "single", "batch", "fill"):
        return
    tid = task["task_id"]
    public = tasks.describe(db, service, row, task_id=tid, review=True)
    tasks._require(public["status"] in TASK_STATUSES)
    origin = db.execute("""SELECT t.* FROM conversation_turns t WHERE t.subject=? AND t.conversation=?
        AND t.epoch=? AND (EXISTS (SELECT 1 FROM conversation_actions a WHERE a.turn=t.id
        AND a.kind='card' AND a.task_id=?) OR EXISTS (SELECT 1 FROM conversation_task_turns c
        WHERE c.turn=t.id AND c.task_id=?)) ORDER BY t.ticket LIMIT 1""",
        (row["subject"], row["conversation"], row["epoch"], tid, tid)).fetchone()
    result = dict(status=public["status"], canCancel=bool(public.get("canCancel")))
    if origin:
        result["originTurn"] = turn_number(db, origin)
        from .conversation_actions import rows
        cards = (item for item in rows(db, origin["id"]) if item["kind"] == "card")
        for number, card in enumerate(cards, 1):
            if tid == card["task_id"]:
                result["displayPosition"] = number
                break
    if batch := _batch(db, service, row["subject"], tid, required):
        result["items"] = batch
    return result


def detail(db, service, row, oid, required):
    record = db.execute("""SELECT capability_name,status,result_json,error_code FROM operations
        WHERE operation_id=? AND user_subject=?""", (oid, row["subject"])).fetchone()
    tasks._require(record)
    name, status, raw, code = record
    subject = row["subject"]
    stage = ("prepare" if name in _TRUSTED_WRITE_DEFINITIONS else
             "commit" if name in _TRUSTED_WRITE_COMMITS else "read")
    result = json.loads(raw) if status == "succeeded" and raw else {}
    if not isinstance(result, dict):
        result = {}
    facts = dict(status=status, stage=stage, verificationStatus="not_applicable" if stage == "read" else "not_verified")
    if status == "unknown":
        facts.update(verificationStatus="unknown", retryAllowed=False)
    elif stage == "prepare":
        facts["submitted"] = False
    elif status == "succeeded":
        if stage == "read":
            facts["businessResult"] = _read_result(service, subject, name, result)
        elif _verified(result):
            facts.update(verificationStatus="verified", businessResult=_outcome(name, result))
    if status in ("unknown", "failed"):
        failure = stage
        if code in ("AUTH_REQUIRED", "SESSION_EXPIRED", "LOGIN_REQUIRED"):
            failure = "login"
        elif stage == "commit":
            consumed = db.execute("""SELECT 1 FROM write_authorizations WHERE user_subject=?
                AND capability_name=? AND commit_operation_id=? AND state='consumed'""", (subject, name, oid)).fetchone()
            failure = "submission_or_readback" if consumed or status == "unknown" else "before_submission"
        facts["failureStage"] = failure
    if task := _task(db, service, row, oid, required):
        facts["originalTask"] = task
    return facts
