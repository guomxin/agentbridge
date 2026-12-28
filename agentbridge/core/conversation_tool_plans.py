"""Shared entry to the central planning compiler and the owning user's durable plans."""
from datetime import datetime, timezone
import re
from copy import deepcopy

from pydantic import TypeAdapter

from .chat_mirror import public_mirror_text
from . import conversation_tool_plan_log as log, conversation_tool_effect_scope as scope
from .conversation_oa_selection import ordinal
from .conversation_tool_catalog import _tool, digest, unquoted
from .conversation_tool_oa import _CONSENT, _consented, pin as oa_pin
from .conversation_worklog import _authority as plan_authority
from .oa_query_temporal import normalize_oa_query_temporal
from .planning_catalog import discover_planning_catalog, filter_planning_examples
from .planning_policy import compile_temporal_constraints
from .store_transactions import store_transaction
from .task_plan_validation import TaskPlanConstraintsInput, TaskPlanStepInput, serialize_task_plan_steps
from .task_plans import ACTIVE_PLAN_STATES, TaskPlanNotFound


_PREFIX = "agentbridge_task_plan_"
CATALOG, GET, CANCEL, PREPARE = KEYS = tuple(_PREFIX + k for k in ("catalog", "get", "cancel", "prepare"))
PREVIEW = _PREFIX + "preview"
SINGLE_ONLY = {CANCEL, PREPARE}


def topic(message):
    return bool(re.search(r"任务计划|持久计划|编排(?:计划|动作|能力)|计划(?:编号|目录|状态|进度|详情)"
                          r"|计划[\s:：]*[a-z0-9_-]{16,128}(?![a-z0-9_-])|plan[_ -]?id", message, re.I))


# History needs separate read consent. Legacy draft accepts one exact source only.
# A registry insertion, a read-labelled export or a write scope cannot enlarge this set.
_HISTORY, _REPORT = "oa.workflow.history.query", "oa_history_report.v1"
_LEGACY = "work_items_to_log_draft.v1"
_SOURCES = {"oa.workflow.sent.list": "已发", "oa.workflow.done.list": "已办", _HISTORY: "历史"}
_TRANSFORMS = {"merge_work_items.v1", "work_items_to_log_draft.v2", _LEGACY, _REPORT}
_PERIODS = {"今天": "current_day", "今日": "current_day", "昨天": "previous_day", "昨日": "previous_day",
            "前天": "day_before_yesterday", "上周": "previous_calendar_week", "上星期": "previous_calendar_week",
            "本周": "current_calendar_week", "这周": "current_calendar_week",
            "上月": "previous_calendar_month", "上个月": "previous_calendar_month",
            "本月": "current_calendar_month", "这个月": "current_calendar_month"}
_DATE = r"[0-9]{4}-[0-9]{2}-[0-9]{2}"
_DATE_BASIS = re.compile(r"(处理|办理|发起|发出)(?:时间|日期)")
_RANGE = re.compile(
    r"(?P<period>" + "|".join(_PERIODS) + r")|(?:最近|近|过去)\s*(?P<days>[0-9一二三四五六七八九十百两]+)\s*天"
    rf"|(?P<start>{_DATE})(?:\s*(?:至|到|~|～|—|-)\s*(?P<end>{_DATE}))?"
)
# Only the supported operation and source words may surround a date. A leftover
# weekday, qualifier or filter could otherwise widen the range of a mark-read query.
_PLAN_WORDS = re.compile(
    r"请|帮我|为我|现在|直接|我要|我想|创建|生成|新建|启动|执行|运行|任务计划|持久计划|编排计划|只读计划|"
    r"只读|一个|一次|一份|本人|我的|全部|所有|查询|查看|统计|汇总|整理|合并|预览|转换为|形成|"
    r"OA|致远|系统|已办|已发|历史|事项|申请|流程|记录|列表|报告|工作日志|草稿|"
    r"根据|按照|依据|基于|使用|以及|然后|[按的在将把并和与及为用以]|[\s,，。!！、:：；;]+", re.I)
_ID = dict(type="string", minLength=16, maxLength=128)
_V1 = "agentbridge.task-plan.proposal.v1"
_VERSION = "agentbridge.task-plan.proposal.v2"
_REV = dict(type="string", pattern=r"^sha256:[0-9a-f]{64}$")
_STEPS = TypeAdapter(list[TaskPlanStepInput])
_STEP_SCHEMA = _STEPS.json_schema()
_CONSTRAINTS = TaskPlanConstraintsInput.model_json_schema()
_DEFS = {**_STEP_SCHEMA.pop("$defs"), **_CONSTRAINTS.pop("$defs")}
_TOOLS = {t["name"]: t for t in (
    _tool(CATALOG, "查看本人可编排的只读来源和转换。摘要按 nextCursor 翻页。启动前逐项查 detail，"
          "大合同按 input、output、planning 分节读取，沿用 catalogRevision。",
          view=dict(type="string", enum=["summary", "detail"]),
          kind=dict(type="string", enum=["capability", "transform"]),
          section=dict(type="string", enum=["all", "input", "output", "planning"]),
          system=dict(type="string", maxLength=64), cursor=dict(type="string", maxLength=2048), expected_revision=_REV),
    _tool(GET, "按本人提供的 plan_id 或本轮启动回执核查计划和逐步状态。", ["plan_id"], plan_id=_ID),
    _tool(CANCEL, "只按本人明确指令取消指定计划。仅阻止后续步骤，不能撤回已发生的业务。",
          ["plan_id"], plan_id=_ID),
    _tool(PREPARE, "根据本人明确指定的 OA 已办或已发，启动只读计划。默认 v2 要求 constraints.temporal 和完整合同。"
          "最近 N 天用 rolling_days 和 days，按受理日含当天。历史报告须明确同意标为已读。"
          "已办默认按处理日期，已发按发起日期。已办历史仅本人明确指定时可按发起日期。"
          "v1 仅允许单来源显式日期和 /items 绑定，不传 constraints。禁止业务写入。", ["goal", "steps", "expected_revision"],
          goal=dict(type="string", minLength=1, maxLength=500), expected_revision=_REV,
          steps={**_STEP_SCHEMA, "minItems": 2, "maxItems": 12}, schema_version=dict(type="string", enum=[_V1, _VERSION]),
          constraints=_CONSTRAINTS),
)}
_TOOLS[CATALOG]["parameters"]["properties"]["name"] = dict(type="string", maxLength=160)
_TOOLS[PREPARE]["parameters"]["$defs"] = _DEFS


_TOOLS[PREVIEW] = {**_TOOLS[PREPARE], "name": PREVIEW, "description":
    "仅在本地编译候选计划，检查来源、节点、依赖与日期，返回可执行性和缺项。不会启动、查业务或建卡。"
    "先从目录取得 expected_revision。正式启动和已读同意另行核对。"
    "编排多个时间窗时传 windows 代替 constraints，逐窗编译同一组步骤，互相独立。",
    "parameters": deepcopy(_TOOLS[PREPARE]["parameters"])}
_TOOLS[PREVIEW]["parameters"]["properties"]["windows"] = dict(
    type="array", minItems=1, maxItems=12, items=_CONSTRAINTS)


_SINGLE = deepcopy(_TOOLS[PREPARE])
_TOOLS[PREPARE]["parameters"]["properties"].update(
    windows=_TOOLS[PREVIEW]["parameters"]["properties"]["windows"],
    previewRef=dict(type="string", pattern=r"^[a-f0-9]{64}$"), sourceText=scope.SOURCE)
_TOOLS[PREPARE]["description"] += ("本人明确要求按多个时窗分别启动只读列表计划时，先 preview，"
                                   "再原样传 windows、同一方案和 previewRef。禁止跨窗复用已读同意。"
                                   "若目录允许且本人明确要求，可把单日日志填写卡作为末步，须按目录的完整依赖准备，不能提交。")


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
                               if (route.get("oa") is True and c["name"] in _SOURCES
                                   and c["effect"] == "read" and not c["mayRequireTrustedInteraction"])
                               or (terminal and c["name"] == log.forms.LOG and c["mayRequireTrustedInteraction"]
                                   and c["planningRole"] == "write_sink")]
    catalog["transforms"] = [t for t in catalog["transforms"]
                             if catalog["capabilities"] and t["name"] in _TRANSFORMS
                             and t["deterministic"] and not t["networkAccess"]]
    for transform in catalog["transforms"]:
        if transform["name"] == _REPORT:
            transform["allowedSourceCapabilities"] = [_HISTORY]
            transform["description"] += "需本人另行同意将事项标为已读。"
    filter_planning_examples(catalog)
    return catalog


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
        if (not isinstance(value, str) or public_mirror_text(value) != value
                or len(value) > rule.get("maxLength", 256) or len(value) < rule.get("minLength", 1)
                or "enum" in rule and value not in rule["enum"]
                or "pattern" in rule and not re.fullmatch(rule["pattern"], value)):
            raise ValueError
    if key in (GET, CANCEL) and not re.fullmatch("[a-zA-Z0-9_-]{16,128}", args["plan_id"]):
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
                    or not isinstance(windows, list) or not 1 <= len(windows) <= 12
                    or not all(TaskPlanConstraintsInput.model_validate(w, strict=True).temporal for w in windows)):
                raise ValueError
        elif args.get("schema_version") == _V1:
            if "constraints" in args:
                raise ValueError
        elif not TaskPlanConstraintsInput.model_validate(args.get("constraints"), strict=True).temporal:
            raise ValueError


def _requested_range(prompt, accepted):
    consent = _CONSENT.fullmatch(prompt.strip())
    request = consent["request"] if consent else prompt
    request = _DATE_BASIS.sub(" ", request)
    matches = list(_RANGE.finditer(request))
    if len(matches) != 1:
        raise ValueError
    match, = matches
    prefix, suffix = request[:match.start()], request[match.end():]
    if match["end"]:
        prefix = prefix.rstrip().removesuffix("从")
    if _PLAN_WORDS.sub("", prefix) or _PLAN_WORDS.sub("", suffix):
        raise ValueError
    if match["period"]:
        temporal = {"kind": _PERIODS[match["period"]]}
    elif length := match["days"]:
        days = int(length) if length.isascii() else ordinal(length.replace("两", "二"))
        temporal = {"kind": "rolling_days", "days": days}
    else:
        temporal = {"kind": "absolute_range", "start": match["start"], "end": match["end"] or match["start"]}
    return normalize_oa_query_temporal(temporal, accepted_at=accepted)["absoluteRange"]


_LAUNCH = re.compile(r"(?:请|帮我|为我|现在|直接|我要|我想|\s)*(?:创建并|生成并|新建并)?(?:启动|执行|运行)")
_PLAN = re.compile(r"任务计划|持久计划|编排计划|只读计划")
_MODIFIERS = re.compile(r"OA|致远|本人|我的|全部|所有|历史|已办|已发|事项|流程|列表|报告|"
                        r"分别|逐窗|独立|分开|一个|一份|一次|只读|汇总|整理|统计|合并|"
                        r"按照|从|[按的和与及、\s]", re.I)


def _launch_authority(prompt):
    """Bind a command to one plan; source/date modifiers may precede or follow it."""
    stripped = _DATE_BASIS.sub("", _RANGE.sub("", prompt))
    actions = list(_LAUNCH.finditer(stripped))
    targets = list(_PLAN.finditer(stripped))
    if (len(actions) != 1 or len(targets) != 1
            or re.search(r"预览|不|(?<!分)别|未|禁止|取消|撤回|如果|假设|如何|是否|[?？]|吗", prompt)):
        return False
    action, target = actions[0], targets[0]
    if action.start() >= target.end():
        # The user may name a plan before requesting its launch. A mention
        # of running history, preview, diagnostics etc. is never a launch.
        prefix, suffix = stripped[:action.start()], stripped[action.end():]
        return (not _MODIFIERS.sub("", _PLAN.sub("", prefix).strip("，,；; "))
                and not suffix.strip("。,.，！! "))
    # No other command, quote or query may supply the operative verb.
    prefix = stripped[:action.start()].rstrip("，,；; ")
    return not _MODIFIERS.sub("", prefix) and not _MODIFIERS.sub("", stripped[action.end():target.start()])


def _proposal(service, owner, credential, row, state, args, *, wanted=None):
    prompt = unquoted(state["view"]["prompt"]).strip()
    if not _launch_authority(prompt):
        raise ValueError
    catalog = _catalog(service, owner, credential, state["route"])
    revision = args["expected_revision"]
    if discover_planning_catalog(catalog)["catalogRevision"] != revision:
        raise ValueError
    steps = serialize_task_plan_steps(_STEPS.validate_python(args["steps"], strict=True))
    seen = state["private"].get("contracts", {})
    selected = set()
    bases = _DATE_BASIS.findall(prompt)
    if len(bases) > 1:
        raise ValueError
    requested_basis = ("processed_at" if bases[0] in ("处理", "办理") else "initiated_at") if bases else None
    step_bases = {}
    version = args.get("schema_version", _VERSION)
    history = any(s.get("capabilityName") == _HISTORY for s in steps)
    if version == _V1 or history:
        source, terminal = steps
        expected = {"step": source["stepKey"], "pointer": "/items"}
        if history:
            expected = {**expected, "mode": "single", "pointer": ""}
        if (history and version != _VERSION or source["kind"] != "capability"
                or terminal.get("transformName") != (_REPORT if history else _LEGACY)
                or terminal.get("dependsOn") != [source["stepKey"]]
                or terminal.get("bindings") != {("report" if history else "items"): expected}):
            raise ValueError
    elif any(s.get("transformName") in (_REPORT, _LEGACY) for s in steps):
        raise ValueError
    for step in steps:
        kind = step["kind"]
        name = step.get("capabilityName") or step["transformName"]
        if (not any(entry["name"] == name for entry in catalog["capabilities" if kind == "capability" else "transforms"])
                or set(seen.get(revision, {}).get(name, [])) != {"input", "output", "planning"}):
            raise ValueError
        fields = step.get("arguments", {})
        if "confirmedSelection" in fields or "confirmedSelection" in step.get("bindings", {}):
            raise PermissionError
        if kind == "capability":
            allowed = {"limit"}
            selection = name
            if history:
                allowed.update({"collection", "temporal"})
                if (fields.get("collection") not in ("done", "sent") or "历史" not in prompt
                        or not _consented(state["view"]["prompt"], state, fields)):
                    raise ValueError
                selection = "oa.workflow." + fields["collection"] + ".list"
            elif version == _V1:
                allowed.update({"start_date", "end_date"})
            if selection in selected or step.get("bindings") or set(fields) - allowed:
                raise ValueError
            selected.add(selection)
            default_basis = "processed_at" if selection == "oa.workflow.done.list" else "initiated_at"
            if requested_basis and requested_basis != default_basis and not history:
                raise ValueError
            step_bases[step["stepKey"]] = requested_basis or default_basis
            if "limit" in fields and (type(fields["limit"]) is not int or not 1 <= fields["limit"] <= 1000):
                raise ValueError
            service.user_grants.require_capability(owner, name, fields)
        elif fields:
            raise ValueError
    if not selected or selected != {name for name, label in _SOURCES.items() if name != _HISTORY and label in prompt}:
        raise ValueError
    proposal = dict(schemaVersion=version, goal=args["goal"], steps=steps)
    accepted = datetime.fromtimestamp(row["created"], timezone.utc).isoformat()
    if wanted is None:
        wanted = _requested_range(state["view"]["prompt"], accepted)
    if version == _V1:
        fields = steps[0].get("arguments", {})
        if (fields.get("start_date"), fields.get("end_date")) != (wanted["start"], wanted["end"]):
            raise ValueError
        return proposal, _identity(service, owner, credential, service.task_plan_required_scopes(proposal))
    proposal["constraints"] = args["constraints"]
    compiled, context = compile_temporal_constraints(proposal, accepted_at=accepted)
    if not context or context["absoluteRange"] != wanted or context["stepDateBasis"] != step_bases:
        raise ValueError
    # Preserve the accepted dates when a turn crosses local midnight before task creation.
    compiled["constraints"] = {"temporal": {"kind": "absolute_range", **wanted}}
    if context["constraint"].get("date_basis"):
        compiled["constraints"]["temporal"]["date_basis"] = context["constraint"]["date_basis"]
    scopes = service.task_plan_required_scopes(compiled)
    return compiled, _identity(service, owner, credential, scopes)


def _preview(service, owner, credential, row, state, args):
    """The real compiler, with no task, lease, downstream lookup or implicit execution."""
    if not state["route"].get("autonomy") or not state["route"].get("oa"):
        raise PermissionError
    catalog = _catalog(service, owner, credential, state["route"])
    if discover_planning_catalog(catalog)["catalogRevision"] != args["expected_revision"]:
        return {"compiled": False, "reason": "catalog_changed", "started": False}
    if "windows" not in args:
        return _compile_window(service, owner, credential, row, catalog, args)
    windows = []
    for index, constraints in enumerate(args["windows"]):
        try:
            compiled = _compile_window(service, owner, credential, row, catalog, dict(args, constraints=constraints))
        except ValueError as exc:
            compiled = dict(compiled=False, started=False, reason=getattr(exc, "code", "invalid_plan"))
        windows.append(dict(index=index, **compiled))
    return dict(started=False, independent=True, compiled=all(w["compiled"] for w in windows), windows=windows)


def _compile_window(service, owner, credential, row, catalog, args):
    steps = serialize_task_plan_steps(_STEPS.validate_python(args["steps"], strict=True))
    for step in steps:
        capability = step["kind"] == "capability"
        entries = catalog["capabilities" if capability else "transforms"]
        name = step.get("capabilityName" if capability else "transformName")
        if not any(e["name"] == name for e in entries):
            return {"compiled": False, "reason": "unsupported_step", "step": step["stepKey"], "started": False}
        if capability:
            service.user_grants.require_capability(owner, name, step.get("arguments", {}))
    proposal = dict(schemaVersion=args.get("schema_version", _VERSION), goal=args["goal"], steps=steps)
    context = None
    if "constraints" in args:
        proposal["constraints"] = args["constraints"]
        accepted = datetime.fromtimestamp(row["created"], timezone.utc).isoformat()
        proposal, context = compile_temporal_constraints(proposal, accepted_at=accepted)
    try:
        scopes = service.task_plan_required_scopes(proposal)
    except ValueError as err:
        return {"compiled": False, "reason": getattr(err, "code", "invalid_plan"), "started": False}
    _identity(service, owner, credential, scopes)
    return {"compiled": True, "started": False, "steps": [
        {"step": s["stepKey"], "dependsOn": s.get("dependsOn", []),
         "effect": ("prepare" if s.get("capabilityName") == log.forms.LOG else
                    "read" if s["kind"] == "capability" else "transform")} for s in steps],
        "dateRange": context["absoluteRange"] if context else None,
        "dateBasis": context["stepDateBasis"] if context else {},
        "requiresTrustedCard": log.requested(args),
        "requiresReadConsent": any(s.get("capabilityName") == _HISTORY for s in steps)}


def _windows(service, owner, credential, row, state, args):
    """Recheck every window against original request and scope before admitting the first."""
    proposal = dict(args)
    ref = proposal.pop("previewRef")
    if (not state["route"].get("autonomy") or ref not in state["private"].get("planPreviews", [state["private"].get("planPreview")])
            or ref != digest([owner, row["id"], proposal])
            or any(step.get("capabilityName") == _HISTORY for step in proposal["steps"])):
        raise ValueError
    request = _DATE_BASIS.sub(" ", state["view"]["prompt"])
    request, separate = re.subn(r"分别|逐窗|分开|独立", " ", request)
    matches = list(_RANGE.finditer(request))
    windows = proposal.pop("windows")
    if (not separate or len(matches) != len(windows) or len(matches) < 2
            or _PLAN_WORDS.sub("", _RANGE.sub(" ", request))):
        raise ValueError
    accepted = datetime.fromtimestamp(row["created"], timezone.utc).isoformat()
    ranges = [_requested_range(match[0], accepted) for match in matches]
    ordered = sorted(ranges, key=lambda r: r["start"])
    if any(a["end"] >= b["start"] for a, b in zip(ordered, ordered[1:])):
        raise ValueError
    return [_proposal(service, owner, credential, row, state, dict(proposal, constraints=window), wanted=wanted)
            for window, wanted in zip(windows, ranges, strict=True)]


def preflight(service, subject, credential, row, state, key, args):
    validate(key, args)
    prompt = state["view"]["prompt"]
    if (row["subject"] != subject or state["route"].get("plans") is not True
            or state["route"].get("channel") != row["channel"] or state["route"].get("host") != state["binding"]["agentHost"]
            or not state["route"].get("autonomy") and not topic(prompt) and state.get("domain") != "plans"):
        raise PermissionError
    _identity(service, subject, credential)
    if key in SINGLE_ONLY and (state["route"].get("planManage") is not True or state["private"].get("planCommand")):
        raise PermissionError
    if key == PREVIEW:
        return _preview(service, subject, credential, row, state, args)
    if key == PREPARE:
        if log.requested(args):
            return log.validate(service, subject, credential, row, state, args,
                                _catalog(service, subject, credential, state["route"]))
        if "sourceText" in args:
            if "windows" in args or not state["route"].get("autonomy"):
                raise ValueError
            state = dict(state, view=dict(state["view"], prompt=scope.select(prompt, args["sourceText"])))
        if "windows" in args:
            return _windows(service, subject, credential, row, state, args)
        return _proposal(service, subject, credential, row, state, args)
    if key == CANCEL:
        if not re.fullmatch(r"(?:请|帮我|为我|现在|\s)*(?:取消|停止|终止)\s*(?:我的|这个|该)?(?:任务|持久)?计划"
                            r"(?:编号)?[\s:：]*" + re.escape(args["plan_id"]) + r"[。！!\s]*", prompt):
            raise ValueError
    if key == GET and args["plan_id"] not in state["private"].get("planIds", ()) and args["plan_id"] != state["private"].get("planId"):
        if not re.search(r"(?<![a-zA-Z0-9_-])" + re.escape(args["plan_id"]) + r"(?![a-zA-Z0-9_-])", prompt):
            raise ValueError


def _start(service, host, row, proposal, identity, check_current, *, suffix=""):
    subject = row["subject"]
    key = "shared-plan:" + row["id"] + suffix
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
        result["preview"]["nextStep"] = "仅在工作台原任务核对草稿正文，未提交。"
    return result


def execute(service, host, credential, row, state, key, args, call_id, *, check_current):
    owner = row["subject"]
    if state["binding"] != {k: host[k] for k in state["binding"]}:
        raise PermissionError
    validated = preflight(service, owner, credential, row, state, key, args)
    private = state["private"]
    if key == PREVIEW:
        if ("windows" in args and validated["compiled"] and state["route"].get("planManage")
                and not log.requested(args)):
            validated["previewRef"] = digest([owner, row["id"], args])
            previous = private.setdefault("planPreviews", [])
            if validated["previewRef"] not in previous:
                previous.append(validated["previewRef"])
                del previous[:-12]
        return dict(status="succeeded", result=validated)
    if key == CATALOG:
        catalog = _catalog(service, owner, credential, state["route"])
        result = discover_planning_catalog(catalog, **args)
        if "contract" in result:
            seen = private.setdefault("contracts", {}).setdefault(result["catalogRevision"], {})
            seen[result["name"]] = sorted(set(seen.get(result["name"], [])) | set(result["completeSections"]))
        return {"status": "succeeded", "result": result}
    try:
        if key == PREPARE:
            if (service.sessions.find(user_subject=owner, system_id="oa") or {}).get("state") != "active":
                return {"status": "login_required", "nextStep": "登录 OA"}
            if log.requested(args):
                check_current()
                return log.start(service, host, credential, row, state, validated)
            private["planCommand"] = key
            if "windows" in args:
                ids = private["planIds"] = []
                plans = []
                for index, pair in enumerate(validated):
                    pid = _start(service, host, row, *pair, check_current, suffix=f":{index}")
                    ids.append(pid)
                    plans.append(_status(_get(service, owner, credential, pid)))
                return dict(status="succeeded", result=dict(independent=True, plans=plans))
            pid = _start(service, host, row, *validated, check_current)
            private["planId"] = pid
        else:
            pid = args["plan_id"]
        plan = _get(service, owner, credential, pid)
        if key == CANCEL and plan["state"] in ACTIVE_PLAN_STATES:
            check_current()
            private["planCommand"] = key
            service.cancel_task_plan(user_subject=owner, plan_id=pid)
            plan = _get(service, owner, credential, pid)
        return {"status": "succeeded", "result": {"plan": _status(plan)}}
    except TaskPlanNotFound:
        return {"status": "not_found"}
