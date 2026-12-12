"""End a chat wait only after the original controlled plan reached its private input."""

import asyncio
from contextlib import closing
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import sqlite3

from .telegram_presentation import interaction_can_open, normalize_interaction


PENDING_TEXT = "原工作日志填写卡正在等待本人填写。请在原任务中核对，无需重新发起。"


def work_log_plan(pin):
    return (isinstance(pin, dict) and pin.get("profile") == "fill" and pin.get("skill_id") == "oa-work-log"
            and pin.get("prepare") == "taihua.work_log.create.prepare" and bool(pin.get("binding_id")))


def original_input(request):
    """The sidecar commits both rows only after validating the private presentation."""
    directory = Path(request["userDir"])
    run = request["runId"]
    try:
        with closing(sqlite3.connect((directory / "coordinated-private.sqlite3").as_uri() + "?mode=ro",
                                     uri=True, timeout=.1)) as db:
            item = db.execute("""SELECT c.central_task,c.interaction,v.revision,p.plan,s.skill_json
                FROM coordinated c JOIN card_versions v USING(run,interaction)
                JOIN coordinated_skill_scope s USING(run) JOIN write_plan_scope p USING(run)
                WHERE c.run=? AND c.endpoint=? AND c.kind='business_input' AND c.phase='waiting'
                  AND length(p.plan)>0 AND v.revision>0""", (run, request["endpoint"])).fetchone()
        if not item or not work_log_plan(json.loads(item[4])):
            return None
        if request["endpointKey"].startswith("telegram:"):
            # A completed Telegram chat must not overtake its native card request.
            with closing(sqlite3.connect((directory / "native-card-sources.sqlite3").as_uri() + "?mode=ro",
                                         uri=True, timeout=.1)) as db:
                if not db.execute("""SELECT 1 FROM native_card_sources
                        WHERE run=? AND task=? AND interaction=? AND kind='business_input'""",
                                  (run, item[0], item[1])).fetchone():
                    return None
        return item[:4]
    except (sqlite3.Error, ValueError, OSError):
        return None


def input_proof(request, item):
    return hashlib.sha256(json.dumps([request["runId"], request["endpoint"], *item]).encode()).hexdigest()


async def verified_input(request, session, meta):
    """Observe, never resume. The fresh card and its private URL stay inside this call."""
    task_id = request["task"]["taskId"]
    while True:
        item = await asyncio.to_thread(original_input, request)
        if item:
            break
        await asyncio.sleep(.5)
    if item[0] != task_id:
        return None
    host = request.get("hostType", "nanobot")
    result = await session.call_tool("agentbridge_host_task_snapshot", {
        "agent_host": host, "endpoint_key": request["endpointKey"], "task_id": task_id,
        "event_limit": 1, "artifact_limit": 1,
    }, meta=meta)
    data = result.structuredContent or {}
    task = data.get("task") or {}
    card = data.get("interaction") or {}
    plan = data.get("plan") or {}
    steps = [s for s in plan.get("steps", []) if s.get("stepKey") == plan.get("currentStepKey")]
    if (result.isError or (data.get("endpoint") or {}).get("endpointId") != request["endpoint"]
            or plan.get("planId") != item[3] or plan.get("taskId") != task_id
            or plan.get("state") != "waiting_user" or len(steps) != 1
            or steps[0].get("interactionId") != item[1] or steps[0].get("state") != "waiting_user"
            or steps[0].get("capabilityName") != "taihua.work_log.create.prepare"
            or task.get("userSubject") != request["subject"] or task.get("agentHost") != host
            or task.get("originEndpointId") != request["endpoint"]
            or task.get("activeConversationRef") != request["conversation"]
            or task.get("status") != "waiting_user" or task.get("taskId") != task_id
            or task.get("currentInteractionId") != item[1] or card.get("interactionId") != item[1]
            or card.get("type") != "business_input" or card.get("taskId") != task_id
            or card.get("state") != "pending"):
        return None
    normalized = normalize_interaction(card, frozenset(request["trustedCardOrigins"]))
    if not normalized or not interaction_can_open(normalized):
        return None
    if not isinstance(card.get("expiresAt"), str):
        return None
    try:
        expiry = datetime.fromisoformat(card["expiresAt"].replace("Z", "+00:00"))
    except ValueError:
        return None
    if not expiry.tzinfo or expiry <= datetime.now(timezone.utc) or item != await asyncio.to_thread(original_input, request):
        return None
    return item


async def before_completion(job, request, session, meta):
    """The original job always wins ties, including errors and uncertain outcomes."""
    signal = asyncio.create_task(verified_input(request, session, meta))
    try:
        await asyncio.wait((signal, job), return_when=asyncio.FIRST_COMPLETED)
        if not job.done() and not signal.cancelled() and not signal.exception():
            return signal.result()
    finally:
        signal.cancel()
        await asyncio.gather(signal, return_exceptions=True)
