"""Exact private navigation aliases. Never replay a host's private command."""

from dataclasses import replace
from hashlib import sha256
import re


SLASH = {
    "/pending": "list", "/agentbridge pending": "list",
    "/continue": "show", "/stop": "cancel", "/cancel": "cancel",
    "/status": "status", "/agentbridge": "about", "/agentbridge status": "about", "/start": "about",
}
# All three private adapters pass plain text. Avoid an unrecognised slash command.
_PAGES = {f"待处理第{n}页": n for n in range(2, 101)}
_HASHES = {sha256(text.encode()).hexdigest() for text in (*SLASH, *_PAGES)}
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
    action = "list" if text in _PAGES else SLASH.get(text)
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
            if not prior:
                return direct("无法核实原事项。请回复本私聊的任务消息，或发 /pending 重新选择。",
                              "reselect", "task_unavailable", purpose="task")
            if action not in ("pick", "status", "about") and not prior["task_id"]:
                from . import conversation_actions as actions
                waiting_items = [a for a in actions.rows(db, prior["id"])
                                 if a["state"] == "waiting" and a["kind"] in ("card", "login", "confirm", "cancellation")]
                if waiting_items:
                    lines = []
                    for idx, a in enumerate(waiting_items[:5], 1):
                        info = actions.describe(service, a)
                        label = info.get("title") or a["kind"]
                        if a["task_id"]:
                            try:
                                tdesc = tasks.describe(db, service, prior, task_id=a["task_id"])
                                label = f"{tdesc['title']}（编号 {tdesc['code']}）"
                            except PermissionError:
                                pass
                        lines.append(f"{idx}. {label}")
                    hint = ("请在工作台原会话取消或核对以上事项。" if action == "cancel"
                            else "请在安全卡片或工作台原会话中核对并继续以上事项。")
                    return direct("原消息包含以下待处理事项：\n" + "\n".join(lines) + "\n" + hint,
                                  "continue", "task_status", purpose="task")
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
    result = tasks.route(service, subject, token, host, claim, {"status": "ordinary"},
                         {"items": []}, question, None, still_active)
    if action == "list" and result and result.get("reason") in ("task_menu", "task_menu_empty"):
        from .store_transactions import store_transaction
        with store_transaction(store) as db:
            return _pending_page(db, service, row, result, _PAGES.get(text, 1))
    return result or deny()


def _pending_page(db, service, row, result, page):
    """Combine by task identity before page slicing. Only displayed legacy codes can select."""
    import json
    import time
    from . import conversation_actions as actions, conversation_task_choices as choices, conversation_decisions
    from . import conversation_tasks as tasks, conversations as conv
    from .conversation_quality import direct

    args = row["subject"], row["conversation"], row["epoch"]
    raw = db.execute("SELECT json_extract(options,'$.taskMenu') FROM conversation_turn_contexts WHERE turn=?",
                     (row["id"],)).fetchone()
    menu = json.loads(raw[0]) if raw and raw[0] else {}
    entries = menu.get("entries", {})
    lines = result["reply"].splitlines()
    items = {}
    for i, (key, pair) in enumerate(entries.items(), 1):
        linked = db.execute("""SELECT l.task_id,t.created FROM conversation_turns t
                 JOIN conversation_task_turns l ON l.turn=t.id WHERE t.subject=? AND t.conversation=?
                 AND t.epoch=? AND t.ticket=?""", (*args, pair[0])).fetchone()
        if linked and len(lines) > i and lines[i].startswith(f"{i}. "):
            items[linked[0]] = (linked[1], lines[i].split(". ", 1)[1], key, pair)
    # Older eligible tasks may be beyond the original five-code window.
    if len(entries) == 5:
        for ticket, in choices._tickets(db, row, "task"):
            try:
                task, version, label = choices._item(db, service, row, ticket)
            except (PermissionError, ValueError, KeyError):
                continue
            if task not in items:
                stamp = db.execute("""SELECT created FROM conversation_turns WHERE subject=? AND conversation=?
                                      AND epoch=? AND ticket=?""", (*args, ticket)).fetchone()[0]
                items[task] = (stamp, label, None, [ticket, version])
    seen = set(items)
    for a in db.execute("""SELECT a.*, t.subject, t.conversation, t.epoch, NULL AS output
            FROM conversation_actions a JOIN conversation_turns t ON t.id=a.turn
            WHERE t.subject=? AND t.conversation=? AND t.epoch=? AND t.state='answered'
            AND t.ticket<? AND a.state='waiting' AND a.expires>? AND a.kind IN ('card','login','confirm','cancellation')
            ORDER BY a.created DESC, a.action_id""", (*args, row["ticket"], time.time())):
        task = a["task_id"]
        identity = task or a["action_id"]
        if identity in items:
            continue
        source = db.execute("SELECT * FROM conversation_turns WHERE id=?", (a["turn"],)).fetchone()
        if not conversation_decisions.permitted(db, service, source, {"audience": "telegram"}):
            continue
        label = actions.describe(service, a).get("title") or a["kind"]
        if task:
            try:
                info = tasks.describe(db, service, source, task_id=task)
                label = f"{info['title']}（编号 {info['code']}）"
            except PermissionError:
                continue
        items[identity] = (a["created"], label + " · 仅在原卡或工作台处理", None, None)
    if not items or page == 1 and set(items) == seen and len(items) <= 5:
        return result
    rows = sorted(items.values(), key=lambda r: -r[0])
    start = (page - 1) * 5
    shown = rows[start:start + 5]
    if not shown:
        return direct("本页暂无待处理事项，请发 /pending 查看最新清单。", "continue", "task_status", purpose="task")
    title = choices._HEADER + "事项" if any(r[3] for r in shown) else "本会话待处理事项"
    lines = [f"{title}（第 {page} 页，共 {len(rows)} 项）"]
    mapping, order = {}, []
    available = choices._codes(db, row) if any(not k and pair for _, _, k, pair in shown) else []
    for n, (_, label, key, pair) in enumerate(shown, 1):
        if pair and not key and available:
            code = available.pop()
            key = choices._key(db, row, code)
            label += f"　选 {code}"
        if key:
            mapping[key] = pair
        order.append(key)
        lines.append(f"{n}. {label}")
    if mapping:
        lines.append("有选择码的条目可在 5 分钟内于本私聊下一条消息发送「选 四位码」，仅定位，不办理。")
    if len(seen) >= 30:
        lines.append("选择码只覆盖近期事项，较早事项请到工作台原会话查看。")
    if start + 5 < len(rows):
        lines.append(f"下一页请发「待处理第{page + 1}页」。" if page < 100 else "其余事项请在工作台原会话查看。")
    reply = "\n".join(lines)
    if menu:
        menu.update(entries=mapping, positions=order, answer=conv.digest(reply))
        db.execute("UPDATE conversation_turn_contexts SET options=json_set(options,'$.taskMenu',json(?)) WHERE turn=?",
                   (json.dumps(menu), row["id"]))
    if mapping:
        return {**result, "reply": reply}
    return direct(reply, "continue", "task_status", purpose="task")
