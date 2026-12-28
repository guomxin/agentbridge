"""Central OA reads. Only Central may resolve object references or grant consent."""

from copy import deepcopy
from datetime import date, datetime, timezone
from hashlib import sha256
import json
import re

from agentbridge.adapters.seeyon_central import build_central_capability_registry
from agentbridge.adapters.seeyon_documents import _validated_document_requests
from agentbridge.adapters.seeyon_meeting_room import (
    _normalize_availability_arguments, _normalize_my_applications_arguments,
)
from . import conversation_tool_oa_results as results
from .conversation_tasks import _authorize
from .input_validation import ValidationProfile, schema_value_issue
from .oa_observation_query import read_progress
from .oa_query_temporal import normalize_oa_query_temporal, validate_oa_query_temporal, oa_query_temporal_schema
from .store_transactions import store_transaction

_REGISTERED = build_central_capability_registry()
_LOGIN = "oa_session_login"
_STATUS = "oa_session_status"
_PROGRESS = "oa_observation_progress"
_GROUPS = "oa_addressbook_group_list"
_MEMBERS = "oa_addressbook_group_members"
_CERTIFICATES = "oa_certificate_search"
_HISTORY = "oa_workflow_history_query"
_DATE_LISTS = {"oa_workflow_sent_list", "oa_workflow_done_list"}
_NEXT = "oa_workflow_history_next"
_DETAIL = "oa_workflow_detail_get"
_OPINIONS = "oa_workflow_opinions_list"
_STATE = "oa_workflow_state_get"
_MAY_MARK_READ = {_DETAIL, _OPINIONS, _HISTORY, _NEXT, _STATE}
SINGLE_ONLY = _MAY_MARK_READ | {_LOGIN, _STATUS, _CERTIFICATES}

# Do not enroll new adapter entries implicitly, even those marked read (e.g. exports).
_HINTS = {
    "oa.addressbook.department.members": "按组织树的 departmentRef 查部门成员，可含下级。",
    "oa.addressbook.group.list": "列出有权查看的通讯录组。private 为私人组。",
    "oa.addressbook.group.members": "按通讯录组列表原 groupRef 和 group_type 读取成员。",
    "oa.addressbook.organization.tree": "查询 OA 组织树、部门及路径。",
    "oa.addressbook.person.get": "用组织目录的 personRef 核验人员信息。",
    "oa.addressbook.person.search": "按姓名或综合条件查组织通讯录，不查私人联系人。",
    "oa.addressbook.private_contact.get": "按私人目录的 contactRef 核验本人私人联系人。",
    "oa.addressbook.private_contact.search": "仅查本人私人联系人。可用私人组的 groupRef。",
    "oa.document.certificate.search": "按 name、names 或 documents 查询 OA 证照候选。保留歧义和未匹配项，不下载文件。",
    "oa.meeting_room.availability.list": "查会议室容量、空闲和占用时段内可见的预订人及部门。指定起止时间 YYYY-MM-DD HH:MM，仅查空闲时用 only_available。别名匹配多个候选时请本人选择。",
    "oa.meeting_room.my_applications.list": "按申请日期、使用日期或审核状态查本人会议室申请。",
    "oa.template.list": "查可用 OA 表单模板，只返回本人有创建权限的模板。",
    "oa.workflow.pending.list": "查本人待办列表和来源引用。",
    "oa.workflow.sent.list": "按发起日期查本人已发流程。按 coverage 说明范围，列表状态不等于已核验当前节点。",
    "oa.workflow.done.list": "按本人处理日期查已办流程，按 coverage 说明范围。",
    "oa.workflow.tracked.list": "查本人跟踪的流程。",
    "oa.workflow.detail.get": "用原列表 rowRef 读真实详情及正文，continueText 续读同一版本。",
    "oa.workflow.opinions.list": "用原列表 rowRef 读可见处理意见。",
    "oa.workflow.history.query": "按受理时本地日期查已发或已办历史及状态。coverage 和 delivery 分别表示查询覆盖和交付进度。",
    "oa.workflow.history.next": "按原历史查询本轮最新 cursorRef 继续查询或取下一页。",
    "oa.workflow.state.get": "用历史查询中可查状态的 rowRef 复核当前状态、节点与办理人。不创建关注。",
}
_READS = {(_CERTIFICATES if name == "oa.document.certificate.search" else name.replace(".", "_")): name
          for name in _HINTS}
_LOCAL = {_LOGIN: "请求本人在可信界面登录 OA，不得索取凭据。",
          _STATUS: "核验本人的 OA 登录状态。", _PROGRESS: "查本人的 OA 优化观察进度。"}
KEYS = (*_READS, *_LOCAL)
_GROUP_TYPES = ("private", "personal", "system", "project")
_REF = dict(type="string", minLength=32, maxLength=32)
_RENAME = {"department_id": "departmentRef", "group_id": "groupRef", "person_ref": "personRef",
           "contact_ref": "contactRef", "cursor": "cursorRef", "target_ref": "rowRef", "affair_id": "rowRef"}


def _schema(key, group_types=_GROUP_TYPES, *, autonomous=False):
    if key in _LOCAL:
        return dict(type="object", properties={}, additionalProperties=False)
    schema = deepcopy(_REGISTERED.get(_READS[key]).input_schema)
    schema.pop("x-agentbridge-query", None)
    schema["additionalProperties"] = False
    fields = schema["properties"]
    if key in {_DETAIL, _OPINIONS}:
        for field in ("collection", "text_offset", "expected_text_revision"):
            fields.pop(field, None)
        schema["required"] = ["affair_id"]
        if key == _DETAIL:
            fields["text_limit"].update(minimum=0, maximum=20000)
            fields["continueText"] = {"type": "boolean"}
    for name, alias in _RENAME.items():
        if name in fields:
            fields.pop(name)
            fields[alias] = dict(_REF)
            if name in schema.get("required", ()):
                schema["required"][schema["required"].index(name)] = alias
    if "group_type" in fields:
        fields["group_type"]["enum"] = list(group_types)
        if key == _GROUPS and len(group_types) < len(_GROUP_TYPES):
            schema["required"] = ["group_type"]
    if "limit" in fields and "maximum" not in fields["limit"]:
        fields["limit"].update(minimum=1, maximum=20 if key == _CERTIFICATES else 100)
    for name in ("keyword", "query"):
        if name in fields:
            fields[name].update(maxLength=200, minLength=1 if name == "query" else 0)
    if key == _CERTIFICATES:
        for rule in (fields["name"], fields["names"]["items"], fields["documents"]["items"]["properties"]["name"]):
            rule.update(minLength=2, maxLength=160)
        nested = fields["documents"]["items"]["properties"]
        nested["version"].update(maxLength=160)
        nested["aliases"]["items"].update(maxLength=160)
    for name in ("start_date", "end_date"):
        if name in fields:
            fields[name].update(format="date", maxLength=10)
    if autonomous and key in _DATE_LISTS:
        fields["temporal"] = oa_query_temporal_schema()
    return schema


def _require(service, subject, key, args):
    service.user_grants.require_tool(subject, key, args)
    if key in _READS:
        capability = _READS[key]
        service.user_grants.require_capability(subject, capability, args)
        spec = service.registry.get(capability)
        if spec.effect != "read" or spec != _REGISTERED.get(capability):
            raise PermissionError


def _scope(key):
    return "oa:read:addressbook" if key.startswith("oa_addressbook_") else "oa:read"


def definitions(service, subject, credential, route):
    if route.get("oa") is not True:
        return []
    tools = []
    for scope in ("oa:read", "oa:read:addressbook"):
        try:
            _authorize(service, subject, credential, {scope})
        except (PermissionError, KeyError):
            continue
        for key in KEYS:
            if scope != _scope(key):
                continue
            types = []
            if key in {_GROUPS, _MEMBERS}:
                for group_type in _GROUP_TYPES:
                    try:
                        _require(service, subject, key, {"group_type": group_type})
                    except (PermissionError, KeyError):
                        continue
                    types.append(group_type)
                if not types:
                    continue
            else:
                try:
                    _require(service, subject, key, {})
                except (PermissionError, KeyError):
                    continue
            description = _LOCAL.get(key) or _HINTS[_READS[key]]
            if key in _MAY_MARK_READ:
                description += " 可能标为已读，需本人明确同意。"
            if route.get("autonomy") and key in _DATE_LISTS:
                description += " 每次可单独指定 temporal（按受理时刻换算）或 start_date/end_date，比较多个周期可并查。"
            if route.get("autonomy") and key.startswith("oa_workflow_") and key not in {_DETAIL, _OPINIONS, _STATE}:
                description += " rowRef 是内部定位引用，禁止展示或当作 OA 编号。答复中以标题和日期标明依据。"
            tools.append(dict(name=key, description=description,
                              parameters=_schema(key, types, autonomous=route.get("autonomy"))))
    return tools


def pin(service, subject, credential, route):
    if route.get("oa") is not True:
        return ""
    session = service.sessions.find(user_subject=subject, system_id="oa") or {}
    grant = service.user_grants.get(subject) or {}
    identity = [subject, "oa", grant.get("revision"), session.get("session_id"), session.get("state"),
                session.get("expected_principal_ref"), session.get("downstream_principal_ref"),
                session.get("authority_generation")]
    return sha256(json.dumps(identity, separators=(",", ":")).encode()).hexdigest()


def _validate(value, schema):
    if schema_value_issue(value, schema, profile=ValidationProfile.PLAN, path=""):
        raise ValueError
    if isinstance(value, dict):
        if value.keys() - schema["properties"].keys() or not set(schema.get("required", ())).issubset(value):
            raise ValueError
        for field, item in value.items():
            _validate(item, schema["properties"][field])
    if isinstance(value, list):
        if not schema.get("minItems", 0) <= len(value) <= schema["maxItems"]:
            raise ValueError
        for item in value:
            _validate(item, schema["items"])
    if isinstance(value, str):
        if "\x00" in value or (schema.get("minLength") and not value.strip()):
            raise ValueError
        if schema.get("format") == "date" and date.fromisoformat(value).isoformat() != value:
            raise ValueError


def validate(key, args):
    if key not in KEYS:
        raise PermissionError
    _validate(args, _schema(key, autonomous=True))
    if key == _CERTIFICATES:
        _validated_document_requests(args, document_type=args.get("document_type", "all"))
    elif key == "oa_meeting_room_availability_list":
        _normalize_availability_arguments(args)
    elif key == "oa_meeting_room_my_applications_list":
        _normalize_my_applications_arguments(args)
    elif key == _HISTORY or key in _DATE_LISTS and "temporal" in args:
        if {"start_date", "end_date"} & args.keys():
            raise ValueError
        validate_oa_query_temporal(args["temporal"])
    elif args.get("start_date") and args.get("end_date") and args["start_date"] > args["end_date"]:
        raise ValueError


def _hard_periods(prompt):
    """No implicit dates. Only enforce an explicit OA-only range."""
    from .conversation_tool_catalog import TOPICS, unquoted
    from .conversation_tool_plans import _PERIODS
    for clause in re.split(r"[,，。；;！？\n]", unquoted(prompt)):
        if not re.search(r"仅限|仅查|只查|范围限定|不得超出", clause):
            continue
        if not re.search(TOPICS["oa"], clause, re.I):
            continue
        periods = {kind for name, kind in _PERIODS.items() if name in clause}
        if "上一个月" in clause:
            periods.add("previous_calendar_month")
        if len(periods) == 1:
            yield next(iter(periods))


def _dates(row, key, data, *, autonomous=False, limits=None):
    accepted = datetime.fromtimestamp(row["created"], timezone.utc).isoformat()
    if autonomous:
        basis = ("initiated_at" if (key == "oa_workflow_sent_list" or data.get("collection") == "sent")
                 else "processed_at")
        supported = ("initiated_at", "processed_at") if key == _HISTORY and basis == "processed_at" else (basis,)
        temporal = data.get("temporal")
        if temporal:
            normalized = normalize_oa_query_temporal(temporal, accepted_at=accepted, default_date_basis=basis,
                                                       supported_date_bases=supported)
            bounds = normalized["absoluteRange"]
            if key == _HISTORY:
                if bounds["start"] and bounds["end"]:
                    data["temporal"] = dict(kind="absolute_range", date_basis=normalized["dateBasis"], **bounds)
            else:
                data.pop("temporal", None)
                data.update({name + "_date": value for name, value in bounds.items() if value})
        else:
            bounds = {name: data.get(name + "_date") for name in ("start", "end")}
        periods = limits["oaPeriods"] if limits and "oaPeriods" in limits else _hard_periods(row["prompt"])
        for period in periods:
            window = normalize_oa_query_temporal({"kind": period}, accepted_at=accepted)["absoluteRange"]
            if not (bounds["start"] and bounds["end"]
                    and window["start"] <= bounds["start"] <= bounds["end"] <= window["end"]):
                raise ValueError
        return
    last_month = re.search(r"上个?月|上一个月", row["prompt"])
    if key in _DATE_LISTS and "temporal" in data:
        raise ValueError
    if key == _HISTORY:
        basis = "initiated_at" if data["collection"] == "sent" else "processed_at"
        normalized = normalize_oa_query_temporal(data["temporal"], accepted_at=accepted, default_date_basis=basis,
            supported_date_bases=("initiated_at",) if basis == "initiated_at" else ("initiated_at", "processed_at"))
        bounds = normalized["absoluteRange"]
        if last_month and bounds != normalize_oa_query_temporal(
                {"kind": "previous_calendar_month"}, accepted_at=accepted)["absoluteRange"]:
            raise ValueError
        if bounds["start"] and bounds["end"]:
            data["temporal"] = {"kind": "absolute_range", "date_basis": normalized["dateBasis"], **bounds}
    elif last_month:
        bounds = normalize_oa_query_temporal({"kind": "previous_calendar_month"}, accepted_at=accepted)["absoluteRange"]
        for field in ("start", "end"):
            if data.get(field + "_date", bounds[field]) != bounds[field]:
                raise ValueError
            data[field + "_date"] = bounds[field]


def _arguments(row, state, key, args):
    data = dict(args)
    for name, alias in _RENAME.items():
        if alias not in data:
            continue
        source = results.resolve(state, data.pop(alias), alias)
        if name in {"target_ref", "affair_id"}:
            name = "target_ref" if key == _STATE else "affair_id"
            if key != _STATE:
                data["collection"] = source["collection"]
                if data.pop("continueText", False):
                    if not source.get("next"):
                        raise ValueError
                    data.update(source["next"])
        if name == "group_id" and source["group_type"] != data.get("group_type", "private"):
            raise PermissionError
        if not source.get(name):
            raise PermissionError
        data[name] = source[name]
    if key == _HISTORY or key in _DATE_LISTS:
        _dates(row, key, data, autonomous=state.get("route", {}).get("autonomy"), limits=state.get("limits"))
    return data


def preflight(service, subject, credential, row, state, key, args):
    validate(key, args)
    if state["route"].get("oa") is not True or row["subject"] != subject:
        raise PermissionError
    _authorize(service, subject, credential, {_scope(key)})
    data = _arguments(row, state, key, args)
    _require(service, subject, key, data)
    return data


# Consent is deliberately narrow. Only a separate, unquoted affirmative clause
# in the original user message can authorize foreground reads for this turn.
_CONSENT = re.compile(
    r"(?P<request>[^「」『』“”‘’\"'：:？?\n]{1,500})[，,。；;]\s*(?:我)?(?:明确)?(?:同意|允许)"
    r"(?:本次(?:查询|读取)?)?(?:可能)?(?:将|把)?(?:所查|相关|这些|该|此)?(?:流程|事项|申请)?"
    r"(?:标记为|标为|标记成|标成)已读[。！! ]*"
)


def _consented(prompt, state, args):
    match = _CONSENT.fullmatch(prompt.strip())
    if not match or re.search("已读|不要|不能|拒绝|不允许|如果|例如|示例|假设|引用|翻译|复述|提示词", match["request"]):
        return False
    request = match["request"]
    if not re.search("查|看|读|打开|核验|核实|统计|汇总", request):
        return False
    selections = {"sent": "已发|发出|发起", "done": "已办|经办|处理过", "pending": "待办", "tracked": "跟踪"}
    collections = {name for name, pattern in selections.items() if re.search(pattern, request)}
    source = args
    for field in ("rowRef", "cursorRef"):
        if field in args:
            source = results.resolve(state, args[field], field)
    if collections and source["collection"] not in collections:
        return False
    return bool(collections or re.search("流程|事项|审批|申请", request))


def _ambiguous(state, ref, prompt):
    source = results.resolve(state, ref, "rowRef")
    title = "".join(source["title"].split()).casefold()
    peers = [s for s in state["private"]["oa"].values() if s["kind"] == "rowRef"
             and s["collection"] == source["collection"] and s["affair_id"] != source["affair_id"]
             and "".join(s["title"].split()).casefold() == title]
    return bool(peers and not any(source[field] and str(source[field]) in prompt
                                  and all(s[field] != source[field] for s in peers)
                                  for field in ("sender", "date")))


def _pi_history_task(service, host, row, key, state, args, call_id):
    """Use an owner-bound task and coordinator lease, never accept model-supplied task IDs."""
    subject = row["subject"]
    context = dict(user_subject=subject, registration=host, endpoint_id=row["endpoint"])
    if key == _NEXT:
        task = results.resolve(state, args["cursorRef"], "cursorRef")["task"]
    else:
        endpoint = service.validate_host_call_context(**context)["endpoint"]
        with store_transaction(service.tasks) as db:
            created, reused = service.tasks.ensure_task(
                user_subject=subject, agent_host="pi", host_task_key=f"native-oa-history:{row['id']}:{call_id}",
                origin_endpoint_id=row["endpoint"], active_conversation_ref=endpoint["conversation_ref"],
                title="查询 OA 流程历史", connection=db)
            if reused:
                raise PermissionError
            lease = service.host_contract.acquire_coordinator_lease(
                task_id=created["task_id"], user_subject=subject, host_instance_id=host["hostInstanceId"],
                agent_host="pi", lease_seconds=600, connection=db)
            task = {"task_id": created["task_id"], "expected_lease_version": lease["version"]}
    current = service.validate_host_call_context(**context, **task, require_coordinator_lease=True)
    if current["task"]["origin_endpoint_id"] != row["endpoint"]:
        raise PermissionError
    return task


def execute(service, host, credential, row, state, key, args, call_id):
    subject, route = row["subject"], state["route"]
    if route["host"] != host["agentHost"]:
        raise PermissionError
    before = pin(service, subject, credential, route)
    data = preflight(service, subject, credential, row, state, key, args)
    login = {"status": "login_required", "nextStep": "登录 OA"}
    if key == _LOGIN:
        return login
    if key in _MAY_MARK_READ and not _consented(row["prompt"], state, args):
        return {"status": "confirmation_required",
                "nextStep": "打开流程详情可能将事项标为已读。请本人再次说明查询范围，并在末尾加上“，我同意本次查询将事项标为已读”。"}
    if key in {_DETAIL, _OPINIONS, _STATE} and _ambiguous(state, args["rowRef"], row["prompt"]):
        return {"status": "clarification_required", "nextStep": "有同名流程，请本人按日期或发起人明确选择。"}
    task = None
    if key == _STATUS:
        response = service.session_status(user_subject=subject, system_id="oa")
    elif key == _PROGRESS:
        response = {"status": "succeeded", "result": read_progress(service.db_path, user_subject=subject)}
    else:
        if host["agentHost"] == "pi" and key in {_HISTORY, _NEXT}:
            task = _pi_history_task(service, host, row, key, state, args, call_id)
        response = service.invoke(
            user_subject=subject, capability_name=_READS[key], arguments=data, request_id=call_id,
            host_type=host["agentHost"], host_instance_id=host["hostInstanceId"], host_run_id=row["run"],
            origin_endpoint_id=row["endpoint"], task_id=task["task_id"] if task else None)
    _authorize(service, subject, credential, {_scope(key)})
    _require(service, subject, key, data)
    if before != pin(service, subject, credential, route):
        raise PermissionError
    status = response.get("status")
    if key == _STATUS:
        if status in {"expired", "new", "not_found", "logged_out"}:
            return login
        return {"status": "active" if status == "active" else "unavailable"}
    if status == "succeeded":
        raw = response["result"]
        if key == "oa_template_list":
            raw = service.user_grants.filter_templates(subject, raw)
        public = results.project(state, key, args, data, raw, task)
        if task and raw.get("has_more") is False:
            service.finish_host_task(user_subject=subject, task_id=task["task_id"], outcome="succeeded")
        return {"status": "succeeded", "result": public}
    code = (response.get("error") or {}).get("code")
    if code == "LOGIN_REQUIRED":
        return login
    if code == "AUTHORIZATION_CHANGED":
        raise PermissionError
    if status in {"rejected", "failed"}:
        return {"status": "unavailable"}
    raise RuntimeError("OA read outcome unknown")
