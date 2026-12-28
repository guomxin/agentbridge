"""Prepare independent cards from structured model suggestions. Never authorize a write."""
from datetime import date, datetime, timedelta
import json
from types import SimpleNamespace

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
REMARK = "smartlight.alarm.remark.update.prepare"
DISPOSE = "smartlight.alarm.dispose.prepare"
REPORT = "smartlight.alarm.work_area.submit.prepare"
RETRACT = "smartlight.alarm.work_area.revoke.prepare"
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
    REMARK: dict(alarm_id=200, remark=500),
    DISPOSE: dict(alarm_id=200), REPORT: dict(alarm_id=200), RETRACT: dict(alarm_id=200),
    prepare.LOG: dict(log_date=10, project=255, content=4000, hours=dict(type="number", minimum=0.5, maximum=16)),
}
KEYS = {prepare.KEYS[cap]: cap for cap in _FIELDS}
SINGLE_ONLY = frozenset(KEYS)


def _definition(key):
    from .conversation_task_import import label
    cap = KEYS[key]
    result = {k: dict(type="string", minLength=1, maxLength=v) if type(v) is int else v
              for k, v in _FIELDS[cap].items()}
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
    if args["mode"] == "prepare" and not _preview_only(state):
        domain = catalog.domain(key)
        expected = state["private"].get("proposalOrigins", {}).get(domain)
        _require(expected and expected == _stamp(service, credential, row, domain))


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
    if cap in prepare._TARGETS:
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
    from . import conversation_media as media, conversation_pending as pending
    from .conversation_decisions import digest

    preflight(service, row["subject"], token, row, state, key, args)
    cap, prompt = KEYS[key], row["prompt"]
    _require(prompt == state["view"]["prompt"] and digest(prompt.strip()) == state.get("bodyHash", row["input_hash"]))
    preview = args["mode"] == "preview" or _preview_only(state)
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
                 and current_state["route"] == state["route"] and not media.restricted(db, row["id"]))
        _authorize(service, row["subject"], token, current_state["route"], key)
        pending._workspace(db, row["subject"], host, row)

    with store_transaction(service.tasks) as db:
        claim = _claim(db, row)
        verify(db, service, host, token, claim)
        binding = prepare.bind(db, service, token, claim.row, proposed)
    try:
        return prepare.start(service, host, token, claim, binding, verify, action_id=state["actionId"])
    except ValueError as exc:
        # Once reserved, a lost response is not a correctable argument error.
        raise PermissionError from exc
