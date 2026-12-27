"""Isolated T096/T103/T022 pilot, deliberately absent from the production catalog.

The caller holds a central decision claim, before any model snapshot is issued.
Only a schema leaves Central. An accepted proposal ends in a central decision,
never a tool result, a presentation URL, a resume call or a business submission.
"""
import json
from typing import NamedTuple

from . import actionable_results as actions
from . import conversation_context as context
from . import conversation_decisions as decisions
from . import conversation_followups as followups
from . import conversation_lifecycle as lifecycle
from . import conversation_media as media
from . import conversation_pending as pending
from . import conversation_skills as skills
from . import conversation_task_cancellation as cancellation
from . import conversation_task_choices as choices
from . import conversation_task_focus as focus
from . import conversation_tasks as tasks
from . import conversation_tool_catalog as catalog
from . import conversations as conv
from .conversation_controls import enabled
from .conversation_tasks import _require
from .field_submissions import FieldSubmissionIntegrityError, _submission_from_row
from .store_transactions import store_transaction

GET = "agentbridge_interaction_get"
CANCEL = "agentbridge_task_cancel"
LEAVE = "oa_leave_approval_prepare"
_DESCRIPTIONS = {
    GET: "核验本人所选的有效原核对卡。可信界面另行打开原卡。",
    CANCEL: "请求本人在工作台确认取消所选的未提交任务。此步不取消，也不撤回业务。",
    LEAVE: "为本人从已展示清单中明确选中的一项请假申请准备核对卡。不填写、授权或提交。",
}


class _Leave(NamedTuple):
    task: str
    operation: str
    source_hash: str
    affair: str
    authority: str


def _check(db, service, host, token, claim):
    """A host may not replace the accepted wording, the view or the originating endpoint."""
    row, ctx = claim.row, claim.row["context"]
    _require(enabled("task-actions") and enabled("presentation-use"))
    _require(not claim.choice and not claim.preference and skills.allows_proposals(claim.message, None, None))
    _require(not any(ctx["options"].get(k) for k in ("businessOrigins", "listConflict", "digestSelection")))
    _require(not media.restricted(db, row["id"]) and claim.intent and not claim.intent.stop(claim))
    tasks._active(db, claim)
    record = db.execute("""SELECT t.*,c.selected,c.selection,c.sources,c.options
        FROM conversation_turns t JOIN conversation_turn_contexts c ON t.id=c.turn WHERE t.id=?""",
        (row["id"],)).fetchone()
    _require(record and record["prompt"] == claim.message
             and record["input_hash"] == decisions.digest(claim.message.strip())
             and all(record[k] == row[k] for k in ("subject", "conversation", "epoch", "endpoint",
                                                   "host", "instance", "channel", "ticket"))
             and record["selected"] == ctx["selected"] and record["selection"] == ctx["selection"]
             and ctx["selection"] in (None, "reply", "switch")
             and ctx["seen"] and dict(json.loads(record["sources"])) == ctx["seen"]
             and json.loads(record["options"]) == ctx["options"])
    subject = row["subject"]
    route = conv.endpoints(db, subject)[row["endpoint"]]
    _require(route["credential"] == token)
    catalog.verify(service, subject, host, token)
    pending._workspace(db, subject, host, row)
    return route["generation"]


def _presented(db, row, ticket):
    # A signed web view also contains rows which have not been rendered yet.
    # Telegram's intake already limits "seen" to eligible delivery receipts.
    if row["channel"] == "web" and ticket not in row["context"]["options"].get("webRendered", ()):
        return None
    return context.source(db, row, ticket)


def _leave(db, service, token, claim, selected):
    row, subject = claim.row, claim.row["subject"]
    _require(selected.kind == "single" and len(selected.numbers) == 1 and not selected.candidate)
    focus.guard(db, row, numbered=True)
    authority = pending._authority(service, db, subject)
    source, items, numbers = pending._chosen(db, claim, authority, service=service)
    _require(tuple(numbers) == selected.numbers)
    prior = db.execute("SELECT ticket FROM conversation_turns WHERE id=?", (source["turn"],)).fetchone()
    visible = prior and _presented(db, row, prior["ticket"])
    _require(visible and visible["task_id"] == source["task"] and decisions.permitted(db, service, visible))
    item = items[numbers[0] - 1]
    _, original = actions._source(db, subject, source["task"], source["operation"])
    chosen, = actions._select(service, original, [item["affair_id"]])
    summary = chosen["display_summary"]
    _require(summary["profile"] == "leave" and summary["prepare_capability"] == "oa.leave.approval.prepare")
    actions._reviewed_current_skill(service, subject, "single", db)
    actions._require_grants(service, subject, [chosen])
    tasks._authorize(service, subject, token, tasks._pending_scopes(service)
                     | set(service.planning_required_scopes(summary["prepare_capability"])))
    return _Leave(source["task"], source["operation"], source["source_hash"], item["affair_id"], authority)


def _card(db, service, token, claim):
    row, subject = claim.row, claim.row["subject"]
    request = followups.parse(claim.message)
    _require(request and request.action in ("查看", "取消") and not request.detail)
    ctx = row["context"]
    _require(request.code or (ctx["selected"] and ctx["selection"] == "reply"))
    focus.guard(db, row)
    tid = context.task_for_selection(db, row)
    task = db.execute(tasks._JOIN + """ WHERE b.subject=? AND b.conversation=? AND b.epoch=?
        AND (? IS NULL OR b.code=?) AND (? IS NULL OR b.task_id=?)""",
        (subject, row["conversation"], row["epoch"], request.code, (request.code or "").upper(), tid, tid)
    ).fetchone()
    _require(task and task["status"] == "waiting_user" and task["kind"] in ("single", "batch", "fill"))
    _require(not request.family or request.family == ("log" if task["kind"] == "fill" else "oa"))
    context.selected_task(db, row, task, request.action, record=False)
    tickets = [ctx["selected"]] if ctx["selected"] else sorted(ctx["seen"], reverse=True)
    prior = next((p for t in tickets if (p := _presented(db, row, t))
                  and p["task_id"] == task["task_id"]), None)
    _require(prior and decisions.permitted(db, service, prior))
    shown, version = choices._source(db, service, row, prior["ticket"])
    _require(shown.get("canCancel") and shown["card"]["action"] == "open")
    # Untouched input only. A completed, dispatched or uncertain interaction
    # cannot be revived through either the status or cancellation path.
    card = lifecycle._card(db, task)
    _require(card and not card[1])
    fields = service.field_submissions
    source = fields._select(db, card[0]["submission_id"])
    fields._verify_integrity(source, include_values=False)
    source = _submission_from_row(source, include_values=False)
    profile, scopes, plan = lifecycle._authority(service, task, source)
    original = lifecycle._verify(db, service, task, source, profile, token, scopes, plan)
    _require(task["endpoint"] in conv.members(db, row["conversation"]))
    registration = db.execute("""SELECT host_version FROM agent_host_registrations
        WHERE user_subject=? AND agent_host=? AND host_instance_id=? AND token_id=?""",
        (subject, task["host"], task["instance"], original)).fetchone()
    _require(registration)
    registered = service.require_host_registration(user_subject=subject, agent_host=task["host"],
        host_instance_id=task["instance"], host_version=registration[0], minimum_level="L3", touch_last_seen=False)
    service.validate_host_call_context(user_subject=subject, registration=registered, task_id=task["task_id"],
        endpoint_id=task["endpoint"], expected_lease_version=task["lease_version"], require_coordinator_lease=True)
    key = GET if request.action == "查看" else CANCEL
    binding = (version, source["schema_hash"], source["expires_at"],
               conv.endpoints(db, subject)[task["endpoint"]]["generation"])
    return key, binding, task, source


def _resolve(db, service, host, token, claim):
    generation = _check(db, service, host, token, claim)
    _require(not context._link(db, claim.row["id"]))
    selected = pending.selection(claim.message)
    if selected:
        key = LEAVE
        binding = _leave(db, service, token, claim, selected)
        task = source = None
    else:
        key, binding, task, source = _card(db, service, token, claim)
    service.user_grants.require_tool(claim.row["subject"], key)
    ref = conv.digest(claim.row["id"], claim.run, generation, key, binding)
    return key, ref, binding, task, source


def offer(db, service, host, token, claim):
    """Return at most one tool, with no target or trusted field arguments."""
    try:
        key, ref, *_ = _resolve(db, service, host, token, claim)
    except (KeyError, ValueError, PermissionError, FieldSubmissionIntegrityError):
        return None
    return catalog._tool(key, _DESCRIPTIONS[key], ["selectionRef"],
                         selectionRef={"type": "string", "enum": [ref]})


def execute(service, host, token, claim, calls):
    """Re-resolve a single proposal and return a direct decision for Central only."""
    _require(isinstance(calls, list) and len(calls) == 1)
    row, subject = claim.row, claim.row["subject"]
    with store_transaction(service.tasks) as db:
        key, ref, binding, task, source = _resolve(db, service, host, token, claim)
        _require(calls == [dict(key=key, args={"selectionRef": ref})])
        if key != LEAVE:
            db.execute("INSERT INTO conversation_task_turns VALUES(?,?)", (row["id"], task["task_id"]))
            notice = cancellation.issue(db, row, task, source) if key == CANCEL else None
    if key != LEAVE:
        return tasks._reply(service, claim, task["task_id"], notice,
                            reason="cancel_requested" if notice else "task_selected")

    def active():
        with service.tasks._connect() as db:
            db.execute("BEGIN")
            _check(db, service, host, token, claim)
            return True

    def attach(db, tid, kind):
        # This runs inside the existing preparation transaction. Roll back the
        # queue before calling the trusted adapter if its frozen target drifted.
        _check(db, service, host, token, claim)
        code = db.execute("SELECT command FROM conversation_pending WHERE task=?", (tid,)).fetchone()
        _, command = actions._load_command(db, subject, tid, code[0])
        _require(kind == "single" and command["capabilityName"] == "oa.leave.approval.prepare"
                 and command["affairIds"] == [binding.affair]
                 and command["sourceTaskId"] == binding.task and command["operationIdSource"] == binding.operation
                 and command["sourceHash"] == binding.source_hash
                 and pending._authority(service, db, subject) == binding.authority)
        tasks._attach(db, service, host, claim, tid, kind)

    result = pending.start(service, subject, host, claim, still_active=active, attach=attach)
    return tasks._reply(service, claim, result["taskId"], result["reply"],
                        outcome=result.get("outcome", "continue"), reason=result.get("reason", "pending_selected"))
