"""Task-bound proposals, isolated from ordinary tool discovery and responses.

Only the exact intake, a target-bound schema and a non-executing clarification option leave Central.
An accepted proposal ends in a central decision,
never a tool result, a presentation URL, a resume call or a business submission.
"""
from datetime import datetime
import json
import time
from typing import NamedTuple
from zoneinfo import ZoneInfo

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
from . import conversation_tool_prepare as prepare
from . import conversation_worklog as worklog
from . import conversations as conv
from .conversation_task_import import label
from .conversation_controls import enabled
from .conversation_tasks import _require
from .field_submissions import _submission_from_row
from .store_transactions import store_transaction

GET = "agentbridge_interaction_get"
CANCEL = "agentbridge_task_cancel"
LEAVE = "oa_leave_approval_prepare"
REVIEWED = {**{k: c for c, k in prepare.KEYS.items()}, GET: "interaction.get", CANCEL: "task.cancel"}
_DESCRIPTIONS = {
    GET: "核验本人所选的有效原核对卡。可信界面另行打开原卡。",
    CANCEL: "请求本人在工作台确认取消所选的未提交任务。此步不取消，也不撤回业务。",
    LEAVE: "为本人从已展示清单中明确选中的一项请假申请准备核对卡。不填写、授权或提交。",
}


class _Pending(NamedTuple):
    task: str
    operation: str
    source_hash: str
    affairs: tuple
    authority: str
    capability: str
    kind: str


def _check(db, service, host, token, claim):
    """A host may not replace the accepted wording, the view or the originating endpoint."""
    row, ctx = claim.row, claim.row["context"]
    _require(enabled("task-actions") and enabled("presentation-use"))
    _require(not claim.choice and not claim.preference and skills.allows_proposals(claim.message, None, None))
    _require(not any(ctx["options"].get(k) for k in ("businessOrigins", "listConflict", "digestSelection")))
    _require(not media.restricted(db, row["id"]) and claim.intent and not claim.intent.stop(claim))
    tasks._active(db, claim)
    if route := row.get("tool_route"):
        _require(route == catalog.select(row, host, *row["tool_request"]))
    record = db.execute("""SELECT t.*,c.selected,c.selection,c.sources,c.options
        FROM conversation_turns t JOIN conversation_turn_contexts c ON t.id=c.turn WHERE t.id=?""",
        (row["id"],)).fetchone()
    _require(record and record["prompt"] == claim.message
             and record["input_hash"] == decisions.digest(claim.message.strip())
             and all(record[k] == row[k] for k in ("subject", "conversation", "epoch", "endpoint",
                                                   "host", "instance", "channel", "ticket", "created"))
             and record["selected"] == ctx["selected"] and record["selection"] == ctx["selection"]
             and ctx["selection"] in (None, "reply", "switch")
             and dict(json.loads(record["sources"])) == ctx["seen"]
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


def _pending(db, service, token, claim, selected):
    row, subject = claim.row, claim.row["subject"]
    _require(selected.kind in ("single", "batch") and selected.numbers and not selected.candidate)
    _require(row["context"]["seen"])
    focus.guard(db, row, numbered=True)
    authority = pending._authority(service, db, subject)
    source, items, numbers = pending._chosen(db, claim, authority, service=service)
    _require(tuple(numbers) == selected.numbers)
    prior = db.execute("SELECT ticket FROM conversation_turns WHERE id=?", (source["turn"],)).fetchone()
    visible = prior and _presented(db, row, prior["ticket"])
    _require(visible and visible["task_id"] == source["task"] and decisions.permitted(db, service, visible))
    affairs = tuple(items[n - 1]["affair_id"] for n in numbers)
    _, original = actions._source(db, subject, source["task"], source["operation"])
    chosen = actions._select(service, original, list(affairs))
    capabilities = [i["display_summary"]["prepare_capability"] for i in chosen]
    _require(len(capabilities) == len(affairs) and set(capabilities) <= prepare.SINGLES)
    _require((len(chosen) == 1) == (selected.kind == "single"))
    capability = capabilities[0] if selected.kind == "single" else prepare.BATCH
    if not row.get("tool_route"):
        _require(capability == "oa.leave.approval.prepare")
    actions._reviewed_current_skill(service, subject, selected.kind, db)
    actions._require_grants(service, subject, chosen)
    tasks._authorize(service, subject, token, tasks._pending_scopes(
        service, dict(capabilityName=capability, selectedItems=chosen)))
    # Both kinds of batch use the same frozen rows and item-by-item reviewed workflow.
    key = prepare.KEYS[prepare.MISSED if selected.kind == "batch"
                       and set(capabilities) == {"oa.missed_punch.approval.prepare"} else capability]
    return key, _Pending(source["task"], source["operation"], source["source_hash"], affairs, authority,
                         capability, selected.kind)


def _authorization(db, service, task, token):
    """A still-undecided fieldless card may be located, never authorized, canceled or resumed here."""
    from .write_authorizations import _json_hash

    subject, tid, name = task["subject"], task["task_id"], task["request_hash"]
    _require(task["kind"] == "controlled" and name in prepare.FORMS and name.startswith("smartlight."))
    original = conv.endpoints(db, subject)[task["endpoint"]]["credential"]
    service.require_task_result_access(user_subject=subject, task_id=tid)
    scopes = service.interaction_required_scopes(user_subject=subject, interaction_id=task["current_interaction_id"])
    for credential in {token, original}:
        prepare.check(service, subject, credential, name)
        tasks._authorize(service, subject, credential, scopes)
    auth = db.execute("""SELECT a.plan_json,a.plan_hash,a.expires_at,a.capability_name,a.capability_version,
                o.capability_version AS prepared_version
        FROM agent_tasks t JOIN task_interactions x ON x.task_id=t.task_id AND x.user_subject=t.user_subject
            AND x.interaction_id=t.current_interaction_id AND x.last_state='pending'
        JOIN interactions i ON i.interaction_id=x.interaction_id AND i.user_subject=x.user_subject
            AND i.interaction_type='execution_authorization' AND i.operation_id=t.current_operation_id
        JOIN sessions s ON s.session_id=i.session_id AND s.user_subject=i.user_subject
            AND s.system_id=i.system_id AND s.state='active'
        JOIN task_operations p ON p.task_id=t.task_id AND p.operation_id=i.operation_id AND p.user_subject=t.user_subject
        JOIN operations o ON o.operation_id=p.operation_id AND o.user_subject=p.user_subject
            AND o.status='requires_user_action' AND o.capability_name=?
        JOIN write_authorizations a ON a.authorization_id=i.resource_id AND a.session_id=i.session_id
            AND a.prepare_operation_id=i.operation_id AND a.user_subject=i.user_subject AND a.system_id=i.system_id
            AND a.state='pending' AND a.commit_operation_id IS NULL AND a.decided_at IS NULL
            AND a.expires_at=i.expires_at AND julianday(a.expires_at)>julianday('now')
        WHERE t.user_subject=? AND t.task_id=? AND t.current_interaction_id=?
            AND NOT EXISTS (SELECT 1 FROM conversation_resumptions r WHERE r.task_id=t.task_id)""",
        (name, subject, tid, task["current_interaction_id"])).fetchone()
    _require(auth and auth["capability_name"] == prepare.commit_for(name)
             and auth["capability_version"] == service.registry.get(auth["capability_name"]).version
             and auth["prepared_version"] == service.registry.get(name).version
             and auth["plan_hash"] == _json_hash(auth["plan_json"]))
    return original, (auth["plan_hash"], auth["expires_at"])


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
    _require(task and task["status"] == "waiting_user" and task["kind"] in ("single", "batch", "fill", "controlled"))
    family = "log" if task["kind"] == "fill" else "oa"
    if task["kind"] == "controlled":
        family = {"oa": "oa", "taihua": "log"}.get(task["request_hash"].split(".")[0])
    _require(not request.family or request.family == family)
    context.selected_task(db, row, task, request.action, record=False)
    tickets = [ctx["selected"]] if ctx["selected"] else sorted(ctx["seen"], reverse=True)
    prior = next((p for t in tickets if (p := _presented(db, row, t))
                  and p["task_id"] == task["task_id"]), None)
    _require(prior and decisions.permitted(db, service, prior))
    shown, version = choices._source(db, service, row, prior["ticket"])
    _require(shown["card"]["action"] == "open")
    key = GET if request.action == "查看" else CANCEL
    source = None
    if shown.get("canCancel"):
        # Eligibility is checked afresh both here and by the authenticated confirmation endpoint.
        card = lifecycle._card(db, task)
        _require(card and not card[1])
        fields = service.field_submissions
        source = fields._select(db, card[0]["submission_id"])
        fields._verify_integrity(source, include_values=False)
        source = _submission_from_row(source, include_values=False)
        profile, scopes, plan = lifecycle._authority(service, task, source)
        original = lifecycle._verify(db, service, task, source, profile, token, scopes, plan)
        evidence = (source["schema_hash"], source["expires_at"])
    else:
        _require(key == GET)
        original, evidence = _authorization(db, service, task, token)
    _require(task["endpoint"] in conv.members(db, row["conversation"]))
    registration = db.execute("""SELECT host_version FROM agent_host_registrations
        WHERE user_subject=? AND agent_host=? AND host_instance_id=? AND token_id=?""",
        (subject, task["host"], task["instance"], original)).fetchone()
    _require(registration)
    registered = service.require_host_registration(user_subject=subject, agent_host=task["host"],
        host_instance_id=task["instance"], host_version=registration[0], minimum_level="L3", touch_last_seen=False)
    service.validate_host_call_context(user_subject=subject, registration=registered, task_id=task["task_id"],
        endpoint_id=task["endpoint"], expected_lease_version=task["lease_version"], require_coordinator_lease=True)
    binding = (version, evidence, conv.endpoints(db, subject)[task["endpoint"]]["generation"])
    return key, binding, task, source


def _log(db, service, token, claim, request=None):
    row, subject = claim.row, claim.row["subject"]
    today = datetime.fromtimestamp(row["created"], ZoneInfo("Asia/Shanghai")).date()
    if request is None:
        _require(not row["context"]["selected"])
        request = worklog.parse(claim.message, today=today)
        focus.guard(db, row)
    _require(request and request["profile"] == "fill")
    item = next((item for item in skills._catalog(service, subject)[0]["items"] if item["id"] == "oa-work-log"), None)
    _require(item and "fill" in item["profiles"] and tasks.reviewed(service, item["id"], "fill", item["content_hash"]))
    tasks._authorize(service, subject, token, service.task_plan_required_scopes(worklog.proposal_for(request)))
    prepare.check(service, subject, token, prepare.LOG)
    return request, item, today.isoformat(), pending._authority(service, db, subject)


def _resolve(db, service, host, token, claim):
    generation = _check(db, service, host, token, claim)
    row, subject = claim.row, claim.row["subject"]
    _require(not context._link(db, row["id"]))
    route = row.get("tool_route")
    task = source = None
    if selected := pending.selection(claim.message):
        key, binding = _pending(db, service, token, claim, selected)
    elif route and (parsed := prepare.parse(claim.message, created=row["created"])):
        if route.get("autonomy"):
            from . import conversation_tool_proposal as proposal
            # A standalone form belongs in the ordinary multi-read session.
            # Only original-card and prebound task operations stay exclusive.
            _require(prepare.KEYS[parsed.capability] not in proposal.KEYS)
        focus.guard(db, row)
        binding = prepare.bind(db, service, token, row, parsed)
        key = prepare.KEYS[binding.capability]
    elif route and route.get("oa") and "日志" in claim.message and not followups.parse(claim.message):
        key, binding = prepare.KEYS[prepare.LOG], _log(db, service, token, claim)
    else:
        key, binding, task, source = _card(db, service, token, claim)
    if route:
        if key in (GET, CANCEL):
            _require(route.get("trustedCards"))
        else:
            _require(route.get("trustedPrepare") and route.get(catalog.domain(key)))
    service.user_grants.require_tool(subject, key)
    ref = conv.digest(row["id"], claim.run, generation, key, binding, route,
                      service.user_grants.get(subject)["revision"])
    return key, ref, binding, task, source


def offer(db, service, host, token, claim):
    """Return at most one tool, with no target or trusted field arguments."""
    try:
        key, ref, *_ = _resolve(db, service, host, token, claim)
    except (KeyError, ValueError, PermissionError, RuntimeError):
        return None
    description = _DESCRIPTIONS.get(key) or ("仅准备「" + label(REVIEWED[key]) + "」核对卡，由本人逐项核对。不授权或提交。")
    return catalog._tool(key, description, ["selectionRef"],
                         selectionRef={"type": "string", "enum": [ref]})


def execute(service, host, token, claim, calls):
    """Re-resolve a single proposal and return a direct decision for Central only."""
    _require(isinstance(calls, list) and len(calls) == 1)
    row, subject = claim.row, claim.row["subject"]
    with store_transaction(service.tasks) as db:
        key, ref, binding, task, source = _resolve(db, service, host, token, claim)
        _require(calls == [dict(key=key, args={"selectionRef": ref})])
        if key in (GET, CANCEL):
            db.execute("INSERT INTO conversation_task_turns VALUES(?,?)", (row["id"], task["task_id"]))
            notice = cancellation.issue(db, row, task, source) if key == CANCEL else None
    if key in (GET, CANCEL):
        return tasks._reply(service, claim, task["task_id"], notice,
                            reason="cancel_requested" if notice else "task_selected")

    def active():
        with service.tasks._connect() as db:
            db.execute("BEGIN")
            _check(db, service, host, token, claim)
            return True

    if row.get("tool_route"):
        from .conversation_quality import direct
        from .conversation_tool_proposal import PAGE_FORMS
        # Old clients can still open or cancel a card. Their selectionRef is
        # not an authorization for first-page reads, CAP4 or a persistent plan.
        if not isinstance(binding, prepare.Form) or binding.capability in PAGE_FORMS:
            return direct("此项需本人先确认页面读取或计划启动。请从统一会话工具入口重新提议，本次未建卡、未提交。",
                          "decline", "task_unavailable")
    if isinstance(binding, prepare.Form):
        return prepare.start(service, host, token, claim, binding, _check)
    if key == prepare.KEYS[prepare.LOG]:
        request, item, day, _ = binding
        return tasks._new_log(service, subject, host, token, claim, request, item,
                              datetime.fromisoformat(day).date(), active)

    def attach(db, tid, kind):
        # This runs inside the existing preparation transaction. Roll back the
        # queue before calling the trusted adapter if its frozen target drifted.
        _check(db, service, host, token, claim)
        code = db.execute("SELECT command FROM conversation_pending WHERE task=?", (tid,)).fetchone()
        _, command = actions._load_command(db, subject, tid, code[0])
        _require(kind == binding.kind and command["capabilityName"] == binding.capability
                 and tuple(command["affairIds"]) == binding.affairs
                 and command["sourceTaskId"] == binding.task and command["operationIdSource"] == binding.operation
                 and command["sourceHash"] == binding.source_hash
                 and pending._authority(service, db, subject) == binding.authority)
        tasks._attach(db, service, host, claim, tid, kind)

    result = pending.start(service, subject, host, claim, still_active=active, attach=attach)
    return tasks._reply(service, claim, result["taskId"], result["reply"],
                        outcome=result.get("outcome", "continue"), reason=result.get("reason", "pending_selected"))


class Execution(NamedTuple):
    claim: decisions.Claim
    calls: list
    offered: list


def dispatch(store, service, host, token, claim):
    route = claim.row.get("tool_route") or {}
    if route.get("trustedPrepare") or route.get("trustedCards"):
        return _start(store, service, host, token, claim)


def operate(db, service, row, host, token, action, data):
    if row["state"] != "running":
        return
    record = db.execute("SELECT json_extract(options,'$.trustedNative') FROM conversation_turn_contexts WHERE turn=?",
                        (row["id"],)).fetchone()
    if record and record[0]:
        return _operate(db, service, row, host, token, action, data, json.loads(record[0]))


_SYSTEM = ("仅可为本人本次明确请求调用给定函数一次。原样使用唯一 selectionRef。"
           "不可补充参数、选择其他对象、授权、提交或报告结果。中央将直接回复本人。")


_CLARIFY = "clarify_action"
_QUESTIONS = {
    "target": "请指明想处理的事项或清单中的具体对象。",
    "time": "请补充所需日期和起止时间。",
    "scope": "请说明本次是只查资料、拟方案，还是需要准备核对卡。",
    "conflict": "请求中有相互冲突的条件，请说明希望保留哪些条件。",
}
_ANSWER = catalog._tool(_CLARIFY, "缺少必要信息或意图不清时只追问，不进行任何办理。",
                        ["reason"], reason={"type": "string", "enum": list(_QUESTIONS)})
_CHOICE = ("根据本人本轮要求决定是否准备。目标、范围、时间不明确时可选 clarify_action 追问。"
           "仅在需要实际准备或操作原卡时传入对应的 selectionRef。不得授权、提交或报告未经核实的结果。")


def _revision(route, tool):
    return catalog.digest([route, tool, _ANSWER, _CHOICE] if route.get("autonomy") else [route, tool])


def _save(db, tid, state):
    db.execute("""UPDATE conversation_turn_contexts SET options=json_set(options,'$.trustedNative',json(?))
               WHERE turn=?""", (json.dumps(state, ensure_ascii=False), tid))


def _start(store, service, host, token, claim):
    from . import conversation_tools as native
    row = claim.row
    route = row["tool_route"]
    with store_transaction(store) as db:
        tool = offer(db, service, host, token, claim)
        if not tool:
            return
        tid = row["id"]
        revision = _revision(route, tool)
        system = _CHOICE if route.get("autonomy") else _SYSTEM
        # All three hosts verify the exact intake. Never append card state or prior messages.
        view = dict(version=1, step=1, catalogRevision=revision, system=system,
                    prompt=claim.message, history=[], tools=[tool, _ANSWER] if route.get("autonomy") else [tool], groups=[])
        native._fit(view, min(native.INPUT_BYTES, row["input_budget"]))
        payload = catalog.digest(view)
        snapshot = conv.digest(tid, claim.run, row["epoch"], row["input_hash"], payload)
        state = dict(route=catalog.digest(route), revision=revision, step=1, phase="ready",
                     system_hash=decisions.digest(system), payload_hash=payload,
                     generation=conv.endpoints(db, row["subject"])[row["endpoint"]]["generation"],
                     intake=_intake(row, row["context"]))
        _save(db, tid, state)
        # A pre-upgrade reader must never accept an ordinary model answer
        # while a trusted proposal is pending. _prepare replaces the fence.
        db.execute("""INSERT INTO conversation_decisions(turn,reply_hash) VALUES(?,'trusted-pending')
                    ON CONFLICT(turn) DO UPDATE SET reply_hash=excluded.reply_hash""", (tid,))
        db.execute("UPDATE conversation_turns SET snapshot=? WHERE id=?", (snapshot, tid))
        return native._reply(tid, snapshot, view, "shared")


def _intake(row, ctx):
    options = {k: v for k, v in ctx["options"].items() if k not in ("trustedNative", "attemptsAt")}
    return conv.digest(row["input_hash"], row["subject"], row["conversation"], row["epoch"], row["endpoint"],
                       row["ticket"], ctx["selected"], ctx["selection"], ctx["seen"], options)


def _restore(db, service, host, token, row, route, state):
    # Retain the original selection and base ticket. Re-running at_head could
    # otherwise move the source of a numbered selection during a model retry.
    entry = db.execute("SELECT * FROM conversation_turn_contexts WHERE turn=?", (row["id"],)).fetchone()
    ctx = dict(seen=dict(json.loads(entry["sources"])), selected=entry["selected"],
               selection=entry["selection"], options=json.loads(entry["options"]))
    _require(_intake(row, ctx) == state["intake"])
    request = (1, {k: route[k] for k in catalog.ROUTE_KEYS})
    claim = decisions.Claim(dict(row, context=ctx, tool_route=route, tool_request=request),
                            row["run"], row["prompt"], None, None, decisions.intents.parse(row["prompt"]))
    tool = offer(db, service, host, token, claim)
    _require(tool and _revision(route, tool) == state["revision"])
    return claim, tool


def _current(service, db, host, token, row, state):
    subject = row["subject"]
    route, = [r for r in catalog.approved(subject, host)
              if r["channel"] == row["channel"] and catalog.digest(r) == state["route"]]
    endpoint = conv.endpoints(db, subject)[row["endpoint"]]
    _require(endpoint["credential"] == token and endpoint["generation"] == state["generation"])
    catalog.verify(service, subject, host, token)
    pending._workspace(db, subject, host, row)
    _require(enabled("task-actions") and enabled("presentation-use") and row["deadline"] > time.time())
    return route


def _operate(db, service, row, host, token, action, data, state):
    from . import conversation_tools as native
    tid = row["id"]
    if data.get("turnId") != tid or row["run"] != data.get("runId"):
        return native.DENIED
    same = row["snapshot"] and data.get("snapshotId") == row["snapshot"]
    if action in ("stop", "toolCancel"):
        pending_call = db.execute("SELECT snapshot FROM conversation_tool_steps WHERE turn=? AND state='pending'",
                                  (tid,)).fetchone()
        if same or (pending_call and pending_call[0] == data.get("snapshotId")):
            conv.stop_turns(db, "id=?", (tid,))
            return dict(allowed=True, mode="stop")
        return native.DENIED
    try:
        route = _current(service, db, host, token, row, state)
    except (KeyError, ValueError, PermissionError):
        conv.stop_turns(db, "id=?", (tid,))
        return native.DENIED
    fields = {"turnId", "snapshotId", "runId", "endpointKey", "requestKey", "routeRef",
              "step", "attempt", "catalogRevision", "payloadDigest", "loadedHash"}
    if action in ("toolStep", "toolStatus"):
        fields.update(("calls", "batchId"))
    if action == "finish":
        fields.update(("answer", "firstTokenAt", "firstTokenSource"))
    if set(data) - fields or not native._proof(data, state, row["attempt"] + int(action == "check")):
        return native.DENIED
    if state["phase"] == "direct":
        if not decisions.permitted(db, service, row):
            return native.DENIED
        if action == "finish" and same and data.get("answer") == state["direct"]:
            return None  # The ordinary fixed reply hash gate also verifies this exact text.
    if action in ("toolStatus", "toolStep") and state["phase"] in ("pending", "direct"):
        previous = db.execute("SELECT request_hash FROM conversation_tool_steps WHERE turn=?", (tid,)).fetchone()
        if not previous or catalog.digest(data) != previous[0]:
            return native.DENIED
        if state["phase"] == "pending":
            return dict(mode="waiting")
        return native._direct(tid, row["snapshot"], state["direct"])
    if not same or state["phase"] not in ("ready", "generating"):
        return native.DENIED
    if action == "check":
        db.execute("SAVEPOINT trusted_check")
        try:
            db.execute("UPDATE conversation_turns SET snapshot=NULL WHERE id=?", (tid,))
            _restore(db, service, host, token, row, route, state)
        except (KeyError, ValueError, PermissionError):
            return native.DENIED
        finally:
            db.execute("ROLLBACK TO trusted_check")
            db.execute("RELEASE trusted_check")
        state.update(phase="generating")
        _save(db, tid, state)
        db.execute("UPDATE conversation_turns SET attempt=attempt+1 WHERE id=?", (tid,))
        db.execute("""UPDATE conversation_turn_contexts SET options=json_insert(
            options,'$.attemptsAt',json_array(),'$.attemptsAt[#]',?) WHERE turn=?""", (time.time(), tid))
        return dict(allowed=True)
    calls = data.get("calls")
    if (action != "toolStep" or state["phase"] != "generating" or not native._valid_id(data.get("batchId"))
            or not isinstance(calls, list) or len(calls) != 1 or not isinstance(calls[0], dict)
            or set(calls[0]) != {"key", "nativeId", "callId", "args"}
            or not all(native._valid_id(calls[0][k]) for k in ("key", "callId", "nativeId"))):
        return native.DENIED
    c = calls[0]
    # Return the sole turn to resolving state while its one proposal is in flight.
    # A failed preflight leaves no reserved step or lost snapshot.
    db.execute("SAVEPOINT trusted_proposal")
    try:
        state.update(phase="pending")
        _save(db, tid, state)
        db.execute("UPDATE conversation_turns SET snapshot=NULL WHERE id=?", (tid,))
        claim, tool = _restore(db, service, host, token, row, route, state)
        ref, = tool["parameters"]["properties"]["selectionRef"]["enum"]
        if route.get("autonomy") and c["key"] == _CLARIFY:
            _require(isinstance(c["args"], dict) and set(c["args"]) == {"reason"}
                     and isinstance(c["args"]["reason"], str) and c["args"]["reason"] in _QUESTIONS)
        else:
            _require(c["key"] == tool["name"] and c["args"] == {"selectionRef": ref})
        db.execute("INSERT INTO conversation_tool_steps VALUES(?,1,?,?,?,'pending')",
                   (tid, catalog.digest(data["batchId"]), catalog.digest(data), row["snapshot"]))
        db.execute("INSERT INTO conversation_tool_calls VALUES(?,1,0,?,?,?,?,'running',NULL)",
                   (tid, catalog.digest(c["callId"]), catalog.digest(c["nativeId"]),
                    catalog.digest([c["key"], c["args"]]), c["key"]))
    except (KeyError, ValueError, PermissionError):
        db.execute("ROLLBACK TO trusted_proposal")
        return native.DENIED
    finally:
        db.execute("RELEASE trusted_proposal")
    return Execution(claim, [dict(key=c["key"], args=c["args"])],
                     [tool, _ANSWER] if route.get("autonomy") else [tool])


def resolve(store, service, host, token, result):
    from . import conversation_tools as native
    claim = result.claim
    tid = claim.row["id"]
    state = claim.row["context"]["options"]["trustedNative"]
    try:
        if result.calls[0]["key"] == _CLARIFY:
            from .conversation_quality import direct
            question = _QUESTIONS[result.calls[0]["args"]["reason"]]
            decision = direct(question + "本次未执行任何操作。", "clarify", "task_scope")
        else:
            decision = execute(service, host, token, claim, result.calls)
        with store_transaction(store) as db:
            tasks._active(db, claim)
            _current(service, db, host, token, claim.row, state)
            opened = decisions._prepare(db, service, claim, decision)
            native.tool_decision(db, tid, dict(step=1, tools=result.offered), result.calls,
                                 answer="central", trusted=True)
            text = opened["directReply"]
            state.update(phase="direct", step=2, direct=text)
            _save(db, tid, state)
            db.execute("UPDATE conversation_tool_steps SET state='done' WHERE turn=? AND state='pending'", (tid,))
            db.execute("UPDATE conversation_tool_calls SET state='done',result_hash=? WHERE turn=? AND state='running'",
                       (decisions.digest(text), tid))
            return native._direct(tid, opened["snapshotId"], text)
    except Exception:
        with store_transaction(store) as db:
            conv.stop_turns(db, "id=? AND state='running' AND snapshot IS NULL", (tid,))
        return native.DENIED
