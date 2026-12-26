"""Present only the current shared catalog. Displayed controls grant no access."""

import re
import unicodedata

from agentbridge.workspace.skill_choice import host_message, normalize_choice

from .chat_mirror import public_mirror_text
from .skill_selection import _available, _usable


DETAIL = re.compile(
    r"(?:请)?查看助手详情\s*[:]?\s*([a-z][a-z0-9-]{0,63})(?:@([0-9]+\.[0-9]+\.[0-9]+))?"
    r"(?:\s*第\s*([1-9][0-9]{0,4})\s*页)?[。.!?]?"
)
RESET = "恢复会话自动匹配"
INVALID = "原助手、版本、模式或来源已变化，请重新选择或发送「恢复会话自动匹配」。"
GUIDE = "发送「查看会话默认助手」核对默认设置。"
_MODES = {"review": "总结与复核", "track": "进展追踪", "search": "案例检索", "preview": "草稿预览",
          "fill": "准备填写", "single": "单项办理", "batch": "批量办理", "use": "使用"}


def guide(catalog, listing):
    # Link to an actual visible version on this page. Never suggest a
    # hard-coded assistant that the current account may not have.
    for item in catalog["items"]:
        key = f"{item['id']}@{item['version']}"
        if item["assigned"] and _available(item) and f"\n只使用技能 ID：{key}，" in listing:
            return f"查看获准模式、来源和完整指令，请发送「查看助手详情 {key}」。可替换为上方其他助手的 ID 和版本。\n{GUIDE}"
    return GUIDE


def labels(catalog, choice):
    """A source still valid for a different profile cannot keep a preference valid."""
    item = next((s for s in catalog["items"] if s["id"] == choice["skill_id"]
                 and s["version"] == choice["version"] and s["assigned"] and _available(s)), None)
    selected, source = choice.get("profile"), choice.get("source_id")
    if not item or not any(
        (not selected or selected == key) and _usable(state, source)
        for key, state in item["profiles"].items()
    ):
        return {"skillInvalid": True, "skillName": INVALID}
    result = {"skillName": item["name"]}
    if selected:
        result["skillMode"] = item["profiles"][selected].get("conversation_mode")
    if source:
        result["sourceName"] = catalog["source_names"].get(source, source)
    return result


def preference_text(catalog, choice):
    if not choice:
        return "本会话正在自动匹配助手。发送「查看可用助手」可选择本轮助手。"
    if choice.get("disabled"):
        return "本会话已关闭自动匹配。发送「恢复会话自动匹配」可以恢复。"
    info = labels(catalog, choice)
    if info.get("skillInvalid"):
        return INVALID
    summary = " · ".join(filter(None, (info["skillName"], choice["version"], choice.get("profile"),
                                        info.get("sourceName"))))
    return f"会话默认 · {summary}。发送「恢复会话自动匹配」可取消默认设置。"


def _prompt(sid, profile):
    if sid == "oa-work-log":
        action = "预览工作日志草稿" if profile == "preview" else "准备填写工作日志，先核对，不提交"
        return "根据昨天的 OA 已办和已发" + action + "。"
    return {
        "oa-pending": "查询我的 OA 待办",
        "log-review": "请总结人员编号____今天的工作日志。",
        "issue-tracking": "从人员编号____今天的工作日志中追踪接口联调进展。",
        "similar-cases": "在人员编号____今天的工作日志中查找接口超时的相似案例。",
    }.get(sid, "____")


def details(catalog, message):
    text = unicodedata.normalize("NFKC", message.strip())
    if not re.match(r"(?:请)?查看助手详情", text):
        return None
    match = DETAIL.fullmatch(text)
    if not match:
        return "请按「查看助手详情 助手ID」单独查询，助手 ID 可在「查看可用助手」中找到。"
    sid, version, page = match.groups()
    item = next((s for s in catalog["items"] if s["id"] == sid and s["assigned"] and _available(s)
                 and (not version or s["version"] == version)), None)
    unavailable = "当前会话无法使用指定助手或版本，请发送「查看可用助手」重新选择。"
    if not item:
        return unavailable
    commands = []
    for profile, state in sorted(item["profiles"].items()):
        if not _usable(state):
            continue
        for source in sorted(state.get("sources") or []) or [None]:
            if not source and state.get("needs_source"):
                continue
            choice = {"skill_id": sid, "version": item["version"], "profile": profile}
            label = _MODES.get(profile, profile) if state.get("conversation_mode") != "text" else "文字处理"
            if source:
                choice["source_id"] = source
                name = " ".join(catalog["source_names"].get(source, source).split())[:48]
                label += " · " + (public_mirror_text(name) or source)
            command = host_message(normalize_choice(choice), _prompt(sid, profile))
            commands.append(label + "\n" + command)
    if not commands:
        return unavailable
    size, number = 5, int(page or 1)
    pages = (len(commands) + size - 1) // size
    key = f"{sid}@{item['version']}"
    if number > pages:
        return f"可用指令共 {pages} 页，请发送「查看助手详情 {key} 第1页」。"
    title = public_mirror_text(" ".join(item["name"].split())[:48]) or sid
    lines = [f"{title} · {key} · 第 {number}/{pages} 页", "复制一条指令，填好空白或替换请求后发送。仅对本轮生效。"]
    if sid == "log-review":
        lines.append("也可以替换请求内容，用本轮选定的来源生成周报或核对后续。")
        lines.append("请根据人员编号____上周的工作日志生成周报草稿。")
        lines.append("请核对人员编号____上周的工作日志，补查本周日志核对后续。")
    lines.extend(commands[(number - 1) * size:number * size])
    if number < pages:
        lines.append(f"下一页请发送「查看助手详情 {key} 第{number + 1}页」。")
    return "\n".join(lines)
