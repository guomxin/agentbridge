"""Prepare independent cards from structured model suggestions. Never authorize a write."""
from datetime import date, datetime, timedelta
import json
import time
from types import SimpleNamespace

from agentbridge.adapters.seeyon_pending_batch import (
    PENDING_BATCH_INPUT_SCHEMA, PENDING_BATCH_TYPES, select_pending_batch_items,
)
from . import actionable_results as actions, conversation_pending as pending, conversation_tasks as tasks
from . import conversation_tool_alarm as alarms
from . import conversation_tool_catalog as catalog, conversation_tool_prepare as prepare
from . import conversation_tool_oa as oa, conversation_tool_targets as targets
from .conversation_controls import enabled
from .conversation_tasks import _require
from .store_transactions import store_transaction

TRIP = "oa.business_trip.prepare"
TRIP_SUBMIT = "oa.business_trip.submit.prepare"
LEAVE = "oa.leave.prepare"
LEAVE_SUBMIT = "oa.leave.submit.prepare"
PUNCH = "oa.missed_punch.prepare"
REMARK, DISPOSE, REPORT, RETRACT = alarms.CAPABILITIES
REVOKE = "oa.workflow.revoke.prepare"
CANCEL = "oa.meeting_room.application.cancel.prepare"
PAGE_FORMS = frozenset({TRIP, TRIP_SUBMIT, LEAVE, LEAVE_SUBMIT, PUNCH})
_SPECIAL = {"mode": dict(type="string", enum=["preview", "prepare"])}
_REF = dict(type="string", minLength=32, maxLength=32, pattern="^[a-f0-9]{32}$")
_ENDS = {"start_time": 16, "end_time": 16}
_MEETING = dict(_ENDS, room=100, roomRef=_REF)
_SUPERVISOR = dict(type="boolean", description="本人是否有直接上级。不确定时请留空。")
_TRIP = dict(_ENDS, has_direct_supervisor=_SUPERVISOR, origin=255, destination=255, reason=4000,
             travel_mode=dict(type="string", enum=["大巴", "火车", "飞机", "轮渡", "自驾车"]))
_LEAVE = dict(_ENDS, has_direct_supervisor=_SUPERVISOR, reason=4000, leave_type=dict(type="string", enum=["年休", "事假", "调休"]))
_FIELDS = {
    TRIP: _TRIP, TRIP_SUBMIT: _TRIP, LEAVE: _LEAVE, LEAVE_SUBMIT: _LEAVE,
    PUNCH: dict(_ENDS, location=255, explanation=4000,
                reason_type=dict(type="string", enum=["忘记打卡", "人脸识别有误", "其他"])),
    prepare.MEETING: dict(_MEETING, subject=255), prepare.ROOM: dict(_MEETING, purpose=80),
    CANCEL: dict(applicationRef=_REF, application_id=128, cancellation_reason=100),
    REVOKE: dict(rowRef=_REF, affair_id=256, repeal_comment=100),
    **{name: alarms.fields(name, _REF) for name in alarms.CAPABILITIES},
    prepare.LOG: dict(log_date=10, project=255, content=4000, hours=dict(type="number", minimum=0.5, maximum=16)),
}
PENDING = {prepare.KEYS[cap]: cap for cap in (*sorted(prepare.SINGLES), prepare.MISSED, prepare.BATCH)}
KEYS = {prepare.KEYS[cap]: cap for cap in _FIELDS} | PENDING
SINGLE_ONLY = frozenset(KEYS)


def _definition(key):
    from .conversation_task_import import label
    cap = KEYS[key]
    if key in PENDING:
        fields = dict(listRef=_REF, **_SPECIAL)
        note = ("preview 仅本地筛选。用户明确要求办理时用 prepare 直接生成核对卡，"
                "读取详情可能标为已读，须本人在卡上确认才提交。")
        if cap in prepare.SINGLES:
            fields.update(rowRef=_REF)
            required = list(fields)
            if cap != "oa.meeting.reply.prepare":
                fields["opinion"] = dict(type="string", minLength=1, maxLength=1000)
            return catalog._tool(key, label(cap) + "，选同一待办清单的一项。" + note,
                                 required, **fields)
        schema = PENDING_BATCH_INPUT_SCHEMA["properties"]
        fields.update(rowRefs=dict(type="array", items=_REF, minItems=1, maxItems=100),
                      excludeRowRefs=dict(type="array", items=_REF, minItems=1, maxItems=100,
                                          description="从同一清单中排除这些行"),
                      keyword=schema["keyword"], max_items=schema["max_items"])
        if cap == prepare.BATCH:
            fields.update(workflow_types=dict(schema["workflow_types"], maxItems=len(PENDING_BATCH_TYPES)))
        return catalog._tool(key, ("批办 OA 待办" if cap == prepare.BATCH else "批办补签待办") +
                             "，跨轮只筛选已展示项，指定项按 rowRefs 顺序。默认上限20，超限不截断。" + note,
                             ["listRef", "mode"], **fields)
    result = {k: dict(type="string", minLength=1, maxLength=v) if type(v) is int else v
              for k, v in _FIELDS[cap].items()}
    if cap in alarms.CAPABILITIES:
        return catalog._tool(key, label(cap) + "。按本人实收清单选项时传 resultRef 和从 1 开始的展示序号"
                             " displayPosition，不传原行号。明确指定告警编号时仅用 alarm_id 定位。"
                             "明确办理用 prepare 直接生成核对卡，preview 仅本地预检。本人确认后才能提交。",
                             ["mode"], **result, **_SPECIAL)
    note = "。会议室可以不填，由用户在卡片中选择" if cap == prepare.MEETING else ""
    return catalog._tool(key, label(cap) + note + "。preview 仅本地预检，prepare 预填本人核对卡，不提交。"
                         "页面操作需本人另行确认。会议与用室必传起止时间，日志必传日期。"
                         "日期 YYYY-MM-DD，时刻 YYYY-MM-DD HH:MM。缺项可补查或追问。",
                         ["mode"], **result, **_SPECIAL)


def _authorize(service, subject, token, route, key):
    cap = KEYS[key]
    _require(route.get("autonomy") and route.get("trustedPrepare") and route.get(catalog.domain(key)))
    _require(enabled("task-actions") and enabled("presentation-use"))
    service.user_grants.require_tool(subject, key)
    if key in PENDING:
        service.user_grants.require_capability(subject, pending.CAPABILITY)
        tasks._authorize(service, subject, token, tasks._pending_scopes(service))
    if cap == prepare.BATCH:
        # This dispatcher has no common commit capability. Verify each chosen
        # workflow below instead of requiring an unrelated missed-punch grant.
        service.user_grants.require_capability(subject, cap)
        tasks._authorize(service, subject, token, service.planning_required_scopes(cap))
    else:
        prepare.check(service, subject, token, cap)
    if cap in PAGE_FORMS:
        service.user_grants.require_tool(subject, "oa_template_list")
        oa._authorize(service, subject, token, service.planning_required_scopes("oa.template.list"))


def definitions(service, subject, token, route, *, preview_only=False):
    tools = []
    for key in KEYS:
        try:
            _authorize(service, subject, token, route, key)
        except (KeyError, ValueError, PermissionError):
            continue
        tool = _definition(key)
        if preview_only:
            tool["description"] = tool["description"].split("。", 1)[0] + "。仅限本地预检，不创建任务或核对卡。"
            tool["parameters"]["properties"]["mode"] = dict(type="string", enum=["preview"])
        if KEYS[key] == prepare.BATCH and not any(KEYS[t["name"]] in prepare.SINGLES for t in tools):
            continue
        tools.append(tool)
    return tools


def validate(key, args):
    if key not in KEYS or not isinstance(args, dict):
        raise ValueError
    oa._validate(args, _definition(key)["parameters"])
    if any(isinstance(v, str) and v != v.strip() for v in args.values()):
        raise ValueError


def _preview_only(state):
    limits = state.get("limits", {})
    return limits.get("previewOnly") or limits.get("noFetch")


def preflight(service, subject, credential, row, state, key, args):
    validate(key, args)
    _require(subject == row["subject"] and not state.get("analysisTools"))
    _authorize(service, subject, credential, state["route"], key)
    if key in PENDING:
        _, selected = _selection(key, args, state)
        if not selected and args["mode"] == "prepare":
            raise ValueError
        for cap in {item["display_summary"]["prepare_capability"] for item in selected}:
            prepare.check(service, subject, credential, cap)
    if args["mode"] == "prepare" and not _preview_only(state):
        domain = catalog.domain(key)
        expected = state["private"].get("proposalOrigins", {}).get(domain)
        _require(expected and expected == _stamp(service, credential, row, domain))


def _selection(key, args, state):
    source = state["private"].get("resume", {}).get("oa", {}).get("pending", {}).get(args["listRef"])
    if (not source or source.get("until", float("inf")) <= time.time()
            or args["listRef"] in state["private"].get("supersededLists", {})
            or args["listRef"] in state["private"].get("refreshingLists", {})):
        raise ValueError
    criteria = {k: args[k] for k in ("workflow_types", "keyword", "max_items") if k in args}
    if PENDING[key] == prepare.MISSED:
        criteria["workflow_types"] = ["missed_punch"]
    refs = [args["rowRef"]] if "rowRef" in args else args.get("rowRefs")
    if source.get("singleOnly") and (not refs or len(refs) != 1 or PENDING[key] not in prepare.SINGLES):
        raise ValueError
    if refs:
        criteria["affair_ids"] = [source["rows"].get(ref) for ref in refs]
    original = source["original"]
    if "selection" in source:
        # The adapter may apply additional filters, but only within this display.
        # Never turn an absent rowRefs argument into the entire original query.
        by_id = {item["affair_id"]: item for item in original["items"]}
        original = dict(original, items=[by_id[uid] for uid in source["selection"]])
        if not original["items"] or not refs and not source["ordered"]:
            raise ValueError
    if excluded := args.get("excludeRowRefs"):
        # Apply exclusions before the contractual 20/100 cap. They cannot
        # silently override an explicit positive selection or hide a bad source.
        ids = [source["rows"].get(ref) for ref in excluded]
        available = [item["affair_id"] for item in original["items"]]
        if (len(set(ids)) != len(ids) or any(available.count(uid) != 1 for uid in ids)
                or set(ids).intersection(criteria.get("affair_ids", ()))):
            raise ValueError
        original = dict(original, items=[item for item in original["items"] if item["affair_id"] not in ids])
    selected = select_pending_batch_items(original, criteria, oa._REGISTERED)
    if PENDING[key] in prepare.SINGLES and (len(selected) != 1 or
            selected[0]["display_summary"]["prepare_capability"] != PENDING[key]):
        raise ValueError
    return source, selected


def _display(selected):
    return [{k: item["display_summary"][k] for k in ("title", "sender", "date", "category", "profile")}
            for item in selected]


def _prepare_pending(service, host, token, row, state, key, args, preview):
    from . import conversation_tools as native
    source, selected = _selection(key, args, state)
    if PENDING[key] in (prepare.BATCH, prepare.MISSED):
        from .user_grants import CAPABILITY_PERMISSIONS
        permissions = state["private"].setdefault("pendingPermissions", {})
        required = set(permissions.get(key, ())) | {"oa.workflow.read"}
        if not preview:
            for item in selected:
                for field in ("prepare_capability", "commit_capability"):
                    required.add(CAPABILITY_PERMISSIONS[item["display_summary"][field]])
        permissions[key] = sorted(required)
    if preview:
        from . import conversation_workflow_lists
        conversation_workflow_lists.remember_preview(state, args["listRef"], selected)
        preview_result = dict(items=_display(selected), preview=True, submitted=False)
        if source.get("scope"):
            preview_result["scope"] = source["scope"]
        if args.get("opinion"):
            preview_result["opinion"] = args["opinion"]
        return dict(status="succeeded", result=preview_result)
    owner, aid = row["subject"], state.get("actionId")
    _require(aid)
    registration = service.require_host_registration(user_subject=owner, agent_host=host["agentHost"],
        host_instance_id=host["hostInstanceId"], host_version=host["hostVersion"], minimum_level="L3")
    try:
        with store_transaction(service.tasks) as db:
            accepted = _claim(db, row)
            group = native.Claim(row["id"], state["view"]["step"], [], row["snapshot"])
            claim = native.NativeEffect(accepted.row, service, host, token, group, accepted.message, accepted.run, aid,
                                        reserved_card_hash=catalog.digest([key, args]))
            workspace = pending._workspace(db, owner, registration, row)
            _require(claim.live(db) and source["authority"] == pending._authority(service, db, owner))
            operation = source["operation"]
            keys = {v["affair_id"]: actions._target_key(operation, v) for v in source["original"]["items"]}
            request = dict(operationId=operation, requestKey=aid, targetKeys=[keys[i["resource_ref"]] for i in selected])
            if args.get("opinion") and PENDING[key] in prepare.SINGLES and PENDING[key] != "oa.meeting.reply.prepare":
                request["opinion"] = args["opinion"]
            receipt = actions._queue_preparation(service, owner, source["task"], request, workspace, db)
            if receipt["status"] != "queued":
                return dict(status="unavailable", submitted=False)
            kind = "single" if len(selected) == 1 else "batch"
            tid, command, binding = pending.queued_command(db, service, owner, receipt, kind, source["task"])
            _require(command["selectedItems"] == selected and command["sourceHash"] == actions._hash(source["original"]))
            lease = tasks._attach(db, service, host, claim, tid, kind, request_hash=source["authority"])
    except (actions.ActionableResultError, pending.PendingError):
        return dict(status="unavailable", submitted=False)
    before_pin = catalog.pin(service, owner, token, "oa", host["agentHost"])
    try:
        pending._skill(service, owner, host, binding, command)
        pending._prepare(service, owner, registration, tid, command, workspace, lease, aid, row["run"])
    except pending.PendingError as exc:
        if exc.reason == "oa_login":
            after_pin = catalog.pin(service, owner, token, "oa", host["agentHost"])
            with store_transaction(service.tasks) as db:
                db.execute(
                    "DELETE FROM conversation_actions WHERE action_id=? AND task_id=? AND state='reserved' AND interaction_id IS NULL",
                    (aid, tid),
                )
            if before_pin and after_pin != before_pin:
                from .conversation_tool_field import ReadExpired
                raise ReadExpired(before_pin, after_pin, domain="oa")
            return dict(status="login_required", nextStep="登录OA", message=str(exc),
                        result=dict(cardPrepared=False, submitted=False))
        # Only a definitive failure can close this reservation. Never offer
        # another attempt as an argument correction after queuing the task.
        with store_transaction(service.tasks) as db:
            _require(claim.live(db))
            _require(db.execute("""UPDATE conversation_actions SET state='failed',updated=?
                WHERE action_id=? AND task_id=? AND state='reserved' AND interaction_id IS NULL
                AND EXISTS (SELECT 1 FROM agent_tasks WHERE task_id=? AND user_subject=? AND status='failed')""",
                (time.time(), aid, tid, tid, owner)).rowcount == 1)
        return dict(status="unavailable", message=str(exc), result=dict(cardPrepared=False, submitted=False))
    except ValueError as exc:
        raise PermissionError from exc
    with store_transaction(service.tasks) as db:
        _require(claim.live(db))
        task = tasks.describe(db, service, row, task_id=tid)
        _require(task["status"] == "waiting_user" and task.get("card", {}).get("action") == "open")
        tasks.bind_card(db, aid, tid)
        if request.get("opinion"):
            from .conversation_opinions import record_origin
            record_origin(db, row["id"], tid, request["opinion"], "prefill", action_id=aid)
    return dict(status="succeeded", result=dict(cardPrepared=True, submitted=False))


def _stamp(service, token, row, domain):
    identity = catalog.pin(service, row["subject"], token, domain, row["host"])
    return catalog.digest([identity, row["id"], row["created"], row["input_hash"]])


def save(db, service, row, state, answer):
    targets.save(db, service, row, state, answer)


def restore(db, service, row, state, audience):
    domain_origins = {}
    for domain in {catalog.domain(k) for k in KEYS if k in state["index"]}:
        try:
            domain_origins[domain] = _stamp(service, row["tool_token"], row, domain)
        except (KeyError, PermissionError):
            continue
    state["private"]["proposalOrigins"] = domain_origins
    targets.restore(db, service, row, state, audience)


def _form(cap, state, args):
    """Validate structure and references. The user reviews proposed values on the card."""
    data = {k: v for k, v in args.items() if k != "mode"}
    target, schedule, room = "", (), ""
    if cap in alarms.CAPABILITIES:
        target = alarms.target(state, data)
    elif cap in prepare._TARGETS:
        field = prepare._TARGETS[cap][1]
        given = data.pop(field, None)
        kind = {CANCEL: "applicationRef", REVOKE: "rowRef"}.get(cap)
        ref = data.pop(kind, None)
        if bool(ref) == bool(given) or given and any(c.isspace() for c in given):
            raise ValueError
        target = given or targets.target(state, ref, kind)
    if cap == prepare.LOG:
        day = data.pop("log_date", "")
        if date.fromisoformat(day).isoformat() != day:
            raise ValueError
        schedule = (day,)
    if cap in (prepare.ROOM, prepare.MEETING):
        schedule = tuple(data.pop(k, "") for k in _ENDS)
        start, end = (datetime.strptime(v, "%Y-%m-%d %H:%M") for v in schedule)
        if not timedelta() < end - start <= timedelta(days=7):
            raise ValueError
        room = data.pop("room", "")
        if ref := data.pop("roomRef", None):
            item = state["private"].get("oa", {}).get(ref)
            if room or not item or item["kind"] != "roomRef" or (item["start"], item["end"]) != schedule:
                raise ValueError
            room = item["room"]
    return prepare.Form(cap, target=target, schedule=schedule, room=room, ordinary=tuple(sorted(data.items())))


def _preview(cap, args, issues=None):
    """Project field names from actual card definitions, without creating a card."""
    from agentbridge.adapters.seeyon_business_trip import BUSINESS_TRIP_FIELD_CARD_SCHEMA
    from agentbridge.adapters.seeyon_leave import LEAVE_FIELD_CARD_SCHEMA
    from agentbridge.adapters.seeyon_missed_punch import MISSED_PUNCH_FIELD_CARD_SCHEMA

    schemas = {"business_trip": BUSINESS_TRIP_FIELD_CARD_SCHEMA, "leave": LEAVE_FIELD_CARD_SCHEMA,
               "missed_punch": MISSED_PUNCH_FIELD_CARD_SCHEMA}
    proposed = {k: v for k, v in args.items() if k not in _SPECIAL}
    facts = dict(preview=True, created=False, submitted=False, verified=issues is None,
                 fields=sorted(proposed), fieldsToCheck=issues or {})
    if schema := schemas.get(cap.split(".")[1]):
        required = {f["name"] for f in schema["fields"] if f.get("required")}
        facts["requiredOnCard"] = sorted(required)
        facts["missingOnCard"] = sorted(required - proposed.keys())
    if issues is not None:
        facts.update(proposed=proposed, note="仅是建议。请核对日期时段、目标与引用，未创建核对卡。")
    else:
        facts["note"] = "仅校验候选，未建卡。"
    return dict(status="succeeded", result=facts)


def _claim(db, row):
    event = db.execute("SELECT * FROM conversation_turn_contexts WHERE turn=?", (row["id"],)).fetchone()
    ctx = dict(seen=dict(json.loads(event["sources"])), options=json.loads(event["options"]),
               selected=event["selected"], selection=event["selection"])
    return SimpleNamespace(row=dict(row, context=ctx), run=row["run"], message=row["prompt"])


def execute(service, host, token, row, state, key, args, call_id, *, check_current):
    from . import conversation_media as media

    preflight(service, row["subject"], token, row, state, key, args)
    cap = KEYS[key]
    _require(catalog.bound_input(row, state))
    preview = args["mode"] == "preview" or _preview_only(state)
    if key in PENDING:
        return _prepare_pending(service, host, token, row, state, key, args, preview)
    try:
        proposed = _form(cap, state, args)
    except ValueError:
        if preview:
            return _preview(cap, args, {})
        return dict(status="clarification_required", executed=False, canRevise=True,
                    constraint="请核对日期时段、目标和所选引用，缺项可补查或追问，未建卡。")
    if preview:
        return _preview(cap, args)
    _require(state.get("actionId") and (cap not in PAGE_FORMS or state.get("confirmed")))

    def verify(db, service, host, token, claim):
        current, current_state = check_current(db)
        _require(current["run"] == claim.run and current["prompt"] == claim.message
                 and catalog.bound_input(current, current_state)
                 and current_state["route"] == state["route"] and not media.restricted(db, row["id"]))
        _authorize(service, row["subject"], token, current_state["route"], key)
        pending._workspace(db, row["subject"], host, row)

    with store_transaction(service.tasks) as db:
        claim = _claim(db, row)
        verify(db, service, host, token, claim)
        domain = cap.split(".", 1)[0]
        session = service.sessions.find(user_subject=row["subject"], system_id=domain)
        if not session or session.get("state") != "active":
            from .conversation_login import SYSTEMS
            db.execute("DELETE FROM conversation_actions WHERE action_id=? AND state='reserved'",
                       (state["actionId"],))
            return dict(status="login_required", nextStep="登录" + SYSTEMS.get(domain, "对应系统"),
                        result=dict(cardPrepared=False, submitted=False))
        binding = prepare.bind(db, service, token, claim.row, proposed)
    try:
        return prepare.start(service, host, token, claim, binding, verify, action_id=state["actionId"])
    except ValueError as exc:
        # Once reserved, a lost response is not a correctable argument error.
        raise PermissionError from exc
