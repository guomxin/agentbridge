import assert from "node:assert/strict";
import test from "node:test";
import { captureWorkLogDraft, originalWorkLogDraft, releaseSkillRun, releaseSkillSession,
  rememberSkillBinding } from "../lib/business-skills.js";

test("the private final draft belongs to the original Telegram identity and exact run, including after agent_end", () => {
  const sessionKey = "agent:main:telegram:direct:501";
  const context = { sessionKey, runId: "run-a" };
  const identity = { bound: true, binding: { key: "tg-a", channel: "telegram" } };
  let credential = "first", now = 1000;
  const router = { enabled: true, skillRunNow: () => now, resolveToolContext: () => identity,
    catalogCacheKeyForBinding: () => credential, endpointKeyForSession: () => "original" };
  rememberSkillBinding(router, context, identity, { status: "succeeded", binding_id: "binding-a",
    skill_id: "oa-work-log", profile: "preview" });
  const draft = "事项（审批、2026-08-30）";
  const result = { structuredContent: { plan: { taskId: "task-a", planId: "plan-a", state: "succeeded",
    resultProjection: { schemaVersion: "agentbridge.plan-result-projection.v1", visibility: "user_private",
      kind: "private_draft", result: { draft } } } } };
  const get = () => originalWorkLogDraft(router, sessionKey, "run-a");
  captureWorkLogDraft(router, context, identity, "another-task", result);
  captureWorkLogDraft(router, context, identity, "task-a", { ...result, _meta: { private: true } });
  assert.equal(get(), null);
  captureWorkLogDraft(router, context, identity, "task-a", result);
  releaseSkillRun(router, context);
  assert.equal(get(), draft);
  assert.equal(originalWorkLogDraft(router, sessionKey, "run-b"), null);
  assert.equal(originalWorkLogDraft(router, "agent:main:telegram:direct:502", "run-a"), null);
  credential = "rebound";
  assert.equal(get(), null);
  credential = "first";
  now += 300001;
  assert.equal(get(), null);
  releaseSkillSession(router, sessionKey);
});

for (const profile of ["preview", "fill"]) {
  test("Telegram delivers only the checked empty " + profile + " for the bound run", () => {
    const context = { sessionKey: "agent:main:telegram:direct:501", runId: "run-empty" };
    const identity = { bound: true, binding: { key: "tg-a", channel: "telegram" } };
    const router = { enabled: true, resolveToolContext: () => identity,
      catalogCacheKeyForBinding: () => "bound", endpointKeyForSession: () => "original" };
    rememberSkillBinding(router, context, identity, { status: "succeeded", binding_id: "binding-a",
      skill_id: "oa-work-log", profile });
    const receipt = { profile, message: "已排除 1 条自动记录。" + (profile === "fill" ? "未生成填写卡。" : "本次草稿为空。") };
    const plan = {taskId: "task", planId: "plan", state: "succeeded", effectOutcome: "no_effect",
      terminalReason: "no_eligible_source_items", emptyWorkLog: receipt};
    const capture = fields => captureWorkLogDraft(router, context, identity, "task", {structuredContent: {plan: {...plan, ...fields}}});
    const answer = () => originalWorkLogDraft(router, context.sessionKey, context.runId);
    for (const fields of [{state:"outcome_unknown"}, {taskId:"foreign"}, {emptyWorkLog:null},
      {emptyWorkLog:{...receipt, profile: profile === "fill" ? "preview" : "fill"}}]) {
      capture(fields);
      assert.equal(answer(), null);
    }
    capture({});
    assert.equal(answer(), receipt.message);
  });
}
