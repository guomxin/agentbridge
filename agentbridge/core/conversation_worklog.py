"""Compile one owner's explicit OA work-log request into the central durable plan.

Only the task hub can collect fields, authorize a write and verify the result.
The shared transcript never carries the plan, source items or trusted card URLs.
"""

import re
import unicodedata
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

from .conversation_quality import SelectionError, direct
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
    r"整理|汇总|合并|生成|创建|起草|撰写|写成|写入|转换|转成|准备|重新预览|预览|文字|提供|展示|"
    r"填写|填成|填报|填单|填入|填表|补填|录入|提交|核对|确认|可信|卡片|表单|打开|检查|"
    r"查询|查看|查一下|看看|一下|根据|依据|按照|基于|使用|利用|以及|并且|然后|一份|一条|"
    r"麻烦|帮忙|暂时|仅需|只要|只需|直接|系统|[请帮为我把给在的让将用按做并及与和从先再暂仅只需看成卡写填出到转]|"
    r"[,.。!、:;+()]+",
    re.IGNORECASE,
)
_PROJECT = re.compile(r"项目(?:名称|编码)?\s*[:=为是]\s*([^,。;!?\n]+)")
_HOURS = re.compile(r"(?:工时[:=为是]?([0-9]{1,2}(?:\.[05])?)(?:小时)?|([0-9]{1,2}(?:\.[05])?)小时)")


class WorkLogRequestError(SelectionError):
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


def proposal_request(message, *, today):
    """Parse colloquial wording without filling in any fields from a model."""
    text = unicodedata.normalize("NFKC", message).strip()
    if re.search(r"[0-9]\s+[0-9]", text):
        raise WorkLogRequestError("请核对工作日志日期和工时，不要拆分数字。")
    # Keep the complete project value outside the wording normalization.
    text = re.sub(r"项目(?:选(?:择)?\s*|\s+(?=[^:=为是\s]))", "项目:", text)
    project = _PROJECT.search(text)
    body = text[:project.start()] if project else text
    body = re.sub(r"\s+", "", body)
    body = re.sub(r"(?:不要|不用|不必|不|别)(?:建卡|开卡|生成填写卡|打开填写卡)", "只看草稿", body)
    body = re.sub(r"只在对话里|仅在对话里", "只", body)
    body = re.sub(r"整一下|整成|整理下", "整理", body)
    body = re.sub(r"还有", "和", body)
    body = re.sub(r"就(?:行|好|可以)[。.!]?$", "", body)
    body = re.sub(r"记成(?=[0-9.小时]*(?:工作)?日志卡)", "填成", body)
    # "记成…日志卡片" and "整理…草稿" are explicit even without the word 工作.
    if not re.search(r"日志|草稿|预览", body):
        raise WorkLogRequestError("请明确要预览草稿还是打开工作日志填写卡。")
    body = re.sub(r"(?<!工作)日志", "工作日志", body)
    if "日志" not in body:
        body += "工作日志"
    result = parse(body + (text[project.start():] if project else ""), today=today)
    if not result:
        raise WorkLogRequestError("请明确要预览草稿还是打开工作日志填写卡。")
    return result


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
        or ("重新预览" in text and (profile == "fill" or fill))
        or (profile == "fill" and not fill and re.search("草稿|预览", text))
        or (fill and profile == "preview")
        or (not profile and not fill and not re.search("草稿|预览|生成|起草|撰写|整理|写|汇总", text))
    ):
        raise WorkLogRequestError("请明确选择仅预览草稿或打开工作日志填写卡，提交仍须独立授权。")
    return {
        "profile": profile or ("fill" if fill else "preview"),
        "collections": collections,
        "log_date": day,
        **({"refresh": True} if "重新预览" in text else {}),
        **arguments,
    }


def proposal_message(request, *, today):
    """Round-trip only verified user fields through the ordinary plan parser."""
    sources = "和".join({"done": "已办", "sent": "已发"}[key] for key in request["collections"])
    message = f"把我在 {request['log_date']} 的 OA {sources}"
    if request["profile"] == "fill":
        duration = f"{request['hours']:g} 小时" if "hours" in request else ""
        message += f"填成{duration}工作日志"
        if "project" in request:
            message += f"，项目：{request['project']}"
    else:
        message += "重新预览工作日志草稿" if request.get("refresh") else "整理成工作日志，只看草稿"
    if parse(message, request["profile"], today=today) != request:
        raise WorkLogRequestError("无法核实工作日志的来源和填写内容，请重新说明。")
    return message


def proposal_for(request):
    if "proposal" in request:  # Already compiled native graph, including its original bindings.
        return request["proposal"]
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
                "sources": {
                    "mode": "many",
                    "items": [{"step": key, "pointer": ""} for key in sources],
                }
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
    from . import skill_continuity

    with service.skills._connect() as db:
        db.execute("BEGIN")
        current = service.skills.for_task(subject, task_id, db)
        _require(current and current["skill_id"] == "oa-work-log" and current["profile"] in {"preview", "fill"})
        reviewed = service.skills.registry.get("oa-work-log")
        _require(
            reviewed["manifest"]["executionMode"] == "durable_plan"
            and reviewed==service.skills.current("oa-work-log",db)
            and skill_continuity.compatible(service.skills,db,current,"resume")
        )
        service.validate_skill_task(subject, task_id, connection=db)
    return current


def start(
    service,
    subject,
    task,
    binding,
    message,
    *,
    still_active,
    token,
    lease_version,
    today=None,
    request=None,
):
    """Prepare once. Return the private central response only to the task dispatcher."""
    _require(still_active())
    task_id = task["task_id"]
    current = _binding(service, subject, task_id)
    _require(current["binding_id"] == binding["binding_id"] and task["user_subject"] == subject)
    if today is None:
        today = datetime.fromisoformat(task["created_at"]).astimezone(ZoneInfo("Asia/Shanghai")).date()
    if request is None:
        request = parse(message, current["profile"], today=today)
    _require(request["profile"] == current["profile"])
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
    return public_decision(service, subject, task_id)["reply"]


def card_deadline(card):
    """Use the original interaction deadline. No new presentation or TTL."""
    if not card.get("expiresAt") or card.get("action") not in ("open", "submit"):
        return ""
    try:
        deadline = datetime.fromisoformat(card["expiresAt"])
        if deadline.tzinfo is None:
            return ""
        local = deadline.astimezone(ZoneInfo("Asia/Shanghai"))
    except (TypeError, ValueError, OverflowError):
        return ""
    return f" 本次操作截止北京时间 {local:%Y-%m-%d %H:%M:%S}。"


def public_decision(service, subject, task_id):
    """Report only facts attested by this task. The private draft belongs on the task detail."""
    binding = _binding(service, subject, task_id)
    service.require_task_result_access(user_subject=subject, task_id=task_id)
    with service.tasks._connect() as db:
        db.execute("BEGIN")
        rows = db.execute(
            "SELECT plan_id FROM task_plans WHERE parent_task_id=? AND user_subject=?",
            (task_id, subject),
        ).fetchall()
        _require(len(rows) == 1)
        plan = service.task_plans.get(rows[0]["plan_id"], user_subject=subject, connection=db)
    empty = empty_work_log_outcome(plan)
    if empty and empty["profile"] == binding["profile"]:
        return direct(empty["message"], "decline" if binding["profile"] == "fill" else "continue", "worklog_empty")
    if plan["effect_outcome"] == "source_incomplete" and not plan.get("commit_operation_id"):
        return direct("OA 来源不完整，已停止准备工作日志，未提交。", "decline", "worklog_source_incomplete")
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
                return direct("工作日志已提交，中央已回读核验。", "continue", "worklog_verified")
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
                return direct("OA 来源不完整，原任务中的工作日志草稿仅供参考。未提交。", "decline", "worklog_source_incomplete")
            included, total = result.get("included_count"), result.get("source_count")
            summary = ""
            if type(included) is int and type(total) is int and 0 < included <= total:
                summary = f"从 {total} 条 OA 记录中选入 {included} 条。"
            return direct(
                "工作日志草稿已生成。" + summary + "请在工作台原任务中核对正文，选择“核对当天已有日志”可只读对照原日期。未提交。",
                "continue", "worklog_preview",
            )
    if plan["state"] == "waiting_user":
        return direct("工作日志正在等待本人操作。", "continue", "worklog_waiting")
    if plan["state"] == "outcome_unknown" or plan.get("commit_operation_id"):
        return direct("工作日志提交结果尚未核实，请核对原任务，勿重复提交。", "lookup", "task_outcome_unknown")
    return direct("工作日志尚未核实完成，请查看原任务状态。", "decline", "worklog_unverified")


def _source_evidence(service, subject, step):
    from .task_plans import json_hash

    op = service.operations.get(step["operation_id"])
    _require(
        op["user_subject"] == subject
        and op["status"] == step["state"] == "succeeded"
        and step["output_hash"] == json_hash(op["result"])
    )
    return op["result"]


def log_signature(day, collections, hours, project, reads, selection=None):
    """Keep single-day identity compatible while distinguishing different source sets."""
    from .conversations import digest

    values = [day, collections, hours, project]
    windows = [(args.get("start_date"), args.get("end_date"), args.get("keyword") or "") for args in reads]
    if any(window != (day, day, "") for window in windows):
        values.append(windows)
    if selection:
        values.append(sorted(selection["ids"]))
    return digest(*values)


def _checked_rows(result, collection, window):
    coverage = result["coverage"]
    _require(
        result["collection"] == collection
        and coverage["status"] == "complete"
        and coverage["queryApplied"] is True
        and coverage["hasMore"] is False
        and coverage["dateBasis"] == ("processed_at" if collection == "done" else "initiated_at")
        and coverage["requestedRange"] == window
        and coverage["matchedCount"] == len(result["items"])
        and isinstance(result["items"], list)
    )
    # Observation times and scan counters naturally change between reads.
    return result["items"]


def refresh_fields(service, subject, task, submission, *, hours=None):
    """Recheck the original, bounded read set. Never start a second plan or write step."""
    from copy import deepcopy
    import json

    from .business_draft_profiles import profile_for_source

    tid, day = task["task_id"], task["log_date"]
    _require(task["subject"] == submission["user_subject"] == subject and task["kind"] == "fill")
    _require(
        submission["capability_name"] == _PREPARE and profile_for_source(submission).view_kind == "work_log"
    )
    _require(_binding(service, subject, tid)["binding_id"] == task["binding"])
    plan = service.task_plans.get_for_task(parent_task_id=tid, user_subject=subject)
    schema = deepcopy(submission["form_schema"])
    fields = {field["name"]: field for field in schema["fields"]}
    context = schema["_agentbridge_business_draft_context"]
    _require(
        plan
        and not plan["commit_operation_id"]
        and context["taskId"] == tid
        and context["plan"] == {"planId": plan["plan_id"], "revision": plan["revision"],
                                 "stepKey": plan["steps"][-1]["step_key"]}
        and fields["log_date"]["value"] == day
    )
    reads, (merge, draft, write) = plan["steps"][:-3], plan["steps"][-3:]
    _require(
        reads and len({s["capability_name"] for s in reads}) == len(reads)
        and merge["transform_name"] == "merge_work_items.v1"
        and draft["transform_name"] == "work_items_to_log_draft.v2"
        and write["capability_name"] == _PREPARE
        and write["operation_id"] == submission["create_operation_id"]
        and (
            write["interaction_id"] == task["current_interaction_id"]
            or (
                write["interaction_id"] is None
                and write["state"] == plan["state"] == "failed"
                and write["error_code"] == plan["terminal_reason"] == "INTERACTION_EXPIRED"
            )
        )
        and _source_evidence(service, subject, draft)["draft"] == fields["content"]["value"]
        and not _source_evidence(service, subject, merge)["source_incomplete"]
    )
    if hours is not None:
        _require(type(hours) in (int, float) and 0.5 <= hours <= 16 and hours * 2 == int(hours * 2))
        fields["hours"]["value"] = float(hours)
    with service.tasks._connect() as db:
        original = dict(db.execute("SELECT step_key,arguments_json FROM task_plan_steps WHERE plan_id=?", (plan["plan_id"],)))
    selection = json.loads(original[draft["step_key"]]).get("confirmedSelection")
    selected = {key.split(":", 1)[1] for key in selection["ids"]} if selection else None
    for step in reads:
        capability = step["capability_name"]
        _require(capability in {"oa.workflow.done.list", "oa.workflow.sent.list"})
        collection = capability.split(".")[2]
        arguments = json.loads(original[step["step_key"]])
        window = {"start": arguments.get("start_date"), "end": arguments.get("end_date")}
        _require(window == plan["temporal_context"]["absoluteRange"])
        previous = _checked_rows(_source_evidence(service, subject, step), collection, window)
        service.validate_skill_task(subject, tid, capability=capability)
        # Separate read operations must not overwrite a pending task's interaction.
        result = service.invoke(
            user_subject=subject,
            capability_name=capability,
            arguments=arguments,
            host_type="task_plan",
            host_run_id=plan["plan_id"],
        )
        _require(result["status"] == "succeeded")
        now = _checked_rows(result["result"], collection, window)
        if selected:
            # A re-sort or unrelated addition cannot widen or invalidate the original selection.
            def picked(rows):
                return sorted((r for r in rows if r.get("affair_id") in selected), key=lambda r: r["affair_id"])
            now, previous = picked(now), picked(previous)
        if now != previous:
            raise WorkLogRequestError("OA 来源已变化，未换卡。请核对原任务和最新材料。", outcome="reselect", reason="worklog_source_changed")
    return schema


def check_refresh(db, task):
    from .work_log_guard import conflict

    prior = conflict(db, task["subject"], task["log_date"], endpoint=task["endpoint"], exclude=task["task_id"])
    if prior:
        raise WorkLogRequestError(
            prior.message, outcome="lookup" if prior.unknown else "decline",
            reason="task_outcome_unknown" if prior.unknown else "worklog_duplicate",
        )


def apply_refresh(db, task, submission, form_schema, *, hours=None):
    """Move only the duplicate-request guard. The original plan and evidence stay immutable."""
    import json

    context = submission["form_schema"]["_agentbridge_business_draft_context"]
    tid, subject, day = task["task_id"], task["subject"], task["log_date"]
    _require(form_schema["_agentbridge_business_draft_context"] == context)
    plan_id = context["plan"]["planId"]
    rows = db.execute(
        """SELECT s.step_key, s.arguments_json, s.capability_name FROM task_plan_steps s JOIN task_plans p USING(plan_id)
        WHERE p.parent_task_id=? AND p.user_subject=? AND p.plan_id=? AND p.revision=?
        AND p.commit_operation_id IS NULL ORDER BY s.ordinal""",
        (tid, subject, plan_id, context["plan"]["revision"]),
    ).fetchall()
    _require(rows and rows[-1][0] == context["plan"]["stepKey"] and rows[-1][2] == _PREPARE)
    arguments = json.loads(rows[-1][1])
    _require(arguments["log_date"] == day)
    signature = task["request_hash"]
    if hours is not None:
        signature = log_signature(day, [s[2].split(".")[2] for s in rows[:-3]], float(hours),
                                  arguments.get("project"), [json.loads(s[1]) for s in rows[:-3]],
                                  json.loads(rows[-2][1]).get("confirmedSelection"))
    check_refresh(db, task)
    conflict = db.execute(
        """SELECT 1 FROM conversation_business_tasks b JOIN agent_tasks t ON t.task_id=b.task_id
        WHERE b.subject=? AND b.kind='fill' AND b.log_date=? AND b.task_id<>?
        AND b.request_hash=? AND t.status NOT IN ('failed','expired','canceled','superseded') LIMIT 1""",
        (subject, day, tid, signature),
    ).fetchone()
    if conflict:
        raise WorkLogRequestError("同日已有相同日志或结果待核实。未换卡，请先核对已有任务。", outcome="decline", reason="worklog_duplicate")
    _require(
        db.execute(
            """UPDATE conversation_business_tasks SET request_hash=?
        WHERE subject=? AND task_id=? AND request_hash=? AND conversation=? AND epoch=?""",
            (
                signature,
                subject,
                tid,
                task["request_hash"],
                task["conversation"],
                task["epoch"],
            ),
        ).rowcount
        == 1
    )
