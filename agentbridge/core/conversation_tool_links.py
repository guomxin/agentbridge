"""Centrally typed joins. Neither raw model strings nor text in a result may pick a target argument."""
import json
import re
import unicodedata
from uuid import uuid4

from . import conversation_tool_catalog as catalog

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
_NO_LINK = re.compile(
    r"禁止|不允许|无需|不得|仅限|不用|不查|请勿|先别|别查|不要|暂不|暂缓|取消|"
    r"翻译|转述|复述|举例|假设|示例|提示词|不传|不外发|不联查|不跨|只限|"
    r"独立查询|分别查|各自查|只查(?!不)|仅查(?!不)|不准|不许|别传|不共享|不关联|"
    r"(?:不|勿|别)(?:把|将|可|能|应|向|给|送|发|使用|用|提供|透露|共享)")
# A qualification about what the evidence proves is not an instruction
# about moving data. Keep every other negation, even in the same sentence.
_EVIDENCE_LIMIT = re.compile(
    r"不(?:能|可(?:以)?|应(?:该)?)"
    r"(?![^，,。！？；;、]*(?:传|发送|共享|带入|转交|转给|透露|提供|提交|录入|输入|调用|交给|用作))"
    r"(?=(?:直接|完全|独立|据此|准确|明确|充分|轻易|武断地?)*"
    r"(?:断定|确定|确认|证实|证明|核实|判定|判断|认定|推断|推定|下结论|得出结论|排除))")
_BODY = r"(?:正文|全文|内文|文档内容|原文|文章内容|文档详情|文档|文章)"
_NEGATIVE = r"(?:禁止|请勿|别|勿|无需|暂缓|不(?:允许|能|可(?:以)?|应(?:该)?|必|用|需要?|准|许|得|要)?)"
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
    "smartlight_asset_search": ("items", {"model": "device"}),
    "smartlight_asset_detail": ("detail", {"model": "device"}),
    "smartlight_energy_record_list": ("items", {"productModel": "device"}),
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
_RECEIVERS = {
    SEARCH: ("query", {"device", "project"}),
    "yuque_document_catalog": ("keyword", {"device", "project"}),
    READ: ("document", {"document"}),
    PROJECT: ("keyword", {"project", "projectCode"}),
    "smartlight_maintenance_record_list": ("keyword", {"deviceCode"}),
    "smartlight_alarm_list": ("keyword", {"deviceCode"}),
    "smartlight_rtu_status_list": ("model", {"device"}),
}


def _destinations(keys):
    types = {kind for key, (_, fields) in _FIELDS.items() if key in keys for kind in fields.values()}
    return [key for key, (_, accepted) in _RECEIVERS.items() if key in keys and accepted.intersection(types)]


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
        tool["description"] = ("传返回对象中的完整 link，或用 fromRef=resultRef、rowIndex（本页从0起）、field、"
                               "targetTool、targetArgument 选择关联。型号或项目名查语雀 query/目录 keyword，文档 id "
                               "读 document，项目名或编码查泰华项目 keyword，设备编码查照明维修或告警 keyword，"
                               "型号查 RTU model。不能传原值。命中不代表同一对象。")
        tool["parameters"]["required"] = ["fromRef", "field"]
        tool["parameters"]["properties"].update(
            rowIndex=dict(type="integer", minimum=0),
            field=choices(*sorted({f for key, (_, fields) in _FIELDS.items() if key in keys for f in fields})),
            transform=choices("trim"), targetTool=choices(*_destinations(keys)),
            targetArgument=choices("query", "keyword", "document", "model"))
    return [tool]


def initialize(db):
    db.execute("""CREATE TABLE IF NOT EXISTS conversation_tool_links(
        turn TEXT NOT NULL, domain TEXT NOT NULL, tool TEXT NOT NULL, stamp TEXT NOT NULL,
        PRIMARY KEY(turn, domain, tool))""")


def dependencies(db, tid):
    return [tuple(r) for r in db.execute(
        "SELECT domain,tool,stamp FROM conversation_tool_links WHERE turn=? ORDER BY domain,tool", (tid,))]


def _intended(prompt, source, target, *, autonomous=False):
    prompt = catalog.unquoted(prompt)
    if autonomous:
        # A restriction on delivering an answer or changing a record is not
        # a restriction on internal lookup. Keep unspecified prohibitions.
        text = _OTHER_ACTION.sub("", re.sub(r"\s+", "", prompt))
        return bool(text) and not _NO_LINK.search(_EVIDENCE_LIMIT.sub("", text))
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
    if "resolve_object" not in keys or state.get("independentOnly"):
        return
    if state["route"].get("autonomy"):
        # Navigating within Yuque uses a different permission from sending a
        # value from another system to Yuque. Never expose this pin to search.
        prompt = state["view"]["prompt"]
        navigate = READ in keys and DOCUMENT_LISTS.intersection(keys) and permits_content(prompt)
        targets = {catalog.domain(key) for key in _destinations(keys) if key != READ}
        targets = {target for target in targets if _intended(prompt, "", target, autonomous=True)}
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


def _pin(state, tool):
    if tool == READ and state["route"].get("autonomy") and not state.get("choice"):
        return state["private"].get("documentPin")
    return state["private"].get("linkPins", {}).get(catalog.domain(tool))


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
    if (not state["route"].get("autonomy") or state.get("independentOnly") or state.get("isolated")
            or state.get("choice") or not _pin(state, READ)
            or args.keys() - {"document", "row_offset", "max_rows", "max_chars"}):
        return
    for ref, (rule, value) in state["private"].get("objectLinks", {}).items():
        if tuple(rule) == DOCUMENT and args["document"] == value:
            return dict(kind="document", field="id", fromRef=ref, targetDomain="yuque", purpose="read")


def offer(state, key, args, output):
    autonomous = state["route"].get("autonomy")
    if key == READ and output.get("status") == "succeeded" and document_link(state, args):
        if str(output["result"]["document"].get("id")) != args["document"]:
            raise PermissionError
    rule = DOCUMENT if autonomous and key in DOCUMENT_LISTS else SOURCES.get(key)
    if (state.get("independentOnly") or "resolve_object" not in state["index"]
            or not rule or output.get("status") != "succeeded"
            or rule != DOCUMENT and not _intended(state["view"]["prompt"], catalog.domain(key), rule[2],
                                                   autonomous=autonomous)):
        return
    # Keep a compact shortcut for a named destination. Hosts can still
    # choose any compatible target via resultRef after inspecting the page.
    if autonomous and (not _pin(state, rule[-1])
                       or state.get("analysis") or state.get("isolated")
                       or (rule != DOCUMENT and not re.search(catalog.TOPICS[rule[2]], state["view"]["prompt"], re.I))):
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
        if isinstance(item, dict):
            reference(state, item, rule, item.get(rule[1]))


def register(state, call, ref):
    """Bind a verified page to its producer. Never accept a provider schema."""
    key, args = call["key"], call["args"]
    if state.get("independentOnly") or state.get("isolated"):
        return
    if key == "resolve_object":
        _, key, _ = mapping(state, args)
    if key == "database_execute" and (args.get("capability") != "database.directory"
                                      or args["arguments"].get("entity") != "projects"):
        return
    if key in _FIELDS and (_pin(state, READ) if key in DOCUMENT_LISTS else state["private"].get("linkPins")):
        state.setdefault("fieldSources", {})[ref] = key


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
    argument, accepted = _RECEIVERS[tool]
    domain = catalog.domain(tool)
    metadata = dict(kind=kind, targetDomain=domain, purpose="read" if tool == READ else "search")
    if (kind not in accepted or args.get("targetArgument") != argument
            or any(k in args and args[k] != v for k, v in metadata.items())
            or not _pin(state, tool)):
        raise ValueError
    raw = json.loads(state["refs"][ref])
    rows = raw["result"].get(collection)
    if isinstance(rows, dict):
        rows = [rows]
    if not isinstance(rows, list) or index >= len(rows) or not isinstance(rows[index], dict):
        raise ValueError
    value = safe_value(kind, rows[index].get(field))
    if not value:
        raise ValueError
    return domain, tool, value


def mapping(state, args):
    if state.get("independentOnly"):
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
        if not _pin(state, tool):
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
    if key != READ or not state["route"].get("autonomy"):
        state["private"]["joined"] = True
    if state.get("choice"):
        state["private"]["selectedResult"] = True
    params = {_RECEIVERS[key][0]: value}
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
        result["match"] = dict(targetDomain=catalog.domain(key), field=args["field"], candidatesOnly=key != READ)
    return result
