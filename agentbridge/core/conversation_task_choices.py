"""A private menu only locates an original task. It never executes the pending command.

The menu lives on its issuing turn. Only the immediately following ticket in
this epoch can spend it, using a complete receipt frozen before that intake.
Neither a shared Web render nor a different Bot can attest to that delivery.
"""
import hmac
import json
import re
import secrets
import time
import unicodedata

from . import conversation_context as context
from . import conversation_task_focus as focus
from .conversation_controls import enabled
from . import conversations as conv
from .conversation_quality import direct
from .store_transactions import store_transaction
from .task_state_rules import ACTIVE_TASK_STATUSES

_HEADER = "请选择本次要定位的"
_RETRY = "选择已失效或无法核实，未操作。请在本私聊重新发送「选择事项」或「选择清单」。"
_MENU = {
    "选择事项": "task", "切换事项": "task", "选择任务": "task", "查看当前事项": "task",
    "选择清单": "query", "选择待办清单": "query",
}
_ORDINAL = re.compile(r"(?:我)?(?:选|选择)第?([一二两三四五1-5])(?:个|项|条|份)?")
_CODE = re.compile(r"(?:我)?(?:选择码|选|选择)([1-9]\d{3})")
_TYPES = {"query": "OA 待办清单", "single": "OA 核对", "batch": "OA 批量核对",
          "fill": "日志填报", "preview": "日志草稿"}
_TTL = 300


def command(text):
    text = unicodedata.normalize("NFKC", text).strip().replace(" ", "").removesuffix("。")
    if text in _MENU:
        return _MENU[text]
    if text in {"退出事项", "退出当前事项", "退出选择"}:
        return "exit"
    if _ORDINAL.fullmatch(text) or _CODE.fullmatch(text):
        return "pick"
    if re.match(r"(?:我)?(?:选|选择)(?:第?[一二两三四五六七八九0-9]|码)", text):
        return "invalid"


def capture(db, row, route, incoming, seen, selected, options):
    """Only a preceding complete send to this very private chat can open a menu."""
    from .conversation_decisions import digest

    previous = db.execute(
        """SELECT t.*,c.options,c.version,d.reply_hash FROM conversation_turns t
           LEFT JOIN conversation_turn_contexts c ON c.turn=t.id
           LEFT JOIN conversation_decisions d ON d.turn=t.id
           WHERE t.subject=? AND t.conversation=? AND t.epoch=? AND t.ticket<?
           ORDER BY t.ticket DESC LIMIT 1""",
        (row["subject"], row["conversation"], row["epoch"], row["ticket"]),
    ).fetchone()
    if (not previous or previous["channel"] != "telegram" or previous["state"] != "answered"
            or previous["ticket"] != (selected or max(n for n, _ in seen)) or not previous["options"]
            or not previous["answer"] or previous["reply_hash"] != digest(previous["answer"])):
        return
    data = json.loads(previous["options"])
    if data.get("taskPick") and not selected:
        # Unlike a menu code, an acknowledged handoff can cross surfaces.
        options["priorPick"] = previous["ticket"]
        # A fresh Web render may attest a newer draft than the one picked.
        if data["taskPick"] != conv.digest(context._task_version(db, context._link(db, previous["id"]))):
            options["stalePick"] = True
    menu = data.get("taskMenu")
    if not menu:
        return
    if not selected:
        options["awaitingPick"] = True
    if (incoming is None or previous["endpoint"] != row["endpoint"]
            or previous["cursor_revision"] != row["cursor_revision"]
            or menu["generation"] != route["generation"]
            or conv.digest(previous["answer"]) != menu["answer"]
            or previous["version"] != context._version(db, previous, None)):
        return
    generation = conv.turn_generation(db, row["id"], route)
    last_id = db.execute(
        """SELECT max(message_id) FROM conversation_presentations
           WHERE turn=? AND surface=? AND generation=? AND version=?""",
        (previous["id"], row["endpoint"], generation, previous["version"]),
    ).fetchone()[0]
    if last_id and last_id < int(incoming["requestKey"].rsplit(":", 1)[1]):
        options["menuParent"] = previous["id"]


def _source(db, service, row, ticket):
    from . import conversation_tasks as tasks
    from .conversation_decisions import digest

    prior = db.execute(
        """SELECT t.*,d.reply_hash,l.task_id FROM conversation_turns t
           JOIN conversation_task_turns l ON l.turn=t.id JOIN conversation_decisions d ON d.turn=t.id
           WHERE t.ticket=? AND t.subject=? AND t.conversation=? AND t.epoch=?
             AND t.state='answered' AND t.ticket<?""",
        (ticket, row["subject"], row["conversation"], row["epoch"], row["ticket"]),
    ).fetchone()
    if (not prior or not prior["answer"] or prior["reply_hash"] != digest(prior["answer"])
            or prior["input_hash"] != digest(prior["prompt"].strip())):
        raise ValueError(_RETRY)
    task = tasks.describe(db, service, prior)
    if not task:
        raise ValueError(_RETRY)
    version = conv.digest(context._version(db, prior, task["taskId"]), task["status"], task["code"])
    return task, version


def _original_numbers(db, row, tid):
    """Resolve numbers from the sealed original selection, never from a prompt or title."""
    from . import actionable_results as actions
    from . import conversation_pending as pending

    key = db.execute("SELECT command FROM conversation_pending WHERE task=?", (tid,)).fetchone()
    _, command = actions._load_command(db, row["subject"], tid, key[0])
    original = db.execute(
        """SELECT p.*,t.answer,d.reply_hash FROM conversation_pending p
           JOIN conversation_turns t ON t.id=p.turn JOIN conversation_decisions d ON d.turn=t.id
           WHERE p.task=? AND p.subject=? AND p.conversation=? AND p.epoch=?
             AND p.operation=? AND p.source_hash=? AND t.state='answered'""",
        (command["sourceTaskId"], row["subject"], row["conversation"], row["epoch"],
         command["operationIdSource"], command["sourceHash"]),
    ).fetchone()
    if not original:
        raise ValueError(_RETRY)
    items = pending._rows(db, original, fresh=False)
    index = {items[n - 1]["affair_id"]: n for n in pending._visible(original, items)}
    numbers = [index[key] for key in command["affairIds"]]
    version = conv.digest(original["task"], original["operation"], original["source_hash"], numbers)
    return numbers, version


def _item(db, service, row, ticket):
    from . import conversation_pending as pending
    from . import conversation_heads
    from .conversation_tasks import _STATUS

    task, version = _source(db, service, row, ticket)
    kind = task["kind"]
    label = task["title"] if kind == "controlled" else _TYPES[kind]
    if kind == "query":
        original = db.execute(
            """SELECT p.*,t.answer,d.reply_hash FROM conversation_pending p
               JOIN conversation_turns t ON t.id=p.turn JOIN conversation_decisions d ON d.turn=t.id
               WHERE p.task=? AND t.ticket=?""",
            (task["taskId"], ticket),
        ).fetchone()
        current = conversation_heads.enabled(db, row["subject"])
        items = pending._rows(db, original, fresh=not current) if original else None
        if not items or not pending._visible(original, items):
            raise ValueError(_RETRY)
        version = conv.digest(version, original["operation"], original["source_hash"])
        label += " · " + str(len(items)) + " 项"
        if current:
            from .conversation_oa_selection import WORKFLOW_NAMES
            names = [WORKFLOW_NAMES.get(pending.pending_workflow(item), "未支持") for item in items[:2]]
            label += " · " + "、".join(names)
    else:
        if task["status"] not in ACTIVE_TASK_STATUSES | {"outcome_unknown"} and not task.get("canRestore"):
            raise ValueError(_RETRY)
        if kind in {"single", "batch"}:
            numbers, source = _original_numbers(db, row, task["taskId"])
            version = conv.digest(version, source)
            shown = "、".join(str(n) for n in numbers[:5])
            label += f" · 原清单第 {shown} 项" + (f"等 {len(numbers)} 项" if len(numbers) > 5 else "")
        progress = (task.get("card") or {}).get("progress")
        if kind == "batch" and progress:
            label += " · " + progress.split(" · ", 1)[0]
        label += " · " + _STATUS[task["status"]]
    from datetime import datetime, timezone, timedelta
    created, host = db.execute("SELECT created,host FROM conversation_turns WHERE ticket=?", (ticket,)).fetchone()
    if conversation_heads.enabled(db, row["subject"]):
        label += " · " + {"nanobot": "NanoBot", "pi": "Pi", "openclaw": "OpenClaw"}.get(host, "工作台")
    stamp = datetime.fromtimestamp(created, timezone(timedelta(hours=8))).strftime("%m-%d %H:%M")
    return task["taskId"], version, f"{label} · {stamp}"


def _tickets(db, row, family):
    kinds = {"oa": ["single", "batch"], "log": ["preview", "fill"], "query": ["query"]}
    # A lost acknowledgement permits only a fresh, redacted choice. Never
    # infer an ordinal from a list that wasn't verifiably shown.
    seen = row["context"]["seen"]
    return db.execute(
        """SELECT max(t.ticket) AS ticket FROM conversation_turns t
           JOIN conversation_turn_contexts c ON c.turn=t.id
           JOIN conversation_task_turns l ON l.turn=t.id
           JOIN conversation_business_tasks b ON b.task_id=l.task_id
           JOIN conversation_decisions d ON d.turn=t.id
           LEFT JOIN conversation_pending p ON p.task=b.task_id
           WHERE t.subject=? AND t.conversation=? AND t.epoch=? AND t.ticket<?
             AND t.state='answered' AND c.completed<=? AND d.reply_hash IS NOT NULL
             AND b.kind IN (SELECT value FROM json_each(?))
             AND (b.kind!='query' OR (p.turn=t.id AND t.ticket IN (SELECT value FROM json_each(?))))
           GROUP BY l.task_id ORDER BY ticket DESC LIMIT 30""",
        (row["subject"], row["conversation"], row["epoch"], row["ticket"], row["created"],
         json.dumps(kinds.get(family, kinds["oa"] + kinds["log"] + ["controlled"])), json.dumps(list(seen))),
    )


def _key(db, row, code):
    key = db.execute("SELECT secret FROM conversation_context_keys WHERE singleton=1").fetchone()[0]
    return hmac.digest(key, conv.digest("task-choice", row["subject"], code).encode(), "sha256").hex()


def _codes(db, row):
    # Avoid reissuing a live code even in another chat of the same owner.
    reserved = {key for key, in db.execute(
        """SELECT j.key FROM conversation_turns t JOIN conversation_turn_contexts c ON c.turn=t.id
           JOIN json_each(c.options,'$.taskMenu.entries') j
           WHERE t.subject=? AND t.created>? AND json_extract(c.options,'$.taskMenu.expires')>?""",
        (row["subject"], time.time() - 2 * _TTL, time.time()),
    )}
    numbers = secrets.SystemRandom().sample(range(1000, 10000), min(9000, 5 + len(reserved)))
    return [str(n) for n in numbers if str(n) not in reserved and _key(db, row, str(n)) not in reserved][:5]


def offer(service, claim, family, *, fallback=None):
    from . import conversation_tasks as tasks

    if not enabled("presentation-use"):
        return direct("共享交接已暂停。请在工作台核对原任务。", "decline", "task_paused", purpose="task")
    row = claim.row
    with store_transaction(service.tasks) as db:
        tasks._active(db, claim)
        choices = {}
        available = _codes(db, row)
        name = "清单" if family == "query" else "事项"
        lines = [_HEADER + name + "（只定位，未办理）"]
        for ticket, in _tickets(db, row, family):
            if not available:
                break
            try:
                _, version, label = _item(db, service, row, ticket)
            except (ValueError, KeyError, PermissionError):
                continue
            code = available.pop()
            if not choices:
                example = code
            choices[_key(db, row, code)] = [ticket, version]
            lines.append(f"{len(choices)}. {label}　选 {code}")
        if not choices:
            # Preserve any existing barrier. An empty initial conversation
            # has neither an invalid selection nor a menu to acknowledge.
            return direct(
                fallback or "没有可核实的候选，请先在共享会话查看原任务或原清单。",
                "reselect", "task_menu_empty", purpose="task",
            )
        focus.set_state(db, row, "pending")
        lines.append(f"最多列出最近 5 项。请在本私聊 5 分钟内发送对应选择码，例如「选 {example}」，"
                     "或直接回复本条「选第一项」。仅本会话下一条消息有效，选中后再发指令。")
        answer = "\n".join(lines)
        menu = dict(entries=choices, generation=conv.endpoints(db, row["subject"])[row["endpoint"]]["generation"],
                    protocol=2,
                    expires=time.time() + _TTL, answer=conv.digest(answer))
        db.execute("UPDATE conversation_turn_contexts SET options=json_set(options,'$.taskMenu',json(?)) WHERE turn=?",
                   (json.dumps(menu), row["id"]))
    return direct(answer, "clarify", "task_menu", purpose="task")


def validate_projection(db, service, row):
    """A prior list of candidates must disappear on access revocation."""
    if row["channel"] == "telegram" and (row["answer"] or "").startswith(_HEADER):
        menu = db.execute("SELECT json_extract(options,'$.taskMenu') FROM conversation_turn_contexts WHERE turn=?",
                          (row["id"],)).fetchone()
        if menu and menu[0]:
            for ticket, _ in json.loads(menu[0])["entries"].values():
                _source(db, service, row, ticket)


def pick(service, claim):
    from . import conversation_tasks as tasks

    if not enabled("presentation-use"):
        return direct("共享交接已暂停。请在工作台核对原任务。", "decline", "task_paused", purpose="task")
    row = claim.row
    ctx = row["context"]
    parent = ctx["options"].get("menuParent")
    if not parent:
        return direct(_RETRY, "reselect", "task_menu_invalid", purpose="task")
    with store_transaction(service.tasks) as db:
        tasks._active(db, claim)
        entry = db.execute(
            """SELECT t.*,json_extract(c.options,'$.taskMenu') AS menu
               FROM conversation_turns t JOIN conversation_turn_contexts c ON c.turn=t.id
               WHERE t.id=? AND t.subject=? AND t.conversation=? AND t.epoch=? AND t.endpoint=?
                 AND t.cursor_revision=? AND t.state='answered' AND t.ticket<?
                 AND NOT EXISTS (SELECT 1 FROM conversation_turns x
                      WHERE x.conversation=t.conversation AND x.epoch=t.epoch AND x.ticket>t.ticket AND x.ticket<?)""",
            (parent, row["subject"], row["conversation"], row["epoch"], row["endpoint"],
             row["cursor_revision"], row["ticket"], row["ticket"]),
        ).fetchone()
        if not entry or not entry["menu"] or not focus.waiting_for(db, row, parent):
            return direct(_RETRY, "reselect", "task_menu_invalid", purpose="task")
        menu = json.loads(entry["menu"])
        route = conv.endpoints(db, row["subject"])[row["endpoint"]]
        if (menu.get("protocol") != 2 or menu["expires"] <= time.time() or menu["generation"] != route["generation"]
                or menu["answer"] != conv.digest(entry["answer"])
                or not context.source(db, row, entry["ticket"])):
            return direct(_RETRY, "reselect", "task_menu_invalid", purpose="task")
        entries = menu["entries"]
        text = unicodedata.normalize("NFKC", claim.message).strip().replace(" ", "").removesuffix("。")
        if match := _CODE.fullmatch(text):
            code = _key(db, row, match[1])
        elif (ordinal := _ORDINAL.fullmatch(text)) and ctx["selected"] == entry["ticket"]:
            raw = ordinal[1].replace("两", "二")
            n = int(raw) if raw.isascii() else "一二三四五".index(raw) + 1
            positions = menu.get("positions", list(entries))
            code = positions[n - 1] if n <= len(positions) else None
        else:
            code = None
        if code not in entries:
            return direct(_RETRY, "reselect", "task_menu_invalid", purpose="task")
        ticket, expected = entries[code]
        try:
            tid, version, label = _item(db, service, row, ticket)
        except (ValueError, KeyError, PermissionError):
            return direct(_RETRY, "reselect", "task_menu_invalid", purpose="task")
        if expected != version:
            return direct(_RETRY, "reselect", "task_menu_invalid", purpose="task")
        db.execute("INSERT INTO conversation_task_turns VALUES(?,?)", (row["id"], tid))
        db.execute("""UPDATE conversation_turn_contexts
                      SET resolved_task=?,options=json_set(options,'$.taskPick',?)
                      WHERE turn=?""", (tid, conv.digest(context._task_version(db, tid)), row["id"]))
    return tasks._reply(service, claim, tid, f"已选定{label}。未执行操作，请另发指令。")
