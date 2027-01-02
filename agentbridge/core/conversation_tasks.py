"""Owner-scoped references to original tasks. A reference conveys no authority."""

import json
import secrets
from dataclasses import replace

from .conversation_quality import direct
from . import conversation_followups as followups
from . import conversation_worklog as worklog
from . import conversation_task_choices as choices
from . import conversation_task_focus as focus
from .conversation_controls import enabled
from . import skill_continuity, work_log_guard
from .business_skills import skill_bundle, validate_binding
from .endpoint_instances import instance_key
from .store_transactions import store_transaction
from .task_state_rules import ACTIVE_TASK_STATUSES

PROFILES = skill_continuity.WRITE_PROFILES
_STATUS = {
    "active": "处理中",
    "running": "处理中",
    "waiting_user": "等待本人操作",
    "succeeded": "已完成",
    "failed": "办理失败",
    "partially_succeeded": "部分完成",
    "expired": "已过期",
    "canceled": "已取消",
    "superseded": "已被替代",
    "outcome_unknown": "结果未知，请核验原任务，切勿重复提交",
}


def initialize(db):
    from . import conversation_opinion_facts, conversation_pending, conversation_task_views, business_target_claims

    business_target_claims.initialize(db)
    conversation_task_views.initialize(db)
    conversation_opinion_facts.initialize(db)
    conversation_pending.initialize(db)
    db.executescript("""
        CREATE TABLE IF NOT EXISTS conversation_business_tasks(
            task_id TEXT PRIMARY KEY, subject TEXT NOT NULL, conversation TEXT, epoch INTEGER,
            code TEXT NOT NULL, kind TEXT NOT NULL, endpoint TEXT NOT NULL,
            host TEXT NOT NULL, instance TEXT NOT NULL, lease_version INTEGER,
            binding TEXT, content_hash TEXT, log_date TEXT, request_hash TEXT, UNIQUE(subject, code));
        CREATE INDEX IF NOT EXISTS conversation_task_lookup
            ON conversation_business_tasks(subject, conversation, epoch);
        CREATE TABLE IF NOT EXISTS conversation_task_turns(
            turn TEXT PRIMARY KEY, task_id TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS conversation_resumptions(
            task_id TEXT NOT NULL, interaction TEXT NOT NULL, state TEXT NOT NULL,
            PRIMARY KEY(task_id, interaction));
    """)


def erase(db, cid):
    from . import conversation_opinion_facts, conversation_pending

    conversation_opinion_facts.erase(db, cid)

    conversation_pending.erase(db, cid)
    db.execute("""DELETE FROM conversation_task_views WHERE task_id IN
               (SELECT task_id FROM conversation_business_tasks WHERE conversation=?)""", (cid,))
    db.execute(
        """DELETE FROM conversation_task_turns WHERE task_id IN
        (SELECT task_id FROM conversation_business_tasks WHERE conversation=?)""",
        (cid,),
    )
    # Retain the original transaction and daily duplicate protection, sever the shared reference.
    db.execute(
        "UPDATE conversation_business_tasks SET conversation=NULL,epoch=NULL WHERE conversation=?",
        (cid,),
    )


def reviewed(service, sid, profile, digest):
    return profile in PROFILES.get(sid, ()) and service.skills.registry.get(sid)["content_hash"] == digest


def _require(ok):
    if not ok:
        raise PermissionError("Original task unavailable")


def _binding(service, db, subject, tid, kind):
    binding = service.skills.for_task(subject, tid, connection=db)
    if kind in ("query","login"):
        _require(binding is None)
        return None
    _require(binding and binding["profile"] == kind)
    sid = binding["skill_id"]
    current = service.skills.current(sid,db)
    _require(reviewed(service, sid, kind, current["content_hash"]))
    _require(skill_continuity.compatible(service.skills,db,binding,"resume"))
    validate_binding(service, subject, binding)
    return binding


def _active(db, claim):
    from .conversation_decisions import _live

    _require(_live(db, claim))


def _authorize(service, subject, credential, scopes):
    resolver = service._task_plan_authority_resolver
    _require(callable(resolver))
    identity = resolver(credential, set(scopes))
    _require(identity and identity["user_subject"] == subject and identity["token_id"] == credential)


def _pending_scopes(service, command=None):
    from .quick_queries import CAPABILITY

    scopes = set(service.planning_required_scopes(CAPABILITY))
    if command:
        scopes.update(service.planning_required_scopes(command["capabilityName"]))
        for item in command["selectedItems"]:
            scopes.update(service.planning_required_scopes(item["display_summary"]["prepare_capability"]))
    return scopes


def reserve(db, row, action_id, tid):
    """Bind ownership atomically with task creation, before invoking the coordinator."""
    _require(db.execute("""UPDATE conversation_actions SET task_id=?
        WHERE turn=? AND action_id=? AND task_id IS NULL""", (tid, row["id"], action_id)).rowcount == 1)


def bind_card(db, action_id, tid, *, kind="card"):
    from .conversation_actions import bind_task
    current = db.execute("SELECT current_interaction_id FROM agent_tasks WHERE task_id=?", (tid,)).fetchone()
    _require(current and current[0])
    bind_task(db, action_id, tid, current[0], kind=kind)


def _attach(db, service, host, claim, tid, kind, log_date=None, request_hash=None):
    row = claim.row
    subject = row["subject"]
    _active(db, claim)
    origin = db.execute(
        """SELECT * FROM agent_tasks WHERE task_id=? AND user_subject=?
        AND agent_host=? AND origin_endpoint_id=?""",
        (tid, subject, host["agentHost"], row["endpoint"]),
    ).fetchone()
    _require(origin)
    if kind in ("query", "single", "batch"):
        from . import conversations as conv

        credential = conv.endpoints(db, subject)[row["endpoint"]]["credential"]
        command = None if kind == "query" else json.loads(origin["summary_json"])["command"]
        _authorize(service, subject, credential, _pending_scopes(service, command))
    binding = _binding(service, db, subject, tid, kind)
    lease = db.execute(
        """SELECT version FROM agent_task_coordinator_leases
        WHERE task_id=? AND user_subject=? AND agent_host=? AND host_instance_id=? AND state='active'
        AND julianday(expires_at)>julianday('now')""",
        (tid, subject, host["agentHost"], host["hostInstanceId"]),
    ).fetchone()
    _require(lease)
    register_task(db, row, host, tid, kind, lease[0], binding and binding["binding_id"],
                  binding and binding["snapshot"]["content_hash"], log_date, request_hash)
    if action_id := getattr(claim, "action_id", None):
        reserve(db, row, action_id, tid)
    else:
        db.execute("INSERT INTO conversation_task_turns VALUES(?,?)", (row["id"], tid))
    return lease[0]


def register_task(db, row, host, tid, kind, lease, binding=None, content=None, day=None, request=None):
    """Mark a task as shared even when a read has no turn-wide view or follow-up."""
    db.execute("""INSERT INTO conversation_business_tasks VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
               (tid, row["subject"], row["conversation"], row["epoch"], secrets.token_hex(4).upper(),
                kind, row["endpoint"], host["agentHost"], host["hostInstanceId"], lease,
                binding, content, day, request))
    # Suppress the private chat fanout in the same transaction as task.created.
    db.execute("DELETE FROM user_timeline WHERE task_id=? AND entry_type='task_event'", (tid,))
    db.execute("UPDATE task_subscriptions SET state='inactive' WHERE task_id=?", (tid,))
    db.execute("DELETE FROM notification_outbox WHERE task_id=? AND state='pending'", (tid,))


_JOIN = """SELECT b.*,t.title,t.status,t.current_interaction_id FROM conversation_business_tasks b
    JOIN agent_tasks t ON t.task_id=b.task_id AND t.user_subject=b.subject
    AND t.origin_endpoint_id=b.endpoint AND t.agent_host=b.host """


def _check(db, service, task, *, dispatch=False):
    from . import conversation_pending

    subject, tid = task["subject"], task["task_id"]
    _require(service)
    from .conversation_task_scope import renewed_decision
    iid = task["current_interaction_id"]
    # A blocked handoff has no execution claim. Projection and explicit resume
    # may use only the same renewed owner decision as the dispatcher.
    blocked = (not dispatch and iid and task["kind"] in ("controlled", "single", "batch")
               and db.execute("""SELECT 1 FROM conversation_resumptions
                   WHERE task_id=? AND interaction=? AND state='blocked'""", (tid, iid)).fetchone())
    renewed = (dispatch or blocked) and renewed_decision(db, subject, tid, iid)
    if renewed and blocked:
        from .conversation_execution import authority
        authority(db, task)
    if task["kind"] == "controlled":
        from .conversation_task_import import check, _check_grants
        if renewed:
            _check_grants(db, service, task)
        else:
            check(db, service, task)
        return None
    binding = _binding(service, db, subject, tid, task["kind"])
    _require((binding and binding["binding_id"]) == task["binding"])
    _require((binding and binding["snapshot"]["content_hash"]) == task["content_hash"])
    if task["kind"] == "login":
        from .conversation_login import SYSTEMS
        _require(task["request_hash"] in SYSTEMS)
        service.user_grants.require_tool(subject, task["request_hash"] + "_session_login")
    if renewed and task["kind"] in ("single", "batch"):
        source = conversation_pending.task_source(db, subject, tid)
        _require(source and source["profile"] == task["kind"] and conversation_pending._check_source(service, db, source))
    elif task["kind"] in ("query", "single", "batch"):
        _require(conversation_pending.permitted(service, db, subject, tid))
    return binding


def describe(db, service, row, cache=None, *, task_id=None, review=False):
    key = ("task", row["id"], task_id, review)
    if cache is not None and key in cache:
        return cache[key]
    link = (task_id,) if task_id else db.execute(
        "SELECT task_id FROM conversation_task_turns WHERE turn=?", (row["id"],)).fetchone()
    result = None
    if not link:
        choices.validate_projection(db, service, row)
    if link:
        task = db.execute(
            _JOIN + " WHERE b.task_id=? AND b.subject=? AND b.conversation=? AND b.epoch=?",
            (link[0], row["subject"], row["conversation"], row["epoch"]),
        ).fetchone()
        _require(task)
        reentered = status_only = False
        try:
            _check(db, service, task)
        except PermissionError:
            if not review or not task_id:
                raise
            from .conversation_tool_operations import renewed_review
            from .conversation_cards import describe as card_description
            reentered = card_description(db, task, task["status"]).get("action") == "open"
            renewed_review(db, service, task, status_only=not reentered)
            status_only = not reentered
        from . import conversation_lifecycle

        lifecycle = conversation_lifecycle.describe(db, task)
        if lifecycle.get("canCancel") or lifecycle.get("canRestore"):
            from .conversations import digest

            lifecycle["cardRevision"] = digest(task["task_id"], task["current_interaction_id"])[:16]
        status = lifecycle.get("status", task["status"])
        if (
            status in ACTIVE_TASK_STATUSES
            and db.execute(
                """SELECT 1 FROM conversation_resumptions WHERE task_id=? AND interaction=?
               AND state='uncertain'""",
                (task["task_id"], task["current_interaction_id"]),
            ).fetchone()
        ):
            # Conservative shared projection only; never change the original ledger.
            status = "outcome_unknown"
        # A follow-up can arrive through a different endpoint from the task owner.
        host, instance = instance_key(task["host"], task["instance"])
        result = {
            **(lifecycle if status != "outcome_unknown" else {}),
            "taskId": task["task_id"],
            "hostType": host,
            "instanceId": instance,
            "code": task["code"],
            "kind": task["kind"],
            "status": status,
            "title": task["title"],
        }
        if task["kind"] == "controlled":
            from .conversation_task_import import label
            result["title"] = label(task["request_hash"])
        if task["kind"] in ("single", "batch", "fill", "login", "controlled"):
            from . import conversation_cards
            result["card"] = conversation_cards.describe(db, task, status)
            if status_only:
                result["card"]["action"] = None
                result.update(canCancel=False, canRestore=False, canModify=False)
            if reentered:
                _require(result["card"].get("action") == "open")
                result.update(canCancel=False, canRestore=False, canModify=False, renewedReview=True)
            if task["kind"] == "fill" and (status in ACTIVE_TASK_STATUSES or result.get("canRestore")):
                # An older active card must not keep offering a write after
                # a different entry point lost its result. Preserve its own status.
                if work_log_guard.unknown_day(db, task["subject"], task["log_date"]):
                    result.update(canRestore=False, canModify=False)
                    result["card"] = dict(action=None, inactive=True, progress="",
                                          label="同日有日志结果待核实，请先核对原任务，不要重复提交")
            if status in ACTIVE_TASK_STATUSES and task["current_interaction_id"]:
                from .conversations import digest
                result["cardRevision"] = digest(task["task_id"], task["current_interaction_id"])[:16]
    if cache is not None:
        cache[key] = result
    return result


def _reply(service, claim, tid, text=None, *, outcome="continue", reason="task_selected"):
    from .conversation_skills import _hash

    subject = claim.row["subject"]
    with service.tasks._connect() as db:
        db.execute("BEGIN")
        task = describe(db, service, claim.row)
        _require(task and task["taskId"] == tid)
        binding = service.skills.for_task(subject, tid, connection=db)
    if task["status"] == "outcome_unknown":
        outcome, reason = "lookup", "task_outcome_unknown"
        text = "本次处理结果尚未核实，请核对原任务，不要重复提交。"
    if not text and task["status"] in ("expired", "canceled"):
        outcome, reason = "reselect", "card_inactive"
        text = "原核对卡" + _STATUS[task["status"]] + "。"
    if not text:
        if task["kind"] in ("fill", "preview"):
            report = worklog.public_decision(service, subject, tid)
            text, outcome, reason = report["reply"], report["outcome"], report["reason"]
        elif task["kind"] == "controlled":
            text = task["title"] + " · " + _STATUS[task["status"]] + "。"
        else:
            text = "OA 任务" + _STATUS[task["status"]] + "。"
    card = task.get("card") or {}
    if task.get("canRestore"):
        text += " 请重新核对材料，恢复后需重新录入个人修改。"
    elif card.get("progress") and task["status"] != "outcome_unknown":
        text += "\n" + card["progress"] + " · " + card["label"]
        if task["kind"] == "batch" and card["action"] == "open":
            text += "。请逐项确认，每次只提交当前一项。"
    elif card.get("action") == "open":
        text += " 请在安全卡片中" + card["label"] + "。"
    elif card.get("action") == "submit":
        text += " 授权尚未执行，请核对后再提交。"
    if task["kind"] == "fill" and task["status"] == "waiting_user":
        if card.get("inactive") and reason == "worklog_waiting":
            text, outcome, reason = card["label"] + "。", "reselect", "card_inactive"
        elif task.get("canModify"):
            text += " 请核对当天是否已有草稿或日志，避免重复填写。可在工作台原任务中选择“核对当天已有日志”。"
        text += worklog.card_deadline(card)
    if task.get("canModify") and not text.startswith("待确认取消"):
        text += " 要调整工时，可发送「换成两个小时」。"
    result = direct(text, outcome, reason, purpose="task")
    if (card.get("action") == "open" and reason in ("task_selected", "pending_duplicate", "pending_selected")
            and task["kind"] in ("single", "batch", "fill", "controlled")):
        result["requestedCard"] = task.get("cardRevision")
    if binding:
        snap = binding["snapshot"]
        result["skill"] = {
            "id": binding["skill_id"],
            "profile": binding["profile"],
            "version": binding["version"],
            "name": snap["manifest"]["name"],
            "content_hash": snap["content_hash"],
            "source_id": None,
            "resources": [
                {"path": p, "sha256": _hash(snap["resources"][p])}
                for p in skill_bundle(binding)["loaded_resources"]
            ],
        }
    return result


def _existing_log(db, service, row, request, signature):
    """Reference only an accessible original. Never renew, resume or submit it."""
    from . import conversation_heads, conversation_lifecycle

    subject, day = row["subject"], request["log_date"]
    same_scope = (subject, row["conversation"], row["epoch"], day, signature)
    if request["profile"] == "preview":
        if request.get("refresh"):
            return None
        prior = db.execute(
            _JOIN + """WHERE b.subject=? AND b.conversation=? AND b.epoch=? AND b.log_date=?
            AND b.request_hash=? AND b.kind='preview' ORDER BY t.created_at DESC LIMIT 1""",
            same_scope,
        ).fetchone()
        if not prior or prior["status"] != "succeeded":
            return None
        _check(db, service, prior)
        if worklog.public_decision(service, subject, prior["task_id"])["reason"] != "worklog_preview":
            return None
        db.execute("INSERT INTO conversation_task_turns VALUES(?,?)", (row["id"], prior["task_id"]))
        sources = "和".join({"done": "已办", "sent": "已发"}[key] for key in request["collections"])
        return direct(
            f"已有 {day} 的同来源草稿，请在原任务中核对。未重新读取 OA，未提交。"
            f"需要更新时可发送「根据 {day} 的 OA {sources}重新预览工作日志草稿」。",
            "continue", "worklog_duplicate", purpose="task",
        )

    endpoint = row["endpoint"] if "endpoint" in row.keys() else None
    conflict = work_log_guard.conflict(db, subject, day, endpoint=endpoint)
    if conflict:
        # Only the original conversation may attach a task to this reply.
        prior = db.execute(
            _JOIN + """WHERE b.task_id=? AND b.subject=? AND b.conversation=? AND b.epoch=?
            AND b.log_date=? AND b.kind='fill'""",
            (conflict.task_id, *same_scope[:-1]),
        ).fetchone()
        if not prior:
            if conflict.unknown:
                return direct(conflict.message, "lookup", "task_outcome_unknown", purpose="task")
            return direct(conflict.message, "decline", "worklog_duplicate", purpose="task")
    else:
        prior = db.execute(
            _JOIN + """WHERE b.subject=? AND b.kind='fill' AND b.log_date=? AND b.request_hash=?
            AND t.status NOT IN ('failed','expired','canceled','superseded')
            ORDER BY t.created_at DESC LIMIT 1""",
            (subject, day, signature),
        ).fetchone()
    if not prior:
        # A swept, untouched card can still be restored on the original task.
        prior = db.execute(
            _JOIN + """WHERE b.subject=? AND b.conversation=? AND b.epoch=? AND b.log_date=?
            AND b.request_hash=? AND b.kind='fill' ORDER BY t.created_at DESC LIMIT 1""",
            same_scope,
        ).fetchone()
        if not prior or not conversation_lifecycle.describe(db, prior).get("canRestore"):
            return None
    same = prior["conversation"] == row["conversation"] and prior["epoch"] == row["epoch"]
    task = None
    if same:
        _check(db, service, prior)
        db.execute("INSERT INTO conversation_task_turns VALUES(?,?)", (row["id"], prior["task_id"]))
        task = describe(db, service, row)
    if (conflict and conflict.unknown) or (task and task["status"] == "outcome_unknown"):
        return direct("当天的日志提交结果尚未核实，未重复发起。请核对原任务，不要重复提交。",
                      "lookup", "task_outcome_unknown", purpose="task")
    message = "已有填报任务或结果待核实，未重复发起。请在工作台核对原任务。"
    if task and prior["request_hash"] == signature:
        card = task.get("card") or {}
        if task.get("canRestore"):
            message = "原日志填写卡已过期，未提交，未重复发起。请在原任务中核对材料后恢复，个人修改需重新录入。"
        elif card.get("inactive"):
            message = "原日志" + card["label"] + "，未重复发起。"
        elif task["status"] == "succeeded":
            verified = worklog.public_decision(service, subject, prior["task_id"])
            message = verified["reply"] + "未重复发起。"
        elif card.get("action") == "open":
            message = "已定位到原日志，请在安全卡片中核对，未重复发起。" + worklog.card_deadline(card)
            if conversation_heads.enabled(db, subject):
                return {**direct(message, "continue", "worklog_duplicate", purpose="task"),
                        "requestedCard": task["cardRevision"]}
        elif card.get("action") == "submit":
            message = "原日志已授权，尚未提交。请在原任务中核对，未重复发起。" + worklog.card_deadline(card)
    return direct(message, "decline", "worklog_duplicate", purpose="task")


def _new_log(service, subject, host, token, claim, request, item, today, still_active):
    row = claim.row
    profile, day = request["profile"], request["log_date"]
    action_id = getattr(claim, "action_id", None)
    steps = request.get("proposal", {}).get("steps", [])
    reads = [s.get("arguments", {}) for s in steps[:-3]]
    selection = steps[-2].get("arguments", {}).get("confirmedSelection") if steps else None
    signature = worklog.log_signature(day, request["collections"], request.get("hours"), request.get("project"),
                                      reads, selection)
    _authorize(
        service,
        subject,
        token,
        service.task_plan_required_scopes(worklog.proposal_for(request)),
    )
    with store_transaction(service.tasks) as db:
        _active(db, claim)
        if action_id:
            if work_log_guard.conflict(db, subject, day) or db.execute(
                    """SELECT 1 FROM conversation_business_tasks b JOIN agent_tasks t ON t.task_id=b.task_id
                       WHERE b.subject=? AND b.kind='fill' AND b.log_date=? AND b.request_hash=?
                         AND t.status='succeeded'""", (subject, day, signature)).fetchone():
                return dict(status="conflict", result=dict(cardPrepared=False, submitted=False))
        elif prior := _existing_log(db, service, row, request, signature):
            return prior
        endpoint = db.execute(
            "SELECT conversation_ref FROM client_endpoints WHERE endpoint_id=? AND user_subject=?",
            (row["endpoint"], subject),
        ).fetchone()
        bid = service.skills.bind(
            subject,
            "oa-work-log",
            profile,
            expected_version=item["version"],
            connection=db,
        )
        task, reused = service.tasks.ensure_task(
            user_subject=subject,
            agent_host=host["agentHost"],
            host_task_key="shared-worklog:" + (action_id or row["id"]),
            origin_endpoint_id=row["endpoint"],
            active_conversation_ref=endpoint[0],
            title=("工作日志填报 " if profile == "fill" else "工作日志草稿 ") + day,
            connection=db,
        )
        _require(not reused)
        tid = task["task_id"]
        service.skills.attach(subject, tid, bid, connection=db)
        binding = service.skills.binding(subject, bid, connection=db)
        _require(binding["snapshot"]["content_hash"] == item["content_hash"])
        lease = service.host_contract.acquire_coordinator_lease(
            task_id=tid,
            user_subject=subject,
            host_instance_id=host["hostInstanceId"],
            agent_host=host["agentHost"],
            lease_seconds=600,
            connection=db,
        )
        _attach(db, service, host, claim, tid, profile, day, signature)
    try:
        service.skills.record_load(
            subject,
            "oa-work-log",
            profile,
            "SKILL.md",
            {
                "status": "succeeded",
                "binding_id": bid,
                "version": binding["version"],
                "loaded_resources": skill_bundle(binding)["loaded_resources"],
            },
            agent_host=host["agentHost"],
            accepted_level="L3",
        )
        service.runtime_governance.ensure_trace(
            user_subject=subject,
            task_id=tid,
            origin_endpoint_id=row["endpoint"],
            host_type=host["agentHost"],
            host_instance_id=host["hostInstanceId"],
            host_run_id=task["host_task_key"],
            request_kind="interaction",
        )
        worklog.start(
            service,
            subject,
            task,
            binding,
            claim.message,
            request=request if action_id else None,
            still_active=still_active,
            token=token,
            lease_version=lease["version"],
            today=today,
        )
    except Exception:
        # An interrupted preparation with no durable plan and no linked
        # operations cannot have crossed a business submission boundary.
        with store_transaction(service.tasks) as db:
            if db.execute(
                """SELECT 1 FROM agent_tasks t WHERE task_id=? AND user_subject=?
                AND status='active' AND current_interaction_id IS NULL AND current_operation_id IS NULL
                AND NOT EXISTS (SELECT 1 FROM task_plans WHERE parent_task_id=t.task_id)
                AND NOT EXISTS (SELECT 1 FROM task_operations WHERE task_id=t.task_id)
                AND NOT EXISTS (SELECT 1 FROM task_interactions WHERE task_id=t.task_id)""",
                (tid, subject),
            ).fetchone():
                service.tasks.fail_task(
                    task_id=tid,
                    user_subject=subject,
                    error_code="SHARED_PLAN_NOT_CREATED",
                    message="未创建日志计划，未提交。",
                    connection=db,
                )
        raise
    if action_id:
        with store_transaction(service.tasks) as db:
            _active(db, claim)
            plan = service.task_plans.get_for_task(parent_task_id=tid, user_subject=subject)
            if plan and not plan.get("commit_operation_id"):
                empty = worklog.empty_work_log_outcome(plan)
                if empty:
                    return dict(status="succeeded", result=dict(cardPrepared=False, submitted=False,
                                sourceComplete=True, message=empty["message"]))
                if plan["effect_outcome"] == "source_incomplete" or plan["terminal_reason"] == "LOG_SELECTION_CHANGED":
                    return dict(status="partial", result=dict(cardPrepared=False, submitted=False,
                                sourceComplete=False, message="来源未查全或原勾选已变化，请重新核对。未生成填写卡。"))
            bind_card(db, action_id, tid)
        return dict(status="succeeded", result=dict(cardPrepared=True, submitted=False))
    return _reply(service, claim, tid)


def original_command(question, *, service, claim, disabled):
    try:
        if claim and choices.command(question):
            return True
        follow = followups.parse(question)
        if question.strip().startswith(("回到第", "回到刚才", "切回第", "切回任务", "切回原任务")):
            return True
        if disabled and follow and follow.contextual:
            if not claim:
                return False
            with service.tasks._connect() as db:
                return followups.focus(db, claim.row, follow) is not None
        return follow is not None
    except followups.Clarify:
        # An ambiguous follow-up is not necessarily a task command. In the
        # native lane a proposal may refer to a rendered business list. It
        # cannot cancel a task or bypass a missing source.
        if claim and not disabled and (claim.row.get("tool_route") or {}).get("trustedPrepare"):
            from . import conversation_skills
            if conversation_skills.native_choice(claim) and not claim.row["context"]["selected"]:
                return False
        return True


def route(
    service,
    subject,
    token,
    host,
    claim,
    decision,
    catalog,
    question,
    today,
    still_active,
):
    from agentbridge.workspace.work_log_recovery import request as original_log

    from . import conversation_pending as pending
    from .conversation_resume import resume
    from .conversation_skills import _authorized

    sid = decision.get("id")
    follow = None
    ctx = claim.row.get("context") or {}
    try:
        if command := choices.command(question):
            if decision["status"] != "ordinary" or claim.choice:
                return direct("请单独选择事项，不要指定其他助手。", "clarify", "task_skill_conflict", purpose="task")
            _require(_authorized(service, subject, token, host) and still_active())
            if command == "exit":
                focus.block(service, claim, exit_task=True)
                return direct("已退出当前事项。未取消或修改任何任务。", "continue", "task_exit", purpose="task")
            if claim.row["channel"] != "telegram":
                return direct("请在网页点选对应消息的「切回此事项」或「引用这条」。私聊选码只能在原私聊使用。", "decline", "task_channel", purpose="task")
            if command == "invalid":
                focus.block(service, claim)
                return direct("请只发送一个选择码或回复候选消息选择一项。未执行操作。", "clarify", "task_code", purpose="task")
            if command == "pick":
                picked = choices.pick(service, claim)
                if picked["reason"] == "task_menu_invalid":
                    focus.block(service, claim)
                return picked
            return choices.offer(service, claim, command)
        # Explicit date-based recovery is read-only, including when the
        # referenced authorization just became ready on a different surface.
        target = original_log(question)
        if target and target[1] is None:
            _require(
                decision["status"] == "ordinary"
                and not claim.choice
                and _authorized(service, subject, token, host)
            )
            return resume(
                service,
                subject,
                token,
                claim,
                "查看",
                None,
                still_active,
                day=target[0],
            )
        from . import conversation_tool_progress
        if (decision["status"] == "ordinary" and not claim.choice and not claim.preference
                and conversation_tool_progress.pending(service, claim, question)):
            # An explicit analysis continuation has no authority over tasks.
            return None
        switch = pending.previous_item(service, claim, question)
        follow = switch or followups.parse(question)
        if follow and follow.contextual:
            with service.tasks._connect() as db:
                if not followups.last_reference(db, claim.row):
                    return None
        if follow and not enabled("task-actions") and follow.action not in ("查看", "材料"):
            return direct("共享任务操作已暂停。请在工作台核对原任务。", "decline", "task_paused", purpose="task")
        if follow and not follow.code:
            with service.tasks._connect() as db:
                focus.guard(db, claim.row)
        if follow and (follow.detail or follow.hours and not follow.code or follow.action in ("材料", "拟写", "改写")):
            with service.tasks._connect() as db:
                db.execute("BEGIN")
                follow = followups.focus(db, claim.row, follow)
        if follow:
            if decision["status"] != "ordinary" or claim.choice:
                return direct("请单独发送原任务指令，不要选择其他助手。", "clarify", "task_skill_conflict", purpose="task")
            _require(_authorized(service, subject, token, host) and still_active())
            if switch and ctx.get("selected") and (ctx["selection"] == "focus" or switch.family == "oa"):
                # The verified return refers to a different business turn in
                # the same frozen view. Keep all version and receipt checks.
                claim = replace(claim, row=dict(claim.row, context=dict(ctx, selected=None, selection="switch")))
            return resume(
                service,
                subject,
                token,
                claim,
                follow.action,
                follow.code,
                still_active,
                family=follow.family,
                hours=follow.hours,
                explicit_resume=follow.explicit_resume,
                style=follow.style,
                wording=follow,
            )
        if sid and sid not in PROFILES:
            return None
        kind = pending.intent(question)
        request = None if kind else worklog.parse(question, decision.get("profile"), today=today)
        if not kind and not request:
            return direct("请明确要办理的待办序号，或工作日志的日期和 OA 来源。", "clarify", "task_scope", purpose="task") if sid else None
        if kind in ("single", "batch") or request:
            if not enabled("task-actions"):
                return direct("共享任务操作已暂停。请在工作台核对原任务。", "decline", "task_paused", purpose="task")
            if kind and not pending.selection(question).code:
                with service.tasks._connect() as db:
                    focus.guard(db, claim.row, numbered=bool(pending.selection(question).numbers))
        if ctx.get("selected") and (not kind or kind == "query"):
            return direct("新建业务与本次引用不能合并，请先取消引用或退出事项。", "clarify", "task_reference_conflict", purpose="task")
        expected = "oa-pending" if kind else "oa-work-log"
        _require(not sid or sid == expected)
        profile = kind or request["profile"]
        _require(not decision.get("source_id"))
        item = next((i for i in catalog["items"] if i["id"] == expected), None)
        if sid or profile not in ("query", "detail"):
            _require(item and item["version"] == decision.get("version", item["version"]))
            _require(not decision.get("profile") or decision["profile"] in item["profiles"])
            _require(profile in ("query", "detail") or profile in item["profiles"])
        _require(_authorized(service, subject, token, host) and still_active())
        claim = replace(claim, message=question)
        if kind:
            choice = (
                {
                    "skill_id": sid,
                    "version": item["version"],
                    "profile": decision.get("profile"),
                }
                if sid
                else None
            )
            if kind in ("query","single","batch","detail"):
                with service.tasks._connect() as db:
                    session = pending.actions._oa_session(db,subject)
                if session and session["state"] in ("expired","awaiting_login"):
                    from . import conversation_login
                    return conversation_login.begin(service,host,claim,"oa",read=kind=="query")
            result = pending.start(
                service,
                subject,
                host,
                claim,
                still_active=still_active,
                choice=choice,
                attach=lambda db, tid, k: _attach(db, service, host, claim, tid, k),
            )
            return _reply(
                service, claim, result["taskId"], result["reply"],
                outcome=result.get("outcome", "continue"), reason=result.get("reason", "pending_selected"),
            )
        return _new_log(service, subject, host, token, claim, request, item, today, still_active)
    except (
        followups.Clarify,
        pending.PendingError,
        worklog.WorkLogRequestError,
    ) as exc:
        if getattr(exc,"reason",None) == "oa_login" and pending.intent(question):
            from . import conversation_login
            return conversation_login.begin(service,host,claim,"oa",read=pending.intent(question)=="query")
        if (
            getattr(exc, "menu", None) and claim.row["channel"] == "telegram"
            and not claim.row.get("context", {}).get("selected")
            and decision["status"] == "ordinary" and not claim.choice
            and _authorized(service, subject, token, host) and still_active()
        ):
            menu = choices.offer(service, claim, exc.menu, fallback=str(exc))
            if exc.outcome == "reselect":
                menu.update(outcome=exc.outcome, reason=exc.reason)
            return menu
        if follow and not getattr(exc, "menu", None) and ctx:
            focus.block(service, claim)
        return exc.decision("task")
    except (ValueError, KeyError, PermissionError):
        return direct("无法核实本次业务请求、原任务或权限。请在工作台查看原任务，勿重复提交。", "decline", "task_unavailable", purpose="task")
