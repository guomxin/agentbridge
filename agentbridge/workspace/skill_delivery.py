"""Deliver a completed preview from the exact trusted Workspace run's plan."""

from agentbridge.core.business_skills import SkillRejected
from agentbridge.core.tasks import WORKSPACE_RESPONSE_MAX_CHARACTERS
from agentbridge.core.work_log_outcome import empty_work_log_outcome

UNCONFIRMED_PREVIEW = "尚未取得原任务的工作日志草稿，请在原任务中核对计划状态。"
DELIVERY_MARKER = {"schemaVersion": "agentbridge.workspace-work-log-preview.v1"}


def work_log_preview(service, dispatch):
    if dispatch.get("agent_host") != "openclaw" or not dispatch.get("accepted_run_id"):
        return None
    # Resolve the current account/instance binding; a session string alone is
    # never authority to select an earlier task or another endpoint's result.
    service.workspace.dispatch_binding(dispatch)
    with service.workspace._connect() as db:
        db.execute("BEGIN")
        tasks = db.execute("""SELECT t.task_id,b.skill_id,b.profile FROM agent_host_dispatches d
            JOIN agent_tasks t ON t.user_subject=d.user_subject AND t.agent_host=d.agent_host
                AND t.origin_endpoint_id=d.origin_endpoint_id AND t.active_conversation_ref=d.conversation_ref
                AND t.host_task_key IN (d.conversation_ref||'|workspace:'||d.accepted_run_id,
                                       d.conversation_ref||'|'||d.accepted_run_id)
            JOIN skill_task_bindings s ON s.task_id=t.task_id AND s.user_subject=t.user_subject
            JOIN skill_bindings b ON b.binding_id=s.binding_id AND b.user_subject=t.user_subject
            WHERE d.dispatch_id=? AND d.user_subject=? AND d.account_id=? AND d.state='accepted'
                AND d.accepted_run_id=? AND d.claim_token=?""",
            (dispatch["dispatch_id"], dispatch["user_subject"], dispatch["account_id"],
             dispatch["accepted_run_id"], dispatch["claim_token"])).fetchall()
        if not any(task['skill_id'] == 'oa-work-log' and task['profile'] in {'preview', 'fill'} for task in tasks):
            return None
        if len(tasks) != 1:
            return UNCONFIRMED_PREVIEW if any(task["profile"] == "preview" for task in tasks) else None
        task_id, owner = tasks[0]["task_id"], dispatch["user_subject"]
        try:
            binding = service.skills.for_task(owner, task_id, db)
        except SkillRejected:
            return UNCONFIRMED_PREVIEW if tasks[0]["profile"] == "preview" else None
        if not binding or binding["skill_id"] != "oa-work-log" or binding["profile"] not in {"preview", "fill"}:
            return None
        plans = db.execute("SELECT plan_id,state FROM task_plans WHERE parent_task_id=? AND user_subject=?",
                           (task_id, owner)).fetchall()
        # Multiple revisions are not evidence that the newest one is this reply.
        if len(plans) != 1 or plans[0]["state"] != "succeeded":
            return UNCONFIRMED_PREVIEW if binding["profile"] == "preview" else None
        plan = service.task_plans.get(plans[0]["plan_id"], user_subject=owner, connection=db)
        empty = empty_work_log_outcome(plan)
        if empty and empty["profile"] == binding["profile"]:
            return empty["message"]
        if binding["profile"] == "fill":
            return None
        projection = plan["result_projection"]
        if not isinstance(projection, dict) or (projection.get("schemaVersion"), projection.get("kind"),
                projection.get("visibility")) != ("agentbridge.plan-result-projection.v1", "private_draft", "user_private"):
            return UNCONFIRMED_PREVIEW
        steps = plan["steps"]
        projected = [step for step in steps if step["step_key"] == projection.get("stepKey")]
        if (len(projected) != 1 or projected[0] != steps[-1]
                or any(step["effect"] != "read" or step["state"] != "succeeded" for step in steps)):
            return UNCONFIRMED_PREVIEW
        step = projected[0]
        if (step["kind"] != "transform" or step["transform_name"] not in {"work_items_to_log_draft.v1", "work_items_to_log_draft.v2"}
                or not step["operation_id"] or step["operation_id"] != projection.get("operationId")
                or not step["output_hash"] or step["output_hash"] != projection.get("resultHash")):
            return UNCONFIRMED_PREVIEW
        result = projection.get("result")
        draft = result.get("draft") if isinstance(result, dict) else None
        # These registered transforms produce canonical nonempty text. Reject
        # malformed projections rather than truncate or normalize the source.
        if (not isinstance(draft, str) or not draft or len(draft) > WORKSPACE_RESPONSE_MAX_CHARACTERS
                or draft != draft.strip() or "\0" in draft):
            return UNCONFIRMED_PREVIEW
        return draft


def delivered_preview_history(service, binding, history, *, account_id):
    """Replace only a recorded delivery's exact native run, preserving other history."""
    from agentbridge.workspace.gateway import _history_evidence_for_run, _history_message_has_tool_activity, _history_message_text
    if not isinstance(history, dict) or not isinstance(history.get("messages"), list):
        return history
    messages = history["messages"]
    runs = set()
    for message in messages:
        if not isinstance(message, dict) or message.get("role") != "user":
            continue
        key = message.get("idempotencyKey")
        run = message.get("runId")
        if isinstance(key, str) and key.endswith(":user"):
            runs.add(key[:-5])
        if isinstance(run, str) and run:
            runs.add(run)
    if not runs or len(runs) > 400:
        return history
    with service.workspace._connect() as db:
        rows = db.execute("""SELECT d.accepted_run_id,q.text FROM agent_host_dispatches d
            JOIN agent_host_dispatch_events e ON e.dispatch_id=d.dispatch_id AND e.event_name='host_dispatch_completed'
            JOIN user_timeline q ON q.user_subject=d.user_subject AND q.source_endpoint_id=d.origin_endpoint_id
                AND q.dedupe_key='message:workspace:assistant:'||d.accepted_run_id AND q.role='assistant'
            WHERE d.user_subject=? AND d.account_id=? AND d.instance_id=? AND d.agent_host='openclaw'
                AND d.origin_endpoint_id=? AND d.host_binding_ref=? AND d.conversation_ref=? AND d.state='completed'
                AND json_extract(e.payload_json,'$.agentbridgeWorkLogPreview.schemaVersion')=?
                AND json_extract(e.payload_json,'$.runId')=d.accepted_run_id
                AND json_extract(e.payload_json,'$.state')='final' AND json_extract(e.payload_json,'$.text')=q.text
                AND d.accepted_run_id IN (""" + ','.join('?' for _ in runs) + ")",
            (binding["user_subject"], account_id, binding["instance_id"], binding["endpoint_id"],
             binding["endpoint_key"], binding["session_key"], DELIVERY_MARKER["schemaVersion"], *sorted(runs))).fetchall()
    replacements = {}
    for row in rows:
        run = row["accepted_run_id"]
        evidence = _history_evidence_for_run(history, run, session_key=binding["session_key"])
        if not evidence["final_text"]:
            continue
        prompts = [index for index, message in enumerate(messages) if isinstance(message, dict)
                   and message.get("role") == "user" and
                   (message.get("idempotencyKey") == run + ":user" or message.get("runId") == run)]
        if len(prompts) != 1:
            continue
        final = None
        for index in range(prompts[0] + 1, len(messages)):
            message = messages[index]
            if not isinstance(message, dict):
                continue
            if message.get("role") == "user":
                break
            if message.get("runId") not in (None, "", run):
                continue
            if _history_message_has_tool_activity(message):
                final = None
            elif (message.get("role") == "assistant" and message.get("stopReason", message.get("stop_reason")) in {"stop", "end_turn"}
                  and _history_message_text(message.get("content"))):
                final = index
        if final is not None:
            replacements[final] = row["text"]
    return {**history, "messages": [{**message, "content": replacements[index]} if index in replacements else message
                                    for index, message in enumerate(messages)]}
