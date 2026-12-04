"""Submit a durable plan against the original task, with stable identity and no blind replay."""

import hashlib
import json
from pathlib import Path
import sqlite3

from .plan_admission import admission_rejection

PROTECTED_ARGUMENTS = frozenset({"idempotency_key", "authorization_id", "input_submission_id", "approved", "decision"})

PLAN = "agentbridge_task_plan_prepare"


def empty_work_log_message(plan, *, task_id, plan_id, profile):
    """Read the canonical central receipt for this exact original task and mode."""
    receipt = plan.get("emptyWorkLog")
    if (not task_id or not plan_id or (plan.get("taskId"), plan.get("planId")) != (task_id, plan_id)
            or plan.get("state") != "succeeded" or plan.get("effectOutcome") != "no_effect"
            or plan.get("terminalReason") != "no_eligible_source_items" or not isinstance(receipt, dict)
            or receipt.get("profile") != profile or not isinstance(receipt.get("message"), str)
            or not receipt["message"].strip() or len(receipt["message"]) > 300):
        return None
    if profile == "fill":
        steps = plan.get("steps") or []
        if (not steps or steps[-1].get("capabilityName") != "taihua.work_log.create.prepare"
                or steps[-1].get("state") != "skipped" or steps[-1].get("operationId") or steps[-1].get("interactionId")):
            return None
    return receipt["message"]


class PlanSubmission:
    _plugin_discoverable = False

    def __init__(self, request, context, definition, skill_scope, allowed_model_tools, allowed_prepares=None, *, host_type, govern, observe=None):
        self.host_type = host_type
        self.govern = govern
        self.observe = observe
        self.request = request
        self.context = context
        self.definition = definition
        self.scope = skill_scope
        self.allowed_model_tools = allowed_model_tools
        self.allowed_prepares = allowed_prepares or {}

    @property
    def name(self):
        return "mcp_ab_" + PLAN

    @property
    def description(self):
        return "为本次请求提交一个可恢复的中央 V1/V2 任务计划。可组合已开放的读取与转换，最后可包含一次本人可信卡确认的受控准备。"

    @property
    def parameters(self):
        schema = dict(self.definition.inputSchema)
        schema["properties"] = {
            k: v
            for k, v in schema.get("properties", {}).items()
            if k != "idempotency_key"
        }
        schema["additionalProperties"] = False
        return schema

    async def execute(self, **proposal):
        try:
            return await self.submit(proposal)
        except Exception:
            return "原计划的受理结果待核对。"

    async def submit(self, proposal):
        selected = self.scope is not None and self.scope.selection is not None
        if self.scope is not None and not self.scope.permits(PLAN):
            return "此业务助手未开放复合计划。"
        if not proposal.get("steps") or not set(proposal) <= set(
            self.parameters["properties"]
        ):
            return "任务计划参数无效。"
        sink_tool = None
        skill_pin = None
        for index, step in enumerate(proposal["steps"]):
            if not isinstance(step, dict):
                return "任务计划格式无效。"
            if step.get("kind") == "capability":
                name = str(step.get("capabilityName", "")).replace(".", "_")
                if (
                    selected
                    and step.get("capabilityName") not in self.scope.capabilities
                ):
                    return "此步骤不在原业务助手的固定模式内。"
                capability = step.get("capabilityName")
                if name in self.allowed_prepares and capability == self.allowed_prepares[name]["prepareCapability"]:
                    if sink_tool or index != len(proposal["steps"]) - 1:
                        return "受控准备只可出现在计划最后一步。"
                    if any(PROTECTED_ARGUMENTS.intersection(step.get(field, {})) for field in ("arguments", "bindings")):
                        return "受保护的办理参数须由可信卡提供。"
                    if selected:
                        skill_pin = self.scope.private_prepare_scope(capability)
                        if not skill_pin:
                            return "此步骤不在原业务助手的固定模式内。"
                    sink_tool = name
                elif name not in self.allowed_model_tools or name.endswith(("_prepare", "_login")):
                    return "计划含有本宿主尚未开放的步骤。"
            elif step.get("kind") != "transform":
                return "任务计划只接受中央能力和已登记转换。"
        req = self.request
        ledger = Path(req["userDir"]) / "plans.sqlite3"
        self.context.delegated = True
        meta = await self.context.get()
        if selected:
            meta = {**meta, "agentbridge/skill": {"bindingId": self.scope.binding}}
        task = meta["io.agentbridge/task"]["taskId"]
        digest = hashlib.sha256(
            json.dumps(proposal, sort_keys=True, ensure_ascii=False).encode()
        ).hexdigest()
        with sqlite3.connect(ledger) as db:
            db.execute(
                "CREATE TABLE IF NOT EXISTS plans(run TEXT PRIMARY KEY,task TEXT NOT NULL,digest TEXT NOT NULL,plan TEXT)"
            )
            new = db.execute(
                "INSERT OR IGNORE INTO plans VALUES(?,?,?,NULL)",
                (req["runId"], task, digest),
            ).rowcount
            prior = db.execute(
                "SELECT task,digest,plan FROM plans WHERE run=?", (req["runId"],)
            ).fetchone()
        if prior[:2] != (task, digest):
            return "原任务已登记其他计划。"
        if new and selected and self.scope.work_log_profile:
            # A previous definite rejection says nothing about this corrected
            # admission if its reply is subsequently lost.
            self.scope.work_log_receipt = None
        if new and sink_tool:
            outcome = await self.govern(req, self.context, sink_tool, proposal, skill_pin, plan=True)
            if isinstance(outcome, dict):
                return self.release_rejected(outcome, ledger, task, digest, selected)
            if outcome != "no_effect":
                if selected and self.scope.work_log_profile == "fill":
                    self.scope.work_log_receipt = outcome
                return outcome
            # The sidecar recorded the original plan. Fetch its checked explanation
            # using that reference, without issuing a second write-plan proposal.
            with sqlite3.connect(ledger) as db:
                prior = db.execute("SELECT task,digest,plan FROM plans WHERE run=? AND task=? AND digest=?",
                                   (req["runId"], task, digest)).fetchone()
            if not prior:
                return "原计划状态待核对。"
        receipt = None
        if new and not sink_tool:
            raw = await self.context.session.call_tool(
                PLAN,
                {**proposal, "idempotency_key": self.host_type + ":" + req["runId"]},
                meta=meta,
            )
            data = raw.structuredContent or {}
            if not raw.isError and not getattr(raw, "meta", None) and admission_rejection(
                    data, task_id=task, idempotency_key=self.host_type + ":" + req["runId"]):
                return self.release_rejected(data, ledger, task, digest, selected)
            plan = data.get("plan") or {}
            ref = plan.get("planId")
            if raw.isError or not ref or plan.get("taskId") != task:
                return "原计划的受理结果待核对。"
            receipt = data
            with sqlite3.connect(ledger) as db:
                db.execute(
                    "UPDATE plans SET plan=? WHERE run=? AND task=?",
                    (ref, req["runId"], task),
                )
        else:
            ref = prior[2]
        if not ref:
            return "原计划的受理结果待核对。"
        status = await self.context.session.call_tool(
            "agentbridge_task_plan_get", {"plan_id": ref}, meta=meta
        )
        plan = (status.structuredContent or {}).get("plan") or {}
        if status.isError or plan.get("taskId") != task or plan.get("planId") != ref:
            return "原计划状态待核对。"
        if self.observe:
            initial = (receipt or {}).get("plan") or {}
            same_projection = (initial.get("resultProjection") or {}).get("resultHash") == (
                plan.get("resultProjection") or {}).get("resultHash")
            self.observe(receipt if receipt and initial.get("state") == plan["state"] and same_projection
                         else status.structuredContent)
        public = {"计划状态": plan["state"], "步骤数": len(plan.get("steps", []))}
        profile = "fill" if sink_tool else "preview"
        message = empty_work_log_message(plan, task_id=task, plan_id=ref, profile=profile)
        if message and not getattr(status, "meta", None):
            if selected and self.scope.work_log_profile == profile:
                self.scope.work_log_receipt = message
            public["说明"] = message
            return json.dumps(public, ensure_ascii=False)
        projection = plan.get("resultProjection") or {}
        result = projection.get("result") or {}
        # This is the authenticated original task's user-private result projection,
        # not a trusted input/authorization envelope. Return only the declared draft
        # fields; never copy a complete plan, arbitrary result or private metadata.
        if (not getattr(status, "meta", None) and plan["state"] == "succeeded"
                and projection.get("schemaVersion") == "agentbridge.plan-result-projection.v1"
                and projection.get("visibility") == "user_private" and projection.get("kind") == "private_draft"
                and isinstance(result, dict) and isinstance(result.get("draft"), str)):
            public["result"] = {"kind": "private_draft", "draft": result["draft"]}
            if selected and self.scope.work_log_profile == "preview":
                self.scope.work_log_receipt = result["draft"]
            for key in ("empty", "source_incomplete"):
                if type(result.get(key)) is bool:
                    public["result"][key] = result[key]
            for key in ("source_count", "included_count", "excluded_count", "excluded_automatic_count", "excluded_duplicate_count"):
                if type(result.get(key)) is int and result[key] >= 0:
                    public["result"][key] = result[key]
        return json.dumps(public, ensure_ascii=False)

    def release_rejected(self, data, ledger, task, digest, selected):
        rejected = admission_rejection(data, task_id=task,
            idempotency_key=self.host_type + ":" + self.request["runId"])
        if rejected:
            with sqlite3.connect(ledger) as db:
                removed = db.execute("DELETE FROM plans WHERE run=? AND task=? AND digest=? AND plan IS NULL",
                    (self.request["runId"], task, digest)).rowcount
            if removed == 1:
                if selected and self.scope.work_log_profile:
                    self.scope.work_log_receipt = "中央尚未受理原计划，请按校验提示修正后再提交。"
                return json.dumps(rejected, ensure_ascii=False)
        return "原计划的受理结果待核对。"
