"""Shared OA pending lists and exact, human-selected preparation commands.

The list is a read, outside the write skill's manifest. A list code only names
an answered turn. Authority and targets always come from the original central
operation, never from the text of a message or the requesting host.
"""

import re
import json
import secrets
from datetime import timedelta
from hashlib import sha256

from . import actionable_results as actions
from .business_skills import SkillRejected, validate_skill_bundle
from .chat_mirror import public_mirror_text
from .conversation_oa_selection import WORKFLOW_NAMES, selection
from agentbridge.adapters.seeyon_pending_batch import pending_workflow
from .conversation_quality import SelectionError, direct
from .endpoint_instances import endpoint_instances, instance_key
from .pending_query_intent import is_current_own_pending_query
from .quick_queries import CAPABILITY
from .store_transactions import store_transaction


class PendingError(SelectionError):
    """A fixed, public explanation suitable for the direct reply."""

    @classmethod
    def changed(cls):
        return cls(_CHANGED, outcome="reselect", reason="pending_changed")

    @classmethod
    def denied(cls):
        return cls(_UNAVAILABLE, outcome="decline", reason="pending_unavailable")


class ChooseList(PendingError):
    menu = "query"


_CHANGED = "待办清单、身份或权限已变化。请重新查询我的 OA 待办。"
_EXISTING = "所选事项已有办理任务，请从原任务继续，未重复准备。"
_UNAVAILABLE = "当前入口、身份或权限无法办理，请检查登录状态和助手分配。"
_CLARIFY = "请说明要查看或办理原清单中的哪一项。发送「查看第 X 条详情」或「办理第 X 项待办」，把 X 换成所选序号。"
_UNSUPPORTED_WORKFLOW = "所选待办包含暂未适配的表单字段或审批节点，暂不支持自动办理，请前往 OA 人工处理（本次未提交）。"
INCOMPLETE = "未能核实完整的 OA 待办清单，本次未办理。请重新发送「查询我的 OA 待办」后再选择。"


def initialize(db):
    db.execute("""CREATE TABLE IF NOT EXISTS conversation_candidates(
        turn TEXT PRIMARY KEY, conversation TEXT NOT NULL, epoch INTEGER NOT NULL, source TEXT NOT NULL,
        code TEXT UNIQUE NOT NULL, numbers TEXT NOT NULL, consumed TEXT)""")
    db.execute("""
        CREATE TABLE IF NOT EXISTS conversation_pending(
            task TEXT PRIMARY KEY, turn TEXT UNIQUE NOT NULL, subject TEXT NOT NULL,
            conversation TEXT NOT NULL, epoch INTEGER NOT NULL, authority TEXT NOT NULL,
            profile TEXT NOT NULL, code TEXT, operation TEXT, source_hash TEXT, command TEXT,
            UNIQUE(subject,conversation,epoch,code))
    """)


def erase(db, cid):
    db.execute("DELETE FROM conversation_candidates WHERE conversation=?", (cid,))
    db.execute("DELETE FROM conversation_pending WHERE conversation=?", (cid,))


def intent(message):
    if is_current_own_pending_query(message):
        return "query"
    if selected := selection(message):
        return selected.kind
    return None


def _authority(service, db, subject):
    service.user_grants.require_capability(subject, CAPABILITY)
    session = actions._oa_session(db, subject)
    identity = actions._oa_identity(session)
    if not identity or session.get("state") != "active":
        raise PendingError("请先在工作台核实本人的 OA 登录，再查询待办。", outcome="decline", reason="oa_login")
    grant = service.user_grants.get(subject)
    if not grant:
        raise PendingError.denied()
    return actions._hash([identity, grant["revision"]])


def _rows(db, source, *, fresh):
    _, pending = actions._source(db, source["subject"], source["task"], source["operation"], fresh=fresh)
    if actions._hash(pending) != source["source_hash"]:
        raise PendingError.changed()
    return pending["items"]


def checked_query(db, subject, task, operation):
    """A successful read can still have an incomplete or malformed list."""
    try:
        return actions._source(db, subject, task, operation)[1]
    except actions.ActionableResultError as exc:
        if exc.code not in {"ACTION_SOURCE_INCOMPLETE", "ACTION_SOURCE_INVALID"}:
            raise
        return None


def task_source(db, subject, task_id):
    # New approvals have one source per action. The owner-bound task retains the
    # original command; a released/cleared action must not revive an old card.
    return db.execute("""SELECT b.subject,b.task_id AS task,b.kind AS profile,b.request_hash AS authority,
                    json_extract(t.summary_json,'$.command.commandKey') AS command
                FROM conversation_business_tasks b JOIN conversation_actions a USING(task_id)
                JOIN agent_tasks t ON t.task_id=b.task_id AND t.user_subject=b.subject
                WHERE b.subject=? AND b.task_id=? AND b.kind IN ('single','batch') AND a.kind IN ('confirm','card')""",
                (subject, task_id)).fetchone() or db.execute(
        "SELECT * FROM conversation_pending WHERE subject=? AND task=?", (subject, task_id)
    ).fetchone()


def permitted(service, db, subject, task_id):
    """A read may stay visible after selection expiry, but never after an authority change."""
    try:
        source = task_source(db, subject, task_id)
        if not source or source["authority"] != _authority(service, db, subject):
            return False
        return _check_source(service, db, source)
    except (ValueError, KeyError, TypeError, PermissionError):
        return False


def _check_source(service, db, source):
    subject, task_id = source["subject"], source["task"]
    if source["profile"] == "query":
        if not source["operation"]:
            return actions._owned_task(db, subject, task_id)["status"] != "succeeded"
        _rows(db, source, fresh=False)
    else:
        _, command = actions._load_command(db, subject, task_id, source["command"])
        actions._require_grants(service, subject, command["selectedItems"])
        actions._reviewed_current_skill(service, subject, source["profile"], db)
        binding = actions._binding(service, subject, task_id, command, db)
        return (binding["profile"] == source["profile"]
                and command["skillHash"] == binding["snapshot"]["content_hash"])
    return True


def _blocked_history(service, db, source):
    """Status only. Never reissue the old card, sign a reference or resume an operation."""
    from . import conversation_cards, conversation_tasks, skill_continuity

    if source["profile"] not in ("single", "batch") or not _check_source(service, db, source):
        return
    task = db.execute(conversation_tasks._JOIN + """
        WHERE b.task_id=? AND b.subject=? AND b.conversation=? AND b.epoch=? AND b.kind=?""",
        (source["task"], source["subject"], source["conversation"], source["epoch"], source["profile"])
    ).fetchone()
    binding = service.skills.for_task(source["subject"], source["task"], db)
    if (not task or not binding or task["binding"] != binding["binding_id"]
            or task["content_hash"] != binding["snapshot"]["content_hash"]
            or not skill_continuity.contract_changed(service.skills, db, binding)):
        return
    card = conversation_cards.describe(db, task, task["status"])
    label = "等待本人核对" if card["action"] == "open" else card["label"]
    return f"旧版待办（只读） · {label}。办理范围已变更，原卡不能接续。请在工作台核实原任务，勿重复提交。"


def history(service, db, turn):
    """Reconstruct a display-only receipt after a verified same-account login.

    Replay the recorded session transitions backwards to recover the exact
    generation at task creation. A rebind, missing event, revoked grant or
    changed principal cannot match. Never expose an old input, card or prompt.
    """
    from . import conversation_cards, conversation_tasks

    subject = turn["subject"]
    if not service or turn["state"] != "answered":
        return
    source = db.execute(
        """SELECT p.*,t.answer,d.reply_hash FROM conversation_pending p
           JOIN conversation_turns t ON t.id=p.turn
           JOIN conversation_decisions d ON d.turn=p.turn
           JOIN conversation_task_turns l ON l.task_id=p.task AND l.turn=t.id
           JOIN conversation_directory f ON f.conversation=p.conversation AND f.archived=0
           WHERE p.turn=? AND p.subject=? AND p.conversation=? AND p.epoch=?""",
        (turn["id"], subject, turn["conversation"], turn["epoch"]),
    ).fetchone()
    if not source:
        return
    try:
        if _authority(service, db, subject) == source["authority"]:
            return _blocked_history(service, db, source)
        session = actions._oa_session(db, subject)
        identity = actions._oa_identity(session)
        from datetime import datetime, timezone
        created = datetime.fromtimestamp(turn["created"], timezone.utc).isoformat()
        state = "active"
        for event in db.execute(
            """SELECT previous_state,new_state,source FROM session_events
               WHERE session_id=? AND user_subject=? AND system_id='oa'
               AND event_type='state_changed' AND created_at>? ORDER BY created_at DESC,rowid DESC""",
            (session["session_id"], subject, created),
        ):
            if event["source"] == "admin_rebind" or event["new_state"] != state:
                return
            state = event["previous_state"]
            identity["authorityGeneration"] -= 1
        if (state != "active" or identity["authorityGeneration"] < 1
                or actions._hash([identity, service.user_grants.get(subject)["revision"]]) != source["authority"]
                or not _check_source(service, db, source)):
            return
        task = db.execute(conversation_tasks._JOIN + """
              WHERE b.task_id=? AND b.subject=? AND b.conversation=? AND b.epoch=? AND b.kind=?""",
            (source["task"], subject, source["conversation"], source["epoch"], source["profile"])).fetchone()
        if not task:
            return
        binding = conversation_tasks._binding(service, db, subject, task["task_id"], task["kind"])
        if ((binding and binding["binding_id"]) != task["binding"]
                or (binding and binding["snapshot"]["content_hash"]) != task["content_hash"]):
            return
        if task["kind"] == "query":
            items = _rows(db, source, fresh=False)
            _, lines = _verified_projection(source, items)
            return "历史清单（只读） · 请重新查询 OA 待办后办理。\n" + "\n".join(lines)
        result = conversation_cards.result_text(db, task)
        return "历史办理（只读） · " + (result or "请先核实原办理进度，勿重复提交。")
    except (ValueError, TypeError, PermissionError, KeyError, SkillRejected, actions.ActionableResultError):
        return


def _workspace(db, subject, host, row):
    eid = row["endpoint"]
    scope = instance_key(host["agentHost"], host["hostInstanceId"])
    if (
        subject != row["subject"]
        or (row["host"], row["instance"]) != scope
        or endpoint_instances(db, subject).get(eid) != scope
    ):
        raise PendingError.denied()
    if row["channel"] == "telegram":
        endpoint = actions._telegram_endpoint(db, subject, eid)
        extra = {"_telegram": True, "_binding_hash": endpoint["_binding_hash"], "_request_scope": eid}
    else:
        endpoint = db.execute(
            "SELECT * FROM client_endpoints WHERE user_subject=? AND endpoint_id=? AND client_type='web' AND state='active'",
            (subject, eid),
        ).fetchone()
        if not endpoint or row["channel"] != "web":
            raise PendingError.denied()
        extra = {"account_id": endpoint["account_id"]}
    return dict(
        extra,
        endpoint_id=eid,
        endpoint_key=endpoint["endpoint_key"],
        openclaw_session_key=endpoint["conversation_ref"],
        agent_host=host["agentHost"],
        instance_id=host["hostInstanceId"],
    )


def _public_label(value, maximum=500):
    text = public_mirror_text(value, maximum=maximum)
    if text and text.isprintable() and not re.search(r"[:：]//|[@<>\[\]`]|清单\s*[a-f0-9]{8}", text, re.IGNORECASE):
        return text
    return None


def _list(code, items, *, legacy=False, labeled=False):
    lines = [f"OA 待办清单{' ' + code if code else ''}（共 {len(items)} 项）"]
    visible = set()
    supported = set()
    # Keep Telegram and web numbering identical, even for unsupported rows.
    size = 0
    for number, item in enumerate(items, 1):
        title = _public_label(item.get("title"))
        if not title:
            title = "标题不可显示，暂不能选择"
        else:
            title = title[:59] + "…" if len(title) > 60 else title
            visible.add(number)
        if labeled and number in visible:
            name = WORKFLOW_NAMES.get(pending_workflow(item))
            if name:
                supported.add(number)
            title = f"〔{name or '暂不支持办理'}〕{title}"
        line = f"第 {number} 项　{title}"
        size += len(line.encode("utf-16-le")) // 2 + 1
        if size > 2300:
            visible.discard(number)
            lines.append("其余事项未显示，不能按本清单选择。")
            break
        lines.append(line)
    if labeled and visible:
        available = visible & supported
        if available and legacy:
            lines.append(f"在网页勾选，或在电报长按本清单选择「回复」，发送「办理第 {min(available)} 项待办」。多项用顿号分隔，逐项核对。")
        elif available:
            lines.append("请核对标题后在网页勾选，或在电报回复本清单「办理第 X 项待办」。请把 X 换成所选序号，多项用顿号分隔，逐项核对。")
        else:
            lines.append("本清单已显示的事项仅供查看，请在 OA 中办理。")
    elif visible:
        first = min(visible)
        lines.append(f"10 分钟内发送「办理清单 {code} 第 {first} 项待办」可准备核对，多个编号用顿号分隔。"
                     if code else ("10 分钟内" if legacy else "") +
                     f"勾选或回复「办理第 {first} 项待办」准备核对，多项用顿号分隔。")
    return "\n".join(lines), visible


def _labeled_line(number, item):
    title = _public_label(item.get("title"))
    if not title:
        return None, f"第 {number} 项　标题不可显示，暂不能选择"
    title = title[:59] + "…" if len(title) > 60 else title
    name = WORKFLOW_NAMES.get(pending_workflow(item))
    return number, f"第 {number} 项　〔{name or '暂不支持办理'}〕{title}"


def match_oa_items(items: list[dict], *, keyword: str | None, workflow: str | None) -> list[tuple[int, dict]]:
    kw_lower = keyword.lower() if keyword else None
    matched: list[tuple[int, dict]] = []
    for num, item in enumerate(items, 1):
        title = _public_label(item.get("title")) or ""
        wf = pending_workflow(item)
        if workflow and wf != workflow:
            continue
        if kw_lower and kw_lower not in title.lower():
            continue
        matched.append((num, item))
    return matched


def check_filter(query_filter):
    if not isinstance(query_filter, dict) or set(query_filter) != {"keyword", "workflow", "notice"}:
        raise PendingError.changed()
    keyword, workflow, notice_kind = query_filter["keyword"], query_filter["workflow"], query_filter["notice"]
    if (
        not (keyword or workflow)
        or keyword is not None and (not keyword or _public_label(keyword, 80) != keyword)
        or workflow is not None and (not isinstance(workflow, str) or workflow not in WORKFLOW_NAMES)
        or notice_kind not in (None, "no_list", "readonly")
    ):
        raise PendingError.changed()
    return keyword, workflow, notice_kind


def filtered_lookup(items, query_filter):
    """Apply the original normalized filters to an authoritative read, including after login."""
    keyword, workflow, notice_kind = check_filter(query_filter)
    matched = match_oa_items(items, keyword=keyword, workflow=workflow)
    parts = []
    if workflow:
        parts.append(f"类别「{WORKFLOW_NAMES.get(workflow, workflow)}」")
    if keyword:
        parts.append(f"标题包含「{keyword}」")
    criteria = "且".join(parts)
    prefix = "按本轮只读要求已先查询 OA 待办，未生成审批卡。\n" if notice_kind == "readonly" else ""
    extra_footer = "（当前会话原无待办清单，本次已先只读查询，未生成审批卡。）" if notice_kind == "no_list" else ""
    if not matched:
        return (
            f"{prefix}已查询你的 OA 待办（共 {len(items)} 项），"
            f"未找到符合条件（{criteria}）的待办。本次未生成审批卡，未提交。{extra_footer}"
        )
    lines = [f"{prefix}已查询你的 OA 待办（共 {len(items)} 项），找到 {len(matched)} 项符合条件（{criteria}）："]
    size = 0
    shown = actionable = False
    for num, item in matched[:20]:
        valid_num, line = _labeled_line(num, item)
        size += len(line.encode("utf-16-le")) // 2 + 1
        if size > 2300:
            lines.append("其余匹配事项未显示，不能按本结果选择。")
            break
        lines.append(line)
        if valid_num is not None:
            shown = True
            actionable |= pending_workflow(item) in WORKFLOW_NAMES
    if len(matched) > 20:
        lines.append(f"（仅展示前 20 项，共 {len(matched)} 项匹配）")
    if shown:
        action = "需要办理时请发送「办理第 X 项待办」。" if actionable else ""
        lines.append("查看详情可发送「查看最近清单第 X 项详情」。" + action
                     + "请把 X 换成所选序号。本次未生成审批卡，未提交。" + extra_footer)
    else:
        lines.append(f"本次未生成审批卡，未提交。{extra_footer}")
    return "\n".join(lines)


def _visible(source, items):
    return _verified_projection(source, items)[0]


def _verified_projection(source, items):
    """Derive selectable ordinals and display-only history from the same verified reply."""
    answer = source["answer"] or ""
    if source["reply_hash"] != sha256(answer.encode()).hexdigest():
        raise PendingError.changed()
    # Old signed replies must still match the original numbered format exactly.
    shown, visible = _list(None, items, labeled=True)
    if not (answer == shown or answer.startswith(shown + "\n")):
        shown, visible = _list(None, items, labeled=True, legacy=True)
    if not (answer == shown or answer.startswith(shown + "\n")):
        shown, visible = _list(
            source["code"] if answer.startswith("OA 待办清单 ") else None, items,
            legacy="\n10 分钟内勾选或回复" in answer,
        )
    if answer == shown or answer.startswith(shown + "\n"):
        lines = shown.splitlines()
        # Old list codes and action instructions cannot be reused after login.
        lines[0] = f"OA 待办清单（共 {len(items)} 项）"
        if visible:
            lines.pop()
        return visible, lines
    # Central-signed filtered lookup replies expose only the exact canonical
    # rows shown to the user; unseen items remain unselectable.
    filtered_prefix = f"已查询你的 OA 待办（共 {len(items)} 项），"
    lines = answer.splitlines()
    if lines and lines[0] == "按本轮只读要求已先查询 OA 待办，未生成审批卡。":
        lines.pop(0)
    if lines and lines[0].startswith(filtered_prefix):
        header = _public_label(lines[0])
        if not header:
            raise PendingError.changed()
        displayed = [header]
        shown_lines = set(lines[1:])
        matched_visible = set()
        for number, item in enumerate(items, 1):
            num, line = _labeled_line(number, item)
            if line in shown_lines:
                displayed.append(line)
                if num is not None:
                    matched_visible.add(num)
        displayed.extend(line for line in lines[1:] if line == "其余匹配事项未显示，不能按本结果选择。"
                         or re.fullmatch(r"（仅展示前 20 项，共 [0-9]+ 项匹配）", line))
        return matched_visible, displayed
    raise PendingError.changed()


def _detail(code, number, item):
    # Project only the original list's public metadata. The workflow body,
    # approval opinions, internal identifiers and attachments stay private.
    lines = [f"OA 待办清单 {code + ' ' if code else ''}第 {number} 项详情（查询时）"]
    for key, label in (("title", "标题"), ("sender", "发送人"), ("date", "日期"), ("category", "类别")):
        value = _public_label(item.get(key), 500 if key == "title" else 100)
        if value:
            lines.append(f"{label}：{value}")
    if type(item.get("read")) is bool:
        lines.append("阅读状态：" + ("已读" if item["read"] else "未读"))
    lines.append("如需准备核对，请回复「办理这条」。尚未提交。")
    return "\n".join(lines)


def _previous(db, row):
    # Inspect the immediately preceding turn, not the last *matching* answer:
    # an unrelated, failed or unverified turn must break “这条”.
    from .conversation_context import previous_ticket
    ticket = previous_ticket(row)
    previous = db.execute(
        """SELECT t.id,t.state,t.answer,d.reply_hash,l.task_id FROM conversation_turns t
           LEFT JOIN conversation_decisions d ON d.turn=t.id
           LEFT JOIN conversation_task_turns l ON l.turn=t.id
           WHERE t.subject=? AND t.conversation=? AND t.epoch=? AND t.ticket<? AND (? IS NULL OR t.ticket=?)
           ORDER BY t.ticket DESC LIMIT 1""",
        (row["subject"], row["conversation"], row["epoch"], row["ticket"], ticket, ticket),
    ).fetchone()
    if (
        not previous or not previous["task_id"] or previous["state"] != "answered"
        or not previous["answer"] or sha256(previous["answer"].encode()).hexdigest() != previous["reply_hash"]
    ):
        raise PendingError(_CLARIFY)
    return previous


def matching_numbers(db, service, source, items, workflow):
    _, original = actions._source(db, source["subject"], source["task"], source["operation"], fresh=False)
    matches = actions.select_pending_batch_items(
        original, {"max_items": 100, "workflow_types": [workflow]}, service.registry
    )
    ids = {item["resource_ref"] for item in matches}
    return {n for n, item in enumerate(items, 1) if item["affair_id"] in ids}


def latest_query(db, row):
    """Newest preceding query, including attempts that cannot be used as a list."""
    return db.execute(
        """SELECT p.task, p.operation, t.state FROM conversation_pending p
           JOIN conversation_turns t ON t.id=p.turn
           WHERE p.subject=? AND p.conversation=? AND p.epoch=? AND p.profile='query'
           AND t.ticket<? ORDER BY t.ticket DESC LIMIT 1""",
        (row["subject"], row["conversation"], row["epoch"], row["ticket"]),
    ).fetchone()


def _chosen(db, claim, authority, *, fresh=True, switching=False, list_only=False, service=None, scope=None):
    selected = selection(claim.message)
    if not selected and not list_only:
        raise PendingError(_CLARIFY)
    if list_only:
        from .conversation_oa_selection import scope_request
        scope = scope or scope_request(claim.message)
        selected = scope.explicit
    code, numbers = (selected.code,selected.numbers) if selected else ("",())
    row = claim.row
    if len(numbers) != len(set(numbers)):
        raise PendingError("待办编号重复，请只选择不同的事项。")
    previous = _previous(db, row) if not numbers and not list_only else None
    task = previous["task_id"] if previous else None
    import json
    from . import conversation_context, conversation_heads
    unified = conversation_heads.enabled(db, row["subject"])
    ctx = row.get("context")
    if ctx:
        conversation_context.task_focus.check_revision(db, row)
        if ctx["selection"] in ("incomplete", "unavailable_view", "unavailable") and not code:
            raise ChooseList("清单展示尚未核实，请先在共享会话中查看或引用原清单。", outcome="reselect", reason="pending_unseen")
        task = conversation_context.task_for_selection(db, row, accept_handoff=True) or task
        if switching and task:
            # An explicit return may replace a tab focus, never a conflicting quote.
            original = db.execute("""SELECT command,profile FROM conversation_pending
                WHERE task=? AND subject=? AND conversation=? AND epoch=? AND authority=?""",
                (task, row["subject"], row["conversation"], row["epoch"], authority)).fetchone()
            if not original:
                raise PendingError.changed()
            if original["profile"] != "query":
                _, origin = actions._load_command(db, row["subject"], task, original["command"])
                task = origin["sourceTaskId"]
    visible_turns = json.dumps(list(ctx["seen"])) if ctx else None
    # An incomplete query is a boundary, not a selectable source. Never
    # fall back past it, including by name, old menu, or a quoted item.
    boundary = db.execute(
        """SELECT max(t.ticket) FROM conversation_pending p JOIN conversation_turns t ON t.id=p.turn
           WHERE p.subject=? AND p.conversation=? AND p.epoch=? AND p.profile='query'
           AND p.operation IS NULL AND p.code IS NULL AND t.ticket<?""",
        (row["subject"], row["conversation"], row["epoch"], row["ticket"]),
    ).fetchone()[0]
    # Bind the source before filtering by visibility, category, expiry or row.
    # A native reply, a signed row/candidate or an explicit task keeps its source.
    recent = ("最新" in claim.message or "最近" in claim.message) if list_only else selected.recent
    latest_only = recent or (unified and not (code or task))
    if unified and latest_only:
        newest = latest_query(db, row)
        if newest and (newest["state"] != "answered" or not newest["operation"]):
            raise PendingError(INCOMPLETE, outcome="reselect", reason="pending_incomplete")
        if newest and task and task != newest["task"]:
            raise PendingError("引用与最近清单不同，请重新查看最近清单。")
        if newest:
            task = newest["task"]
    source_task = None if not unified and not list_only and selected.recent else task
    sources = db.execute(
        """SELECT p.*,t.answer,t.state,t.id,t.created,t.endpoint,t.host,d.reply_hash FROM conversation_pending p JOIN conversation_turns t
           ON t.id=p.turn AND t.subject=p.subject AND t.conversation=p.conversation AND t.epoch=p.epoch
           LEFT JOIN conversation_decisions d ON d.turn=p.turn
           WHERE p.subject=? AND p.conversation=? AND p.epoch=? AND p.profile='query'
           AND t.ticket>? AND t.ticket<? AND (?='' OR p.code=?) AND (? IS NULL OR p.task=?)
           AND (? IS NULL OR t.ticket IN (SELECT value FROM json_each(?)))
           ORDER BY t.ticket DESC""",
        (row["subject"], row["conversation"], row["epoch"], boundary or 0, row["ticket"], code, code,
         source_task, source_task,
         visible_turns, visible_turns),
    ).fetchall()
    if not sources:
        if boundary:
            raise PendingError(INCOMPLETE, outcome="reselect", reason="pending_incomplete")
        if task and code:
            raise PendingError("所选消息与清单编号不一致，请重新选择同一份清单。")
        raise PendingError("本会话没有匹配的清单，请先发送「查询我的 OA 待办」。", outcome="reselect", reason="pending_unavailable")
    # Telegram retains old presentation receipts across OA sign-ins. Discard
    # only proven read-only history behind a current list. A quoted or newer
    # invalid source must never fall back to a different list.
    if service and ctx and (row["channel"] == "telegram" or unified):
        if sources[0]["authority"] != authority:
            if history(service, db, sources[0]):
                raise PendingError("这份清单属于上次登录，仅供查看。请发送「查询我的 OA 待办」获取新清单。",
                                   outcome="reselect", reason="pending_unavailable")
            raise PendingError.changed()
        if not (code or task):
            sources = [source for source in sources
                       if source["authority"] == authority or not history(service, db, source)]
    if ctx and recent and not unified:
        newest = latest_query(db, row)
        if not newest or newest["state"] != "answered" or newest["task"] != sources[0]["task"]:
            raise PendingError("引用与最近清单不同，请重新查看最近清单。")
    if list_only and not latest_only and len(sources) > 1 and scope.workflow:
        relevant = []
        for item in sources:
            if item["authority"] != authority or item["state"] != "answered":
                raise PendingError.changed()
            rows = _rows(db, item, fresh=False)
            if matching_numbers(db, service, item, rows, scope.workflow):
                relevant.append(item)
        sources = relevant or sources[:1]
    if list_only and not latest_only and len(sources)>1:
        rows=_rows(db,sources[0],fresh=fresh)
        def identity(items):
            return [tuple(i.get(k) for k in ("affair_id","title","sender","category","date")) for i in items]
        for other in sources[1:]:
            if other["authority"]!=authority or other["state"]!="answered":
                raise PendingError.changed()
            try:
                before=_rows(db,other,fresh=fresh)
            except actions.ActionableResultError as exc:
                if exc.code=="ACTION_SOURCE_EXPIRED":
                    continue
                raise
            if identity(before)!=identity(rows) or _visible(other,before)!=_visible(sources[0],rows):
                raise ChooseList("本会话有多份不同清单，请引用要处理的原清单再选择。")
    if len(sources) > 1 and not list_only and not selected.recent and ctx and not task and not code:
        # Never silently use a previous list if the latest one cannot be verified.
        valid = []
        for original in sources:
            if original["authority"] != authority or original["state"] != "answered":
                raise PendingError.changed()
            try:
                _rows(db, original, fresh=True)
                valid.append(original)
            except actions.ActionableResultError as exc:
                if exc.code != "ACTION_SOURCE_EXPIRED":
                    raise
        if valid and valid[0]["task"] == sources[0]["task"]:
            sources = valid
    if len(sources) != 1 and not list_only and not selected.recent:
        raise ChooseList("本会话有多份清单，请引用清单，或明确说明「最近清单」和序号。")
    source = sources[0]
    if task and task != source["task"]:
        raise PendingError("所选消息与最近清单不同，请明确选择同一份清单。")
    if source["state"] != "answered" or source["authority"] != authority or not source["operation"]:
        raise PendingError.changed()
    items = _rows(db, source, fresh=fresh)
    visible = _visible(source, items)
    if selected and selected.candidate:
        conversation_context.task_focus.guard(db,row)
        _validate_candidate(db,claim,source,selected)
    elif numbers and ctx and ctx["selection"] == "reply":
        quoted = _previous(db, row)
        if quoted["id"] != source["turn"]:
            shown = quoted["answer"].partition("\n任务编号 ")[0]
            rows = tuple(n for n in visible if shown in (_detail(None, n, items[n - 1]), _detail(source["code"], n, items[n - 1])))
            if rows != numbers:
                raise PendingError("引用的详情与指定行不一致，请重新选择同一项。")
    if previous:
        if previous["id"] == source["turn"]:
            if len(items) != 1:
                raise PendingError(_CLARIFY)
            numbers = (1,)
        else:
            # Rebuild the exact fixed central projection. Never infer a target
            # from an assistant's prose, a title fragment or an ordinal in chat.
            shown = previous["answer"].partition("\n任务编号 ")[0]
            numbers = tuple(n for n in visible if shown in (_detail(None, n, items[n - 1]), _detail(source["code"], n, items[n - 1])))
            if len(numbers) != 1:
                raise PendingError(_CLARIFY)
    if set(numbers) - visible:
        raise PendingError("只能选择这份清单中已显示标题的待办编号。", outcome="decline", reason="pending_not_visible")
    return source, items, numbers


def previous_item(service, claim, question):
    """Recover one existing task by its original, authenticated list ordinal."""
    from dataclasses import replace
    from . import conversation_followups as follow
    import unicodedata

    text = unicodedata.normalize("NFKC", question).strip().removesuffix("。")
    prefix = re.match(r"^(?:请)?(?:帮我)?(?:回到|切回|切换到|回到刚才的?)", text)
    if not prefix:
        return None
    text = text[prefix.end():].strip()
    if match := re.fullmatch(r"(?:原)?任务(?:编号)? *([A-Fa-f0-9]{8})", text):
        return follow.Followup("查看", match[1].upper())
    match = re.fullmatch(
        r"(?:(?:刚才|之前)的?)?((?:清单 *[A-Fa-f0-9]{8} *的?)?第[一二两三四五六七八九十0-9]+[条项])"
        r"(?:待办|审批)?(?:[ ,]*(.*))?", text)
    if not match:
        if re.search(r"清单|第.+[条项]|任务编号|待办", text):
            raise PendingError("请指定原清单中的一个序号或引用原任务。")
        return None
    query = "查看" + match[1] + "详情"
    command = (match[2] or "").strip()
    next_action = follow.parse(command) if command else follow.Followup("查看")
    if not next_action or next_action.action not in ("查看", "材料", "拟写", "改写") or next_action.code:
        raise PendingError("请先切回一个事项，再单独发送查看或拟写意见的指令。", outcome="reselect", reason="task_unavailable")
    row = claim.row
    with service.tasks._connect() as db:
        db.execute("BEGIN")
        authority = _authority(service, db, row["subject"])
        source, items, numbers = _chosen(db, replace(claim, message=query), authority, fresh=False, switching=True, service=service)
        if len(numbers) != 1:
            raise PendingError(_CLARIFY)
        target = items[numbers[0] - 1]["affair_id"]
        candidates = []
        for r in db.execute(
            """SELECT b.code,b.task_id,p.command FROM conversation_business_tasks b
               JOIN conversation_pending p ON p.task=b.task_id AND p.subject=b.subject
               WHERE b.subject=? AND b.conversation=? AND b.epoch=? AND b.kind='single'
               AND p.authority=? AND p.profile='single'""",
            (row["subject"], row["conversation"], row["epoch"], authority),
        ):
            _, original = actions._load_command(db, row["subject"], r["task_id"], r["command"])
            if original["sourceTaskId"] == source["task"] and original["affairIds"] == [target]:
                candidates.append(r["code"])
    if not candidates:
        raise PendingError("这项尚未准备核对卡，未发起新办理。请查看原清单。", outcome="reselect", reason="card_unavailable")
    if len(candidates) != 1:
        raise PendingError("这项有多笔办理记录，请引用对应的办理消息。")
    return replace(next_action, code=candidates[0], family="oa", contextual=False)


def _targets(db, claim, authority, *, service, fresh=True):
    source, items, numbers = _chosen(db, claim, authority, service=service, fresh=fresh)
    unsupported = [str(n) for n in numbers if not pending_workflow(items[n - 1])]
    if unsupported:
        raise PendingError("第 " + "、".join(unsupported) + " 项暂不支持办理，请到 OA 核对。所选事项均未提交。",
                           outcome="decline", reason="pending_unavailable")
    keys = [actions._target_key(source["operation"], items[n - 1]) for n in numbers]
    body = {"operationId": source["operation"], "targetKeys": keys, "requestKey": claim.row["id"]}
    actions._body(body)
    return source["task"], body


def _check_choice(service, db, subject, kind, choice):
    if choice is not None:
        profile = choice.get("profile")
        if (
            choice.get("skill_id") != actions.SKILL_ID
            or choice.get("source_id")
            or profile
            and kind not in ("query", "detail")
            and profile != kind
        ):
            raise PendingError("本次待办请求与所选助手或模式不一致，请重新选择。")
        current = service.skills.current(actions.SKILL_ID, db)
        if (
            current["content_hash"] != actions.REVIEWED_SKILL_HASH
            or choice.get("version") != current["manifest"]["version"]
        ):
            raise PendingError("所选待办助手已变化，请重新选择。", outcome="reselect", reason="skill_changed")
        if profile:
            service.skills._allowed(subject, actions.SKILL_ID, profile, db)


def _show_detail(service, db, subject, claim, authority):
    from . import conversation_tasks as tasks
    from . import conversations

    row = claim.row
    tasks._active(db, claim)
    credential = conversations.endpoints(db, subject)[row["endpoint"]]["credential"]
    tasks._authorize(service, subject, credential, tasks._pending_scopes(service))
    source, items, numbers = _chosen(db, claim, authority, service=service)
    original = db.execute(
        tasks._JOIN + """ JOIN conversation_task_turns x ON x.task_id=b.task_id
        WHERE b.subject=? AND b.conversation=? AND b.epoch=? AND b.kind='query'
            AND b.task_id=? AND x.turn=?""",
        (subject, row["conversation"], row["epoch"], source["task"], source["turn"]),
    ).fetchone()
    if not original:
        raise PendingError.changed()
    tasks._check(db, service, original)
    db.execute("INSERT INTO conversation_task_turns VALUES(?,?)", (row["id"], source["task"]))
    reply = _detail(None, numbers[0], items[numbers[0] - 1])
    return {"taskId": source["task"], "profile": "detail", "reply": reply, "skill": None}


def _duplicate(service, db, row, source, body):
    """Only an exact, visible selection can point back to its existing card."""
    from . import conversation_context as context, conversation_tasks as tasks, conversation_heads

    subject = row["subject"]
    seen = (row.get("context") or {}).get("seen")
    if not seen:
        return
    operation = body["operationId"]
    _, pending = actions._source(db, subject, source, operation, fresh=False)
    conflicts = actions._cross_source_preparations(service, db, subject, pending, operation)
    matches = [conflicts.get(key) for key in body["targetKeys"]]
    if not all(match and match["state"] != "identity_unverified" for match in matches):
        return
    ids = {match["taskId"] for match in matches}
    if len(ids) != 1:
        return
    tid = ids.pop()
    task = db.execute(tasks._JOIN + """ WHERE b.task_id=? AND b.subject=? AND b.conversation=? AND b.epoch=?
        AND b.kind IN ('single','batch')""", (tid, subject, row["conversation"], row["epoch"])).fetchone()
    if not task or (not conversation_heads.enabled(db, subject) and not any(
            prior and prior["task_id"] == tid for prior in (context.source(db, row, ticket) for ticket in seen))):
        return
    tasks._check(db, service, task)
    key = db.execute("SELECT command FROM conversation_pending WHERE task=?", (tid,)).fetchone()
    _, command = actions._load_command(db, subject, tid, key[0])
    by_key = {actions._target_key(operation, item): item["affair_id"] for item in pending["items"]}
    if command["affairIds"] != [by_key[key] for key in body["targetKeys"]]:
        return
    if command["sourceTaskId"] != source and conversation_heads.enabled(db, subject):
        _, prior = actions._source(db, subject, command["sourceTaskId"], command["operationIdSource"], fresh=False)
        if actions._hash(prior) != command["sourceHash"]:
            raise PendingError.changed()
        actions.same_targets(prior, pending, command["affairIds"])
    return tid


def _candidate_claim(db, subject, claim):
    row = claim.row
    candidate = selection(claim.message).candidate
    if candidate == "reply":
        from dataclasses import replace
        from .conversation_context import previous_ticket
        linked = db.execute("""SELECT c.code FROM conversation_candidates c
            JOIN conversation_turns t ON t.id=c.turn WHERE t.ticket=? AND t.subject=?
            AND c.conversation=? AND c.epoch=? AND c.consumed IS NULL""",
            (previous_ticket(row), subject, row["conversation"], row["epoch"])).fetchone()
        if not linked or not row.get("context"):
            raise PendingError("请回复原候选清单，按序号选择要核对的事项。")
        candidate = linked["code"]
        numbers = selection(claim.message).numbers
        claim = replace(claim, message=f"办理候选 {candidate} 第" + "、".join(map(str, numbers)) + "项")
    return claim


def _queue(service, db, subject, workspace, claim, kind, authority, *, refresh=None):
    if kind == "query":
        task, reused = service.tasks.ensure_task(
            user_subject=subject,
            agent_host=workspace["agent_host"],
            host_task_key="conversation-pending:" + claim.row["id"],
            origin_endpoint_id=workspace["endpoint_id"],
            active_conversation_ref=workspace["openclaw_session_key"],
            title="查询 OA 待办",
            connection=db,
        )
        if reused:
            raise PendingError.changed()
        service.host_contract.acquire_coordinator_lease(
            task_id=task["task_id"],
            user_subject=subject,
            host_instance_id=workspace["instance_id"],
            agent_host=workspace["agent_host"],
            connection=db,
        )
        return task["task_id"], None, None
    claim = _candidate_claim(db, subject, claim)
    candidate = selection(claim.message).candidate
    source, body = _targets(db, claim, authority, service=service, fresh=not refresh)
    if candidate and not db.execute("""UPDATE conversation_candidates SET consumed=?
        WHERE code=? AND consumed IS NULL""",(claim.row["id"],candidate)).rowcount:
        raise PendingError(_EXISTING)
    if refresh and refresh.get("existing"):
        existing = _duplicate(service, db, claim.row, source, body)
        if existing == refresh["existing"]:
            return existing, None, None
        raise PendingError.changed()
    try:
        receipt = actions._queue_preparation(service, subject, source, body, workspace, db, refresh=refresh)
    except actions.ActionableResultError as exc:
        if exc.code != "ACTION_TARGET_ALREADY_PREPARED":
            raise
        receipt = None
    if not receipt or receipt["status"] != "queued":
        existing = _duplicate(service, db, claim.row, source, body)
        if existing:
            return existing, None, None
        raise PendingError(_EXISTING, outcome="decline", reason="pending_duplicate")
    return queued_command(db, service, subject, receipt, kind, source)


def queued_command(db, service, subject, receipt, kind, source):
    task_id = receipt["taskId"]
    _, command = actions._load_command(db, subject, task_id, receipt["commandKey"])
    binding = actions._binding(service, subject, task_id, command, db)
    snapshot = binding["snapshot"]
    if (
        binding["profile"] != kind
        or command["sourceTaskId"] != source
        or validate_skill_bundle(snapshot["manifest"], snapshot["resources"])["content_hash"]
        != actions.REVIEWED_SKILL_HASH
    ):
        raise PendingError.changed()
    return task_id, command, binding


def _read(service, subject, host, claim, task_id, authority, code, *, allow_login=True, query_filter=None):
    result = service.invoke(
        user_subject=subject,
        capability_name=CAPABILITY,
        arguments={},
        idempotency_key=("conversation-pending:" if allow_login else "conversation-verified:") + claim.row["id"],
        task_id=task_id,
        request_id=claim.row["id"],
        host_type=host["agentHost"],
        host_instance_id=host["hostInstanceId"],
        host_run_id=claim.run,
        origin_endpoint_id=claim.row["endpoint"],
    )
    if result["status"] != "succeeded":
        if (allow_login and result["status"] == "requires_user_action"
                and (result.get("error") or {}).get("code") == "LOGIN_REQUIRED"):
            from . import conversation_login
            return conversation_login.begin(
                service, host, claim, "oa", read=True, existing=task_id, query_filter=query_filter
            )
        message = "未取得完整待办清单，请检查登录状态后重新查询。"
        error_code = (result.get("error") or {}).get("code") or "OA_PENDING_QUERY_FAILED"
        with store_transaction(service.tasks) as db:
            row_task = db.execute(
                "SELECT status FROM agent_tasks WHERE task_id=? AND user_subject=?",
                (task_id, subject),
            ).fetchone()
            if row_task and row_task["status"] in ("active", "running", "waiting_user"):
                service.tasks.fail_task(
                    task_id=task_id,
                    user_subject=subject,
                    error_code=error_code,
                    message=message,
                    causation_ref=claim.row["id"],
                    connection=db,
                )
            db.execute("""UPDATE conversation_pending SET code=NULL
                WHERE task=? AND subject=? AND turn=? AND profile='query' AND operation IS NULL""",
                (task_id, subject, claim.row["id"]))
            db.execute("DELETE FROM conversation_task_turns WHERE turn=? AND task_id=?",
                       (claim.row["id"], task_id))
        return direct(message, "decline", "pending_incomplete")
    service.finish_host_task(
        user_subject=subject,
        task_id=task_id,
        outcome="succeeded",
        reason="shared_oa_pending_query_completed",
        causation_ref=claim.row["id"],
    )
    with store_transaction(service.tasks) as db:
        if authority != _authority(service, db, subject):
            raise PendingError.changed()
        pending = checked_query(db, subject, task_id, result["operationId"])
        if pending is None:
            # Keep the private task/operation ledger intact. Only the fixed
            # notice is public. The failed query cannot grant a task view.
            if not db.execute("""UPDATE conversation_pending SET code=NULL
                    WHERE task=? AND subject=? AND turn=? AND profile='query' AND operation IS NULL""",
                    (task_id, subject, claim.row["id"])).rowcount:
                raise PendingError.changed()
            db.execute("DELETE FROM conversation_task_turns WHERE turn=? AND task_id=?",
                       (claim.row["id"], task_id))
            return direct(INCOMPLETE, "reselect", "pending_incomplete", purpose="task")
        if not db.execute(
            "UPDATE conversation_pending SET operation=?,source_hash=? WHERE task=? AND subject=? AND code=?",
            (result["operationId"], actions._hash(pending), task_id, subject, code),
        ).rowcount:
            raise PendingError.changed()
        review = None
        if claim.row.get("context", {}).get("options", {}).get("digestSelection"):
            from . import service_events
            review = service_events.review_selection(service, db, claim.row, pending["items"])
    if query_filter is not None:
        return direct(filtered_lookup(pending["items"], query_filter), "continue", "pending_list")
    shown, visible = _list(None, pending["items"], labeled=True)
    if review:
        shown += "\n" + review
    if visible:
        # Preserve the signed list prefix used by earlier ten-minute selections.
        shown += "\n查看清单记录可发送「查看最近清单第 X 项详情」，请把 X 换成所选序号。"
    return direct(shown, "continue", "pending_list")


def _skill(service, subject, host, binding, command):
    snapshot = binding["snapshot"]
    paths = command["loadedResources"]
    service.skills.record_load(
        subject,
        actions.SKILL_ID,
        binding["profile"],
        "SKILL.md",
        {
            "status": "succeeded",
            "version": binding["version"],
            "binding_id": binding["binding_id"],
            "loaded_resources": paths,
        },
        agent_host=host["agentHost"],
        accepted_level="L3",
    )
    return {
        "id": actions.SKILL_ID,
        "name": snapshot["manifest"]["name"],
        "version": binding["version"],
        "profile": binding["profile"],
        "source_id": None,
        "content_hash": snapshot["content_hash"],
        "resources": [
            {"path": p, "sha256": sha256(snapshot["resources"][p].encode()).hexdigest()} for p in paths
        ],
    }


def _prepare(service, subject, registration, task_id, command, workspace, lease_version, turn, run):
    result = service.prepare_host_task(
        user_subject=subject,
        registration=registration,
        task_id=task_id,
        command_key=command["commandKey"],
        session_key=workspace["openclaw_session_key"],
        endpoint_key=workspace["endpoint_key"],
        runtime_context={
            "endpointId": workspace["endpoint_id"],
            "coordinatorLeaseVersion": lease_version,
            "hostRunId": run,
            "requestId": turn,
        },
    )
    if result["status"] not in {"succeeded", "requires_user_action"}:
        err = result.get("error") or {}
        code = str(err.get("code") or "").strip().upper()
        if code == "WORKFLOW_NOT_SUPPORTED":
            raise PendingError(_UNSUPPORTED_WORKFLOW, outcome="decline", reason="pending_unsupported")
        if code == "LOGIN_REQUIRED":
            raise PendingError("OA 登录状态已失效，请发送「登录 OA」验证后重新核对待办（本次未提交）。", outcome="decline", reason="oa_login")
        raise PendingError("本次准备未完成，请查看原任务，未提交办理。", outcome="decline", reason="pending_incomplete")
    return f"已为所选 {len(command['selectedItems'])} 项 OA 待办发起核对，尚未提交。"


def _recheck(service, subject, registration, claim, kind, choice, still_active):
    """Do network I/O outside the write transaction. Never reinterpret an ordinal."""
    from . import conversation_tasks as tasks, conversations as conv, conversation_heads

    row = claim.row
    if kind not in ("single", "batch") or not row.get("context"):
        return
    with service.tasks._connect() as db:
        db.execute("BEGIN")
        authority = _authority(service, db, subject)
        _workspace(db, subject, registration, row)
        _check_choice(service, db, subject, kind, choice)
        claim = _candidate_claim(db, subject, claim)
        unified = conversation_heads.enabled(db, subject)
        try:
            tid, _ = _targets(db, claim, authority, service=service)
            if not unified or db.execute("""SELECT 1 FROM conversation_business_tasks
                    WHERE subject=? AND task_id=? AND endpoint=?""", (subject, tid, row["endpoint"])).fetchone():
                return
        except actions.ActionableResultError as exc:
            if exc.code != "ACTION_SOURCE_EXPIRED":
                raise
        source, items, numbers = _chosen(db, claim, authority, service=service, fresh=False)
        op, original = actions._source(db, subject, source["task"], source["operation"], fresh=False)
        if op["input_summary"] != {} or actions._date(op["finished_at"]) > actions._now():
            raise PendingError.changed()
        ids = [items[n-1]["affair_id"] for n in numbers]
        actions._require_grants(service, subject, actions._select(service, original, ids))
        tasks._authorize(service, subject, conv.endpoints(db, subject)[row["endpoint"]]["credential"],
                         tasks._pending_scopes(service))
        prepared = actions._cross_source_preparations(service, db, subject, original, source["operation"])
        if any(actions._target_key(source["operation"], items[n-1]) in prepared for n in numbers):
            if unified:
                tid, body = _targets(db, claim, authority, service=service, fresh=False)
                existing = _duplicate(service, db, row, tid, body)
                if existing:
                    return dict(existing=existing, authority=authority)
            raise PendingError("所选待办已有办理记录，请核对原卡片，未重复提交。", outcome="decline", reason="pending_duplicate")
    return _refresh(service, claim, registration, still_active, authority, source)


def _refresh(service, claim, registration, still_active, authority, source):
    row = claim.row
    subject = row["subject"]
    if not still_active():
        raise PendingError.changed()
    result = service.invoke(user_subject=subject, capability_name=CAPABILITY, arguments={},
                            idempotency_key="conversation-recheck:" + row["id"], host_type=registration["agentHost"],
                            host_instance_id=registration["hostInstanceId"], host_run_id=claim.run,
                            origin_endpoint_id=row["endpoint"])
    if result["status"] != "succeeded" or not still_active():
        if (result.get("error") or {}).get("code") == "LOGIN_REQUIRED":
            raise PendingError("请发送「登录 OA」，验证后重新核对待办。", outcome="decline", reason="oa_login")
        raise PendingError.changed()
    return dict(operation=result["operationId"], source=source["operation"], turn=row["id"],
                digest=actions._hash(result["result"]), authority=authority)


def start(service, subject, host, claim, *, still_active, attach, choice=None, query_filter=None):
    """Create and associate a fresh task atomically. Never authorize or commit."""
    kind = intent(claim.message)
    row = claim.row
    if not kind or not still_active():
        raise PendingError.denied()
    try:
        registration = service.require_host_registration(
            user_subject=subject,
            agent_host=host["agentHost"],
            host_instance_id=host["hostInstanceId"],
            host_version=host["hostVersion"],
            minimum_level="L3",
        )
        code = secrets.token_hex(4) if kind == "query" else None
        refresh = _recheck(service, subject, registration, claim, kind, choice, still_active)
        with store_transaction(service.tasks) as db:
            workspace = _workspace(db, subject, registration, row)
            authority = _authority(service, db, subject)
            _check_choice(service, db, subject, kind, choice)
            if kind == "detail":
                return _show_detail(service, db, subject, claim, authority)
            if refresh and refresh["authority"] != authority:
                raise PendingError.changed()
            task_id, command, binding = _queue(service, db, subject, workspace, claim, kind, authority, refresh=refresh)
            if kind != "query" and command is None:
                db.execute("INSERT INTO conversation_task_turns VALUES(?,?)", (row["id"], task_id))
                return dict(taskId=task_id, reply="已定位到同一批事项，未重复准备。", outcome="decline",
                            reason="pending_duplicate")
            db.execute(
                """INSERT INTO conversation_pending(task,turn,subject,conversation,epoch,authority,profile,code,command)
                   VALUES(?,?,?,?,?,?,?,?,?)""",
                (
                    task_id,
                    row["id"],
                    subject,
                    row["conversation"],
                    row["epoch"],
                    authority,
                    kind,
                    code,
                    command["commandKey"] if command else None,
                ),
            )
            lease = db.execute(
                """SELECT version FROM agent_task_coordinator_leases WHERE task_id=? AND user_subject=?
                   AND host_instance_id=? AND agent_host=? AND state='active'""",
                (task_id, subject, workspace["instance_id"], workspace["agent_host"]),
            ).fetchone()
            if not lease:
                raise PendingError.denied()
            attach(db, task_id, kind)
        if not still_active():
            raise PendingError.denied()
        with service.tasks._connect() as db:
            db.execute("BEGIN")
            if not permitted(service, db, subject, task_id) or workspace != _workspace(
                db, subject, registration, row
            ):
                raise PendingError.changed()
        if kind == "query":
            service.validate_host_call_context(
                user_subject=subject,
                registration=registration,
                task_id=task_id,
                endpoint_id=row["endpoint"],
                require_coordinator_lease=True,
                expected_lease_version=lease["version"],
            )
            result = _read(service, subject, registration, claim, task_id, authority, code, query_filter=query_filter)
            if result["reason"] == "pending_incomplete":
                raise PendingError(result["reply"], outcome=result["outcome"], reason=result["reason"])
            return {"taskId": task_id, "profile": kind, "skill": None, **result}
        else:
            skill = _skill(service, subject, registration, binding, command)
            reply = _prepare(
                service,
                subject,
                registration,
                task_id,
                command,
                workspace,
                lease["version"],
                row["id"],
                claim.run,
            )
        return {"taskId": task_id, "profile": kind, "reply": reply, "skill": skill}
    except actions.ActionableResultError as exc:
        if exc.code == "WORKFLOW_NOT_SUPPORTED":
            raise PendingError(_UNSUPPORTED_WORKFLOW, outcome="decline", reason="pending_unsupported") from exc
        if exc.code == "ACTION_REFRESH_CHANGED":
            raise PendingError("所选待办已变化或不再待办，请重新查询核对。本次没有提交。", outcome="reselect", reason="pending_changed")
        if exc.code == "ACTION_TARGET_ALREADY_PREPARED":
            raise PendingError(_EXISTING, outcome="decline", reason="pending_duplicate") from exc
        if exc.code == "ACTION_SOURCE_EXPIRED":
            raise PendingError("这份清单已超过 10 分钟，请重新查询。", outcome="reselect", reason="pending_expired") from exc
        raise PendingError("原待办清单不完整、已变化或暂不支持所选事项，请重新核对。", outcome="reselect", reason="pending_changed") from exc
    except (PermissionError, SkillRejected) as exc:
        raise PendingError.denied() from exc


def _untouched(db, task, command, turn):
    """Absence of a current card alone cannot prove a prepare never started."""
    if (
        task["status"] != "active"
        or task["current_operation_id"]
        or task["current_interaction_id"]
        or command["kind"] != actions.COMMAND_KIND
        or command["state"] != "pending"
        or "operationId" in command
        or "error" in command
    ):
        return False
    # Operation creation can precede task linkage. Check both the original
    # request and its unique idempotency key in the same snapshot as the links.
    return not db.execute(
        """SELECT 1 WHERE EXISTS (SELECT 1 FROM operations
                  WHERE user_subject=:subject AND (request_id=:turn OR idempotency_key=:key))
           OR EXISTS (SELECT 1 FROM task_operations WHERE task_id=:task)
           OR EXISTS (SELECT 1 FROM task_interactions WHERE task_id=:task)
           OR EXISTS (SELECT 1 FROM task_artifacts WHERE task_id=:task)
           OR EXISTS (SELECT 1 FROM task_batches WHERE parent_task_id=:task)
           OR EXISTS (SELECT 1 FROM task_plans WHERE parent_task_id=:task)
           OR EXISTS (SELECT 1 FROM business_drafts WHERE task_id=:task)
           OR EXISTS (SELECT 1 FROM business_draft_decisions WHERE task_id=:task)
           OR EXISTS (SELECT 1 FROM conversation_resumptions WHERE task_id=:task)
           OR EXISTS (SELECT 1 FROM task_events WHERE task_id=:task
                      AND event_type NOT IN ('task.created','task.prepare.requested'))""",
        {
            "subject": task["user_subject"],
            "task": task["task_id"],
            "turn": turn,
            "key": f"workspace-prepare:{task['task_id']}:{command['commandKey']}",
        },
    ).fetchone()


def _original_selection(service, db, row, command):
    """Recover from the frozen server selection even when the interrupted prompt was erased."""
    source = db.execute(
        """SELECT p.*,t.answer,d.reply_hash FROM conversation_pending p
           JOIN conversation_turns t ON t.id=p.turn AND t.subject=p.subject
               AND t.conversation=p.conversation AND t.epoch=p.epoch
           JOIN conversation_decisions d ON d.turn=t.id
           WHERE p.task=? AND p.subject=? AND p.conversation=? AND p.epoch=? AND p.profile='query'
               AND p.operation=? AND p.authority=? AND t.state='answered' AND t.ticket<?""",
        (
            command["sourceTaskId"],
            row["subject"],
            row["conversation"],
            row["epoch"],
            command["operationIdSource"],
            row["authority"],
            row["ticket"],
        ),
    ).fetchone()
    if not source:
        raise PendingError.changed()
    operation, pending = actions._source(db, row["subject"], source["task"], source["operation"], fresh=False)
    items = pending["items"]
    visible = _visible(source, items)
    keys = {
        items[n - 1]["affair_id"]: actions._target_key(source["operation"], items[n - 1]) for n in visible
    }
    ids = command["affairIds"]
    targets = [keys[aid] for aid in ids]
    expected = {"sourceTaskId": source["task"], "operationId": source["operation"], "targetKeys": targets}
    selected = actions._select(service, pending, ids)
    if len(ids) == 1:
        capability = selected[0]["display_summary"]["prepare_capability"]
        arguments = {"affair_id": ids[0]}
    else:
        capability = actions.PENDING_BATCH_PREPARE_CAPABILITY
        arguments = {"affair_ids": ids, "max_items": len(ids)}
    if (
        source["source_hash"] != actions._hash(pending)
        or command["sourceHash"] != source["source_hash"]
        or expected != command["requestIdentity"]
        or row["kind"] != ("single" if len(ids) == 1 else "batch")
        or len(set(ids)) != len(ids)
        or selected != command["selectedItems"]
        or command["capabilityName"] != capability
        or command["arguments"] != arguments
    ):
        raise PendingError.changed()
    finished = actions._date(operation["finished_at"])
    if finished > actions._now() + timedelta(seconds=60):
        raise PendingError.changed()
    return finished + timedelta(seconds=actions.SOURCE_TTL_SECONDS) > actions._now()


def _recovery_context(service, db, subject, task_id, registration, lease_version):
    from . import conversation_tasks, conversations

    row = db.execute(
        """SELECT t.*,p.command,p.authority,b.binding,b.content_hash,b.kind,r.token_id FROM conversation_pending p
           JOIN conversation_business_tasks b ON b.task_id=p.task AND b.subject=p.subject
              AND b.conversation=p.conversation AND b.epoch=p.epoch AND b.kind=p.profile
           JOIN conversations c ON c.id=b.conversation AND c.subject=b.subject AND c.epoch=b.epoch
           JOIN conversation_turns t ON t.id=p.turn AND t.subject=p.subject AND t.conversation=b.conversation
              AND t.epoch=b.epoch AND t.endpoint=b.endpoint AND t.host=b.host
           JOIN conversation_task_turns link ON link.turn=t.id AND link.task_id=b.task_id
           JOIN agent_task_coordinator_leases l ON l.task_id=b.task_id AND l.user_subject=b.subject
              AND l.agent_host=b.host AND l.host_instance_id=b.instance AND l.version=b.lease_version
           JOIN agent_host_registrations r ON r.user_subject=b.subject AND r.agent_host=b.host
              AND r.host_instance_id=b.instance AND r.registration_id=?
           WHERE p.task=? AND p.subject=? AND b.kind IN ('single','batch') AND b.instance=?
              AND l.version=? AND l.state='active' AND julianday(l.expires_at)>julianday('now')""",
        (registration["registrationId"], task_id, subject, registration["hostInstanceId"], lease_version),
    ).fetchone()
    if not row:
        return None
    task, command = actions._load_command(db, subject, task_id, row["command"])
    if not _untouched(db, task, command, row["id"]):
        return None
    workspace = _workspace(db, subject, registration, row)
    session = actions._oa_session(db, subject)
    if (
        task["origin_endpoint_id"] != row["endpoint"]
        or task["agent_host"] != row["host"]
        or task["active_conversation_ref"] != workspace["openclaw_session_key"]
        or command.get("endpointBindingHash") != workspace.get("_binding_hash")
        or command.get("oaIdentity") != actions._oa_identity(session)
        or command["skillBindingId"] != row["binding"]
        or command["skillHash"] != row["content_hash"]
        or command["capabilityVersion"] != service.registry.get(command["capabilityName"]).version
        or not permitted(service, db, subject, task_id)
        or conversations.endpoints(db, subject)[row["endpoint"]]["credential"] != row["token_id"]
    ):
        return None
    binding = conversation_tasks._binding(service, db, subject, task_id, row["kind"])
    conversation_tasks._authorize(
        service, subject, row["token_id"], conversation_tasks._pending_scopes(service, command)
    )
    if not _original_selection(service, db, row, command):
        message = "原待办清单已过期，已结束尚未执行的准备任务。请重新查询我的 OA 待办。"
        error = {"code": "ACTION_SOURCE_EXPIRED", "message": message}
        actions._record_result(
            service, subject, task_id, row["command"], {"status": "failed", "error": error}, connection=db
        )
        service.tasks.fail_task(
            task_id=task_id,
            user_subject=subject,
            error_code=error["code"],
            message=message,
            causation_ref=row["command"],
            connection=db,
        )
        return message
    if actions.oa_preparation_conflicts(
        service,
        user_subject=subject,
        session=session,
        selections=actions._selection_items(command, [], []),
        exclude_task_id=task_id,
        connection=db,
    ):
        return None
    return row, command, binding, workspace


def recover(service, subject, task_id, registration, lease_version, *, still_active):
    """Resume only an untouched prepare. No writer transaction spans the host call."""
    with service._task_call_lock(task_id):
        if type(lease_version) is not int or lease_version < 1 or not still_active():
            return None
        try:
            live = service.require_host_registration(
                user_subject=subject,
                agent_host=registration["agentHost"],
                host_instance_id=registration["hostInstanceId"],
                host_version=registration["hostVersion"],
                minimum_level="L3",
            )
            if live["registrationId"] != registration["registrationId"]:
                return None
            with store_transaction(service.tasks) as db:
                context = _recovery_context(service, db, subject, task_id, live, lease_version)
        except (KeyError, ValueError, PermissionError, TypeError, IndexError):
            return None
        if not context or isinstance(context, str):
            return context
        row, command, binding, workspace = context
        if not still_active():
            return None
        _skill(service, subject, live, binding, command)
        return _prepare(
            service, subject, live, task_id, command, workspace, lease_version, row["id"], row["run"]
        )


def _scope_refresh(service, claim, host, still_active):
    """Verify the old scope before showing a candidate. Do not hold a writer during I/O."""
    from . import conversation_tasks as tasks, conversations as conv, conversation_task_focus
    from .conversation_controls import enabled

    if not enabled("scope-preview"):
        return
    row = claim.row
    subject = row["subject"]
    with service.tasks._connect() as db:
        db.execute("BEGIN")
        tasks._active(db, claim)
        conversation_task_focus.guard(db, row)
        authority = _authority(service, db, subject)
        try:
            _chosen(db, claim, authority, list_only=True, service=service)
            return
        except actions.ActionableResultError as exc:
            if exc.code != "ACTION_SOURCE_EXPIRED":
                raise
        source, _, _ = _chosen(db, claim, authority, list_only=True, service=service, fresh=False)
        op, _ = actions._source(db, subject, source["task"], source["operation"], fresh=False)
        if op["input_summary"] != {} or actions._date(op["finished_at"]) > actions._now():
            raise PendingError.changed()
        tasks._authorize(service, subject, conv.endpoints(db, subject)[row["endpoint"]]["credential"],
                         tasks._pending_scopes(service))
        _workspace(db, subject, host, row)
    return _refresh(service, claim, host, still_active, authority, source)


def clarify_scope(service, claim, host, still_active):
    """Never ask the user to paste private forms if an ordinal is missing."""
    from . import conversation_task_focus as focus

    row = claim.row
    try:
        refresh = _scope_refresh(service, claim, host, still_active)
        with store_transaction(service.tasks) as db:
            from . import conversation_tasks
            from .conversation_controls import enabled

            conversation_tasks._active(db, claim)
            focus.guard(db, row)
            authority = _authority(service, db, row["subject"])
            # Resolve an original list without selecting any object for execution.
            if refresh and refresh["authority"] != authority:
                raise PendingError.changed()
            source, items, _ = _chosen(db, claim, authority, list_only=True, service=service, fresh=not refresh)
            if enabled("scope-preview"):
                return _preview(service, db, claim, source, items, refresh)
            return direct(
                f"请在原清单（{len(items)} 项）核对范围，引用清单并按序号选择待办。"
                "多项用顿号分隔。尚未准备或提交。",
                "clarify",
                "pending_scope",
                purpose="task",
            )
    except ChooseList as exc:
        if exc.reason == "pending_unseen":
            return exc.decision("task")
        return direct(str(exc), "clarify", "pending_ambiguous", purpose="task")
    except SelectionError as exc:
        if exc.reason == "oa_login" and still_active():
            from . import conversation_login
            return conversation_login.begin(service, host, claim, "oa", read=True)
        return exc.decision("task")
    except actions.ActionableResultError as exc:
        if exc.code == "ACTION_SOURCE_EXPIRED":
            return direct("原清单已过期，请重新查询 OA 待办。", "reselect", "pending_expired", purpose="task")
        return PendingError.changed().decision("task")
    except (ValueError, PermissionError, SkillRejected):
        return PendingError.denied().decision("task")


def _validate_candidate(db, claim, source, selected):
    from .conversation_controls import enabled
    from .conversation_context import source as seen_source

    row = claim.row
    candidate = db.execute(
        """SELECT c.*,t.ticket FROM conversation_candidates c
        JOIN conversation_turns t ON t.id=c.turn WHERE c.conversation=? AND c.epoch=?
        AND t.subject=? AND t.ticket<? ORDER BY t.ticket DESC LIMIT 1""",
        (row["conversation"], row["epoch"], row["subject"], row["ticket"]),
    ).fetchone()
    if (
        not enabled("scope-preview")
        or not candidate
        or candidate["source"] != source["task"]
        or candidate["code"] != selected.candidate
        or not row.get("context")
        or not seen_source(db, row, candidate["ticket"])
        or row["context"]["selected"] not in (None, candidate["ticket"])
        or not set(selected.numbers) <= set(json.loads(candidate["numbers"]))
    ):
        raise PendingError("候选已变化或所选范围不符，请重新查看原清单。")
    if candidate["consumed"]:
        raise PendingError(_EXISTING)


def _preview(service, db, claim, source, items, refresh):
    from .conversation_oa_selection import scope_request
    from .conversation_controls import enabled

    request = scope_request(claim.message)
    row = claim.row
    visible = _visible(source, items)
    if (not request.explicit and len(visible) != len(items)) or request.exclude is not None and request.exclude not in visible:
        raise PendingError("清单有未显示的项目或排除序号无效，请查看原清单并明确选择。")
    _, pending = actions._source(db, row["subject"], source["task"], source["operation"], fresh=not refresh)
    criteria = {"max_items": 100}
    if request.explicit:
        criteria["affair_ids"]=[items[n-1]["affair_id"] for n in request.explicit.numbers]
    if request.workflow:
        criteria["workflow_types"] = [request.workflow]
    if request.exclude:
        criteria["affair_ids"] = [i["affair_id"] for n, i in enumerate(items, 1) if n != request.exclude]
        if not criteria["affair_ids"]:
            raise PendingError("排除后清单中没有可选项。")
    if not request.workflow:
        requested = request.explicit.numbers if request.explicit else sorted(visible - {request.exclude})
        unsupported = [str(n) for n in requested if not pending_workflow(items[n - 1])]
        if unsupported:
            return direct("第 " + "、".join(unsupported) + " 项暂不支持办理。请按序号选择其他事项，本次未办理。",
                          "clarify", "pending_scope", purpose="task")
    matches = actions.select_pending_batch_items(pending, criteria, service.registry)
    ids = {i["resource_ref"] for i in matches}
    if refresh:
        if not ids:
            raise PendingError.changed()
        current = actions._checked_refresh(db, row["subject"], source["operation"], pending, refresh, ids)
        # "All" must never silently expand or shrink. Exclusion refers to the
        # original ordinal and cannot be transferred to a different ordering.
        if request.exclude and {r["affair_id"] for r in current["items"]} != {r["affair_id"] for r in items}:
            raise PendingError.changed()
        if ids != {i["resource_ref"] for i in actions.select_pending_batch_items(current, criteria, service.registry)}:
            raise PendingError.changed()
    numbers = [i for i, r in enumerate(items, 1) if r["affair_id"] in ids]
    if (request.workflow == "travel_expense" and "差旅" not in claim.message
            and any(pending_workflow(items[n - 1]) == "business_settlement" for n in visible)):
        if not numbers:
            return direct("清单中有业务结算单，未找到差旅费报销单。可发送「查看业务结算单」核对，尚未办理。",
                          "lookup", "pending_empty", purpose="task")
        return direct("清单中有差旅费报销和业务结算单。请明确选择「办理差旅费报销」或「办理业务结算单」。尚未办理。",
                      "clarify", "pending_ambiguous", purpose="task")
    if not numbers:
        return direct("原清单中没有符合条件的事项，未准备或提交。", "lookup", "pending_empty", purpose="task")
    db.execute("INSERT INTO conversation_task_turns VALUES(?,?)", (row["id"], source["task"]))
    lines = [f"清单 · 匹配 {len(numbers)} 项（共 {len(items)} 项）"]
    for n in numbers:
        lines.append(f"第 {n} 项　{_public_label(items[n - 1]['title'])[:48]}")
    suffix = "仅供查看，尚未准备或提交。"
    if not request.read_only and enabled("task-actions"):
        actions._require_grants(service, row["subject"], matches)
        _check_choice(service, db, row["subject"], "single" if len(numbers) == 1 else "batch", None)
        conflicts = actions._cross_source_preparations(
            service, db, row["subject"], pending, source["operation"]
        )
        blocked = [n for n in numbers if actions._target_key(source["operation"], items[n - 1]) in conflicts]
        if blocked:
            from . import conversation_heads
            if conversation_heads.enabled(db, row["subject"]):
                for n in blocked:
                    state = conflicts[actions._target_key(source["operation"], items[n-1])]["state"]
                    reason = ("已办理" if state in {"succeeded", "verified_complete"} else "结果待核对"
                              if state in {"outcome_unknown", "failed", "identity_unverified"} else "正在办理")
                    lines[numbers.index(n) + 1] += " · " + reason
                remaining = [str(n) for n in numbers if n not in blocked]
                suffix = ("可另行选择原清单第 " + "、".join(remaining) + " 项。" if remaining else "") + "本次未准备或提交。"
            else:
                suffix = "第 " + "、".join(map(str, blocked)) + " 项已有任务，请核对原任务。未重复准备。"
        else:
            code = source["code"] + secrets.token_hex(4)
            db.execute(
                "INSERT INTO conversation_candidates VALUES(?,?,?,?,?,?,NULL)",
                (row["id"], row["conversation"], row["epoch"], source["task"], code, json.dumps(numbers)),
            )
            suffix = (
                "可删去不需要的序号，回复本条「办理候选 第 "
                + "、".join(map(str, numbers))
                + " 项待办」准备核对。尚未准备或提交。"
            )
    return direct("\n".join([*lines, suffix]), "lookup", "pending_preview", purpose="task")


def row_choices(db, service, turn):
    """Return only safe row labels, never private target keys or action URLs."""
    from .conversation_controls import enabled

    if not service or not enabled("scope-preview") or not enabled("task-actions"):
        return
    candidate = db.execute("SELECT * FROM conversation_candidates WHERE turn=?", (turn["id"],)).fetchone()
    source = db.execute(
        """SELECT p.*,t.answer,d.reply_hash FROM conversation_pending p
        JOIN conversation_turns t ON t.id=p.turn JOIN conversation_decisions d ON d.turn=t.id
        WHERE p.subject=? AND p.conversation=? AND p.epoch=? AND p.profile='query' AND
        (p.turn=? OR p.task=?)""",
        (
            turn["subject"],
            turn["conversation"],
            turn["epoch"],
            turn["id"],
            candidate["source"] if candidate else None,
        ),
    ).fetchone()
    if not source or not source["operation"]:
        return
    if candidate and (
        candidate["consumed"]
        or db.execute(
            """SELECT 1 FROM conversation_candidates c JOIN
            conversation_turns t ON c.turn=t.id WHERE c.conversation=? AND c.epoch=? AND t.ticket>?""",
            (turn["conversation"], turn["epoch"], turn["ticket"]),
        ).fetchone()
    ):
        return dict(reason="候选已更新或已使用，请查看最新范围或办理卡片。")
    try:
        items = _rows(db, source, fresh=False)
        visible = _visible(source, items)
        if candidate:
            visible &= set(json.loads(candidate["numbers"]))
        _, pending = actions._source(db, source["subject"], source["task"], source["operation"], fresh=False)
        prepared = actions._cross_source_preparations(service, db, source["subject"], pending, source["operation"])
        rows = []
        for n in sorted(visible):
            item = items[n - 1]
            entry = dict(number=n, title=_public_label(item["title"])[:60])
            try:
                chosen = actions._select(service, pending, [item["affair_id"]])
                actions._require_grants(service, source["subject"], chosen)
                prior = prepared.get(actions._target_key(source["operation"], item))
                if prior:
                    state = prior["state"]
                    entry["reason"] = ("已办理" if state in {"succeeded", "verified_complete"}
                                       else "结果待核对" if state in {"identity_unverified","failed","outcome_unknown"}
                                       else "办理中")
            except (actions.ActionableResultError, PermissionError, ValueError):
                entry["reason"] = "类型或权限不支持" if pending_workflow(item) else "暂不支持办理"
            rows.append(entry)
        return dict(
            prefix="办理候选 " + candidate["code"] if candidate else "办理清单 " + source["code"],
            rows=rows,
            preview=bool(candidate),
        )
    except (actions.ActionableResultError, ValueError):
        return dict(reason="原清单已过期或不可用，请重新查询。")
