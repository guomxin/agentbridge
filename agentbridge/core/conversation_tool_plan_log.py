"""Bridge a verified OA → draft → Taihua terminal into the existing task coordinator."""
from datetime import date, datetime

from . import conversation_tool_prepare as forms
from .conversation_controls import enabled
from . import conversation_tasks as tasks
from .conversation_tasks import _require
from .store_transactions import store_transaction


def can_read_selection(service, owner, token):
    """An original web read does not grant the current host any new scopes."""
    try:
        scopes = set()
        for capability in ("oa.workflow.done.list", "oa.workflow.sent.list", "taihua.work_log.my.list"):
            service.user_grants.require_capability(owner, capability)
            scopes.update(service.planning_required_scopes(capability))
        tasks._authorize(service, owner, token, scopes)
        return True
    except (KeyError, ValueError, PermissionError):
        return False


def selected(service, host, token, row, state, args, check_current):
    from agentbridge.workspace.daily_prepare import _proposal, check_logs
    from agentbridge.workspace.daily_work import log_day
    from agentbridge.workspace.stores import WorkspaceConflictError
    from . import conversations
    from .conversation_tool_catalog import digest
    from .conversation_tool_plans import SELECTED_PREPARE, _window

    subject = row["subject"]
    check_current()
    try:
        choice, report, rows, draft, expiry = service.daily_work.selected(service, row)
    except (ValueError, WorkspaceConflictError):
        return dict(status="unavailable", message="请从工作台带入有效的本人勾选，未建卡。")
    check_current()
    if not args:
        return dict(status="succeeded", result=dict(
            selectionRef=choice.version, selected=list(choice.refs), draft=draft, expiresAt=expiry,
            sourceDate=report["date"], logDate=choice.log_date, cardPrepared=False, submitted=False))
    _require(state.get("actionId"))
    if args["selectionRef"] != choice.version:
        return dict(status="conflict", message="工作台勾选已更新，请核对新版。未建卡。")
    target = log_day(args.get("log_date", choice.log_date))
    graph = _proposal(report["date"], rows, draft, target)
    graph["steps"][-1]["arguments"].update({k: args[k] for k in ("project", "hours") if k in args})
    proposal, context = _window(row, graph, graph["constraints"])
    chosen = request(proposal, context, state)
    tasks._authorize(service, subject, token, service.task_plan_required_scopes(proposal))

    def verify():
        check_current()
        with service.tasks._connect() as db:
            route = conversations.endpoints(db, subject)[row["endpoint"]]
            _require(route["generation"] == choice.generations.get(row["endpoint"])
                     and route["credential"] == token)
        return dict(user_subject=subject, instance_id=route["instanceId"], endpoint_id=route["id"],
                    host_type=route["hostType"], session_key=None, trace_host=route["channel"])

    try:
        check_logs(service, verify(), verify, rows, report["date"], target)
        _require(service.daily_work.selected(service, row)[0] == choice)
    except (ValueError, WorkspaceConflictError):
        return dict(status="conflict", result=dict(cardPrepared=False, submitted=False))
    return start(service, host, token, row, state, chosen, reserved_card_hash=digest([SELECTED_PREPARE, args]))


def permitted(service, owner, token, route):
    if not (enabled("task-actions") and enabled("presentation-use")
            and all(route.get(k) for k in ("autonomy", "plans", "trustedPrepare", "oa", "taihua"))):
        return False
    try:
        service.user_grants.require_tool(owner, forms.KEYS[forms.LOG])
        forms.check(service, owner, token, forms.LOG)
        item = service.skills.available_item(owner, "oa-work-log", "fill")
        return tasks.reviewed(service, "oa-work-log", "fill", item["content_hash"])
    except (KeyError, ValueError, PermissionError):
        return False


def requested(args):
    return any(step.get("capabilityName") == forms.LOG for step in args["steps"])


def _legacy(proposal, collections, fields):
    """Accept the original v1 /items → /draft contract, never arbitrary bindings.

    Carry forward explicit source arguments. The v2 bundle supplies the
    coverage check missing from v1's bare list before a writable card exists.
    """
    from .conversation_worklog import proposal_for

    if len(proposal["steps"]) != 3 or len(collections) != 1:
        raise ValueError
    source, draft, sink = proposal["steps"]
    args = source.get("arguments", {})
    if (source.get("bindings") or draft.get("transformName") != "work_items_to_log_draft.v1"
            or draft.get("bindings") != {"items": {"step": source["stepKey"], "pointer": "/items"}}
            or sink.get("bindings") != {"content": {"step": draft["stepKey"], "pointer": "/draft"}}):
        raise ValueError
    start, end = args.get("start_date"), args.get("end_date")
    if not start or not end or date.fromisoformat(start) > date.fromisoformat(end):
        raise ValueError
    graph = proposal_for(dict(profile="fill", collections=collections, **fields))
    graph["goal"] = proposal["goal"]
    graph["constraints"]["temporal"].update(start=start, end=end)
    graph["steps"][0]["arguments"] = dict(args)
    basis = "processed_at" if collections[0] == "done" else "initiated_at"
    return graph, dict(absoluteRange=dict(start=start, end=end), stepDateBasis={source["stepKey"]: basis})


def request(proposal, context, state):
    """Lock the actual log date, and independently retain the approved read window."""
    if state.get("analysisTools"):
        raise PermissionError
    fields = proposal["steps"][-1].get("arguments", {})
    day = fields.get("log_date")
    if (not day or date.fromisoformat(day).isoformat() != day
            or set(fields) - {"log_date", "hours", "project"}):
        raise ValueError
    sources = []
    for step in proposal["steps"][:-1]:
        if name := step.get("capabilityName"):
            collection = {"oa.workflow.done.list": "done", "oa.workflow.sent.list": "sent"}.get(name)
            if not collection or collection in sources:
                raise ValueError
            sources.append(collection)
    if not sources or proposal["steps"][-1].get("capabilityName") != forms.LOG:
        raise ValueError
    if not context:
        if proposal["schemaVersion"] != "agentbridge.task-plan.proposal.v1":
            raise ValueError
        proposal, context = _legacy(proposal, sources, fields)
    reads = proposal["steps"][:-3]
    merge, draft, sink = proposal["steps"][-3:]
    refs = (merge.get("bindings") or {}).get("sources", {}).get("items", [])
    if (len(reads) != len(sources) or any(not s.get("capabilityName") or s.get("bindings") for s in reads)
            or merge.get("transformName") != "merge_work_items.v1"
            or len(refs) != len(reads) or {ref["step"] for ref in refs} != {s["stepKey"] for s in reads}
            or any(ref["pointer"] != "" for ref in refs)
            or draft.get("transformName") != "work_items_to_log_draft.v2"
            or (draft.get("bindings") or {}).get("bundle") != dict(mode="single", step=merge["stepKey"], pointer="")
            or sink.get("bindings") != {"content": dict(mode="single", step=draft["stepKey"], pointer="/draft")}):
        raise ValueError
    return dict(profile="fill", collections=sources, proposal=proposal, source_context=context, **fields)


def start(service, host, token, row, state, request, *, reserved_card_hash=""):
    from . import conversation_media as media, conversation_pending as pending
    from . import conversation_tool_proposal as proposals, conversation_tool_trusted as trusted
    from . import conversation_tools as native

    owner = row["subject"]
    group = native.Claim(row["id"], state["view"]["step"], [], row["snapshot"])
    with store_transaction(service.tasks) as db:
        accepted = proposals._claim(db, row)
        claim = native.NativeEffect(accepted.row, service, host, token, group, accepted.message, accepted.run,
                                    state["actionId"], reserved_card_hash=reserved_card_hash)
        _require(claim.live(db) and not media.restricted(db, row["id"]))
        pending._workspace(db, owner, host, claim.row)
        checked, item, day, authority = trusted._log(db, service, token, claim, request)
        _require(checked == request)

    def active():
        with service.tasks._connect() as db:
            db.execute("BEGIN")
            _require(claim.live(db) and pending._authority(service, db, owner) == authority)
            return True

    try:
        return tasks._new_log(service, owner, host, token, claim, checked, item,
                              datetime.fromisoformat(day).date(), active)
    except ValueError as exc:
        # The task may already own the day. Never turn uncertainty into an argument retry.
        raise PermissionError from exc
