"""Attach the owner's existing, still undecided controlled step by explicit choice.

An ordinary message cannot import a private task. Neither task ownership,
the original L3 coordinator nor any approval or draft is copied or replaced.
"""

import hmac
import json
import secrets
import time
from uuid import uuid4

from . import conversation_context as context, conversation_heads as heads, conversations as conv
from . import conversation_tasks as tasks
from .business_content_identity import principal_binding
from .business_draft_profiles import BY_PREPARE
from .conversation_controls import enabled
from .endpoint_instances import instance_key
from .write_catalog import _TRUSTED_WRITE_DEFINITIONS

# These are the supported preparations without an ordinary draft form.
_EXTRA = {
    "smartlight.alarm.work_area.submit.prepare": "上报照明告警",
    "smartlight.alarm.work_area.revoke.prepare": "撤回照明告警上报",
    "smartlight.alarm.dispose.prepare": "处置照明告警",
    "oa.workflow.pending.batch.prepare": "逐项核对 OA 待办",
    "oa.missed_punch.approval.batch.prepare": "逐项核对补签申请",
}


def label(capability):
    profile = BY_PREPARE.get(capability)
    return profile.title if profile else _EXTRA[capability]


def _identity(db, subject, tid, system):
    session = db.execute("""SELECT s.*,g.revision FROM sessions s JOIN user_business_grants g
        ON g.user_subject=s.user_subject WHERE s.user_subject=? AND s.system_id=? AND s.state='active'""",
        (subject, system)).fetchone()
    principal = session and principal_binding(dict(session))
    tasks._require(principal)
    return conv.digest(subject, tid, principal, session["session_id"], session["authority_generation"],
                       session["revision"])


def check(db, service, task):
    """Revalidate the original principal and grant on every projection."""
    from .task_state_rules import ACTIVE_TASK_STATUSES
    subject, tid, prepare = task["subject"], task["task_id"], task["request_hash"]
    tasks._require(prepare in _TRUSTED_WRITE_DEFINITIONS)
    system = prepare.split(".", 1)[0]
    status = task["status"] if "status" in task.keys() else None
    if status and status not in ACTIVE_TASK_STATUSES:
        # Terminal controlled cards remain readable after downstream session expiry/re-login
        # as long as the user's downstream principal binding and capability grant still belong to them.
        session = db.execute(
            "SELECT * FROM sessions WHERE user_subject=? AND system_id=? ORDER BY updated_at DESC LIMIT 1",
            (subject, system),
        ).fetchone()
        tasks._require(session and principal_binding(dict(session)))
    else:
        proof = _identity(db, subject, tid, system)
        tasks._require(proof == task["content_hash"])
    _check_grants(db, service, task)


def _check_grants(db, service, task):
    """Shared only after the caller has verified the appropriate principal binding."""
    subject, tid, prepare = task["subject"], task["task_id"], task["request_hash"]
    tasks._require(prepare in _TRUSTED_WRITE_DEFINITIONS)
    service.user_grants.require_capability(subject, prepare)
    if prepare == "oa.workflow.pending.batch.prepare":
        # The batch registry default does not represent each selected row.
        # Check the actual frozen capabilities, including the remaining tail.
        batch = db.execute("""SELECT i.display_summary_json FROM task_batch_items i
            JOIN task_batches b USING(batch_id) WHERE b.parent_task_id=? AND b.user_subject=?""",
            (tid, subject)).fetchall()
        tasks._require(batch)
        for item in batch:
            display = json.loads(item[0])
            for name in ("prepare_capability", "commit_capability"):
                service.user_grants.require_capability(subject, display[name])
    else:
        service.user_grants.require_capability(subject, _TRUSTED_WRITE_DEFINITIONS[prepare]["commit_capability"])
    tasks._require(service.skills.for_task(subject, tid, connection=db) is None)


def _candidate(db, service, subject, cid, head, routes, item):
    tid, eid, iid = item["task_id"], item["origin_endpoint_id"], item["current_interaction_id"]
    host, instance = item["agent_host"], item["host_instance_id"]
    prepare = item["capability_name"]
    if prepare not in _TRUSTED_WRITE_DEFINITIONS or eid not in conv.members(db, cid) or eid not in routes:
        return
    route = routes[eid]
    if (route["hostType"], route["instanceId"]) != instance_key(host, instance):
        return
    web = [routes[e] for e in conv.members(db, cid) if routes.get(e, {}).get("channel") == "web"
           and (routes[e]["hostType"], routes[e]["instanceId"]) == instance_key(host, instance)]
    if len(web) != 1:
        return
    if not db.execute("""SELECT 1 FROM agent_host_registrations r JOIN agent_host_compatibility c
        ON c.implementation_name=r.agent_host AND c.implementation_version=r.host_version
        AND c.accepted_level='L3' AND c.evidence_digest!=''
        WHERE r.user_subject=? AND r.agent_host=? AND r.host_instance_id=? AND r.token_id=?
        AND r.accepted_level='L3' AND r.compatibility_status='approved'""",
        (subject, host, instance, route["credential"])).fetchone():
        return
    identity = _identity(db, subject, tid, item["system_id"])
    check(db, service, dict(subject=subject, task_id=tid, request_hash=prepare, content_hash=identity))
    service.require_task_result_access(user_subject=subject, task_id=tid)
    scopes = service.interaction_required_scopes(user_subject=subject, interaction_id=iid)
    tasks._authorize(service, subject, route["credential"], scopes)
    tasks._authorize(service, subject, web[0]["credential"], scopes)
    spec = service.registry.get(prepare)
    tasks._require(spec.version == item["capability_version"] and spec.system == item["system_id"])
    title = label(prepare)
    decision = item["interaction_type"] == "execution_authorization"
    action = "核对并授权" if decision else "填写并核对"
    material = conv.digest(subject, cid, head["epoch"], head["revision"], tid, iid, eid,
                           route["generation"], web[0]["generation"], identity, item["version"], item["lease_version"],
                           item["draft_version"], item["current_operation_id"])
    secret = db.execute("SELECT secret FROM conversation_context_keys WHERE singleton=1").fetchone()[0]
    key = hmac.digest(secret, material.encode(), "sha256").hex()
    return dict(key=key, taskId=tid, kind="candidate", title=title, action=action), web[0], identity


def _candidates(db, service, subject, cid, head, routes):
    # Terminal, in-flight, plan and already bound tasks are never adopted.
    # The lease must still belong to the original host and instance.
    for item in db.execute("""SELECT t.*,l.host_instance_id,l.version AS lease_version,i.system_id,i.interaction_type,
        o.capability_name,o.capability_version,d.version AS draft_version
        FROM agent_tasks t JOIN agent_task_coordinator_leases l ON l.task_id=t.task_id
          AND l.user_subject=t.user_subject AND t.agent_host=l.agent_host AND l.state='active'
          AND julianday(l.expires_at)>julianday('now')
        JOIN task_interactions x ON x.task_id=t.task_id AND x.interaction_id=t.current_interaction_id
          AND x.user_subject=t.user_subject AND x.last_state='pending'
        JOIN interactions i ON i.interaction_id=x.interaction_id AND i.user_subject=t.user_subject
          AND i.operation_id=t.current_operation_id AND julianday(i.expires_at)>julianday('now')
        JOIN sessions s ON s.session_id=i.session_id AND s.user_subject=t.user_subject
          AND s.system_id=i.system_id AND s.state='active' AND julianday(s.last_verified_at)<=julianday(i.created_at)
        JOIN task_operations p ON p.task_id=t.task_id AND p.user_subject=t.user_subject AND p.operation_id=i.operation_id
        JOIN operations o ON o.operation_id=i.operation_id AND o.user_subject=t.user_subject
          AND o.status='requires_user_action'
        LEFT JOIN business_drafts d ON d.task_id=t.task_id AND d.source_interaction_id=i.interaction_id
        WHERE t.user_subject=? AND t.status='waiting_user'
        AND NOT EXISTS (SELECT 1 FROM task_plans WHERE parent_task_id=t.task_id)
        AND NOT EXISTS (SELECT 1 FROM conversation_business_tasks b WHERE b.task_id=t.task_id)
        AND ((i.interaction_type='business_input' AND json_extract(i.resume_json,'$.businessDraft')='v1'
           AND EXISTS (SELECT 1 FROM field_submissions f WHERE f.submission_id=i.resource_id
             AND f.create_operation_id=o.operation_id AND f.state='pending' AND f.user_subject=t.user_subject))
         OR (i.interaction_type='execution_authorization' AND EXISTS (
           SELECT 1 FROM write_authorizations a WHERE a.authorization_id=i.resource_id
             AND a.prepare_operation_id=o.operation_id AND a.state='pending' AND a.user_subject=t.user_subject)))
        ORDER BY t.updated_at DESC""", (subject,)):
        try:
            entry = _candidate(db, service, subject, cid, head, routes, item)
            if entry:
                yield item, *entry
        except (KeyError, ValueError, PermissionError, RuntimeError):
            continue


def _scope(db, subject, cid):
    if not (heads.enabled(db, subject) and enabled("task-actions") and enabled("presentation-use")):
        return
    head = heads.cursor(db, subject, "web")
    routes = conv.endpoints(db, subject)
    if cid and head["active"] == cid and heads.access(db, cid, routes) and db.execute(
            """SELECT 1 FROM conversation_directory d JOIN conversations c ON c.id=d.conversation
            WHERE c.id=? AND c.subject=? AND c.epoch=? AND d.archived=0""", (cid, subject, head["epoch"])).fetchone():
        return head, routes


def available(db, service, subject, cid):
    scope = _scope(db, subject, cid)
    if not scope:
        return []
    head, routes = scope
    results = [entry for _, entry, _, _ in _candidates(db, service, subject, cid, head, routes)]
    for row in db.execute(tasks._JOIN + """ JOIN conversations c ON b.conversation=c.id AND b.subject=c.subject
        AND b.epoch=c.epoch JOIN conversation_directory d ON d.conversation=c.id AND d.archived=0
        WHERE b.subject=? AND t.status IN ('waiting_user','active','running','outcome_unknown')""", (subject,)):
        if not heads.access(db, row["conversation"], routes):
            continue
        try:
            tasks._check(db, service, row)
        except (KeyError, ValueError, PermissionError, RuntimeError):
            continue
        results.append(dict(kind="existing", taskId=row["task_id"], cid=row["conversation"], epoch=row["epoch"],
                            action="查看原事项", title="已关联事项", key=None))
    return results


def claim(db, service, subject, cid, key):
    from . import conversation_decisions as decisions

    scope = _scope(db, subject, cid)
    if not (scope and db.in_transaction and isinstance(key, str) and key.isascii() and len(key) == 64):
        conv.changed()
    head, routes = scope
    found = next((r for r in _candidates(db, service, subject, cid, head, routes)
                  if hmac.compare_digest(r[1]["key"], key)), None)
    if not found:
        conv.changed()
    item, entry, web, identity = found
    tid = item["task_id"]
    turn, now = str(uuid4()), time.time()
    prompt = "接续" + entry["title"]
    answer = "已关联原事项。请在安全卡片中" + entry["action"] + "，尚未提交。"
    db.execute("""INSERT INTO conversation_turns(id,subject,conversation,epoch,endpoint,channel,instance,host,
        request_key,input_hash,prompt,state,cursor_revision,created,deadline,run,snapshot,answer)
        VALUES(?,?,?,?,?,'web',?,?,?,?,?,'answered',?,?,?,?,?,?)""",
        (turn, subject, cid, head["epoch"], web["id"], web["instanceId"], web["hostType"], "claim:" + turn,
         decisions.digest(prompt), prompt, head["revision"], now, now, turn, conv.digest(turn, tid, answer), answer))
    db.execute("""INSERT INTO conversation_business_tasks VALUES(?,?,?,?,?,'controlled',?,?,?,?,NULL,?,NULL,?)""",
               (tid, subject, cid, head["epoch"], secrets.token_hex(4).upper(), item["origin_endpoint_id"],
                item["agent_host"], item["host_instance_id"], item["lease_version"], identity, item["capability_name"]))
    db.execute("INSERT INTO conversation_task_turns VALUES(?,?)", (turn, tid))
    db.execute("INSERT INTO conversation_decisions(turn,reply_hash) VALUES(?,?)", (turn, decisions.digest(answer)))
    db.execute("INSERT INTO conversation_turn_contexts(turn,sources,options) VALUES(?,'[]','{}')", (turn,))
    db.execute("UPDATE task_subscriptions SET state='inactive' WHERE task_id=?", (tid,))
    db.execute("DELETE FROM notification_outbox WHERE task_id=? AND state='pending'", (tid,))
    row = db.execute("SELECT * FROM conversation_turns WHERE id=?", (turn,)).fetchone()
    context.completed(db, row, answer)
