"""Exact private navigation aliases. Never replay a host's private command."""

from dataclasses import replace
from hashlib import sha256
import re


SLASH = {
    "/pending": "list", "/agentbridge pending": "list",
    "/continue": "show", "/stop": "cancel", "/cancel": "cancel",
    "/status": "status", "/agentbridge": "about", "/agentbridge status": "about", "/start": "about",
}
_HASHES = {sha256(text.encode()).hexdigest() for text in SLASH}
_ALIASES = {
    "找回原卡": "list", "找回卡片": "list", "查看待处理任务": "list",
    "停止任务": "cancel", "取消任务": "cancel",
}
_PICK = re.compile(r"(?:继续|停止|找回原卡)?\s*([1-9][0-9]?)")
_DENIED = "当前私聊未开放此命令。请在工作台查看原任务。"


def reserved(digest):
    return isinstance(digest, str) and digest in _HASHES


def resolve(store, service, host, token, claim, still_active):
    from . import conversation_context as context
    from . import conversation_tasks as tasks
    from . import conversation_tool_catalog as catalog
    from . import conversations as conv
    from .conversation_quality import direct

    row = claim.row
    if row["channel"] != "telegram":
        return
    text = claim.message.strip()
    action = SLASH.get(text)
    route = row.get("tool_route") or {}
    ctx = row["context"]
    reply = ctx["selection"] == "reply"
    choice = None
    if not action and route.get("navigation") and not route.get("autonomy"):
        action = _ALIASES.get(text)
        if reply:
            if choice := _PICK.fullmatch(text):
                action = "pick"
            elif text in ("停止", "继续", "继续办理"):
                action = "cancel" if text == "停止" else "show"
    if not action:
        return

    def deny():
        return direct(_DENIED, "decline", "task_scope", purpose="task")

    subject = row["subject"]
    if (claim.choice or not row["context_protocol"] or not route.get("navigation")
            or route != catalog.select(row, host, *row["tool_request"]) or not still_active()):
        return deny()
    with store._connect() as db:
        db.execute("BEGIN")
        current = conv.endpoints(db, subject).get(row["endpoint"])
        if conv.approved_tool_route(db, subject, current, "navigation", selected=route) != route:
            return deny() if text in SLASH else None
        if reply:
            prior = context.source(db, row, ctx["selected"])
            if action == "pick" and not ctx["options"].get("menuParent"):
                # A stale reply to a real menu must not become a model prompt.
                # Ordinary ordinal replies to business lists keep their own routing.
                if prior and not db.execute(
                    "SELECT 1 FROM conversation_turn_contexts WHERE turn=? AND json_extract(options,'$.taskMenu') IS NOT NULL",
                    (prior["id"],),
                ).fetchone():
                    return
            if prior and text in ("继续", "继续办理") and not prior["task_id"]:
                return
            if not prior or (action not in ("pick", "status", "about") and not prior["task_id"]):
                return direct("无法核实原事项。请回复本私聊的任务消息，或发 /pending 重新选择。",
                              "reselect", "task_unavailable", purpose="task")
            if action == "list":
                action = "show"
    try:
        catalog.verify(service, subject, host, token)
    except (PermissionError, ValueError, KeyError):
        return deny()
    if action in ("about", "status"):
        name = {"openclaw": "OpenClaw", "nanobot": "NanoBot", "pi": "Pi"}[row["host"]]
        answer = (f"{name} 私聊已绑定，统一会话已连接。发 /pending 查找本会话中的任务，"
                  "回复任务消息发 /continue 查看原卡。/stop 或 /cancel 只申请取消，需在工作台确认。"
                  "暂停推送请用 /pause。")
        if action == "status" and reply:
            answer = "已核实被引用的回复已投递到本私聊。业务进度请在原任务中查看。"
        return direct(answer, "continue", "task_status", purpose="task")
    if action == "pick":
        # Keep the real prompt/hash on the turn. Only the original five-minute
        # same-chat menu may translate a quoted ordinal. Picking never acts.
        question = "选第" + choice[1] + "项"
        claim = replace(claim, message=question)
    else:
        # "查看" cannot resume a prepared submission. Cancellation only issues
        # a request for a separate trusted confirmation in the workspace.
        question = {"list": "选择事项", "show": "查看原任务", "cancel": "取消原任务"}[action]
    return tasks.route(service, subject, token, host, claim, {"status": "ordinary"},
                       {"items": []}, question, None, still_active) or deny()
