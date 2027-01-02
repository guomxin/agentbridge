"""A confirmed, source-bound daily selection may only open a trusted input form."""
from datetime import timedelta
from hashlib import sha256
from unicodedata import normalize

from agentbridge.core import actionable_results as actions, work_log_guard
from agentbridge.core.endpoint_instances import instance_key, endpoint_instances
from agentbridge.core.store_transactions import store_transaction
from .daily_comparison import _hash, _read_source, _session, _REFERENCE
from .daily_projection import selected_rows
from .stores import WorkspaceConflictError
from . import work_log_recovery

_PREPARE = "taihua.work_log.create.prepare"


def _authority(service, host):
    capabilities = ("oa.workflow.done.list", "oa.workflow.sent.list", "taihua.work_log.my.list", _PREPARE)
    return host_authority(service, host, capabilities)


def host_authority(service, host, capabilities):
    """Resolve the current authorized host for exactly the requested capabilities."""
    subject, kind = host["user_subject"], host["host_type"]
    owner = instance_key(kind, host["instance_id"])
    with service.tasks._connect() as db:
        db.execute("BEGIN")
        if endpoint_instances(db, subject).get(host["endpoint_id"]) != owner:
            raise PermissionError("当前端点不属于此宿主。")
        matches = [row for row in db.execute(
            "SELECT * FROM agent_host_registrations WHERE user_subject=? AND agent_host=?", (subject, kind))
            if instance_key(kind, row["host_instance_id"]) == owner and row["accepted_level"] == "L3"]
    if len(matches) != 1 or not callable(service._task_plan_authority_resolver):
        raise PermissionError("请先连接当前宿主。")
    row = matches[0]
    if host.get("token_id") and host["token_id"] != row["token_id"]:
        raise PermissionError("私聊绑定已变化。")
    registration = service.host_contract.require_registration(user_subject=subject, agent_host=kind,
        host_instance_id=row["host_instance_id"], host_version=row["host_version"], minimum_level="L3")
    if registration["registrationId"] != row["registration_id"]:
        raise PermissionError("宿主注册已变化。")
    scopes = set()
    for capability in capabilities:
        service.user_grants.require_capability(subject, capability)
        scopes.update(service.planning_required_scopes(capability))
    identity = service._task_plan_authority_resolver(row["token_id"], scopes)
    if identity["user_subject"] != subject or identity["token_id"] != row["token_id"]:
        raise PermissionError("请核对当前登录身份。")
    return identity, registration


def _in_progress(db, subject, day):
    return work_log_guard.conflict(db, subject, day)


def available(service, host, report, log_date=None):
    day = log_date or report["date"]
    if day == report["date"] and report.get("originalTaskId"):
        return False, "请在当天原任务中核对。"
    if sum(s["count"] for s in report["sources"] if s["key"] != "logs") > 100:
        return False, "当日 OA 记录超过计划上限，仅供预览。"
    try:
        _authority(service, host)
        with service.tasks._connect() as db:
            if conflict := _in_progress(db, host["user_subject"], day):
                return False, conflict.message
    except (KeyError, PermissionError, RuntimeError, ValueError):
        return False, "当前宿主或权限暂不支持填写，仅供预览。"
    return True, ""


def _proposal(day, rows, draft, log_date=None):
    selection = {"ids": [r["collection"] + ":" + r["id"] for r in rows],
                 "draftHash": sha256(draft.encode()).hexdigest()}
    return {"schemaVersion": "agentbridge.task-plan.proposal.v2", "goal": "核对选定的本人工作日志草稿",
        "constraints": {"temporal": {"kind": "absolute_range", "start": day, "end": day}},
        "steps": [
            *[{"stepKey": k, "kind": "capability", "capabilityName": f"oa.workflow.{k}.list",
               "arguments": {"limit": 1000}} for k in ("done", "sent")],
            {"stepKey": "merge", "kind": "transform", "transformName": "merge_work_items.v1",
             "dependsOn": ["done", "sent"], "bindings": {"sources": {"mode": "many", "items": [
                 {"step": "done", "pointer": ""}, {"step": "sent", "pointer": ""}]}}},
            {"stepKey": "draft", "kind": "transform", "transformName": "work_items_to_log_draft.v2",
             "dependsOn": ["merge"], "arguments": {"confirmedSelection": selection},
             "bindings": {"bundle": {"mode": "single", "step": "merge", "pointer": ""}}},
            {"stepKey": "write", "kind": "capability", "capabilityName": _PREPARE,
             "dependsOn": ["draft"], "arguments": {"log_date": log_date or day},
             "bindings": {"content": {"mode": "single", "step": "draft", "pointer": "/draft"}}}]}


def check_logs(service, host, verify, rows, source_day, log_date):
    """Recheck existing references. The plan itself rechecks OA by identity and draft hash."""
    subject = host["user_subject"]
    ids = {r["id"] for r in rows}
    session = _session(service, subject, "taihua")
    revision = (service.user_grants.get(subject) or {}).get("revision")
    for day in dict.fromkeys((source_day, log_date)):
        status, logs = _read_source(service, None, host, day, "logs", session, revision, True, verify=verify)
        if status["status"] != "complete" or any(
                ids.intersection(_REFERENCE.findall(normalize("NFKC", log["content"]))) for log in logs):
            raise WorkspaceConflictError("已有日志关联选中事项或日志未查全，请重新核对。")
    if verify() != host or session != _session(service, subject, "taihua"):
        raise PermissionError


def _release_unplanned(service, subject, task_id, key):
    """Free only this attempt's empty reservation. Never retry an existing plan."""
    from agentbridge.core.task_expiry import only_created_sql
    with store_transaction(service.tasks, None) as db:
        if db.execute(f"""UPDATE agent_tasks SET host_task_key=host_task_key || ':failed:' || task_id
                WHERE task_id=? AND user_subject=? AND host_task_key=? AND status='active'
                AND {only_created_sql('agent_tasks')}
                AND NOT EXISTS (SELECT 1 FROM task_plans WHERE parent_task_id=agent_tasks.task_id)""",
                (task_id, subject, key)).rowcount:
            service.tasks.fail_task(task_id=task_id, user_subject=subject, connection=db,
                error_code="DAILY_PLAN_NOT_CREATED", message="日志计划未建立，请重新核对后准备。")


def prepare_card(service, verify, host, report, refs, draft, snapshot, expires, *, telegram, log_date=None):
    subject, day = host["user_subject"], log_date or report["date"]
    rows = selected_rows(report, refs)
    key = "daily-work:" + _hash([host, day, snapshot, refs, draft])
    identity, registration = _authority(service, host)
    with service.tasks._connect() as db:
        prior = db.execute("SELECT task_id FROM agent_tasks WHERE user_subject=? AND agent_host=? AND host_task_key=?",
                           (subject, host["host_type"], key)).fetchone()
    if not prior:
        allowed, hint = available(service, host, report, day)
        if not allowed:
            raise WorkspaceConflictError(hint)
        check_logs(service, host, verify, rows, report["date"], day)
        if expires <= actions._now().isoformat() or _authority(service, host)[0]["token_id"] != identity["token_id"]:
            raise WorkspaceConflictError("请重新汇总当日工作。")
        with store_transaction(service.tasks, None) as db:
            if conflict := _in_progress(db, subject, day):
                raise WorkspaceConflictError(conflict.message)
            task, reused = service.tasks.ensure_task(user_subject=subject, agent_host=host["host_type"],
                host_task_key=key, origin_endpoint_id=host["endpoint_id"], active_conversation_ref=host["session_key"],
                title=day + " · 核对工作日志", summary={"dailyWorkDate": day}, connection=db)
            task_id = task["task_id"]
            lease = service.host_contract.acquire_coordinator_lease(user_subject=subject, task_id=task_id,
                host_instance_id=registration["hostInstanceId"], agent_host=host["host_type"], connection=db)
        if not reused:
            try:
                service.prepare_task_plan(user_subject=subject, task_id=task_id,
                    proposal=_proposal(report["date"], rows, draft, day),
                    granted_scopes=identity["scopes"], authority_identity=identity, proposal_source="central_planner",
                    idempotency_key=key, coordinator_lease_version=lease["version"])
            except Exception:
                _release_unplanned(service, subject, task_id, key)
                raise
    else:
        task_id = prior[0]
        with service.tasks._connect() as db:
            if not db.execute("SELECT 1 FROM task_plans WHERE parent_task_id=?", (task_id,)).fetchone():
                raise WorkspaceConflictError("尚未核实日志计划，请刷新汇总后核对。")
    verify()
    service.require_task_result_access(user_subject=subject, task_id=task_id)
    if not telegram:
        return {"taskId": task_id}
    with service.tasks._connect() as db:
        db.execute("BEGIN")
        matches = work_log_recovery.candidates(db, subject, host["endpoint_id"], actions._now().isoformat(), (day, None))
        if (len(matches) == 1 and matches[0]["task_id"] == task_id
                and work_log_recovery.original_state(service, db, subject, matches[0]) == "waiting"):
            return {"status": "waiting", "state": "waiting", "taskId": task_id, "lookupOnly": False,
                    "endpointId": host["endpoint_id"], "interactionId": matches[0]["current_interaction_id"]}
    raise WorkspaceConflictError("尚未核实填写卡，请查看原任务。")
