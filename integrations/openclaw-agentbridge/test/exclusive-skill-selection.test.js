import test from "node:test";
import assert from "node:assert/strict";
import { businessSkillContext, boundSkillToolGuard, exactCatalog, releaseSkillRun, selectionRequest } from "../lib/business-skills.js";

const request = "只用我账号里的周报整理助手写周报：联调已完成，测试还没补。如果这个助手没分给我就停下。";
const item = { id: "usr-weekly", name: "周报整理助手", version: "1.0.1", status: "enabled", profiles: { use: {available:true} } };
const account = { binding: { key: "A" }, client: {} };
const context = { sessionKey: "agent:main:telegram:direct:1001", runId: "run-A" };

test("a model-free stop is returned only for the original named selection", async () => {
  assert.equal(selectionRequest(request), request);
  assert.equal(selectionRequest("只用这两句写周报：联调已完成，测试还没补。"), null);
  assert.equal(selectionRequest("只回复收到本轮公开文字：PI-a1b2c3d4"), null);
  assert.equal(selectionRequest("只列出材料中的助手名"), null);
  assert.ok(selectionRequest("仅允许使用周报整理助手"));
  const identity = { ...account, client: { callTool: async (name, args) => {
    assert.equal(name, "agentbridge_skill_catalog");
    assert.deepEqual(args, { selection_request: request });
    return {items: [{...item, id:"near", name:"纯文本周报整理助手"}],
      exclusive_selection:{status:"stop",message:"当前账号未分配你点名的助手。已按要求停止。"}};
  } } };
  assert.match((await exactCatalog(identity, request)).stop, /未分配/);
  assert.match((await exactCatalog({ ...identity, client: {callTool: async () => ({items:[item]})} },request)).stop,/未能核实/);
});

test("the full authenticated catalog pins both identity and version before presenting candidates", async () => {
  const router = {config: {}};
  const identity = { ...account, client: { callTool: async () => ({
    items: [...Array.from({length: 24}, (_, i) => ({...item, id:"other-" + i, name: "另一助手"})), item],
    exclusive_selection: {status:"selected", id:item.id, version:item.version}
  }) } };
  const prompt = await businessSkillContext(identity, request, {router, context});
  assert.ok(prompt.includes(item.id));
  assert.ok(!prompt.includes("other-"));
  const guard = (tool, args = {}, ctx = context) => boundSkillToolGuard(router, ctx, identity, tool, args);
  assert.ok(guard("database_execute"));
  assert.ok(guard("agentbridge_skill_get", {skill_id:"other-0",expected_version:item.version}));
  assert.ok(guard("agentbridge_skill_get", {skill_id:item.id,expected_version:"2.0.0"}));
  assert.equal(guard("agentbridge_skill_get",{skill_id:item.id,expected_version:item.version}), null);
  assert.ok(guard("database_execute", {}, {sessionKey:context.sessionKey}));
  assert.equal(guard("database_execute", {}, {...context,runId:"independent"}), null);
  releaseSkillRun(router, context);
  assert.equal(guard("database_execute", {}, {sessionKey:context.sessionKey}), null);
});
