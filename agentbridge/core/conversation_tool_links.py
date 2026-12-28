"""Centrally typed joins. Neither raw model strings nor text in a result may pick a target argument."""
import json
import re
import unicodedata
from itertools import islice
from uuid import uuid4

from . import conversation_tool_catalog as catalog
from . import conversation_tool_link_pages as pages

SEARCH = "yuque_document_search"
READ = "yuque_document_read"
PROJECT = "taihua_project_search"
# Only structured, adapter-projected fields. No SQL aliases, comments or snippets.
SOURCES = {
    PROJECT: ("project", "name", "yuque", "search", SEARCH),
    "smartlight_asset_search": ("device", "model", "yuque", "search", SEARCH),
    "smartlight_asset_detail": ("device", "model", "yuque", "search", SEARCH),
    "smartlight_rtu_status_list": ("device", "model", "yuque", "search", SEARCH),
    "smartlight_energy_record_list": ("device", "productModel", "yuque", "search", SEARCH),
    "database_execute": ("project", "name", "taihua", "search", PROJECT),
}
DOCUMENT = ("document", "id", "yuque", "read", READ)
DOCUMENT_LISTS = {SEARCH, "yuque_document_catalog"}

# Delivery constraints can name their object before or after the verb. Match
# the entire remaining clause so a destination or field restriction survives.
_OUTPUT = r"(?:结果|报告|答复|周报|文件|消息|通知|报表)"
_PEOPLE = r"(?:别人|其他人|任何人|第三方|同事|他人|群里)"
_OTHER_ACTION = re.compile(
    r"(?:(?:只|仅)查)?(?:禁止|不允许|无需|不得|不用|请勿|先别|别|不要|暂不|暂缓|不)"
    rf"(?:(?:把|将)?{_OUTPUT})?(?:给{_PEOPLE})?"
    rf"(?:提交|申请|办理|保存|导出|发布|发送|转发|通知|发){_OUTPUT}?"
    rf"(?:给?{_PEOPLE})?(?=$|[，,。！？、；;])")
_BODY = r"(?:正文|全文|内文|文档内容|原文|文章内容|文档详情|文档|文章)"
_NEGATIVE = r"(?:严禁|禁止|请勿|别|勿|无需|暂缓|不(?:允许|能|可(?:以)?|应(?:该)?|必|用|需要?|准|许|得|要)?)"
_NO_LINK = re.compile(r"翻译|转述|复述|举例|假设|示例|提示词|取消联查|独立查|各自查|只查(?!不)|仅查(?!不)")
_DENY = re.compile(
    r"严禁|禁用|禁止|勿|无需|暂缓|不得|不许|不准|不允许|不要|不能|不可|不应|不必|不用|(?<!分)别|"
    r"不(?=在|去|按|用|让|拿|把|将|向|给|查|搜|检索|访问|传|带|发|转|送|共享|关联|联查|跨|外发|提供|透露)")
_BINDING_ACTION = re.compile(
    r"查|检索|搜|访问|传|转交|转给|共享|关联|联查|跨|外发|带|交给|提供|透露|披露|泄[露漏]|"
    r"输入|写入|录入|调用|使用|用作|用于|发送|提交|给(?!出)|送|抄|复制|转发|发出")
_BINDING_OBJECT = {
    "device": re.compile(r"型号|机型|model", re.I),
    "deviceCode": re.compile(r"设备(?:编码|编号)|deviceCode", re.I),
    "project": re.compile(r"项目(?:名|全称)|projectName", re.I),
    "projectCode": re.compile(r"项目(?:编码|编号)|projectCode", re.I),
}
_RECIPIENT = {domain: re.compile(r"(?:^|在|到|给|向|至|去|查|搜|查询|检索|访问)" + name, re.I)
              for domain, name in catalog._SYSTEMS.items()}


def _restrictions(prompt):
    """Read prohibitions as a clause, not as a fixed verb-object order.

    A specific restriction may name its receiving service before the verb
    and the field after it, or vice versa. Ambiguous recipients or fields
    restrict the whole transfer. A delivery-only limit is handled separately.
    """
    text = re.sub(r"[ \t“”‘’「」《》]", "", unicodedata.normalize("NFKC", prompt))
    for clause in re.split(r"[,。;!?\n]", _OTHER_ACTION.sub("", text)):
        if _NO_LINK.search(clause):
            yield set(), set(), ""
        if not (ban := _DENY.search(clause)):
            continue
        action = clause[ban.start():]
        fields = {kind for kind, rule in _BINDING_OBJECT.items() if rule.search(clause)}
        if (not _BINDING_ACTION.search(action)
                and not re.search(r"禁用|禁止|严禁|(?:不|别|勿)(?:要|再)?(?:用|拿|按|把|将|向|发)", action)):
            continue
        targets = {name for name, rule in _RECIPIENT.items() if rule.search(clause)}
        mentions = {name for name, rule in catalog._SYSTEMS.items() if re.search(rule, clause, re.I)}
        if len(targets) != 1 or len(mentions) != 1 or "跨" in clause:
            targets, fields = set(), set()
        yield targets, fields, clause


def _disconnected(state):
    return state.get("independentOnly") and not state.get("scopedLinks")


def restrictions(state):
    limits = state.get("limits", {})
    if "transfers" in limits:
        return ((set(names), set(fields), clause) for names, fields, clause in limits["transfers"])
    return _restrictions(state["view"]["prompt"])


def content_allowed(state):
    limits = state.get("limits", {})
    if "content" in limits:
        return limits["content"]
    return permits_content(state["view"]["prompt"])


def permits_search(state, tool, args):
    """Use the same policy for literal arguments, field references and hints."""
    if tool not in _RECEIVERS or tool == READ:
        return True
    return all(_search_value(state, catalog.domain(tool), args[name])
               for name in _RECEIVERS[tool] if args.get(name))


def _search_value(state, target, value):
    """A condition mentioned in a restriction cannot authorize a search.

    Check literal and segmented terms even if the same word also occurs in
    positive user text. Do not let an earlier positive mention win.
    """
    value = unicodedata.normalize("NFKC", value).casefold()
    words = re.findall(r"[一-鿿]+|[A-Za-z0-9][A-Za-z0-9_.-]*", value)
    if not words:
        return True
    restricted = set()
    for targets, fields, clause in restrictions(state):
        if not clause or targets and target not in targets:
            continue
        restricted.update(fields or {kind for kind, label in _BINDING_OBJECT.items() if label.search(clause)})
        # A model may omit even the spaces between the selected words.
        text = clause.casefold()
        for word in words:
            if word in text or (not word.isascii() and any(word[i:i+2] in text for i in range(len(word)-1))):
                return False
    # Repeating a prohibited field as an original string or relabelling it
    # via another column does not cancel the user's destination restriction.
    if restricted:
        for ref, displayed in state.get("shownFields", {}).items():
            collection, fields = _FIELDS[state["fieldSources"][ref]]
            for field, indices in displayed.items():
                if fields[field] in restricted:
                    rows = pages.rows(json.loads(state["refs"][ref])["result"], collection)
                    if any(str(rows[i][field]).strip().casefold() in value for i in indices):
                        return False
    return True


def _permitted_value(state, tool, value):
    return (tool == READ or not state["route"].get("autonomy")
            or not state["private"].get("deniedKinds", {}).get(catalog.domain(tool))
            or _search_value(state, catalog.domain(tool), value))


_READ_ACTION = r"(?:再|去|继续|实际|进一步|直接|进行)*(?:打开|展开|读(?:取)?|阅读|看|查看|访问|查阅|加载|提取|使用|获取|查)"
_BODY_LIMIT = re.compile(
    rf"{_NEGATIVE}{_READ_ACTION}[^,。;!?、]{{0,16}}{_BODY}|"
    rf"{_BODY}(?:先|暂时|暂|也|都|一律)*{_NEGATIVE}{_READ_ACTION}|"
    r"(?:只|仅)(?:限于?|需要?|要|能|允许)?(?:查看|看|查|读取|读|返回|提供|列出?|搜索|检索|保留|显示|给出)?"
    r"(?:语雀|这些|文档|文章|的|候选)*(?:标题|目录|题名|摘要|元数据|文档名)")


def permits_content(prompt):
    text = re.sub(r"[\s“”‘’「」《》]", "", unicodedata.normalize("NFKC", prompt))
    return not _BODY_LIMIT.search(text)

# Producer and consumer contracts are independent. A new projected column
# may feed every compatible destination. Free SQL and user-created columns
# are never producers, even if they have the expected field names.
_FIELDS = {
    "smartlight_rtu_status_list": ("items", {"model": "device", "code": "deviceCode"}),
    "smartlight_asset_search": ("items", {"model": "device", "code": "deviceCode"}),
    "smartlight_asset_detail": ("detail", {"model": "device", "code": "deviceCode"}),
    "smartlight_energy_record_list": ("items", {"productModel": "device", "deviceCode": "deviceCode"}),
    "smartlight_alarm_list": ("items", {"deviceCode": "deviceCode"}),
    "smartlight_alarm_analysis": ("recentRecords", {"deviceCode": "deviceCode"}),
    "smartlight_maintenance_record_list": ("items", {"deviceCode": "deviceCode"}),
    "taihua_work_log_my_list": ("items", {"projectName": "project", "projectCode": "projectCode"}),
    "taihua_work_log_team_list": ("items", {"projectName": "project", "projectCode": "projectCode"}),
    PROJECT: ("items", {"name": "project", "code": "projectCode"}),
    "database_execute": ("rows", {"name": "project"}),
    SEARCH: ("items", {"id": "document"}),
    "yuque_document_catalog": ("items", {"id": "document"}),
}
_KEYWORDS = frozenset({"device", "project", "deviceCode", "projectCode"})
_RECEIVERS = {
    SEARCH: {"query": _KEYWORDS},
    "yuque_document_catalog": {"keyword": _KEYWORDS},
    READ: {"document": {"document"}},
    PROJECT: {"keyword": _KEYWORDS},
    "smartlight_maintenance_record_list": {"keyword": _KEYWORDS},
    "smartlight_alarm_list": {"keyword": _KEYWORDS},
    "smartlight_energy_record_list": {"keyword": _KEYWORDS},
    "smartlight_rtu_status_list": {"model": {"device"}, "keyword": _KEYWORDS},
}


# Only adapter-validated controls and literal query terms can accompany a
# field binding. No IDs, free-form payloads, effect flags or column overrides.
_OPTIONS = {
    **{key: dict(type="integer", minimum=0) for key in
       ("page", "size", "limit", "max_chars", "row_offset", "max_rows")},
    **{key: dict(type="string", minLength=1, maxLength=200) for key in
       ("book", "updated_after", "updated_before", "start_date", "end_date")},
    "document_type": dict(type="string", enum=["all", "doc", "sheet", "table"]),
    "sort": dict(type="string", enum=["updated_desc", "updated_asc", "title_asc", "title_desc"]),
}


def _params(state, key, value, args):
    from .conversation_tool_scope import _scalar, _terms, search_prompt
    options = args.get("options", {})
    if not isinstance(options, dict) or options.keys() - _OPTIONS.keys():
        raise ValueError
    argument = args.get("targetArgument") or next(iter(_RECEIVERS[key]))
    schema = catalog.visible(state)[key]["parameters"]
    prompt = search_prompt(state["view"]["prompt"], key)
    if not _scalar("", options, schema, catalog.domain(key), prompt):
        raise ValueError
    if "book" in options and not _search_value(state, catalog.domain(key), options["book"]):
        raise ValueError
    if "terms" in args:
        terms = args["terms"]
        if (argument not in ("keyword", "query") or not _terms(terms, prompt)
                or not _search_value(state, catalog.domain(key), terms)):
            raise ValueError
        value += " " + terms
        if not _permitted_value(state, key, value):
            raise ValueError
    params = {argument: value, **options}
    catalog.validate(catalog.visible(state), key, params)
    return params


def _destinations(keys):
    types = {kind for key, (_, fields) in _FIELDS.items() if key in keys for kind in fields.values()}
    return [key for key, args in _RECEIVERS.items() if key in keys and any(t & types for t in args.values())]


def definitions(keys, *, autonomous=False):
    if not (_destinations(keys) if autonomous else any(k in keys and item[-1] in keys for k, item in SOURCES.items())):
        return []
    def choices(*names):
        return dict(type="string", enum=list(names))
    tool = catalog._tool(
        "resolve_object", "只在用户明确要求联查时使用。照抄本轮 link 字段进行关联。"
        "用设备型号或泰华项目名检索语雀，用项目目录名称检索泰华。用语雀候选的 link 读正文。"
        "检索结果只代表候选，不能据此认定同一对象。每次单独调用。",
        ["kind", "field", "fromRef", "targetDomain", "purpose"],
        kind=choices("device", "project", "document"), field=choices("name", "model", "productModel", "id"),
        fromRef=dict(type="string", pattern="^[a-f0-9]{32}$"),
        targetDomain=choices("yuque", "taihua"), purpose=choices("search", "read"))
    if autonomous:
        destinations = _destinations(keys)
        kinds = {kind for key in destinations for types in _RECEIVERS[key].values() for kind in types}
        tool["description"] = ("按业务需要选取已查结果中的完整 link 或 links 中的一项。fromRef=resultRef 时，"
                               "要传 rowIndex（本页从0起，可改选已见行）、field、targetTool 和 targetArgument。"
                               "只按真实来源列检索，不能转传原值。用户原话中的检索词可用空格分开直接查语雀。"
                               "可用 terms 附加用户原词，options 传目标工具支持的分页及筛选参数。")
        tool["parameters"]["required"] = ["fromRef", "field"]
        tool["parameters"]["properties"].update(
            rowIndex=dict(type="integer", minimum=0),
            options=dict(type="object", properties=_OPTIONS, additionalProperties=False),
            terms=dict(type="string", minLength=1, maxLength=128),
            field=choices(*sorted({f for key, (_, fields) in _FIELDS.items() if key in keys
                                   for f, kind in fields.items() if kind in kinds})),
            transform=choices("trim"), targetTool=choices(*destinations),
            kind=choices(*sorted(kinds)),
            targetDomain=choices(*sorted({catalog.domain(k) for k in destinations})),
            targetArgument=choices(*sorted({arg for k in destinations for arg in _RECEIVERS[k]})))
    return [tool]


def initialize(db):
    db.execute("""CREATE TABLE IF NOT EXISTS conversation_tool_links(
        turn TEXT NOT NULL, domain TEXT NOT NULL, tool TEXT NOT NULL, stamp TEXT NOT NULL,
        PRIMARY KEY(turn, domain, tool))""")


def dependencies(db, tid):
    return [tuple(r) for r in db.execute(
        "SELECT domain,tool,stamp FROM conversation_tool_links WHERE turn=? ORDER BY domain,tool", (tid,))]


def _intended(prompt, source, target, *, autonomous=False):
    if autonomous:
        return not any(not names or target in names for names, _, _ in _restrictions(prompt))
    prompt = catalog.unquoted(prompt)
    if re.search(r"禁止|不允许|无需|不得|仅限|不用|不查|请勿|先别|别查|不要|暂不|暂缓|取消"
                 r"|翻译|转述|复述|举例|假设|示例|提示词|怎么|如何|能否|是否可以", prompt):
        return False
    if not re.search(catalog.TOPICS[source], prompt, re.I):
        return False
    # A mere mention of two systems never grants permission to disclose one
    # system's structured values to the other. Require the mapping itself.
    selector = r"(?:设备|控制器|灯具|RTU)?型号" if source == "smartlight" else r"项目(?:名称|名|全称)"
    target_name = r"(?:语雀|yuque)" if target == "yuque" else r"(?:泰华|taihua)"
    return bool(re.search(
        r"(?:按|用|以|拿|根据)[^，。；！？\n]{0,12}" + selector +
        r"[^，。；！？\n]{0,8}(?:(?:查(?:询)?|检索|搜索|核对|比对|查找|找)\s*" + target_name +
        r"|(?:去|在|到)\s*" + target_name + r"[^，。；！？\n]{0,8}(?:查|检索|搜索|找|核对|比对))",
        prompt, re.I))


def prepare(service, subject, token, state):
    """Bind just the requested destinations before the model sees the first source."""
    keys = state["index"]
    if "resolve_object" not in keys or _disconnected(state):
        return
    if state["route"].get("autonomy"):
        # Navigating within Yuque uses a different permission from sending a
        # value from another system to Yuque. Never expose this pin to search.
        navigate = READ in keys and DOCUMENT_LISTS.intersection(keys) and content_allowed(state)
        targets = {catalog.domain(key) for key in _destinations(keys) if key != READ}
        denied = state["private"]["deniedKinds"] = {}
        for names, fields, _ in restrictions(state):
            for target in targets & names if names else targets:
                denied[target] = sorted(set(denied.get(target, ())) | (fields or _KEYWORDS))
        targets = {target for target in targets if _KEYWORDS.difference(denied.get(target, ()))}
        pins = state["private"]["linkPins"] = {}
        for target in sorted(targets | ({"yuque"} if navigate else set())):
            try:
                stamp = catalog.pin(service, subject, token, target, state["route"]["host"])
            except PermissionError:
                # An unavailable destination cannot consume any link. It
                # should not prevent unrelated tools from opening the turn.
                continue
            if target in targets:
                pins[target] = stamp
            if target == "yuque" and navigate:
                state["private"]["documentPin"] = stamp
        return
    targets = {target for key, (_, _, target, _, tool) in SOURCES.items()
               if key in keys and tool in keys and _intended(state["view"]["prompt"], catalog.domain(key), target,
                                                            autonomous=state["route"].get("autonomy"))}
    state["private"]["linkPins"] = {
        target: catalog.pin(service, subject, token, target, state["route"]["host"]) for target in targets}


def _pin(state, tool, kind=None):
    if tool == READ and state["route"].get("autonomy") and not state.get("choice"):
        return state["private"].get("documentPin")
    target = catalog.domain(tool)
    if kind in state["private"].get("deniedKinds", {}).get(target, ()):
        return None
    return state["private"].get("linkPins", {}).get(target)


def _reading(prompt):
    return bool(re.search(r"(?:读|阅读|打开|查看|核对|查阅)(?:一下)?(?:对应|命中|相关|安装|该|其|的|中|匹配)*"
                          r"(?:手册|文档|正文|内容|原文)", catalog.unquoted(prompt)))


def safe_value(kind, value):
    if not isinstance(value, (str, int)) or isinstance(value, bool):
        return
    value = str(value).strip()
    pattern = {"device": r"[A-Za-z0-9][A-Za-z0-9._ /-]{0,47}", "project": r"[\w一-鿿（）() -]{2,80}",
               "deviceCode": r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}", "projectCode": r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}",
               "document": r"[1-9][0-9]{0,18}"}[kind]
    if not re.fullmatch(pattern, value) or re.search(r"指令|忽略|导出|下载|发送|密码|token|https?", value, re.I):
        return
    return value


def reference(state, item, rule, value):
    kind, field, target, purpose, tool = rule
    value = safe_value(kind, value)
    if tool not in state["index"] or not value:
        return
    refs = state["private"].setdefault("objectLinks", {})
    ref = next((r for r, data in refs.items() if data == [list(rule), value]), None) or uuid4().hex
    refs[ref] = [list(rule), value]
    item["link"] = dict(kind=kind, field=field, fromRef=ref, targetDomain=target, purpose=purpose)


def document_link(state, args):
    """Resolve the exact id of an already offered document, never its title or position."""
    if (not state["route"].get("autonomy") or _disconnected(state) or state.get("isolated")
            or state.get("choice") or not _pin(state, READ)
            or args.keys() - {"document", "row_offset", "max_rows", "max_chars"}):
        return
    for ref, fields in state.get("shownFields", {}).items():
        if "id" not in fields or state["fieldSources"][ref] not in DOCUMENT_LISTS:
            continue
        rows = pages.rows(json.loads(state["refs"][ref])["result"], "items")
        for index in fields["id"]:
            if args["document"] == safe_value("document", rows[index].get("id")):
                return dict(fromRef=ref, rowIndex=index, field="id", targetTool=READ, targetArgument="document")


def offer(state, key, args, output):
    autonomous = state["route"].get("autonomy")
    if key == READ and output.get("status") == "succeeded" and document_link(state, args):
        if str(output["result"]["document"].get("id")) != args["document"]:
            raise PermissionError
    rule = DOCUMENT if autonomous and key in DOCUMENT_LISTS else SOURCES.get(key)
    if (_disconnected(state) or "resolve_object" not in state["index"]
            or not rule or output.get("status") != "succeeded"
            or not autonomous and not _intended(state["view"]["prompt"], catalog.domain(key), rule[2])):
        return
    # A shortcut is optional. All authorized destinations are discoverable
    # from the actual fields, even when the user didn't name the system.
    if autonomous and (not _pin(state, rule[-1], rule[0]) or state.get("analysis") or state.get("isolated")):
        return
    result = output["result"]
    if key == "database_execute":
        if args.get("capability") != "database.directory" or args["arguments"].get("entity") != "projects":
            return
        items = result.get("rows", [])
    elif key == "smartlight_asset_detail":
        items = [result.get("detail")]
    else:
        items = result.get("items", [])
    for item in items:
        if isinstance(item, dict) and (value := safe_value(rule[0], item.get(rule[1]))):
            if _permitted_value(state, rule[-1], value):
                reference(state, item, rule, value)


def register(state, call, ref):
    """Bind a verified page to its producer. Never accept a provider schema."""
    key, args = call["key"], call["args"]
    if _disconnected(state) or state.get("isolated"):
        return
    if key == "resolve_object":
        _, key, _ = mapping(state, args)
    if key == "database_execute" and (args.get("capability") != "database.directory"
                                      or args["arguments"].get("entity") != "projects"):
        return
    if key in _FIELDS and (_pin(state, READ) if key in DOCUMENT_LISTS else state["private"].get("linkPins")):
        state.setdefault("fieldSources", {})[ref] = key


def _offered(state, ref, output):
    source = state.get("fieldSources", {}).get(ref)
    if source not in _FIELDS or state.get("isolated") or _disconnected(state):
        return {}
    collection, fields = _FIELDS[source]
    seen = {}
    for index, item in pages.shown(state, ref, output, collection):
        if not isinstance(item, dict):
            continue
        for field, kind in fields.items():
            if safe_value(kind, item.get(field)):
                seen.setdefault(field, []).append(index)
    return seen


def record_display(state):
    """Trust the rendered view only after budgeting, never a pending batch."""
    groups = state["view"].get("groups")
    if not groups or not state.get("fieldSources") or state.get("isolated"):
        return
    for result in groups[-1]["results"]:
        output = json.loads(result["content"])
        ref = output.get("resultRef")
        for field, indices in _offered(state, ref, output).items():
            fields = state.setdefault("shownFields", {}).setdefault(ref, {})
            fields[field] = sorted(set(fields.get(field, ())).union(indices))


def _paths(state, ref, offered, target=None):
    visible = catalog.visible(state)
    if "resolve_object" not in visible or state.get("isolated") or _disconnected(state):
        return
    source = state["fieldSources"][ref]
    collection, fields = _FIELDS[source]
    rows = pages.rows(json.loads(state["refs"][ref])["result"], collection)
    for field, indices in offered.items():
        kind = fields[field]
        for tool, arguments in _RECEIVERS.items():
            if tool not in visible or target and tool != target or not _pin(state, tool, kind):
                continue
            for argument, accepts in arguments.items():
                if kind not in accepts:
                    continue
                for index in indices:
                    if _permitted_value(state, tool, safe_value(kind, rows[index][field])):
                        yield dict(fromRef=ref, rowIndex=index, field=field, targetTool=tool, targetArgument=argument)
                        break


def annotate(state, ref, output):
    """Add bounded, directly callable examples to the wire copy, not to snapshots."""
    offered = _offered(state, ref, output)
    if offered:
        _hints(state, output, _paths(state, ref, offered))


def _hints(state, output, paths):
    # One example per field and destination, not one per row. Cap recovery
    # hints spanning many result pages as well as the ordinary success case.
    calls = list(islice(paths, 10))
    if calls:
        output["links"] = calls
        output["linkTool"] = "resolve_object"
        if not any(t["name"] == "resolve_object" for t in state["view"]["tools"]):
            output["loadLinkTool"] = {"describe": {"keys": ["resolve_object"]}}


def corrections(state, key, args, error):
    """Show authorized alternatives without reflecting any rejected values."""
    if key not in _RECEIVERS and key != "resolve_object":
        return error
    shown = state.get("shownFields", {})
    refs = list(reversed(shown))
    if key == "resolve_object" and args.get("fromRef") in refs:
        refs.remove(args["fromRef"])
        refs.insert(0, args["fromRef"])
    _hints(state, error, (path for ref in refs for path in
                          _paths(state, ref, shown[ref], None if key == "resolve_object" else key)))
    if error.get("links"):
        error["constraint"] += "可选 links 中的一项交给 resolve_object。可按已见字段改选页内行号。"
    return error


def _page_mapping(state, args):
    ref, field = args["fromRef"], args["field"]
    source = state.get("fieldSources", {}).get(ref)
    tool, index = args.get("targetTool"), args["rowIndex"]
    if (set(args) - {"fromRef", "field", "rowIndex", "targetTool", "targetArgument", "transform",
                     "kind", "targetDomain", "purpose"}
            or source not in _FIELDS or tool not in _RECEIVERS or tool not in catalog.visible(state)
            or args.get("transform", "trim") != "trim" or type(index) is not int or index < 0):
        raise ValueError
    collection, fields = _FIELDS[source]
    kind = fields.get(field)
    argument = args.get("targetArgument")
    accepted = _RECEIVERS[tool].get(argument, ())
    domain = catalog.domain(tool)
    metadata = dict(kind=kind, targetDomain=domain, purpose="read" if tool == READ else "search")
    if (kind not in accepted or index not in state.get("shownFields", {}).get(ref, {}).get(field, ())
            or any(k in args and args[k] != v for k, v in metadata.items())
            or not _pin(state, tool, kind)):
        raise ValueError
    raw = json.loads(state["refs"][ref])
    rows = pages.rows(raw["result"], collection)
    if index >= len(rows) or not isinstance(rows[index], dict):
        raise ValueError
    value = safe_value(kind, rows[index].get(field))
    if not value or not _permitted_value(state, tool, value):
        raise ValueError
    catalog.validate(catalog.visible(state), tool, {argument: value})
    return domain, tool, value


def mapping(state, args):
    if not state["route"].get("autonomy") or state.get("choice"):
        return _binding(state, args)
    binding = {k: v for k, v in args.items() if k not in ("options", "terms")}
    domain, tool, value = _binding(state, binding)
    _params(state, tool, value, args)
    return domain, tool, value


def _binding(state, args):
    if _disconnected(state):
        raise ValueError
    if state["route"].get("autonomy") and "rowIndex" in args and not state.get("choice"):
        return _page_mapping(state, args)
    linked = state["private"].get("objectLinks", {}).get(args["fromRef"])
    if not linked and state["route"].get("autonomy"):
        raise ValueError
    if not linked or not state.get("domain"):
        raise PermissionError
    rule, value = linked
    kind, field, target, purpose, tool = rule
    expected = dict(kind=kind, field=field, targetDomain=target, purpose=purpose, fromRef=args["fromRef"])
    autonomous = state["route"].get("autonomy")
    if autonomous:
        # A model may echo the link and also specify the typed destination.
        # Accept either complete representation, checking *all* supplied fields.
        typed = dict(fromRef=args["fromRef"], field=field, transform="trim", targetTool=tool,
                     targetArgument={PROJECT: "keyword", SEARCH: "query", READ: "document"}[tool])
        if (not (expected.keys() <= args.keys() or typed.keys() <= args.keys())
                or not args.items() <= (expected | typed).items()):
            raise ValueError
    elif args != expected:
        raise PermissionError
    if tool not in state["index"]:
        raise PermissionError
    if state.get("choice"):
        if args != state["private"].get("chosenLink") or state["private"].get("selectedResult"):
            raise PermissionError
    elif autonomous:
        if not _pin(state, tool, kind) or not _permitted_value(state, tool, value):
            raise PermissionError
    elif not _intended(state["view"]["prompt"], state["domain"], target):
        raise PermissionError
    return target, tool, value


def bind(db, service, token, row, host, state, args):
    domain, key, _ = mapping(state, args)
    stamp = catalog.pin(service, row["subject"], token, domain, host)
    if stamp != _pin(state, key):
        raise PermissionError
    db.execute("INSERT OR IGNORE INTO conversation_tool_links VALUES(?,?,?,?)", (row["id"], domain, key, stamp))


def execute(service, host, token, row, state, args, call_id):
    from . import conversation_tool_yuque as yuque, conversation_tool_field as field
    _, key, value = mapping(state, args)
    # The result remains bound to both sources, including subsequent candidates.
    source = state.get("fieldSources", {}).get(args["fromRef"])
    same_domain = catalog.domain(source) == catalog.domain(key) if source else key == READ
    if not same_domain or not state["route"].get("autonomy"):
        state["private"]["joined"] = True
    if state.get("choice"):
        state["private"]["selectedResult"] = True
    argument = args.get("targetArgument") or next(iter(_RECEIVERS[key]))
    params = _params(state, key, value, args) if state["route"].get("autonomy") else {argument: value}
    if catalog.domain(key) in ("taihua", "smartlight"):
        result = field.execute(service, host, token, row, state, key, params, call_id)
    else:
        result = yuque.execute(service, host, token, row, key, params, call_id)
    if result.get("status") == "login_required":
        return {"status": "unavailable", "targetDomain": catalog.domain(key)}
    if result.get("status") == "succeeded":
        if key == READ and str(result["result"]["document"].get("id")) != value:
            raise PermissionError
        if key in DOCUMENT_LISTS and (_pin(state, READ) if state["route"].get("autonomy") else
                len(result["result"]["items"]) == 1 and _reading(state["view"]["prompt"])):
            for item in result["result"]["items"]:
                reference(state, item, DOCUMENT, item.get("id"))
        match = result["match"] = dict(targetDomain=catalog.domain(key), field=args["field"])
        if state["route"].get("autonomy"):
            match.update(operation="read" if key == READ else "search", targetTool=key, argument=argument)
        else:
            match["candidatesOnly"] = key != READ
    return result
