"""Resolve revocable, ordinary text turns for private method authoring."""

from datetime import datetime, timezone
import json

from . import conversation_compaction as compaction, conversation_decisions as decisions, conversation_heads as heads, conversations as conv
from .chat_mirror import public_mirror_text

UNAVAILABLE = "原对话或所选回合已不可用，请回到当前会话重新选择。"
LIMIT = 16000

# Keep the dependency closure, not just the top-level answer, free of tools,
# business results, quoted material, attachments, summaries and memory.
_PLAIN = """
    SELECT t.*, b.generation, c.options, c.usage
      FROM conversation_turns t
      JOIN conversation_turn_bindings b ON b.turn=t.id
      JOIN conversation_turn_contexts c ON c.turn=t.id
      LEFT JOIN conversation_decisions d ON d.turn=t.id
      LEFT JOIN agent_host_dispatches h ON h.dispatch_id=t.dispatch
     WHERE t.subject=? AND t.conversation=? AND t.epoch=? AND t.state='answered'
       AND d.skill IS NULL AND d.reply_hash IS NULL AND d.proof IS NULL
       AND json_valid(c.options) AND json_valid(c.usage)
       AND json_extract(c.options,'$.decision.intent')='ordinary'
       AND json_extract(c.options,'$.decision.outcome')='ordinary'
       AND json_extract(c.options,'$.proposal') IS NULL
       AND (t.channel='telegram' OR (t.channel='web' AND h.state='completed'
            AND h.user_subject=t.subject AND h.instance_id=t.instance
            AND h.origin_endpoint_id=t.endpoint AND h.attachment_refs_json='[]'
            AND h.idempotency_key LIKE 'shared:%'
            AND NOT EXISTS (SELECT 1 FROM user_timeline q WHERE q.user_subject=t.subject
                AND q.dedupe_key='message:' || h.message_key AND json_type(q.payload_json,'$.skillTrial') IS NOT NULL)))
       AND NOT EXISTS (SELECT 1 FROM conversation_dependencies WHERE turn=t.id)
       AND NOT EXISTS (SELECT 1 FROM conversation_provenance WHERE turn=t.id)
       AND NOT EXISTS (SELECT 1 FROM conversation_task_turns WHERE turn=t.id)
       AND NOT EXISTS (SELECT 1 FROM conversation_memory_sources WHERE turn=t.id)
       AND NOT EXISTS (SELECT 1 FROM conversation_documents WHERE turn=t.id)
       AND NOT EXISTS (SELECT 1 FROM conversation_summary_reads WHERE turn=t.id)
       AND NOT EXISTS (SELECT 1 FROM conversation_references WHERE turn=t.id)
       AND NOT EXISTS (SELECT 1 FROM conversation_media_origins WHERE turn=t.id)
       AND NOT EXISTS (SELECT 1 FROM conversation_media_uses WHERE turn=t.id)
"""


def _origins(row):
    opts = json.loads(row["options"])
    meta, usage = opts["decision"], json.loads(row["usage"])
    origins = opts.get("historySources", {})
    # Older ordinary turns with history counts but no exact edges cannot
    # demonstrate that every ancestor still belongs to this authorization.
    if (not isinstance(origins, dict) or not isinstance(usage, dict)
            or type(usage.get("historyPairs")) is not int or usage["historyPairs"] != len(origins)
            or meta.get("materials") != (["history"] if origins else [])
            or usage.get("summarySources") or usage.get("memoryFields")):
        return None
    return origins


def _eligible(db, service, scope, routes, root, cache):
    plain = cache["plain"]
    if root["id"] in plain:
        return bool(plain[root["id"]])
    stack = [root]
    checked = {}
    while stack:
        row = stack.pop()
        tid = row["id"]
        origins = _origins(row)
        if (origins is None or not conv._matches(routes.get(row["endpoint"]), row["generation"])
                or row["endpoint"] not in cache["members"]
                or not all(public_mirror_text(row[k], maximum=LIMIT) for k in ("prompt", "answer"))
                or not decisions.permitted(db, service, row, cache)):
            plain[tid] = None
            return False
        checked[tid] = (row["ticket"], compaction._hash(row))
        for source, digest in origins.items():
            if source not in plain and source not in checked:
                parent = db.execute(_PLAIN + " AND t.id=?", (*scope, source)).fetchone()
                if not parent:
                    plain[source] = None
                    return False
                checked[source] = (parent["ticket"], compaction._hash(parent))
                stack.append(parent)
            prior = checked.get(source) or plain.get(source)
            if not prior or prior[0] >= row["ticket"] or prior[1] != digest:
                plain[tid] = None
                return False
    plain.update(checked)
    return True


def turns(db, service, owner, cid, epoch, instance, *, before=None, limit=None, ids=None, current=False):
    """Check the live membership and producing endpoints in this SQLite snapshot."""
    if not heads.enabled(db, owner):
        raise PermissionError(UNAVAILABLE)
    if current:
        head = heads.cursor(db, owner, "web")
        if head["active"] != cid or head["epoch"] != epoch:
            raise PermissionError(UNAVAILABLE)
    scope = (owner, cid, epoch)
    routes = conv.endpoints(db, owner)
    members = conv.members(db, cid)
    if (not db.execute("""SELECT 1 FROM conversations c JOIN conversation_directory f ON c.id=f.conversation
            WHERE c.subject=? AND c.id=? AND c.epoch=? AND f.archived=0""", scope).fetchone()
            or not heads.access(db, cid, routes)
            or not any(e in members and r["channel"] == "web" and r["instanceId"] == instance
                       for e, r in routes.items())):
        raise PermissionError(UNAVAILABLE)
    query, params = _PLAIN, list(scope)
    if ids is not None:
        query += " AND t.id IN (" + ",".join("?" for _ in ids) + ")"
        params.extend(ids)
    if before is not None:
        query += " AND t.ticket<?"
        params.append(before)
    cache = {"audience": "web", "members": members, "plain": {}}
    result = []
    for row in db.execute(query + " ORDER BY t.ticket DESC", params):
        if not _eligible(db, service, scope, routes, row, cache):
            continue
        result.append(dict(
            turn_id=row["id"], instance_id=row["instance"], channel=row["channel"], host=row["host"],
            created_at=datetime.fromtimestamp(row["created"], timezone.utc).isoformat(),
            sequence=row["ticket"], question=row["prompt"], answer=row["answer"],
        ))
        if limit and len(result) >= limit:
            break
    if ids is not None and len(result) != len(ids):
        raise PermissionError(UNAVAILABLE)
    return result


def reference(db, service, owner, cid, epoch, instance, ids, *, current=False):
    rows = turns(db, service, owner, cid, epoch, instance, ids=ids, current=current)
    rows.reverse()  # Always preserve transcript order, including across pages.
    return {
        "source": "unified", "conversation_id": cid, "epoch": epoch, "instance_id": instance,
        "turns": [{key: row[key] for key in ("turn_id", "instance_id", "channel", "host", "created_at")}
                  for row in rows],
        "digest": conv.digest(rows),
    }, rows


def material(db, service, owner, ref, *, current=False):
    snapshot, rows = reference(db, service, owner, ref["conversation_id"], ref["epoch"], ref["instance_id"],
                               [it["turn_id"] for it in ref["turns"]], current=current)
    if not rows or snapshot != ref:
        raise PermissionError(UNAVAILABLE)
    content = "请根据以下选定对话提炼一个可复用的业务助手。\n\n" + "\n\n".join(
        f"用户：{row['question']}\n助手：{row['answer']}" for row in rows)
    if len(content) > LIMIT:
        raise ValueError("选定对话超过 16000 字，请减少回合后重试。")
    return content
