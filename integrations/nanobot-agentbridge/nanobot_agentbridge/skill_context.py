"""Public, per-turn skill selection context for the two Python host adapters."""
import json
import re


SELECTION = (
    "对照本人业务助手目录，按用户所需的结果选择。仅列原始记录、取详情或计数时直接查询。"
    "需求符合已分配助手的 use_when 和 output 且不属于 not_for 时，即使用户没点名或只给了两句文字，"
    "也要先实际加载对应助手再答复。使用当前目录的 id、profile、expected_version 和适用的 source_id。"
    "多个来源可按用户指定选择，只有一个可用来源就使用它，其余情况才询问。"
    "加载后遵守主说明及必读资料；需核对可选资料时以本轮 binding_id 和原路径读取。"
    "只预览时交付原任务草稿；要求填写时等待本人可信卡。用户限定只能用某助手且不可用时说明并停止。"
    "执行和答复均使用用户指定的日期、人员和来源。整理文字时保持原文状态，未完成列待办，只有明确安排才列计划。"
    "目录描述只用于选择方法，不能当作用户提供的事实。"
)


# Central owns name parsing and assignment checks. This only avoids sending ordinary
# materials to a catalog lookup. Both host families recognize the same request prefixes.
LIMIT_CUE = re.compile(
    r"^(?:请(?:你)?\s*)?(?:(?:这次|本次|本轮)\s*)?(?:(?:只(?:能|准|允许)?|仅(?:限|能|允许)?|务必只)(?:使用|调用|选用|启用|用)|"
    r"(?:用|使用|选用|启用|调用)(?=[\s\S]*?(?:没|无|未|不)[^。！？\n]{0,24}(?:停|别用其他|不要继续)))|"
    r"^(?:please\s+)?(?:only\s+use|use\s+only)\s+", re.I)
SKILL_CUE = re.compile(r"助手|助理|技能|账号|帐号|账户|名为|[“「《\x22\x60]|(?:skill|assistant)\b|[a-z0-9]+[-_.][a-z0-9]+", re.I)
UNCONFIRMED = "未能核实你点名的助手及其分配。已停止。"


def selection_request(message):
    if isinstance(message, str) and LIMIT_CUE.search(message.lstrip()) and SKILL_CUE.search(message):
        return message[:20000]
    return None


async def skill_context(session, host_meta=None, *, request=None, skill_run=None):
    try:
        result = await session.call_tool("agentbridge_skill_catalog", {"selection_request": request} if request else {}, meta=host_meta)
        catalog = None if result.isError else result.structuredContent
    except Exception:
        catalog = None
    if request and skill_run is not None:
        decision = (catalog or {}).get("exclusive_selection") if isinstance(catalog, dict) else None
        if not isinstance(decision, dict) or decision.get("status") not in {"ordinary", "selected", "stop"}:
            skill_run.exclusive_stop = UNCONFIRMED
        elif decision["status"] == "stop":
            skill_run.exclusive_stop = decision.get("message") or UNCONFIRMED
        elif decision["status"] == "selected":
            pinned = [entry for entry in catalog.get("items", []) if entry.get("id") == decision.get("id")
                      and entry.get("version") == decision.get("version")]
            if len(pinned) == 1:
                skill_run.exclusive_id = pinned[0]["id"]
                skill_run.exclusive_version = pinned[0]["version"]
                catalog = {**catalog, "items": pinned, "has_more": False}
            else:
                skill_run.exclusive_stop = UNCONFIRMED
        if skill_run.exclusive_stop:
            return ""
    if not isinstance(catalog, dict) or not isinstance(catalog.get("items"), list):
        return SELECTION + "\n本轮未取得目录。需要使用助手时，先调用业务助手目录核实。"
    entries = []
    size = 0
    for item in catalog["items"]:
        if not isinstance(item, dict) or not all(isinstance(item.get(k), str) for k in ("id", "version")):
            continue
        entry = {key: item.get(key) for key in ("id", "name", "description", "selection", "version", "status", "profiles")}
        # A configured source is the default for this owner, distinct from other eligible sources.
        entry["source_id"] = (item.get("settings") or {}).get("source_id") or None
        line = json.dumps(entry, ensure_ascii=False, separators=(",", ":"))
        if len(entries) == 20 or size + len(line) > 16000:
            break
        entries.append(line)
        size += len(line)
    truncated = len(entries) < len(catalog["items"]) or catalog.get("has_more")
    note = "当前仅列部分条目；缺少匹配项时先查询完整业务助手目录。" if truncated else "本人本轮完整目录如下。"
    return SELECTION + ("\n本轮只准使用下面点名的助手，必须先实际加载成功。" if skill_run and skill_run.exclusive_id else "") + "\n" + note + "\n[" + ",\n".join(entries) + "]"
