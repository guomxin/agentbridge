"""Shared task cards carry public progress. A fresh presentation is issued only on open."""

import re

from . import conversations as conv
from .conversation_controls import enabled
from .task_state_rules import ACTIVE_TASK_STATUSES
from .task_expiry import unsubmitted_input


def public_prompt(text, task=None):
    # Button commands remain exact in the signed transcript and audit trail.
    match = re.fullmatch(r"(办理|同步)(?:清单 [0-9a-f]{8}|候选 [0-9a-f]{16}) (第 [0-9、]+ 项待办)", text)
    if match:
        return match[1] + match[2]
    if task:
        # Follow-ups can pin one card inside a longer instruction. Only remove
        # that exact reference, never a business number or another task's code.
        code = re.escape(task["code"])
        text = re.sub(r" +原任务 +" + code + r"$", "", text, flags=re.I)
        text = re.sub(r"((?:原)?任务(?:编号)?|日志) +" + code + r"(?=的| |$)", r"\1", text, flags=re.I)
    return re.sub(r"^((?:查看|恢复|继续|取消)原任务) [A-Fa-f0-9]{8}$", r"\1", text)


def public_answer(text, task):
    """Keep previously signed answers intact in storage, including their legacy receipts."""
    if not task:
        return text
    if task["kind"] == "fill" and "本次操作截止北京时间" in text:
        from .conversation_worklog import card_deadline

        current = card_deadline(task.get("card") or {})
        if not current or current not in text:
            return "原工作日志卡片状态已变化，请核对下方的当前任务。"
    body, marker, _ = text.partition("\n任务编号 " + task["code"])
    if not marker:
        return text
    if task["kind"] == "query":
        prefix = re.match(r"OA 待办清单 ([0-9a-f]{8})(?=（| 第)", body)
        if prefix:
            body = body.replace(prefix[0], "OA 待办清单", 1)
            body = body.replace("办理清单 " + prefix[1] + " 第 ", "办理第 ")
    return body


def progress(db, tid, task=None):
    batch = db.execute(
        """SELECT current_ordinal,total_count,succeeded_count,state,batch_id
        FROM task_batches WHERE parent_task_id=?""",
        (tid,),
    ).fetchone()
    if not task:
        task = db.execute("SELECT * FROM conversation_business_tasks WHERE task_id=?", (tid,)).fetchone()
    source = ""
    if task and task["kind"] in ("single", "batch"):
        from .conversation_task_choices import _original_numbers

        try:
            numbers, _ = _original_numbers(db, task, tid)
            ordinal = batch[0] if batch else 1
            if 1 <= ordinal <= len(numbers):
                source = f"原清单第 {numbers[ordinal - 1]} 项"
                from . import conversation_heads
                if conversation_heads.enabled(db, task["subject"]):
                    host = db.execute("""SELECT b.host FROM agent_tasks t JOIN conversation_business_tasks b
                        ON b.task_id=json_extract(t.summary_json,'$.command.sourceTaskId')
                        AND b.subject=t.user_subject WHERE t.task_id=? AND b.kind='query'""", (tid,)).fetchone()
                    name = host and {"nanobot": "NanoBot", "pi": "Pi", "openclaw": "OpenClaw"}.get(host[0])
                    if name:
                        source = name + " · " + source
        except (ValueError, KeyError, IndexError, TypeError):
            # Never reconstruct a missing source ordinal from chat text.
            pass
    if not batch:
        return source
    from .task_projections import stopped_batch_text

    current, total, done, state, batch_id = batch
    counts = stopped_batch_text(state, total, db.execute(
        "SELECT ordinal,state FROM task_batch_items WHERE batch_id=?", (batch_id,)
    )) if state not in ("running", "waiting_user", "paused", "succeeded") else ""
    return " · ".join(
        filter(
            None,
            (
                f"第 {current}/{total} 项",
                source,
                counts or f"已核验成功 {done} 项",
            ),
        )
    )


def result_label(db, task, status):
    """Project only catalog labels and the authoritative task outcome."""
    from . import actionable_results as actions
    from .conversation_login import SYSTEMS
    from .conversation_oa_selection import WORKFLOW_NAMES
    from .conversation_tasks import _STATUS

    state = _STATUS[status]
    if status in ("expired", "failed"):
        proof = unsubmitted_input(db, task)
        if proof and proof[1]:
            state = "核对卡已过期，未提交"
            if task["kind"] == "fill":
                state += "。请先在工作台原任务中核对当天已有日志"
    if task["kind"] == "login":
        system = SYSTEMS.get(task["request_hash"])
        if system:
            return system + " 登录" + {"succeeded": "成功", "failed": "未完成"}.get(status, state)
    if task["kind"] == "fill":
        return "工作日志 · " + state
    if task["kind"] == "controlled":
        from .conversation_task_import import label
        return label(task["request_hash"]) + " · " + state
    if task["kind"] not in ("single", "batch"):
        return state
    name = "OA 待办"
    try:
        from .conversation_pending import task_source
        source = task_source(db, task["subject"], task["task_id"])
        if source:
            _, command = actions._load_command(db, task["subject"], task["task_id"], source["command"])
            labels = {WORKFLOW_NAMES[item["display_summary"]["profile"]] for item in command["selectedItems"]}
            if len(labels) == 1:
                name = labels.pop()
    except (ValueError, KeyError, TypeError):
        pass
    if status == "succeeded":
        state = "办理成功" if task["kind"] == "single" else "全部办理成功"
    return name + " · " + state


def result_text(db, task):
    from .conversation_tasks import _STATUS
    status = task["status"]
    if status in _STATUS and status not in ACTIVE_TASK_STATUSES and task["kind"] != "query":
        return " · ".join(filter(None, (
            result_label(db, task, status), progress(db, task["task_id"], task)
        ))) + "。"


def describe(db, task, status):
    from .business_draft_profiles import BY_ID
    from .conversation_tasks import _STATUS

    tid, iid = task["task_id"], task["current_interaction_id"]
    card = dict(progress=progress(db, tid, task), label=_STATUS[status], action=None)
    if status not in ACTIVE_TASK_STATUSES:
        card["label"] = result_label(db, task, status)
        return card
    if not enabled("task-actions") or not enabled("presentation-use"):
        card.update(label="共享办理已暂停")
        return card
    if not iid:
        if status == "active":
            card.update(label="正在准备材料", action="continue")
        return card
    row = db.execute(
        """SELECT i.interaction_type,l.last_state,
        json_extract(f.schema_json,'$._agentbridge_business_draft_profile.id') AS profile,
        i.expires_at,julianday(i.expires_at)<=julianday('now') AS elapsed,
        f.state AS fields,a.state AS decision,a.commit_operation_id,r.state AS dispatch
        FROM interactions i JOIN task_interactions l USING(interaction_id)
        LEFT JOIN field_submissions f ON i.interaction_type='business_input' AND f.submission_id=i.resource_id AND f.user_subject=i.user_subject
        LEFT JOIN write_authorizations a ON i.interaction_type='execution_authorization'
             AND a.authorization_id=i.resource_id AND a.user_subject=i.user_subject
        LEFT JOIN conversation_resumptions r ON r.task_id=l.task_id AND r.interaction=i.interaction_id
        WHERE i.interaction_id=? AND l.task_id=? AND i.user_subject=? AND l.user_subject=i.user_subject""",
        (iid, tid, task["subject"]),
    ).fetchone()
    if not row:
        return card
    kind, state = row["interaction_type"], row["decision"] or row["fields"] or row["last_state"]
    if row["dispatch"] == "uncertain":
        card.update(label=_STATUS["outcome_unknown"])
    elif row["dispatch"] == "started":
        card.update(label="正在确认提交结果，请勿重复提交")
    elif row["commit_operation_id"] or row["dispatch"] == "observed":
        card.update(label="正在核验办理结果")
    elif state in ("expired", "superseded", "rejected", "declined", "failed") or (
        row["elapsed"] and state in ("approved", "pending")
    ):
        card.update(
            label="授权已过期，请核对办理记录"
            if state == "approved" or state == "expired" and kind == "execution_authorization"
            else "当前卡已失效，请核对办理记录"
        )
        if task["kind"] == "fill":
            card["inactive"] = True
        if kind == "business_input":
            proof = unsubmitted_input(db, task)
            if proof and proof[1]:
                card["label"] = "核对卡已过期，未提交"
    elif state == "approved":
        if row["dispatch"] == "queued":
            card.update(label="已授权，等待提交")
        else:
            card.update(label="已授权，尚未提交", action="submit")
    elif state == "pending" and status == "waiting_user":
        label = {
            "credential": "安全登录",
            "execution_authorization": "核对并授权",
            "business_input": "填写并核对",
        }.get(kind)
        if kind == "business_input":
            profile = BY_ID.get(row["profile"])
            if profile:
                label = profile.entry_label
        if label:
            card.update(label=label, action="open")
    elif row["last_state"] == "completed":
        card.update(label="已完成填写或登录", action="continue")
    elif row["last_state"] == "processing":
        card.update(label="正在处理")
    if task["kind"] == "fill" and card["action"] in ("open", "submit") and row["expires_at"]:
        card["expiresAt"] = row["expires_at"]
    return card


def open_card(store, service, account, body):
    from . import conversation_context, conversation_decisions, conversation_tasks

    subject = account["user_subject"]

    def checked(*, renew=False):
        with store._connect() as db:
            db.execute("BEGIN IMMEDIATE" if renew else "BEGIN")
            if not db.execute(
                """SELECT 1 FROM workspace_accounts WHERE account_id=? AND user_subject=?
                AND state='active'""",
                (account["account_id"], subject),
            ).fetchone():
                conv.changed()
            status = conv.cursor(db, subject)
            cid, ticket = status["active"], body.get("ticket")
            if (
                not cid
                or type(ticket) is not int
                or not 0 < ticket < 2**63
                or status["revision"] != body.get("expectedRevision")
                or body.get("conversationId") != cid
            ):
                conv.changed()
            routes = conv.endpoints(db, subject)
            if not conv.available(db, cid, routes):
                conv.changed()
            row = db.execute(
                """SELECT t.* FROM conversation_turns t JOIN conversations c
                ON t.conversation=c.id AND t.epoch=c.epoch AND t.subject=c.subject
                WHERE t.ticket=? AND t.subject=? AND t.conversation=? AND t.state='answered'""",
                (ticket, subject, cid),
            ).fetchone()
            if not row or not conversation_decisions.permitted(db, service, row, {"audience": "web"}):
                conv.changed()
            if "actionId" in body:
                from . import conversation_web_items
                action = conversation_web_items.verify(db, service, subject, body)
                task = conversation_tasks.describe(db, service, row, task_id=action["task_id"], review=True)
            else:
                view = body.get("context")
                seen = dict(conversation_context._validate(db, subject, cid, row["epoch"], status["revision"], view))
                task = conversation_tasks.describe(db, service, row)
                if (not task or seen.get(ticket) != conversation_context._version(db, row, task["taskId"])
                        or not db.execute("""SELECT 1 FROM conversation_renderings WHERE turn=? AND version=?
                            AND generation=? AND page=? AND window=? AND sequence<=?""",
                            (row["id"], seen[ticket], str(status["revision"]), view.get("page", ""),
                             view["window"], view.get("sequence", 0))).fetchone()):
                    conv.changed()
            if not task or (task.get("card") or {}).get("action") != "open":
                conv.changed()
            host = store._task_host(db, account["account_id"], subject, task["taskId"])
            iid = db.execute(
                "SELECT current_interaction_id FROM agent_tasks WHERE task_id=? AND user_subject=?",
                (task["taskId"], subject),
            ).fetchone()[0]
            if renew and task.get("renewedReview"):
                from .conversation_task_scope import renew_input
                renew_input(db, subject, host["endpoint_id"], action, iid)
            return task["taskId"], iid, host["host_type"], host["endpoint_key"]

    tid, iid, host, key = checked(renew=True)
    service.require_task_result_access(user_subject=subject, task_id=tid)
    item = service.present_interaction(
        user_subject=subject, agent_host=host, endpoint_key=key, interaction_id=iid, continuous_flow=True
    )["interaction"]
    if (
        item["state"] != "pending"
        or item.get("taskId") != tid
        or item["interactionId"] != iid
        or checked() != (tid, iid, host, key)
    ):
        conv.changed()
    return {"url": item["presentation"]["url"]}
