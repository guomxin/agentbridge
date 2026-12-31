import test from 'node:test';
import assert from 'node:assert/strict';
import {createToday, dayIntent} from '../agentbridge/workspace/static/workspace_today.mjs';
import {createComposer} from '../agentbridge/workspace/static/workspace_forms.mjs';
import {workspaceViewPath} from '../agentbridge/workspace/static/workspace_request.mjs';
import {createLifecycle} from '../agentbridge/workspace/static/workspace_lifecycle.mjs';
import {createDocument, descendants} from './workspace_dom_fixture.mjs';

const data = {today:"2026-12-12",observedAt:"2026-12-12T00:00:00Z", waiting:{items:[{taskId:"task",title:"原任务"}]},
  pending:{status:"partial",items:[]},changes:{available:true,items:[{watchId:"watch",title:"变化记录"}]},review:{items:[]}};
const report = {date:data.today,readOnly:true, status:"partial",sources:[{status:"partial",label:"OA",count:1}],
  counts:{linked:0,candidate:0,unmatched:1},items:[{state:"unmatched",oa:[{collection:"done",title:"<img>"}],logs:[]}]};
function setup(handler, choice={revision:4,default_instance_id:"pi"}, board=()=>data) {
  const document=createDocument(), root=createLifecycle().scope(), nodes=new Map(), opened=[], requests=[];
  const $=id=>{if(!nodes.has(id)) nodes.set(id,document.createElement("div"));return nodes.get(id);};
  const controller=createToday({document,$,getScope:()=>root,selection:()=>choice,
    request:async(path,scope,opt)=>{
      requests.push({path, ...opt});
      if(path==="/api/taihua-log-reminder") return {enabled:false,backgroundAllowed:false,canConfigure:true,
        workspace:true,time:"17:30",telegramEndpointId:null,telegramAvailable:false,telegramOptions:[],version:0};
      return path==="/api/today"?board():handler(opt,path);
    },
    openTask:id=>opened.push(id),openWatch:id=>opened.push(id)});
  const matching=tag=>descendants($("#compare-results")).filter(n=>n.tag===tag);
  const action=label=>matching("button").find(n=>n.textContent===label);
  return {controller,$,root,opened,requests,matching,action,choice};
}

test("closed self-service phrases do not consume custom or write requests",()=>{
  assert.equal(dayIntent("打开今日清单"),"today");
  assert.equal(dayIntent("对照今天的工作日志"),"compare");
  assert.equal(dayIntent("帮我看看今天做了哪些工作，还有哪些没写进工作日志。"),"compare");
  assert.deepEqual(dayIntent("帮我总结今天的工作，看看还有哪些没写进日志。"),{work:"今天"});
  assert.deepEqual(dayIntent("今日工作日志草稿"),{work:"今日"});
  assert.deepEqual(dayIntent("请汇总 2026-11-28 的工作"),{work:"2026-11-28"});
  for(const q of ["汇总我的团队今天的工作","总结今天的工作并保存","今日工作日志草稿，提交","汇总2026-02-29的工作","撤销今日工作汇总"])
    assert.equal(dayIntent(q),null);
  for(const q of ["对照今天的工作日志并提交","打开今日清单并办理","查询某人的工作日志","今天日志填了没有？"]) assert.equal(dayIntent(q),null);
  for(const path of ["/api/today","/api/daily-comparison?date=2026-12-12"]) assert.match(workspaceViewPath(path,"pi"),/view_instance=pi/);
});

const snapshot="abcde0123456";
const sample=(date=data.today)=>({
  date, readOnly:true, status:"complete", snapshot, expiresAt:new Date(Date.now()+300000).toISOString(),
  sources:["done","sent","logs"].map(key=>({key,status:"complete",count:1,label:key})),
  sections:[
    {key:"recorded",label:"已记录的工作",items:[{ref:"L1",title:"项目甲 · 1 小时",source:"泰华日志 45",detail:"原文",selectable:false}]},
    {key:"candidate",label:"待本人确认",items:[{ref:"A1",title:"<img>",source:"OA 已办 · 事项编号 16",reason:"请核实 L1",selectable:true}]},
    {key:"suggested",label:"建议补充",items:[{ref:"A2",title:"发送文件",source:"OA 已发 · 事项编号 19",selectable:true}]},
  ],
});
const preview={date:data.today,readOnly:true,snapshot,draft:"测试工作\n第二行",canPrepare:true};
function select(h,index,checked=true) {
  const input=h.matching("input")[index];
  input.checked=checked;
  input.events.change();
}
test("composer opens only the requested day and respects attachments and explicit user choices",async t=>{
  const h=setup(opt=>sample(opt.body.date));t.after(()=>h.root.dispose());
  const state={composerAttachments:[]}, forwarded=[];
  const composer=createComposer({document:createDocument(),$:h.$,state,getScope:()=>h.root,
    openToday:intent=>h.controller.activate(intent),executeChatMessage:(...args)=>forwarded.push(args),
    skillPicker:{ready:()=>true,clear:()=>{state.composerSkillChoice=null;}}});
  const send=()=>composer.sendChat({preventDefault(){},currentTarget:{elements:{message:{value:"汇总2026-11-26的工作"}}}});
  await send();
  assert.equal(h.requests.at(-1).body.date,"2026-11-26");
  assert.equal(forwarded.length,0);
  state.composerAttachments=[{fileName:"test.png"}];
  await send();
  state.composerSkillChoice={mode:"none"};
  await send();
  assert.equal(forwarded.length,2);
  assert.equal(h.requests.filter(r=>r.path==="/api/daily-work").length,1);
});
test("daily report follows Beijing dates and does not call downstream on ordinary refresh",async t=>{
  const h=setup(opt=>opt?sample(opt.body.date):report);t.after(()=>h.root.dispose());
  await h.controller.activate(dayIntent("汇总昨天的工作"));
  const read=h.requests.at(-1);
  assert.equal(read.path,"/api/daily-work");
  assert.equal(read.method,"POST");
  assert.equal(read.csrf,true);
  assert.deepEqual(read.body,{date:"2026-12-11",expectedRevision:4,instanceId:"pi"});
  assert.match(h.$("#today-groups").textContent,/原任务/);
  assert.match(h.$("#compare-results").textContent,/项目甲.*<img>.*事项编号 16.*L1/);
  assert.equal(h.matching("img").length,0);
  const choices=h.matching("input").filter(i=>i.type==="checkbox");
  assert.equal(choices.length,2);
  assert.ok(choices.every(i=>i.checked===false));
  assert.equal(h.matching("input").find(i=>i.type==="date").value,read.body.date);
  assert.equal(h.action("生成日志草稿").disabled,true);
  assert.equal(h.action("进入填写卡"),undefined);
  await h.controller.refresh();
  assert.equal(h.requests.filter(r=>r.method==="POST").length,1);
  assert.equal(h.matching("input").length,0);
  await h.$("#daily-work").events.click();
  assert.equal(h.requests.at(-1).body.date,"2026-12-11");
  await h.controller.activate(dayIntent("今日工作日志草稿"));
  assert.equal(h.requests.at(-1).body.date,data.today);
});
test("handoff preserves selection order and separates the target from the source day",async t=>{
  const h=setup(opt=>opt.body.refs?{...preview,sharedSelection:true,logDate:opt.body.logDate}:sample());
  t.after(()=>h.root.dispose());
  await h.controller.activate(dayIntent("今日工作汇总"));
  select(h,1);
  select(h,0);
  const day=h.matching("input").find(i=>i.type==="date");
  day.value="2026-12-11";
  day.events.change();
  await h.action("带到统一会话").events.click();
  assert.deepEqual(h.requests.at(-1).body,{date:data.today,logDate:day.value,snapshot,refs:["A2","A1"],
    handoff:true,expectedRevision:4,instanceId:"pi"});
  assert.match(h.$("#compare-results").textContent,/已保留这次勾选.*2026-12-11/);
  day.value="2026-12-10";
  day.events.change();
  assert.equal(h.action("进入填写卡"),undefined);
  assert.equal(h.action("带到统一会话").disabled,false);
});
test("focus refresh preserves the opening intent, current read and selected draft without another downstream query",async t=>{
  let release, finish;
  const initial=new Promise(resolve=>{release=resolve;});
  let board=initial;
  const h=setup((opt,path)=>path!=="/api/daily-work"?report:opt.body.refs?preview:
    new Promise(resolve=>{finish=resolve;}),undefined,()=>board);
  t.after(()=>h.root.dispose());
  const opening=h.controller.activate(dayIntent("今日工作汇总"));
  const focus=h.controller.resume();
  board={...data,pending:{status:"unavailable",items:[]}};
  release(data);
  await focus;
  await h.controller.resume();
  assert.match(h.$("#compare-status").textContent,/正在读取 OA/);
  finish(sample());
  await opening;
  select(h,1);
  await h.action("生成日志草稿").events.click();
  const area=h.matching("textarea")[0];
  await h.controller.resume();
  assert.match(h.$("#today-groups").textContent,/待办快照/);
  assert.equal(h.matching("input")[1].checked,true);
  assert.equal(h.matching("textarea")[0],area);
  assert.equal(area.value,preview.draft);
  assert.equal(h.requests.filter(r=>r.method==="POST").length,2);
  assert.ok(!h.requests.some(r=>r.path.startsWith("/api/daily-comparison")));
  board={...data,today:"2026-12-13"};
  await h.controller.resume();
  assert.equal(h.matching("textarea").length,0);
  assert.equal(h.$("#compare-date").value,board.today);
  assert.equal(h.requests.filter(r=>r.method==="POST").length,2);
});
test("only selected references reach the server, preparation is a separate explicit action",async t=>{
  const h=setup((opt,path)=>path.endsWith("/prepare")?{taskId:"new-card"}:opt.body.refs?preview:sample());
  t.after(()=>h.root.dispose());
  await h.controller.activate(dayIntent("今日工作汇总"));
  select(h,1);
  await h.action("生成日志草稿").events.click();
  const payload={date:data.today,expectedRevision:4,instanceId:"pi",snapshot,refs:["A2"]};
  assert.deepEqual(h.requests.at(-1).body,payload);
  assert.equal(h.requests.at(-1).path,"/api/daily-work");
  const area=h.matching("textarea")[0];
  assert.equal(area.readOnly,true);
  assert.equal(area.value,preview.draft);
  assert.ok(h.action("复制草稿"));
  assert.equal(h.opened.length,0);
  const stale=h.action("进入填写卡");
  select(h,0);
  await stale.events.click();
  assert.equal(h.matching("textarea").length,0);
  assert.equal(h.opened.length,0);
  select(h,0,false);
  await h.action("生成日志草稿").events.click();
  const prepare=h.action("进入填写卡");
  await Promise.all([prepare.events.click(),prepare.events.click()]);
  assert.equal(h.requests.at(-1).path,"/api/daily-work/prepare");
  assert.ok(h.requests.filter(r=>r.method).every(r=>r.csrf && r.method==="POST"));
  assert.deepEqual(h.requests.at(-1).body,payload);
  assert.deepEqual(h.opened,["new-card"]);
});
test("old form takes precedence and partial or expired reports cannot generate",async t=>{
  let response=sample();
  const h=setup(opt=>opt.body.refs?{...preview,originalTaskId:"original"}:response);
  t.after(()=>h.root.dispose());
  await h.controller.activate(dayIntent("汇总今天的工作"));
  select(h,0);await h.action("生成日志草稿").events.click();
  assert.equal(h.action("进入填写卡"),undefined);
  await h.action("查看原日志填写卡").events.click();
  assert.deepEqual(h.opened,["original"]);
  response.sources[2].status="partial";
  await h.$("#daily-work").events.click();
  assert.equal(h.matching("input").length,0);
  assert.match(h.$("#compare-results").textContent,/暂不能生成/);
  response={...sample(),expiresAt:"2020-01-01T00:00:00Z"};
  await h.$("#daily-work").events.click();
  assert.equal(h.$("#compare-results").textContent,"");
  assert.match(h.$("#compare-status").textContent,/已过期/);
  assert.equal(h.$("#daily-work").disabled,false);
});
test("superseded, late, rejected and cross-host previews clear safely",async t=>{
  let finish;
  const h=setup(opt=>!opt?report:opt.body.refs?new Promise((resolve,reject)=>{finish={resolve,reject};}):sample());
  t.after(()=>h.root.dispose());
  await h.controller.activate(dayIntent("今日工作汇总"));
  const generate=()=>h.action("生成日志草稿").events.click();
  select(h,0);
  const stale=generate();select(h,1);finish.resolve(preview);await stale;
  assert.equal(h.matching("textarea").length,0);
  const changed=generate();h.choice.revision++;finish.resolve(preview);await changed;
  assert.equal(h.$("#compare-results").textContent,"");
  await h.$("#daily-work").events.click();select(h,1);
  const denied=generate();finish.reject({status:403});await denied;
  assert.equal(h.$("#compare-results").textContent,"");
  await h.$("#daily-work").events.click();select(h,0);
  const date=generate();
  h.$("#compare-date").value="2026-11-29";await h.$("#compare-date").events.change();
  finish.resolve(preview);await date;
  assert.equal(h.matching("textarea").length,0);
});
test("unknown preparation never retries or reopens from the same preview",async t=>{
  const h=setup((opt,path)=>{
    if(path.endsWith("/prepare")) throw new Error("network");
    return opt.body.refs?preview:sample();
  });
  t.after(()=>h.root.dispose());
  await h.controller.activate(dayIntent("今日工作汇总")); select(h,0);
  await h.action("生成日志草稿").events.click();
  const prepare=h.action("进入填写卡");
  await prepare.events.click();
  await prepare.events.click();
  assert.equal(h.requests.filter(r=>r.path.endsWith("/prepare")).length,1);
  assert.equal(h.action("进入填写卡"),undefined);
  assert.match(h.$("#compare-status").textContent,/核对/);
});
test("a large report requires an explicit subset and rejected drafts stay read-only",async t=>{
  const large=sample(), section=large.sections[2];
  section.items=Array.from({length:20},(_,i)=>({...section.items[0],ref:"A"+(i+2)}));
  const h=setup(opt=>{
    if(opt.body.refs)throw {status:400};
    return large;
  });
  t.after(()=>h.root.dispose());
  await h.controller.activate(dayIntent("今日工作汇总"));
  for(let i=0;i<=20;i++)select(h,i);
  assert.equal(h.matching("input")[20].checked,false);
  await h.action("生成日志草稿").events.click();
  assert.equal(h.requests.at(-1).body.refs.length,20);
  assert.match(h.$("#compare-results").textContent,/减少所选/);
  assert.equal(h.action("进入填写卡"),undefined);
});
test("board uses old results until explicit refresh, warns on partial data and opens only original records",async t=>{
  const h=setup(()=>report);t.after(()=>h.root.dispose());
  await h.controller.activate();
  assert.deepEqual(h.requests.map(r=>r.path).sort(),["/api/daily-comparison?date=2026-12-12","/api/taihua-log-reminder","/api/today"]);
  assert.match(h.$("#log-reminder-summary").textContent,/已关闭/);
  await h.controller.refresh();
  assert.equal(h.requests.filter(r=>r.path==="/api/taihua-log-reminder").length,2);
  assert.ok(h.requests.every(r=>!r.method));
  assert.match(h.$("#today-groups").textContent,/待办未取全/);
  assert.match(h.$("#compare-status").textContent,/来源不完整/);
  assert.match(h.$("#compare-results").textContent,/<img>/);
  for (const item of descendants(h.$("#today-groups")).filter(n=>n.tag==="button")) item.events.click();
  assert.deepEqual(h.opened,["task","watch"]);
  await h.$("#compare-live").events.click();
  assert.deepEqual(h.requests.at(-1).body,{expectedRevision:4,instanceId:"pi",date:data.today});
  assert.equal(h.requests.at(-1).csrf,true);
  h.controller.reset();assert.equal(h.$("#compare-results").textContent,"");
});
test("changing dates, leaving and revoked access cannot show stale business results",async t=>{
  let resolve, mode="ok";
  const h=setup(()=>{ if(mode==="denied")throw Object.assign(new Error(),{status:403});
    return mode==="slow" ? new Promise(r=>resolve=r) : report; });
  t.after(()=>h.root.dispose());
  await h.controller.activate();
  mode="denied";await h.controller.refresh();
  assert.equal(h.$("#compare-results").textContent,"");assert.match(h.$("#compare-status").textContent,/无权/);
  mode="slow";const first=h.$("#compare-live").events.click();
  assert.equal(h.$("#compare-live").disabled,true);
  await h.$("#compare-live").events.click();
  h.controller.deactivate();resolve(report);await first;
  assert.equal(h.$("#compare-results").textContent,"");
  assert.equal(h.requests.filter(r=>r.method==="POST").length,1);
});
