"""Read models for the signed-in Workspace. No new work or reminders on GET."""
from datetime import datetime, timedelta, timezone

from agentbridge.core.business_watches import BusinessWatchError
from agentbridge.core.tasks import _workspace_task_scope

SHANGHAI = timezone(timedelta(hours=8))
_LIMIT = 100


def _watch_changes(service, subject, start, now):
    """Filter owner and downstream identity before limiting; one row per process."""
    watches = service.business_watch
    try:
        watches.require_permission(subject)
        _, principal = watches._session(subject)
        with watches.store._connect() as db:
            rows = db.execute("""
                WITH ranked AS (
                    SELECT w.watch_id, w.title, c.observed_at, c.event_type,
                        row_number() OVER (PARTITION BY w.target_key ORDER BY c.created_at DESC, c.sequence DESC) AS n
                    FROM business_watch_changes c
                    JOIN business_watches w ON w.watch_id=c.watch_id AND w.user_subject=c.user_subject
                    WHERE w.user_subject=? AND w.principal_ref=? AND w.system_instance=?
                      AND c.created_at>=? AND c.created_at<=?
                )
                SELECT watch_id,title,observed_at,event_type FROM ranked WHERE n=1
                ORDER BY observed_at DESC, watch_id LIMIT ?
            """, (subject, principal, watches.system_instance, start.isoformat(), now.isoformat(), _LIMIT+1)).fetchall()
        watches.require_permission(subject)
        watches._session(subject, principal=principal)
    except (BusinessWatchError, PermissionError):
        return {"available": False, "items": [], "hasMore": False}
    return {"available": True, "hasMore": len(rows) > _LIMIT,
            "items": [{"watchId": row[0], "title": row[1], "at": row[2],
                       "label": "流程结束" if row[3] == "watch.completed" else "流程有变化"}
                      for row in rows[:_LIMIT]]}


def _pending(app, account, scope):
    """Take just the latest scoped read. Don't merge old snapshots or fall back after a failure."""
    from agentbridge.core.actionable_results import ActionableResultError, _oa_identity
    subject = account["user_subject"]
    clause, params = _workspace_task_scope(scope)
    empty = {"items": [], "status": "unavailable"}
    try:
        app.service.user_grants.require_capability(subject, "oa.workflow.pending.list")
        session = app.service.sessions.find(user_subject=subject, system_id="oa")
        if not session or session["state"] != "active" or not _oa_identity(session):
            return empty
        with app.service.tasks._connect() as db:
            row = db.execute("""
                SELECT agent_tasks.task_id, o.operation_id, o.status, o.finished_at, agent_tasks.status,
                  EXISTS (SELECT 1 FROM session_events e WHERE e.session_id=? AND e.created_at>=o.created_at
                          AND (e.source='admin_rebind' OR e.previous_state IS NOT e.new_state)) AS changed
                FROM agent_tasks JOIN task_operations l ON l.task_id=agent_tasks.task_id
                    AND l.user_subject=agent_tasks.user_subject
                JOIN operations o ON o.operation_id=l.operation_id AND o.user_subject=l.user_subject
                WHERE agent_tasks.user_subject=? AND o.capability_name='oa.workflow.pending.list'
                """ + clause + " ORDER BY o.created_at DESC,o.rowid DESC LIMIT 1", [session["session_id"], subject, *params]).fetchone()
        if not row:
            return {**empty, "status": "empty"}
        task_id, op, state, at, task_state, changed = row
        if changed or at and at < session["created_at"]:
            return empty
        if state != "succeeded" or task_state != "succeeded":
            return {**empty, "status": "running" if task_state in {"active", "running"} else "unconfirmed"}
        app.require_task_origin(account, task_id)
        app.service.require_task_result_access(user_subject=subject, task_id=task_id)
        group = next((g for g in app.actionable_results(account, task_id) if g["operationId"] == op), None)
        current = app.service.sessions.find(user_subject=subject, system_id="oa")
        if not group or not current or current["state"] != "active" or _oa_identity(current) != _oa_identity(session):
            return empty
    except (PermissionError, KeyError, ActionableResultError):
        return empty
    if group.get("remaining") is not None:
        return {**empty, "status": "limited", "observedAt": at}
    if group["selectionExpired"]:
        return {**empty, "status": "expired", "observedAt": at}
    # Prepared rows already have an original task. Do not count them twice or
    # turn a prepared, uncertain or completed operation into a new decision.
    items = [{"taskId": task_id, "title": target["title"] or "OA 待办", "at": at,
              "label": target["workflowLabel"] if target["enabled"] else "OA 待办 · 仅查看"}
             for target in group["targets"] if not target.get("preparation")]
    return {"status": group["coverage"], "taskId": task_id, "observedAt": at,
            "expiresAt": group["expiresAt"], "items": items,
            "tracked": len(group["targets"]) - len(items)}


def snapshot(app, account):
    now = datetime.now(timezone.utc)
    local = now.astimezone(SHANGHAI)
    start = local.replace(hour=0, minute=0, second=0, microsecond=0).astimezone(timezone.utc)
    scope = app.store.view_task_scope(account)
    if not scope[0]:
        raise PermissionError("当前宿主不可用。")
    account = {**account, "_workspace_view_instance": scope[0]}

    def tasks(status):
        page = app.task_page(account, status=status, limit=_LIMIT)
        return {"hasMore": page["hasMore"],
                "items": [{"taskId": t["task_id"], "title": t["title"], "at": t["updated_at"],
                           "label": "等待本人处理" if status == "waiting_user" else "结果未知 · 请先核实"}
                          for t in page["items"]]}

    result = {"today": local.date().isoformat(), "observedAt": now.isoformat(),
              "waiting": tasks("waiting_user"), "review": tasks("outcome_unknown"),
              "pending": _pending(app, account, scope),
              "changes": _watch_changes(app.service, account["user_subject"], start, now)}
    current = app.store.view_task_scope(account)
    if scope[0] != current[0] or set(scope[1]) != set(current[1]):
        raise PermissionError("当前宿主绑定发生变化，请刷新。")
    return result
