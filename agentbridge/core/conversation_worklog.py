"""Compile one owner's explicit OA work-log request into the central durable plan.

Only the task hub can collect fields, authorize a write and verify the result.
The shared transcript never carries the plan, source items or trusted card URLs.
"""

import re
import unicodedata
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

from .endpoint_instances import endpoint_instances, instance_key
from .work_log_outcome import empty_work_log_outcome

_PREPARE = "taihua.work_log.create.prepare"
_DATE = re.compile(
    r"(?<![0-9])(?:[0-9]{4}年[0-9]{1,2}月[0-9]{1,2}日|[0-9]{4}-[0-9]{2}-[0-9]{2})(?![0-9])|今天|今日|昨天|昨日|前天"
)
_DAYS_AGO = {"今天": 0, "今日": 0, "昨天": 1, "昨日": 1, "前天": 2}


# Accept only supported terms after extracting the literal fields. Silently
# ignoring e.g. a person's name, a filter or a quoted example would broaden the
# query. This is not a free-form model prompt.
_WORDS = re.compile(
    r"oa|泰华|已办|已发|事项|流程|记录|工作|日志|草稿|本人|所有|全部|当日|当天|个人|"
    r"整理|汇总|合并|生成|创建|起草|撰写|写成|写入|转换|转成|准备|预览|文字|提供|展示|"
    r"填写|填成|填报|填单|填入|填表|补填|录入|提交|核对|确认|可信|卡片|表单|打开|检查|"
    r"查询|查看|查一下|看看|一下|根据|依据|按照|基于|使用|利用|以及|并且|然后|一份|一条|"
    r"麻烦|帮忙|暂时|仅需|只要|只需|直接|系统|[请帮为我把给在的让将用按做并及与和从先再暂仅只需看成卡写填出到转]|"
    r"[,.。!、:;+()]+",
    re.IGNORECASE,
)
_PROJECT = re.compile(r"项目(?:名称|编码)?\s*[:=为是]\s*([^,。;!?\n]+)")
_HOURS = re.compile(r"(?:工时[:=为是]?([0-9]{1,2}(?:\.[05])?)(?:小时)?|([0-9]{1,2}(?:\.[05])?)小时)")


class WorkLogRequestError(ValueError):
    """A fixed, safe clarification for the shared transcript."""


def _day(text, today):
    matches = _DATE.findall(text)
    if len(matches) == 1:
        value = matches[0]
        if value in _DAYS_AGO:
            return (today - timedelta(days=_DAYS_AGO[value])).isoformat()
        try:
            return date(*map(int, re.findall("[0-9]+", value))).isoformat()
        except ValueError:
            pass
    raise WorkLogRequestError("请指定一个有效的工作日志日期，可使用今天、昨天或年、月、日。")


def parse(message, profile=None, *, today):
    """Recognize a single-day request. Never infer a source, duration or project."""
    if profile not in (None, "preview", "fill"):
        return None
    text = unicodedata.normalize("NFKC", message).strip()
    if not (
        profile
        or (
            re.search("工作日志|日志草稿|日志填|填报日志|填写日志", text)
            and re.search("已办|已发|OA|填报|填写|填成", text, re.IGNORECASE)
        )
    ):
        return None
    arguments = {}
    projects = list(_PROJECT.finditer(text))
    if projects:
        project = projects[0][1].strip().strip('“”"')
        if len(projects) != 1 or not 0 < len(project) <= 255:
            raise WorkLogRequestError("请只指定一个项目，或在填写卡中补充。")
        arguments["project"] = project
        text = _PROJECT.sub("", text)
    text = re.sub(r"\s+", "", text)
    collections = tuple(key for label, key in (("已办", "done"), ("已发", "sent")) if label in text)
    if not collections:
        raise WorkLogRequestError("请明确使用 OA 已办、已发或两者生成工作日志。")
    day = _day(text, today)
    text = _DATE.sub("", text)
    if "小时" in text or "工时" in text:
        durations = [amount or hours for amount, hours in _HOURS.findall(text)]
        if len(durations) != 1 or not 0.5 <= float(durations[0]) <= 16:
            raise WorkLogRequestError("请只指定一次工时，范围为 0.5 至 16 小时，按半小时递增。")
        arguments["hours"] = float(durations[0])
        text = _HOURS.sub("", text)
    # Asking for a card but withholding submission is still a fill request.
    text = re.sub(r"(?:不(?:要|用)?|别|勿)(?:提交|写入)", "", text)
    preview = re.search(r"(?:只|仅)(?:要|需|做|给我|生成|看|提供)?(?:预览|草稿|文字|工作日志草稿)", text)
    if preview or re.search("草稿|预览", text):
        text, declined_fill = re.subn(r"不(?:要|用)?(?:填报|填写|填单|生成填写卡)", "", text)
        preview = preview or declined_fill
    if _WORDS.sub("", text):
        raise WorkLogRequestError(
            "未开始查询。请直接说明本人单日的 OA 已办、已发或两者，并选择预览或填写工作日志。"
        )
    fill = re.search(r"填报|填成|填写|填单|填入|填表|补填|录入|提交|写入|填日志|填工作日志", text)
    if (
        (preview and (profile == "fill" or fill))
        or (profile == "fill" and not fill and re.search("草稿|预览", text))
        or (fill and profile == "preview")
        or (not profile and not fill and not re.search("草稿|预览|生成|起草|撰写|整理|写|汇总", text))
    ):
        raise WorkLogRequestError("请明确选择仅预览草稿或打开工作日志填写卡，提交仍须独立授权。")
    return {
        "profile": profile or ("fill" if fill else "preview"),
        "collections": collections,
        "log_date": day,
        **arguments,
    }


def proposal_for(request):
    sources = list(request["collections"])
    day = request["log_date"]
    steps = [
        *[
            {
                "stepKey": key,
                "kind": "capability",
                "capabilityName": f"oa.workflow.{key}.list",
                "arguments": {"limit": 1000},
            }
            for key in sources
        ],
        {
            "stepKey": "merge",
            "kind": "transform",
            "transformName": "merge_work_items.v1",
            "dependsOn": sources,
            "bindings": {
                "sources": {"mode": "many", "items": [{"step": key, "pointer": ""} for key in sources]}
            },
        },
        {
            "stepKey": "draft",
            "kind": "transform",
            "transformName": "work_items_to_log_draft.v2",
            "dependsOn": ["merge"],
            "bindings": {"bundle": {"mode": "single", "step": "merge", "pointer": ""}},
        },
    ]
    if request["profile"] == "fill":
        steps.append(
            {
                "stepKey": "write",
                "kind": "capability",
                "capabilityName": _PREPARE,
                "dependsOn": ["draft"],
                "arguments": {
                    key: request[key] for key in ("log_date", "hours", "project") if key in request
                },
                "bindings": {"content": {"mode": "single", "step": "draft", "pointer": "/draft"}},
            }
        )
    return {
        "schemaVersion": "agentbridge.task-plan.proposal.v2",
        "goal": "根据本人 OA 事项生成工作日志供核对",
        "constraints": {"temporal": {"kind": "absolute_range", "start": day, "end": day}},
        "steps": steps,
    }


def _require(condition):
    if not condition:
        raise PermissionError("无法核实原工作日志任务、宿主或权限，请查看原任务状态。")


def _authority(service, subject, task, token, lease_version, proposal):
    task_id, endpoint = task["task_id"], task["origin_endpoint_id"]
    host = task["agent_host"]
    lease = service.host_contract.get_coordinator_lease(task_id=task_id, user_subject=subject)
    _require(lease and lease["agentHost"] == host and lease["version"] == lease_version)
    instance = lease["hostInstanceId"]
    with service.tasks._connect() as db:
        db.execute("BEGIN")
        _require(endpoint_instances(db, subject).get(endpoint) == instance_key(host, instance))
        row = db.execute(
            """SELECT registration_id,host_version FROM agent_host_registrations
                            WHERE user_subject=? AND agent_host=? AND host_instance_id=? AND token_id=?""",
            (subject, host, instance, token),
        ).fetchone()
    _require(row and callable(service._task_plan_authority_resolver))
    registration = service.require_host_registration(
        user_subject=subject,
        agent_host=host,
        host_instance_id=instance,
        host_version=row["host_version"],
        minimum_level="L3",
    )
    _require(registration["registrationId"] == row["registration_id"])
    current = service.validate_host_call_context(
        user_subject=subject,
        registration=registration,
        task_id=task_id,
        endpoint_id=endpoint,
        require_coordinator_lease=True,
        expected_lease_version=lease_version,
    )
    _require(current["task"]["origin_endpoint_id"] == endpoint and current["endpoint"]["state"] == "active")
    scopes = set(service.task_plan_required_scopes(proposal))
    identity = service._task_plan_authority_resolver(token, scopes)
    _require(identity and identity["user_subject"] == subject and identity["token_id"] == token)
    catalog = service.planning_catalog(granted_scopes=identity["scopes"], user_subject=subject)
    capabilities = {item["name"] for item in catalog["capabilities"]}
    transforms = {item["name"] for item in catalog["transforms"]}
    for step in proposal["steps"]:
        if step["kind"] == "transform":
            _require(step["transformName"] in transforms)
        else:
            name = step["capabilityName"]
            _require(name in capabilities)
            service.validate_skill_task(subject, task_id, capability=name)
            service.user_grants.require_capability(subject, name)
    return identity


def _binding(service, subject, task_id):
    from .conversation_skills import _same_snapshot

    current = service.skills.for_task(subject, task_id)
    _require(current and current["skill_id"] == "oa-work-log" and current["profile"] in {"preview", "fill"})
    reviewed = service.skills.registry.get("oa-work-log")
    _require(
        reviewed["manifest"]["executionMode"] == "durable_plan"
        and _same_snapshot(current, reviewed["content_hash"])
    )
    service.validate_skill_task(subject, task_id)
    return current


def start(service, subject, task, binding, message, *, still_active, token, lease_version, today=None):
    """Prepare once. Return the private central response only to the task dispatcher."""
    _require(still_active())
    task_id = task["task_id"]
    current = _binding(service, subject, task_id)
    _require(current["binding_id"] == binding["binding_id"] and task["user_subject"] == subject)
    if today is None:
        today = datetime.fromisoformat(task["created_at"]).astimezone(ZoneInfo("Asia/Shanghai")).date()
    request = parse(message, current["profile"], today=today)
    proposal = proposal_for(request)
    identity = _authority(service, subject, task, token, lease_version, proposal)
    prior = service.task_plans.get_for_task(parent_task_id=task_id, user_subject=subject)
    _require(still_active())
    if prior:
        # In particular, never advance an indeterminate write on a duplicate request.
        return service.get_task_plan(user_subject=subject, plan_id=prior["plan_id"])
    result = service.prepare_task_plan(
        user_subject=subject,
        task_id=task_id,
        proposal=proposal,
        granted_scopes=identity["scopes"],
        authority_identity=identity,
        coordinator_lease_version=lease_version,
        proposal_source="central_planner",
        idempotency_key="conversation-worklog:" + task_id,
    )
    _require(still_active())
    return result


def public_reply(service, subject, task_id):
    """Report only facts attested by this task. The private draft belongs on the task detail."""
    binding = _binding(service, subject, task_id)
    service.require_task_result_access(user_subject=subject, task_id=task_id)
    with service.tasks._connect() as db:
        db.execute("BEGIN")
        rows = db.execute(
            "SELECT plan_id FROM task_plans WHERE parent_task_id=? AND user_subject=?", (task_id, subject)
        ).fetchall()
        _require(len(rows) == 1)
        plan = service.task_plans.get(rows[0]["plan_id"], user_subject=subject, connection=db)
    empty = empty_work_log_outcome(plan)
    if empty and empty["profile"] == binding["profile"]:
        return empty["message"]
    if plan["effect_outcome"] == "source_incomplete" and not plan.get("commit_operation_id"):
        return "OA 来源不完整，已停止准备工作日志，未提交。"
    steps = plan["steps"]
    if plan["state"] == "succeeded" and steps and all(step["state"] == "succeeded" for step in steps):
        last = steps[-1]
        if (
            binding["profile"] == "fill"
            and plan["effect_outcome"] == "write_verified"
            and last["capability_name"] == _PREPARE
            and plan.get("commit_operation_id")
            and last["operation_id"] == plan["commit_operation_id"]
        ):
            operation = service.operations.get(plan["commit_operation_id"])
            result = operation.get("result") or {}
            if (
                operation["user_subject"] == subject
                and operation["capability_name"] == "taihua.work_log.create"
                and operation["status"] == "succeeded"
                and result.get("status") == "created"
                and (result.get("verification") or {}).get("matched") is True
            ):
                return "工作日志已提交，中央已回读核验。"
        projection = plan.get("result_projection") or {}
        if (
            binding["profile"] == "preview"
            and plan["effect_outcome"] == "preview_ready"
            and all(step["effect"] == "read" for step in steps)
            and last["transform_name"] == "work_items_to_log_draft.v2"
            and projection.get("kind") == "private_draft"
            and projection.get("visibility") == "user_private"
            and last["operation_id"]
            and last["operation_id"] == projection.get("operationId")
            and last["output_hash"]
            and last["output_hash"] == projection.get("resultHash")
            and (projection.get("result") or {}).get("draft")
        ):
            result = projection["result"]
            if result.get("source_incomplete") or (result.get("coverage") or {}).get("status") != "complete":
                return "OA 来源不完整，原任务中的工作日志草稿仅供参考。未提交。"
            return "工作日志草稿已生成，可在原任务中核对。未提交。"
    if plan["state"] == "waiting_user":
        return "工作日志正在等待本人操作，请在原任务中继续核对。"
    if plan["state"] == "outcome_unknown" or plan.get("commit_operation_id"):
        return "工作日志提交结果尚未核实，请核对原任务，勿重复提交。"
    return "工作日志尚未核实完成，请查看原任务状态。"
