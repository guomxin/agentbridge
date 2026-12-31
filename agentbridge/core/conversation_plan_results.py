"""Read the selected result of an owned plan without resuming any work."""
from .business_content_identity import principal_binding
from .chat_mirror import public_mirror_text
from .conversation_tool_catalog import digest
from .conversation_worklog import _source_evidence
from .oa_history_queries import OaHistoryQueryError, result_page
from .oa_history_query_service import PUBLIC_FIELDS
from .transforms import OA_HISTORY_REPORT, WORK_ITEMS_TO_LOG_DRAFT, WORK_ITEMS_TO_LOG_DRAFT_V2


def _safe(value):
    if isinstance(value, str):
        return public_mirror_text(value) or ("[已隐藏]" if value else "")
    if isinstance(value, list):
        return [_safe(item) for item in value]
    if isinstance(value, dict):
        return {k: _safe(v) for k, v in value.items() if k in ("name", "handlers", "field", "reason")}
    return value


def _report(service, owner, task, saved, offset, version, expected):
    """Select from the immutable terminal rows. Never follow an active scanner's cursor."""
    session = service.sessions.find(user_subject=owner, system_id="oa") or {}
    binding = principal_binding(session) if session.get("state") == "active" else None
    if not binding:
        raise PermissionError
    if saved.get("state") not in ("complete", "partial"):
        return dict(available=False, reason="report_not_ready")
    service.user_grants.require_capability(owner, "oa.workflow.history.next")
    service.user_grants.require_tool(owner, "oa_workflow_history_next")
    try:
        record = service.oa_history_queries.get(saved["query_id"], user_subject=owner,
                        session_id=session["session_id"], principal_ref=binding)
        query, data = record["query"], record["state_data"]
        if (record["state"] != saved["state"] or query.get("pi_task_id", task) != task
                or query["collection"] != saved["collection"] or query["temporal"] != saved["temporal"]):
            raise PermissionError
        rows = data["rows"]
        if "selection" in query:
            rows = [rows[i] for i in data["selection"]["selected_indices"]]
        if len(rows) != saved["total"] or offset > len(rows) or offset and offset == len(rows):
            return dict(available=False, reason="report_page_missing")
        # A changed retained tail must never become another page of the old version.
        version = digest([version, rows])
        if expected and expected != version:
            return dict(available=False, reason="result_version_changed")
        page = result_page(rows, offset=offset, limit=query["limit"], max_chars=4800,
                           project_row=lambda row: {k: _safe(row[k]) for k in PUBLIC_FIELDS
                                                    if k != "affair_id" and k in row})
    except OaHistoryQueryError as exc:
        return dict(available=False, reason=exc.code)
    except (KeyError, TypeError, IndexError, ValueError):
        return dict(available=False, reason="report_page_missing")
    return dict(available=True, result_version=version, offset=offset, nextOffset=page["next_offset"], items=page["items"],
                total=page["total"], sourceComplete=saved["source_complete"],
                coverage=saved["coverage"], selection=saved.get("selection"))


def _draft(saved, offset):
    text = saved.get("draft")
    if not isinstance(text, str) or (text and public_mirror_text(text) != text):
        return dict(available=False, reason="draft_not_displayable")
    if offset > len(text) or offset and offset == len(text):
        return dict(available=False, reason="draft_page_missing")
    end = min(len(text), offset + 1400)
    counts = {k: n for k, n in saved.items() if k.endswith("_count") and type(n) is int}
    return dict(available=True, offset=offset, nextOffset=end if end < len(text) else None,
                text=text[offset:end], total=len(text), originalDraft=True, counts=counts,
                sourceComplete=not saved["source_incomplete"] if "source_incomplete" in saved else None)


def read_saved(service, owner, view, args):
    """Bind a page to one revision and verified operation, independent of the current sort."""
    plan = service.task_plans.get(view["planId"], user_subject=owner)
    task = plan["parent_task_id"]
    if (plan["revision"] != view["revision"] or task != view["taskId"]
            or any(step.get("capability_name") and step["system_id"] != "oa" for step in plan["steps"])):
        raise PermissionError
    service.validate_task_plan_authority(plan)
    service.require_task_result_access(user_subject=owner, task_id=task)
    service.validate_skill_task(owner, task)
    current = service.task_plans.get_for_task(parent_task_id=task, user_subject=owner)
    if not current or current["plan_id"] != view["planId"]:
        raise PermissionError
    terminal = plan["steps"][-1]
    expected = (OA_HISTORY_REPORT,) if args["view"] == "report" else (
        WORK_ITEMS_TO_LOG_DRAFT, WORK_ITEMS_TO_LOG_DRAFT_V2)
    if (plan["state"] != "succeeded" or terminal.get("transform_name") not in expected
            or terminal.get("state") != "succeeded"):
        return dict(available=False, reason="no_saved_result")
    with service.tasks._connect() as db:
        if db.execute("""SELECT 1 FROM task_plan_steps p LEFT JOIN operations o ON o.operation_id=p.operation_id
                LEFT JOIN sessions s ON s.user_subject=o.user_subject AND s.system_id='oa'
                WHERE p.plan_id=? AND p.capability_name IS NOT NULL AND
                (s.session_id IS NULL OR s.state!='active' OR s.created_at>o.created_at OR o.user_subject!=?
                 OR EXISTS (SELECT 1 FROM session_events e WHERE e.session_id=s.session_id AND e.created_at>=o.created_at
                    AND (e.source='admin_rebind' OR e.previous_state IS NOT e.new_state)))""",
                (view["planId"], owner)).fetchone():
            raise PermissionError
    version = digest([plan["plan_id"], plan["revision"], plan["plan_hash"], terminal["output_hash"]])
    if args["view"] == "draft" and args.get("result_version", version) != version:
        return dict(available=False, reason="result_version_changed")
    saved = _source_evidence(service, owner, terminal)
    offset = args.get("offset", 0)
    if args["view"] == "report":
        return dict(view="report", **_report(service, owner, task, saved, offset, version, args.get("result_version")))
    return dict(result_version=version, view="draft", **_draft(saved, offset))
