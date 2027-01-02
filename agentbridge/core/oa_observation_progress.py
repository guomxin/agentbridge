"""Account-scoped observations of verified, authorized OA operations.

The existing operation ledger is the source of truth. No background sessions,
requests, sample payloads, or mutable counter to reconcile after a restart.
"""
from __future__ import annotations

from collections import defaultdict
import json
from pathlib import Path

from .sqlite_pool import sqlite_connection

POLICY_VERSION = "v1"
HTML = {"oa.standard_collaboration.approve", "oa.efficiency_data.approve"}
REVOKE = "oa.workflow.revoke"
LABELS = {
    "oa.standard_collaboration.approve": "普通协同审批",
    "oa.efficiency_data.approve": "效能数据审批",
    "oa.travel_expense.approve": "差旅费报销审批",
    "oa.business_settlement.approve": "业务结算审批",
    "oa.business_trip.approve": "出差审批",
    "oa.leave.approve": "请假审批",
    "oa.overtime.approve": "加班审批",
    "oa.missed_punch.approve": "补签审批",
    "oa.annual_leave_quota.approve": "年假余额处理审批",
    "oa.attendance_confirmation.confirm": "月度考勤确认",
    "oa.labor_contract_renewal.approve": "劳动合同续签审批",
    "oa.resignation.approve": "离职审批",
    "oa.work_handover.approve": "工作交接审批",
    "oa.product_initiation.approve": "产品立项审批",
    "oa.research_project.approve": "研发项目立项审批",
    "oa.config_library.approve": "配置库申请审批",
    "oa.intellectual_property_declaration.approve": "知识产权申报审批",
    "oa.flight_application.approve": "乘机申请审批",
    "oa.weekly_report.acknowledge": "周报知会",
    "oa.quarterly_performance.acknowledge": "季度绩效知会",
    "oa.intellectual_property_reward.acknowledge": "知识产权奖励知会",
    "oa.business_trip.save_draft": "保存出差草稿",
    "oa.leave.save_draft": "保存请假草稿",
    "oa.missed_punch.save_draft": "保存补签草稿",
    "oa.business_trip.submit": "发送出差申请",
    "oa.leave.submit": "发送请假申请",
    REVOKE: "撤销流程",
}
_STEPS = {
    "draft_save": "草稿保存", "affair_lock_check": "事项锁检查", "template_check": "模板检查",
    "cap4_form_save": "表单保存", "workflow_send": "发送", "revoke_check": "撤销资格",
    "workflow_revoke": "撤销", "workflow_preprocessing": "工作流预处理", "approval_finish": "办理提交",
    "html_lock": "锁参数一致", "html_flow": "工作项一致", "html_form": "提交字段一致",
}


def _required(capability):
    if capability == REVOKE:
        return ("revoke_check", "workflow_revoke")
    if capability.endswith(".save_draft"):
        return ("draft_save",)
    if capability.endswith(".submit"):
        return ("affair_lock_check", "template_check", "cap4_form_save", "workflow_send")
    if capability in HTML:
        return ("html_lock", "html_flow", "html_form")
    if capability.endswith(".acknowledge"):
        return ("approval_finish",)
    return ("affair_lock_check", "workflow_preprocessing", "cap4_form_save", "approval_finish")


def _qualify(capability, phases):
    """Accept one unambiguous submission, never combine partial attempts."""
    required = _required(capability)
    missing = [_STEPS[p] for p in required if p not in phases]
    if not missing:
        terminal = required[-1]
        if phases.count(terminal) != 1 or (capability in HTML and "approval_finish" in phases):
            missing.append("单次提交")
        elif capability in HTML:
            if phases not in (["html_lock", "html_flow", "html_form"],
                              ["html_lock", "html_flow", "html_event", "html_form", "html_end"]):
                missing.append("同一次工作流的完整提交顺序")
        elif (phases[-1] != terminal or (capability.endswith(".submit") and (
                phases[:2] != ["affair_lock_check", "template_check"]
                or set(phases[2:-1]) != {"cap4_form_save"}))
              or ("workflow_preprocessing" in required and (
                  phases[0] != "affair_lock_check" or phases.count("workflow_preprocessing") != 1))):
            missing.append("步骤顺序一致")
    if capability in HTML and "html_end" in phases:
        if (phases.count("html_event") != 1 or "html_flow" not in phases
                or not phases.index("html_flow") < phases.index("html_event") < phases.index("html_end")):
            missing.append("末节点回调关联")
    return missing


def attach(result, capability, events):
    """New observations contain only allowlisted phase names."""
    if (capability not in LABELS or not isinstance(result, dict) or not isinstance(result.get("verification"), dict)
            or result.get("transport") != "central_browser_session"
            or (result.get("verification") or {}).get("confirmed") is not True):
        return result
    return {**result, "oa_observation": {"version": POLICY_VERSION, "phases": list(events)}}


def _principal(db, subject):
    rows = db.execute("""SELECT expected_principal_ref, downstream_principal_ref FROM sessions
        WHERE user_subject=? AND system_id='oa' AND state='active' LIMIT 2""", (subject,)).fetchall()
    if len(rows) == 1 and rows[0][0] and rows[0][0] == rows[0][1]:
        return rows[0][0]
    return None


def _rows(db, subject, principal, capability=None):
    # business_target_completed is indexed by subject/system, and contains only
    # hash-checked authorization plans. Project no business text into progress.
    sql = """SELECT o.capability_name, json_extract(o.result_json,'$.oa_observation'),
        coalesce(json_extract(o.result_json,'$.target.affair_id'),
                 json_extract(o.result_json,'$.submitted.affair_id'),
                 json_extract(o.result_json,'$.draft.affair_id')) AS item
        FROM business_target_completed b
        JOIN operations o ON o.operation_id=b.operation_id AND o.user_subject=b.subject
        JOIN write_authorizations a ON a.commit_operation_id=o.operation_id AND a.user_subject=b.subject
            AND a.capability_name=o.capability_name AND a.capability_version=o.capability_version
        WHERE b.subject=? AND b.system='oa' AND b.principal=? AND o.status='succeeded'
          AND a.system_id='oa' AND a.state='consumed' AND o.finished_at IS NOT NULL
          AND instr(o.result_json,'"oa_observation"')>0 AND json_valid(o.result_json)
          AND json_type(o.result_json,'$.verification.confirmed')='true'
          AND json_extract(o.result_json,'$.transport')='central_browser_session'"""
    params = [subject, principal]
    if capability:
        sql += " AND o.capability_name=?"
        params.append(capability)
    sql += " ORDER BY b.op_rowid DESC"
    for name, payload, item in db.execute(sql, params):
        if name not in LABELS or not isinstance(item, str) or not item.strip() or not isinstance(payload, str):
            continue
        value = json.loads(payload)
        if not isinstance(value, dict) or value.get("version") != POLICY_VERSION:
            continue
        phases = value.get("phases")
        if (isinstance(phases, list) and len(phases) <= 24
                and all(isinstance(p, str) and (p in _STEPS or p in ("html_end", "html_event")) for p in phases)):
            yield name, item, phases


def _item(name, attempts, bound):
    target = 2 if name == REVOKE else 3
    accepted, last, gap = set(), False, []
    for item, phases in attempts:
        missing = _qualify(name, phases)
        if missing:
            if not gap:
                gap = missing
            continue
        accepted.add(item)
        if "html_end" in phases:
            last = True
    missing = []
    if not bound:
        missing.append("尚无可核对的本人 OA 会话")
    if len(accepted) < target:
        missing.append(f"还需 {target - len(accepted)} 笔不同事项的完整样本")
        if gap:
            missing.append("不完整样本缺少" + "、".join(gap))
    if name in HTML and not last:
        missing.append("需一笔同一活动的流程末节点回调及提交")
    state = "sufficient" if not missing else ("collecting" if attempts else "waiting")
    return dict(capability=name, label=LABELS[name], state=state, samples=len(accepted),
                target=target, missing=missing, observing=bound and bool(missing))


def _read(db, subject, name=None):
    principal = _principal(db, subject)
    groups = defaultdict(list)
    if principal:
        for key, item, phases in _rows(db, subject, principal, name):
            groups[key].append((item, phases))
    return [_item(key, groups[key], bool(principal)) for key in ([name] if name else LABELS)]


def progress(db_path: Path | str, *, user_subject: str):
    with sqlite_connection(db_path, timeout=2, foreign_keys=True) as db:
        items = _read(db, user_subject)
    return dict(schema="agentbridge.oa_observation_progress.v1", total=len(items),
                ready=sum(item["state"] == "sufficient" for item in items), items=items)


def should_observe(store, subject, name):
    if name not in LABELS:
        return False
    try:
        with sqlite_connection(store.db_path, timeout=0.1, foreign_keys=True) as db:
            return _read(db, subject, name)[0]["observing"]
    except Exception:
        # A missing or busy observation store must not prevent a permitted action.
        return False


def after_success(db, row):
    """Keep notification errors out of the business transaction."""
    name = row["capability_name"]
    if name not in LABELS:
        return
    subject = row["user_subject"]
    db.execute("SAVEPOINT oa_sample_notice")
    try:
        item = _read(db, subject, name)[0]
        if item["state"] == "sufficient":
            from .oa_observation_notice import notify
            notify(db, user_subject=subject, capability=name, label=LABELS[name],
                   samples=item["samples"], now=row["finished_at"])
    except Exception:
        db.execute("ROLLBACK TO oa_sample_notice")
    finally:
        db.execute("RELEASE oa_sample_notice")
