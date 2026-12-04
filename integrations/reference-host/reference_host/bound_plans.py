"""Issue one registered plan through the original coordinator and monitor its private card."""

import hashlib
import json
import sqlite3
from pathlib import Path

from .plan_admission import admission_rejection


async def begin_write_plan(driver, local_id, proposal, governed):
    req = driver.req
    task = req["task"]
    sink = governed[req["tool"]]["prepareCapability"]
    steps = proposal.get("steps", [])
    prepares = {v["prepareCapability"] for v in governed.values()}
    if (
        not isinstance(steps, list)
        or not steps
        or not all(isinstance(step, dict) for step in steps)
        or steps[-1].get("capabilityName") != sink
        or sum(step.get("capabilityName") in prepares for step in steps) != 1
    ):
        raise PermissionError("A single final governed prepare is required")
    digest = hashlib.sha256(
        json.dumps(proposal, sort_keys=True, ensure_ascii=False).encode()
    ).hexdigest()
    ledger = Path(req["userDir"]) / "plans.sqlite3"
    # The adapter records its non-replayable admission before entering this private helper.
    with sqlite3.connect(ledger) as db:
        original = db.execute(
            "SELECT task,digest,plan FROM plans WHERE run=?", (req["runId"],)
        ).fetchone()
    if original != (task["taskId"], digest, None):
        raise PermissionError("Original plan admission is unavailable")
    with driver.journal:
        driver.journal.execute(
            "INSERT INTO write_plan_scope VALUES(?, '')", (req["runId"],)
        )
    lease = await driver.renew_coordinator_lease(local_id)
    meta = {
        **driver.host_context(),
        "io.agentbridge/task": {
            **task,
            "coordinatorLeaseVersion": str(lease["version"]),
        },
    }
    if req["checkedSkillPin"]:
        meta["agentbridge/skill"] = {"bindingId": req["checkedSkillPin"]["binding_id"]}
    answer = await driver.client("owner").call_tool(
        "agentbridge_task_plan_prepare",
        {**proposal, "idempotency_key": driver.implementation.name + ":" + req["runId"]},
        meta=meta,
        recovery_class="unsafe",
    )
    data = answer.payload()
    if not answer.is_error and not answer.private_meta and admission_rejection(data,
            task_id=task["taskId"], idempotency_key=driver.implementation.name + ":" + req["runId"]):
        # This receipt proves create was never entered. Retain the failed local
        # audit task, but release only this exact run's empty sidecar admission.
        with driver.journal:
            current = driver.journal.execute(
                "SELECT central_task,local_task,interaction,phase FROM coordinated WHERE run=? AND endpoint=?",
                (req["runId"], req["endpoint"])).fetchone()
            scope = driver.journal.execute("SELECT argument_digest FROM write_scope WHERE run=?", (req["runId"],)).fetchone()
            plan_scope = driver.journal.execute("SELECT plan FROM write_plan_scope WHERE run=?", (req["runId"],)).fetchone()
            if (current != (task["taskId"], local_id, None, "starting") or scope != (digest,) or plan_scope != ("",)):
                raise RuntimeError("Rejected plan admission no longer matches this run")
            driver.state.finish_task(local_id, status="failed", error_summary=data["error"])
            driver.journal.execute("DELETE FROM write_plan_scope WHERE run=? AND plan=''", (req["runId"],))
            driver.journal.execute("DELETE FROM write_scope WHERE run=? AND argument_digest=?", (req["runId"], digest))
            driver.journal.execute("DELETE FROM coordinated WHERE run=? AND local_task=? AND interaction IS NULL", (req["runId"], local_id))
        return data
    plan = data.get("plan", {})
    ref = plan.get("planId")
    summary = plan.get("riskSummary") or {}
    if (
        answer.is_error
        or not isinstance(ref, str)
        or not ref
        or plan.get("taskId") != task["taskId"]
        or summary.get("writeSinkCount") != 1
        or summary.get("writeSinkCapability") != sink
    ):
        raise RuntimeError("The original central plan has no matching receipt")
    with sqlite3.connect(ledger) as db:
        recorded = db.execute(
            "UPDATE plans SET plan=? WHERE run=? AND task=? AND digest=? AND plan IS NULL",
            (ref, req["runId"], task["taskId"], digest),
        ).rowcount
        if recorded != 1:
            raise RuntimeError("Original plan receipt changed")
    with driver.journal:
        driver.journal.execute(
            "UPDATE write_plan_scope SET plan=? WHERE run=? AND plan=''",
            (ref, req["runId"]),
        )
    req["boundPlanId"] = ref
    await driver.process_tool_result(local_id, answer)


async def current_plan_result(driver, local_id, result):
    """Only the current step may be observed on the parent. Completed reads never finish a waiting write."""
    from dataclasses import replace

    req = driver.req
    plan_id = req["boundPlanId"]
    observed = await driver.client("owner").call_tool(
        "agentbridge_task_plan_get",
        {"plan_id": plan_id},
        meta=driver.host_context(),
        recovery_class="read",
    )
    plan = observed.payload().get("plan") or {}
    if (
        observed.is_error
        or plan.get("planId") != plan_id
        or plan.get("taskId") != req["task"]["taskId"]
    ):
        raise PermissionError("Original plan status is unavailable")
    phase = {
        "failed": "failed",
        "canceled": "canceled",
        "outcome_unknown": "unknown",
    }.get(plan.get("state"))
    if phase or result.is_error:
        phase = phase or "unknown"
        driver.state.finish_task(local_id, status=phase)
        with driver.journal:
            driver.journal.execute(
                "UPDATE coordinated SET phase=? WHERE run=?", (phase, req["runId"])
            )
        return None
    steps = plan.get("steps") or []
    empty = plan.get("emptyWorkLog")
    if (not observed.private_meta and plan.get("state") == "succeeded"
            and plan.get("effectOutcome") == "no_effect" and plan.get("terminalReason") == "no_eligible_source_items"
            and isinstance(empty, dict) and empty.get("profile") == "fill" and steps
            and isinstance(empty.get("message"), str) and 0 < len(empty["message"]) <= 300
            and req["expectedPrepare"] == steps[-1].get("capabilityName") == "taihua.work_log.create.prepare"
            and steps[-1].get("state") == "skipped" and not steps[-1].get("operationId") and not steps[-1].get("interactionId")):
        with driver.journal:
            matched = driver.journal.execute("UPDATE coordinated SET phase='no_effect' WHERE run=? AND local_task=? AND central_task=?",
                                            (req["runId"], local_id, req["task"]["taskId"])).rowcount
            if matched != 1:
                raise RuntimeError("Missing original coordinator receipt")
        driver.state.finish_task(local_id, status="succeeded", result_summary={"effectOutcome": "no_effect"})
        return None
    if plan.get("state") == "waiting_user":
        card = (
            result.private_meta.get("io.agentbridge/interaction")
            or result.payload().get("interaction")
            or {}
        )
        step = next(
            (s for s in steps if s["stepKey"] == plan.get("currentStepKey")), {}
        )
        if (
            not step.get("interactionId")
            or step["interactionId"] != card.get("interactionId")
            or step.get("state") != "waiting_user"
        ):
            raise PermissionError("Current plan card is unavailable")
        data = {
            "status": "requires_user_action",
            "interaction": {"interactionId": step["interactionId"]},
        }
    elif (
        plan.get("state") == "succeeded"
        and steps
        and steps[-1].get("operationId")
        and steps[-1]["state"] == "succeeded"
        and steps[-1].get("capabilityName") == req["expectedPrepare"]
    ):
        data = {"status": "succeeded", "operationId": steps[-1]["operationId"]}
        return replace(result, structured=data, content=[], private_meta={})
    else:
        raise RuntimeError("Plan has no confirmed completion or current card")
    return replace(
        result,
        structured=data,
        content=[],
        private_meta={"io.agentbridge/interaction": card},
    )
