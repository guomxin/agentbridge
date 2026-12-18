import { createHash } from "node:crypto";
import assert from "node:assert/strict";
import test from "node:test";
import { boundSkillToolGuard, businessSkillContext, captureWorkLogDraft, noteScopedReadAttempt, originalWorkLogDraft, releaseSkillRun, releaseSkillSession,
  rememberSkillBinding, skillBindingMeta, unverifiedScopedReadStop, unverifiedWorkLogPreviewStop } from "../lib/business-skills.js";

const version = "2.1.0";
const scope = {source_id:"source", start_date:"2026-12-01", end_date_exclusive:"2026-12-02", owner_id:"904"};
const context = {sessionKey:"agent:main:telegram:direct:18",runId:"r1"};
const selected = {status:"selected",id:"log-review",version};
const read = {skill_id:"log-review",profile:"review",expected_version:version};
const optional = "references/check.md";
const pin = "只使用技能 ID：log-review，总结指定日志";
const fixture = (extra = {}, decision, change = () => {}) => {
  const preload = extra.preload || read;
  const profile = {available:true, sources:["source"],read_paths:{source:["database.logs.query"]}};
  const item = {assigned:true,id:preload.skill_id,version,profiles:{[preload.profile]:profile},content_hash:"hash"};
  const route = {schema:"agentbridge.skill-routing.v1",kind:decision?.status ?? "ordinary",context:"已核实的目录", ...extra};
  const catalog = {routing:route,items:[item],exclusive_selection:decision};
  const calls = [];
  const identity = {bound:true,binding:{key:"account"},client:{
    async callTool(name, args, options) {
      calls.push({name,args,options});
      if (name === "agentbridge_skill_catalog") return catalog;
      const result = name === "agentbridge_skill_get" ? {
        status:"succeeded",binding_id:"current",content_hash:"hash",version,
        skill_id:item.id,profile:preload.profile,settings:{source_id:args.source_id},
        loaded_resources:["SKILL.md","references/required.md"],optional_resources:[optional],
        content:"## SKILL.md\n本轮主说明\n## references/required.md\n本轮必读",
        execution:{effects:["read"],capabilities: extra.log_request ? ["database.logs.query"] : []},
      } : name === "agentbridge_skill_authoring"
        ? {binding_id:"current",version,path:optional,content:"本轮可选资料"}
        : {status:"rejected", code:"DATABASE_CAPABILITY_DENIED"};
      await change(result,name);
      return result;
    }
  }};
  const router = {config:{},resolveToolContext:()=>identity,catalogCacheKeyForBinding:()=>"credential",
    endpointKeyForSession:()=>"endpoint",catalogCache:new Map()};
  const build = (text=pin,run=context) => businessSkillContext(identity,text,{router,context:run});
  const guard = (name,params,run=context) => boundSkillToolGuard(router,run,identity,name,params,{proxy:true});
  const count = name => calls.filter(c=>c.name === name).length;
  return {catalog,identity,router,calls,build,guard,count};
};
const query = {source_id:scope.source_id,capability:"database.logs.query",arguments:{
  user_id:scope.owner_id,start_date:scope.start_date,end_date_exclusive:scope.end_date_exclusive
}};

test("named read redeems the current directory once per run, with all mandatory resources", async () => {
  const f=fixture({preload:read,log_request:scope},selected);
  const [first,again] = await Promise.all([f.build(),f.build()]);
  assert.equal(first,again);
  for (const text of ["本轮主说明","本轮必读","database_execute"]) assert.ok(first.includes(text));
  assert.ok(!first.includes(scope.owner_id));
  assert.equal(f.count("agentbridge_skill_get"),1);
  assert.equal(f.count("agentbridge_skill_authoring"),0);
  const load=f.calls.find(c=>c.name==="agentbridge_skill_get");
  assert.deepEqual(load.args,{...read,source_id:"source"});
  assert.equal(load.options.meta["io.agentbridge/host-context"].agentHost,"openclaw");
  assert.deepEqual(load.options.meta["io.agentbridge/skill-run"], {
    sessionKeySha256:createHash("sha256").update(context.sessionKey).digest("hex"),
    runIdSha256:createHash("sha256").update(context.runId).digest("hex"),
  });
  assert.equal(f.router.catalogCache.size,0);
  assert.deepEqual(skillBindingMeta(f.router,context,f.identity),{"agentbridge/skill":{bindingId:"current"}});
  assert.ok(f.guard("agentbridge_skill_get",load.args));
  assert.equal(f.guard("database_execute",query),null);
  assert.equal(f.guard("database_execute",{...query,arguments:{...query.arguments,user_id:904,after:{id:1}}}),null);
  for (const patch of [{user_id:905},{start_date:"2010-01-01"},{end_date_exclusive:undefined},{log_id:17}])
    assert.ok(f.guard("database_execute",{...query,arguments:{...query.arguments,...patch}}));
  assert.ok(f.guard("database_execute",{...query,source_id:"other"}));
  assert.ok(f.guard("database_execute",{...query,capability:"database.free.read"}));
  assert.ok(f.guard("oa_leave_prepare",{}));
  assert.ok(f.guard("database_execute",query,{sessionKey:context.sessionKey}));
  releaseSkillRun(f.router,context);
  assert.deepEqual(skillBindingMeta(f.router,context,f.identity),{});
  assert.ok(f.guard("database_execute",query));
  const next={...context,runId:"r2"};
  await f.build(pin,next);
  assert.equal(f.count("agentbridge_skill_get"),2);
  releaseSkillSession(f.router,context.sessionKey);
  assert.ok(f.guard("database_execute",query,next));
});

test("similar cases separate evidence from comparison and respect the requested scope", async () => {
  const preload = {skill_id:"similar-cases", profile:"search", expected_version:version};
  const f = fixture({preload,log_request:scope});
  const advice = await f.build("有哪些做法能借鉴，差异在哪里？");
  assert.match(advice,/明确要求.*借鉴/);
  assert.match(advice,/目标事项.*步骤.*提炼/);
  assert.match(advice,/没有独立案例.*无法比较/);
  assert.match(advice,/缺少.*依据.*不得编造/);
  assert.match(advice,/无关记录.*均不要输出/);
  const only = await f.build("只找其他相似案例，没有就直说。",{...context,runId:"r2"});
  assert.match(only,/只问有无.*简短.*不展开/);
  assert.equal(f.count("agentbridge_skill_get"),2);
  for (const other of [{preload:read}, {kind:"direct"}]) {
    const unrelated = fixture({...other,log_request:scope});
    assert.doesNotMatch(await unrelated.build("按原范围读取日志"),/明确要求.*借鉴/);
  }
});

test("weekly optional file is redeemed only when promised by this version and with the same binding", async () => {
  const weekly = {skill_id:"report",profile:"use",expected_version:version};
  const f=fixture({preload:weekly,optional_resource:optional});
  const text=await f.build("整理周报，核对");
  assert.match(text,/本轮可选资料/);
  const r=f.calls.find(c=>c.name==="agentbridge_skill_authoring");
  assert.deepEqual(r.args,{action:"resource",data:{binding_id:"current",path:optional}});
  assert.deepEqual(r.options.meta["agentbridge/skill"],{bindingId:"current"});
  assert.ok(f.guard(r.name,r.args));
  assert.ok(f.guard("database_execute",query));
  assert.ok(f.guard("agentbridge_skill_authoring",{action:"resource",data:{binding_id:"other",path:"other.md"}}));
  for (const mutate of [
    (x,name)=>{if(name==="agentbridge_skill_authoring") x.binding_id="another";},
    (x,name)=>{if(name==="agentbridge_skill_get") x.optional_resources=[];},
    (x,name)=>{if(name==="agentbridge_skill_get") x.loaded_resources=[];},
  ]) {
    const invalid=fixture({preload:weekly,optional_resource:optional},null,mutate);
    assert.match(await invalid.build("仅本轮"),/已停止/);
    assert.ok(invalid.guard("agentbridge_skill_get",weekly));
  }
});

test("a timeout, unavailable method, conflicting source or credential change cannot start or repeat work",async()=>{
  for (const mutate of [
    async ()=>{throw new Error("timeout");},
    async result=>{result.content_hash="other";},
    async result=>{result.settings.source_id="other";},
    async result=>{result.execution.effects.push("controlled_write");},
  ]) {
    const f=fixture({preload:read,log_request:scope},selected,mutate);
    assert.match(await f.build(),/已停止/);
    assert.match(await f.build(),/已停止/);
    assert.equal(f.count("agentbridge_skill_get"),1);
    assert.ok(f.guard("database_execute",query));
    assert.deepEqual(skillBindingMeta(f.router,context,f.identity),{});
  }
  for(const override of [{version:"2.0.0"},{source_id:"other"},{profile:"different"}]) {
    const f=fixture({preload:read,log_request:scope},{...selected,...override});
    assert.match(await f.build(),/已停止|未能核实/);
    assert.equal(f.count("agentbridge_skill_get"),0);
  }
  const f=fixture({preload:read,log_request:scope},selected,async()=>{
    f.router.catalogCacheKeyForBinding=()=>"new";
  });
  assert.match(await f.build(),/已停止/);
  assert.ok(f.guard("database_execute",query));
  const forbidden=fixture({preload:read,log_request:scope},selected);
  forbidden.router.allowedToolNamesForBinding=()=>new Set(["agentbridge_skill_catalog"]);
  assert.match(await forbidden.build(),/已停止/);
  assert.equal(forbidden.count("agentbridge_skill_get"),0);
});

test("raw text stays direct, permission-only reads a single capability and no content",async()=>{
  const raw=fixture({kind:"direct",log_request:scope});
  assert.match(await raw.build("只取原文"),/database_execute/);
  assert.equal(raw.guard("database_execute",query),null);
  assert.ok(raw.guard("database_execute",{...query,source_id:"another"}));
  assert.equal(raw.count("agentbridge_skill_get"),0);
  const permission={kind:"direct",permission_check:{source_id:"unit"}};
  const denied=fixture(permission);
  assert.match(await denied.build("检查权限"),/未获准/);
  assert.deepEqual(denied.calls.at(-1).args,{source_id:"unit",capability:"database.logs.query"});
  assert.ok(denied.guard("database_execute",query));
  assert.ok(denied.guard("database_capabilities",{source_id:"other"}));
  const unknown=fixture(permission,null,r=>{r.code="DATABASE_QUERY_FAILED";});
  assert.match(await unknown.build("核实权限"),/未能确认/);
  assert.equal(unknown.count("database_execute"),0);
});

for(const profile of ["single","batch"]) test("preliminary "+profile+" uses its assigned mode, allowing only the list",async()=>{
  const args={skill_id:"oa-pending",profile,expected_version:version};
  const f=fixture({preload:args,pending_check:args},null,result=>{
    result.execution={effects:["read","controlled_write"],capabilities:["oa.workflow.pending.list","oa.leave.approval.prepare"]};
  });
  const text = await f.build("只核对匹配项");
  assert.match(text,/本轮必读/);
  assert.match(text,/必须重新调用 oa_workflow_pending_list/);
  assert.match(text,/禁止复用对话历史/);
  assert.equal(f.count("agentbridge_skill_get"),1);
  assert.equal(f.guard("oa_workflow_pending_list",{}),null);
  assert.ok(f.guard("oa_leave_approval_prepare",{}));
  assert.ok(f.guard("agentbridge_task_plan_prepare",{}));
});

test("readGuard rejects narrowing filters while allowing presentation keys and verified long-log chunk continuation", async () => {
  const preload = {skill_id:"similar-cases", profile:"search", expected_version:version};
  const f = fixture({preload, log_request:scope});
  const text = await f.build("找其他类似案例");
  assert.match(text, /禁止传入 keyword、keywords/);
  // Presentation keys and DAILY log_type are allowed
  assert.equal(f.guard("database_execute", {...query, arguments:{...query.arguments, page_size:20, max_chars:12000, order:"asc", evidence_format:"passages", include_diagnostics:false, log_type:"DAILY"}}), null);
  // Valid long-log continuation chunk is allowed
  const rev = "a".repeat(64);
  assert.equal(f.guard("database_execute", {...query, arguments:{...query.arguments, log_id:71, text_offset:1000, expected_revision:rev}}), null);
  // All narrowing filters are rejected with SKILL_LOG_SCOPE_NARROWED
  for (const patch of [
    {keyword:"离线"},
    {keywords:["离线","掉线"]},
    {keyword_mode:"any"},
    {project:"暮云"},
    {dept_id:12},
    {log_type:"WEEKLY"},
    {limit:5},
  ]) {
    const res = f.guard("database_execute", {...query, arguments:{...query.arguments, ...patch}});
    assert.equal(res?.status, "rejected", JSON.stringify(patch));
    assert.equal(res?.error?.code, "SKILL_LOG_SCOPE_NARROWED", JSON.stringify(patch));
  }
  // Standalone log_id or incomplete chunk params remain rejected
  for (const badChunk of [
    {log_id:71},
    {log_id:71, text_offset:0, expected_revision:rev},
    {log_id:71, text_offset:10, expected_revision:"not-hex"},
    {log_id:71, text_offset:10, expected_revision:rev, after:{id:1}},
  ]) {
    const res = f.guard("database_execute", {...query, arguments:{...query.arguments, ...badChunk}});
    assert.equal(res?.status, "rejected", JSON.stringify(badChunk));
  }
});

test("scoped read verification tracks attempted-but-incomplete reads and workspace work-log previews across releaseSkillRun", async () => {
  const f = fixture({preload:read, log_request:scope}, selected);
  await f.build();
  assert.equal(unverifiedScopedReadStop(f.router, context, f.identity), null);
  // Rejected read attempt without follow-up complete page triggers fail-closed stop
  noteScopedReadAttempt(f.router, context, f.identity, "database_execute", {rejected:true});
  assert.match(unverifiedScopedReadStop(f.router, context, f.identity) || "", /完整日志读取回执/);
  // Partial page still leaves stop active
  noteScopedReadAttempt(f.router, context, f.identity, "database_execute", {
    rejected:false, taskId:"t1",
    payload:{status:"succeeded", source_id:scope.source_id, capability:"database.logs.query", has_more:true, content_complete:true},
  });
  assert.match(unverifiedScopedReadStop(f.router, context, f.identity) || "", /完整日志读取回执/);
  // Complete final page clears stop
  noteScopedReadAttempt(f.router, context, f.identity, "database_execute", {
    rejected:false, taskId:"t1",
    payload:{status:"succeeded", source_id:scope.source_id, capability:"database.logs.query", has_more:false, content_complete:true, truncated:false},
  });
  assert.equal(unverifiedScopedReadStop(f.router, context, f.identity), null);

  // Unverified read stop survives releaseSkillRun until session release
  const wsContext = {sessionKey:"agent:main:agentbridge-workspace:direct:u1", runId:"ws-r1"};
  const wsIdentity = {bound:true, binding:{key:"ws-a", channel:"agentbridge-workspace"}};
  const wsRouter = {enabled:true, resolveToolContext:()=>wsIdentity, catalogCacheKeyForBinding:()=>"ws-cred", endpointKeyForSession:()=>"workspace:u1", catalogCache:new Map()};
  const wsFixture = fixture({preload:read, log_request:scope}, selected);
  wsFixture.identity.binding = wsIdentity.binding;
  wsFixture.router.enabled = true;
  await wsFixture.build(pin, wsContext);
  noteScopedReadAttempt(wsFixture.router, wsContext, wsFixture.identity, "database_execute", {rejected:true});
  releaseSkillRun(wsFixture.router, wsContext);
  assert.match(unverifiedScopedReadStop(wsFixture.router, wsContext, wsFixture.identity) || "", /完整日志读取回执/);
  releaseSkillSession(wsFixture.router, wsContext.sessionKey);
  assert.equal(unverifiedScopedReadStop(wsFixture.router, wsContext, wsFixture.identity), null);

  // Workspace oa-work-log preview captures verified draft and stops uncompleted preview after releaseSkillRun
  const wsPreviewCtx = {sessionKey:"agent:main:agentbridge-workspace:direct:u2", runId:"ws-p1"};
  rememberSkillBinding(wsRouter, wsPreviewCtx, wsIdentity, {status:"succeeded", binding_id:"b1", skill_id:"oa-work-log", profile:"preview"});
  releaseSkillRun(wsRouter, wsPreviewCtx);
  assert.equal(originalWorkLogDraft(wsRouter, wsPreviewCtx.sessionKey, wsPreviewCtx.runId), null);
  assert.match(unverifiedWorkLogPreviewStop(wsRouter, wsPreviewCtx.sessionKey, wsPreviewCtx.runId) || "", /尚未取得原任务的工作日志草稿/);

  const wsPreviewOk = {sessionKey:"agent:main:agentbridge-workspace:direct:u2", runId:"ws-p2"};
  rememberSkillBinding(wsRouter, wsPreviewOk, wsIdentity, {status:"succeeded", binding_id:"b2", skill_id:"oa-work-log", profile:"preview"});
  captureWorkLogDraft(wsRouter, wsPreviewOk, wsIdentity, "task-ws", {structuredContent:{plan:{
    taskId:"task-ws", planId:"plan-ws", state:"succeeded",
    resultProjection:{schemaVersion:"agentbridge.plan-result-projection.v1", visibility:"user_private", kind:"private_draft", result:{draft:"工作台核实草稿"}},
  }}});
  releaseSkillRun(wsRouter, wsPreviewOk);
  assert.equal(originalWorkLogDraft(wsRouter, wsPreviewOk.sessionKey, wsPreviewOk.runId), "工作台核实草稿");
  assert.equal(unverifiedWorkLogPreviewStop(wsRouter, wsPreviewOk.sessionKey, wsPreviewOk.runId), null);
});

test("a weekly read needs complete in-range evidence, not the last page alone", async () => {
  const week = {...scope, start_date:"2026-11-30", end_date_exclusive:"2026-12-07"};
  const f = fixture({preload:read,log_request:week},selected);
  await f.build();
  const stopped = () => unverifiedScopedReadStop(f.router, context, f.identity);
  const page = (id, stamp, more, after, owner=904) => {
    noteScopedReadAttempt(f.router, context, f.identity, "database_execute", {
      taskId:"task", args:{after}, payload:{status:"succeeded",source_id:"source",capability:"database.logs.query",
        total_matching:2, returned:1, rows:[{id,log_date:stamp,user_id:owner}], coverage:"page",
        has_more:more, truncated:more, content_complete:true},
    });
  };
  assert.ok(stopped());
  page(2,"2026-12-06",false,{id:1});
  assert.ok(stopped());
  for (const [id, stamp, owner] of [[2,"2026-12-07",904],[2,"2026-12-06",905],[1,"2026-12-06",904]]) {
    page(1,"2026-11-30",true);
    page(id,stamp,false,{id:1},owner);
    assert.ok(stopped());
  }
  page(1,"2026-11-30",true);
  page(2,"2026-12-06",false,{id:1});
  assert.equal(stopped(), null);
});

test("a completed work-log preview blocks same-turn prepare, preserving get and other turns", () => {
  const ws = {sessionKey:"agent:main:agentbridge-workspace:direct:u1",runId:"run"};
  const identity = {bound:true,binding:{key:"a",channel:"agentbridge-workspace"}};
  const router = {enabled:true,resolveToolContext:()=>identity};
  const guard = (name, ctx=ws) => boundSkillToolGuard(router,ctx,identity,"agentbridge_task_plan_"+name,{},{proxy:true});
  rememberSkillBinding(router,ws,identity,{status:"succeeded",binding_id:"b",skill_id:"oa-work-log",profile:"preview"});
  const plan = {taskId:"t",planId:"p",state:"running"};
  captureWorkLogDraft(router,ws,identity,"t",{structuredContent:{plan}});
  assert.equal(guard("prepare"),null);
  plan.state = "succeeded";
  captureWorkLogDraft(router,ws,identity,null,{structuredContent:{plan:{...plan,planId:"foreign"}}});
  assert.equal(guard("prepare"),null);
  captureWorkLogDraft(router,ws,identity,null,{structuredContent:{plan}});
  assert.equal(guard("prepare").error.code,"WORK_LOG_PREVIEW_ALREADY_COMPLETED");
  assert.equal(guard("get"),null);
  assert.equal(guard("prepare",{...ws,runId:"new"}),null);
});
