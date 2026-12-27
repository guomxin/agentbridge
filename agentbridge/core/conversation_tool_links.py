"""Centrally typed joins. Neither raw model strings nor text in a result may pick a target argument."""
import re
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


def definitions(keys, *, autonomous=False):
    if not any(k in keys and item[-1] in keys for k, item in SOURCES.items()):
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
        tool["description"] = ("按返回对象中的 link 关联已准入字段，直接把 link 作为参数，不能传原值。"
                               "可按每个候选的 link 读取正文，比较适用范围。命中不代表同一对象。")
        tool["parameters"]["required"] = ["fromRef", "field"]
        tool["parameters"]["properties"].update(
            transform=choices("trim"), targetTool=choices(*(k for k in (SEARCH, PROJECT, READ) if k in keys)),
            targetArgument=choices("query", "keyword", "document"))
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
        # No verb order or proximity requirement. Merely mentioning two systems
        # does not license transmission: check field, destination and exclusions.
        if re.search(r"禁止|不允许|无需|不得|仅限|不用|不查|请勿|先别|别查|不要|暂不|暂缓|取消|"
                     r"翻译|转述|复述|举例|假设|示例|提示词|不传|不外发|不联查|不跨|只限|独立查询|分别查|各自查", prompt):
            return False
        field = "型号" if source == "smartlight" else "项目名|项目全称"
        return bool(re.search(field, prompt) and re.search(catalog.TOPICS[target], prompt, re.I)
                    and re.search("查|核对|找|搜|检索|比较|比对|对照|关联|手册|文档", prompt))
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
    if "resolve_object" not in keys:
        return
    targets = {target for key, (_, _, target, _, tool) in SOURCES.items()
               if key in keys and tool in keys and _intended(state["view"]["prompt"], catalog.domain(key), target,
                                                            autonomous=state["route"].get("autonomy"))}
    state["private"]["linkPins"] = {
        target: catalog.pin(service, subject, token, target, state["route"]["host"]) for target in targets}


def _reading(prompt):
    return bool(re.search(r"(?:读|阅读|打开|查看|核对|查阅)(?:一下)?(?:对应|命中|相关|安装|该|其|的|中|匹配)*"
                          r"(?:手册|文档|正文|内容|原文)", catalog.unquoted(prompt)))


def safe_value(kind, value):
    if not isinstance(value, (str, int)) or isinstance(value, bool):
        return
    value = str(value).strip()
    pattern = {"device": r"[A-Za-z0-9][A-Za-z0-9._ /-]{0,47}", "project": r"[\w一-鿿（）() -]{2,80}",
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


def offer(state, key, args, output):
    if ("resolve_object" not in state["index"] or key not in SOURCES or output.get("status") != "succeeded"
            or not _intended(state["view"]["prompt"], catalog.domain(key), SOURCES[key][2],
                             autonomous=state["route"].get("autonomy"))):
        return
    rule = SOURCES[key]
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


def mapping(state, args):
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
        if target not in state["private"].get("linkPins", {}):
            raise PermissionError
    elif not _intended(state["view"]["prompt"], state["domain"], target):
        raise PermissionError
    return target, tool, value


def bind(db, service, token, row, host, state, args):
    domain, key, _ = mapping(state, args)
    stamp = catalog.pin(service, row["subject"], token, domain, host)
    if stamp != state["private"].get("linkPins", {}).get(domain):
        raise PermissionError
    db.execute("INSERT OR IGNORE INTO conversation_tool_links VALUES(?,?,?,?)", (row["id"], domain, key, stamp))


def execute(service, host, token, row, state, args, call_id):
    from . import conversation_tool_yuque as yuque, conversation_tool_field as field
    _, key, value = mapping(state, args)
    # The result remains bound to both sources, including subsequent candidates.
    state["private"]["joined"] = True
    if state.get("choice"):
        state["private"]["selectedResult"] = True
    if key == PROJECT:
        result = field.execute(service, host, token, row, state, key, {"keyword": value}, call_id)
    else:
        params = {"query": value} if key == SEARCH else {"document": value}
        result = yuque.execute(service, host, token, row, key, params, call_id)
    if result.get("status") == "login_required":
        return {"status": "unavailable", "targetDomain": catalog.domain(key)}
    if result.get("status") == "succeeded":
        if key == READ and str(result["result"]["document"].get("id")) != value:
            raise PermissionError
        if key == SEARCH and (state["route"].get("autonomy") or
                              len(result["result"]["items"]) == 1 and _reading(state["view"]["prompt"])):
            for item in result["result"]["items"]:
                reference(state, item, DOCUMENT, item.get("id"))
        result["match"] = dict(targetDomain=catalog.domain(key), field=args["field"], candidatesOnly=key != READ)
    return result
