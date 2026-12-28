"""Select completed, readable text turns in the active conversation."""
from agentbridge.core import conversation_heads as heads, conversation_pages as pages, skill_turn_sources as sources
from agentbridge.core.skill_authoring import text

PAGE_SIZE = 12
MATERIAL_LIMIT = 16000

_TURNS = """
    SELECT d.dispatch_id, d.created_at, q.sequence, substr(q.text, 1, 16001) AS question,
           substr(json_extract(e.payload_json, '$.text'), 1, 16001) AS answer
    FROM agent_host_dispatches d JOIN user_timeline q ON q.user_subject=d.user_subject
        AND q.source_endpoint_id=d.origin_endpoint_id AND q.dedupe_key='message:' || d.message_key
    JOIN agent_host_dispatch_events e ON e.dispatch_id=d.dispatch_id AND e.event_name='host_dispatch_completed'
    WHERE d.user_subject=? AND d.account_id=? AND d.instance_id=? AND d.origin_endpoint_id=?
        AND d.conversation_ref=? AND d.host_binding_ref=? AND d.state='completed'
        AND q.role='user' AND q.entry_type='chat_message' AND d.attachment_refs_json='[]'
        AND json_type(q.payload_json,'$.skillTrial') IS NULL AND length(trim(q.text))>0
        AND json_extract(e.payload_json,'$.state')='final'
        AND json_extract(e.payload_json,'$.runId')=d.accepted_run_id
        AND length(trim(json_extract(e.payload_json,'$.text')))>0
"""


def _source(workspace, db, account):
    binding = workspace._view_host(db, account)
    if not binding:
        raise PermissionError("原工作台宿主不可用。")
    return (account['user_subject'], account['account_id'], binding['instance_id'],
            binding['endpoint_id'], binding['session_key'], binding['endpoint_key'])


def list_turns(workspace, account, before=None, *, service=None, page=None):
    if before is not None and (type(before) is not int or not 0 < before <= 2**63 - 1):
        raise ValueError("对话分页位置无效。")
    with workspace._connect() as db:
        db.execute("BEGIN")
        source = _source(workspace, db, account)
        owner, instance = source[0], source[2]
        if heads.enabled(db, owner):
            with pages.activate(db, owner, account.get("session_id"), page, touch=False):
                head = heads.cursor(db, owner, pages.surface())
                cid, epoch = head["active"], head["epoch"]
                rows = sources.turns(db, service, owner, cid, epoch, instance,
                                     before=before, limit=PAGE_SIZE + 1, current=True) if cid else []
            return dict(source="unified", conversation_id=cid, epoch=epoch, instance_id=instance,
                        items=rows[:PAGE_SIZE], before=rows[PAGE_SIZE - 1]["sequence"] if len(rows) > PAGE_SIZE else None)
        if heads.waiting(db, owner):
            raise PermissionError(sources.UNAVAILABLE)
        clause = " AND q.sequence < ?" if before is not None else ""
        args = (*source, before) if before is not None else source
        rows = db.execute(_TURNS + clause + " ORDER BY q.sequence DESC LIMIT ?", (*args, PAGE_SIZE + 1)).fetchall()
    items = [{key: row[key] for key in ('dispatch_id', 'created_at', 'question', 'answer')} for row in rows[:PAGE_SIZE]]
    return {'instance_id': source[2], 'items': items,
            'before': rows[PAGE_SIZE - 1]['sequence'] if len(rows) > PAGE_SIZE else None}


def generate(authoring, account, body):
    shared = "turn_ids" in body
    fields = {"turn_ids", "conversation_id", "epoch", "expectedRevision", "webPage"} if shared else {"dispatch_ids"}
    if set(body) != fields | {"instance_id", "request_key"}:
        raise ValueError("需要宿主和选定的对话回合。")
    instance = text(body['instance_id'], '宿主', 80)
    ids = body["turn_ids" if shared else "dispatch_ids"]
    # Shared turns use compact UUIDs with a limits snapshot or legacy hyphenated IDs.
    # Keep the stored spelling for exact source and history checks.
    lengths = (32, 36) if shared else (36,)
    if (not isinstance(ids, list) or not 1 <= len(ids) <= 100
            or any(not isinstance(i, str) or len(i) not in lengths for i in ids) or len(set(ids)) != len(ids)):
        raise ValueError("请选择有效且不重复的对话回合。")
    workspace = authoring.service.workspace
    with workspace._connect() as db:
        db.execute("BEGIN")
        source = _source(workspace, db, {**account, '_workspace_view_instance': instance})
        owner = source[0]
        if shared:
            if not body["webPage"] or type(body["epoch"]) is not int:
                raise ValueError("请在原页面重新选择会话。")
            with pages.activate(db, owner, account.get("session_id"), body["webPage"], touch=False):
                cid = text(body["conversation_id"], "会话", 80)
                ref, _ = sources.reference(db, authoring.service, owner, cid, body["epoch"], instance, ids, current=True)
        else:
            if heads.enabled(db, owner) or heads.waiting(db, owner):
                raise PermissionError(sources.UNAVAILABLE)
            placeholders = ','.join('?' for _ in ids)
            rows = db.execute(_TURNS + f" AND d.dispatch_id IN ({placeholders}) ORDER BY q.sequence", (*source, *ids)).fetchall()
    if shared:
        return authoring.workbench.generate_shared(
            owner, conversation=ref, request_key=body["request_key"],
            selection={"instanceId": instance, "expectedRevision": body["expectedRevision"]},
        )
    if len(rows) != len(ids):
        raise ValueError("选中的对话已不可用，请刷新后重新选择。")
    prefix = '请根据以下选定对话提炼一个可复用的业务助手。'
    material = prefix + '\n\n' + '\n\n'.join(f"用户：{r['question']}\n助手：{r['answer']}" for r in rows)
    text(material, '选定对话', MATERIAL_LIMIT)
    conversation = {'instance_id': instance, 'turns': [
        {'dispatch_id': row['dispatch_id'], 'created_at': row['created_at']} for row in rows]}
    return authoring.workbench.generate_conversation(account['user_subject'], material=material,
            request_key=body['request_key'], conversation=conversation)
