"""Host-selected, reversible proposals within ordinary native tool sessions.

A proposal never grants authority. Central binds an explicitly requested card
to the current intake, independent field provenance and a checked live object.
Other proposals return a local candidate without creating a task or draft.
"""
import json
import re
from types import SimpleNamespace

from . import conversation_tool_catalog as catalog, conversation_tool_prepare as prepare
from . import conversation_tool_oa as oa, conversation_tool_targets as targets
from . import conversation_tool_form_evidence as evidence, conversation_tool_effect_scope as scope
from .conversation_controls import enabled
from .conversation_tool_time import bounds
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
_DIRECT = frozenset({DISPOSE, REPORT, RETRACT})
REVOKE = "oa.workflow.revoke.prepare"
CANCEL = "oa.meeting_room.application.cancel.prepare"
_SPECIAL = {"mode": dict(type="string", enum=["preview", "prepare"]), "sourceText": scope.SOURCE}
_REF = dict(type="string", minLength=32, maxLength=32, pattern="^[a-f0-9]{32}$")
_ENDS = {"start_time": 16, "end_time": 16}
_MEETING = dict(_ENDS, room=100, roomRef=_REF)
_SUPERVISOR = dict(type="boolean", description="本人是否有直接上级。原文未说明时省略，不得默认填否。")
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
    return catalog._tool(key, label(cap) + note + "。preview 只核对方案。本人明确要求准备时传 prepare，单独调用，"
                         "仅生成待本人核对的卡，不提交。用本人原话中的字段或已展示引用，"
                         "日期 YYYY-MM-DD，时刻 YYYY-MM-DD HH:MM。缺项可补查或追问。",
                         ["mode"], **result, **_SPECIAL)


def _authorize(service, subject, token, route, key):
    cap = KEYS[key]
    _require(route.get("autonomy") and route.get("trustedPrepare") and route.get(catalog.domain(key)))
    _require(enabled("task-actions") and enabled("presentation-use"))
    service.user_grants.require_tool(subject, key)
    prepare.check(service, subject, token, cap)
    if cap in (TRIP, TRIP_SUBMIT, LEAVE, LEAVE_SUBMIT, PUNCH):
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


# An affirmative request is checked only at the transition from a local
# candidate to a controlled card. It never routes the turn or limits the
# model's ability to inspect/compare other candidates.
_ACTION = r"准备|创建|新建|起草|保存|发起|安排|办理"
_SCOPE = {
    TRIP: (_ACTION, "出差", "草稿"),
    TRIP_SUBMIT: ("准备|创建|新建", "出差", "正式提交", "核对卡"),
    LEAVE: (_ACTION, "请假", "草稿"),
    LEAVE_SUBMIT: ("准备|创建|新建", "请假", "正式提交", "核对卡"),
    PUNCH: (_ACTION, "补签", "草稿"),
    prepare.MEETING: (_ACTION, r"会议(?!室)"),
    prepare.ROOM: (_ACTION + "|预订|预约|预定|订|申请(?=.{0,32}会议室)", "会议室"),
    CANCEL: ("取消|撤销", "会议室", "申请"),
    REVOKE: ("撤回|撤销", "流程|已发|申请"),
    REMARK: ("修改|更新", "RTU|照明", "告警", "备注"),
    prepare.LOG: (_ACTION + "|填写|填报", "泰华", "日志"),
}
_PROHIBITED = re.compile(
    r"翻译|示例|例子|举例|假设|假如|如果|转述|复述|引用|提示词|如何|怎么|能否|是否|为什么|可以吗|[？?]|"
    r"(?:仅|只)(?:作|做)?(?:分析|预览|预检|比较|讨论|查询|查|看|拟|给建议|给方案)|"
    r"(?:别|不要|不得|不必|不准|不用|无需|禁止|不允许|不能|不需要|暂不|先不|不|勿)"
    r"(?:再|实际|真的|给我|帮我|为我|直接|自动|进行){0,3}"
    r"(?:办|做|操作|动|建|新建|开|出卡|生成|创建|保存|准备|预订|预约|订|申请|取消|撤[回销]|修改|更新|填写|发起|安排|写|填报)")
_IDS = re.compile(r"(?:编号|#)\s*[:：]?\s*(-?[0-9A-Za-z][0-9A-Za-z_-]{0,255})(?![0-9A-Za-z_-])")
_ROOM_NUMBER = re.compile(r"[一二三四五六七八九十百零两0-9]+号会议室")


def _command(clause, scope):
    verb, *roles = scope
    action = re.search(verb, clause, re.I)
    if not action or not all(re.search(role, clause, re.I) for role in roles):
        return False
    # A field label, historical description or lookup is not an instruction.
    prefix = clause[:action.start()]
    if re.search(r"查看|查询|查一下|看看|分析|比较|讨论|说明|示范|复盘|预览|预检|记录|历史|材料|"
                 r"已经|曾经|之前|上次|是谁|关于|主题|标题|内容|指令|(?<![0-9])[:：=]", prefix):
        return False
    return not re.search(r"的方法|的步骤|的流程|的条件|的记录|的历史|的示范|的说明", clause[action.end():])


def _card_authority(cap, prompt):
    if cap in _DIRECT:
        # These operations lead directly to a pending authorization, never
        # a draft editor. Keep the original exact request contract.
        original = prepare.parse(prompt, created=0)
        return bool(original and original.capability == cap)
    text = catalog.unquoted(prompt)
    if cap in (TRIP, TRIP_SUBMIT, LEAVE, LEAVE_SUBMIT):
        text = evidence._SUPERVISOR.sub("，", text)
    text = re.sub(r"[ \t]+", "", text)
    # A request to prepare one object does not authorize a neighbouring
    # query, example or comparison merely mentioning another object.
    clauses = re.split(r"[，,。；;！!\n]|(?:同时|另外|然后|以及|并且)", text)
    if _PROHIBITED.search(text) or not any(_command(clause, _SCOPE[cap]) for clause in clauses):
        return False
    if cap in (TRIP, LEAVE) and "正式提交" in text or cap in (TRIP_SUBMIT, LEAVE_SUBMIT) and "草稿" in text:
        return False
    if cap in (prepare.ROOM, prepare.MEETING) and re.search("取消|撤销|撤回|会议室.*和.*会议室", text):
        return False
    if cap == REVOKE and re.search("会议室|告警|工区", text):
        return False
    if cap in (CANCEL, REVOKE, REMARK) and re.search("查看|了解|查一下|查询|检查|看看", text) and "准备" not in text:
        return False
    return True


# Kept for callers checking whether a complete standalone request has authority.
_requested = _card_authority


def _target(cap, state, args, prompt):
    field = prepare._TARGETS[cap][1]
    given = args.pop(field, None)
    kind = {CANCEL: "applicationRef", REVOKE: "rowRef"}.get(cap)
    ref = args.pop(kind, None) if kind else None
    explicit = _IDS.findall(prompt)
    if ref and not given and not explicit:
        return targets.target(state, ref, kind, prompt)
    if (not given or ref or explicit != [given]
            or re.search(r"[a-zA-Z0-9_-]\s+[a-zA-Z0-9_-]", prompt)
            or re.search(r"(?:和|或|及|[,、，/])\s*-?[a-zA-Z0-9]", prompt[_IDS.search(prompt).end():])):
        raise ValueError
    return given


def _form(cap, state, args, prompt, created):
    """Resolve proposed values with their own evidence, independent of clause order."""
    original = scope.select(prompt, args.get("sourceText"), preview=args.get("mode") == "preview")
    prompt = catalog.unquoted(original)
    data = {k: v for k, v in args.items() if k not in _SPECIAL}
    target, schedule, room = "", (), ""
    if cap in prepare._TARGETS:
        target = _target(cap, state, data, prompt)
    if cap == prepare.LOG:
        dates = re.findall(prepare._DATE + "|今天|昨天|前天", prompt)
        if len(dates) != 1:
            raise ValueError
        schedule = (prepare._day(dates[0], created).isoformat(),)
        if data.pop("log_date", schedule[0]) != schedule[0]:
            raise ValueError
    if cap in (prepare.ROOM, prepare.MEETING) or _ENDS.keys() & data.keys():
        checked = bounds(prompt, created)
        if any(data.get(k, value) != value for k, value in zip(_ENDS, checked, strict=True)):
            raise ValueError
        if cap in (prepare.ROOM, prepare.MEETING):
            schedule = checked
            for k in _ENDS:
                data.pop(k, None)
            room = data.pop("room", "")
            if ref := data.pop("roomRef", None):
                item = state["private"].get("oa", {}).get(ref)
                if room or not item or item["kind"] != "roomRef" or (item["start"], item["end"]) != schedule:
                    raise ValueError
                room = item["room"]
            elif room and room not in prompt:
                raise ValueError
            if matches := _ROOM_NUMBER.findall(prompt):
                from agentbridge.adapters.seeyon_meeting_room import _meeting_room_name_matches
                if len(matches) != 1 or (room and not _meeting_room_name_matches(matches[0], room)):
                    raise ValueError
                room = room or matches[0]
    evidence.check(prompt, data, _FIELDS[cap], original=original)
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
        facts.update(proposed=proposed, note="仅是建议。尚不能依本人原话及引用核对，未创建核对卡。")
    else:
        facts["note"] = "仅校验候选，未建卡。本人明确要求准备后才可请求核对卡。"
    return dict(status="succeeded", result=facts)


def _claim(db, row):
    event = db.execute("SELECT * FROM conversation_turn_contexts WHERE turn=?", (row["id"],)).fetchone()
    ctx = dict(seen=dict(json.loads(event["sources"])), options=json.loads(event["options"]),
               selected=event["selected"], selection=event["selection"])
    return SimpleNamespace(row=dict(row, context=ctx), run=row["run"], message=row["prompt"])


def execute(service, host, token, row, state, key, args, call_id):
    from . import conversation_media as media, conversation_pending as pending, conversation_task_focus as focus
    from . import conversation_task_views as views, conversation_tools as native
    from .conversation_decisions import digest

    preflight(service, row["subject"], token, row, state, key, args)
    if _preview_only(state):
        # Do not rely on the model following the single-value schema.
        args = dict(args, mode="preview")
    cap, prompt = KEYS[key], row["prompt"]
    _require(prompt == state["view"]["prompt"] and digest(prompt.strip()) == state.get("bodyHash", row["input_hash"]))

    def resolve_form():
        return _form(cap, state, args, prompt, row["created"])

    try:
        proposed = resolve_form()
    except ValueError as exc:
        issues = getattr(exc, "issues", {})
        if args["mode"] == "preview":
            return _preview(cap, args, issues)
        return dict(status="clarification_required", executed=False, canRevise=True, fieldsToCheck=issues,
                    constraint="请核对本人原话中的字段、日期时段和所选清单引用。缺项可补查或仅追问，未建卡。")
    if args["mode"] == "preview" or not _card_authority(cap, scope.select(prompt, args.get("sourceText"))):
        return _preview(cap, args)
    group = native.Claim(row["id"], state["view"]["step"], [], row["snapshot"])

    def verify(db, service, host, token, claim):
        current, current_state = native._live(db, service, host, token, group)
        _require(current["run"] == claim.run and current["prompt"] == claim.message
                 and current_state["route"] == state["route"] and not media.restricted(db, row["id"]))
        _authorize(service, row["subject"], token, current_state["route"], key)
        pending._workspace(db, row["subject"], host, row)
        ctx = claim.row["context"]
        _require(ctx["selection"] in (None, "reply", "switch") and not ctx["selected"]
                 and not any(ctx["options"].get(k) for k in ("businessOrigins", "listConflict", "digestSelection")))
        focus.guard(db, claim.row)

    with store_transaction(service.tasks) as db:
        claim = _claim(db, row)
        verify(db, service, host, token, claim)
        binding = prepare.bind(db, service, token, claim.row, proposed)
    try:
        decision = prepare.start(service, host, token, claim, binding, verify, resolve_form=resolve_form)
        if decision.get("requestedCard"):
            with store_transaction(service.tasks) as db:
                verify(db, service, host, token, claim)
                views.request(db, service, row, decision["requestedCard"])
    except ValueError as exc:
        # An ambiguous result after reservation must not turn into a
        # correctable argument error and a second preparation.
        raise PermissionError from exc
    state["private"]["preparationReply"] = decision["reply"]
    return dict(status="succeeded", result=dict(submitted=False))
