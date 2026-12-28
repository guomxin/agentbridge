"""Closed function registry for shared native generation. Never dispatch arbitrary MCP names."""
from hashlib import sha256
import json
import os
import re

from . import conversation_skills as skills, conversation_tasks as tasks
from . import conversation_tool_resources as resources
from .chat_mirror import public_mirror_text

NAVIGATION = {"discover", "describe", "read_result"}

ROUTES = "AGENTBRIDGE_CONVERSATION_TOOL_ROUTES"
PROFILE = "agentbridge_server_profile"
CATALOG = "agentbridge_skill_catalog"
DETAIL = "agentbridge_skill_get"
MAPPING = {"host": "agentHost", "instance": "hostInstanceId", "version": "hostVersion"}
ROUTE_KEYS = {"model", "mode", "protocol"}
FIELDS = {*MAPPING, *ROUTE_KEYS, "subject", "channel"}


def encode(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, allow_nan=False, separators=(",", ":")).encode()


def digest(value):
    return sha256(encode(value)).hexdigest()


SWITCHES = {"yuque", "database", "freeSql", "oa", "smartlight", "taihua", "operations",
            "reports", "files", "watches", "watchCreate", "links", "navigation",
            "trustedPrepare", "trustedCards", "authoring", "authoringManage", "plans", "planManage"}
ROUTE_OPTIONS = SWITCHES | {"autonomy"}
ASSISTANT_DOMAINS = ("authoring", "plans")
LABELS = {"yuque": "语雀公共知识库", "database": "数据库", "oa": "OA", "smartlight": "智慧照明",
          "taihua": "泰华", "operations": "本人操作", "authoring": "助手创作", "plans": "任务计划"}
TOPICS = {"yuque": r"语雀|yuque", "database": r"数据库|日志库|SQL|人员编号",
          "oa": r"待办|审批|致远|已办|已发|关注|证照|营业执照|会议室|通讯录|私人联系人|(?<![a-z])oa(?![a-z])",
          "smartlight": r"照明|路灯|灯杆|告警|单灯|巡检(?:日志|任务)|能耗|维修记录|控制柜|电测记录|smartlight|RTU",
          "taihua": r"泰华|taihua",
          "operations": r"操作(?:记录|历史|状态|编号)|operation[_ -]?id"}


# SQL may only be retained in sealed execution and short-lived export state.
# Keep raw statements out of the shared prompt, answer and public receipts.
_STATEMENT = re.compile(
    r"(?<![A-Za-z0-9_])(?:select(?=\s|/\*|\()|with\s+(?:recursive\s+)?[\w\"]+\s+as\s*\("
    r"|delete\s+from\b|insert\s+into\b|update\s+[^\s]+\s+set\b|drop\s+table\b)", re.I)
_FENCED = re.compile(r"```(?:postgresql|postgres|sql)\b\s*(.*?)```", re.S | re.I)


def unquoted(prompt):
    return re.sub(r'```.*?```|`[^`]*`|“[^”]*”|‘[^’]*’|「[^」]*」|《[^》]*》|"[^"]*"|\'[^\']*\'', "", prompt, flags=re.S)


_SYSTEMS = {
    "oa": r"(?:致远(?:oa)?|oa)", "yuque": r"(?:语雀|yuque)(?:公共知识库|知识库)?",
    "smartlight": r"(?:智慧照明|照明|smartlight)", "taihua": r"(?:泰华|taihua)",
    "database": r"(?:数据库|日志库|database)",
}
# Reading a listing must never silently opt in to an object's detail,
# a file, or an action. Only reviewed collection reads may enter this view.
_LISTINGS = frozenset("""
    oa_addressbook_organization_tree oa_addressbook_group_list oa_addressbook_person_search
    oa_addressbook_private_contact_search oa_certificate_search oa_meeting_room_availability_list
    oa_meeting_room_my_applications_list oa_template_list oa_workflow_pending_list
    oa_workflow_done_list oa_workflow_sent_list oa_workflow_tracked_list
    smartlight_asset_search smartlight_alarm_list smartlight_energy_record_list
    smartlight_inspection_log_list smartlight_inspection_task_list smartlight_lamp_alarm_list
    smartlight_lamp_status_list smartlight_lamppost_list smartlight_maintenance_record_list
    smartlight_off_hours_current_list smartlight_rtu_leakage_alarm_list smartlight_rtu_status_list
    taihua_project_search taihua_work_log_my_list taihua_work_log_team_list
    yuque_document_catalog yuque_document_search yuque_public_books_list
""".split())


def local_preview(route, message):
    from .conversation_tool_constraints import compile_limits
    return bool(compile_limits(route, message).get("preview"))


def read_scope(message):
    from .conversation_tool_constraints import compile_limits
    return frozenset(compile_limits({"autonomy": True}, message).get("sources", ())) or None


def statement(text):
    fenced = _FENCED.search(text)
    if fenced:
        return fenced.group(1).strip()
    match = _STATEMENT.search(text)
    if match:
        return text[match.start():].strip().rstrip("。；`").strip()


def topic(message):
    if statement(message):
        return "database"
    for name in ASSISTANT_DOMAINS:
        if _adapter(name).topic(message):
            return name
    # A system qualifying "my operation history" is a receipt filter. Leave
    # separate business requests in the text so mixed requests stay ambiguous.
    message = re.sub(
        r"(?:致远(?:\s*oa)?|泰华|语雀|(?:智慧)?照明|(?<![a-z])(?:oa|taihua|yuque|smartlight))"
        r"\s*(?:系统\s*)?(?:的\s*)?(?=" + TOPICS["operations"] + ")",
        "", message, flags=re.I)
    matches = [name for name, pattern in TOPICS.items() if re.search(pattern, message, re.I)]
    # CSV is also an output format of OA and Smartlight. It must not turn an
    # explicitly named source into a mixed request or drop its bound history.
    if not matches and re.search("工时|填报|CSV", message, re.I):
        return "database"
    return matches[0] if len(matches) == 1 else None


FILE_KEYS = {"oa_addressbook_export", "smartlight_report_export",
             "oa_certificate_prepare_download", "oa_certificate_prepare_downloads"}
WATCH_KEYS = {"agentbridge_business_watch_" + action for action in ("create", "get", "list", "update")}


def domain(key):
    if key.startswith("agentbridge_skill_authoring_"):
        return "authoring"
    if key.startswith("agentbridge_task_plan_"):
        return "plans"
    if key in WATCH_KEYS:
        return "oa"
    if key.startswith("agentbridge_operation_"):
        return "operations"
    prefix = key.partition("_")[0]
    return prefix if prefix in LABELS else "platform"


def _adapter(name):
    if name == "database":
        from . import conversation_tool_database as adapter
    elif name == "oa":
        from . import conversation_tool_oa as adapter
    elif name in ("taihua", "smartlight"):
        from . import conversation_tool_field as adapter
    elif name == "operations":
        from . import conversation_tool_operations as adapter
    elif name == "authoring":
        from . import conversation_tool_authoring as adapter
    elif name == "plans":
        from . import conversation_tool_plans as adapter
    else:
        raise PermissionError
    return adapter


def _adapter_for_key(key):
    from . import conversation_tool_proposal as proposal
    if key in proposal.KEYS:
        return proposal
    if key in WATCH_KEYS:
        from . import conversation_tool_watches as adapter
        return adapter
    if key in FILE_KEYS:
        from . import conversation_tool_files as adapter
        return adapter
    return _adapter(domain(key))


def legacy_request(message, route):
    if route.get(topic(message)):
        return False
    if (route.get("links") and route.get("database") and route.get("taihua")
            and re.search(TOPICS["database"], message, re.I) and re.search(TOPICS["taihua"], message, re.I)
            and "项目" in message and not re.search(TOPICS["oa"], message, re.I)):
        return False
    # Preserve pending / work-log and materials-only lanes during staged rollout.
    return bool(re.search(r"待办|审批|泰华|日志|致远|(?<![a-z])oa(?![a-z])", message, re.I)
                and not re.search(r"语雀|yuque", message, re.I))


def _compatibility(config, subject):
    """Resolve the vetted deployment matrix for the authenticated principal only.

    V1 arrays retain exact subject-bound routes. V2 requires an explicit rollout
    scope (omitting the allowlist must never accidentally enable all accounts).
    Per-call grants, registration, epoch and channel membership still apply.
    """
    if isinstance(config, list):
        return config
    if (not isinstance(config, dict) or set(config) != {"version", "subjects", "routes"}
            or type(config["version"]) is not int or config["version"] != 2
            or not isinstance(config["routes"], list) or not isinstance(subject, str) or not subject.strip()):
        return []
    scope = config["subjects"]
    if scope != "registered":
        if (not isinstance(scope, list) or not all(isinstance(s, str) and s.strip() == s and s for s in scope)
                or len(set(scope)) != len(scope) or subject not in scope):
            return []
    rows, seen = [], set()
    for rule in config["routes"]:
        if (not isinstance(rule, dict) or "subject" in rule
                or not all(isinstance(rule.get(k), str) for k in FIELDS - {"subject"})):
            return []
        selector = tuple(rule[k] for k in sorted(FIELDS - {"subject"}))
        if selector in seen:
            return []
        seen.add(selector)
        rows.append({"subject": subject, "autonomy": True, **rule})
    return rows


def extended_authoring(route, binding):
    # A verified v2 binding can serve the same Central authoring contracts
    # over all three native adapters. Legacy exposure remains unchanged.
    host = route.get("host")
    return (host == binding.get("agentHost") and host in {"openclaw", "nanobot", "pi"}
            and (host == "openclaw" or route.get("autonomy") is True))


def matches_prior_route(route, stored_hash):
    """Read historical proofs only. Never use compatibility hashes to run a step."""
    if digest(route) == stored_hash:
        return True
    return (route.get("autonomy") is True
            and digest({k: v for k, v in route.items() if k != "autonomy"}) == stored_hash)


def approved(subject, host):
    try:
        routes = json.loads(os.environ.get(ROUTES, "[]"))
    except (ValueError, RecursionError):
        return []
    routes = _compatibility(routes, subject)
    matches = []
    for item in routes:
        if (not isinstance(item, dict) or set(item) - ROUTE_OPTIONS != FIELDS
                or any(not isinstance(item[k], str) or not item[k].strip() for k in FIELDS)
                or any(type(item.get(k, False)) is not bool for k in ROUTE_OPTIONS)
                or item.get("authoringManage") and not item.get("authoring")
                or item.get("planManage") and not item.get("plans")
                or item.get("freeSql") and not item.get("database") or item["mode"] != "nativeStep"
                or item["protocol"] not in ("chat", "responses") or item["channel"] not in ("web", "telegram")
                or item["host"] not in ("nanobot", "pi", "openclaw")):
            return []
        if item["subject"] == subject and all(item[k] == host.get(field) for k, field in MAPPING.items()):
            matches.append(item)
    return matches


def select(row, host, version, route):
    if type(version) is not int or version != 1 or not isinstance(route, dict) or set(route) != ROUTE_KEYS:
        return None
    matches = [r for r in approved(row["subject"], host)
               if r["channel"] == row["channel"] and all(r[k] == route[k] for k in ROUTE_KEYS)]
    return matches[0] if len(matches) == 1 else None


def verify(service, subject, host, token):
    if not skills._authorized(service, subject, token, host):
        raise PermissionError
    # The outer host request handles liveness. This recheck runs inside the
    # turn writer, so a second connection must not try to update last_seen_at.
    service.require_host_registration(user_subject=subject, agent_host=host["agentHost"],
                                      host_instance_id=host["hostInstanceId"],
                                      host_version=host["hostVersion"], minimum_level="L3",
                                      touch_last_seen=False)
    tasks._authorize(service, subject, token, set())


def _tool(name, description, required=(), **fields):
    return dict(name=name, description=description,
                parameters=dict(type="object", properties=fields, required=list(required), additionalProperties=False))


_TEXT = {"type": "string", "minLength": 1, "maxLength": 256}
_BASE = (
    _tool(PROFILE, "查看当前可用的业务范围。"),
    _tool(CATALOG, "查看本人可用的业务助手和版本。"),
    _tool(DETAIL, "按目录中的 skill_id 查看助手模式。不会切换或启动助手。",
          ["skill_id"], skill_id=_TEXT, profile=_TEXT),
    _tool("discover", "遍历本轮授权函数，可按域或关键词筛选。先发现，再用 describe 加载所需函数。", domain=_TEXT, keywords={"type": "string", "maxLength": 256}),
    _tool("describe", "查看已授权函数的参数。", ["keys"],
          keys={"type": "array", "items": _TEXT, "minItems": 1, "uniqueItems": True}),
    _tool("read_result", "在本轮脱敏结果中选字段，按字符位置续读。翻页时保留 fields。",
          ["resultRef"], resultRef=_TEXT, offset={"type": "integer", "minimum": 0},
          fields={"type": "array", "items": _TEXT, "minItems": 1, "uniqueItems": True}),
)


def definitions(service, subject, token, route, *, message=None, limits=None):
    from .conversation_tool_constraints import compile_limits
    if limits is None:
        limits = compile_limits(route, message)
    preview = []
    if limits.get("preview"):
        from . import conversation_tool_proposal as proposal
        preview = proposal.definitions(service, subject, token, route, preview_only=True)
        if not limits["sources"]:
            return preview
    scope = set(limits.get("sources", ()))
    listings = set(limits.get("listings", ()))
    if scope:
        route = {**route, **{k: False for k in SWITCHES - scope - {"navigation", "freeSql", "links"}}}
    tools = list(_BASE)
    if route.get("autonomy"):
        from copy import deepcopy
        position = next(i for i, t in enumerate(tools) if t["name"] == "discover")
        entry = tools[position] = deepcopy(tools[position])
        entry["parameters"]["properties"]["offset"] = dict(type="integer", minimum=0)
        entry["description"] += "保持筛选条件，使用 nextOffset 翻页。"
    if route.get("yuque"):
        from . import conversation_tool_yuque
        tools.extend(conversation_tool_yuque.definitions(service, subject, token))
    for name in ("database", "oa", "smartlight", "operations", *ASSISTANT_DOMAINS):
        if route.get(name) or name == "smartlight" and route.get("taihua"):
            for tool in _adapter(name).definitions(service, subject, token, route):
                if not route.get(domain(tool["name"])):
                    raise PermissionError
                tools.append(tool)
    for switch, keys in (("files", FILE_KEYS), ("watches", WATCH_KEYS)):
        if route.get(switch) and any(route.get(domain(k)) for k in keys):
            adapter = _adapter_for_key(next(iter(keys)))
            for tool in adapter.definitions(service, subject, token, route):
                if tool["name"] not in keys or not route.get(domain(tool["name"])):
                    raise PermissionError
                tools.append(tool)
    if route.get("autonomy"):
        from . import conversation_tool_analysis, conversation_tool_context
        tools.append(resources.definition(_tool))
        tools.extend(conversation_tool_analysis.definitions())
        tools.extend(conversation_tool_context.definitions())
        if route.get("trustedPrepare"):
            from . import conversation_tool_proposal as proposal
            tools.extend(proposal.definitions(service, subject, token, route))
    if scope:
        from .conversation_tool_scope import independent
        tools = [t for t in tools if (k := t["name"]) in NAVIGATION | {"analyze_results"}
                 or domain(k) in scope and (domain(k) not in listings or k in _LISTINGS)
                 and (independent({"key": k, "args": {}}) or k == "database_execute")]
    if route.get("links") and (not scope or len(scope) > 1 and listings != scope):
        from . import conversation_tool_links as links
        tools.extend(links.definitions({t["name"] for t in tools}, autonomous=route.get("autonomy", False)))
    if route.get("autonomy"):
        from .conversation_tool_scope import refresh_schema
        tools = [refresh_schema(t) for t in tools]
    tools.extend(preview)
    if len({t["name"] for t in tools}) != len(tools):
        raise PermissionError
    return tools


def audience(service, token, tools, route, message):
    # Use exact function grants on the receiving endpoint. An explicit change of
    # topic also starts a fresh business scope, without discarding ordinary chat.
    keys = {t["name"] for t in tools}
    result = dict(keys=keys, freeSql=route.get("freeSql", False), topic=None if route.get("autonomy") else topic(message))
    if route.get("autonomy"):
        result["autonomy"] = True
    if route.get("links") and not route.get("autonomy"):
        from . import conversation_tool_choices as choices
        if choices.selection(message):
            # The explicit destination is not a new conversation topic. Only
            # a verified previous list can supply an argument on this path.
            result["topic"] = None
            result["choice"] = True
    if "agentbridge_operation_list" in keys:
        result["operations"] = pin(service, route["subject"], token, "operations", route["host"])
    return result


def pin(service, subject, token, scope, host):
    if scope == "yuque":
        from . import conversation_tool_yuque
        service.user_grants.require(subject, "yuque.content.read")
        tasks._authorize(service, subject, token, {"yuque:read"})
        return conversation_tool_yuque.pin(service, subject)
    name = "database" if scope == "freeSql" else scope
    route = {"host": host, name: True, "freeSql": scope == "freeSql"}
    return _adapter(name).pin(service, subject, token, route)


def preflight(service, token, row, state, calls):
    from . import conversation_tool_progress, conversation_tool_proposal
    conversation_tool_progress.preflight(state, calls)
    if state.get("private", {}).get("mediaLookup"):
        from . import conversation_media_lookup
        conversation_media_lookup.check(state, calls)
    # Cross-system reads are isolated resolve_object calls. Ordinary tools
    # cannot pass document text or arbitrary query results to another system.
    names = {domain(c["key"]) for c in calls} - {"platform"}
    if len(names) > 1 or (not state["route"].get("autonomy")
                          and state.get("domain") and names - {state["domain"]}):
        raise ValueError
    for call in calls:
        key, args = call["key"], call["args"]
        name = domain(key)
        if len(calls) > 1 and key.endswith(("_session_login", "_session_status")):
            raise ValueError
        if key == "describe" and names and any(domain(k) not in names | {"platform"} for k in args["keys"]):
            raise ValueError
        if key == "resolve_object":
            from . import conversation_tool_links as links
            if len(calls) != 1:
                raise ValueError
            links.mapping(state, args)
            if state.get("choice"):
                return state["choice"]["scope"]
        if name in ("platform", "yuque"):
            continue
        adapter = _adapter_for_key(key)
        if (len(calls) > 1 and key in getattr(adapter, "SINGLE_ONLY", ())
                and not (adapter is conversation_tool_proposal and args.get("mode") == "preview")):
            raise ValueError
        if name == "oa" or name in ASSISTANT_DOMAINS or key in FILE_KEYS or key in conversation_tool_proposal.KEYS:
            adapter.preflight(service, row["subject"], token, row, state, key, args)
        elif name in ("smartlight", "taihua"):
            adapter.validate_source(state, key, args)
    if len(calls) > 1 and names & {"database", "operations"}:
        name, = names
        members = [c for c in calls if domain(c["key"]) == name]
        if name == "database":
            _adapter(name).preflight_group(service, token, row, state, members)
        else:
            _adapter(name).preflight_group(state, members)
    if names:
        name = names.pop()
        if name == "database" and any(c["args"].get("capability") == "database.free.read"
                or c["args"].get("capability") in {"database.report.export", "database.report.download"}
                and _adapter(name).free_sql_report(state, c["args"]) for c in calls):
            return "freeSql"
        if not all(c["key"].endswith("_session_login") for c in calls):
            return name


def free_sql_listing(key, output):
    # Only the returned page determines whether this listing disclosed a
    # free-SQL source. A different source may allow templates alone.
    if key != "database_capabilities" or output.get("status") != "succeeded":
        return False
    return any(cap["name"] == "database.free.read" for source in output["result"].get("sources", ())
               for cap in source["capabilities"])


def revision(service, subject, token, route, tools):
    # The same schema can describe two different databases. Bind the initial
    # catalog to the actual sources and grant revisions, even before discovery.
    parts = [service.skill_catalog_stamps(subject), tools]
    if any(t["name"] == "database_execute" for t in tools):
        parts.append(_adapter("database").pin(service, subject, token, route))
    return digest(parts)


def validate(tools, key, args):
    if key not in tools or not isinstance(args, dict):
        raise ValueError
    if key == "inspect_material":
        from . import conversation_media_lookup
        return conversation_media_lookup.validate_inspect(args)
    if key.startswith("yuque_"):
        from . import conversation_tool_yuque
        conversation_tool_yuque.validate(key, args)
        return
    if key == "analyze_results":
        from . import conversation_tool_analysis
        return conversation_tool_analysis.validate(key, args)
    if key in ("search_context", "read_context"):
        from . import conversation_tool_context
        return conversation_tool_context.validate(key, args)
    if domain(key) != "platform":
        _adapter_for_key(key).validate(key, args)
        return
    spec = tools[key]["parameters"]
    if set(args) - spec["properties"].keys() or not set(spec["required"]) <= args.keys():
        raise ValueError
    for field, value in args.items():
        if field in ("offset", "rowIndex"):
            if type(value) is not int or value < 0:
                raise ValueError
        elif key == "resolve_object" and field == "options":
            from .conversation_tool_links import _OPTIONS
            if (not isinstance(value, dict) or value.keys() - _OPTIONS.keys()
                    or any(type(v) is not (int if _OPTIONS[k]["type"] == "integer" else str)
                           for k, v in value.items())):
                raise ValueError
        elif field == "fields":
            if (not isinstance(value, list) or not value
                    or any(not isinstance(k, str) or not 1 <= len(k) <= 256 for k in value)
                    or len(set(value)) != len(value)):
                raise ValueError
        elif field == "keywords" and value == "":
            continue
        elif field == "keys":
            if (not isinstance(value, list) or not value or any(not isinstance(k, str) or k not in tools for k in value)
                    or len(set(value)) != len(value)):
                raise ValueError
        elif not isinstance(value, str) or not value.strip() or len(value) > 256:
            raise ValueError


def checkpoint_reader(refs, *, paging=False):
    """Project only the sealed references on this turn. Leave the catalog stamp unchanged."""
    fields = dict(resultRef={"type": "string", "enum": sorted(refs)})
    description = "读取上次暂停时保存的只读结果。必须先读取再回答。每次只传一条给定的 resultRef。"
    if paging:
        fields["offset"] = {"type": "integer", "minimum": 1}
        description = "读取另一条已保存结果时只传 resultRef。仅续读同一结果时加上 offset，值取上次返回的 nextOffset。"
    return _tool("read_result", description, ["resultRef"], **fields)


def visible(state):
    from .conversation_tool_scope import enabled
    result = _visible(state)
    if state.get("route", {}).get("autonomy") and not enabled(state):
        # Media and legacy continuation calls have exact argument contracts.
        # Leave the sealed, revision-bound catalog untouched.
        result = result.copy()
        for key, entry in result.items():
            params = entry.get("parameters", {})
            if "refresh" in params.get("properties", {}):
                fields = {k: v for k, v in params["properties"].items() if k != "refresh"}
                result[key] = dict(entry, parameters=dict(params, properties=fields))
    return result


def _visible(state):
    if state.get("previewOnly"):
        return state["index"]
    if state.get("independentOnly"):
        from .conversation_tool_scope import independent
        local = NAVIGATION | {"analyze_results", resources.LIST, "resolve_object"}
        return {k: t for k, t in state["index"].items()
                if k in local or independent({"key": k, "args": {}})
                or k == "database_execute" and state.get("sourceScope")}
    if state.get("private", {}).get("mediaLookup"):
        from . import conversation_media_lookup
        return conversation_media_lookup.visible(state)
    analysis = state.get("analysis") or {}
    if analysis.get("mode") == "count":
        key = "smartlight_rtu_status_list"
        remaining = [p for p in range(1, analysis["pages"] + 1) if str(p) not in analysis["counts"]]
        spec = _tool(key, "查询未统计的页，每页只查一次。", ["page", "size"],
                     page=dict(type="integer", enum=remaining), size=dict(type="integer", enum=[analysis["size"]]))
        return {key: spec} if remaining and key in state["index"] else {}
    if analysis.get("mode") == "resume" and analysis.get("readKeys") and not analysis.get("expand"):
        return {"read_result": checkpoint_reader(analysis["readKeys"], paging=bool(analysis.get("read")))}
    if state.get("analysisTools") is not None:
        return {k: t for k, t in state["index"].items() if k in state["analysisTools"]}
    if state.get("indexSummaryOnly"):
        # Shared native sessions require a nonempty initial tool set. No
        # result references from an earlier generation are valid here.
        return {"read_result": state["index"]["read_result"]}
    if state.get("choice"):
        allowed = {"read_result"} if state["private"].get("selectedResult") else {"resolve_object"}
        return {k: t for k, t in state["index"].items() if k in allowed}
    if state["route"].get("autonomy"):
        return state["index"]
    if state.get("private", {}).get("joined"):
        return {k: t for k, t in state["index"].items() if k in {"resolve_object", "read_result"}}
    return {k: t for k, t in state["index"].items()
            if not state.get("domain") or domain(k) in ("platform", state["domain"])}


def execute(service, host, token, row, state, key, args, call_id, check_current):
    subject = row["subject"]
    tools = visible(state)
    validate(tools, key, args)
    if key == "inspect_material":
        from . import conversation_media_lookup
        return conversation_media_lookup.inspect_material(state, args)
    if key == "analyze_results":
        from . import conversation_tool_analysis
        output = conversation_tool_analysis.execute(state, args)
        if args.get("rightRef"):
            output["result"]["match"] = dict(operation="join")
        return output
    if key == resources.LIST:
        return resources.list_results(state, args)
    if key in ("search_context", "read_context"):
        from . import conversation_tool_context
        state["private"]["contextSource"] = True
        return conversation_tool_context.execute(service, row, state, key, args, token=token)
    if key.startswith("yuque_"):
        from . import conversation_tool_yuque
        return conversation_tool_yuque.execute(service, host, token, row, key, args, call_id)
    if domain(key) == "database":
        return _adapter("database").execute(service, host, token, row, state, key, args, call_id,
                                            before_query=check_current)
    if domain(key) in ASSISTANT_DOMAINS:
        return _adapter_for_key(key).execute(service, host, token, row, state, key, args, call_id,
                                             check_current=check_current)
    if domain(key) != "platform":
        return _adapter_for_key(key).execute(service, host, token, row, state, key, args, call_id)
    if key == "resolve_object":
        from . import conversation_tool_links as links
        return links.execute(service, host, token, row, state, args, call_id)
    if key == "discover":
        keyword = args.get("keywords", "").casefold()
        entries = [dict(name=k, description=t["description"], domain=domain(k))
                   for k, t in tools.items()
                   if args.get("domain", domain(k)) == domain(k) and keyword in (k + t["description"]).casefold()]
        if state["route"].get("autonomy"):
            result = resources.bounded_page(sorted(entries, key=lambda i: i["name"]), args.get("offset", 0))
            if result["nextOffset"] is None:
                del result["nextOffset"]
            return result
        return {"items": entries}
    if key == "describe":
        # Schemas are installed on the next native request. Avoid duplicating
        # entire schemas inside the message on small model windows.
        return {"items": [dict(name=k, description=tools[k]["description"]) for k in args["keys"]]}
    if key == "read_result":
        return page(state, args["resultRef"], args.get("offset", 0), fields=args.get("fields"))
    service.user_grants.require_tool(subject, key, args)
    if key == PROFILE:
        return {"domains": ["业务助手"] + [label for name, label in LABELS.items()
                                          if any(domain(k) == name for k in tools)]}
    if key not in (CATALOG, DETAIL):
        raise PermissionError
    entries = skills.shared_catalog(service, subject)["items"]
    projected = [dict(id=i["id"], name=public_mirror_text(i["name"]) or i["id"],
                      version=i["version"], profiles=sorted(i["profiles"]))
                 for i in entries]
    if key == CATALOG:
        return {"items": projected}
    for entry, item in zip(entries, projected, strict=True):
        if item["id"] == args["skill_id"] and ("profile" not in args or args["profile"] in item["profiles"]):
            return dict(item=item, description=public_mirror_text(entry["description"]) or "",
                        modes=[dict(profile=name, description=public_mirror_text(mode.get("description")) or "",
                                    needsSource=bool(mode.get("needs_source")), sourceCount=len(mode.get("sources") or []))
                               for name, mode in entry["profiles"].items() if args.get("profile", name) == name])
    raise ValueError


def page(state, ref, offset, size=4096, fields=None):
    value = state["refs"].get(ref)
    if value is None:
        raise ValueError
    parsed = json.loads(value)
    body = parsed.get("result", parsed)
    if not isinstance(body, dict):
        body = parsed
    collection = "rows" if "rows" in body else "items"
    rows = body.get(collection)
    if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
        rows = None
    analysis = state.get("analysis") or {}
    if analysis.get("mode") == "resume" and analysis.get("readKeys") and not analysis.get("expand"):
        if ref not in analysis["readKeys"] or fields is not None or offset >= len(value):
            raise ValueError
        end = min(len(value), offset + size)
        result = dict(source=analysis["readKeys"][ref], resultRef=ref, offset=offset, text=value[offset:end],
                      length=len(value), nextOffset=end if end < len(value) else None)
        # Count the full sealed projection even if its JSON spans multiple pages.
        # A requested page size or source-wide total is not evidence of rows returned.
        if rows is not None:
            result.update(returnedItemCount=len(rows))
        return result
    row_fields = {k for row in rows or [] for k in row}
    available = set(body) | row_fields
    if fields:
        if set(fields) - available:
            raise ValueError
        selected = {k: v for k, v in body.items() if k in fields}
        # A selected name can occur both in metadata and in every record.
        # Preserve both locations, projecting only requested record fields.
        if row_fields.intersection(fields) and (collection not in fields or set(fields) - body.keys()):
            selected[collection] = [{k: v for k, v in row.items() if k in fields} for row in rows]
        value = encode(selected).decode()
    if offset >= len(value):
        raise ValueError
    end = min(len(value), offset + size)
    result = dict(resultRef=ref, availableFields=sorted(available), fields=fields,
                  offset=offset, text=value[offset:end], length=len(value),
                  nextOffset=end if end < len(value) else None)
    if rows is not None and state.get("route", {}).get("autonomy"):
        result["returnedItemCount"] = len(rows)
    return result
