"""Reviewed form preparations shared between legacy commands and verified native proposals."""

from datetime import date, datetime, time, timedelta
from time import time as now
import re
from typing import NamedTuple
from zoneinfo import ZoneInfo

from . import conversation_task_import as original
from . import conversation_tasks as tasks
from . import conversations as conv
from . import work_log_guard
from .conversation_tasks import _require
from .store_transactions import store_transaction
from .write_catalog import _TRUSTED_WRITE_DEFINITIONS

# Pin the reviewed set. Adding a new write to the general registry grants no access here.
SINGLES = frozenset("""
oa.annual_leave_quota.approval.prepare oa.attendance_confirmation.prepare
oa.business_settlement.approval.prepare oa.business_trip.approval.prepare
oa.efficiency_data.approval.prepare oa.flight_application.approval.prepare
oa.intellectual_property_declaration.approval.prepare oa.intellectual_property_reward.acknowledgement.prepare
oa.labor_contract_renewal.approval.prepare oa.leave.approval.prepare oa.meeting.reply.prepare
oa.missed_punch.approval.prepare oa.overtime.approval.prepare oa.product_initiation.approval.prepare
oa.research_project.approval.prepare oa.config_library.approval.prepare
oa.quarterly_performance.acknowledgement.prepare oa.resignation.approval.prepare
oa.standard_collaboration.approval.prepare oa.travel_expense.approval.prepare
oa.weekly_report.acknowledgement.prepare oa.work_handover.approval.prepare
""".split())
BATCH = "oa.workflow.pending.batch.prepare"
MISSED = "oa.missed_punch.approval.batch.prepare"
LOG = "taihua.work_log.create.prepare"
MEETING = "oa.meeting.create.prepare"
ROOM = "oa.meeting_room.application.prepare"
# These match complete, affirmative, prepare-only requests. Unspecified form values stay empty.
_FORMS = {
    "oa.business_trip.prepare": r"(?:准备|创建|新建|起草|保存)(?:一个|一份)?(?:OA)?出差(?:申请)?草稿",
    "oa.business_trip.submit.prepare": r"准备(?:OA)?出差(?:申请)?正式提交(?:的)?核对卡",
    "oa.leave.prepare": r"(?:准备|创建|新建|起草|保存)(?:一个|一份)?(?:OA)?请假(?:申请)?草稿",
    "oa.leave.submit.prepare": r"准备(?:OA)?请假(?:申请)?正式提交(?:的)?核对卡",
    "oa.missed_punch.prepare": r"(?:准备|创建|新建|起草|保存)(?:一个|一份)?(?:OA)?补签(?:申请)?草稿",
    MEETING: r"(?:准备|创建|新建|安排|发起)(?:一个|一次)?OA会议",
    ROOM: r"(?:准备|新建|创建)(?:一份|一个)?(?:OA)?会议室申请",
}
_TARGETS = {
    "oa.meeting_room.application.cancel.prepare": ("取消会议室申请", "application_id"),
    "oa.workflow.revoke.prepare": ("撤回已发流程", "affair_id"),
    "smartlight.alarm.dispose.prepare": ("处置RTU告警", "alarm_id"),
    "smartlight.alarm.remark.update.prepare": ("修改RTU告警备注", "alarm_id"),
    "smartlight.alarm.work_area.revoke.prepare": ("撤回RTU告警工区上报", "alarm_id"),
    "smartlight.alarm.work_area.submit.prepare": ("上报RTU告警到工区", "alarm_id"),
}
FORMS = _FORMS.keys() | _TARGETS.keys() | {LOG}
KEYS = {cap: ("smartlight_rtu_alarm_dispose_prepare" if cap == "smartlight.alarm.dispose.prepare"
              else cap.replace(".", "_")) for cap in (SINGLES | FORMS | {BATCH, MISSED})}


class Form(NamedTuple):
    capability: str
    identity: str = ""
    target: str = ""
    schedule: tuple = ()
    room: str = ""
    ordinary: tuple = ()


_RELATIVE = {"前天": -2, "昨天": -1, "今天": 0, "明天": 1, "后天": 2}
_DATE = r"[0-9]{4}-[0-9]{2}-[0-9]{2}"
_HOURS = ("零", "一", "二", "三", "四", "五", "六", "七", "八", "九", "十", "十一", "十二")
_TIME = r"(?:上午|下午)?(?:[0-9]{1,2}[:：][0-9]{2}|(?:[0-9]{1,2}|[一二两三四五六七八九十]{1,2})点半?)"
_SLOT = re.compile(rf"({_DATE}|今天|明天|后天)(?:({_TIME})[至到–-]({_DATE})?({_TIME})|上午|下午)?")
_RESERVE = r"(?:申请|预订|预定|预约|订)"
_NUMERAL = r"[一二三四五六七八九]"
_BOOK = re.compile(_RESERVE + r"(?:一间|一个)?(?:OA)?"
                   rf"((?:[0-9]{{1,4}}|{_NUMERAL}|{_NUMERAL}?十{_NUMERAL}?)号)?会议室", re.I)


def _day(value, created):
    if value in _RELATIVE:
        return datetime.fromtimestamp(created, ZoneInfo("Asia/Shanghai")).date() + timedelta(days=_RELATIVE[value])
    return date.fromisoformat(value)


def _clock(value, period):
    if value.startswith(("上午", "下午")):
        period, value = value[:2], value[2:]
    if "点" in value:
        hour, half = value.replace("两", "二").split("点")
        hour = int(hour) if hour.isdigit() else _HOURS.index(hour)
        minute = 30 if half else 0
        _require(period or hour > 12)  # Do not guess AM/PM for e.g. “两点”.
    else:
        hour, minute = map(int, value.replace("：", ":").split(":"))
    if period:
        _require(1 <= hour <= 12 or (period == "下午" and hour > 12))
        if period == "下午" and hour < 12:
            hour += 12
    return time(hour, minute)


def _meeting(text, created):
    # The adapter checks a preference against live availability. A preference
    # never becomes a target ID or replaces the user's selection on the card.
    slot = _SLOT.search(text)
    title = text
    if slot:
        before, after = text[:slot.start()], text[slot.end():]
        if after:
            if not re.fullmatch(_RESERVE, before):
                return
            title = before + after.removeprefix("的")
        else:
            title = before[:-1] if before.endswith(("，", ",")) else before
    room = ""
    if book := _BOOK.fullmatch(title):
        name = ROOM
        if book[1]:
            room = book[1] + "会议室"
    elif slot and re.fullmatch(_FORMS[MEETING], title, re.I):
        name = MEETING
    elif slot and re.fullmatch(_FORMS[ROOM], title, re.I):
        name = ROOM
    else:
        return
    if not slot or not slot[2]:
        return Form(name, room=room)
    day, start, end_day, end = slot.groups()
    period = start[:2] if not end_day and start.startswith(("上午", "下午")) else ""
    a = datetime.combine(_day(day, created), _clock(start, ""))
    b = datetime.combine(_day(end_day or day, created), _clock(end, period))
    _require(timedelta() < b - a <= timedelta(days=7))
    return Form(name, schedule=(a.isoformat(" ", "minutes"), b.isoformat(" ", "minutes")), room=room)


def parse(message, *, created):
    text = re.sub(r"[ \t　]", "", message.strip()).rstrip("。！!")
    text = re.sub(r"^(?:请)?(?:为我|帮我|给我)?", "", text)
    text = re.sub(r"[,，](?:只准备|不提交|不要提交|先不提交)$", "", text)
    if log := re.fullmatch(rf"(?:准备|新建|创建)(?:一篇|一份)?泰华({_DATE}|今天|昨天|前天)?(?:的)?工作日志(?:填写卡)?", text):
        return Form(LOG, schedule=(_day(log[1], created).isoformat(),) if log[1] else ())
    if "会议" in text:
        # Whitespace may separate a date from its time, never two digits of a room or clock.
        separated = re.sub(rf"({_DATE})[ \t　]+(?=[0-9])", r"\1T", message)
        if re.search(r"[0-9一二三四五六七八九十][ \t　]+[0-9一二三四五六七八九十]", separated):
            return
        if booking := _meeting(text, created):
            return booking
    for name, pattern in _FORMS.items():
        if re.fullmatch(pattern, text, re.I):
            return Form(name)
    # Removing separators inside an object id could silently select a different target.
    if re.search(r"(?:编号|#).*?[a-zA-Z0-9_-][ \t　]+[a-zA-Z0-9_-]", message):
        return
    for name, (label, _) in _TARGETS.items():
        match = re.fullmatch(r"准备" + label + r"(?:编号|#)(-?[0-9A-Za-z][0-9A-Za-z_-]{0,63})(?:的)?核对卡", text, re.I)
        if match:
            return Form(name, target=match[1])


def commit_for(capability):
    return _TRUSTED_WRITE_DEFINITIONS[capability]["commit_capability"]


def check(service, subject, token, capability):
    _require(capability in KEYS and capability in _TRUSTED_WRITE_DEFINITIONS)
    scopes = set()
    for name in (capability, commit_for(capability)):
        service.user_grants.require_capability(subject, name)
        spec = service.registry.get(name)
        service.governance_policies.assert_write_allowed(
            user_subject=subject, system_id=spec.system, capability_name=name, capability_version=spec.version)
        scopes.update(service.planning_required_scopes(name))
    tasks._authorize(service, subject, token, scopes)


def bind(db, service, token, row, parsed):
    name = parsed.capability
    _require(name in FORMS)
    subject, domain = row["subject"], name.split(".", 1)[0]
    check(service, subject, token, name)
    if name in _FORMS and name.split(".")[1] in {"business_trip", "leave", "missed_punch"}:
        service.user_grants.require_tool(subject, "oa_template_list")
        tasks._authorize(service, subject, token, service.planning_required_scopes("oa.template.list"))
    identity = original._identity(db, subject, row["id"], domain)
    return parsed._replace(identity=identity)


class _LoginRequired(Exception):
    def __init__(self, domain):
        super().__init__(domain)
        self.domain = domain


def _is_login_required(response):
    if not isinstance(response, dict):
        return False
    err = response.get("error") or {}
    code = str(err.get("code") or "").upper()
    if code in {"LOGIN_REQUIRED", "SESSION_EXPIRED", "AUTH_REQUIRED"}:
        return True
    if response.get("status") == "requires_user_action" and response.get("requires_login"):
        return True
    return False


def _template(service, subject, token, capability, details):
    from agentbridge.adapters import seeyon_business_trip, seeyon_leave, seeyon_missed_punch

    adapter = {"business_trip": seeyon_business_trip, "leave": seeyon_leave,
               "missed_punch": seeyon_missed_punch}.get(capability.split(".")[1])
    if not adapter:
        return
    service.user_grants.require_tool(subject, "oa_template_list")
    tasks._authorize(service, subject, token, service.planning_required_scopes("oa.template.list"))
    response = service.invoke(**details, capability_name="oa.template.list", arguments={})
    if _is_login_required(response):
        raise _LoginRequired("oa")
    _require(response.get("status") == "succeeded")
    adapter._resolve_template(service.user_grants.filter_templates(subject, response["result"]))


def _attach(db, service, host, row, binding, action_id):
    subject, eid = row["subject"], row["endpoint"]
    name = binding.capability
    ref, = db.execute("SELECT conversation_ref FROM client_endpoints WHERE endpoint_id=? AND user_subject=?",
                      (eid, subject)).fetchone()
    summary = {}
    if name == LOG:
        summary["dailyWorkDate"] = binding.schedule[0]
    task, reused = service.tasks.ensure_task(
        user_subject=subject, agent_host=host["agentHost"], host_task_key="card:" + action_id,
        origin_endpoint_id=eid, active_conversation_ref=ref, title=original.label(name),
        summary=summary, connection=db)
    _require(not reused)
    tid = task["task_id"]
    lease = service.host_contract.acquire_coordinator_lease(
        task_id=tid, user_subject=subject, host_instance_id=host["hostInstanceId"],
        agent_host=host["agentHost"], lease_seconds=600, connection=db)
    identity = original._identity(db, subject, tid, name.split(".", 1)[0])
    tasks.register_task(db, row, host, tid, "controlled", lease["version"], content=identity, request=name)
    return tid, lease["version"]


def start(service, host, token, claim, binding, verify, *, action_id=None):
    """Create an untouched input or a pending authorization. No presentation or commit is returned."""
    from . import conversation_quality as quality

    def recheck(db):
        verify(db, service, host, token, claim)
        parsed = binding if action_id else parse(claim.message, created=row["created"])
        _require(bind(db, service, token, row, parsed) == binding)

    row, name = claim.row, binding.capability
    subject = row["subject"]
    _require(name in FORMS and bool(binding.target) == (name in _TARGETS))
    args = {_TARGETS[name][1]: binding.target} if name in _TARGETS else {}
    if name == LOG:
        if not binding.schedule:
            return quality.direct("请按「新建泰华 年-月-日 工作日志」指定日期。工时、项目和正文留给本人在安全卡片中填写。本次未提交。",
                                  "clarify", "log_date_required")
        args = {"log_date": binding.schedule[0]}
    if name in (MEETING, ROOM):
        if not binding.schedule:
            title = "新建 OA 会议" if name == MEETING else "预订" + (binding.room or "会议室")
            return quality.direct("请补充起止时间，按「" + title + "，年-月-日 时:分 至 时:分」发送。"
                                  "核实空闲情况后，可在安全卡片中选择会议室并补充资料。本次未建卡、未提交。",
                                  "clarify", "meeting_time_required")
        args = dict(zip(("start_time", "end_time"), binding.schedule))
        if binding.room:
            args["room"] = binding.room
    args.update(binding.ordinary)
    request = action_id or conv.digest("legacy", row["id"], claim.run)
    details = dict(user_subject=subject, host_type=host["agentHost"], host_instance_id=host["hostInstanceId"],
                   host_run_id=claim.run, origin_endpoint_id=row["endpoint"])
    try:
        _template(service, subject, token, name, dict(details, request_id="template:" + request))
    except _LoginRequired as exc:
        from .conversation_login import SYSTEMS
        label = SYSTEMS.get(exc.domain, "对应系统")
        if action_id:
            return dict(status="login_required", nextStep="登录" + label,
                        result=dict(cardPrepared=False, submitted=False))
        return quality.direct(f"需要本人登录{label}。请发送「登录{label}」完成登录后再试，本次未建卡。",
                              "decline", "login_required")
    except (KeyError, ValueError, RuntimeError, PermissionError):
        if action_id:
            return dict(status="unavailable", result=dict(cardPrepared=False, submitted=False))
        return quality.direct("未能核实本人可用的 OA 申请模板。请在工作台检查登录和权限，本次未建卡。",
                              "decline", "task_unavailable")
    with store_transaction(service.tasks) as db:
        recheck(db)
        # Keep the business invariant (one log per day), never merge independent drafts.
        if name == LOG and (conflict := work_log_guard.conflict(db, subject, binding.schedule[0])):
            if action_id:
                return dict(status="conflict", result=dict(cardPrepared=False, submitted=False))
            return quality.direct(conflict.message, "lookup", "task_existing")
        tid, version = _attach(db, service, host, row, binding, request)
        if action_id:
            tasks.reserve(db, row, action_id, tid)
        else:
            db.execute("INSERT INTO conversation_task_turns VALUES(?,?)", (row["id"], tid))
    registration = service.require_host_registration(user_subject=subject, agent_host=host["agentHost"],
        host_instance_id=host["hostInstanceId"], host_version=host["hostVersion"], minimum_level="L3")
    service.validate_host_call_context(user_subject=subject, registration=registration, task_id=tid,
        endpoint_id=row["endpoint"], expected_lease_version=version, require_coordinator_lease=True)
    with service.tasks._connect() as db:
        db.execute("BEGIN")
        recheck(db)
    domain = name.split(".", 1)[0]
    before_pin = None
    if action_id:
        from . import conversation_tool_catalog as catalog
        before_pin = catalog.pin(service, subject, token, domain, host["agentHost"])
    response = service.invoke(**details, task_id=tid, capability_name=name, arguments=args,
                              request_id=request, idempotency_key="card:" + request)
    expired_transition = None
    with store_transaction(service.tasks) as db:
        if action_id and _is_login_required(response):
            from . import conversation_tool_catalog as catalog
            from .conversation_login import SYSTEMS
            after_pin = catalog.pin(service, subject, token, domain, host["agentHost"])
            db.execute("DELETE FROM conversation_actions WHERE action_id=? AND task_id=? AND state='reserved'",
                       (action_id, tid))
            if before_pin and after_pin != before_pin:
                expired_transition = (before_pin, after_pin)
            else:
                verify(db, service, host, token, claim)
                task = tasks.describe(db, service, row, task_id=tid)
                if task["status"] != "waiting_user":
                    label = SYSTEMS.get(domain, "对应系统")
                    return dict(status="login_required", nextStep="登录" + label,
                                result=dict(cardPrepared=False, submitted=False))
        if expired_transition is None:
            recheck(db)
            task = tasks.describe(db, service, row, task_id=tid)
            if action_id:
                if task["status"] == "failed" and response.get("status") in ("failed", "rejected"):
                    # Only a definitive failure from both ledgers is a local, non-retriable notice.
                    db.execute("""UPDATE conversation_actions SET kind='notice',state='failed',updated=?
                                WHERE action_id=? AND task_id=? AND state='reserved'""", (now(), action_id, tid))
                    return dict(status="unavailable", result=dict(cardPrepared=False, submitted=False))
                _require(response.get("status") == "requires_user_action" and task["status"] == "waiting_user"
                         and task.get("card", {}).get("action") == "open")
                tasks.bind_card(db, action_id, tid)
                return dict(status="succeeded", result=dict(cardPrepared=True, submitted=False))
    if expired_transition is not None:
        from .conversation_tool_field import ReadExpired
        raise ReadExpired(expired_transition[0], expired_transition[1], domain=domain)
    if (response.get("status") != "requires_user_action" or task["status"] != "waiting_user"
            or task.get("card", {}).get("action") != "open"):
        return tasks._reply(service, claim, tid, "未能核实安全卡状态，请在工作台查看原任务，勿重复办理。",
                            outcome="lookup", reason="task_unavailable")
    text = "已准备" + original.label(name) + "核对卡，尚未提交。"
    if binding.room:
        text += "请在卡片中核实「" + binding.room + "」是否空闲并亲自选择。"
    return tasks._reply(service, claim, tid, text)
