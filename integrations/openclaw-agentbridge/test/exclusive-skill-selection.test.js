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

test("per-turn controls pin profile and source and suppress assistant use for opt-outs", async () => {
  const pick = "只使用技能 ID：report@1.0.1，模式：review，来源：demo";
  assert.equal(selectionRequest(pick + "，请求：" + "甲".repeat(20000)), pick);
  const decision = { status: "selected", id: "report", version: "1.0.1", profile: "review", source_id: "demo" };
  const router = { config: {} };
  const identity = { ...account, client: { callTool: async (name, args) => {
    const selected = args.selection_request === pick;
    return { items: [{...item, id:"report"}], exclusive_selection: selected ? decision : {status:"disabled"},
      routing: {schema:"agentbridge.skill-routing.v1",kind:selected?"selected":"disabled",context:"合成中央规则"} };
  } } };
  const output = await businessSkillContext(identity, pick + "，请求：请处理", {router, context});
  assert.match(output, /合成中央规则/);
  const load = {skill_id:"report",expected_version:"1.0.1",profile:"review",source_id:"demo"};
  const guard = args => boundSkillToolGuard(router, context, identity, "agentbridge_skill_get", args);
  assert.equal(guard(load), null);
  for (const changed of [{profile:"another"}, {source_id:"other"}, {source_id:undefined}]) assert.ok(guard({...load,...changed}));
  const disabled = {...context,runId:"disabled"};
  await businessSkillContext(identity, "本轮不使用任何助手，请求：只读", {router,context:disabled});
  assert.ok(boundSkillToolGuard(router, disabled, identity, "agentbridge_skill_get", load));
  assert.ok(boundSkillToolGuard(router, disabled, identity, "agentbridge_skill_authoring", {}));
  assert.equal(boundSkillToolGuard(router, disabled, identity, "oa_workflow_pending_list", {}),null);
  assert.equal(guard(load),null);
});

test("ranked cache entries are isolated by prompt and never satisfy a scoped selection", async () => {
  const stamp = "a".repeat(64);
  const router = {catalogCache:new Map(),catalogCacheKeyForBinding:()=>"owner",
    catalogVersionsForBinding:()=>({catalogVersion:stamp,permissionVersion:stamp})};
  const seen = [];
  const identity = {...account,client:{callTool:async (_, args) => {
    seen.push(args.selection_request);
    return {items:[item],catalogVersion:stamp,permissionVersion:stamp,
      routing:{schema:"agentbridge.skill-routing.v1",kind:"ordinary",context:"候选"+seen.length}};
  }}};
  for (const [query,index] of [["材料一",1],["材料二",2],["材料一",1]]) {
    assert.ok((await businessSkillContext(identity, query, {router})).includes("候选"+index));
  }
  assert.deepEqual(seen,["材料一","材料二"]);
  assert.ok([...router.catalogCache.keys()].every(key=>!key.includes("材料")));
  assert.match((await exactCatalog(identity,"只使用技能 ID：weekly@1.0.0，整理")).stop,/未能核实/);
});

test("a pending precheck must load its declared mode and cannot prepare or submit", async () => {
  const router = {config:{}};
  const check = {skill_id:"oa-pending", profile:"batch", expected_version:"1.5.1"};
  const identity = {...account, client: {callTool: async () => ({
    items:[{id:check.skill_id, version:check.expected_version, profiles:{batch:{available:true}}}],
    routing:{schema:"agentbridge.skill-routing.v1", kind:"ordinary", pending_check:check, context:"先核对"}
  })}};
  await businessSkillContext(identity, "我想办理所有待办，先只核对标题。", {router, context});
  const guard = (name, args={}) => boundSkillToolGuard(router, context, identity, name, args);
  assert.equal(guard("agentbridge_skill_get", check), null);
  assert.equal(guard("oa_workflow_pending_list").error.code, "SKILL_EXCLUSIVE_SELECTION");
  assert.equal(guard("agentbridge_skill_get", {...check, profile:"single"}).error.code, "SKILL_EXCLUSIVE_SELECTION");
  assert.equal(guard("agentbridge_task_plan_prepare").error.code, "SKILL_PRECHECK_READ_ONLY");
  releaseSkillRun(router, context);
});
