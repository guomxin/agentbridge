"""Read-only aggregate diagnostics for the durable Workspace mirror ledgers."""

from collections import defaultdict
from datetime import datetime, timedelta, timezone
import json
import re

from .runtime_governance import _percentile
from .telegram_delivery_diagnostics import telegram_legacy_message


# Take a bounded tail *before* joining the timelines. There is no global date
# index on these ledgers. Never match a reply by proximity or current pairing.
_TAIL_LIMIT = 2048
_WORKSPACE = """
    WITH recent AS (
        SELECT dispatch_id, user_subject, agent_host, origin_endpoint_id, message_key, accepted_run_id,
               state, last_error_code
        FROM agent_host_dispatches ORDER BY rowid DESC LIMIT ?
    ), runs AS (
        SELECT *, count(*) OVER (PARTITION BY user_subject, origin_endpoint_id, accepted_run_id) AS matches
        FROM recent
    )
    SELECT d.agent_host AS host, q.created_at AS question, r.created_at AS reply, d.state, d.last_error_code,
           count(m.delivery_id) AS parts,
           CASE WHEN count(m.delivery_id) = min(m.part_count) AND min(m.part_count) = max(m.part_count)
                  AND min(m.part_index) = 1 AND max(m.part_index) = count(m.delivery_id)
                  AND min(m.state = 'sent' AND m.outcome IS 'sent' AND typeof(m.receipt) = 'integer'
                          AND m.receipt BETWEEN 1 AND 9007199254740991
                          AND julianday(m.due) IS NOT NULL AND m.due >= r.created_at)
                THEN max(m.due) END AS receipt
    FROM runs d
    JOIN user_timeline q ON q.user_subject = d.user_subject AND q.source_endpoint_id = d.origin_endpoint_id
        AND q.dedupe_key = 'message:' || d.message_key AND q.role = 'user'
    LEFT JOIN user_timeline r ON d.matches = 1 AND d.accepted_run_id <> ''
        AND r.user_subject = d.user_subject AND r.source_endpoint_id = d.origin_endpoint_id
        AND r.dedupe_key = 'message:workspace:assistant:' || d.accepted_run_id AND r.role = 'assistant'
    LEFT JOIN workspace_query_destinations p ON p.question_id = q.entry_id AND p.subject = q.user_subject
        AND p.source = q.source_endpoint_id AND p.host = d.agent_host AND p.selection = 'paired'
    LEFT JOIN workspace_text_deliveries m ON m.question_id = p.question_id AND m.entry_id = r.entry_id
        AND m.kind = 'assistant' AND m.request_id = d.dispatch_id
    GROUP BY d.dispatch_id
"""

def _openclaw_source(scope_json, role, message_key):
    """Pair native replies with an actual user key in the same bot namespace.

    The user's final key segment is its original id. For an assistant it is
    the outgoing receipt, never the incoming id. Only a pinned original
    supplied separately by the native sender allows these two to be paired.
    """
    if not isinstance(message_key, str) or role not in ("user", "assistant"):
        return None
    key = re.fullmatch(r"telegram:v2:([0-9a-f]{64}):(user|assistant):([1-9][0-9]{0,15})", message_key)
    if not key or key[2] != role or int(key[3]) >= 2**53:
        return None
    try:
        scope = json.loads(scope_json)
    except (ValueError, TypeError, RecursionError):
        return None
    if not isinstance(scope, list) or len(scope) != 12 or scope[10:] != [None, None]:
        return None
    original = scope[9]
    if role == "user" and original is None:
        original = int(key[3])
    if (type(original) is not int or not 0 < original < 2**53
            or (role == "user") != (original == int(key[3]))):
        return None
    return json.dumps([scope[:9], key[1], original], separators=(",", ":"))


# A source must match both the complete frozen identity and the incoming id.
# Unscoped, ambiguous and pre-upgrade answers remain unmeasured.
_TELEGRAM = """
    WITH recent AS (
        SELECT subject, message_key, entry_id, endpoint_id, authority, role, scope_json
        FROM telegram_history_receipts ORDER BY rowid DESC LIMIT ?
    ), entries AS (
        SELECT e.agent_host AS host, r.subject, r.endpoint_id, r.authority, r.role, r.entry_id, t.created_at,
               CASE WHEN json_valid(r.scope_json) THEN
                   CASE WHEN json_array_length(r.scope_json) = 12
                          AND json_extract(r.scope_json, '$[0]') = r.subject
                          AND json_extract(r.scope_json, '$[1]') = e.agent_host
                        THEN CASE
                          WHEN e.agent_host = 'openclaw' AND length(r.authority)=64
                                AND r.authority NOT GLOB '*[^0-9a-f]*'
                            THEN telegram_openclaw_source(r.scope_json, r.role, r.message_key)
                          WHEN e.agent_host IN ('nanobot', 'pi')
                            AND json_type(r.scope_json, '$[9]') = 'integer'
                            AND json_extract(r.scope_json, '$[9]') BETWEEN 1 AND 9007199254740991
                            AND (json_extract(r.scope_json, '$[11]') = r.authority
                              OR (length(r.authority)=64 AND r.authority NOT GLOB '*[^0-9a-f]*'
                                AND telegram_legacy_message(e.agent_host,r.scope_json,r.endpoint_id,r.role,r.message_key)))
                            THEN r.scope_json
                        END END
               END AS source
        FROM recent r
        JOIN client_endpoints e ON e.endpoint_id = r.endpoint_id AND e.user_subject = r.subject
            AND e.client_type = 'telegram'
        JOIN user_timeline t ON t.entry_id = r.entry_id AND t.user_subject = r.subject
            AND t.source_endpoint_id = r.endpoint_id AND t.role = r.role
            AND t.dedupe_key = 'message:' || r.message_key
    )
    SELECT host, min(CASE WHEN role = 'user' THEN created_at END) AS question,
           sum(role = 'user') AS questions,
           min(CASE WHEN host='openclaw' AND role='assistant' AND source IS NULL
                    THEN created_at END) AS unlinked_at,
           CASE WHEN sum(role = 'assistant') = 1 AND sum(role = 'user') = 1
                THEN min(CASE WHEN role = 'assistant' THEN created_at END) END AS reply
    FROM entries GROUP BY host, subject, endpoint_id, authority, coalesce(source, entry_id)
    HAVING sum(role = 'user') > 0 OR unlinked_at IS NOT NULL
"""

# Quick OA queries bypass model dispatch. Include queue and login wait, ending
# at central task completion, not at an inferred UI render or Telegram send.
_QUICK_QUERY = """
    WITH recent AS (SELECT rowid AS id FROM agent_tasks ORDER BY rowid DESC LIMIT ?)
    SELECT t.agent_host AS host, t.created_at AS requested,
           CASE WHEN e.client_type='telegram' THEN 'telegram' ELSE 'workspace' END AS entry,
           CASE WHEN t.status='succeeded' AND o.status='succeeded'
                  AND o.capability_name='oa.workflow.pending.list' THEN t.finished_at END AS completed
    FROM recent JOIN agent_tasks t ON t.rowid=recent.id
    JOIN client_endpoints e ON e.endpoint_id=t.origin_endpoint_id AND e.user_subject=t.user_subject
        AND e.agent_host=t.agent_host AND e.client_type IN ('web','webchat','telegram')
    LEFT JOIN task_operations l ON l.task_id=t.task_id AND l.user_subject=t.user_subject
        AND l.operation_id=t.current_operation_id
    LEFT JOIN operations o ON o.operation_id=l.operation_id AND o.user_subject=t.user_subject
    WHERE CASE WHEN json_valid(t.summary_json) THEN
        (t.host_task_key GLOB 'quick-query:*' AND json_extract(t.summary_json,'$.command.kind') = 'oa_pending_query')
        OR (t.agent_host='openclaw' AND e.client_type='telegram'
            AND t.host_task_key GLOB '*|telegram-pending:*'
            AND json_type(t.summary_json,'$.telegramPendingQuery') = 'true')
        END
"""


# A task can ask for credentials first. Only count the first linked business
# input or authorization card. This does not assert delivery or rendering.
_CARDS = """
    WITH recent AS (SELECT rowid AS id FROM agent_tasks ORDER BY rowid DESC LIMIT ?)
    SELECT t.agent_host AS host, t.created_at AS requested,
           CASE WHEN e.client_type='telegram' THEN 'telegram' ELSE 'workspace' END AS entry,
           min(l.linked_at) AS ready
    FROM recent JOIN agent_tasks t ON t.rowid=recent.id
    JOIN client_endpoints e ON e.endpoint_id=t.origin_endpoint_id AND e.user_subject=t.user_subject
        AND e.agent_host=t.agent_host AND e.client_type IN ('web','webchat','telegram')
    JOIN task_interactions l ON l.task_id=t.task_id AND l.user_subject=t.user_subject
    JOIN interactions i ON i.interaction_id=l.interaction_id AND i.user_subject=l.user_subject
        AND i.interaction_type IN ('business_input','execution_authorization')
    GROUP BY t.task_id
"""

_RESULT_RECEIPTS = """
    WITH recent AS (SELECT * FROM workspace_query_deliveries ORDER BY rowid DESC LIMIT ?)
    SELECT t.agent_host AS host, d.source_finished AS completed,
           CASE WHEN d.state='sent' AND d.outcome='sent' AND typeof(d.receipt)='integer'
                     AND d.receipt BETWEEN 1 AND 9007199254740991 THEN d.due END AS receipt
    FROM recent d JOIN agent_tasks t ON t.task_id=d.task_id
    JOIN workspace_query_destinations p ON p.question_id=d.question_id AND p.subject=t.user_subject
        AND p.source=t.origin_endpoint_id AND p.host=t.agent_host AND p.selection='paired'
"""


def _timestamp(value):
    try:
        stamp = datetime.fromisoformat(value)
    except (TypeError, ValueError):
        return None
    return stamp if stamp.tzinfo is not None else None


def message_latency(db, now=None):
    """Summarize central wall time only. No text, endpoints or receipt ids leave SQLite."""
    now = now or datetime.now(timezone.utc)
    start = now - timedelta(hours=24)
    groups = defaultdict(list)
    unlinked = 0
    outcomes = defaultdict(lambda: {"terminal": 0, "timeout": 0, "unknown": 0})
    opened = {"attempts": 0, "succeeded": 0}

    def measure(host, entry, stage, first, last, count=1):
        if host not in {"openclaw", "nanobot", "pi"} or first is None or not start <= first <= now:
            return
        measured = round((last - first).total_seconds() * 1000) if last and first <= last <= now else None
        groups[host, entry, stage].extend([measured] * count)

    tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    if {"agent_host_dispatches", "user_timeline", "workspace_text_deliveries",
            "workspace_query_destinations"} <= tables and any(
            row[1] == "selection" for row in db.execute("PRAGMA table_info(workspace_query_destinations)")):
        for row in db.execute(_WORKSPACE, (_TAIL_LIMIT,)):
            reply = _timestamp(row["reply"])
            question = _timestamp(row["question"])
            measure(row["host"], "workspace", "reply", question, reply)
            if (question and start <= question <= now and row["host"] in {"openclaw", "pi", "nanobot"}
                    and row["state"] in {"completed", "failed", "expired", "failed_before_accept",
                                         "acceptance_unknown", "result_unknown", "stopped", "canceled"}):
                summary = outcomes[row["host"]]
                summary["terminal"] += 1
                summary["unknown"] += int(row["state"] in {"acceptance_unknown", "result_unknown"})
                summary["timeout"] += int(row["last_error_code"] in {
                    "HOST_QUEUE_TIMEOUT", "HOST_ACCEPT_TIMEOUT", "HOST_RUN_RESULT_TIMEOUT", "GATEWAY_TIMEOUT",
                    "GATEWAY_RUN_TIMEOUT_ABORTED", "GATEWAY_RUN_TIMEOUT_ABORT_UNCONFIRMED"})
            # For a confirmed 'sent' outcome settle() stores central receipt
            # time in due. In every other state it can be a future deadline.
            if row["parts"]:
                measure(row["host"], "workspace", "telegram_receipt", reply, _timestamp(row["receipt"]))
    if {"telegram_history_receipts", "user_timeline", "client_endpoints"} <= tables and any(
            row[1] == "scope_json" for row in db.execute("PRAGMA table_info(telegram_history_receipts)")):
        db.create_function("telegram_openclaw_source", 3, _openclaw_source, deterministic=True)
        db.create_function("telegram_legacy_message", 5, telegram_legacy_message, deterministic=True)
        for row in db.execute(_TELEGRAM, (_TAIL_LIMIT,)):
            stamp = _timestamp(row["unlinked_at"])
            if stamp and start <= stamp <= now:
                unlinked += 1
            if not row["questions"]:
                continue
            measure(row["host"], "telegram", "reply", _timestamp(row["question"]),
                    _timestamp(row["reply"]), row["questions"])
    if {"agent_tasks", "client_endpoints", "task_operations", "operations"} <= tables:
        for row in db.execute(_QUICK_QUERY, (_TAIL_LIMIT,)):
            measure(row["host"], row["entry"], "quick_query", _timestamp(row["requested"]),
                    _timestamp(row["completed"]))
    if {"agent_tasks", "client_endpoints", "task_interactions", "interactions"} <= tables:
        for row in db.execute(_CARDS, (_TAIL_LIMIT,)):
            measure(row["host"], row["entry"], "first_card", _timestamp(row["requested"]), _timestamp(row["ready"]))
    if {"agent_tasks", "workspace_query_deliveries", "workspace_query_destinations"} <= tables and any(
            row[1] == "selection" for row in db.execute("PRAGMA table_info(workspace_query_destinations)")):
        for row in db.execute(_RESULT_RECEIPTS, (_TAIL_LIMIT,)):
            measure(row["host"], "workspace", "result_receipt", _timestamp(row["completed"]), _timestamp(row["receipt"]))
    if "runtime_spans" in tables:
        for row in db.execute("""SELECT status, started_at FROM runtime_spans
                WHERE stage='workspace.action.open_original' ORDER BY started_at DESC LIMIT ?""", (_TAIL_LIMIT,)):
            stamp = _timestamp(row["started_at"])
            if stamp and start <= stamp <= now and row["status"] in {"succeeded", "failed"}:
                opened["attempts"] += 1
                opened["succeeded"] += int(row["status"] == "succeeded")

    rows = []
    for (host, entry, stage), samples in sorted(groups.items()):
        values = [value for value in samples if value is not None]
        rows.append({"host": host, "entry": entry, "stage": stage, "sample_count": len(values),
                     "unmeasured_count": len(samples) - len(values),
                     "p50_ms": _percentile(values, 0.50) if values else None,
                     "p95_ms": _percentile(values, 0.95) if values else None})
    return {"window_hours": 24, "tail_limit": _TAIL_LIMIT, "rows": rows,
            "dispatches": [{"host": host, **counts} for host, counts in sorted(outcomes.items())],
            "openclaw_unlinked_replies": unlinked, "opened": opened}


def snapshot(db, subject, now):
    tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    if "workspace_query_destinations" not in tables:
        return {"available": False}
    if "selection" not in {row[1] for row in db.execute("PRAGMA table_info(workspace_query_destinations)")}:
        return {"available": False, "reason": "legacy_destination_schema"}
    admissions = [dict(row) for row in db.execute("""SELECT host,selection,COUNT(*) AS count
        FROM workspace_query_destinations WHERE subject=? GROUP BY host,selection ORDER BY host,selection""", (subject,))]
    ledgers = {}
    for mode, table in (("workspace_text_v2", "workspace_text_deliveries"),
                        ("workspace_query_v2", "workspace_query_deliveries")):
        if table not in tables:
            ledgers[mode] = {"available": False}
            continue
        rows = db.execute(f"""SELECT p.host,d.state,COUNT(*) AS count,
            SUM(CASE WHEN d.state='sent' AND typeof(d.receipt)='integer' AND d.receipt>0
                AND d.receipt<9007199254740992 THEN 1 ELSE 0 END) AS confirmed_receipts,
            SUM(CASE WHEN d.state='sending' AND d.due<=? THEN 1 ELSE 0 END) AS overdue_sending,
            MIN(CASE WHEN d.state IN ('pending','leased','retry_wait','sending','unknown','blocked')
                THEN d.due ELSE NULL END) AS oldest_outstanding_due_at
            FROM {table} d JOIN workspace_query_destinations p USING(question_id)
            WHERE p.subject=? GROUP BY p.host,d.state ORDER BY p.host,d.state""", (now,subject)).fetchall()
        ledgers[mode] = {"available": True, "states": [dict(row) for row in rows]}
        if mode == "workspace_query_v2" and "card_reason" in {
            col[1] for col in db.execute("PRAGMA table_info(workspace_query_deliveries)")
        }:
            card_rows = db.execute("""SELECT p.host, d.state, d.card_issued,
                COALESCE(d.card_reason, 'unobserved') AS card_reason, COUNT(*) AS count
                FROM workspace_query_deliveries d JOIN workspace_query_destinations p USING(question_id)
                WHERE p.subject=? GROUP BY p.host, d.state, d.card_issued, COALESCE(d.card_reason, 'unobserved')
                ORDER BY p.host, d.state, d.card_issued, card_reason""", (subject,)).fetchall()
            ledgers[mode]["card_issuance"] = [dict(row) for row in card_rows]
    decisions_available = "workspace_text_projection_decisions" in tables
    decisions = []
    unclassified = None
    if decisions_available:
        decisions = [dict(row) for row in db.execute("""SELECT p.host,d.kind,d.decision,COUNT(*) AS count
            FROM workspace_text_projection_decisions d JOIN workspace_query_destinations p USING(question_id)
            WHERE p.subject=? GROUP BY p.host,d.kind,d.decision ORDER BY p.host,d.kind,d.decision""", (subject,))]
        unclassified = db.execute("""SELECT COUNT(*) FROM workspace_query_destinations p WHERE p.subject=?
            AND p.selection='paired' AND NOT EXISTS (SELECT 1 FROM workspace_text_projection_decisions d
                WHERE d.question_id=p.question_id AND d.entry_id=p.question_id)""", (subject,)).fetchone()[0]
    return {"available": True, "admissions": admissions, "ledgers": ledgers,
        "text_projection": {"available": decisions_available, "decisions": decisions,
            # Existing rows before this diagnostic was installed stay unclassified.
            # This is missing observation, never evidence of sending or failure.
            "paired_questions_without_decision": unclassified}}


def unified_conversation_summary(db, now=None, *, lock_drops=None, client_diagnostics=None):
    """Content-free aggregate observability over unified conversations, context, and delivery.

    Never reads or returns prompt text, answers, titles, filenames, or raw receipts.
    """
    now_dt = now or datetime.now(timezone.utc)
    cutoff_ts = (now_dt - timedelta(hours=24)).timestamp()
    cutoff_iso = (now_dt - timedelta(hours=24)).isoformat()
    tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    result = {
        "window_hours": 24,
        "available": "conversation_turns" in tables,
        "total_turns": 0,
        "by_entry": [],
        "outcomes": {},
        "reasons": {},
        "context": {
            "compacted": 0,
            "input_budget_refused": 0,
            "input_bytes_avg": None,
            "input_bytes_p95": None,
            "memory_hits": 0,
            "memory_skipped": 0,
            "fact_incomplete_conversations": 0,
        },
        "delivery": {
            "complete": 0,
            "partial": 0,
            "failed": 0,
            "unknown": 0,
            "waiting": 0,
        },
        "switches_24h": 0,
        "service_events": {"total": 0, "receipts": 0},
        "target_claims": {"active": 0, "consumed": 0, "dead": 0},
        "lock_drops": lock_drops or {"dropped": {"action": 0, "dispatch": 0, "total": 0}, "last_error": None, "last_at": None},
        "client_diagnostics": client_diagnostics or {"total": 0, "by_event": {}, "recent": []},
        "proposals": {
            "offered": 0,
            "invoked": 0,
            "direct": 0,
            "synthesize": 0,
            "rejected": 0,
            "downgraded_readonly": 0,
            "by_action": {},
        },
    }
    if "conversation_turns" not in tables:
        return result

    has_contexts = "conversation_turn_contexts" in tables
    entry_stats = defaultdict(
        lambda: {"turns": 0, "answered": 0, "stopped": 0, "expired": 0, "retries": 0,
                   "ttft": [], "e2e": [], "queue": [], "exec": []}
    )
    outcomes = defaultdict(int)
    reasons = defaultdict(int)
    input_bytes_samples = []
    recent_tickets_by_subject = defaultdict(set)
    now_ts = now_dt.timestamp()
    ctx_join = "LEFT JOIN conversation_turn_contexts c ON c.turn=t.id" if has_contexts else ""
    ctx_cols = (
        "c.completed AS completed, c.usage AS usage, json_extract(c.options,'$.startedAt') AS started_at, "
        "CASE WHEN json_valid(c.options) AND json_type(c.options,'$.firstTokenAt') IN ('integer','real') "
        "THEN json_extract(c.options,'$.firstTokenAt') END AS first_token_at, "
        "json_extract(c.options,'$.decision') AS decision, "
        "json_extract(c.options,'$.proposalsOffered') AS proposals_offered, "
        "json_extract(c.options,'$.proposal') AS proposal_meta"
        if has_contexts
        else "NULL AS completed, NULL AS usage, NULL AS started_at, NULL AS first_token_at, NULL AS decision, NULL AS proposals_offered, NULL AS proposal_meta"
    )
    rows = db.execute(
        f"""SELECT t.id, t.ticket, t.subject, t.host, t.channel, t.state, t.attempt, t.created, t.deadline, {ctx_cols}
            FROM conversation_turns t {ctx_join}
            WHERE t.created >= ?
            ORDER BY t.created DESC LIMIT ?""",
        (cutoff_ts, _TAIL_LIMIT),
    ).fetchall()
    result["total_turns"] = len(rows)
    for row in rows:
        recent_tickets_by_subject[row["subject"]].add(row["ticket"])
        key = (row["host"], row["channel"])
        stat = entry_stats[key]
        stat["turns"] += 1
        state = row["state"]
        if state in ("queued", "running") and row["deadline"] is not None and row["deadline"] <= now_ts:
            state = "expired"
        if state == "answered":
            stat["answered"] += 1
        elif state == "stopped":
            stat["stopped"] += 1
        elif state == "expired":
            stat["expired"] += 1
        proposal_meta = None
        if row["proposals_offered"]:
            result["proposals"]["offered"] += 1
        if row["proposal_meta"]:
            try:
                proposal_meta = json.loads(row["proposal_meta"])
            except (TypeError, ValueError):
                proposal_meta = None
            if isinstance(proposal_meta, dict):
                result["proposals"]["invoked"] += 1
                pmode = proposal_meta.get("mode")
                if pmode in ("direct", "synthesize", "rejected"):
                    result["proposals"][pmode] += 1
                if proposal_meta.get("downgradedReadOnly"):
                    result["proposals"]["downgraded_readonly"] += 1
                paction = proposal_meta.get("effectiveAction") or proposal_meta.get("action")
                if isinstance(paction, str) and paction:
                    by_action = result["proposals"]["by_action"]
                    by_action[paction] = by_action.get(paction, 0) + 1
        attempts = int(row["attempt"] or 0)
        expected_attempts = 2 if (isinstance(proposal_meta, dict) and proposal_meta.get("mode") == "synthesize") else 1
        stat["retries"] += max(0, attempts - expected_attempts)
        created = row["created"]
        started_at = row["started_at"]
        completed = row["completed"]
        first_token_at = row["first_token_at"]
        if (
            isinstance(created, (int, float))
            and isinstance(first_token_at, (int, float))
            and not isinstance(first_token_at, bool)
            and first_token_at >= created
            and (completed is None or (isinstance(completed, (int, float)) and first_token_at <= completed))
        ):
            stat["ttft"].append(round((first_token_at - created) * 1000))
        if isinstance(created, (int, float)) and isinstance(completed, (int, float)) and completed >= created:
            stat["e2e"].append(round((completed - created) * 1000))
        if isinstance(created, (int, float)) and isinstance(started_at, (int, float)) and started_at >= created:
            stat["queue"].append(round((started_at - created) * 1000))
        if isinstance(started_at, (int, float)) and isinstance(completed, (int, float)) and completed >= started_at:
            stat["exec"].append(round((completed - started_at) * 1000))
        if row["decision"]:
            try:
                dec = json.loads(row["decision"])
            except (TypeError, ValueError):
                dec = {}
            outcome = dec.get("outcome") or "unknown"
            reason = dec.get("reason") or "unknown"
            outcomes[str(outcome)] += 1
            reasons[str(reason)] += 1
            if reason == "input_budget":
                result["context"]["input_budget_refused"] += 1
            ib = dec.get("inputBytes")
            if isinstance(ib, int) and not isinstance(ib, bool) and ib >= 0:
                input_bytes_samples.append(ib)
            if dec.get("skipMemory"):
                result["context"]["memory_skipped"] += 1
        if row["usage"]:
            try:
                usage = json.loads(row["usage"])
            except (TypeError, ValueError):
                usage = {}
            if usage.get("compacted"):
                result["context"]["compacted"] += 1
            if usage.get("memoryFields"):
                result["context"]["memory_hits"] += 1
            if usage.get("memorySkipped") and not row["decision"]:
                result["context"]["memory_skipped"] += 1

    for (host, channel), stat in sorted(entry_stats.items()):
        result["by_entry"].append({
            "host": host,
            "channel": channel,
            "turns": stat["turns"],
            "answered": stat["answered"],
            "stopped": stat["stopped"],
            "expired": stat["expired"],
            "retries": stat["retries"],
            "ttft_p50_ms": _percentile(stat["ttft"], 0.50) if stat["ttft"] else None,
            "ttft_p95_ms": _percentile(stat["ttft"], 0.95) if stat["ttft"] else None,
            "ttft_samples": len(stat["ttft"]),
            "e2e_p50_ms": _percentile(stat["e2e"], 0.50) if stat["e2e"] else None,
            "e2e_p95_ms": _percentile(stat["e2e"], 0.95) if stat["e2e"] else None,
            "queue_p95_ms": _percentile(stat["queue"], 0.95) if stat["queue"] else None,
            "exec_p95_ms": _percentile(stat["exec"], 0.95) if stat["exec"] else None,
        })
    result["outcomes"] = dict(sorted(outcomes.items()))
    result["reasons"] = dict(sorted(reasons.items()))
    if input_bytes_samples:
        result["context"]["input_bytes_avg"] = round(sum(input_bytes_samples) / len(input_bytes_samples))
        result["context"]["input_bytes_p95"] = _percentile(input_bytes_samples, 0.95)

    if {"conversation_quality", "conversation_presentations"} & tables or (
        {"conversation_presentations", "conversation_decisions", "conversation_turn_contexts"} <= tables
    ):
        from . import conversation_quality as quality
        try:
            quality_rows = []
            for subject, tickets in sorted(recent_tickets_by_subject.items()):
                if not tickets:
                    continue
                after_ticket = max(0, min(tickets) - 1)
                for ev in quality.events(db, subject, after=after_ticket, limit=_TAIL_LIMIT, as_of=now_ts):
                    if ev.get("ticket") not in tickets:
                        continue
                    quality_rows.append(ev)
                    deliv = ev.get("delivery")
                    if deliv in result["delivery"]:
                        result["delivery"][deliv] += 1
            if quality_rows:
                result["quality_groups"] = len(quality.measure(quality_rows))
        except Exception:
            # Keep summary resilient against minimal fixture schemas.
            pass

    if "conversation_fact_progress" in tables:
        if "conversation_directory" in tables:
            result["context"]["fact_incomplete_conversations"] = db.execute(
                """SELECT count(*) FROM conversation_fact_progress p
                   LEFT JOIN conversation_directory d ON d.conversation=p.conversation
                   WHERE p.incomplete > 0 AND COALESCE(d.archived, 0) = 0"""
            ).fetchone()[0]
        else:
            result["context"]["fact_incomplete_conversations"] = db.execute(
                "SELECT count(*) FROM conversation_fact_progress WHERE incomplete > 0"
            ).fetchone()[0]

    if "conversation_switches" in tables:
        result["switches_24h"] = db.execute(
            "SELECT count(*) FROM conversation_switches WHERE created >= ?",
            (cutoff_ts,),
        ).fetchone()[0]

    if "service_events" in tables:
        result["service_events"]["total"] = db.execute(
            "SELECT count(*) FROM service_events WHERE published >= ?",
            (cutoff_iso,),
        ).fetchone()[0]
    if "service_delivery_receipts" in tables:
        result["service_events"]["receipts"] = db.execute(
            "SELECT count(*) FROM service_delivery_receipts WHERE recorded >= ?",
            (cutoff_ts,),
        ).fetchone()[0]

    if "business_target_claims" in tables:
        result["target_claims"]["consumed"] = db.execute(
            "SELECT count(*) FROM business_target_claims WHERE consumed IS NOT NULL"
        ).fetchone()[0]
        if "agent_tasks" in tables:
            result["target_claims"]["dead"] = db.execute(
                """SELECT count(*) FROM business_target_claims c
                   JOIN agent_tasks t ON t.task_id=c.owner
                   WHERE c.consumed IS NULL AND t.status IN ('expired','canceled','failed')"""
            ).fetchone()[0]
            result["target_claims"]["active"] = db.execute(
                """SELECT count(*) FROM business_target_claims c
                   LEFT JOIN agent_tasks t ON t.task_id=c.owner
                   WHERE c.consumed IS NULL AND COALESCE(t.status,'active') NOT IN ('expired','canceled','failed')"""
            ).fetchone()[0]
        else:
            result["target_claims"]["active"] = db.execute(
                "SELECT count(*) FROM business_target_claims WHERE consumed IS NULL"
            ).fetchone()[0]
    return result
