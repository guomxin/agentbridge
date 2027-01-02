"""Exact private navigation aliases. Never replay a host's private command."""

from dataclasses import replace
from hashlib import sha256
import re
import unicodedata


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
_NUMBER = re.compile(r"([1-9][0-9]?)")
_DENIED = "当前私聊未开放此命令。请在工作台查看原任务。"


def reserved(digest):
    return isinstance(digest, str) and digest in _HASHES


def menu_selection(db, row, options, prompt):
    """Reserve an exact response to an actual private menu, never an ordinary list."""
    from . import conversation_task_choices as choices

    text = unicodedata.normalize("NFKC", prompt).strip().replace(" ", "").removesuffix("。")
    if choices._CODE.fullmatch(text):
        if options.get("menuParent"):
            return True
    elif not (_NUMBER.fullmatch(prompt.strip()) or choices._ORDINAL.fullmatch(text)):
        return False
    # A superseded menu must still reject a quote locally. Only pick() can
    # accept it after checking the live parent, delivery and object versions.
    return bool(db.execute(
        """SELECT 1 FROM conversation_turn_contexts c
           JOIN conversation_turns t ON t.ticket=c.selected
           JOIN conversation_turn_contexts p ON p.turn=t.id
           WHERE c.turn=? AND c.selection='reply' AND t.subject=? AND t.conversation=? AND t.epoch=?
             AND t.endpoint=? AND t.ticket<? AND t.state='answered'
             AND json_extract(p.options,'$.taskMenu') IS NOT NULL""",
        (row["id"], row["subject"], row["conversation"], row["epoch"], row["endpoint"], row["ticket"]),
    ).fetchone())


def status_text(service, subject, token, route, host, *, directory):
    from . import conversation_tool_catalog as catalog

    name = {"openclaw": "OpenClaw", "nanobot": "NanoBot", "pi": "Pi"}[host]
    answer = (f"{name} 私聊已绑定，统一会话已连接。发 /pending 查找本会话中的任务，"
              "回复任务消息发 /continue 查看原卡。/stop 或 /cancel 只申请取消，需在工作台确认。"
              "暂停推送请用 /pause。")
    if directory:
        try:
            service.user_grants.require_tool(subject, catalog.PROFILE, {})
            names = {tool["name"] for tool in catalog.definitions(service, subject, token, route)}
            if catalog.PROFILE in names:
                answer += "\n本入口可用服务：" + "、".join(catalog.profile_domains(names)) + "。"
        except (PermissionError, KeyError, ValueError):
            answer += "\n暂时无法核实可用服务，请稍后重新查看。"
    return answer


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
    if not action and route.get("autonomy"):
        with store._connect() as db:
            if menu_selection(db, row, ctx["options"], text):
                action = "pick"
                choice = _NUMBER.fullmatch(text)
    elif not action and route.get("navigation"):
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
                        info = actions.describe(service, a, db=db)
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
        answer = status_text(service, subject, token, route, row["host"],
                             directory=text in ("/agentbridge", "/agentbridge status"))
        if action == "status" and reply:
            answer = "已核实被引用的回复已投递到本私聊。业务进度请在原任务中查看。"
        return direct(answer, "continue", "task_status", purpose="task")
    if choice:
        # Translate a quoted ordinal only for pick(). Preserve the input hash
        # and the original text on the turn.
        claim = replace(claim, message="选第" + choice[1] + "项")
    result = _navigate(service, token, claim, action, still_active)
    if action == "list" and result and result.get("reason") in ("task_menu", "task_menu_empty"):
        from .store_transactions import store_transaction
        with store_transaction(store) as db:
            return _pending_page(db, service, row, result, _PAGES.get(text, 1))
    return result or deny()


def _navigate(service, token, claim, action, still_active):
    """Use the command's fixed operation without parsing synthetic business prose."""
    from . import conversation_followups as followups
    from . import conversation_task_choices as choices
    from . import conversation_task_focus as focus
    from .conversation_controls import enabled
    from .conversation_quality import direct
    from .conversation_resume import resume

    row = claim.row
    try:
        if action == "list":
            return choices.offer(service, claim, "task")
        if action == "pick":
            picked = choices.pick(service, claim)
            if picked["reason"] == "task_menu_invalid":
                focus.block(service, claim)
                picked["reply"] = "选择已失效或无法核实，未操作。请在本私聊重新发送 /pending。"
            return picked
        if action == "cancel" and not enabled("task-actions"):
            return direct("共享任务操作已暂停。请在工作台核对原任务。", "decline", "task_paused", purpose="task")
        with service.tasks._connect() as db:
            focus.guard(db, row)
        # 查看 cannot advance a submission. 取消 only requests a separate
        # trusted confirmation in the workspace.
        operation = {"show": "查看", "cancel": "取消"}[action]
        return resume(service, row["subject"], token, claim, operation, None, still_active)
    except followups.Clarify as exc:
        if exc.menu and not row["context"]["selected"] and still_active():
            return choices.offer(service, claim, exc.menu, fallback=str(exc))
        if not exc.menu:
            focus.block(service, claim)
        return exc.decision("task")
    except (ValueError, KeyError, PermissionError):
        return direct("无法核实原任务或权限。请在工作台查看原任务，勿重复提交。",
                      "decline", "task_unavailable", purpose="task")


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
        label = actions.describe(service, a, db=db).get("title") or a["kind"]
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
