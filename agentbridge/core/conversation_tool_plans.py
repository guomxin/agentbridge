"""Shared entry to the central planning compiler and the owning user's durable plans."""
from datetime import datetime, timezone
import json
import re
from copy import deepcopy
from uuid import uuid4

from pydantic import TypeAdapter, ValidationError

from .chat_mirror import public_mirror_text
from . import conversation_tool_plan_log as log
from .conversation_tool_catalog import _tool, digest
from .conversation_tool_oa import pin as oa_pin
from .conversation_worklog import _authority as plan_authority
from .planning_catalog import discover_planning_catalog, filter_planning_examples
from .planning_policy import compile_temporal_constraints
from .store_transactions import store_transaction
from .task_plan_validation import (TaskPlanConstraintsInput, TaskPlanStepInput, TaskPlanTemporalConstraintInput,
                                   serialize_task_plan_steps)
from .task_plans import ACTIVE_PLAN_STATES, TaskPlanNotFound


_PREFIX = "agentbridge_task_plan_"
CATALOG, GET, CANCEL, PREPARE = KEYS = tuple(_PREFIX + k for k in ("catalog", "get", "cancel", "prepare"))
PREVIEW = _PREFIX + "preview"
SELECTED_PREVIEW = _PREFIX + "selection_preview"
SELECTED_PREPARE = _PREFIX + "selection_prepare"
SINGLE_ONLY = {CANCEL, PREPARE, SELECTED_PREPARE}


def topic(message):
    return bool(re.search(r"任务计划|持久计划|编排(?:计划|动作|能力)|计划(?:编号|目录|状态|进度|详情)"
                          r"|计划[\s:：]*[a-z0-9_-]{16,128}(?![a-z0-9_-])|plan[_ -]?id", message, re.I))


_HISTORY = "oa.workflow.history.query"
_ID = dict(type="string", minLength=16, maxLength=128)
_V1 = "agentbridge.task-plan.proposal.v1"
_VERSION = "agentbridge.task-plan.proposal.v2"
_REV = dict(type="string", pattern=r"^sha256:[0-9a-f]{64}$")
_PREVIEW_REV = dict(type="string", pattern=r"^(?:ref:[0-9a-f]{12}|sha256:[0-9a-f]{64})$",
                    description="预览请复制本轮目录的 previewRevision，例如 ref: 后跟 12 位十六进制。也兼容完整 catalogRevision。")
_GRAPH = ("steps 为 2–12 步。按目录 prepareInputGuide.stepsExamples 选择或组合来源与终点，"
          "单个只读来源也要有转换，保留 dependsOn 和 bindings，pointer 为空字符串表示整个输出。")
_TIME = ("默认 v2，省略 schema_version。单窗必传 constraints.temporal，多窗改传 windows，每项含 temporal。"
         "日期用 YYYY-MM-DD，按上海日期含边界。"
         "kind=until 只给 end，不填 start，since 只给 start，absolute_range 给 start 和 end。"
         "date_basis 用 processed_at（处理）或 initiated_at（发起），不在步骤重复填日期。")


class PlanWindowInput(TaskPlanConstraintsInput):
    """A window supplied to the native compiler must have an explicit time constraint."""
    temporal: TaskPlanTemporalConstraintInput


_STEPS = TypeAdapter(list[TaskPlanStepInput])
_STEP_SCHEMA = _STEPS.json_schema()
_CONSTRAINTS = PlanWindowInput.model_json_schema()
_DEFS = {**_STEP_SCHEMA.pop("$defs"), **_CONSTRAINTS.pop("$defs")}
_TOOLS = {t["name"]: t for t in (
    _tool(SELECTED_PREVIEW, "核对本人从工作台带入统一会话的原勾选及草稿。保持原顺序，不重查、不建卡。"
          "用户明确要填时用 selection_prepare 继续，无需再选。"),
    _tool(SELECTED_PREPARE, "仅在本人要填写时，用 selection_preview 的 selectionRef 打开原勾选核对卡。"
          "只在本人指定时传填报日 log_date、工时 hours、项目 project。不会提交。",
          ["selectionRef"], selectionRef=dict(type="string", pattern="^[a-f0-9]{32}$"),
          log_date=dict(type="string", pattern="^[0-9]{4}-[0-9]{2}-[0-9]{2}$"),
          hours=dict(type="number", minimum=0.5, maximum=16, multipleOf=0.5),
          project=dict(type="string", minLength=1, maxLength=255)),
    _tool(CATALOG, "用 {} 一次取得有权目录、预览用 previewRevision、完整 catalogRevision 及 prepareInputGuide.stepsExamples。"
          "常规计划按范式直接预览，无需逐个读详情。续页用 nextCursor。额外参数才按需查 "
          "view=detail、kind、name、section=input/output/planning，expected_revision 沿用目录版本。",
          view=dict(type="string", enum=["summary", "detail"]),
          kind=dict(type="string", enum=["capability", "transform"]),
          section=dict(type="string", enum=["all", "input", "output", "planning"]),
          system=dict(type="string", maxLength=64), cursor=dict(type="string", maxLength=2048), expected_revision=_REV),
    _tool(GET, "按本人 plan_id 查进度，或用 view=report、draft 读取原报告或原始草稿。"
          "续页沿用 result_version 和 nextOffset，不重启或回源。", ["plan_id"], plan_id=_ID,
          view=dict(type="string", enum=["status", "report", "draft"]),
          offset=dict(type="integer", minimum=0, maximum=10000),
          result_version=dict(type="string", pattern="^[a-f0-9]{64}$")),
    _tool(CANCEL, "只按本人明确指令取消指定计划。仅阻止后续步骤，不能撤回已发生的业务。",
          ["plan_id"], plan_id=_ID),
    _tool(PREPARE, "按目录合同、步骤依赖和时间范围提议持久计划，确认后才启动。"
          "默认 v2 传 constraints.temporal，rolling_days 按受理日含当天。"
          "v1 使用显式日期。OA 统计区间与日志填写日 log_date 分开指定。末步仅可准备核对卡，禁止提交。", ["goal", "steps", "expected_revision"],
          goal=dict(type="string", minLength=1, maxLength=500), expected_revision=_REV,
          steps={**_STEP_SCHEMA, "minItems": 2, "maxItems": 12, "description": _GRAPH},
          schema_version=dict(type="string", enum=[_V1, _VERSION]),
          constraints={**_CONSTRAINTS, "description": _TIME}),
)}
_TOOLS[CATALOG]["parameters"]["properties"]["name"] = dict(type="string", maxLength=160)
_TOOLS[PREPARE]["parameters"]["$defs"] = _DEFS


_TOOLS[PREVIEW] = {**_TOOLS[PREPARE], "name": PREVIEW, "description":
    "只编译，不启动、不查业务、不建卡。先用 agentbridge_task_plan_catalog({})，"
    "将 result.previewRevision 原样传 expected_revision。直接复制所需 stepsExamples 中的一组到 steps，"
    "填写 goal 和 constraints.temporal。默认 v2 省略 schema_version。"
    "多个独立时间窗传 windows 代替 constraints。以 result.compiled 判断通过，"
    "核对 dateRange（start=null 无起始日）和各步 dateBasis，不能凭 status 判断。"
    "启动须本人确认，仅读取并标已读无需额外确认。",
    "parameters": deepcopy(_TOOLS[PREPARE]["parameters"])}
_TOOLS[PREVIEW]["parameters"]["properties"]["expected_revision"] = _PREVIEW_REV
_TOOLS[PREVIEW]["parameters"]["properties"]["windows"] = dict(
    type="array", minItems=1, maxItems=12, items=_CONSTRAINTS)


_SINGLE = deepcopy(_TOOLS[PREPARE])
_TOOLS[PREPARE]["parameters"]["properties"].update(
    windows=_TOOLS[PREVIEW]["parameters"]["properties"]["windows"],
    previewRef=dict(type="string", pattern=r"^[a-f0-9]{64}$"))
_TOOLS[PREPARE]["description"] += "多个只读时窗先 preview，再原样传 windows、同一方案和 previewRef，逐窗展示范围。"


def _identity(service, subject, credential, scopes=()):
    identity = service._task_plan_authority_resolver(credential, set(scopes))
    if (not identity or identity["user_subject"] != subject or identity["token_id"] != credential
            or set(scopes) - set(identity["scopes"])):
        raise PermissionError
    return identity


def definitions(service, subject, credential, route):
    if route.get("plans") is not True:
        return []
    identity = _identity(service, subject, credential)
    result = [_TOOLS[CATALOG], _TOOLS[GET]]
    if route.get("autonomy") and route.get("oa") and "oa:read" in identity["scopes"]:
        result.append(_TOOLS[PREVIEW])
        if route.get("taihua") and log.can_read_selection(service, subject, credential):
            result.append(_TOOLS[SELECTED_PREVIEW])
            if route.get("planManage") and log.permitted(service, subject, credential, route):
                result.append(_TOOLS[SELECTED_PREPARE])
    if route.get("planManage") is True:
        result.append(_TOOLS[CANCEL])
        if route.get("oa") is True and "oa:read" in identity["scopes"]:
            result.append(_TOOLS[PREPARE] if route.get("autonomy") else _SINGLE)
    return result


def pin(service, subject, credential, route):
    identity = _identity(service, subject, credential)
    grant = service.user_grants.get(subject) or {}
    return digest([subject, "plans", grant.get("revision"), sorted(identity["scopes"]),
                   oa_pin(service, subject, credential, {"oa": True})])


def _catalog(service, subject, credential, route):
    identity = _identity(service, subject, credential)
    catalog = service.planning_catalog(user_subject=subject, granted_scopes=identity["scopes"])
    terminal = log.permitted(service, subject, credential, route)
    catalog["capabilities"] = [c for c in catalog["capabilities"]
                               if (route.get("oa") is True and c["system"] == "oa"
                                   and c["planningRole"] == "business_source"
                                   and c["effect"] == "read" and not c["mayRequireTrustedInteraction"])
                               or (terminal and c["name"] == log.forms.LOG and c["mayRequireTrustedInteraction"]
                                   and c["planningRole"] == "write_sink")]
    catalog["transforms"] = [t for t in catalog["transforms"]
                             if catalog["capabilities"] and t["deterministic"] and not t["networkAccess"]]
    for transform in catalog["transforms"]:
        if transform.get("readOnlyTerminal"):
            transform["allowedSourceCapabilities"] = [c["name"] for c in catalog["capabilities"]
                                                       if c["name"] in transform["allowedSourceCapabilities"]]
            transform["description"] += "读取可能标为已读。启动持久计划仍需本人确认。"
    filter_planning_examples(catalog)
    return catalog


def _native_summary(catalog, page):
    """Expose copyable binding shapes for this authorized page within a native result."""
    entries = {e["name"]: e for e in page["entries"]}
    examples = []
    for entry in entries.values():
        # Keep the full contracts in detail. A split summary would hide the guide.
        for field in ("description", "descriptionComplete"):
            entry.pop(field, None)
    for cap in catalog["capabilities"]:
        name = cap["name"]
        if name not in entries:
            continue
        source = cap["planningDescriptor"].get("sourceContract", {})
        step = dict(stepKey="read", kind="capability", capabilityName=name)
        if name == _HISTORY:
            entries[name]["supportedDateBasesByCollection"] = source["supportedDateBasesByCollection"]
            terminal = "oa_history_report.v1"
            if name not in entries.get(terminal, {}).get("allowedSourceCapabilities", []):
                continue
            step["arguments"] = {"collection": "done"}
            bindings = dict(report=dict(mode="single", step="read", pointer=""))
        elif name in ("oa.workflow.done.list", "oa.workflow.sent.list"):
            entries[name]["dateBasis"] = source["dateBasis"]
            terminal = "merge_work_items.v1"
            if terminal not in entries:
                continue
            bindings = dict(sources=dict(mode="many", items=[dict(step="read", pointer="")]))
        else:
            continue
        examples.append([step, dict(stepKey="summary", kind="transform", transformName=terminal,
                                    dependsOn=["read"], bindings=bindings)])
    page["prepareInputGuide"] = dict(
        requiredFields=_TOOLS[PREVIEW]["parameters"]["required"], stepsExamples=examples,
        v2RequireOneOf=["constraints.temporal", "windows[].temporal"],
        untilExample=dict(constraints=dict(temporal=dict(kind="until", end="YYYY-MM-DD", date_basis="processed_at"))),
        rules=[_TIME, "按目标选择整组步骤。done 已办，sent 已发。多来源同步修改依赖及绑定，many 最多 8 项。"
               "禁止由不完整来源派生写入。"])
    page["instructions"] = ("expected_revision 预览用 previewRevision，准备和详情用完整 catalogRevision。"
                            "翻页用 nextCursor 保持 system/kind。")


def _preview_args(private, args):
    """Resolve an explicit turn-local reference only. The compiler still compares the full revision."""
    seen = private.get("planCatalog")
    if seen and args["expected_revision"] == seen["ref"]:
        return dict(args, expected_revision=seen["revision"])
    return args


_CATALOG_HINT = ("摘要只需 {}。详情传 view=detail、kind=capability 或 transform、name 和 "
                 "section=input/output/planning，不带 system 或 cursor。expected_revision 须原样复制 catalogRevision。")


def invalid_input(key, args, private):
    """Only return known field names and a previously issued public revision. Never repair the request."""
    spec = _TOOLS[key]["parameters"]
    fields = spec["properties"]
    missing = sorted(set(spec["required"]) - args.keys())
    if missing or "expected_revision" in args and not _valid_string(fields["expected_revision"], args["expected_revision"]):
        names = missing or ["expected_revision"]
        text = "请补全 " + "、".join(names) + "。" if missing else ""
        if "expected_revision" in names:
            seen = private.get("planCatalog")
            if key == PREVIEW:
                text += "预览原样复制本轮目录的 previewRevision，或完整 catalogRevision。"
                if seen:
                    text += "本轮可直接传 expected_revision=" + seen["ref"] + "。"
            else:
                text += "详情原样复制目录的 catalogRevision，含 sha256: 前缀和 64 位小写十六进制串。"
                if seen:
                    text += "本轮上次取得的 expected_revision 为 " + seen["revision"] + "。"
        return "missing_fields" if missing else "revision_format", names, text
    if args.keys() - fields.keys():
        return "unknown_field", [], "移除未定义的顶层字段，仅可使用 " + "、".join(fields) + "。"
    if key == CATALOG:
        return "catalog_schema", [k for k, v in args.items() if not _valid_string(fields[k], v)], _CATALOG_HINT
    if not _valid_string(fields["goal"], args["goal"]):
        return "goal_format", ["goal"], "用 goal 说明计划目标，1–500 字。"
    if "schema_version" in args and args["schema_version"] not in fields["schema_version"]["enum"]:
        return "version_format", ["schema_version"], "省略 schema_version 即为 v2，显式版本须填完整标识。"
    if not isinstance(args["steps"], list) or not 2 <= len(args["steps"]) <= 12:
        return "step_schema", ["steps"], _GRAPH
    try:
        _STEPS.validate_python(args["steps"], strict=True)
    except ValidationError as error:
        first = error.errors(include_input=False, include_context=False, include_url=False)[0]["loc"]
        prefix = f"检查 steps[{first[0]}]。" if first and isinstance(first[0], int) else ""
        return "step_schema", ["steps"], prefix + _GRAPH + "每步用 stepKey 和 kind，另填 capabilityName 或 transformName。"
    names = [k for k in ("constraints", "windows") if k in args]
    if args.get("schema_version") == _V1:
        return "temporal_schema", names, "v1 仅在步骤中按合同传显式日期，不传 constraints 或 windows。"
    return "temporal_schema", names or ["constraints", "windows"], _TIME + "不能同时传 constraints 和 windows。"


def _valid_string(rule, value):
    return (isinstance(value, str) and public_mirror_text(value) == value
            and rule.get("minLength", 1) <= len(value) <= rule.get("maxLength", 256)
            and ("enum" not in rule or value in rule["enum"])
            and ("pattern" not in rule or re.fullmatch(rule["pattern"], value) is not None))


def validate(key, args):
    if key not in _TOOLS:
        raise PermissionError
    spec = _TOOLS[key]["parameters"]
    if (not isinstance(args, dict) or set(args) - spec["properties"].keys()
            or not set(spec["required"]).issubset(args)):
        raise ValueError
    for field, value in args.items():
        if field in ("steps", "constraints", "windows"):
            continue
        rule = spec["properties"][field]
        if key == SELECTED_PREPARE and field == "hours":
            if type(value) not in (int, float) or not 0.5 <= value <= 16 or value * 2 != int(value * 2):
                raise ValueError
            continue
        if key == GET and field == "offset":
            if type(value) is not int or not rule["minimum"] <= value <= rule["maximum"]:
                raise ValueError
            continue
        if not _valid_string(rule, value):
            raise ValueError
    if key in (GET, CANCEL) and not re.fullmatch("[a-zA-Z0-9_-]{16,128}", args["plan_id"]):
        raise ValueError
    if key == GET:
        if args.get("view", "status") == "status" and {"offset", "result_version"} & args.keys():
            raise ValueError
        if args.get("offset") and "result_version" not in args:
            raise ValueError
    if key in (PREPARE, PREVIEW):
        if not isinstance(args["steps"], list) or not 2 <= len(args["steps"]) <= 12:
            raise ValueError
        _STEPS.validate_python(args["steps"], strict=True)
        if key == PREPARE and ("windows" in args) != ("previewRef" in args):
            raise ValueError
        if "windows" in args:
            windows = args["windows"]
            if ("constraints" in args or args.get("schema_version") == _V1
                    or not isinstance(windows, list) or not 1 <= len(windows) <= 12):
                raise ValueError
            for window in windows:
                PlanWindowInput.model_validate(window, strict=True)
        elif args.get("schema_version") == _V1:
            if "constraints" in args:
                raise ValueError
        else:
            PlanWindowInput.model_validate(args.get("constraints"), strict=True)


def _window(row, args, constraints):
    """Pin dates for display, approval and execution, including across midnight."""
    steps = serialize_task_plan_steps(_STEPS.validate_python(args["steps"], strict=True))
    base = dict(schemaVersion=args.get("schema_version", _VERSION), goal=args["goal"], steps=steps)
    if constraints is None:
        return base, {}
    accepted = datetime.fromtimestamp(row["created"], timezone.utc).isoformat()
    proposal, context = compile_temporal_constraints(dict(base, constraints=constraints), accepted_at=accepted)
    if not context:
        raise ValueError
    dates = context["absoluteRange"]
    if dates["start"]:
        temporal = dict(kind="absolute_range", **dates)
    elif dates["end"]:
        temporal = dict(kind="until", end=dates["end"])
    else:
        temporal = dict(kind="all")
    if context["constraint"].get("date_basis"):
        temporal["date_basis"] = context["constraint"]["date_basis"]
    proposal["constraints"] = {"temporal": temporal}
    return proposal, context


def summary(row, args):
    windows = []
    for constraints in args.get("windows", [args.get("constraints")]):
        proposal, context = _window(row, args, constraints)
        windows.append(dict(范围=proposal.get("constraints", "按步骤中指定的日期"),
                            日期口径=context.get("stepDateBasis", {})))
    return dict(目标=args["goal"], 目录版本=args["expected_revision"], 步骤=args["steps"], 窗口=windows)


def _compile(service, owner, credential, row, state, key, args):
    """Use the runner's compiler for both preview and authorization, before starting any window."""
    preview = key == PREVIEW
    catalog = _catalog(service, owner, credential, state["route"])
    if discover_planning_catalog(catalog)["catalogRevision"] != args["expected_revision"]:
        if preview:
            return dict(started=False, compiled=False, reason="catalog_changed",
                        constraint="目录版本不符。用 {} 重新查目录，核对有权步骤后原样传 previewRevision。")
        raise ValueError
    if "windows" in args:
        if not state["route"].get("autonomy") or log.requested(args):
            raise ValueError
        if not preview:
            request = dict(args)
            ref = request.pop("previewRef")
            if (ref not in state["private"].get("planPreviews", [state["private"].get("planPreview")])
                    or ref != digest([owner, row["id"], request])):
                raise ValueError
    stages = []
    for step in args["steps"]:
        name = step.get("capabilityName") or step["transformName"]
        entries = catalog["capabilities" if "capabilityName" in step else "transforms"]
        if not any(e["name"] == name for e in entries):
            if preview:
                return dict(compiled=False, reason="unsupported_step", step=step["stepKey"], started=False,
                            constraint="用目录 entries 中完整 name 作为步骤名称，不用宿主工具名。")
            raise ValueError
        if "confirmedSelection" in step.get("arguments", {}) or "confirmedSelection" in step.get("bindings", {}):
            raise PermissionError
        effect = "prepare" if name == log.forms.LOG else "read" if "capabilityName" in step else "transform"
        stages.append(dict(step=step["stepKey"], dependsOn=step.get("dependsOn", []), effect=effect))
    results = []
    for constraints in args.get("windows", [args.get("constraints")]):
        try:
            proposal, context = _window(row, args, constraints)
            for step in proposal["steps"]:
                if name := step.get("capabilityName"):
                    service.user_grants.require_capability(owner, name, step.get("arguments", {}))
            scopes = service.task_plan_required_scopes(proposal)
            if log.requested(args):
                request = log.request(proposal, context, state)
                if request["proposal"] is not proposal:
                    # A legacy source-to-draft binding has been lifted to the
                    # checked bundle graph. Recompile it with the same grants.
                    scopes = service.task_plan_required_scopes(request["proposal"])
                    context = request["source_context"]
                _identity(service, owner, credential, scopes)
                if not preview:
                    return request
            else:
                identity = _identity(service, owner, credential, scopes)
        except ValueError as err:
            if not preview:
                raise
            code = getattr(err, "code", "invalid_plan")
            constraint = _GRAPH
            if code in ("invalid_plan", "PLAN_TEMPORAL_CONSTRAINT_REQUIRED"):
                constraint = "核对来源参数与支持的日期口径，不能自行替换口径。" + _TIME
            results.append(dict(compiled=False, started=False, reason=code, constraint=constraint))
            continue
        results.append(dict(compiled=True, started=False, steps=stages,
                            timeZone=context.get("timeZone"),
                            dateRange=context.get("absoluteRange"), dateBasis=context.get("stepDateBasis", {}),
                            requiresTrustedCard=log.requested(args),
                            requiresReadConsent=False,
                            **({"logDate": request["log_date"]} if log.requested(args) else {}))
                       if preview else (proposal, identity))
    if "windows" not in args:
        return results[0]
    if preview:
        return dict(started=False, independent=True, compiled=all(w["compiled"] for w in results),
                    windows=[dict(index=i, **w) for i, w in enumerate(results)])
    return results


def preflight(service, subject, credential, row, state, key, args):
    validate(key, args)
    if (row["subject"] != subject or state["route"].get("plans") is not True
            or state["route"].get("channel") != row["channel"] or state["route"].get("host") != state["binding"]["agentHost"]):
        raise PermissionError
    _identity(service, subject, credential)
    if key in SINGLE_ONLY and state["route"].get("planManage") is not True:
        raise PermissionError
    if key in (SELECTED_PREVIEW, SELECTED_PREPARE):
        if (state.get("analysisTools") or not all(state["route"].get(k) for k in ("oa", "taihua", "autonomy"))
                or not log.can_read_selection(service, subject, credential)
                or key == SELECTED_PREPARE and not log.permitted(service, subject, credential, state["route"])):
            raise PermissionError
        return
    if key in (PREVIEW, PREPARE):
        if not state["route"].get("oa") or (key == PREVIEW or "windows" in args) and not state["route"].get("autonomy"):
            raise PermissionError
        if key == PREVIEW:
            args = _preview_args(state["private"], args)
        return _compile(service, subject, credential, row, state, key, args)


def _start(service, host, row, proposal, identity, check_current, action_id):
    subject = row["subject"]
    key = "shared-plan:" + action_id
    check_current()
    with store_transaction(service.tasks) as db:
        endpoint = db.execute("""SELECT conversation_ref FROM client_endpoints WHERE endpoint_id=?
            AND user_subject=? AND state='active' AND agent_host=? AND client_type=?""",
            (row["endpoint"], subject, host["agentHost"], row["channel"])).fetchone()
        if not endpoint:
            raise PermissionError
        task, reused = service.tasks.ensure_task(
            user_subject=subject, agent_host=host["agentHost"], host_task_key=key, origin_endpoint_id=row["endpoint"],
            active_conversation_ref=endpoint[0], title="本人 OA 事项只读汇总", connection=db)
        if reused:
            raise PermissionError  # A lost reply must not advance or retry the previous plan.
        tid = task["task_id"]
        lease = service.host_contract.acquire_coordinator_lease(
            task_id=tid, user_subject=subject, host_instance_id=host["hostInstanceId"],
            agent_host=host["agentHost"], lease_seconds=600, connection=db)
    try:
        identity = plan_authority(service, subject, task, identity["token_id"], lease["version"], proposal)
        check_current()
        result = service.prepare_task_plan(
            user_subject=subject, task_id=tid, proposal=proposal, granted_scopes=identity["scopes"],
            authority_identity=identity, coordinator_lease_version=lease["version"], idempotency_key=key)
        return result["plan"]["planId"]
    except Exception:
        with store_transaction(service.tasks) as db:
            if db.execute("""SELECT 1 FROM agent_tasks WHERE task_id=? AND user_subject=? AND status='active'
                        AND NOT EXISTS (SELECT 1 FROM task_plans WHERE parent_task_id=?)
                        AND NOT EXISTS (SELECT 1 FROM task_operations WHERE task_id=?)
                        AND NOT EXISTS (SELECT 1 FROM task_interactions WHERE task_id=?)""",
                        (tid, subject, tid, tid, tid)).fetchone():
                service.tasks.fail_task(task_id=tid, user_subject=subject, error_code="SHARED_PLAN_NOT_CREATED",
                                        message="未能启动只读计划。", connection=db)
        raise


def _get(service, owner, credential, pid):
    plan = service.get_task_plan(user_subject=owner, plan_id=pid)["plan"]
    if plan["planId"] != pid:
        raise PermissionError
    for step in plan["steps"]:
        if step.get("capabilityName"):
            _identity(service, owner, credential, service.planning_required_scopes(step["capabilityName"]))
    return plan


def _status(plan):
    # Result projections, prompts, operation/interaction ids and raw downstream errors stay private.
    result = {key: plan[key] for key in ("planId", "revision", "state", "stepCounts", "createdAt", "updatedAt",
                                        "finishedAt", "effectOutcome", "terminalReason")}
    result["currentStepKey"] = plan.get("currentStepKey")
    temporal = plan.get("temporalContext")
    if temporal:
        result["temporalContext"] = {k: temporal[k] for k in ("timeZone", "absoluteRange", "stepDateBasis")
                                     if k in temporal}
    result["steps"] = [{k: step[k] for k in ("stepKey", "ordinal", "kind", "capabilityName", "transformName",
                                             "systemId", "effect", "state", "errorCode")} for step in plan["steps"]]
    projection = plan.get("resultProjection") or {}
    if projection.get("kind") == "oa_history_report":
        report = projection.get("result") or {}
        result["report"] = {k: report.get(k) for k in ("state", "collection", "source_complete", "total")}
        result["report"]["delivery_complete"] = False
    if (plan["state"] == "succeeded" and plan["effectOutcome"] == "preview_ready"
            and projection.get("kind") == "private_draft" and projection.get("visibility") == "user_private"):
        public = projection.get("result") or {}
        result["preview"] = {k: public[k] for k in ("included_count", "source_count") if type(public.get(k)) is int}
        result["preview"]["nextStep"] = "用 view=draft 核对原草稿，未提交。"
    return result


def history_source(state, key, args, result):
    if key == GET:
        plan = result["plan"]
        counts = "report" in plan or "preview" in plan or "savedResult" in plan
        if counts and {s["systemId"] for s in plan["steps"] if s["capabilityName"]} != {"oa"}:
            raise PermissionError
        steps = [[s["stepKey"], s["capabilityName"], s["transformName"]] for s in plan["steps"]]
        saved = dict(page=args, pageDigest=digest(plan["savedResult"])) if "savedResult" in plan else {}
        return dict(plan=plan["planId"], steps=steps, counts=counts, **saved)
    if key == CATALOG and result.get("view") in ("summary", "detail"):
        entries = result["entries"] if result["view"] == "summary" else [
            {**result["contract"], "kind": result["kind"]}]
    elif key == PREVIEW and result.get("compiled"):
        entries = [dict(kind=s["kind"], name=s.get("capabilityName") or s["transformName"]) for s in args["steps"]]
    else:
        raise PermissionError
    caps, transforms = set(), set()
    for entry in entries:
        if entry["kind"] == "capability":
            caps.add(entry["name"])
        elif entry["kind"] == "transform":
            transforms.add(entry["name"])
            caps.update(entry.get("allowedSourceCapabilities", []))
        else:
            raise PermissionError
    route = {k: state["route"].get(k, False) for k in ("autonomy", "plans", "trustedPrepare", "oa", "taihua")}
    return dict(capabilities=sorted(caps), transforms=sorted(transforms), route=route, log=log.forms.LOG in caps)


def history_authority(db, service, owner, token, key, source, required):
    from .conversation_history_catalog import capability

    _identity(service, owner, token)
    if key == GET:
        if "page" in source:
            from .conversation_plan_results import read_saved
            view = _get(service, owner, token, source["plan"])
            if digest(read_saved(service, owner, view, source["page"])) != source["pageDigest"]:
                raise PermissionError
        steps = db.execute("""SELECT step_key,capability_name,transform_name,arguments_json,plan_hash
            FROM task_plan_steps JOIN task_plans USING(plan_id)
            WHERE plan_id=? AND user_subject=? ORDER BY ordinal""", (source["plan"], owner)).fetchall()
        if not steps or [list(s[:3]) for s in steps] != source["steps"]:
            raise PermissionError
        for _, name, _, args, _ in steps:
            if name:
                _identity(service, owner, token, service.planning_required_scopes(name))
                capability(service, owner, name, json.loads(args), required)
        return [digest([list(s) for s in steps])]
    if key not in (CATALOG, PREVIEW):
        raise PermissionError
    current = _catalog(service, owner, token, source["route"])
    caps = {c["name"]: c for c in current["capabilities"]}
    transforms = {t["name"]: t for t in current["transforms"]}
    if key == PREVIEW:
        _identity(service, owner, token, {"oa:read"})
    evidence = []
    for name in source["capabilities"]:
        capability(service, owner, name, {}, required)
        evidence.append(caps[name]["version"])
    if source["log"]:
        capability(service, owner, log.forms.commit_for(log.forms.LOG), {}, required)
        evidence.append(service.skills.available_item(owner, "oa-work-log", "fill")["content_hash"])
    for name in source["transforms"]:
        evidence.append(transforms[name]["version"])
    if source["transforms"] and not source["capabilities"]:
        # Generic transforms are visible only alongside an eligible source.
        from .user_grants import CAPABILITY_PERMISSIONS
        required.add("any:" + "|".join(sorted({CAPABILITY_PERMISSIONS[c] for c in caps})))
    return evidence


def execute(service, host, credential, row, state, key, args, call_id, *, check_current):
    owner = row["subject"]
    if state["binding"] != {k: host[k] for k in state["binding"]}:
        raise PermissionError
    validated = preflight(service, owner, credential, row, state, key, args)
    if key in (SELECTED_PREVIEW, SELECTED_PREPARE):
        return log.selected(service, host, credential, row, state, args, check_current)
    if key in SINGLE_ONLY and not state.get("confirmed"):
        raise PermissionError
    private = state["private"]
    if key == PREVIEW:
        if "windows" in args and validated["compiled"] and state["route"].get("planManage"):
            validated["previewRef"] = digest([owner, row["id"], _preview_args(private, args)])
            previous = private.setdefault("planPreviews", [])
            if validated["previewRef"] not in previous:
                previous.append(validated["previewRef"])
                del previous[:-12]
        return dict(status="succeeded", result=validated)
    if key == CATALOG:
        catalog = _catalog(service, owner, credential, state["route"])
        result = discover_planning_catalog(catalog, **args)
        if result.get("view") == "summary":
            _native_summary(catalog, result)
            # Repeated reads of the same catalog must not create new apparent progress.
            if private.get("planCatalog", {}).get("revision") != result["catalogRevision"]:
                private["planCatalog"] = dict(revision=result["catalogRevision"], ref="ref:" + uuid4().hex[:12])
            result["previewRevision"] = private["planCatalog"]["ref"]
        elif result.get("error", {}).get("code") == "PLANNING_CATALOG_INVALID_QUERY":
            result["error"]["message"] = _CATALOG_HINT
        return {"status": "succeeded", "result": result}
    try:
        if key == PREPARE:
            if (service.sessions.find(user_subject=owner, system_id="oa") or {}).get("state") != "active":
                return {"status": "login_required", "nextStep": "登录 OA"}
            if log.requested(args):
                check_current()
                return log.start(service, host, credential, row, state, validated)
            if "windows" in args:
                plans = []
                for index, pair in enumerate(validated):
                    pid = None
                    try:
                        pid = _start(service, host, row, *pair, check_current, state["actionId"] + f":{index}")
                        plans.append(_status(_get(service, owner, credential, pid)))
                    except Exception:
                        # No retries: an accepted window may have lost its response.
                        return dict(status="unknown", result=dict(plans=plans, unknownWindow=index, planId=pid))
                return dict(status="succeeded", result=dict(independent=True, plans=plans))
            pid = _start(service, host, row, *validated, check_current, state["actionId"])
        else:
            pid = args["plan_id"]
        plan = _get(service, owner, credential, pid)
        if key == CANCEL and plan["state"] in ACTIVE_PLAN_STATES:
            check_current()
            service.cancel_task_plan(user_subject=owner, plan_id=pid)
            plan = _get(service, owner, credential, pid)
        status = _status(plan)
        if key == GET and args.get("view", "status") != "status":
            from .conversation_plan_results import read_saved
            if not state["route"].get("oa"):
                raise PermissionError
            status["savedResult"] = read_saved(service, owner, plan, args)
            check_current()
        return {"status": "succeeded", "result": {"plan": status}}
    except TaskPlanNotFound:
        return {"status": "not_found"}
