"""Central OA reads with authenticated scopes and private object references."""

from copy import deepcopy
from datetime import date, datetime, timezone
from hashlib import sha256
import json

from agentbridge.adapters.seeyon_central import build_central_capability_registry
from agentbridge.adapters.seeyon_documents import _validated_document_requests
from agentbridge.adapters.seeyon_meeting_room import (
    _normalize_availability_arguments, _normalize_my_applications_arguments,
)
from . import conversation_tool_oa_results as results
from . import conversation_workflow_lists as lists
from .conversation_tasks import _authorize, register_task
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
    "oa.meeting_room.availability.list": "查会议室容量、空闲、可见预订人和部门。起止时间 YYYY-MM-DD HH:MM，宽泛时段可先查并说明所用范围。仅查空闲用 only_available。别名匹配多个候选时请本人选择。",
    "oa.meeting_room.my_applications.list": "按申请日期、使用日期或审核状态查本人会议室申请。",
    "oa.template.list": "查可用 OA 表单模板，只返回本人有创建权限的模板。",
    "oa.workflow.pending.list": "查本人待办。按列表展示日期筛选，日期依据不足或未取全时不能断言没有匹配项。部分清单不能办理。",
    "oa.workflow.sent.list": "按发起日期查本人已发。coverage 表示范围。列表行不能复核当前节点，核验状态用历史查询。",
    "oa.workflow.done.list": "按本人处理日期查已办流程，按 coverage 说明范围。",
    "oa.workflow.tracked.list": "仅列 OA 内本人跟踪的流程，范围不同于已发和持续关注。",
    "oa.workflow.detail.get": "用原列表 rowRef 读真实详情及正文，continueText 续读同一版本。",
    "oa.workflow.opinions.list": "用原列表 rowRef 读可见处理意见。",
    "oa.workflow.history.query": "按日期查已发或已办，可按结果行提议关注。只需清单或禁止打开详情时用 list_only=true。默认会补查缺失节点。",
    "oa.workflow.history.next": "按原历史查询本轮最新 cursorRef 继续查询或取下一页。",
    "oa.workflow.state.get": "仅用历史查询中 canCheckState=true 的 rowRef 复核当前状态、节点与办理人。不创建关注。"
}
_READS = {(_CERTIFICATES if name == "oa.document.certificate.search" else name.replace(".", "_")): name
          for name in _HINTS}
_LOCAL = {_LOGIN: "核验或为本人发起可信界面 OA 安全登录卡（若已登录则直接确认有效）。不得索取凭据。",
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
        for field in ("collection", "text_offset", "expected_text_revision", "opinion_offset",
                      "expected_opinion_revision"):
            fields.pop(field, None)
        schema["required"] = ["affair_id"]
        if key == _DETAIL:
            fields["text_limit"].update(minimum=0, maximum=20000)
            fields["continueText"] = {"type": "boolean"}
        elif autonomous:
            fields["continueOpinions"] = dict(type="boolean", description=(
                "本轮意见返回 canContinueOpinions 时，传 true 和原 rowRef 读取同版下一页。"))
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
    if autonomous and key in {_DETAIL, _HISTORY, _NEXT}:
        fields["readThrough"] = dict(type="boolean", description=(
            "需要完整正文或跨页历史时传 true，限同一版本或原查询有界续读，最多 3 次。"
            "只看单页时省略。text_limit 和 limit 分别约束每段字数和每页条数。"))
    if autonomous and key == lists.PENDING:
        fields["recheckRef"] = dict(_REF, description="本人允许补查原选择时单独传，沿用原条件查全并比对，禁止按新位置替换。")
        fields["rowRefs"] = dict(type="array", items=_REF, minItems=1, maxItems=100)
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
            if key in {_HISTORY, _NEXT}:
                description += " 仅查列表全程不进详情，其他模式可能标已读，无需额外确认。"
            elif key in _MAY_MARK_READ:
                description += " 直接读取，可能标为已读，无需额外确认。不提交或发送回执。"
            if route.get("autonomy") and key in _DATE_LISTS:
                description += " 可传 temporal 或 start_date/end_date，多周期可并查。"
            tools.append(dict(name=key, description=description,
                              parameters=_schema(key, types, autonomous=route.get("autonomy"))))
    return tools


def list_only_schema(tool):
    if tool["name"] == _NEXT:
        return dict(tool, description="仅可继续本轮未打开详情的历史清单。")
    spec = tool["parameters"]
    fields = dict(spec["properties"])
    fields.pop("selection")
    fields["list_only"] = dict(type="boolean", enum=[True])
    return dict(tool, description="按日期查本人已发或已办历史清单。必须传 list_only=true，不打开详情，不核验节点。",
                parameters=dict(spec, properties=fields, required=[*spec["required"], "list_only"]))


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
    if args.get("readThrough") and args.get("text_limit") == 0:
        raise ValueError
    if key == _CERTIFICATES:
        _validated_document_requests(args, document_type=args.get("document_type", "all"))
    elif key == "oa_meeting_room_availability_list":
        _normalize_availability_arguments(args)
    elif key == "oa_meeting_room_my_applications_list":
        _normalize_my_applications_arguments(args)
    elif key == _HISTORY or key in _DATE_LISTS and "temporal" in args:
        if args.get("list_only") and "selection" in args:
            raise ValueError
        if {"start_date", "end_date"} & args.keys():
            raise ValueError
        validate_oa_query_temporal(args["temporal"])
    elif args.get("start_date") and args.get("end_date") and args["start_date"] > args["end_date"]:
        raise ValueError


def _dates(row, key, data):
    if "temporal" not in data:
        return
    basis = "initiated_at" if key == "oa_workflow_sent_list" or data.get("collection") == "sent" else "processed_at"
    accepted = datetime.fromtimestamp(row["created"], timezone.utc).isoformat()
    supported = ("initiated_at", "processed_at") if key == _HISTORY and basis == "processed_at" else (basis,)
    normalized = normalize_oa_query_temporal(
        data["temporal"], accepted_at=accepted, default_date_basis=basis, supported_date_bases=supported)
    bounds = normalized["absoluteRange"]
    if key == _HISTORY:
        if bounds["start"] and bounds["end"]:
            data["temporal"] = dict(kind="absolute_range", date_basis=normalized["dateBasis"], **bounds)
    else:
        data.pop("temporal")
        data.update({name + "_date": value for name, value in bounds.items() if value})


def _arguments(row, state, key, args):
    if key == lists.PENDING and ("recheckRef" in args or "rowRefs" in args):
        return lists.recheck_arguments(state, args)
    data = dict(args)
    data.pop("readThrough", None)
    for name, alias in _RENAME.items():
        if alias not in data:
            continue
        source = results.resolve(state, data.pop(alias), alias)
        if source.get("displayExpires"):
            lists.check_locator(state, source)
        if name in {"target_ref", "affair_id"}:
            name = "target_ref" if key == _STATE else "affair_id"
            if key != _STATE:
                data["collection"] = source["collection"]
                if data.pop("continueText", False):
                    if not source.get("next"):
                        raise ValueError
                    data.update(source["next"])
                if key == _OPINIONS and state["route"].get("autonomy"):
                    if data.pop("continueOpinions", False):
                        if not source.get("nextOpinions"):
                            raise ValueError
                        data.update(source["nextOpinions"])
                    else:
                        data["opinion_offset"] = 0
        if name == "group_id" and source["group_type"] != data.get("group_type", "private"):
            raise PermissionError
        if not source.get(name):
            raise PermissionError
        data[name] = source[name]
    if key == _HISTORY or key in _DATE_LISTS:
        _dates(row, key, data)
    return data


def list_only(state, key, args):
    if key == _HISTORY:
        return args.get("list_only") is True and "selection" not in args
    if key == _NEXT:
        return results.resolve(state, args["cursorRef"], "cursorRef").get("list_only") is True
    return False


def preflight(service, subject, credential, row, state, key, args):
    validate(key, args)
    limits = state.get("limits", {})
    if ((limits.get("noFetch") and key != _PROGRESS)
            or ((args.get("readThrough") or "continueOpinions" in args) and not state["route"].get("autonomy"))):
        raise PermissionError
    if limits.get("previewOnly") and key in _MAY_MARK_READ:
        if not state["route"].get("autonomy") or not list_only(state, key, args):
            raise PermissionError
    if state["route"].get("oa") is not True or row["subject"] != subject:
        raise PermissionError
    _authorize(service, subject, credential, {_scope(key)})
    data = _arguments(row, state, key, args)
    _require(service, subject, key, data)
    return data


def history_stop(service, row, state, args):
    """Check execution ownership before consuming an existing history cursor."""
    obj = results.resolve(state, args["cursorRef"], "cursorRef")
    task, origin = obj.get("task"), obj.get("origin")
    owner = row["subject"]
    if task:
        from .host_contract import HostLeaseConflict
        try:
            original = service.tasks.get_task(task["task_id"], user_subject=owner)
            endpoint = original["origin_endpoint_id"]
            from . import conversations as conv
            with service.tasks._connect() as db:
                route = conv.endpoints(db, owner).get(endpoint)
            if not route or route["hostType"] != "pi":
                raise PermissionError
            service.host_contract.assert_coordinator_lease(
                task_id=task["task_id"], user_subject=owner, host_instance_id=route["instanceId"],
                expected_version=task["expected_lease_version"])
        except (HostLeaseConflict, PermissionError, ValueError, KeyError, TypeError):
            return dict(status="unavailable", executed=False, submitted=False,
                        message="原历史查询的执行期限已过或入口不可用，未读取。请核对已有结果及原查询范围。")
        if endpoint == row["endpoint"] and row["host"] == "pi":
            return None
    elif row["host"] != "pi":
        return None
    name = "原查询入口"
    if origin:
        name = {"nanobot": "NanoBot", "openclaw": "OpenClaw", "pi": "Pi"}.get(origin[0], "原宿主")
        name += " 私聊" if origin[1] == "telegram" else " 网页"
    return dict(status="unavailable", executed=False, submitted=False,
                message=f"此次未读取。请回到 {name} 的原会话继续这次历史查询，无需重新查询。")


def _query_task(service, host, row, key, state, args, call_id):
    """Use an owner-bound task and coordinator lease, never accept model-supplied task IDs."""
    subject = row["subject"]
    context = dict(user_subject=subject, registration=host, endpoint_id=row["endpoint"])
    if key == _NEXT:
        task = results.resolve(state, args["cursorRef"], "cursorRef")["task"]
    else:
        endpoint = service.validate_host_call_context(**context)["endpoint"]
        with store_transaction(service.tasks) as db:
            created, reused = service.tasks.ensure_task(
                user_subject=subject, agent_host=host["agentHost"], host_task_key=f"native-oa:{row['id']}:{call_id}",
                origin_endpoint_id=row["endpoint"], active_conversation_ref=endpoint["conversation_ref"],
                title="查询 OA 待办" if key == "oa_workflow_pending_list" else "查询 OA 流程历史", connection=db)
            if reused:
                raise PermissionError
            lease = service.host_contract.acquire_coordinator_lease(
                task_id=created["task_id"], user_subject=subject, host_instance_id=host["hostInstanceId"],
                agent_host=host["agentHost"], lease_seconds=600, connection=db)
            if key == "oa_workflow_pending_list":
                register_task(db, row, host, created["task_id"], "query", lease["version"])
            task = {"task_id": created["task_id"], "expected_lease_version": lease["version"]}
    current = service.validate_host_call_context(**context, **task, require_coordinator_lease=True)
    if current["task"]["origin_endpoint_id"] != row["endpoint"]:
        raise PermissionError
    return task


def execute(service, host, credential, row, state, key, args, call_id, *, before_page=None):
    subject, route = row["subject"], state["route"]
    if route["host"] != host["agentHost"]:
        raise PermissionError
    before_session = service.sessions.find(user_subject=subject, system_id="oa") or {}
    before_grant = (service.user_grants.get(subject) or {}).get("revision")
    before = pin(service, subject, credential, route)
    data = preflight(service, subject, credential, row, state, key, args)
    login = {"status": "login_required", "nextStep": "登录 OA"}
    if key == _LOGIN:
        return login
    from . import conversation_tool_proposal as proposal
    pending = key == "oa_workflow_pending_list" and bool(proposal.PENDING.keys() & state.get("index", {}).keys())
    if key == lists.PENDING and route.get("autonomy"):
        lists.begin_refresh(state, args)
    task = None
    if key == _STATUS:
        response = service.session_status(user_subject=subject, system_id="oa")
    elif key == _PROGRESS:
        response = {"status": "succeeded", "result": read_progress(service.db_path, user_subject=subject)}
    else:
        if pending or host["agentHost"] == "pi" and key in {_HISTORY, _NEXT}:
            task = _query_task(service, host, row, key, state, args, call_id)
        if before_page:
            before_page(data, task)
        response = service.invoke(
            user_subject=subject, capability_name=_READS[key], arguments=data, request_id=call_id,
            host_type=host["agentHost"], host_instance_id=host["hostInstanceId"], host_run_id=row["run"],
            origin_endpoint_id=row["endpoint"], task_id=task["task_id"] if task else None,
            **({"idempotency_key": call_id} if before_page else {}))
    if pending:
        service.finish_host_task(user_subject=subject, task_id=task["task_id"],
                                 outcome="succeeded" if response["status"] == "succeeded" else "failed")
    _authorize(service, subject, credential, {_scope(key)})
    _require(service, subject, key, data)
    status = response.get("status")
    after = pin(service, subject, credential, route)
    if before != after:
        code = (response.get("error") or {}).get("code")
        expired = (status == "expired" if key == _STATUS else
                   status == "requires_user_action" and code == "LOGIN_REQUIRED")
        after_session = service.sessions.find(user_subject=subject, system_id="oa") or {}
        after_grant = (service.user_grants.get(subject) or {}).get("revision")
        if (expired and before_grant == after_grant
                and before_session.get("state") == "active" and before_session.get("session_id")
                and before_session.get("expected_principal_ref")
                and before_session.get("expected_principal_ref") == before_session.get("downstream_principal_ref")
                and type(before_session.get("authority_generation")) is int
                and after_session.get("session_id") == before_session.get("session_id")
                and after_session.get("state") == "expired"
                and after_session.get("expected_principal_ref") == before_session.get("expected_principal_ref")
                and after_session.get("downstream_principal_ref") == before_session.get("downstream_principal_ref")
                and after_session.get("authority_generation") == before_session.get("authority_generation") + 1):
            from .conversation_tool_field import ReadExpired
            raise ReadExpired(before, after, domain="oa")
        raise PermissionError
    if key == _STATUS:
        if status in {"expired", "new", "not_found", "logged_out"}:
            return login
        return {"status": "active" if status == "active" else "unavailable"}
    if status == "succeeded":
        raw = response["result"]
        if key == "oa_template_list":
            raw = service.user_grants.filter_templates(subject, raw)
            # Template ids are removed by project(). Preserve the alternatives
            # for each returned template before that information is lost.
            state["private"]["templateAccess"] = sorted({
                "any:" + "|".join(sorted(service.user_grants.template_permissions(item)))
                for item in raw["items"]})
        public = results.project(state, key, args, data, raw, task)
        if key == "oa_workflow_pending_list" and route.get("autonomy"):
            from . import service_events
            with service.tasks._connect() as db:
                service_events.digest_positions(service, db, row, raw["items"], public)
        if route.get("autonomy") and key in lists.KEYS:
            lists.capture(service, row, state, key, args, data, raw, public, task, response.get("operationId"))
        if not pending and task and raw.get("has_more") is False:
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
