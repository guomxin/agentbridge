"""Read-only recovery of one original OA-derived work-log form, never a new prepare."""
from datetime import date, datetime, timedelta, timezone
from hashlib import sha256
import json
import re
import unicodedata

from agentbridge.core.business_drafts import BusinessDraftError, BusinessDraftService


_DAY = r"([0-9]{4}年[0-9]{1,2}月[0-9]{1,2}日|[0-9]{4}-[0-9]{2}-[0-9]{2})"
_FILL = re.compile(r"把我在" + _DAY + r"的oa(?:已办和已发|已发和已办)填成([0-9]{1,2}(?:\.[05])?)小时工作日志,"
                   r"先给我填写卡核对,不提交[。.]?")
_REOPEN = re.compile(r"(?:请)?(?:找回|打开)(?:我)?(?:的)?" + _DAY + r"(?:的)?工作日志填写卡[。.]?")
_CONTINUE = re.compile(
    r"(?:请)?(?:继续|恢复|返回)(?:我)?(?:在)?" + _DAY +
    r"(?:那次|的)?工作日志(?:填报|填写)(?:,?(?:带我回到|打开|找回)(?:原来的|原)?(?:待)?填写卡)?"
    r"(?:,?不新建[、,]?不提交)?[。.]?"
)
_STATUS = re.compile(
    r"(?:我这边)?(?:等)?(?:超时了?,?)?(?:请)?(?:核对|查看|查询|查一下)(?:我)?(?:的)?" + _DAY +
    r"(?:那张|的)?工作日志(?:原卡|填写卡)(?:是否还在等我填写|的?状态)"
    r"(?:[。.，,]?只查原任务状态,不重做,不提交)?[。.]?"
)
_PREPARE = "taihua.work_log.create.prepare"


FOUND_REPLY = "请在这条提问下核对当天工作日志的原任务状态。本次没有新建或提交日志。"
NOT_FOUND_REPLY = "没有找到当天可核实的原工作日志填写卡。本次没有新建或提交日志。"


def lookup_only(text):
    return bool(_STATUS.fullmatch(unicodedata.normalize("NFKC", text).replace(" ", "").lower()))


def request(text):
    if not isinstance(text, str) or len(text) > 160 or "工作日志" not in text:
        return None
    value = unicodedata.normalize("NFKC", text).replace(" ", "").lower()
    match = _FILL.fullmatch(value) or _REOPEN.fullmatch(value) or _CONTINUE.fullmatch(value) or _STATUS.fullmatch(value)
    if not match:
        return None
    try:
        day = date(*map(int, re.findall("[0-9]+", match[1])))
    except ValueError:
        return None
    hours = float(match[2]) if match.re is _FILL else None
    if hours is not None and not 0.5 <= hours <= 16:
        return None
    return day.isoformat(), hours


def candidates(db, subject, endpoint_id, created_at, target):
    """The first request cannot recover itself. Never choose the latest of several plans."""
    day, hours = target
    since = (datetime.fromisoformat(created_at) - timedelta(hours=24)).isoformat()
    return db.execute("""
        SELECT t.task_id,t.status,t.current_interaction_id,t.current_operation_id,
               p.plan_id,p.state,p.commit_operation_id,p.authority_snapshot_json,
               s.operation_id,s.interaction_id,s.arguments_json
        FROM agent_tasks t JOIN client_endpoints e ON e.endpoint_id=t.origin_endpoint_id
            AND e.user_subject=t.user_subject AND e.agent_host=t.agent_host AND e.state='active'
            AND e.conversation_ref=t.active_conversation_ref
        JOIN task_plans p ON p.parent_task_id=t.task_id AND p.user_subject=t.user_subject
        JOIN task_plan_steps s ON s.plan_id=p.plan_id AND s.capability_name=?
        WHERE t.user_subject=? AND t.origin_endpoint_id=? AND p.created_at>=? AND p.created_at<?
            AND EXISTS (SELECT 1 FROM field_submissions f JOIN task_operations o
                        ON o.operation_id=f.create_operation_id AND o.task_id=t.task_id
                        WHERE f.user_subject=t.user_subject AND f.capability_name=s.capability_name
                          AND f.created_at<?)
            AND json_extract(s.arguments_json,'$.log_date')=?
            AND (? IS NULL OR json_extract(s.arguments_json,'$.hours')=?)
            AND (SELECT COUNT(DISTINCT r.capability_name) FROM task_plan_steps r
                 WHERE r.plan_id=p.plan_id AND r.capability_name IN ('oa.workflow.done.list','oa.workflow.sent.list')
                 AND json_extract(r.arguments_json,'$.start_date')=?
                 AND json_extract(r.arguments_json,'$.end_date')=?)=2
        LIMIT 2""", (_PREPARE, subject, endpoint_id, since, created_at, created_at, day, hours, hours, day, day)).fetchall()


def _current_form(service, db, subject, row):
    from agentbridge.core.work_log_guard import unknown_day

    if unknown_day(db, subject, json.loads(row["arguments_json"]).get("log_date")):
        return "unknown"
    interaction_id = row["interaction_id"]
    if (row["status"] != "waiting_user" or row["state"] != "waiting_user" or row["commit_operation_id"]
            or not interaction_id or row["current_interaction_id"] != interaction_id
            or row["current_operation_id"] != row["operation_id"]):
        return "changed"
    link = db.execute("""SELECT i.resource_id FROM task_interactions ti JOIN interactions i
        ON i.interaction_id=ti.interaction_id AND i.user_subject=ti.user_subject
        WHERE ti.task_id=? AND ti.user_subject=? AND ti.last_state='pending' AND ti.interaction_id=?
          AND i.interaction_type='business_input' AND i.operation_id=?
          AND NOT EXISTS (SELECT 1 FROM business_draft_decisions WHERE task_id=ti.task_id)""",
        (row["task_id"], subject, interaction_id, row["operation_id"])).fetchone()
    if not link:
        return "changed"
    # Same integrity, skill, principal, plan authority, version and policy checks
    # as opening the trusted form. Do not open it, mint a presentation or resume.
    drafts = BusinessDraftService(service)
    source, interaction, task_id, _ = drafts._source(db, link["resource_id"], None, _internal=True)
    if (task_id != row["task_id"] or interaction["interaction_id"] != interaction_id
            or source["capability_name"] != _PREPARE or source["user_subject"] != subject
            or source["state"] != "pending" or source.get("consume_operation_id")):
        return "changed"
    now = service.field_submissions.clock()
    if any(datetime.fromisoformat(item["expires_at"]) <= now for item in [source, interaction]):
        return "expired"
    authority = drafts._authority(db, source, interaction, task_id)
    if (authority.get("plan") or {}).get("planId") != row["plan_id"]:
        return "changed"
    original = json.loads(row["arguments_json"])
    values = {field["name"]: field.get("value", field.get("default")) for field in source["form_schema"]["fields"]}
    draft = db.execute("SELECT * FROM business_drafts WHERE source_submission_id=?", (link["resource_id"],)).fetchone()
    if draft:
        if (draft["state"] not in {"editing", "ready"} or draft["task_id"] != task_id or draft["user_subject"] != subject
                or json.loads(draft["binding_json"]) != authority or datetime.fromisoformat(draft["expires_at"]) <= now):
            return "changed"
        values = json.loads(draft["values_json"])
    if values.get("log_date") != original["log_date"] or (original.get("hours") is not None and
            (values.get("hours") is None or float(values["hours"]) != float(original["hours"]))):
        return "changed"
    return "waiting"


def original_state(service, db, subject, row):
    service.require_task_result_access(user_subject=subject, task_id=row["task_id"])
    if "outcome_unknown" in (row["state"], row["status"]):
        return "unknown"
    if "expired" in (row["state"], row["status"]):
        return "expired"
    return _current_form(service, db, subject, row)


def telegram_original(service, *, text, subject, token, host, host_instance, registration,
                      endpoint_key, pairing_protocol):
    """Resolve one original form. This read never issues a presentation or a new task."""
    from agentbridge.core.native_telegram_card_state import read_state
    from agentbridge.core.tasks import TaskNotFound
    from agentbridge.core.conversation_task_scope import managed

    target = request(text)
    if not target:
        return {"status": "ordinary"}
    try:
        endpoint = service.tasks.endpoint_for_key(user_subject=subject, agent_host=host, endpoint_key=endpoint_key)
    except TaskNotFound:
        with service.tasks._connect() as db:
            known = db.execute(
                """SELECT 1 FROM client_endpoints
                   WHERE user_subject=? AND agent_host=? AND endpoint_key=? LIMIT 1""",
                (subject, host, endpoint_key),
            ).fetchone()
        if known is not None:
            raise PermissionError("需要原私聊的有效绑定。") from None
        return {"status": "new" if target[1] is not None else "not_found"}
    if (endpoint["client_type"] != "telegram" or endpoint["state"] != "active"
            or endpoint["token_id"] != token):
        raise PermissionError("需要原私聊的有效绑定。")
    with service.tasks._connect() as db:
        db.execute("BEGIN")
        matches = candidates(db, subject, endpoint["endpoint_id"], datetime.now(timezone.utc).isoformat(), target)
        if not matches:
            return {"status": "new" if target[1] is not None else "not_found"}
        if len(matches) > 1:
            return {"status": "ambiguous"}
        row = matches[0]
        if managed(db, subject, row["task_id"]):
            # This is a duplicate, but the private chat cannot adopt the form.
            return {"status": "unavailable"}
        if (json.loads(row["authority_snapshot_json"] or "{}") or {}).get("tokenId") != token:
            raise PermissionError("原任务身份已变动。")
        try:
            state = original_state(service, db, subject, row)
        except BusinessDraftError as exc:
            return {"status": "expired" if exc.code == "DRAFT_EXPIRED" else "unavailable"}
        if state != "waiting":
            return {"status": state}
    current = read_state(service, subject=subject, token=token, registration=registration, host_instance=host_instance,
                         host=host, endpoint_key=endpoint_key, interaction_id=row["interaction_id"],
                         pairing_protocol=pairing_protocol)
    card = current["interaction"]
    if (card["state"] != "pending" or card["type"] != "business_input"
            or card["taskId"] != row["task_id"] or card["interactionId"] != row["interaction_id"]
            or current["endpoint"]["endpointId"] != endpoint["endpoint_id"]):
        return {"status": "changed"}
    return {"status": "waiting", "taskId": row["task_id"], "interactionId": row["interaction_id"],
            "endpointId": endpoint["endpoint_id"], "lookupOnly": lookup_only(text)}


def project(app, account, entry, source, *, referenceable):
    """Only the owned Workspace or a verified original private-chat receipt can link."""
    if (entry.get("entry_type") != "chat_message" or entry.get("role") != "user" or entry.get("task_id")
            or source.get("state") != "active" or source.get("user_subject") != account["user_subject"]):
        return None
    target = request(entry.get("text"))
    payload = entry.get("payload") or {}
    if not target or set(payload) - {"attachments"} or payload.get("attachments"):
        return None
    telegram = source.get("client_type") == "telegram"
    if telegram:
        if not referenceable:
            return None
    elif source.get("client_type") not in {"web", "webchat"} or source.get("account_id") != account["account_id"]:
        return None
    subject = account["user_subject"]
    with app.service.tasks._connect() as db:
        db.execute("BEGIN")
        if telegram and not db.execute("""SELECT 1 FROM telegram_history_receipts WHERE subject=? AND endpoint_id=?
                AND entry_id=? AND role='user' AND task_id IS NULL AND text_sha=?""",
                (subject, source["endpoint_id"], entry["entry_id"], sha256(entry["text"].encode()).hexdigest())).fetchone():
            return None
        matches = candidates(db, subject, source["endpoint_id"], entry["created_at"], target)
        if not matches:
            return None
        if len(matches) != 1:
            return {"state": "ambiguous"}
        row = matches[0]
        try:
            host = app.store._task_host(db, account["account_id"], subject, row["task_id"])
            if host["instance_id"] != app.store._view_instance_id(db, account):
                return None
            if not telegram and (host["endpoint_id"] != source["endpoint_id"]
                                 or host["session_key"] != source["conversation_ref"]):
                return None
            token = (json.loads(row["authority_snapshot_json"] or "{}") or {}).get("tokenId")
            if not token or telegram and token != source["token_id"]:
                return None
            state = original_state(app.service, db, subject, row)
            if state == "waiting" and lookup_only(entry["text"]):
                return {"state": "waiting_status"}
            return {"state": state, **({"taskId": row["task_id"]} if state == "waiting" else {})}
        except BusinessDraftError as exc:
            return {"state": "expired" if exc.code == "DRAFT_EXPIRED" else "unavailable"}
        except (KeyError, ValueError, TypeError, PermissionError, RuntimeError):
            return {"state": "unavailable"}


def verified_local_completion(db, dispatch):
    """Prove a locally completed request without inventing a host acceptance.

    Historical answers describe the original transaction. The card may have
    expired or been submitted since then, so never look it up again here.
    """
    from agentbridge.workspace.stores import _host_dispatch_payload_hash

    d = dispatch
    key = d["idempotency_key"]
    if (d["state"] != "completed" or not key or d["message_key"] != "workspace:user:" + key
            or not d["finished_at"] or d["updated_at"] != d["finished_at"]
            or d["attempt_count"] != 0 or d["retry_count"] != 0 or d["had_tool_activity"] != 0
            or d["attachment_refs_json"] != "[]"
            or any(d[k] is not None for k in ("accepted_at", "accepted_run_id", "request_sent_at",
                                             "claim_owner", "claim_token", "claim_expires_at", "last_error_code"))):
        return False
    pair = db.execute("""
        SELECT q.text AS question, q.payload_json AS question_data, a.text AS answer, a.payload_json AS answer_data
        FROM client_endpoints e
        JOIN workspace_accounts w ON w.account_id=e.external_subject AND w.user_subject=e.user_subject
        JOIN user_timeline q ON q.user_subject=e.user_subject AND q.source_endpoint_id=e.endpoint_id
        JOIN user_timeline a ON a.user_subject=e.user_subject AND a.source_endpoint_id=e.endpoint_id
        WHERE e.endpoint_id=? AND e.user_subject=? AND w.account_id=? AND e.client_type='web'
          AND e.agent_host=? AND e.endpoint_key=? AND e.conversation_ref=?
          AND q.dedupe_key=? AND a.dedupe_key=? AND q.sequence<a.sequence
          AND q.role='user' AND a.role='assistant' AND q.task_id IS NULL AND a.task_id IS NULL
          AND q.entry_type='chat_message' AND a.entry_type='chat_message'
    """, (d["origin_endpoint_id"], d["user_subject"], d["account_id"], d["agent_host"], d["host_binding_ref"],
          d["conversation_ref"], "message:" + d["message_key"], "message:workspace:assistant:" + key)).fetchone()
    if not pair or pair["answer"] not in (FOUND_REPLY, NOT_FOUND_REPLY):
        return False
    target = request(pair["question"])
    if not target or (target[1] is not None and pair["answer"] != FOUND_REPLY):
        return False
    if (pair["question_data"] != '{"attachments":[]}' or pair["answer_data"] != '{}'
            or d["payload_hash"] != _host_dispatch_payload_hash(pair["question"], [])):
        return False

    # Any claim, send, acceptance, retry or extra event disqualifies a local response.
    events = db.execute("""SELECT event_name, payload_json, created_at FROM agent_host_dispatch_events
                           WHERE dispatch_id=? ORDER BY rowid LIMIT 3""", (d["dispatch_id"],)).fetchall()
    if len(events) != 2:
        return False
    queued, finished = events
    try:
        return (queued["event_name"] == "host_dispatch_created" and queued["created_at"] == d["created_at"]
                and json.loads(queued["payload_json"]) == {"type": "progress", "runId": key, "kind": "system",
                                                          "phase": "queued", "label": "请求已保存，正在连接智能体"}
                and finished["event_name"] == "host_dispatch_completed" and finished["created_at"] == d["finished_at"]
                and json.loads(finished["payload_json"]) == {"type": "chat", "runId": key, "state": "final",
                                                            "text": pair["answer"]})
    except (ValueError, TypeError):
        return False
