"""Minimal observations. A load, a page read and a terminal task are different events."""
from datetime import date
import json

READS = {"database.logs.query", "database.logs.content_analyze", "database.comments.analyze"}
HOSTS = {"openclaw", "nanobot", "pi"}


def page_receipt(capability, arguments, result):
    """Describe the last authoritative page only. Never join moving snapshots."""
    if capability not in READS or not isinstance(result, dict) or result.get('coverage') != 'page':
        return None
    count, total = result.get('returned'), result.get('total_matching')
    if (type(count) is not int or type(total) is not int or not 0 <= count <= total
            or not isinstance(result.get('rows'), list) or len(result['rows']) != count):
        return None
    full = (count == total and result.get('has_more') is False and not result.get('truncated')
            and not result.get('next_cursor') and not arguments.get('after') and not arguments.get('text_offset')
            and result.get('content_complete') is True)
    page = {'capability': capability, 'returned': count, 'matching': total,
            'coverage': ('complete' if total else 'empty') if full else 'partial'}
    for key in ('start_date', 'end_date_exclusive'):
        try:
            page[key] = date.fromisoformat(arguments[key]).isoformat()
        except (ValueError, TypeError, KeyError):
            pass
    return page


def record_page(store, owner, binding_id, capability, arguments, result):
    page = page_receipt(capability, arguments, result)
    if not page:
        return
    with store._connect() as db:
        db.execute("""UPDATE skill_load_events SET payload_json=json_set(payload_json,
                    '$.last_read',json(?)) WHERE user_subject=? AND dedupe_key=?
                    AND json_extract(payload_json,'$.status')='succeeded'
                    AND EXISTS (SELECT 1 FROM skill_bindings WHERE binding_id=dedupe_key
                        AND user_subject=skill_load_events.user_subject AND revoked=0)""",
                   (json.dumps(page), owner, binding_id))


def record_round(store, owner, binding_id, summary):
    """One terminal result per immutable load, even if a later page failed."""
    if summary["capability"] not in READS:
        raise ValueError("invalid read")
    with store._connect() as db:
        db.execute("""UPDATE skill_load_events SET payload_json=json_set(payload_json,
                     '$.read_summary',json(?)) WHERE user_subject=? AND dedupe_key=?
                     AND json_extract(payload_json,'$.status')='succeeded'
                     AND json_type(payload_json,'$.read_summary') IS NULL
                     AND EXISTS (SELECT 1 FROM skill_bindings WHERE binding_id=dedupe_key
                         AND user_subject=skill_load_events.user_subject)""",
                   (json.dumps(summary), owner, binding_id))


def _reads(coverage, page):
    # A page-only receipt cannot determine the coverage of the entire round.
    return dict(completed_reads=int(coverage == "complete"),
                empty_reads=int(coverage == "empty"),
                partial_reads=int(coverage is not None and coverage not in ("complete", "empty")),
                page_only_reads=int(coverage is None and page is not None))


def directory_usage(db, owner, catalog):
    """The last 50 loads projected onto currently usable modes. No legacy message or event details."""
    active = {(i["id"], i["version"], name): profile
              for i in catalog["items"] for name, profile in i["profiles"].items()}
    result = []
    for row in db.execute("""
        WITH recent AS (
            SELECT * FROM skill_load_events WHERE user_subject=? ORDER BY created_at DESC, rowid DESC LIMIT 50
        )
        SELECT e.created_at, b.skill_id, b.version, b.profile,
               json_extract(b.settings_json,'$.source_id') AS source,
               json_extract(e.payload_json,'$.read_summary.coverage') AS coverage,
               json_extract(e.payload_json,'$.last_read.coverage') AS page,
               (SELECT count(*) FROM skill_task_bindings s
                 JOIN agent_tasks t ON t.task_id=s.task_id AND t.user_subject=s.user_subject
                 JOIN conversation_business_tasks c ON c.task_id=t.task_id AND c.subject=t.user_subject
                 WHERE s.binding_id=b.binding_id AND s.user_subject=b.user_subject AND c.binding=b.binding_id
                   AND c.kind IN ('single','batch','fill') AND t.status='succeeded') AS finished
        FROM recent e JOIN skill_bindings b ON e.dedupe_key=b.binding_id AND e.user_subject=b.user_subject
        WHERE b.revoked=0 AND json_extract(e.payload_json,'$.status')='succeeded'
          AND json_extract(e.payload_json,'$.skill_id')=b.skill_id
          AND json_extract(e.payload_json,'$.profile')=b.profile
          AND json_extract(e.payload_json,'$.version')=b.version
        ORDER BY e.created_at DESC""", (owner,)):
        profile = active.get((row["skill_id"], row["version"], row["profile"]))
        if not profile or (row["source"] and row["source"] not in profile["sources"]):
            continue
        result.append(dict(skill_id=row["skill_id"], status="succeeded", created_at=row["created_at"],
                           **_reads(row["coverage"], row["page"]),
                           finished_tasks=row["finished"]))
    return result


def _turn_channels(tables):
    """Only unambiguous, still-retained proofs. Never infer an entry from a host alone."""
    if not {"conversation_decisions", "conversation_turns", "conversations"} <= tables:
        return "SELECT NULL AS event, NULL AS channel, NULL AS turn WHERE 0"
    return """
        SELECT r.event, min(t.channel) AS channel, min(t.id) AS turn
          FROM conversation_decisions d
          JOIN conversation_turns t ON t.id=d.turn
          JOIN conversations v ON v.id=t.conversation AND v.subject=t.subject AND v.epoch=t.epoch
          JOIN recent r ON r.user_subject=t.subject AND r.dedupe_key=json_extract(d.proof,'$.binding_id')
          JOIN skill_bindings b ON b.user_subject=r.user_subject AND b.binding_id=r.dedupe_key AND b.revoked=0
         WHERE json_extract(d.proof,'$.turn_id')=t.id
           AND json_extract(d.proof,'$.version')=b.version
           AND json_extract(d.proof,'$.profile')=b.profile
           AND json_extract(r.payload_json,'$.agent_host')=t.host
         GROUP BY r.event HAVING count(*)=1"""


def observed_usage(db, owner, *, limit=1000):
    """Bounded sample, no raw rejected skill labels, prompts or subject identifiers."""
    from .task_expiry import admin_stage
    from .conversation_presentation import origin_status

    tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    receipts = {"conversation_renderings", "conversation_delivery_groups",
                "conversation_turn_contexts", "conversation_presentations"} <= tables
    scope, params = ('WHERE e.user_subject=?', (owner,)) if owner is not None else ('', ())
    rows = db.execute(f"""WITH recent AS (
          SELECT e.rowid AS event,e.user_subject,e.dedupe_key,e.payload_json,e.created_at
          FROM skill_load_events e {scope} ORDER BY e.rowid DESC LIMIT ?),
        entries AS ({_turn_channels(tables)})
        SELECT r.event,r.created_at,r.payload_json,b.skill_id,b.version,b.profile,t.task_id,entries.turn,
          t.agent_host,{admin_stage(db, split_created=True)} AS status, coalesce(c.client_type, entries.channel) AS client_type,
          round((julianday(t.finished_at)-julianday(t.created_at))*86400000) AS elapsed
        FROM recent r LEFT JOIN entries USING(event) LEFT JOIN skill_bindings b ON b.binding_id=r.dedupe_key AND b.user_subject=r.user_subject
        LEFT JOIN skill_task_bindings s ON s.binding_id=b.binding_id AND s.user_subject=b.user_subject
        LEFT JOIN agent_tasks t ON t.task_id=s.task_id AND t.user_subject=s.user_subject
        LEFT JOIN client_endpoints c ON c.endpoint_id=t.origin_endpoint_id AND c.user_subject=t.user_subject
          AND c.agent_host=t.agent_host ORDER BY r.event DESC""", (*params, limit + 1))
    events, groups = set(), {}
    timestamps, tasks, delivered = [], set(), set()
    for row in rows:
        is_new = row['event'] not in events
        events.add(row['event'])
        if len(events) > limit:
            break
        if is_new:
            timestamps.append(row['created_at'])
            if receipts and row['turn'] and origin_status(db, row['turn']) == 'complete':
                delivered.add(row['event'])
        payload = json.loads(row['payload_json'])
        host = row['agent_host'] or payload.get('agent_host')
        channel = {'web': 'workspace', 'webchat': 'workspace', 'telegram': 'telegram'}.get(row['client_type'], 'unknown')
        key = (row['skill_id'] or 'unknown', row['version'] or 'unknown', row['profile'] or 'unknown',
               host if host in HOSTS else 'unknown', channel)
        group = groups.setdefault(key, dict(zip(('skill_id', 'version', 'profile', 'host', 'channel'), key),
            loads=0, rejected=0, completed_reads=0, partial_reads=0, empty_reads=0, page_only_reads=0, optional_reads=0, tasks=0,
            waiting=0, succeeded=0, failed=0, expired=0, unknown=0, other=0, elapsed_ms=0, timed_tasks=0,
            input_expired=0, created_only=0, other_expired=0, presented=0, seen=set()))
        if row['event'] not in group['seen']:
            group['seen'].add(row['event'])
            group['loads'] += 1
            group['presented'] += int(row['event'] in delivered)
            group['rejected'] += int(payload.get('status') == 'rejected')
            counts = _reads((payload.get('read_summary') or {}).get('coverage'),
                            (payload.get('last_read') or {}).get('coverage'))
            for key, value in counts.items():
                group[key] += value
            group['optional_reads'] += len(payload.get('optional_resources_read') or [])
        if row['task_id'] and row['task_id'] not in tasks:
            tasks.add(row['task_id'])
            group['tasks'] += 1
            outcome = {'waiting_user': 'waiting', 'succeeded': 'succeeded', 'failed': 'failed',
                       'expired': 'expired', 'input_expired': 'expired', 'created_only': 'expired',
                       'outcome_unknown': 'unknown'}.get(row['status'], 'other')
            group[outcome] += 1
            if outcome == 'expired':
                group['other_expired' if row['status'] == 'expired' else row['status']] += 1
            if row['status'] != 'created_only' and row['elapsed'] is not None and row['elapsed'] >= 0:
                group['timed_tasks'] += 1
                group['elapsed_ms'] += int(row['elapsed'])
    for group in groups.values():
        del group['seen']
        elapsed = group.pop('elapsed_ms')
        group['mean_elapsed_ms'] = round(elapsed / group['timed_tasks']) if group['timed_tasks'] else None
    return {'loads': min(len(events), limit), 'truncated': len(events) > limit, 'groups': list(groups.values()),
            'first_load': min(timestamps, default=None), 'last_load': max(timestamps, default=None),
            'tasks': len(tasks), 'presented': len(delivered)}


def read_scope_digest(task_id, source_id, user_id, start, end):
    """Bind the owner filter to an opaque random task, without retaining the numeric ID."""
    from hashlib import sha256
    payload = json.dumps(["log-scope-v1", task_id, source_id, str(user_id), start, end], separators=(",", ":"))
    return sha256(payload.encode()).hexdigest()


def task_read_receipt(task_id, capability, source_id, arguments, result):
    """Store only a verifiable page receipt. No SQL arguments, evidence text or keyword."""
    from hashlib import sha256
    if not task_id or capability not in ("database.logs.query", "database.logs.content_analyze"):
        return {}
    page = page_receipt(capability, arguments, result)
    if not page or result.get("source_id") != source_id or result.get("capability") != capability:
        return {}
    owner = arguments.get("user_id")
    start, end = page.pop("start_date", None), page.pop("end_date_exclusive", None)
    if not (owner and start and end and end > start):
        return {}
    # A subset matching a particular keyword, type or project is not evidence
    # of a whole day's coverage. A second page is always partial in isolation.
    presentation = {"page_size", "max_chars", "order", "evidence_format", "include_diagnostics"}
    filters = set(arguments) - presentation - {"user_id", "start_date", "end_date_exclusive"}
    if arguments.get("log_type") == "DAILY":
        filters.discard("log_type")
    consistent = all(isinstance(row, dict) and str(row.get("user_id")) == str(owner)
                     and start <= str(row.get("log_date", ""))[:10] < end for row in result["rows"])
    return {"readPage": {
        **page,
        "taskSha256": sha256(task_id.encode()).hexdigest(),
        "scopeSha256": read_scope_digest(task_id, source_id, owner, start, end),
        "matchedRows": consistent,
        "narrowed": bool(filters),
    }}
