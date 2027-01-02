"""Closed function registry for shared native generation. Never dispatch arbitrary MCP names."""
from hashlib import sha256
import json
import os
import re

from . import conversation_skills as skills, conversation_tasks as tasks
from . import conversation_tool_resources as resources
from .chat_mirror import public_mirror_text
from .user_grants import UserGrants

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


def _input_binding(row, state, display):
    # Only the execution envelope holds the original question. Bind its
    # accepted hash, command body and limits to the exact history projection.
    return digest([row["id"], row["input_hash"], state.get("bodyHash"), state.get("limits", {}), display])


def bind_input(row, state, display):
    body = state["view"]["prompt"]
    if sha256(body.strip().encode()).hexdigest() != state.get("bodyHash", row["input_hash"]):
        raise PermissionError
    state["private"]["inputBinding"] = _input_binding(row, state, display)


def bound_input(row, state, *, signed=False):
    display = row["prompt"]
    binding = state["private"].get("inputBinding")
    if binding is not None and binding != _input_binding(row, state, display):
        return False
    # A signed follow-up retains only the projection. Older unbound offers
    # must still prove an exact, unredacted body, including /once receipts.
    if binding and (signed or state.get("confirmed")):
        return True
    body = display if signed else state["view"]["prompt"]
    return ((binding is not None or body == display)
            and sha256(body.strip().encode()).hexdigest() == state.get("bodyHash", row["input_hash"]))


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
_NON_SQL_TABLES = frozenset({
    "a", "an", "the", "this", "that", "these", "those", "my", "our", "your", "his", "her", "its", "their",
    "all", "any", "each", "every", "some", "no", "one", "two", "both", "more", "most", "other", "another",
    "above", "below", "here", "there", "list", "menu", "dropdown", "option", "options", "item", "items",
    "date", "dates", "time", "range", "available", "existing", "previous", "next", "following", "which",
})
_SQL_SELECT = re.compile(
    r"(?<![A-Za-z0-9_])select\b(?:\s+distinct\b)?\s+"
    r"(?:(?:\*|/\*.*?\*/|[^;。！？；]{1,400}?)\s+from\s+(?P<table>(?:[\w\"`]+\.)?[\w\"`]+)"
    r"|(?:count|sum|avg|min|max|coalesce|now|version|current_\w+)\s*\("
    r"|\d+(?:\.\d+)?\s+as\s+[\w\"`]+)",
    re.I | re.S,
)
_SQL_OTHER = re.compile(
    r"(?<![A-Za-z0-9_])(?:with\s+(?:recursive\s+)?[\w\"]+\s+as\s*\("
    r"|delete\s+from\s+(?:[\w\"`]+\.)?[\w\"`]+"
    r"|insert\s+into\s+(?:[\w\"`]+\.)?[\w\"`]+"
    r"|update\s+(?:[\w\"`]+\.)?[\w\"`]+\s+set\s+[\w\"`]+\s*="
    r"|drop\s+table\s+(?:if\s+exists\s+)?(?:[\w\"`]+\.)?[\w\"`]+)",
    re.I,
)
_FENCED = re.compile(r"```(?:postgresql|postgres|sql)\b\s*(.*?)```", re.S | re.I)


def unquoted(prompt):
    return re.sub(r'```.*?```|`[^`]*`|“[^”]*”|‘[^’]*’|「[^」]*」|《[^》]*》|"[^"]*"|\'[^\']*\'', "", prompt, flags=re.S)


def statement(text):
    fenced = _FENCED.search(text)
    if fenced:
        return fenced.group(1).strip()
    hits = []
    for match in _SQL_SELECT.finditer(text):
        table = match.group("table")
        if table is not None and "." not in table and table[0] not in ('"', "`") and table.lower() in _NON_SQL_TABLES:
            continue
        hits.append(match.start())
        break
    other = _SQL_OTHER.search(text)
    if other:
        hits.append(other.start())
    if hits:
        return text[min(hits):].strip().rstrip("。；`").strip()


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
    if key.startswith("agentbridge_operation_") or key in {"agentbridge_interaction_get", "agentbridge_task_cancel"}:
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


def _explicit_subjects(scope):
    return (isinstance(scope, list)
            and all(isinstance(s, str) and s and s.strip() == s for s in scope)
            and len(set(scope)) == len(scope))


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
    if scope != "registered" and (not _explicit_subjects(scope) or subject not in scope):
        return []
    rows, seen = [], set()
    for rule in config["routes"]:
        if (not isinstance(rule, dict) or "subject" in rule or rule.get("autonomy", True) is not True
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


def requires_autonomy(row, host):
    """Never treat a failed negotiation as an invitation to dispatch old business logic."""
    try:
        config = json.loads(os.environ.get(ROUTES, "[]"))
    except (ValueError, RecursionError):
        return True
    if isinstance(config, dict):
        # A V2 audience must use its verified routes, including after a host
        # upgrade. Only a valid, explicit exclusion preserves a staged V1 user.
        subjects = config.get("subjects")
        return not (set(config) == {"version", "subjects", "routes"} and type(config["version"]) is int
                    and config["version"] == 2 and isinstance(config["routes"], list)
                    and _explicit_subjects(subjects) and row["subject"] not in subjects)
    if not isinstance(config, list):
        return True
    return any(isinstance(r, dict) and r.get("autonomy") and r.get("subject") == row["subject"]
               and r.get("channel") == row["channel"] and r.get("host") == host.get("agentHost")
               and r.get("instance") == host.get("hostInstanceId") for r in config)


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
    _tool(PROFILE, "只回答有哪些业务域。不列具体能力，不校验单项权限，查询数据无需先调用。"),
    _tool(CATALOG, "查看本人可用的业务助手和版本。"),
    _tool(DETAIL, "按目录中的 skill_id 查看助手模式。不会切换或启动助手。",
          ["skill_id"], skill_id=_TEXT, profile=_TEXT, version=dict(type="string", minLength=1, maxLength=128)),
    _tool("discover", "查本轮授权函数。域内按空白分词，任一词命中即可。未加载的函数用 describe 加载。", domain=_TEXT, keywords={"type": "string", "maxLength": 256}),
    _tool("describe", "查看已授权函数的参数。", ["keys"],
          keys={"type": "array", "items": _TEXT, "minItems": 1, "uniqueItems": True}),
    _tool("read_result", "在本轮脱敏结果中选字段，按字符位置续读。翻页时保留 fields。",
          ["resultRef"], resultRef=_TEXT, offset={"type": "integer", "minimum": 0},
          fields={"type": "array", "items": _TEXT, "minItems": 1, "uniqueItems": True}),
)


def _available(key, limits):
    """Only intake options can restrict the catalog. Never use a model-supplied flag."""
    if not limits:
        return True
    from . import conversation_tool_oa as oa, conversation_tool_proposal as proposal
    local, preview, no_send = (limits.get(k) for k in ("noFetch", "previewOnly", "noSend"))
    if limits.get("noHistory") and key in {"read_context", "propose_memory", "agentbridge_interaction_get",
                                          "agentbridge_task_cancel", "agentbridge_task_plan_get",
                                          "agentbridge_task_plan_cancel", "agentbridge_task_plan_selection_preview",
                                          "agentbridge_task_plan_selection_prepare"}:
        return False
    if key in ("draft_document", "propose_memory"):
        return not preview
    if domain(key) == "authoring":
        return _adapter("authoring").permitted(key, limits)
    if key in proposal.KEYS:
        return True  # Local preview still works without business access.
    if local or preview or no_send:
        if key in FILE_KEYS or key.endswith("_session_login"):
            return False
        if key in {"agentbridge_task_plan_prepare", "agentbridge_task_plan_selection_prepare"}:
            return False
        if local or preview:
            if preview and not local and key in {oa._HISTORY, oa._NEXT}:
                return True  # list_only_schema plus the sealed cursor check in preflight
            if key in {"agentbridge_task_cancel", "agentbridge_task_plan_cancel"}:
                return False
            if key in oa._MAY_MARK_READ or key.endswith("_session_status"):
                return False
    if local and key == "database_execute":
        return not (preview or no_send)
    if local and key not in WATCH_KEYS and key != "oa_observation_progress":
        return domain(key) not in {"oa", "yuque", "smartlight", "taihua", "database"}
    return True


class _CatalogGrants(UserGrants):
    """Reuse the grant rules, with one subject and no writable store."""

    def __init__(self, grants, subject):
        self._subject = subject
        self._grant = grants.get(subject)

    def get(self, subject):
        if subject != self._subject:
            raise PermissionError
        return self._grant


class _CatalogAccess:
    """One synchronous schema build. Never returned to preflight or execution."""

    def __init__(self, service, subject, credential):
        self._service = service
        self._credential = credential
        self._identities = {}
        grants = getattr(service, "user_grants", None)
        self.user_grants = _CatalogGrants(grants, subject) if type(grants) is UserGrants else grants

    def __getattr__(self, name):
        return getattr(self._service, name)

    def _task_plan_authority_resolver(self, credential, scopes):
        if credential != self._credential:
            raise PermissionError
        key = frozenset(scopes)
        if key not in self._identities:
            resolver = self._service._task_plan_authority_resolver
            if not callable(resolver):
                raise PermissionError
            self._identities[key] = resolver(credential, scopes)
        return self._identities[key]


def definitions(service, subject, token, route, *, limits=None):
    service = _CatalogAccess(service, subject, token)
    limits = limits or {}
    if limits.get("previewOnly") or limits.get("noFetch") or limits.get("noSend"):
        route = dict(route, files=False, reports=bool(route.get("reports") and not (
            limits.get("previewOnly") or limits.get("noSend") or limits.get("noHistory"))))
    tools = list(_BASE)
    if route.get("autonomy"):
        from copy import deepcopy
        position = next(i for i, t in enumerate(tools) if t["name"] == "discover")
        entry = tools[position] = deepcopy(tools[position])
        entry["parameters"]["properties"]["offset"] = dict(type="integer", minimum=0)
        entry["description"] += "保持筛选条件，使用 nextOffset 翻页。"
        for i, tool in enumerate(tools):
            if tool["name"] in (CATALOG, DETAIL):
                spec = tools[i] = deepcopy(tool)
                spec["parameters"]["properties"]["source_id"] = _TEXT
                spec["description"] += ("可按有权来源筛选。按 id 和模式用 search_context(kind=method) 读取规范。" if tool["name"] == CATALOG else
                                        "用 display=list 列出该助手可选来源，按原题继续时用 search_context 的 source_id 或 displayPosition。")
    if route.get("yuque") and not limits.get("noFetch"):
        from . import conversation_tool_yuque
        tools.extend(conversation_tool_yuque.definitions(service, subject, token))
    for name in ("database", "oa", "smartlight", "operations", *ASSISTANT_DOMAINS):
        if limits.get("noFetch") and (name == "smartlight" or name == "database" and not route.get("reports")):
            continue
        if route.get(name) or name == "smartlight" and route.get("taihua"):
            for tool in _adapter(name).definitions(service, subject, token, route):
                if name == "oa" and limits.get("previewOnly"):
                    from . import conversation_tool_oa as oa
                    if tool["name"] in {oa._HISTORY, oa._NEXT}:
                        if not route.get("autonomy"):
                            continue
                        tool = oa.list_only_schema(tool)
                if not route.get(domain(tool["name"])):
                    raise PermissionError
                if name == "database" and limits.get("noFetch"):
                    from . import conversation_tool_reports as reports
                    cap = tool["parameters"]["properties"]["capability"]
                    cap["enum"] = sorted(set(cap["enum"]) & reports.CAPABILITIES)
                    if tool["name"] != "database_execute" or not cap["enum"]:
                        continue
                    tool["description"] = "仅复用有效 CSV 或领取已有文件。" + reports.GUIDE
                if tool["name"] == "agentbridge_interaction_get" and any(
                        limits.get(k) for k in ("noFetch", "previewOnly", "noSend")):
                    fields = tool["parameters"]["properties"]
                    allowed = {k: fields[k] for k in ("taskRef", "offset")}
                    description = "分页查看本人交互状态，续页传 offset，复核一项传 taskRef。"
                    if (not limits.get("noFetch") and not limits.get("previewOnly")
                            and "adoptOpinion" in fields.get("action", {}).get("enum", ())):
                        allowed.update(action=dict(type="string", enum=["adoptOpinion"]), opinion=fields["opinion"])
                        description += "带 taskRef 可提议将 opinion 回填原卡草稿，须本人确认。"
                    tool = dict(tool, description=description, parameters=dict(tool["parameters"], properties=allowed))
                tools.append(tool)
    for switch, keys in (("files", FILE_KEYS), ("watches", WATCH_KEYS)):
        if route.get(switch) and any(route.get(domain(k)) for k in keys):
            adapter = _adapter_for_key(next(iter(keys)))
            for tool in adapter.definitions(service, subject, token, route):
                if tool["name"] not in keys or not route.get(domain(tool["name"])):
                    raise PermissionError
                if switch == "watches":
                    tool = adapter.limited(tool, limits)
                    if not tool:
                        continue
                tools.append(tool)
    if route.get("autonomy"):
        from . import conversation_tool_analysis, conversation_tool_context
        tools.append(resources.definition(_tool))
        tools.extend(conversation_tool_analysis.definitions())
        tools.extend(conversation_tool_context.definitions(no_history=limits.get("noHistory")))
        if route.get("trustedPrepare"):
            from . import conversation_tool_proposal as proposal
            tools.extend(proposal.definitions(service, subject, token, route,
                                               preview_only=limits.get("previewOnly") or limits.get("noFetch")))
    elif route.get("links"):
        from . import conversation_tool_links as links
        tools.extend(links.definitions({t["name"] for t in tools}))
    if route.get("autonomy"):
        from .conversation_tool_scope import refresh_schema
        tools = [refresh_schema(t) for t in tools]
    tools = [t for t in tools if _available(t["name"], limits)]
    index = {t["name"]: t for t in tools}
    if len(index) != len(tools):
        raise PermissionError
    # Document the two lists together only after both passed authorization
    # and turn limits. The ordering is independent of the user's prompt.
    tracked = "oa_workflow_tracked_list"
    watches = "agentbridge_business_watch_list"
    if route.get("autonomy") and tracked in index and watches in index:
        tools.remove(index[watches])
        pos = tools.index(index[tracked])
        tools[pos:pos + 1] = [
            dict(index[watches], description="查询我关注的 OA 流程与提醒设置。只列本人已订阅的持续关注，续页保留状态筛选。"
                 f"OA 应用内手动标记跟踪的流程用 {tracked}。"),
            dict(index[tracked], description="仅查询本人在 OA 应用内手动标记为跟踪的流程。"
                 f"本人关注的 OA 流程与提醒设置用 {watches}。"),
        ]
    return tools


def audience(service, token, tools, route, message=None):
    # Use exact function grants on the receiving endpoint. An explicit change of
    # topic also starts a fresh business scope, without discarding ordinary chat.
    keys = {t["name"] for t in tools}
    result = dict(keys=keys, freeSql=route.get("freeSql", False), topic=None if route.get("autonomy") or not message else topic(message))
    if route.get("autonomy"):
        result["autonomy"] = True
    if "agentbridge_operation_list" in keys:
        result["operations"], scope = _adapter("operations").audience(service, route["subject"], token)
        if route.get("autonomy"):
            result["operationAudience"] = scope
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
    if state.get("analysis"):
        conversation_tool_progress.preflight(state, calls)
    if state.get("private", {}).get("mediaLookup"):
        from . import conversation_media_lookup
        conversation_media_lookup.check(state, calls)
    # Autonomous independent reads are preflighted one by one in scope.reserve.
    names = {domain(c["key"]) for c in calls} - {"platform"}
    if len(names) > 1 or (not state["route"].get("autonomy")
                          and state.get("domain") and names - {state["domain"]}):
        raise ValueError
    for call in calls:
        key, args = call["key"], call["args"]
        name = domain(key)
        if len(calls) > 1 and key.endswith(("_session_login", "_session_status")):
            raise ValueError
        if (key == "describe" and names and not state["route"].get("autonomy")
                and any(domain(k) not in names | {"platform"} for k in args["keys"])):
            raise ValueError
        if key == "resolve_object":
            from . import conversation_tool_links as links
            if len(calls) != 1:
                raise ValueError
            links.mapping(state, args)
            if state.get("choice"):
                return state["choice"]["scope"]
        if key == "yuque_document_read" and "resultRef" in args:
            from . import conversation_tool_yuque
            conversation_tool_yuque.origin(state, args)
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


def version(service, subject, route):
    if not route.get("autonomy"):
        return service.skill_catalog_stamps(subject)
    from .skill_catalog_version import permission_version
    return permission_version(service, subject)


def revision(service, subject, token, route, tools):
    # The same schema can describe two different databases. Bind the initial
    # catalog to the actual sources and grant revisions, even before discovery.
    # Native methods have individual version proofs. Other owners' catalog edits
    # must not invalidate an unchanged function snapshot.
    parts = [version(service, subject, route), tools]
    if any(t["name"] == "database_execute" for t in tools):
        parts.append(_adapter("database").pin(service, subject, token, route))
    return digest(parts)


def validate(tools, key, args):
    if key not in tools or not isinstance(args, dict):
        raise ValueError
    # Check the offered wire format before an adapter tries to resolve a
    # reference. A well-formed reference still needs its original receipt.
    properties = tools[key].get("parameters", {}).get("properties", {})
    for field, value in args.items():
        rule = properties.get(field, {})
        if "pattern" in rule and (not isinstance(value, str) or not re.fullmatch(rule["pattern"], value)):
            raise ValueError
    if key == "send_original" or key == "inspect_material" and "selections" in tools[key]["parameters"]["properties"]:
        from . import conversation_tool_materials
        if args.keys() - tools[key]["parameters"]["properties"].keys():
            raise ValueError
        return conversation_tool_materials.validate(key, args)
    if key == "inspect_material":
        from . import conversation_media_lookup
        return conversation_media_lookup.validate_inspect(args)
    if key.startswith("yuque_"):
        from . import conversation_tool_yuque
        if key == "yuque_document_read" and "resultRef" in args:
            rule = properties.get("resultRef")
            ref = args["resultRef"]
            if (not rule or not isinstance(ref, str) or not ref.strip()
                    or not rule.get("minLength", 1) <= len(ref) <= rule.get("maxLength", 256)):
                raise ValueError
            args = {k: v for k, v in args.items() if k != "resultRef"}
        conversation_tool_yuque.validate(key, args)
        return
    if key == "analyze_results":
        from . import conversation_tool_analysis
        return conversation_tool_analysis.validate(key, args)
    if key in ("search_context", "read_context", "propose_memory", "draft_document"):
        from . import conversation_tool_context
        if key in ("search_context", "draft_document"):
            from .conversation_tool_oa import _validate
            _validate(args, tools[key]["parameters"])
        return conversation_tool_context.validate(key, args)
    if key in WATCH_KEYS:
        from .conversation_tool_oa import _validate
        _validate(args, tools[key]["parameters"])
    if key == "agentbridge_interaction_get":
        fields = tools[key]["parameters"]["properties"]
        if args.keys() - fields.keys() or "action" in args and args["action"] not in fields["action"]["enum"]:
            raise ValueError
    if domain(key) != "platform":
        _adapter_for_key(key).validate(key, args)
        return
    spec = tools[key]["parameters"]
    if set(args) - spec["properties"].keys() or not set(spec["required"]) <= args.keys():
        raise ValueError
    for field, value in args.items():
        if field == "offset":
            if type(value) is not int or value < 0:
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
        elif (not isinstance(value, str) or not value.strip()
              or len(value) > properties[field].get("maxLength", 256)):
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
    from . import conversation_tool_watches as watches
    result = _visible(state)
    if limits := state.get("limits"):
        result = {k: t for k, t in result.items() if _available(k, limits)}
    if watches.CREATE in result and (positions := state.get("private", {}).get("watchPositions")):
        result = result.copy()
        result[watches.CREATE] = watches.positioned(result[watches.CREATE], positions, requery=watches.requery(state))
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
    if state["route"].get("autonomy"):
        return state["index"]
    if state.get("private", {}).get("joined"):
        return {k: t for k, t in state["index"].items() if k in {"resolve_object", "read_result"}}
    return {k: t for k, t in state["index"].items()
            if not state.get("domain") or domain(k) in ("platform", state["domain"])}


def profile_domains(tools):
    """Project domain labels from this endpoint's authorized tool names."""
    names = {domain(key) for key in tools}
    return ["业务助手"] + [label for name, label in LABELS.items() if name in names]


def execute(service, host, token, row, state, key, args, call_id, check_current, *, wire_args=None):
    from . import conversation_history_catalog as history
    start = None
    if state.get("route", {}).get("autonomy") and history.handles(key):
        start = history.begin(service, row, token, key)
    output = _execute(service, host, token, row, state, key, args, call_id, check_current)
    if start:
        history.remember(service, row, state, token, key, args, output, start, wire_args=wire_args)
    return output


def _execute(service, host, token, row, state, key, args, call_id, check_current):
    subject = row["subject"]
    tools = visible(state)
    validate(tools, key, args)
    if key in ("inspect_material", "send_original") and state["private"].get("materials"):
        from . import conversation_tool_materials
        return conversation_tool_materials.execute(service, row, state, key, args)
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
    if key in ("search_context", "read_context", "propose_memory", "draft_document"):
        from . import conversation_tool_context
        state["private"]["contextSource"] = True
        return conversation_tool_context.execute(service, row, state, key, args, token=token)
    if key.endswith("_session_login") and state["route"].get("autonomy"):
        from . import conversation_login
        return conversation_login.start_native(
            service, host, token, row, state, domain(key), check_current, action_id=state.get("actionId")
        )
    if key.startswith("yuque_"):
        from . import conversation_tool_yuque
        if key == "yuque_document_read" and "resultRef" in args:
            return conversation_tool_yuque.read_original(service, host, token, row, state, args, call_id)
        return conversation_tool_yuque.execute(service, host, token, row, key, args, call_id)
    if domain(key) == "database":
        return _adapter("database").execute(service, host, token, row, state, key, args, call_id,
                                            before_query=check_current)
    from . import conversation_tool_proposal
    if domain(key) in ASSISTANT_DOMAINS or domain(key) == "operations" or key in conversation_tool_proposal.KEYS:
        return _adapter_for_key(key).execute(service, host, token, row, state, key, args, call_id,
                                             check_current=check_current)
    if domain(key) == "oa" and args.get("readThrough"):
        from . import conversation_oa_pages
        return conversation_oa_pages.read_direct(service, host, token, row, state, key, args, call_id, check_current)
    if domain(key) != "platform":
        return _adapter_for_key(key).execute(service, host, token, row, state, key, args, call_id)
    if key == "resolve_object":
        from . import conversation_tool_links as links
        return links.execute(service, host, token, row, state, args, call_id)
    if key == "discover":
        # Search only the supplied catalog filter. Never derive terms from
        # the turn or expand the caller's already scoped tool set.
        terms = set(args.get("keywords", "").casefold().split())
        entries = []
        for name, tool in tools.items():
            scope = domain(name)
            if args.get("domain", scope) != scope:
                continue
            if terms:
                text = (name + " " + tool["description"]).casefold()
                if not any(term in text for term in terms):
                    continue
            entries.append(dict(name=name, description=tool["description"], domain=scope))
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
        return {"domains": profile_domains(tools)}
    if key not in (CATALOG, DETAIL):
        raise PermissionError
    directory = skills.shared_catalog(service, subject, args["skill_id"] if key == DETAIL else None)
    entries = directory["items"]
    if source := args.get("source_id"):
        entries = [i for i in entries if any(source in m["sources"] for m in i["profiles"].values())]
    projected = [dict(id=i["id"], name=public_mirror_text(i["name"]) or i["id"],
                      version=i["version"], profiles=sorted(i["profiles"]))
                 for i in entries]
    if state["route"].get("autonomy"):
        for entry, item in zip(entries, projected, strict=True):
            candidates = skills.method_sources(entry, directory["source_names"], source_id=source)
            if candidates:
                item["sources"] = candidates
    if key == CATALOG:
        return {"items": projected}
    for entry, item in zip(entries, projected, strict=True):
        if (item["id"] == args["skill_id"] and args.get("version", item["version"]) == item["version"]
                and ("profile" not in args or args["profile"] in item["profiles"])):
            modes = [dict(profile=name, description=public_mirror_text(mode.get("description")) or "",
                          needsSource=bool(mode.get("needs_source") and not source),
                          sourceCount=len(mode.get("sources") or []))
                     for name, mode in entry["profiles"].items() if args.get("profile", name) == name
                     and (not source or source in mode["sources"])]
            if not modes:
                raise ValueError
            detail = dict(item=item, description=public_mirror_text(entry["description"]) or "", modes=modes)
            if "sources" in item:
                detail["items"] = [s for s in item["sources"] if s["profile"] == args.get("profile", s["profile"])]
            return detail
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
    if offset and not fields and state.get("confirmedRead", {}).get("ref") == ref:
        # The first slice may have been evicted. Keep a short original question
        # with subsequent slices as data, never as part of the system prompt.
        question = parsed["originalQuestion"]
        if len(encode(question)) <= min(2048, state["budget"] // 8):
            result["originalQuestion"] = question
    if rows is not None and state.get("route", {}).get("autonomy"):
        result["returnedItemCount"] = len(rows)
    return result
