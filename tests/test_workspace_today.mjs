import test from 'node:test';
import assert from 'node:assert/strict';
import {createToday, dayIntent} from '../agentbridge/workspace/static/workspace_today.mjs';
import {workspaceViewPath} from '../agentbridge/workspace/static/workspace_request.mjs';
import {createLifecycle} from '../agentbridge/workspace/static/workspace_lifecycle.mjs';
import {createDocument, descendants} from './workspace_dom_fixture.mjs';

const data = {today:"2026-12-12",observedAt:"2026-12-12T00:00:00Z", waiting:{items:[{taskId:"task",title:"原任务"}]},
  pending:{status:"partial",items:[]},changes:{available:true,items:[{watchId:"watch",title:"变化记录"}]},review:{items:[]}};
const report = {date:data.today,readOnly:true, status:"partial",sources:[{status:"partial",label:"OA",count:1}],
  counts:{linked:0,candidate:0,unmatched:1},items:[{state:"unmatched",oa:[{collection:"done",title:"<img>"}],logs:[]}]};
function setup(handler) {
  const document=createDocument(), root=createLifecycle().scope(), nodes=new Map(), opened=[], requests=[];
  const $=id=>{if(!nodes.has(id)) nodes.set(id,document.createElement("div"));return nodes.get(id);};
  const controller=createToday({document,$,getScope:()=>root,selection:()=>({revision:4,default_instance_id:"pi"}),
    request:async(path,scope,opt)=>{
      requests.push({path, ...opt});
      if(path==="/api/taihua-log-reminder") return {enabled:false,backgroundAllowed:false,canConfigure:true,
        workspace:true,time:"17:30",telegramEndpointId:null,telegramAvailable:false,telegramOptions:[],version:0};
      return path==="/api/today"?data:handler(opt);
    },
    openTask:id=>opened.push(id),openWatch:id=>opened.push(id)});
  return {controller,$,root,opened,requests};
}

test("closed self-service phrases do not consume custom or write requests",()=>{
  assert.equal(dayIntent("打开今日清单"),"today");
  assert.equal(dayIntent("对照今天的工作日志"),"compare");
  assert.equal(dayIntent("帮我看看今天做了哪些工作，还有哪些没写进工作日志。"),"compare");
  for(const q of ["对照今天的工作日志并提交","打开今日清单并办理","查询某人的工作日志","今天日志填了没有？"]) assert.equal(dayIntent(q),null);
  for(const path of ["/api/today","/api/daily-comparison?date=2026-12-12"]) assert.match(workspaceViewPath(path,"pi"),/view_instance=pi/);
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
