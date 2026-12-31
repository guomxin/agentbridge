"""Private task-detail comparison. A click permits one new read, never a plan continuation."""
from __future__ import annotations

from datetime import date, datetime
import json
from uuid import uuid4

from agentbridge.core import actionable_results as actions, conversation_worklog
from agentbridge.core.chat_mirror import public_mirror_text
from agentbridge.core.task_expiry import unsubmitted_input
from agentbridge.core.task_plans import json_hash

from .daily_comparison import _ZONE, _normalized, _read_source, _session, _trigrams
from .daily_prepare import host_authority

_READ = "taihua.work_log.my.list"
_WRITE = "taihua.work_log.create.prepare"
_DENIED = "原任务、宿主或本人日志的访问权限已变化，请重新打开原任务核对。"
_ERRORS = (PermissionError, KeyError, IndexError, ValueError, TypeError, RuntimeError, AttributeError, OverflowError)


def _require(ok):
    if not ok:
        raise PermissionError(_DENIED)


def _candidate(plan):
    if not plan or plan.get("commit_operation_id"):
        return
    steps = plan.get("steps") or []
    if not any(step.get("transform_name") == "work_items_to_log_draft.v2" for step in steps):
        return
    if steps[-1].get("capability_name") == _WRITE:
        if plan["state"] == "waiting_user" or plan["terminal_reason"] == "INTERACTION_EXPIRED":
            return "fill"
    elif plan["state"] == "succeeded" and plan["effect_outcome"] == "preview_ready":
        return "preview"


def _comparison_day(service, plan, profile):
    window = plan["temporal_context"]["absoluteRange"]
    if profile != "fill":
        _require(window["start"] == window["end"])
        return window["start"]
    # This proposed date is also checked against the sealed field card before any comparison.
    with service.tasks._connect() as db:
        row = db.execute("""SELECT arguments_json FROM task_plan_steps
                            WHERE plan_id=? AND step_key=? AND capability_name=?""",
                         (plan["plan_id"], plan["steps"][-1]["step_key"], _WRITE)).fetchone()
        return json.loads(row[0])["log_date"]


def _original(service, task, plan, profile):
    """Bind the displayed text to the exact successful transform and its complete OA window."""
    subject, tid = task["user_subject"], task["task_id"]
    window = plan["temporal_context"]["absoluteRange"]
    steps = plan["steps"][:-1] if profile == "fill" else plan["steps"]
    reads, merge, draft = steps[:-2], steps[-2], steps[-1]
    _require(plan["parent_task_id"] == tid and plan["user_subject"] == subject
             and all(step["effect"] == "read" and step["state"] == "succeeded" for step in steps)
             and [step["capability_name"] for step in reads] in (
                 ["oa.workflow.done.list"], ["oa.workflow.sent.list"],
                 ["oa.workflow.done.list", "oa.workflow.sent.list"], ["oa.workflow.sent.list", "oa.workflow.done.list"])
             and merge["transform_name"] == "merge_work_items.v1"
             and draft["transform_name"] == "work_items_to_log_draft.v2")
    linked = set(service.tasks.operation_ids_for_task(task_id=tid, user_subject=subject))
    for step in steps:
        _require(step["operation_id"] in linked)
        op = service.operations.get(step["operation_id"])
        _require(op["user_subject"] == subject and op["status"] == "succeeded"
                 and op["capability_name"] == (step["capability_name"] or "transform." + step["transform_name"])
                 and step["output_hash"] == json_hash(op["result"]))
        if step["capability_name"]:
            arguments = op["input_summary"]
            _require({"start": arguments.get("start_date"), "end": arguments.get("end_date")} == window
                     and step["input_hash"] == op["input_hash"] == json_hash(arguments))
            conversation_worklog._checked_rows(op["result"], step["capability_name"].split(".")[2], window)
    projection = plan["result_projection"]
    # Public projections omit the included_items array. Compare against the hashed original only.
    result = op["result"]
    _require(projection["kind"] == "private_draft" and projection["visibility"] == "user_private"
             and projection["stepKey"] == draft["step_key"] and projection["operationId"] == draft["operation_id"]
             and projection["resultHash"] == draft["output_hash"] and projection["result"]["draft"] == result["draft"]
             and result["coverage"]["status"] == "complete" and not result["source_incomplete"]
             and result["coverage"]["requestedRange"] == window
             and result["draft"] and public_mirror_text(result["draft"]) == result["draft"])
    return result


def _card(db, service, task, plan, session, day, draft):
    """Only the sealed original values. Never load personal edits, restore a form or issue a presentation."""
    proof = unsubmitted_input(db, dict(task, subject=task["user_subject"], kind="fill"))
    _require(proof and proof[0]["plan_id"] == plan["plan_id"])
    row, expired = proof
    record = service.field_submissions._select(db, row["submission_id"])
    service.field_submissions._verify_integrity(record, include_values=False)
    schema = json.loads(record["schema_json"])
    context = schema["_agentbridge_business_draft_context"]
    values = {f["name"]: f.get("value") for f in schema["fields"]}
    _require(record["session_id"] == session.session_id and schema["_agentbridge_content_principal"] == session.binding
             and context["taskId"] == task["task_id"]
             and context["plan"] == {"planId": plan["plan_id"], "revision": plan["revision"],
                                    "stepKey": plan["steps"][-1]["step_key"]}
             and values["log_date"] == day and values["content"] == draft)
    return {"hours": values.get("hours"), "project": public_mirror_text(values.get("project"), maximum=255),
            "expired": expired}


def _scope(service, account, task, plan, profile, day):
    subject, tid = account["user_subject"], task["task_id"]
    _require(task["user_subject"] == subject and profile and plan["temporal_context"]["timeZone"] == "Asia/Shanghai"
             and date.fromisoformat(day).isoformat() == day <= actions._now().astimezone(_ZONE).date().isoformat())
    service.require_task_result_access(user_subject=subject, task_id=tid)
    service.validate_task_plan_authority(plan)
    service.task_plan_runtime.validate_versions(plan)
    service.user_grants.require_capability(subject, _READ, {"start_date": day, "end_date": day, "limit": 500})
    session = _session(service, subject, "taihua")
    _require(session and service.registry.get(_READ).effect == "read")
    result = _original(service, task, plan, profile)
    with service.tasks._connect() as db:
        db.execute("BEGIN")
        actions._account(db, account)
        host = service.workspace._task_host(db, account["account_id"], subject, tid)
        _require(db.execute("SELECT 1 FROM workspace_host_instances WHERE instance_id=? AND state='enabled'",
                            (host["instance_id"],)).fetchone())
        # Do not compare an old person's materials after an administrator rebinds either system.
        _require(not db.execute("""SELECT 1 FROM session_events e JOIN sessions s USING(session_id)
            WHERE s.user_subject=? AND s.system_id IN ('taihua','oa') AND e.source='admin_rebind'
              AND e.created_at>=?""", (subject, task["created_at"])).fetchone())
        _require(db.execute("SELECT count(*) FROM task_plans WHERE parent_task_id=? AND user_subject=?",
                            (tid, subject)).fetchone()[0] == 1)
        binding = service.skills.for_task(subject, tid, db)
        shared = db.execute("SELECT * FROM conversation_business_tasks WHERE task_id=?", (tid,)).fetchone()
        if binding:
            _require(binding["skill_id"] == "oa-work-log" and binding["profile"] == profile)
            conversation_worklog._binding(service, subject, tid)
        if shared:
            _require(binding and shared["subject"] == subject and shared["kind"] == profile and shared["log_date"] == day
                     and shared["binding"] == binding["binding_id"] and shared["content_hash"] == binding["snapshot"]["content_hash"])
        if profile == "fill":
            card = _card(db, service, task, plan, session, day, result["draft"])
        else:
            _require(task["status"] == "succeeded")
            card = {"hours": None, "project": None, "expired": False}
    # This separate Workspace read uses its own capability. It does not extend the assistant's plan.
    identity, registration = host_authority(service, host, (_READ,))
    auth = plan["authority_snapshot"]
    _require(auth["tokenId"] == identity["token_id"] and auth["userSubject"] == subject
             and datetime.fromisoformat(auth["expiresAt"]) > actions._now())
    revision = json_hash([account["account_id"], tid, task["version"], task["current_interaction_id"], host,
                          plan["plan_id"], plan["revision"], plan["plan_hash"], profile, day, card, result,
                          auth, session, service.user_grants.get(subject)["revision"], registration["registrationId"],
                          identity.get("edit_revision"), binding and binding["binding_id"]])
    return revision, host, session, card, result


def offer(service, account, task, plan):
    """No downstream read, even if a previous check of this date exists."""
    profile = _candidate(plan)
    projection = plan.get("result_projection") if profile else None
    if not isinstance(projection, dict) or not isinstance(projection.get("result"), dict) or not projection["result"].get("draft"):
        return None
    try:
        day = _comparison_day(service, plan, profile)
        revision, _, _, card, _ = _scope(service, account, task, plan, profile, day)
    except _ERRORS:
        return {"status": "forbidden", "readOnly": True, "message": _DENIED}
    return {"status": "unchecked", "date": day, "readOnly": True, "revision": revision,
            "expired": card["expired"], "profile": profile}


def _rows(result, card, logs):
    # Compare title text rather than the dates, numbering and other boilerplate common to many drafts.
    titles = {_normalized(item["title"]) for item in result["included_items"]}
    tokens = [_trigrams(title) for title in titles if len(title) >= 3]
    values = []
    for log in logs:
        content = log["content"]
        text = _trigrams(_normalized(content))
        exact = result["draft"] == content
        similar = exact or any(len(title & text) >= 0.7 * len(title) for title in tokens)
        differences = ["正文不同"] if not exact else []
        if card["hours"] is not None and float(card["hours"]) != log["hours"]:
            differences.append("工时不同")
        if card["project"]:
            if not log["project"]:
                differences.append("已有项目未标明")
            elif card["project"] != log["project"]:
                differences.append("项目名称不同")
        values.append({"content": content, "hours": log["hours"], "project": log["project"],
                       "similar": similar, "sameText": exact, "differences": differences})
    return sorted(values, key=lambda v: (not v["similar"], not v["sameText"]))


def compare(service, account, task_id, body, *, session_valid):
    if not isinstance(body, dict) or set(body) != {"revision"} or not isinstance(body["revision"], str):
        raise ValueError("请从原任务选择核对当天已有日志。")
    subject = account["user_subject"]

    def current():
        _require(session_valid())
        task = service.tasks.get_task(task_id, user_subject=subject)
        plan = service.task_plans.get_for_task(parent_task_id=task_id, user_subject=subject)
        profile = _candidate(plan)
        day = _comparison_day(service, plan, profile)
        scope = _scope(service, account, task, plan, profile, day)
        _require(scope[0] == body["revision"])
        return day, scope

    try:
        day, (revision, host, session, card, result) = current()
        # A previous successful check is never evidence for a new click, even on the same revision.
        source, logs = _read_source(service, account, host, day, "logs", session, [revision, uuid4().hex],
                                    True, verify=lambda: current()[1][1], require_owner=True)
        rows = _rows(result, card, logs)
        current()
    except _ERRORS:
        return {"status": "forbidden", "readOnly": True, "message": _DENIED}
    status = source["status"]
    if status == "complete":
        status = "empty" if not rows else "similar" if any(row["similar"] for row in rows) else "other"
    return {"status": status, "date": day, "readOnly": True, "revision": revision,
            "checkedAt": source["observedAt"], "count": source["count"],
            "original": {"content": result["draft"], **card}, "items": rows}
