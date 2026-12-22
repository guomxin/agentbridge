"""Central queue, history and publication authority for private text conversations."""

import hashlib
import json
import re
import secrets
import time
from uuid import uuid4

from . import conversations as conv, conversation_context as context_store
from . import conversation_decisions as decisions, conversation_pages as pages
from .chat_mirror import public_mirror_text
from .endpoint_instances import instance_key
from .store_transactions import store_transaction
from .telegram_delivery_diagnostics import timeline_message_key

STOP = {"mode": "stop", "reason": "会话、消息或配对已变更。请检查当前会话后重新发送。"}
LEGACY = {"mode": "legacy"}


def web_key(key):
    if key.strip().startswith("shared:"):
        raise ValueError("请求标识无效。")
    return "shared:" + conv.digest(key.strip())


def web_selection(db, subject, selection):
    status = conv.cursor(db, subject)
    if selection is None and not status["revision"]:
        return None
    if (
        not isinstance(selection, dict)
        or set(selection) - {"context"} != {"id", "revision"}
        or type(selection["revision"]) is not int
        or selection["revision"] != status["revision"]
        or selection["id"] != status["active"]
    ):
        conv.changed()
    return status["active"]


def _hash(text):
    return hashlib.sha256(text.strip().encode()).hexdigest()


def enqueue_web(db, subject, cid, dispatch, message, choice=None, context=None, files=None):
    routes = conv.endpoints(db, subject)
    eid = dispatch["origin_endpoint_id"]
    route = routes.get(eid)
    if not route or route["channel"] != "web" or route["instanceId"] != dispatch["instance_id"]:
        conv.changed()
    if not public_mirror_text(message, maximum=20000):
        raise ValueError("共享会话仅支持普通文字，请勿发送敏感信息。")
    turn = _enqueue(
        db,
        subject,
        cid,
        routes,
        eid,
        dispatch["idempotency_key"],
        _hash(message),
        message,
        dispatch["dispatch_id"], context=context,
    )
    from . import conversation_mirrors
    conversation_mirrors.pin(db,turn,routes)
    if files:
        decisions.media.web_upload(db,turn,route,files)
    if choice:
        db.execute("INSERT INTO conversation_decisions(turn,choice) VALUES(?,?)", (turn, json.dumps(choice)))


def _enqueue(db, subject, cid, routes, eid, key, input_hash, prompt="", dispatch=None, *, context=None, incoming=None, business_reply=False):
    row = conv.require(db, subject, cid, routes, eid)
    route = routes[eid]
    now = time.time()
    pointer = conv.cursor(db, subject, "web" if dispatch else eid)
    if pointer["active"] != cid and not (business_reply and incoming and route["channel"] == "telegram"):
        conv.changed()
    turn = str(uuid4())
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
    context_store.capture(db, turn, route, context, incoming=incoming)
    if business_reply:
        from .conversation_inbox import bind
        bind(db, turn, pointer["active"])
    if prompt:
        from .conversation_directory import name_first
        name_first(db,cid,subject,row["epoch"])
    return turn


def terminal(db, dispatch, event):
    conv.stop_turns(db, "dispatch=? AND state IN ('queued','running')",
        (dispatch,),
    )
    from . import conversation_mirrors
    for item in db.execute("SELECT id FROM conversation_turns WHERE dispatch=? AND state='stopped'",(dispatch,)):
        conversation_mirrors.project(db,item[0])
    # Do not put shared text in retained private dispatch events.
    return dict(
        type="chat",
        runId=event.get("runId"),
        state=event["state"],
        text="" if event["state"] == "final" else "共享会话已停止，请检查会话和入口后重试。",
    )


def _current(db, row, routes, *, service=None):
    surface = "web" if row["channel"] == "web" else row["endpoint"]
    pointer = conv.cursor(db, row["subject"], surface)
    return (
        pages.live(db,row,pointer)
        and conv.available(db, row["conversation"], routes)
        and decisions.permitted(db, service, row)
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


def resolving(db, row, run):
    """A live claim may keep waiting. It cannot supply an answer yet."""
    return (
        row is not None
        and row["state"] == "running"
        and row["run"] == run
        and row["snapshot"] is None
        and row["deadline"] > time.time()
        and _current(db, row, conv.endpoints(db, row["subject"]))
    )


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


def _command(db, subject, routes, eid, text, message_id):
    status = conv.cursor(db, subject, eid)
    generation = routes[eid]["generation"]
    if text == "/threads":
        db.execute("DELETE FROM conversation_choices WHERE endpoint=? AND subject=?", (eid, subject))
        rows = db.execute(
            """SELECT c.* FROM conversations c JOIN conversation_members m ON c.id=m.conversation
            JOIN conversation_directory d ON d.conversation=c.id
            WHERE subject=? AND endpoint=? AND d.archived=0 ORDER BY created DESC""",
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
            prefix = "当前 · " if status["active"] == row["id"] else ""
            lines.append(prefix + row["title"] + "  /use " + code)
        lines.append("/newchat 名称 创建本私聊会话，/private 返回独立模式并暂停镜像。收到其他会话的消息，请先切换再回复。")
        lines.append("选中会话后可回复原待办清单，发送「处理上面的所有补签申请」先看候选。准备核对后仍需单独授权。")
        return "\n".join(lines)
    if text == "/private":
        conv.point(db, subject, eid, None, message_id)
        db.execute("UPDATE conversation_mirrors SET paused=1 WHERE destination=?",(eid,))
        return "本私聊已切回独立模式。"
    if text == "/newchat" or text.startswith("/newchat "):
        title = text[8:].strip() or "Telegram 新会话"
        try:
            conv.create(db, subject, title, routes, [eid], message_id)
        except ValueError:
            return "无法创建。请检查名称或关闭不再使用的会话。"
        return "已创建仅此私聊可用的文字会话，跨端共享请在网页上选择入口。"
    target = db.execute(
        """SELECT c.* FROM conversation_choices t JOIN conversations c
        ON c.id=t.conversation AND c.subject=t.subject AND c.epoch=t.epoch
        JOIN conversation_directory d ON d.conversation=c.id AND d.archived=0
        WHERE t.endpoint=? AND t.subject=? AND t.code=? AND t.generation=? AND t.expires>?""",
        (eid, subject, text.removeprefix("/use "), generation, time.time()),
    ).fetchone()
    if not target or not conv.available(db, target["id"], routes):
        return "会话不可用，请发 /threads 查看。"
    db.execute("DELETE FROM conversation_choices WHERE endpoint=? AND subject=?", (eid, subject))
    conv.point(db, subject, eid, target["id"], message_id)
    return "已切换至文字会话「" + target["title"] + "」。"


def _receive(db, subject, routes, route, data, service=None):
    eid = route["id"]
    key = data["requestKey"]
    status = conv.cursor(db, subject, eid)
    kind = data.get("kind")
    stamp = data.get("receivedAt")
    signature = conv.digest(kind, data.get("inputHash"), data.get("command"), stamp)
    if kind=="media":
        if (type(data.get("count")) is not int or not 1<=data["count"]<=decisions.media.LIMIT or "replyTo" in data
                or stamp is None or type(stamp) is not int or stamp+decisions.media.TTL<=time.time()
                or (data.get("album") is not None and not re.fullmatch(r"[0-9a-f]{64}",str(data["album"])))):
            return STOP if status["active"] else LEGACY
        signature=conv.digest(signature,data["count"],data.get("album"))
    if "replyTo" in data:
        if type(data["replyTo"]) is not int or not 0 < data["replyTo"] < 2**63:
            return STOP
        signature = conv.digest(signature, data["replyTo"])
    pinned = (key, subject, eid, route["generation"], signature)
    prior = db.execute("SELECT * FROM conversation_intakes WHERE request_key=?", (key,)).fetchone()
    if prior:
        if tuple(prior)[:-1] != pinned or prior["mode"] == "stop":
            return STOP
        return dict(mode=prior["mode"])
    message_id = int(key.rsplit(":", 1)[-1])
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
        or stamp < status["changed"]
        or stamp > time.time() + 60
        or (stamp == status["changed"] and previous is None)
        or (previous is not None and message_id <= previous)
    ):
        result = STOP
    elif kind == "command" and isinstance(data.get("command"), str):
        result = dict(mode="stop", reason=_command(db, subject, routes, eid, data["command"], message_id))
    elif (destination := inbox.quoted(db, service, subject, routes, eid, status, message_id, data)):
        _enqueue(db, subject, destination, routes, eid, key, data["inputHash"], incoming=data, business_reply=True)
        result = dict(mode="shared")
    elif conflict:
        result = dict(mode="stop",reason=conflict)
    elif not status["active"]:
        result = LEGACY
    elif kind == "media" and not decisions.media.enabled("files"):
        result = dict(mode="stop", reason="共享附件已暂停。")
    elif (
        kind in ("text","media")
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
            reason="共享会话当前不可用或消息格式不支持。请发 /threads 查看会话或 /private 返回独立模式。",
        )
    if result["mode"] != "legacy":
        # Some older receipts carry only the role-specific message key. Keep
        # these tombstones even after a clear, a close or a new pairing.
        for role in ("user", "assistant"):
            projected = timeline_message_key(route["hostType"], route["instanceId"], eid, key, role)
            db.execute("INSERT OR IGNORE INTO conversation_excluded_history VALUES(?,?)", (subject, projected))
    db.execute("INSERT INTO conversation_intakes VALUES(?,?,?,?,?,?)", (*pinned, result["mode"]))
    return result


def _open(db, row, data, run, service):
    prompt = public_mirror_text(data.get("message"), maximum=20000)
    if (
        not prompt
        or data.get("hasExtras") is not False
        or row["input_hash"] != _hash(prompt)
        or row["state"] not in ("queued", "running")
        or row["run"] not in (None, run)
    ):
        return STOP
    if service and row["channel"] == "telegram" and row["state"] == "queued" and not row["run"]:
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
        budget = data.get("inputBudget", decisions.compaction.INPUT_BYTES)
        protocol = data.get("contextProtocol", 0)
        if type(budget) is not int or budget < 1 or type(protocol) is not int or protocol not in (0,1):
            conv.stop_turns(db, "id=? AND state='queued'", (row["id"],))
            return STOP
        return decisions.claim(db, row, run, prompt, input_budget=budget, context_protocol=protocol,
                               media_capability=data.get("mediaCapability"))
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
    return dict(mode="shared", turnId=row["id"], snapshotId=snapshot, history=history)


def _operate(db, row, action, data, service):
    run = data.get("runId")
    if not isinstance(run, str) or not 0 < len(run) <= 256:
        return STOP
    if action == "present":
        if data.get("complete") is False and "deliveryState" in data:
            return dict(allowed=False, recorded=context_store.presentation.observe_incomplete(db, row, data))
        return dict(allowed=context_store.receipt(db, row, data))
    if action == "deliver":
        if row["run"] == run and (
            row["state"] == "stopped"
            or (row["state"] in ("running", "queued") and row["deadline"] <= time.time())
        ):
            return dict(allowed=False, stopped=True)
        allowed = (row["state"] == "answered" and row["run"] == run
                   and _hash(row["answer"]) == data.get("answerHash"))
        if allowed and "presentationVersion" in data:
            return context_store.presentation.negotiate(row, data)
        return dict(allowed=allowed)
    if row["deadline"] <= time.time():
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
        return _open(db, row, data, run, service)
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
    decision = db.execute(
        "SELECT system_hash,reply_hash FROM conversation_decisions WHERE turn=?", (row["id"],)
    ).fetchone()
    direct = decision["reply_hash"] if decision else None
    if action == "check" and (
        direct or not decisions.consent.check(db,row,data) or data.get("loadedHash") != (decision["system_hash"] if decision else None)
    ):
        return dict(allowed=False)
    if action == "check" and type(data.get("attempt")) is int and data["attempt"] == row["attempt"] + 1:
        db.execute("UPDATE conversation_turns SET attempt=attempt+1 WHERE id=?", (row["id"],))
        db.execute("""UPDATE conversation_turn_contexts SET options=json_insert(
            options,'$.attemptsAt',json_array(),'$.attemptsAt[#]',?) WHERE turn=?""", (time.time(), row["id"]))
    elif (
        action == "finish"
        and public_mirror_text(data.get("answer"), maximum=40000)
        and ((not direct and row["attempt"] > 0) or (direct and decisions.digest(data["answer"]) == direct))
    ):
        db.execute(
            "UPDATE conversation_turns SET state='answered',answer=? WHERE id=?", (data["answer"], row["id"])
        )
        context_store.completed(db, row, data["answer"])
        if row["channel"]=="web":
            from . import conversation_mirrors
            conversation_mirrors.project(db,row["id"])
        from . import conversation_notifications
        conversation_notifications.answered(db, row["id"])
    elif action == "stop":
        conv.stop_turns(db, "id=?", (row["id"],))
    else:
        return dict(allowed=False)
    return dict(allowed=True)


def host_call(store, subject, token, host, action, data, *, service=None):
    key, endpoint = data.get("requestKey"), data.get("endpointKey")
    if not isinstance(key, str) or not isinstance(endpoint, str):
        return STOP
    tg = endpoint.startswith("telegram:")
    if tg and not re.fullmatch("tg:" + re.escape(endpoint[9:]) + ":[1-9][0-9]*", key):
        return STOP
    if not tg and action == "open" and not key.startswith("shared:"):
        return LEGACY
    gateway = host["agentHost"] == "openclaw"
    if gateway and host["hostInstanceId"] != "openclaw-gateway":
        return STOP
    _, instance = instance_key(host["agentHost"], host["hostInstanceId"])
    if tg and gateway:
        # OpenClaw keys carry an account alias, not the numeric Bot id.
        # Keep their receipt namespace distinct from Pi and NanoBot.
        key = "oc:" + key
        data = {**data, "requestKey": key}
    with store_transaction(store) as db:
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
            if gateway and tg and action == "receive" and data.get("kind") != "command":
                # First-ever private intake may precede legacy endpoint enrollment.
                known = db.execute(
                    "SELECT 1 FROM client_endpoints WHERE agent_host='openclaw' AND endpoint_key=?", (endpoint,)
                ).fetchone()
                if (
                    not known
                    and not db.execute(
                        "SELECT 1 FROM conversation_intakes WHERE request_key=?", (key,)
                    ).fetchone()
                ):
                    return LEGACY
            return STOP
        if gateway and tg and (not route.get("routeRef") or route["routeRef"] != data.get("routeRef")):
            return STOP
        eid = route["id"]
        if tg and action == "receive":
            return _receive(db, subject, routes, route, data, service)
        row = db.execute(
            """SELECT * FROM conversation_turns WHERE subject=? AND endpoint=? AND instance=?
                          AND request_key=?""",
            (subject, eid, route["instanceId"], key),
        ).fetchone()
        if not row and tg and action == "open":
            intake = db.execute(
                """SELECT mode FROM conversation_intakes WHERE request_key=? AND subject=?
                AND endpoint=? AND generation=?""",
                (key, subject, eid, route["generation"]),
            ).fetchone()
            if (intake and intake[0] == "legacy") or (
                not intake and not conv.cursor(db, subject, eid)["revision"]
            ):
                return LEGACY
        if not row or not _current(db, row, routes, service=service):
            if row and row["state"] == "running" and row["run"] == data.get("runId"):
                conv.stop_turns(db, "id=?", (row["id"],))
            return STOP
        if tg and action=="mediaPart":
            db.execute("SAVEPOINT media_part")
            try:
                allowed=decisions.media.telegram_part(db,row,data,route)
            except (ValueError,TypeError):
                db.execute("ROLLBACK TO media_part")
                allowed=False
            db.execute("RELEASE media_part")
            return {"allowed":allowed}
        result = _operate(db, row, action, data, service)
    if isinstance(result, decisions.Claim):
        return decisions.resolve_claim(store, service, host, token, result)
    return result
