"""Closed prepare-only surface. The adapter, never the model, owns form fields and targets."""

from datetime import datetime, timedelta
import re
import secrets
from typing import NamedTuple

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
oa.quarterly_performance.acknowledgement.prepare oa.resignation.approval.prepare
oa.standard_collaboration.approval.prepare oa.travel_expense.approval.prepare
oa.weekly_report.acknowledgement.prepare oa.work_handover.approval.prepare
""".split())
BATCH = "oa.workflow.pending.batch.prepare"
MISSED = "oa.missed_punch.approval.batch.prepare"
LOG = "taihua.work_log.create.prepare"
# These match complete, affirmative, prepare-only requests. Unspecified form values stay empty.
_FORMS = {
    "oa.business_trip.prepare": r"(?:准备|创建|新建|起草|保存)(?:一个|一份)?(?:OA)?出差(?:申请)?草稿",
    "oa.business_trip.submit.prepare": r"准备(?:OA)?出差(?:申请)?正式提交(?:的)?核对卡",
    "oa.leave.prepare": r"(?:准备|创建|新建|起草|保存)(?:一个|一份)?(?:OA)?请假(?:申请)?草稿",
    "oa.leave.submit.prepare": r"准备(?:OA)?请假(?:申请)?正式提交(?:的)?核对卡",
    "oa.missed_punch.prepare": r"(?:准备|创建|新建|起草|保存)(?:一个|一份)?(?:OA)?补签(?:申请)?草稿",
    "oa.meeting.create.prepare": r"(?:准备|创建|新建|安排|发起)(?:一个|一次)?(?:OA)会议",
    "oa.meeting_room.application.prepare": r"(?:准备|新建|创建)(?:一份|一个)?(?:OA)?会议室申请|申请(?:一间)?OA会议室",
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
    identity: str
    target: str = ""
    schedule: tuple = ()


def parse(message):
    text = re.sub(r"[ \t　]", "", message.strip()).rstrip("。！!")
    text = re.sub(r"^(?:请)?(?:为我|帮我|给我)?", "", text)
    text = re.sub(r"[,，](?:只准备|不提交|不要提交|先不提交)$", "", text)
    if log := re.fullmatch(r"(?:准备|新建|创建)(?:一篇|一份)?泰华(\d{4}-\d{2}-\d{2})?(?:的)?工作日志(?:填写卡)?", text):
        schedule = (datetime.strptime(log[1], "%Y-%m-%d").date().isoformat(),) if log[1] else ()
        return LOG, "", schedule
    if dates := re.fullmatch(r"(.*?)[，,]?(\d{4}-\d{2}-\d{2})(\d{2}:\d{2})[至到-](\d{4}-\d{2}-\d{2})?(\d{2}:\d{2})", text):
        title, day, start, end_day, end = dates.groups()
        for name in ("oa.meeting.create.prepare", "oa.meeting_room.application.prepare"):
            if re.fullmatch(_FORMS[name], title, re.I):
                schedule = (day + " " + start, (end_day or day) + " " + end)
                a, b = (datetime.strptime(value, "%Y-%m-%d %H:%M") for value in schedule)
                _require(timedelta() < b - a <= timedelta(days=7))
                return name, "", schedule
    for name, pattern in _FORMS.items():
        if re.fullmatch(pattern, text, re.I):
            return name, "", ()
    # Removing separators inside an object id could silently select a different target.
    if re.search(r"(?:编号|#).*?[a-zA-Z0-9_-][ \t　]+[a-zA-Z0-9_-]", message):
        return
    for name, (label, _) in _TARGETS.items():
        match = re.fullmatch(r"准备" + label + r"(?:编号|#)(-?[0-9A-Za-z][0-9A-Za-z_-]{0,63})(?:的)?核对卡", text, re.I)
        if match:
            return name, match[1], ()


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
    name, target, schedule = parsed
    _require(name in FORMS and not row["context"]["selected"])
    subject, domain = row["subject"], name.split(".", 1)[0]
    check(service, subject, token, name)
    if name in _FORMS and name.split(".")[1] in {"business_trip", "leave", "missed_punch"}:
        service.user_grants.require_tool(subject, "oa_template_list")
        tasks._authorize(service, subject, token, service.planning_required_scopes("oa.template.list"))
    identity = original._identity(db, subject, row["id"], domain)
    return Form(name, identity, target, schedule)


def _template(service, subject, token, capability, details):
    from agentbridge.adapters import seeyon_business_trip, seeyon_leave, seeyon_missed_punch

    adapter = {"business_trip": seeyon_business_trip, "leave": seeyon_leave,
               "missed_punch": seeyon_missed_punch}.get(capability.split(".")[1])
    if not adapter:
        return
    service.user_grants.require_tool(subject, "oa_template_list")
    tasks._authorize(service, subject, token, service.planning_required_scopes("oa.template.list"))
    response = service.invoke(**details, capability_name="oa.template.list", arguments={})
    _require(response.get("status") == "succeeded")
    adapter._resolve_template(service.user_grants.filter_templates(subject, response["result"]))


def _attach(db, service, host, row, binding, key):
    subject, eid = row["subject"], row["endpoint"]
    name = binding.capability
    ref, = db.execute("SELECT conversation_ref FROM client_endpoints WHERE endpoint_id=? AND user_subject=?",
                      (eid, subject)).fetchone()
    summary = {"sharedPreparation": key}
    if name == LOG:
        summary["dailyWorkDate"] = binding.schedule[0]
    task, reused = service.tasks.ensure_task(
        user_subject=subject, agent_host=host["agentHost"], host_task_key="shared-prepare:" + row["id"],
        origin_endpoint_id=eid, active_conversation_ref=ref, title=original.label(name),
        summary=summary, connection=db)
    _require(not reused)
    tid = task["task_id"]
    lease = service.host_contract.acquire_coordinator_lease(
        task_id=tid, user_subject=subject, host_instance_id=host["hostInstanceId"],
        agent_host=host["agentHost"], lease_seconds=600, connection=db)
    identity = original._identity(db, subject, tid, name.split(".", 1)[0])
    db.execute("""INSERT INTO conversation_business_tasks VALUES(?,?,?,?,?,'controlled',?,?,?,?,NULL,?,NULL,?)""",
               (tid, subject, row["conversation"], row["epoch"], secrets.token_hex(4).upper(), eid,
                host["agentHost"], host["hostInstanceId"], lease["version"], identity, name))
    db.execute("DELETE FROM user_timeline WHERE task_id=? AND entry_type='task_event'", (tid,))
    db.execute("UPDATE task_subscriptions SET state='inactive' WHERE task_id=?", (tid,))
    db.execute("DELETE FROM notification_outbox WHERE task_id=? AND state='pending'", (tid,))
    return tid, lease["version"]


def start(service, host, token, claim, binding, verify):
    """Create an untouched input or a pending authorization. No presentation or commit is returned."""
    from . import conversation_quality as quality

    row, name = claim.row, binding.capability
    subject = row["subject"]
    _require(name in FORMS and bool(binding.target) == (name in _TARGETS))
    args = {_TARGETS[name][1]: binding.target} if name in _TARGETS else {}
    if name == LOG:
        if not binding.schedule:
            return quality.direct("请按「新建泰华 年-月-日 工作日志」指定日期。工时、项目和正文留给本人在安全卡片中填写。本次未提交。",
                                  "clarify", "log_date_required")
        args = {"log_date": binding.schedule[0]}
    if name in ("oa.meeting.create.prepare", "oa.meeting_room.application.prepare"):
        if not binding.schedule:
            title = "新建 OA 会议" if name == "oa.meeting.create.prepare" else "准备 OA 会议室申请"
            return quality.direct("请补充起止时间，按「" + title + "，年-月-日 时:分 至 时:分」发送。"
                                  "核实空闲情况后，可在安全卡片中选择会议室并补充资料。本次未建卡、未提交。",
                                  "clarify", "meeting_time_required")
        args = dict(zip(("start_time", "end_time"), binding.schedule))
    details = dict(user_subject=subject, host_type=host["agentHost"], host_instance_id=host["hostInstanceId"],
                   host_run_id=claim.run, origin_endpoint_id=row["endpoint"])
    try:
        _template(service, subject, token, name, dict(details, request_id="template:" + row["id"]))
    except (KeyError, ValueError, RuntimeError, PermissionError):
        return quality.direct("未能核实本人可用的 OA 申请模板。请在工作台检查登录和权限，本次未建卡。",
                              "decline", "task_unavailable")
    with store_transaction(service.tasks) as db:
        verify(db, service, host, token, claim)
        _require(bind(db, service, token, row, parse(claim.message)) == binding)
        # Reserve a single central target across hosts before any downstream work.
        # An unknown outcome is never a retry signal. Never attach a foreign or private task.
        if name == LOG and (conflict := work_log_guard.conflict(db, subject, binding.schedule[0])):
            return quality.direct(conflict.message, "lookup", "task_existing")
        key = conv.digest(subject, name, binding.target, binding.schedule)
        existing = db.execute("""SELECT b.*,t.status FROM agent_tasks t JOIN conversation_business_tasks b
            ON b.task_id=t.task_id AND b.subject=t.user_subject
            WHERE b.subject=? AND b.kind='controlled' AND json_extract(t.summary_json,'$.sharedPreparation')=?
            AND (t.status IN ('active','running','waiting_user','outcome_unknown')
              OR EXISTS (SELECT 1 FROM conversation_resumptions r WHERE r.task_id=t.task_id AND r.state='uncertain'))
            LIMIT 1""", (subject, key)).fetchone()
        if existing:
            return quality.direct("已有同类事项待处理或结果待核实，请先查看工作台原任务。未重复准备。",
                                  "lookup", "task_existing")
        tid, version = _attach(db, service, host, row, binding, key)
        db.execute("INSERT INTO conversation_task_turns VALUES(?,?)", (row["id"], tid))
    registration = service.require_host_registration(user_subject=subject, agent_host=host["agentHost"],
        host_instance_id=host["hostInstanceId"], host_version=host["hostVersion"], minimum_level="L3")
    service.validate_host_call_context(user_subject=subject, registration=registration, task_id=tid,
        endpoint_id=row["endpoint"], expected_lease_version=version, require_coordinator_lease=True)
    with service.tasks._connect() as db:
        db.execute("BEGIN")
        verify(db, service, host, token, claim)
        _require(bind(db, service, token, row, parse(claim.message)) == binding)
    response = service.invoke(**details, task_id=tid, capability_name=name, arguments=args,
                              request_id=row["id"], idempotency_key="shared-prepare:" + row["id"])
    with service.tasks._connect() as db:
        db.execute("BEGIN")
        verify(db, service, host, token, claim)
        _require(bind(db, service, token, row, parse(claim.message)) == binding)
        task = tasks.describe(db, service, row)
    if (response.get("status") != "requires_user_action" or task["status"] != "waiting_user"
            or task.get("card", {}).get("action") != "open"):
        return tasks._reply(service, claim, tid, "未能核实安全卡状态，请在工作台查看原任务，勿重复办理。",
                            outcome="lookup", reason="task_unavailable")
    return tasks._reply(service, claim, tid, "已准备" + original.label(name) + "核对卡，尚未提交。")
