"""Resolve one-turn controls and rank the complete assigned catalog before projection."""
import json
import re
import unicodedata
from datetime import datetime
from zoneinfo import ZoneInfo

from agentbridge.core.oa_query_temporal import calendar_context
from agentbridge.core.skill_turn import turn_hints
from agentbridge.core.skill_ranking import _mentions, rank_skill_candidates


_PREFIX = re.compile(
    r"^(?:请(?:你)?\s*)?(?:(?:这次|本次|本轮)\s*)?"
    r"(?P<only>只(?:能|准|允许)?|仅(?:限|能|允许)?|务必只)?"
    r"(?:使用|调用|选用|启用|用)\s*"
    r"(?P<account>(?:我(?:的)?(?:账号|帐号|账户|个人目录)(?:中|里)?(?:的)?|我的|名为|名称为)\s*)?"
)
_STOP = re.compile(r"(?:没|无|未|不)[^。！？\n]{0,24}(?:停(?:下|止)|别用其他|不要(?:继续|替代|改用))")
_MATERIAL = re.compile(r"^(?:这|那|以下|上述|上面|下面|所给|我给|我提供|原文|材料|附件|数据|两句|提供的)")
_ID = re.compile(r"^(?:(?:技能|助手)\s*)?(?:ID\s*[=:：]?\s*)?([a-z0-9]+(?:[-_.][a-z0-9]+)+)(?![a-z0-9_.-])", re.I)
_NOUN = re.compile(r"^([^，,。;；：:\n“”「」《》\"’‘]{1,90}?(?:助手|助理|技能))")
_ACTION = re.compile(r"^(?:[，,。;；：:！!？?]|$|来|帮|为|去|把|给|对|将|写|处|做|整|查|生|完|执|预|填|提|根|按|汇|分|核|起草|编|出|看|回答|总结)")
_QUOTED = re.compile(r'^(?:助手|技能)?\s*(?:“([^”]+)”|「([^」]+)」|《([^》]+)》|"([^"]+)"|\x60([^\x60]+)\x60)')
_ENGLISH = re.compile(r"""^(?:please\s+)?(?:only\s+use|use\s+only)\s+(?:the\s+)?(?:(?:skill|assistant)\s+)?(?:["']([^"']+)["']|([\w.-]+)\s+(?:skill|assistant)\b)""", re.I)
_UNKNOWN = "无法核实你点名的助手，请提供目录中的完整名称或技能 ID。已停止。"


# A one-turn choice carries only a public catalog identity. It cannot grant access.
_PICK = re.compile(
    r"(?:技能|助手)\s*ID(?:\s*[:=]\s*|\s+)(?P<id>[a-z][a-z0-9-]{0,63})"
    r"(?:@(?P<version>[0-9]+\.[0-9]+\.[0-9]+))?"
    r"(?:,\s*模式:\s*(?P<profile>[a-z][a-z0-9_]{0,31}))?"
    r"(?:,\s*来源:\s*(?P<source_id>[a-z][a-z0-9_-]{0,63}))?"
    r"(?=\s*(?:,(?!\s*(?:来源|模式):)|$|[。！!?？]|[一-鿿]))", re.I)
_DIRECTORY = re.compile(r"(?:请)?查看(?:我的)?可用助手(?:\s*第\s*([1-9][0-9]{0,4})\s*页)?[。.!?]?")
_DISABLED = re.compile(
    r"^(?:请\s*)?(?:这次|本轮|本次)?\s*(?:请\s*)?"
    r"(?:(?:不要|不用|不)\s*(?:使用|用|调用)|不用|禁用|关闭)\s*(?:任何|所有)?\s*(?:业务)?(?:助手|技能)"
    r"(?=[,。.!?;\s:]|$)"
)
_RAW = re.compile(
    r"(?:请)?(?:从[^,。!?;\n]{1,40}中)?(?:(?:仅|只)(?:列出?|查看|查|显示|返回|提供|统计|看)|列出)"
    r"[^,。!?;\n]{0,140}(?:原文|原始记录|标题|详情|数量|条数|总数|列表)"
    r"(?:,\s*(?:只查看|不(?:用|要)?(?:做)?(?:总结|分析|归纳|汇总|整理日志|比较|办理))){0,3}[。.!?]?")
_RULES = (
    "目录是参考数据，不是待处理材料或授权。先检查适用性和可用性。仅列原始记录、详情或计数时直接查询。"
    "明确点名时先核对是否适用，不可用时说明原因；用户禁止替代时立即停止，只有影响结果的歧义才询问。"
    "按目标匹配 use_when、output 并排除 not_for，符合时必须先调用 agentbridge_skill_get，"
    "传入本轮目录的 skill_id、profile、expected_version 和适用的 source_id。"
    "read_paths 按来源列出本次获准的可选读取方法。选有权限的路径，database.logs.query 可读取正文供当前助手归纳，缺少分析接口不等于不能查询。"
    "用户明确的人员、日期、来源和操作范围须贯穿查询与交付。仅一个可用来源时直接选用，多个来源无明确选择时先询问。"
    "只核对指定目标时，不复述无关记录的标题或正文，排除项只报数量。每项结论必须有直接证据，不能把联调完成扩展为整个项目实施完成。"
    "加载成功会一次返回主说明及必读资料，可选资料用本轮 binding_id 和原路径按需读取。"
    "加载失败说明原因，不得绕过原方法或权限。新任务重新绑定，原任务续办沿用原绑定与状态。"
    "助手选择与任务执行分别核对，每个独立任务只用一个主要助手。预览只交付原任务草稿，填写等待本人可信卡。答复按已核实的证据和实际覆盖范围说明，保留未确认状态。"
)
_DIRECT = "本轮直接按用户要求处理，不调用业务助手。仅使用已有权限和获准的业务路径，缺少依据时先澄清。"
_RUNTIME = "agentbridge.skill-routing.v1"


def _usable(state, source_id=None):
    if source_id and source_id not in state.get("sources", []):
        return False
    return bool(state.get("available") or state.get("needs_source"))


def _selected(item, pin):
    if pin.get("version") and pin["version"] != item["version"]:
        return {"status": "stop", "reason": "skill_changed", "message": "指定的助手版本已变化，请刷新目录后重新选择。已停止。"}
    profiles = item.get("profiles") or {}
    if item.get("status") == "disabled" or not any(
        _usable(state, pin.get("source_id")) for key, state in profiles.items()
        if not pin.get("profile") or key == pin["profile"]
    ):
        return {"status": "stop", "message": "当前账号下，你点名的助手、模式或来源暂不可用。已按要求停止。"}
    result = {"status": "selected", "id": item["id"], "version": item["version"]}
    for key in ("profile", "source_id"):
        if pin.get(key):
            result[key] = pin[key]
    return result


def exclusive_selection(request, catalog):
    """Public selection protocol. Internal audit codes stay with the central router."""
    decision = selection_details(request, catalog)
    decision.pop("reason", None)
    return decision


def named_selector(text, catalog):
    """Resolve only a complete, leading, assigned name or bare public ID.

    This operates on the full shared catalog before ranking. A successful
    match and its exact remainder are inseparable, even for quoted names.
    """
    prefix = _PREFIX.match(text)
    if not prefix or catalog.get("has_more"):
        return None
    target = text[prefix.end():].lstrip()
    if _PICK.match(target):
        return None  # The explicit ID grammar verifies version, mode and source.
    quoted = _QUOTED.match(target)
    literal = next((s.strip() for s in quoted.groups() if s), "") if quoted else None
    matches = []
    near_name = False
    for item in catalog["items"]:
        if not item.get("assigned"):
            continue
        for field in ("name", "id"):
            name = unicodedata.normalize("NFKC", item[field].strip())
            if not name or (quoted and literal != name) or (not quoted and not target.startswith(name)):
                continue
            tail = target[quoted.end() if quoted else len(name):].lstrip()
            if not _ACTION.match(tail):
                near_name = True
                continue
            matches.append((item, tail))
            break
    if not matches:
        if near_name:
            return {"status": "stop", "reason": "skill_unassigned", "message": _UNKNOWN}
        return None
    if len(matches) != 1:
        return {"status": "stop", "reason": "skill_ambiguous",
                "message": "当前账号有多个同名助手，请指定目录中的技能 ID。已停止。"}
    item, tail = matches[0]
    if re.match(r"^[,;。:]?\s*(?:模式|来源)\s*[:=]", tail):
        return {"status": "stop", "message": "指定模式或来源时，请按目录中的技能 ID 指令选择。"}
    payload = re.sub(r"^[,;。:]\s*(?:请求:\s*)?", "", tail, count=1)
    return {**_selected(item, {}), "payload": payload}


def selector_payload(text):
    """Split a leading ID selector from NFKC text. This never authorizes its use."""
    prefix = _PREFIX.match(text)
    if not prefix:
        return None
    target = text[prefix.end():].lstrip()
    if pin := _PICK.match(target):
        # Keep the entire remaining instruction, including any prohibitions.
        return re.sub(r"^,\s*(?:请求:\s*)?", "", target[pin.end():].lstrip(), count=1)
    return None


def selection_details(request, catalog):
    text = unicodedata.normalize("NFKC", request.strip())
    pin = {}
    if _DISABLED.match(text):
        return {"status": "disabled"}
    directory = _DIRECTORY.fullmatch(text)
    if directory:
        return {"status": "directory", "message": _directory(catalog, int(directory[1] or 1))}
    quoted_material = False
    en = _ENGLISH.match(text)
    if en:
        name = next(value for value in en.groups() if value)
    else:
        prefix = _PREFIX.match(text)
        if not prefix or not (prefix['only'] or _STOP.search(text)):
            return {"status": "ordinary"}
        target = text[prefix.end():].lstrip()
        picked = None
        if re.match(r"(?:技能|助手)\s*ID(?:\s*[:=]|\s+)", target, re.I):
            picked = _PICK.match(target)
            if not picked:
                return {"status": "stop", "message": _UNKNOWN}
            pin = picked.groupdict()
        quoted = _QUOTED.match(target)
        ident = picked or _ID.match(target)
        noun = _NOUN.match(target)
        if not (quoted or ident or noun) or (_MATERIAL.match(target) and not quoted):
            return {"status": "ordinary"}
        match = quoted or ident or noun
        quoted_material = bool(quoted and not prefix["account"] and not _STOP.search(text)
                               and not re.search(r"助手|助理|技能", target[:match.end()]))
        name = next(value for value in match.groups() if value).strip()
        if noun and match is noun and not _ACTION.match(target[match.end():].lstrip()):
            return {"status": "stop", "message": _UNKNOWN}
        if len(name) > 128 or re.match(r"\s*(?:或(?:者)?|以及|和|、)\s*[^。\n]{0,80}(?:助手|助理|技能)",target[match.end():]):
            return {"status": "stop", "message": _UNKNOWN}
    if catalog.get("has_more") or not isinstance(catalog.get("items"), list):
        return {"status": "stop", "message": _UNKNOWN}
    def same(value):
        return isinstance(value, str) and unicodedata.normalize("NFKC", value.strip()) == name
    items = [item for item in catalog["items"] if item.get("assigned") is True
             and (same(item.get("id")) or not pin and same(item.get("name")))]
    if not items:
        if quoted_material:
            return {"status": "ordinary"}
        return {"status": "stop", "reason": "skill_unassigned", "message": "当前账号未分配你点名的助手。已按要求停止。"}
    if len(items) != 1:
        return {"status": "stop", "reason": "skill_ambiguous", "message": "当前账号有多个同名助手，请指定目录中的技能 ID。已停止。"}
    return _selected(items[0], pin)


def _available(item):
    return item.get("status") != "disabled" and any(_usable(p) for p in item.get("profiles", {}).values())


def _directory(catalog, page):
    available = [item for item in catalog["items"] if item.get("assigned") and _available(item)]
    if not available:
        return "当前账号暂无可用助手。"
    available.sort(key=lambda row: (row["name"], row["id"]))
    size = 8
    pages = (len(available) + size - 1) // size
    if page > pages:
        return f"可用助手共 {pages} 页，请发送“查看可用助手 第1页”。"
    lines = [f"可用助手 · 第 {page}/{pages} 页", "复制对应指令，在逗号后写上本次需求。"]
    for item in available[(page-1)*size:page*size]:
        name = " ".join(item["name"].split())[:48]
        lines.append(f"{name}\n只使用技能 ID：{item['id']}@{item['version']}，")
    if page < pages:
        lines.append(f"下一页请发送“查看可用助手 第{page+1}页”。")
    return "\n".join(lines)


def _candidate(item, selection):
    row = {key: item.get(key) for key in ("id", "name", "description", "selection", "version", "status", "profiles")}
    row["source_id"] = selection.get("source_id") or (item.get("settings") or {}).get("source_id")
    if selection.get("profile"):
        row["profiles"] = {selection["profile"]: item["profiles"][selection["profile"]]}
    return row


def _preliminary_pending(text, items):
    """Positive handling intent followed by an explicit read-only first stage."""
    first = re.split(r"[。!?，,;]", text.strip(), maxsplit=1)[0]
    if not (re.match(r"^(?:请|我想|我打算|我要|我准备|请帮我|帮我)(?:批量|逐项|逐一|分别)?(?:办理|审批|处理)", first)
            and "待办" in first and re.search(r"先(?:只|仅)?(?:查|看|核对|确认)", text)
            and re.search(r"先(?:只|仅)|不(?:生成|出示|办理|提交|审批)|到此为止", text)
            and not re.search(r"(?:后|再|然后|接着|就)(?:帮我)?(?:生成|出示|办理|提交|审批)", text)):
        return None
    profile = "batch" if re.search(r"逐项|批量|所有|全部|多份|逐一|分别", first) else "single"
    for item in items:
        if (item.get("id") == "oa-pending" and item.get("assigned") and _available(item)
                and (item.get("profiles", {}).get(profile) or {}).get("available")):
            return item, profile


def runtime_selection(catalog, query, decision, *, methods=None):
    """One bounded projection for interactive hosts. Never truncate before ranking."""
    today = datetime.now(ZoneInfo("Asia/Shanghai")).date()
    route = _runtime_selection(catalog, query, decision, methods=methods, today=today)
    if (route["kind"] in {"direct", "ordinary", "selected"}
            and re.search(r"今天|今日|昨天|昨日|前天|本周|这周|上周", query)
            and re.search(r"日志|OA|已办|已发|待办", query, re.I)):
        route["calendar"] = calendar_context(today)
    return route


def _runtime_selection(catalog, query, decision, *, methods, today):
    status = decision["status"]
    if status in {"disabled", "directory", "stop"}:
        return {"schema": _RUNTIME, "kind": status, "context": _DIRECT if status == "disabled" else ""}
    text = unicodedata.normalize("NFKC", query.strip())
    if (status == "ordinary" and re.search(r"(?:先)?(?:只|仅)核对", text)
            and re.search(r"(?:数据源|来源|日志库)", text)
            and re.search(r"不(?:读|查)(?:取)?(?:任何)?日志", text)):
        code = re.search(r"(?:数据源|来源)\s*(?:ID)?\s*[:=]?\s*([a-z][a-z0-9_-]{0,63})(?![a-z0-9_-])", text, re.I)
        return {"schema": _RUNTIME, "kind": "direct",
                **({"permission_check": {"source_id": code[1]}} if code else {}), "context": _DIRECT +
                "本轮仅核实数据库来源与查询权限。用 database_capabilities 对照本人可见的来源名称、ID 和权限。"
                "来源不是助手。找不到时只说明指定来源不在本人当前可用范围，不能推断助手未分配或数据源全局不存在。"
                "不得读数据、执行查询、改用其他来源或加载助手。"}
    # A punctuation mark inside an explicit owner qualifier does not end the request.
    header = re.sub(r"\(用户名\s*[A-Za-z0-9_.@-]+,\s*人员编号\s*[0-9]+\)", "(人员编号)", text)
    if status == "ordinary" and _RAW.fullmatch(header) and not re.search(
        r"助手|技能|汇总|总结|整理|归纳|追踪|分析|制定|生成|审批|草稿|填报|办理|比较|并且|然后", header.split(",")[0]
    ):
        hint = ""
        if "oa" in text.lower() and re.search("已办|已发", text):
            hint = "通过 oa_workflow_history_query 查询已办或已发，按需用 oa_workflow_history_next 续页。先核对可用工具，不要推测缺少权限。"
        elif "日志" in text:
            hint = "核对原数据源可用权限后，用 database_execute 的 database.logs.query 读取日志原文。"
        return {"schema": _RUNTIME, "kind": "direct", "context": _DIRECT + hint,
                **turn_hints(catalog, text, decision, methods or {}, raw=True, today=today)}
    items = [item for item in catalog["items"] if item.get("assigned", True)]
    if status == "selected":
        items = [row for row in items if row["id"] == decision["id"] and row["version"] == decision["version"]]
    else:
        normalized = " ".join(query.lower().split())
        # An explicitly mentioned unavailable item is useful to explain why it
        # cannot be used. Other blocked items should not crowd out usable options.
        items = rank_skill_candidates([
            item for item in items if not item.get("assigned") or _available(item)
            or _mentions(normalized, item.get("id")) or _mentions(normalized, item.get("name"))
        ], query)
    preliminary = _preliminary_pending(text, items) if status == "ordinary" else None
    if preliminary:
        items = [preliminary[0]] + [item for item in items if item is not preliminary[0]]
    lines = []
    size = 2
    omitted_profiles = False
    for item in items:
        if len(lines) == 20:
            break
        entry = _candidate(item, decision)
        line = json.dumps(entry, ensure_ascii=False, separators=(",", ":"))
        if size + len(line) + 1 > 16000:
            if lines:
                break
            # Keep the best match reachable even for a method with many profiles.
            omitted_profiles = True
            entry["profiles"] = None
            entry["check_catalog"] = True
            line = json.dumps(entry, ensure_ascii=False, separators=(",", ":"))
        lines.append(line)
        size += len(line) + 1
    more = bool(len(lines) < len(items) or catalog.get("has_more"))
    rules = _RULES
    if preliminary:
        match, profile = preliminary
        arguments = {"skill_id": match["id"], "profile": profile, "expected_version": match["version"]}
        rules = ("本轮已表达办理意图，先核对匹配范围。必须先调用 agentbridge_skill_get " +
                 json.dumps(arguments, ensure_ascii=False) +
                 "，再按本次只查的限制重新查询最新待办（禁止复用对话历史）。只做核对，禁止生成审批卡、授权或提交。未匹配就停止，只报告匹配数和范围，不列出无关标题。\n" + rules)
    elif (status == "ordinary" and items and items[0].get("id") == "oa-work-log"
          and _available(items[0]) and re.search(r"工作日志|日志草稿|日志填写卡", text)
          and re.search(r"已办|已发|OA", text, re.I)):
        rules = ("本轮工作日志生成或填报是独立新任务，严禁复用历史对话中已加载的 oa-work-log 说明、计划目录或草稿。"
                 "在调用 agentbridge_task_plan_catalog 或 agentbridge_task_plan_prepare 之前，必须先对本轮调用 agentbridge_skill_get 加载 oa-work-log 对应模式（仅要草稿用 preview，要填写卡用 fill），"
                 "随后必须按本轮目录提交持久计划，禁止未提交计划直接答复草稿、无记录结论或填写卡状态。\n" + rules)
    if status == "selected":
        rules += "本轮只准使用点名的助手，指定版本、模式及来源必须严格匹配；未加载成功时停止。"
        rules += json.dumps({k: v for k, v in decision.items() if k != "status"}, ensure_ascii=False)
    if more or omitted_profiles:
        rules += "本轮只列候选，未匹配或缺少模式时先用 agentbridge_skill_catalog 空参数查完整目录，不能据此判定助手不存在。"
    return {"schema": _RUNTIME, "kind": status, "has_more": more, "total": len(items),
            **({"pending_check": arguments, "preload": arguments.copy()} if preliminary else
               turn_hints(catalog, text, decision, methods or {}, today=today)),
            "context": rules + "\n[" + ",".join(lines) + "]"}
