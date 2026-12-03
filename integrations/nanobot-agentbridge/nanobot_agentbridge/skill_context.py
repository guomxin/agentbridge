"""Public, per-turn skill selection context for the two Python host adapters."""
import json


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


async def skill_context(session, host_meta=None):
    try:
        result = await session.call_tool("agentbridge_skill_catalog", {}, meta=host_meta)
        catalog = None if result.isError else result.structuredContent
    except Exception:
        catalog = None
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
    return SELECTION + "\n" + note + "\n[" + ",\n".join(entries) + "]"
