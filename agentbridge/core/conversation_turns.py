"""Central queue, history and publication authority for private text conversations."""

import hashlib
import json
import math
import re
import secrets
import time
from uuid import uuid4

from . import conversations as conv, conversation_context as context_store, conversation_heads as heads
from . import conversation_decisions as decisions, conversation_pages as pages
from .chat_mirror import public_mirror_text
from .commit_notifications import mark_transaction_change
from .endpoint_instances import instance_key
from .store_transactions import store_transaction
from .telegram_delivery_diagnostics import timeline_message_key

STOP = {"mode": "stop", "reason": "会话、消息或配对已变更。请检查当前会话后重新发送。"}
LEGACY = {"mode": "legacy"}


def web_key(key):
    if key.strip().startswith("shared:"):
        raise ValueError("请求标识无效。")
    return "shared:" + conv.digest(key.strip())


def web_selection(db, subject, selection, *, uses_default=True):
    status = conv.cursor(db, subject)
    if selection is None and not status["revision"]:
        return None
    if (
        not isinstance(selection, dict)
        or set(selection) - {"context","epoch","preferenceRevision"} != {"id", "revision"}
        or heads.enabled(db, subject) and ("epoch" not in selection or not selection["id"])
        or "epoch" in selection and (type(selection["epoch"]) is not int or selection["epoch"] != status.get("epoch"))
        or type(selection["revision"]) is not int
        or selection["revision"] != status["revision"]
        or selection["id"] != status["active"]
    ):
        conv.changed()
    if uses_default and "preferenceRevision" in selection:
        if selection["preferenceRevision"] != conv.digest(decisions.preference(db, status["active"])):
            conv.changed()
    return status["active"]


def _hash(text):
    return hashlib.sha256(text.strip().encode()).hexdigest()


def enqueue_web(db, subject, cid, dispatch, message, choice=None, context=None, files=None, digest_selection=None, *, turn_limits=None):
    routes = conv.endpoints(db, subject)
    eid = dispatch["origin_endpoint_id"]
    route = routes.get(eid)
    if not route or route["channel"] != "web" or route["instanceId"] != dispatch["instance_id"]:
        conv.changed()
    if not public_mirror_text(message, maximum=20000):
        raise ValueError("共享会话仅支持普通文字，请勿发送敏感信息。")
    limits = context_store.turn_limits({} if turn_limits is None else turn_limits)
    if limits and (digest_selection or not conv.approved_tool_route(db, subject, route, "autonomy")
                   or files and (not conv.approved_tool_route(db, subject, route, "autonomy", "files")
                                 or (context or {}).get("confirmedItem"))):
        raise ValueError("当前入口或附件不支持本轮限制。")
    turn = _enqueue(
        db,
        subject,
        cid,
        routes,
        eid,
        dispatch["idempotency_key"],
        _hash(message),
        message,
        dispatch["dispatch_id"], context=context, turn_limits=limits,
    )
    if digest_selection is not None:
        db.execute("UPDATE conversation_turn_bindings SET preference='null' WHERE turn=?", (turn,))
        db.execute("""UPDATE conversation_turn_contexts SET options=json_set(options,'$.digestSelection',json(?))
                      WHERE turn=?""", (json.dumps(digest_selection), turn))
    from . import conversation_mirrors
    conversation_mirrors.pin(db,turn,routes)
    if files:
        decisions.media.web_upload(db,turn,route,files)
    if choice:
        db.execute("INSERT INTO conversation_decisions(turn,choice) VALUES(?,?)", (turn, json.dumps(choice)))


def _enqueue(db, subject, cid, routes, eid, key, input_hash, prompt="", dispatch=None, *, context=None, incoming=None, business_reply=False, turn_limits=None):
    row = conv.require(db, subject, cid, routes, eid)
    route = routes[eid]
    now = time.time()
    from . import conversation_actions
    conversation_actions.expire(db, now)
    pointer = conv.cursor(db, subject, "web" if dispatch else eid)
    if pointer["active"] != cid and not (business_reply and incoming and route["channel"] == "telegram"):
        conv.changed()
    limits = context_store.turn_limits((incoming or {}).get("turnLimits", turn_limits or {}))
    # Compact UUID4 indicates a required limits snapshot. Legacy turns used str(uuid4()).
    turn = uuid4().hex
    db.execute(
        """INSERT INTO conversation_turns(id,subject,conversation,epoch,endpoint,channel,instance,host,
        request_key,input_hash,prompt,state,dispatch,created,deadline,cursor_revision) VALUES(?,?,?,?,?,?,?,?,?,?,?,'queued',?,?,?,?)""",
        (
            turn,
            subject,
            cid,
            row["epoch"],
            eid,
            route["channel"],
            route["instanceId"],
            route["hostType"],
            key,
            input_hash,
            prompt,
            dispatch,
            now,
            now + 300,
            pointer["revision"],
        ),
    )
    if dispatch and pages.surface()!="web":
        db.execute("INSERT INTO conversation_bound_turns VALUES(?,?)",(turn,pages.surface()))
    if heads.enabled(db, subject):
        source = pages.surface() if dispatch else eid
        db.execute("INSERT INTO conversation_turn_bindings VALUES(?,?,?,?)",
                   (turn, route["generation"], source,
                    json.dumps(None if limits.get("noHistory") else decisions.preference(db, cid))))
        if route["channel"] == "telegram":
            db.execute("INSERT INTO conversation_bound_turns VALUES(?,?)", (turn,source))
    context_store.capture(db, turn, route, context, incoming=incoming, turn_limits=limits)
    if route["channel"] == "telegram" and heads.paused(db, subject, eid):
        # Resuming private push applies to new requests only.
        db.execute("""UPDATE conversation_turn_contexts SET options=json_set(options,'$.receivedPaused',1)
                      WHERE turn=?""", (turn,))
    if business_reply:
        from .conversation_inbox import bind
        bind(db, turn, pointer["active"])
    if prompt:
        from .conversation_directory import name_first
        name_first(db,cid,subject,row["epoch"])
    mark_transaction_change(db, user_subject=subject, topics=("conversation",))
    return turn


def failure_notice(db, turn):
    """Fixed, non-quotable status. Never recover a discarded prompt, tool output or partial reply."""
    if turn["state"] != "stopped" or turn["channel"] != "web" or not turn["dispatch"]:
        return None
    try:
        limits = context_store.options_for(db, turn).get("turnLimits", {})
    except (ValueError, TypeError):
        return None
    if limits.get("noHistory"):
        return None
    # The shared gateway also records an explicit stop or late denial as
    # "failed". Only dispatch uncertainty or non-acceptance is publishable.
    record = db.execute("""SELECT state,last_error_code,had_tool_activity FROM agent_host_dispatches
        WHERE dispatch_id=? AND user_subject=? AND origin_endpoint_id=? AND idempotency_key=?
        AND agent_host=? AND instance_id=? AND state IN
        ('failed_before_accept','acceptance_unknown','result_unknown')""",
        (turn["dispatch"], turn["subject"], turn["endpoint"], turn["request_key"],
         turn["host"], turn["instance"])).fetchone()
    if not record:
        return None
    if record["state"] == "failed_before_accept":
        return "本轮请求未被智能体接收。请检查连接后重新发送。"
    if record["last_error_code"] == "HOST_MODEL_TIMEOUT":
        # Only a native turn with no tools, tasks or effects can offer a manual retry.
        untouched = not record["had_tool_activity"] and db.execute("""SELECT 1 FROM conversation_tool_runs r
            WHERE r.turn=? AND r.phase='stopped'
            AND NOT EXISTS (SELECT 1 FROM conversation_tool_calls WHERE turn=r.turn)
            AND NOT EXISTS (SELECT 1 FROM conversation_actions WHERE turn=r.turn)
            AND NOT EXISTS (SELECT 1 FROM conversation_task_turns WHERE turn=r.turn)""",
            (turn["id"],)).fetchone()
        if untouched:
            return "模型响应超时，本轮尚未调用业务工具。可以手动重新发送。"
        reason = "模型响应超时"
    elif record["last_error_code"] in ("HOST_RUN_RESULT_TIMEOUT", "HOST_QUEUE_TIMEOUT", "HOST_ACCEPT_TIMEOUT"):
        reason = "本轮执行超时未完成"
    else:
        reason = "本轮结果未确认"
    return reason + "。如涉及办理，请先核对原任务状态，系统不会自动重发。"


def terminal(db, dispatch, event):
    now = time.time()
    if event.get("hadToolActivity") is True:
        db.execute("UPDATE agent_host_dispatches SET had_tool_activity=1 WHERE dispatch_id=?", (dispatch,))
    timed_out = db.execute(
        "SELECT 1 FROM conversation_turns WHERE dispatch=? AND state IN ('queued','running','stopped') AND deadline<=? LIMIT 1",
        (dispatch, now),
    ).fetchone() is not None
    conv.stop_turns(db, "dispatch=? AND state IN ('queued','running')",
        (dispatch,),
    )
    from . import conversation_mirrors
    notice = None
    for item in db.execute("SELECT * FROM conversation_turns WHERE dispatch=? AND state='stopped'",(dispatch,)):
        notice = failure_notice(db, item)
        conversation_mirrors.project(db, item["id"])
    # Do not put shared text in retained private dispatch events.
    if event["state"] == "final":
        text = ""
    elif notice:
        text = notice
    elif event["state"] == "aborted" and db.execute(
            "SELECT 1 FROM agent_host_dispatches WHERE dispatch_id=? AND state='stopped'",
            (dispatch,)).fetchone():
        text = "已停止生成回复。停止生成不代表撤销已发起的业务操作，请在原任务中核对业务状态。"
    elif timed_out:
        text = "本轮执行超时未完成，请缩小单次查询范围或分步提问后重试。"
    else:
        text = "共享会话已停止，请检查会话和入口后重试。"
    flags = {}
    if event["state"] != "final" and dispatch:
        flags["safeToRetry"] = False
        flags["hadToolActivity"] = bool(db.execute(
            "SELECT 1 FROM agent_host_dispatches WHERE dispatch_id=? AND had_tool_activity=1",
            (dispatch,)).fetchone())
    return dict(
        type="chat",
        runId=event.get("runId"),
        state=event["state"],
        text=text,
        **flags,
    )


def _presentable(db, row, routes, *, service=None):
    if row["channel"] != "telegram" or row["state"] != "answered":
        return False
    binding = db.execute("SELECT generation FROM conversation_turn_bindings WHERE turn=?", (row["id"],)).fetchone()
    if binding and (not conv._matches(routes.get(row["endpoint"]), binding[0])
                    or row["endpoint"] not in conv.members(db, row["conversation"])):
        return False
    return (
        conv.available(db, row["conversation"], routes)
        and decisions.permitted(db, service, row)
        and db.execute(
            "SELECT 1 FROM conversations WHERE subject=? AND id=? AND epoch=?",
            (row["subject"], row["conversation"], row["epoch"]),
        ).fetchone()
        is not None
    )


def _current(db, row, routes, *, service=None):
    surface = "web" if row["channel"] == "web" else row["endpoint"]
    pointer = conv.cursor(db, row["subject"], surface)
    binding = db.execute("SELECT generation FROM conversation_turn_bindings WHERE turn=?", (row["id"],)).fetchone()
    if binding and (not conv._matches(routes.get(row["endpoint"]), binding[0])
                    or row["endpoint"] not in conv.members(db,row["conversation"])):
        return False
    return (
        pages.live(db,row,pointer)
        and conv.available(db, row["conversation"], routes)
        and decisions.permitted(db, service, row, {"strictSelf": True, "strictTurn": row["id"]})
        and db.execute(
            "SELECT 1 FROM conversations WHERE subject=? AND id=? AND epoch=?",
            (row["subject"], row["conversation"], row["epoch"]),
        ).fetchone()
        is not None
    )


def gateway_history_managed(store, subject):
    # This remains true after close/clear. Native history can retain shared
    # messages and must never be backfilled into the private web timeline.
    with store._connect() as db:
        return (
            db.execute(
                """SELECT 1 FROM conversation_turns WHERE subject=?
            AND instance='openclaw-default' AND channel='web' LIMIT 1""",
                (subject,),
            ).fetchone()
            is not None
        )


def live_resolution(row, run, now):
    """Time and state gate only. A caller must still verify the current scope."""
    return (
        row is not None
        and row["state"] == "running"
        and row["run"] == run
        and row["snapshot"] is None
        and row["deadline"] > now
    )


def resolving(db, row, run):
    """A live claim may keep waiting. It cannot supply an answer yet."""
    return live_resolution(row, run, time.time()) and _current(db, row, conv.endpoints(db, row["subject"]))


def gateway_result(store, dispatch, run, *, ended=False, service=None):
    """Return a terminal chat event or None while the authenticated turn is live."""
    with store._connect() as db:
        db.execute("BEGIN")
        row = db.execute(
            "SELECT * FROM conversation_turns WHERE subject=? AND dispatch=?",
            (dispatch["user_subject"], dispatch["dispatch_id"]),
        ).fetchone()
        # A progress pulse can fall between the OA read completing and its
        # source being attached. Only the resolver can decide that claim.
        # Once a snapshot exists, require full task and source checks below.
        if not ended and resolving(db, row, run):
            return None
        if (
            row
            and row["run"] in (None, run)
            and _current(db, row, conv.endpoints(db, row["subject"]), service=service)
        ):
            if row["state"] == "answered" and row["run"] == run:
                return dict(type="chat", runId=run, state="final", text=row["answer"])
            if not ended and row["state"] in ("queued", "running") and row["deadline"] > time.time():
                return None
    return dict(type="chat", runId=run, state="error")


def web_text(store, dispatch, *, run=None, service=None):
    with store._connect() as db:
        db.execute("BEGIN")
        row = db.execute(
            "SELECT * FROM conversation_turns WHERE subject=? AND dispatch=?",
            (dispatch["user_subject"], dispatch["dispatch_id"]),
        ).fetchone()
        if not row or not _current(db, row, conv.endpoints(db, row["subject"]), service=service):
            return None
        if run:
            return row["answer"] if row["run"] == run and row["state"] == "answered" else None
        if row["state"] in ("queued", "running") and row["deadline"] > time.time():
            return row["prompt"]
    return None


def _validated_first_token_at(created, completed, value):
    if type(value) not in (int, float) or not math.isfinite(value):
        return None
    upper = completed if isinstance(completed, (int, float)) else time.time()
    if value < created - 0.5 or value > upper + 0.5:
        return None
    return max(float(created), min(float(value), float(upper)))


def shared_streamable(store, dispatch, *, run=None, service=None) -> bool:
    """Return True only when this live web shared turn was opened as ordinary streamable text."""
    with store._connect() as db:
        db.execute("BEGIN")
        row = db.execute(
            """SELECT t.*,
                      CASE WHEN json_valid(c.options) THEN json_extract(c.options,'$.streamable') END AS streamable
               FROM conversation_turns t
               LEFT JOIN conversation_turn_contexts c ON c.turn=t.id
               WHERE t.subject=? AND t.dispatch=?""",
            (dispatch["user_subject"], dispatch["dispatch_id"]),
        ).fetchone()
        if (
            not row
            or row["channel"] != "web"
            or row["state"] != "running"
            or row["deadline"] <= time.time()
            or (run and row["run"] != run)
            or not bool(row["streamable"])
        ):
            return False
        return bool(_current(db, row, conv.endpoints(db, row["subject"]), service=service))


def record_first_token(store, dispatch, run_id, first_token_at, *, source="workspace_delta") -> bool:
    """Record first-token timestamp once in conversation_turn_contexts.options (no-migration JSON)."""
    if source not in ("host_delta", "workspace_delta"):
        return False
    if type(first_token_at) not in (int, float) or not math.isfinite(first_token_at):
        return False
    try:
        with store_transaction(store) as db:
            row = db.execute(
                """SELECT id, created, state, run FROM conversation_turns
                   WHERE subject=? AND dispatch=?""",
                (dispatch["user_subject"], dispatch["dispatch_id"]),
            ).fetchone()
            if not row or row["state"] != "running" or (run_id and row["run"] != run_id):
                return False
            clamped = _validated_first_token_at(row["created"], time.time(), first_token_at)
            if clamped is None:
                return False
            db.execute(
                """UPDATE conversation_turn_contexts
                   SET options=json_insert(options,'$.firstTokenAt',?,'$.firstTokenSource',?)
                   WHERE turn=?""",
                (clamped, source, row["id"]),
            )
            return True
    except Exception:
        return False


def _command(db, subject, routes, eid, text, message_id, service=None):
    from .conversation_directory import display_title
    cache = {"audience": "telegram"}
    status = conv.cursor(db, subject, eid)
    generation = routes[eid]["generation"]
    key = conv.digest(generation, message_id)
    if text == "/private":
        return "网页和电报已统一会话。发送 /pause 可暂停此私聊的主动推送，发送 /resume 恢复。"
    if text in ("/pause", "/resume"):
        heads.pause(db, subject, eid, text == "/pause")
        return "已暂停此私聊的主动推送。" if text == "/pause" else "已恢复此私聊后续的主动推送，不补发历史。"
    if text == "/threads":
        db.execute("DELETE FROM conversation_head_choices WHERE subject=? AND endpoint=?", (subject, eid))

        db.execute("DELETE FROM conversation_choices WHERE endpoint=? AND subject=?", (eid, subject))
        rows = db.execute(
            """SELECT c.*,d.source FROM conversations c JOIN conversation_members m ON c.id=m.conversation
            JOIN conversation_directory d ON d.conversation=c.id
            WHERE subject=? AND endpoint=? AND d.archived=0
            ORDER BY d.pinned DESC,
              COALESCE((SELECT MAX(t.created) FROM conversation_turns t
                        WHERE t.conversation=c.id AND t.subject=c.subject AND t.epoch=c.epoch
                        AND t.state IN ('answered','running','queued')), c.created) DESC,
              c.id""",
            (subject, eid),
        )
        lines = ["可用会话（选择码 5 分钟内有效）"]
        for row in rows:
            if not conv.available(db, row["id"], routes):
                continue
            code = secrets.token_hex(4)
            db.execute(
                "INSERT INTO conversation_choices VALUES(?,?,?,?,?,?,?)",
                (eid, subject, code, row["id"], row["epoch"], generation, time.time() + 300),
            )
            db.execute("INSERT INTO conversation_head_choices VALUES(?,?,?,?)",
                       (subject, eid, code, status["revision"]))
            prefix = "当前 · " if status["active"] == row["id"] else ""
            lines.append(prefix + display_title(db, service, row, cache) + "  /use " + code)
        lines.append("/newchat 名称 新建并切换全局会话。/pause 暂停此私聊推送，/resume 恢复。")
        lines.append("选中会话后可回复原待办清单，发送「处理上面的所有补签申请」先看候选。准备核对后仍需单独授权。")
        return "\n".join(lines)
    if text == "/newchat" or text.startswith("/newchat "):
        if eid not in heads.approved(db,subject,routes):
            return "请先在工作台的已连接入口确认此私聊可以加入新会话。"
        before = heads.prepare(db,subject,eid,key,status["revision"],[generation,text])
        if not before:
            return "已处理本次切换。"
        try:
            name = text[8:].strip() or None
            if name is not None:
                from .conversation_directory import title as check_title

                name = check_title(name)
            cid = heads.create(db, subject, routes, name, required=eid)
        except ValueError as exc:
            return f"无法创建：{exc}"
        heads.move(db, before, cid, "create", message_id)
        return "已新建会话，工作台和已获准的电报入口会自动跟随。"
    if not re.fullmatch(r"/use [0-9a-f]{8}",text):
        return "请发送 /threads 查看当前可用会话。"
    if not db.execute("""SELECT 1 FROM conversation_head_choices
        WHERE subject=? AND endpoint=? AND code=? AND revision=?""",
        (subject,eid,text[5:],status["revision"])).fetchone():
        return "会话选择已更新，请发 /threads 重新选择。"
    target = db.execute(
        """SELECT c.*,d.source FROM conversation_choices t JOIN conversations c
        ON c.id=t.conversation AND c.subject=t.subject AND c.epoch=t.epoch
        JOIN conversation_directory d ON d.conversation=c.id AND d.archived=0
        WHERE t.endpoint=? AND t.subject=? AND t.code=? AND t.generation=? AND t.expires>?""",
        (eid, subject, text.removeprefix("/use "), generation, time.time()),
    ).fetchone()
    if not target or not conv.available(db, target["id"], routes):
        return "会话不可用，请发 /threads 查看。"
    db.execute("DELETE FROM conversation_choices WHERE endpoint=? AND subject=?", (eid, subject))
    before = heads.prepare(db, subject, eid, key, status["revision"], [generation,text])
    if before:
        heads.move(db, before, target["id"], "select", message_id)
    return "已切换至文字会话「" + display_title(db, service, target, cache) + "」。"


def _receive(db, subject, routes, route, data, service=None):
    eid = route["id"]
    key = data["requestKey"]
    modern = type(data.get("headProtocol")) is int and data["headProtocol"] == 1
    if modern or heads.pending(db, subject):
        heads.activate(db, subject, routes)
    unified = heads.enabled(db, subject)
    status = conv.cursor(db, subject, eid)
    kind = data.get("kind")
    if not modern and (unified or kind == "command" or not status["active"]):
        return dict(mode="stop", reason="请先更新机器人连接，再在统一会话中发送。")
    denied = None
    if kind == "text":
        from . import conversation_commands
        if (conversation_commands.reserved(data.get("inputHash"))
                and not conv.approved_tool_route(db, subject, route, "navigation")):
            denied = "当前私聊未开放此命令。请在工作台查看原任务。"
    stamp = data.get("receivedAt")
    signature = conv.digest(kind, data.get("inputHash"), data.get("command"), stamp)
    if kind == "limitedText":
        try:
            limits = context_store.turn_limits(data.get("turnLimits"))
        except ValueError:
            return STOP
        if (not modern or not limits or "replyTo" in data or not service
                or set(data) - {"endpointKey", "requestKey", "routeRef", "headProtocol", "receivedAt",
                                "kind", "inputHash", "bodyHash", "turnLimits"}
                or not all(isinstance(data.get(k), str) and re.fullmatch("[0-9a-f]{64}", data[k])
                           for k in ("inputHash", "bodyHash"))
                or not conv.approved_tool_route(db, subject, route, "autonomy")):
            return STOP
        data = dict(data, turnLimits=limits)
        signature = conv.digest(signature, data["bodyHash"], limits)
    elif "turnLimits" in data or "bodyHash" in data:
        return STOP
    if kind=="media":
        if (type(data.get("count")) is not int or not 1<=data["count"]<=decisions.media.LIMIT
                or stamp is None or type(stamp) is not int or stamp+decisions.media.TTL<=time.time()
                or (data.get("album") is not None and not re.fullmatch(r"[0-9a-f]{64}",str(data["album"])))):
            return STOP
        signature=conv.digest(signature,data["count"],data.get("album"))
        if "extendedMedia" in data:
            if data["extendedMedia"] is not True:
                return STOP
            if not decisions.media.enabled("files") or not conv.approved_tool_route(db, subject, route, "files"):
                denied = "当前入口不支持这种共享附件，请改用 PNG、JPEG 或 PDF。"
            signature = conv.digest(signature, "extendedMedia")
    message_id = int(key.rsplit(":", 1)[-1])
    if "replyTo" in data:
        if type(data["replyTo"]) is not int or not 0 < data["replyTo"] < 2**63 or (
                kind == "media" and data["replyTo"] >= message_id):
            return STOP
        signature = conv.digest(signature, data["replyTo"])
    pinned = (key, subject, eid, route["generation"], signature)
    prior = db.execute("SELECT * FROM conversation_intakes WHERE request_key=?", (key,)).fetchone()
    if prior:
        if denied or tuple(prior)[:-1] != pinned or prior["mode"] != "shared":
            return STOP
        return dict(mode=prior["mode"])
    # Telegram timestamps only have second precision. A same-second Web change
    # cannot be ordered against a delayed update. Commands on this same chat
    # provide an additional, trusted message sequence.
    previous = status["source_message"]
    from . import conversation_mirrors
    from . import conversation_inbox as inbox
    conflict=conversation_mirrors.reply_conflict(db,route,data["replyTo"],status["active"]) if "replyTo" in data else None
    if (
        type(stamp) is not int
        or stamp <= 0
        or stamp < status["changed"] - (2 if previous is not None else 0)
        or stamp > time.time() + 60
        or (stamp == status["changed"] and previous is None)
        or (previous is not None and message_id <= previous)
        or unified and not heads.accept_message(db,subject,route,message_id,stamp)
    ):
        result = STOP
    elif denied:
        # Preserve rejected receipts and history exclusions as well. A later
        # grant must not turn a previously declined update into a new action.
        result = dict(mode="stop", reason=denied)
    elif kind == "command" and isinstance(data.get("command"), str):
        result = dict(mode="stop", reason=_command(db, subject, routes, eid, data["command"], message_id, service))
    elif kind in ("text", "media") and not re.fullmatch("[0-9a-f]{64}", str(data.get("inputHash"))):
        result = STOP
    elif kind == "media" and not decisions.media.enabled("files"):
        result = dict(mode="stop", reason="共享附件已暂停。")
    elif kind in ("text", "media") and "replyTo" in data and (destination := inbox.quoted(db, service, subject, routes, eid, status, message_id, data)):
        turn = _enqueue(db, subject, destination, routes, eid, key, data["inputHash"], incoming=data, business_reply=True)
        if kind == "media":
            decisions.media.telegram_receive(db, turn, route, data)
        result = dict(mode="shared")
    elif conflict:
        result = dict(mode="stop",reason=conflict)
    elif unified and status["choosing"]:
        result = dict(mode="stop",reason="请发 /threads 选择要继续的对话，或发 /newchat 开始新对话。")
    elif unified and not status["active"]:
        if ("replyTo" in data or kind not in ("text","limitedText","media")
                or kind == "media" and not decisions.media.enabled("files")
                or not re.fullmatch("[0-9a-f]{64}", str(data.get("inputHash")))
                or eid not in heads.approved(db,subject,routes)):
            result = dict(mode="stop", reason="请发 /threads 选择可用会话，并在工作台确认此私聊已获准。")
        else:
            before = heads.prepare(db,subject,eid,conv.digest(route["generation"],message_id),
                                   status["revision"],[route["generation"],signature])
            if not before:
                return STOP
            try:
                cid = heads.create(db, subject, routes, required=eid)
            except ValueError:
                result = dict(mode="stop", reason="活跃会话已达上限，请先在工作台归档不常用的会话后再试。")
            else:
                heads.move(db,before,cid,"first",message_id)
                turn = _enqueue(db,subject,cid,routes,eid,key,data["inputHash"],incoming=data)
                if kind == "media":
                    decisions.media.telegram_receive(db,turn,route,data)
                result = dict(mode="shared")
    elif not status["active"]:
        result = STOP
    elif unified and not heads.access(db,status["active"],routes,eid):
        result = dict(mode="stop",reason="当前会话在此入口不可用，请发 /threads 选择可用会话。")
    elif (
        kind in ("text","limitedText","media")
        and re.fullmatch("[0-9a-f]{64}", str(data.get("inputHash")))
        and conv.available(db, status["active"], routes)
    ):
        turn=_enqueue(db, subject, status["active"], routes, eid, key, data["inputHash"], incoming=data)
        if kind=="media":
            decisions.media.telegram_receive(db,turn,route,data)
        result = dict(mode="shared")
    else:
        result = dict(
            mode="stop",
            reason="共享会话当前不可用或消息格式不支持。请发 /threads 查看会话。",
        )
    # Some older receipts carry only the role-specific message key. Keep
    # these tombstones even after a clear, a close or a new pairing.
    for role in ("user", "assistant"):
        projected = timeline_message_key(route["hostType"], route["instanceId"], eid, key, role)
        db.execute("INSERT OR IGNORE INTO conversation_excluded_history VALUES(?,?)", (subject, projected))
    db.execute("INSERT INTO conversation_intakes VALUES(?,?,?,?,?,?)", (*pinned, result["mode"]))
    return result


def _open(db, row, data, run, service, host=None, token=None):
    prompt = public_mirror_text(data.get("message"), maximum=20000)
    route = decisions.tool_catalog.select(row, host, data.get("toolProtocol"), data.get("toolRoute")) if host else None
    native = bool(service and route and route.get("autonomy"))
    if not native and service and host and decisions.tool_catalog.requires_autonomy(row, host):
        conv.stop_turns(db, "id=? AND state='queued'", (row["id"],))
        return STOP
    if (
        not prompt
        or data.get("hasExtras") is not False
        or row["input_hash"] != _hash(prompt)
        or row["state"] not in ("queued", "running")
        or row["run"] not in (None, run)
    ):
        if native and row["run"] in (None, run):
            conv.stop_turns(db, "id=? AND state='queued'", (row["id"],))
        return STOP
    from . import conversation_commands
    try:
        options = context_store.options_for(db, row)
        limits = options.get("turnLimits", {})
        once = context_store.parse_once(prompt) if row["channel"] == "telegram" else None
        if once:
            prompt, selected = once
            if selected != limits or options.get("bodyHash") != _hash(prompt):
                raise ValueError
        elif "bodyHash" in options:
            raise ValueError
        if limits and (not native or decisions.media.confirmation(prompt)):
            raise ValueError
    except (TypeError, ValueError):
        conv.stop_turns(db, "id=? AND state='queued'", (row["id"],))
        return STOP
    if not native and service and row["channel"] == "telegram" and row["state"] == "queued" and not row["run"]:
        from . import conversation_inbox
        row = conversation_inbox.locate(db, service, row, prompt)
    if db.execute(
        """SELECT 1 FROM conversation_turns WHERE conversation=? AND epoch=? AND ticket<?
        AND state IN ('queued','running') AND deadline>?""",
        (row["conversation"], row["epoch"], row["ticket"], time.time()),
    ).fetchone():
        db.execute("UPDATE conversation_turns SET run=? WHERE id=?", (run, row["id"]))
        return dict(mode="wait")
    db.execute("""UPDATE conversation_turn_contexts
        SET options=json_insert(options,'$.startedAt',?) WHERE turn=?""", (time.time(), row["id"]))
    if service is not None:
        if type(data.get("skillProtocol")) is not int or data["skillProtocol"] != 1:
            conv.stop_turns(db, "id=? AND state='queued'", (row["id"],))
            return STOP
        budget = data.get("inputBudget", 88_000)  # Legacy hosts did not advertise the larger window.
        protocol = data.get("contextProtocol", 0)
        proposal_protocol = data.get("proposalProtocol", 0)
        if (
            type(budget) is not int or budget < 1
            or type(protocol) is not int or protocol not in (0, 1)
            or type(proposal_protocol) is not int or proposal_protocol not in (0, 1)
        ):
            conv.stop_turns(db, "id=? AND state='queued'", (row["id"],))
            return STOP
        if native and (limits or not (
                decisions.media.confirmation(prompt)
                or row["channel"] == "telegram" and (conversation_commands.reserved(row["input_hash"])
                    or conversation_commands.menu_selection(db, row, options, prompt)))):
            if row["state"] != "queued":
                return STOP
            db.execute("SAVEPOINT autonomous_open")
            try:
                if pending := decisions.media.pending(db, row):
                    return pending
                return decisions.autonomous(db, service, row, run, prompt, host, token, route, budget, protocol,
                                            media_capability=data.get("mediaCapability"))
            except Exception as exc:
                db.execute("ROLLBACK TO autonomous_open")
                decisions._LOG.warning("Native open stopped on %s", type(exc).__name__)
                conv.stop_turns(db, "id=?", (row["id"],))
                return STOP
            finally:
                db.execute("RELEASE autonomous_open")
        return decisions.claim(
            db,
            row,
            run,
            prompt,
            input_budget=budget,
            context_protocol=protocol,
            media_capability=data.get("mediaCapability"),
            tool_request=(data.get("toolProtocol"), data.get("toolRoute")),
            control_route=route if native else None,
        )
    history = [
        dict(prompt=r["prompt"], answer=r["answer"])
        for r in conv.recent(db, row["conversation"], row["epoch"])
        if not r["reply_hash"] and not r["declined_document"]
        and not decisions.media.restricted(db,r["id"]) and decisions.permitted(db, None, r)
    ]
    snapshot = conv.digest(row["id"], run, row["epoch"], row["input_hash"], history)
    db.execute(
        """UPDATE conversation_turns SET state='running',run=?,prompt=?,snapshot=? WHERE id=?""",
        (run, prompt, snapshot, row["id"]),
    )
    opened = dict(mode="shared", turnId=row["id"], snapshotId=snapshot, history=history)
    if row["channel"] == "web":
        db.execute(
            """UPDATE conversation_turn_contexts
               SET options=json_set(options,'$.streamable',json('true'))
               WHERE turn=?""",
            (row["id"],),
        )
        opened["streamable"] = True
    return opened


def _operate(db, row, action, data, service, host=None, token=None):
    run = data.get("runId")
    if not isinstance(run, str) or not 0 < len(run) <= 256:
        return STOP
    if action == "present":
        if data.get("complete") is False and "deliveryState" in data:
            return dict(allowed=False, recorded=context_store.presentation.observe_incomplete(db, row, data))
        accepted = context_store.receipt(db, row, data)
        if accepted and row["channel"] == "telegram":
            from . import conversation_notifications
            conversation_notifications.answered(db, row["id"])
        return dict(allowed=accepted)
    if action in ("fileClaim", "fileAck"):
        from . import conversation_tool_delivery
        return conversation_tool_delivery.telegram(db, service, row, host, action, data)
    if action == "deliver":
        if row["run"] == run and (
            row["state"] == "stopped"
            or (row["state"] in ("running", "queued") and row["deadline"] <= time.time())
        ):
            return dict(allowed=False, stopped=True)
        allowed = (row["state"] == "answered" and row["run"] == run
                   and _hash(row["answer"]) == data.get("answerHash"))
        result = (context_store.presentation.negotiate(db, row, data)
                  if allowed and (row["channel"] == "telegram" or "presentationVersion" in data) else dict(allowed=allowed))
        if result.get("allowed") and row["channel"] == "telegram":
            from . import conversation_tool_delivery
            result.update(conversation_tool_delivery.count(db, row))
        return result
    if row["deadline"] <= time.time():
        if row["state"] == "running" and decisions.tool_store.run(db, row["id"]):
            conv.stop_turns(db, "id=?", (row["id"],))
        return STOP
    if row["dispatch"]:
        if row["host"] == "openclaw" and run != row["request_key"]:
            return STOP
        delivery = db.execute(
            """SELECT accepted_run_id FROM agent_host_dispatches WHERE dispatch_id=?
                              AND request_sent_at IS NOT NULL""",
            (row["dispatch"],),
        ).fetchone()
        if not delivery or delivery[0] not in (None, run):
            return STOP
    if action == "open":
        return _open(db, row, data, run, service, host, token)
    from . import conversation_tools, conversation_tool_store, conversation_tool_trusted
    native = conversation_tool_store.run(db, row["id"])
    if row["state"] == "running":
        if native:
            result = conversation_tools.operate(db, service, row, host, token, native, action, data)
        else:
            result = conversation_tool_trusted.operate(db, service, row, host, token, action, data)
        if result is not None:
            return result
    if action == "stop" and row["state"] == "queued" and row["run"] == run:
        conv.stop_turns(db, "id=?", (row["id"],))
        return dict(allowed=True)
    if (
        not row["snapshot"]
        or row["run"] != run
        or row["id"] != data.get("turnId")
        or row["snapshot"] != data.get("snapshotId")
    ):
        return dict(allowed=False)
    if action == "finish" and row["state"] == "answered":
        return dict(allowed=row["answer"] == data.get("answer"))
    if row["state"] != "running":
        return dict(allowed=False)
    if action == "propose":
        if native or service is None:
            return dict(allowed=False)
        from . import conversation_proposals

        return conversation_proposals.claim_proposal(db, row, run, data)
    decision = db.execute(
        "SELECT system_hash,reply_hash FROM conversation_decisions WHERE turn=?", (row["id"],)
    ).fetchone()
    direct = decision["reply_hash"] if decision else None
    if action == "check" and (
        direct or not decisions.consent.check(db,row,data) or data.get("loadedHash") != (decision["system_hash"] if decision else None)
    ):
        return dict(allowed=False)
    min_attempt_row = db.execute(
        "SELECT json_extract(options,'$.proposalMinAttempt') FROM conversation_turn_contexts WHERE turn=?",
        (row["id"],),
    ).fetchone()
    min_attempt = int(min_attempt_row[0]) if min_attempt_row and min_attempt_row[0] is not None else 1
    if action == "check" and type(data.get("attempt")) is int and data["attempt"] == row["attempt"] + 1:
        db.execute("UPDATE conversation_turns SET attempt=attempt+1 WHERE id=?", (row["id"],))
        db.execute("""UPDATE conversation_turn_contexts SET options=json_insert(
            options,'$.attemptsAt',json_array(),'$.attemptsAt[#]',?) WHERE turn=?""", (time.time(), row["id"]))
    elif (
        action == "finish"
        and public_mirror_text(data.get("answer"), maximum=40000)
        and ((not direct and row["attempt"] >= min_attempt) or (direct and decisions.digest(data["answer"]) == direct))
    ):
        db.execute(
            "UPDATE conversation_turns SET state='answered',answer=? WHERE id=?", (data["answer"], row["id"])
        )
        if native and native["step"] == 1:
            conversation_tool_store.release_plain(db, row["id"])
        context_store.completed(db, row, data["answer"])
        if "firstTokenAt" in data:
            completed_row = db.execute(
                "SELECT completed FROM conversation_turn_contexts WHERE turn=?", (row["id"],)
            ).fetchone()
            completed_ts = completed_row[0] if completed_row and completed_row[0] is not None else time.time()
            ft_at = _validated_first_token_at(row["created"], completed_ts, data.get("firstTokenAt"))
            ft_src = data.get("firstTokenSource")
            if ft_src not in ("host_delta", "workspace_delta"):
                ft_src = "host_delta"
            if ft_at is not None:
                if ft_src == "host_delta":
                    db.execute(
                        """UPDATE conversation_turn_contexts
                           SET options=json_set(options,'$.firstTokenAt',?,'$.firstTokenSource',?)
                           WHERE turn=? AND COALESCE(json_extract(options,'$.firstTokenSource'),'') <> 'host_delta'""",
                        (ft_at, ft_src, row["id"]),
                    )
                else:
                    db.execute(
                        """UPDATE conversation_turn_contexts
                           SET options=json_insert(options,'$.firstTokenAt',?,'$.firstTokenSource',?)
                           WHERE turn=?""",
                        (ft_at, ft_src, row["id"]),
                    )
        if row["channel"]=="web":
            from . import conversation_mirrors
            conversation_mirrors.project(db,row["id"])
            if native and context_store.options_for(db, row).get("confirmedItem"):
                from . import conversation_oa_notice
                conversation_oa_notice.completed(db, service, row["id"])
        from . import conversation_notifications
        conversation_notifications.answered(db, row["id"])
        mark_transaction_change(db, user_subject=row["subject"], topics=("conversation", "notifications"))
    elif action == "stop":
        conv.stop_turns(db, "id=?", (row["id"],))
        mark_transaction_change(db, user_subject=row["subject"], topics=("conversation", "notifications"))
    else:
        return dict(allowed=False)
    return dict(allowed=True)


def host_call(store, subject, token, host, action, data, *, service=None):
    key, endpoint = data.get("requestKey"), data.get("endpointKey")
    status_only = action == "privateStatus"
    if not isinstance(endpoint, str) or not status_only and not isinstance(key, str):
        return STOP
    tg = endpoint.startswith("telegram:")
    if status_only:
        if (not tg or host["agentHost"] != "openclaw" or service is None
                or set(data) != {"endpointKey", "routeRef", "toolRoute"}):
            return STOP
    elif tg and not re.fullmatch("tg:" + re.escape(endpoint[9:]) + ":[1-9][0-9]{0,17}", key):
        return STOP
    if not tg and action == "open" and not key.startswith("shared:"):
        return LEGACY
    gateway = host["agentHost"] == "openclaw"
    if gateway and host["hostInstanceId"] != "openclaw-gateway":
        return STOP
    _, instance = instance_key(host["agentHost"], host["hostInstanceId"])
    if tg and gateway and not status_only:
        # OpenClaw keys carry an account alias, not the numeric Bot id.
        # Keep their receipt namespace distinct from Pi and NanoBot.
        key = "oc:" + key
        data = {**data, "requestKey": key}
    # Delivery and generation checks don't need the global writer lock.
    read_only = status_only or action in ("deliver", "generationStatus")
    stop_turn_id = None
    tx = store._connect() if read_only else store_transaction(store)
    with tx as db:
        if read_only:
            db.execute("BEGIN")
        routes = conv.endpoints(db, subject)
        route = next(
            (
                e
                for e in routes.values()
                if e["instanceId"] == instance
                and e["hostType"] == host["agentHost"]
                and e["credential"] == token
                and e["key"] == endpoint
            ),
            None,
        )
        if not route:
            return STOP
        if gateway and tg and (not route.get("routeRef") or route["routeRef"] != data.get("routeRef")):
            return STOP
        eid = route["id"]
        if status_only:
            # Plugin callbacks have no Telegram message receipt. Never enter
            # the turn state machine or advance an account or message cursor.
            from . import conversation_commands, conversation_tool_catalog as catalog

            cid = conv.cursor(db, subject, eid)["active"]
            selected = catalog.select(dict(subject=subject, channel="telegram"), host, 1, data["toolRoute"])
            if (not cid or route["channel"] != "telegram" or not selected
                    or not heads.access(db, cid, routes, eid)
                    or conv.approved_tool_route(db, subject, route, "navigation", selected=selected) != selected):
                return STOP
            try:
                catalog.verify(service, subject, host, token)
                text = conversation_commands.status_text(service, subject, token, selected, "openclaw", directory=True)
            except (PermissionError, KeyError, ValueError):
                return STOP
            return dict(mode="status", answer=text)
        if tg and action == "receive":
            return _receive(db, subject, routes, route, data, service)
        row = db.execute(
            """SELECT * FROM conversation_turns WHERE subject=? AND endpoint=? AND instance=?
                          AND request_key=?""",
            (subject, eid, route["instanceId"], key),
        ).fetchone()
        if action == "generationStatus":
            # The Gateway can acknowledge chat.abort without notifying a running
            # before_agent_reply hook. This read never grants another attempt.
            live = (gateway and not tg and row is not None and row["channel"] == "web"
                    and row["state"] == "running" and row["deadline"] > time.time()
                    and row["id"] == data.get("turnId") and row["run"] == data.get("runId")
                    and row["snapshot"] and row["snapshot"] == data.get("snapshotId")
                    and _current(db, row, routes, service=service))
            return {"running": bool(live)}
        gate = _presentable if (tg and action == "present") else _current
        if not row or not gate(db, row, routes, service=service):
            if row and row["state"] == "running" and row["run"] == data.get("runId"):
                if read_only:
                    stop_turn_id = row["id"]
                else:
                    conv.stop_turns(db, "id=?", (row["id"],))
            # A stale finish must still retract this run's in-memory Web preview.
            result = STOP
        else:
            if tg and action=="mediaPart":
                db.execute("SAVEPOINT media_part")
                try:
                    allowed=decisions.media.telegram_part(db,row,data,route)
                except (ValueError,TypeError):
                    db.execute("ROLLBACK TO media_part")
                    allowed=False
                db.execute("RELEASE media_part")
                return {"allowed":allowed}
            result = _operate(db, row, action, data, service, host, token)
    if (not tg and row and row["run"] == data.get("runId") and row["dispatch"]
            and (action == "stop" or action in ("finish", "provisional") and not result.get("allowed"))
            and (hub := getattr(store, "provisional_deltas", None))):
        hub.revoke(row["dispatch"], db_path=store.db_path, user_subject=subject, run_id=row["run"])
    if stop_turn_id:
        with store_transaction(store) as db:
            conv.stop_turns(db, "id=?", (stop_turn_id,))
        return STOP
    from . import conversation_tools, conversation_tool_trusted
    if isinstance(result, decisions.media.Upload):
        # Parsing runs outside the SQLite writer. Re-enter admission on the
        # original authenticated endpoint after rechecking the exact bytes.
        result.inspect()
        with store_transaction(store) as db:
            fresh = db.execute("SELECT * FROM conversation_turns WHERE id=?", (row["id"],)).fetchone()
            if (not fresh or fresh["state"] != "queued" or
                    not _current(db, fresh, conv.endpoints(db, subject), service=service)):
                return STOP
            result.apply(db, fresh)
            return _operate(db, fresh, action, data, service, host, token)
    if isinstance(result, conversation_tool_trusted.Execution):
        return conversation_tool_trusted.resolve(store, service, host, token, result)
    if isinstance(result, conversation_tools.Claim):
        return conversation_tools.resolve(store, service, host, token, result)
    if isinstance(result, decisions.Claim):
        return decisions.resolve_claim(store, service, host, token, result)
    from . import conversation_proposals

    if isinstance(result, conversation_proposals.ProposalClaim):
        return conversation_proposals.resolve_proposal(store, service, host, token, result)
    return result
