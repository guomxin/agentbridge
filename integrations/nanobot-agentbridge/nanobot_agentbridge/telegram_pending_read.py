"""Correlate a completed OA read with its Telegram answer or result card."""

import hashlib
from pathlib import Path
import sqlite3


def confirmed_operation(data, task_id, subject):
    """A model answer or a successful tool call alone cannot replace a terminal message."""
    observation = data.get("taskObservation")
    operation = data.get("operationId")
    result = data.get("result")
    # The native MCP response carries taskObservation. Subject and capability
    # are pinned by the authenticated origin event, and must agree if repeated.
    expected = {"userSubject": subject, "capability": "oa.workflow.pending.list", "capabilityEffect": "read"}
    if (not isinstance(operation, str) or not operation or not subject or not task_id
            or any(k in data and data[k] != value for k, value in expected.items())
            or data.get("status") != "succeeded" or data.get("interaction") or data.get("nextAction")
            or not isinstance(result, dict) or result.get("collection") != "pending"
            or not isinstance(observation, dict)
            or observation.get("schemaVersion") != "agentbridge.task-observation.v1"
            or observation.get("taskId") != task_id or observation.get("taskStatus") != "succeeded"
            or observation.get("operationIds") != [operation] or observation.get("interactionIds") != []):
        return None
    coverage, items = result.get("coverage"), result.get("items")
    if (not isinstance(coverage, dict) or coverage.get("status") != "complete"
            or coverage.get("hasMore") is not False or not isinstance(items, list)
            or any(obj.get(key) for obj in (data, result, coverage, observation)
                   for key in ("warning", "warnings", "risk", "error", "errorCode", "unknown"))):
        return None
    for count in (result.get("count"), result.get("matched_count"), coverage.get("matchedCount"),
                  result.get("source_count", len(items)), result.get("total") if result.get("total") is not None else len(items)):
        if type(count) is not int or count != len(items):
            return None
    ids = [item.get("affair_id") for item in items if isinstance(item, dict)]
    if len(ids) != len(items) or any(not isinstance(i, str) or not i.strip() for i in ids) or len(set(ids)) != len(ids):
        return None
    return operation


def remember_answer(path, task_id, operation, answer=None):
    # A model answer can never attest to the query. Only the direct-read
    # branch pins a digest here. All other reads require the result card.
    try:
        with sqlite3.connect(path, timeout=0.1) as db:
            db.execute("""CREATE TABLE IF NOT EXISTS telegram_pending_answers(
                task_id TEXT PRIMARY KEY, operation TEXT NOT NULL, digest TEXT)""")
            db.execute("""INSERT INTO telegram_pending_answers VALUES(?,?,?)
                ON CONFLICT(task_id) DO UPDATE SET digest=excluded.digest
                WHERE operation=excluded.operation AND digest IS NULL""",
                (task_id, operation, hashlib.sha256(answer.encode()).hexdigest() if answer else None))
    except sqlite3.Error:
        # Optional evidence must never turn a completed query into a failed turn.
        return


def lookup_answer(directory, run, endpoint, answer):
    path = Path(directory) / "coordinated-runs.sqlite3"
    if not isinstance(answer, str) or not answer or not path.is_file():
        return {}
    try:
        with sqlite3.connect(path, timeout=0.1) as db:
            row = db.execute("""SELECT t.task_id,a.operation,a.digest FROM tasks t
                JOIN telegram_pending_answers a ON t.task_id=a.task_id
                WHERE t.run_id=? AND t.endpoint=?""", (run, endpoint)).fetchone()
    except sqlite3.Error:
        return {}  # Old ledgers and unavailable evidence keep the normal notification.
    digest = hashlib.sha256(answer.encode()).hexdigest()
    if row and row[2] in (None, digest):
        return {"pendingRead": {"taskId": row[0], "operationId": row[1], "digest": digest,
                                "requiresCard": row[2] is None}}
    return {}


def terminal_operation(task, event):
    payload = event.get("payload")
    if (event.get("eventType") == "task.operation.succeeded" and event.get("taskId") == task.get("taskId")
            and task.get("status") == "succeeded" and not task.get("currentInteractionId")
            and task.get("summary") == {} and isinstance(payload, dict)
            and payload.get("capability") == "oa.workflow.pending.list" and payload.get("capabilityEffect") == "read"
            and payload.get("status") == "succeeded" and payload.get("operationId") == task.get("currentOperationId")
            and not payload.get("errorCode")
            and not set(payload) - {"status", "capability", "capabilityEffect", "operationId", "errorCode"}):
        return payload.get("operationId")
    return None


def awaiting_card(pilot, chat, original, event):
    if not event.get("pendingReadOperation") or event.get("status") != "succeeded" or not event.get("taskId"):
        return False
    return pilot.db.execute("""SELECT 1 FROM pi_result_card_requests q
        JOIN telegram_pending_replies r USING(bot,chat,message)
        WHERE q.bot=? AND q.chat=? AND q.message=? AND q.run_id=? AND q.state='pending'
          AND q.attempts<=1 AND q.last_error IS NULL AND r.requires_card=1
          AND r.task_id=? AND r.operation=?""",
        (pilot.bot_id, chat, original, event["runId"], event["taskId"], event["pendingReadOperation"])).fetchone() is not None


def reply_confirmed(pilot, chat, message, digest, event):
    operation = event.get("pendingReadOperation")
    if not operation or event.get("status") != "succeeded" or not event.get("taskId"):
        return False
    delivered = pilot.db.execute("""SELECT r.requires_card FROM messages m
        JOIN telegram_direct_replies d USING(bot,chat,message)
        JOIN telegram_pending_replies r USING(bot,chat,message)
        JOIN telegram_reply_parts p USING(bot,chat,message)
        JOIN telegram_direct_reply_attempts a USING(bot,chat,message,part)
        WHERE m.bot=? AND m.chat=? AND m.message=? AND m.run_id=? AND m.binding_hash=?
          AND d.binding_hash=m.binding_hash AND r.task_id=? AND r.operation=?
          AND m.state='delivered' AND d.state='delivered' AND a.state='delivered'
          AND p.answer_digest=d.digest AND d.digest=r.digest
          AND m.receipt=p.receipt AND m.receipt=a.receipt AND typeof(m.receipt)='integer'
          AND m.receipt BETWEEN 1 AND 9007199254740991""",
        (pilot.bot_id, chat, message, event["runId"], digest, event["taskId"], operation)).fetchone()
    if not delivered or not delivered[0]:
        return bool(delivered)
    return pilot.db.execute("""SELECT 1 FROM pi_result_card_requests q
        JOIN telegram_card_deliveries c USING(bot,chat)
        JOIN telegram_navigation_receipts n USING(bot,chat,receipt)
        WHERE q.bot=? AND q.chat=? AND q.message=? AND q.run_id=? AND q.binding_hash=?
          AND q.state='handled' AND q.source_task=? AND c.dedupe_key='result_view:' || q.source_task
          AND c.delivery IS NULL AND c.state='delivered' AND typeof(c.receipt)='integer'
          AND c.receipt BETWEEN 1 AND 9007199254740991 AND n.digest=q.binding_hash
          AND NOT EXISTS (SELECT 1 FROM telegram_reply_parts p WHERE p.bot=c.bot AND p.chat=c.chat AND p.receipt=c.receipt)
          AND CASE WHEN json_valid(n.target_json) THEN json_extract(n.target_json,'$.kind')='result'
            AND json_extract(n.target_json,'$.id')=q.source_task END""",
        (pilot.bot_id, chat, message, event["runId"], digest, event["taskId"])).fetchone() is not None
