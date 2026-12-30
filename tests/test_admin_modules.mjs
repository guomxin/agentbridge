import test from 'node:test';
import assert from 'node:assert/strict';
import { createViewScope, createTimerSlot } from '../agentbridge/admin/static/admin_lifecycle.mjs';
import { createAdminApi, csrfToken, restoreAdminSession } from '../agentbridge/admin/static/admin_request.mjs';
import { createModalController, skillReviewDecision } from '../agentbridge/admin/static/admin_forms.mjs';
import { badge, sessionStateBadge, table, filteredTable, skillReviewQualityHtml, escapeHtml, fmtBytes, fmtDuration, fmtMetric, pendingCoverageHtml, messageLatencyHtml, unifiedConversationHtml } from '../agentbridge/admin/static/admin_presentation.mjs';

test('confirmed workspace cancellations are displayed as an informational count', () => {
  assert.match(badge('observed'), /仅统计/);
  assert.equal(fmtMetric({ metricKey: 'workspace_user_cancelled_count', value: 3 }), '3');
});

test('latency distinguishes missing replies, fast measurements and complete mirror receipts', () => {
  const row = {host: 'nanobot', entry: 'workspace', stage: 'reply', sample_count: 2, unmeasured_count: 3};
  const html = messageLatencyHtml({window_hours: 24, tail_limit: 2048, openclaw_unlinked_replies: 3,
    dispatches: [{host: 'pi', terminal: 5, timeout: 2, unknown: 1}],
    opened: {attempts: 4, succeeded: 3}, rows: [
    {...row, p50_ms: 0, p95_ms: 1500},
    {...row, stage: 'telegram_receipt', p50_ms: null, p95_ms: null, sample_count: 0},
    {...row, host: '<script>', entry: 'telegram', p50_ms: 100, p95_ms: 250},
    {...row, stage: 'quick_query', p50_ms: 2500, p95_ms: 6500}
  ]});
  assert.match(html, /OpenClaw 有 3 条回复缺少可验证的原消息标识/);
  assert.match(html, /NanoBot.*Workspace.*提问入账至回复入账/);
  assert.match(html, /&lt;1 ms.*1.5 秒/);
  assert.match(html, /回复入账至 Telegram 回执[\s\S]*<td>--<\/td><td>--<\/td>/);
  assert.match(html, /快捷待办受理至查询成功[\s\S]*2.5 秒.*6.5 秒/);
  assert.match(html, /读取成功率 75.0%（3\/4）/);
  assert.match(html, /Pi[\s\S]*40.0%（2\/5）[\s\S]*20.0%（1\/5）/);
  assert.doesNotMatch(html, /<script>/);
  assert.equal(messageLatencyHtml(undefined), '');
});

const deferred = () => { let resolve, reject; const promise = new Promise((a,b)=>{resolve=a;reject=b;}); return {promise,resolve,reject}; };
const response = (value, status=200) => ({ok: status < 400, status, json: async()=>value});
function client(fetchImpl, extra={}) {
  const readScope=createViewScope(), accountScope=createViewScope();
  return {readScope,accountScope,api:createAdminApi({fetchImpl,readScope,accountScope,cookieText:()=> 'x=1; agentbridge_admin_csrf=a%2Bb',...extra})};
}
function dialog() {
  const nodes=new Map();
  const select=key=>{
    if(!nodes.has(key)) nodes.set(key,{textContent:'',innerHTML:'',disabled:false,classList:{values:new Set(),toggle(k,on){if(on)this.values.add(k);else this.values.delete(k);}}});
    return nodes.get(key);
  };
  const modal={open:false,showModal(){this.open=true;},close(){this.open=false;}};
  const control=createModalController({modal,select,formData:x=>x});
  const event={preventDefault(){},currentTarget:{value:'synthetic'}};
  return {control,select,modal,event};
}

test('view replacement invalidates tickets and aborts only the previous controller',()=>{
  const scope=createViewScope();const first=scope.capture();const next=scope.begin();
  assert.equal(first.signal.aborted,true);assert.equal(first.current(),false);assert.equal(next.current(),true);
  scope.invalidate();assert.equal(next.current(),false);assert.equal(scope.capture().current(),true);
});
test('stale GET is rejected even when fetch ignores cancellation',async()=>{
  const pending=deferred();const {api,readScope}=client(()=>pending.promise);
  const run=api('/api/users');readScope.begin();pending.resolve(response({items:['old']}));
  await assert.rejects(run,{name:'AbortError'});
});
test('stale 401 cannot sign out the new view or account',async()=>{
  const pending=deferred();const {api,accountScope}=client(()=>pending.promise);
  const run=api('/api/session');accountScope.invalidate();pending.resolve(response({error:{message:'old session'}},401));
  await assert.rejects(run,{name:'AbortError'});
});
test('late network rejection after view replacement is classified as cancellation',async()=>{
  const pending=deferred();const {api,readScope}=client(()=>pending.promise);
  const run=api('/api/users');readScope.invalidate();pending.reject(new Error('old network'));
  await assert.rejects(run,{name:'AbortError'});
});
test('JSON parsing completion is also checked for stale responses',async()=>{
  const body=deferred();const {api,readScope}=client(async()=>({ok:true,json:()=>body.promise}));
  const run=api('/api/users');await Promise.resolve();readScope.invalidate();body.resolve({items:['old']});
  await assert.rejects(run,{name:'AbortError'});
});
test('write executes once, keeps CSRF, and is not canceled by navigation',async()=>{
  let calls=0,options;const pending=deferred();const {api,readScope}=client((_path,o)=>{calls++;options=o;return pending.promise;});
  const run=api('/api/skill-reviews',{method:'POST',body:'{}',headers:{'X-Test':'value'}});readScope.begin();
  assert.equal(options.signal,undefined);assert.equal(options.credentials,'same-origin');
  assert.equal(options.headers['X-AgentBridge-CSRF'],'a+b');assert.equal(options.headers['X-Test'],'value');
  pending.resolve(response({saved:true}));assert.deepEqual(await run,{saved:true});assert.equal(calls,1);
});
test('already submitted write cannot update a different signed-in account',async()=>{
  let calls=0;const pending=deferred();const {api,accountScope}=client(()=>{calls++;return pending.promise;});
  const run=api('/api/skill-reviews',{method:'POST',body:'{}'});accountScope.invalidate();pending.resolve(response({saved:true}));
  await assert.rejects(run,{name:'AbortError'});assert.equal(calls,1);
});
test('domain error shape and malformed JSON fallback remain compatible',async()=>{
  const denied=client(async()=>response({error:{message:'denied',code:'FORBIDDEN'}},403));
  await assert.rejects(denied.api('/api/users'),{message:'denied',code:'FORBIDDEN',status:403});
  const empty=client(async()=>({ok:false,status:502,json:async()=>{throw new SyntaxError('bad');}}));
  await assert.rejects(empty.api('/api/users'),{message:'请求失败 (502)',code:'REQUEST_FAILED',status:502});
  assert.equal(csrfToken('x=1'),'');
});
test('replaced and cleared toast timers cannot run even if callback was already queued',()=>{
  const callbacks=[],canceled=[];const timer=createTimerSlot({schedule:f=>{callbacks.push(f);return callbacks.length;},cancel:id=>canceled.push(id)});
  const seen=[];timer.replace(()=>seen.push('old'),1);timer.replace(()=>seen.push('new'),1);callbacks[0]();callbacks[1]();
  assert.deepEqual(seen,['new']);assert.deepEqual(canceled,[1]);
  timer.replace(()=>seen.push('logout'),1);timer.clear();callbacks[2]();assert.deepEqual(seen,['new']);
});
test('modal blocks duplicate submit while preserving current domain errors',async()=>{
  const {control,select,event}=dialog();const pending=deferred();let calls=0;
  control.open({title:'one',body:'',action:()=>{calls++;return pending.promise;}});
  const first=control.submit(event);await control.submit(event);assert.equal(calls,1);assert.equal(select('#modal-submit').disabled,true);
  pending.reject(new Error('domain'));await first;assert.equal(select('#modal-error').textContent,'domain');assert.equal(select('#modal-submit').disabled,false);
});
test('old modal completion cannot clear errors or unlock replacement submission',async()=>{
  const {control,select,event}=dialog();const first=deferred(),second=deferred();
  control.open({title:'one',body:'',action:()=>first.promise});const old=control.submit(event);
  control.open({title:'two',body:'',action:()=>second.promise});const next=control.submit(event);
  first.reject(new Error('old'));await old;assert.equal(select('#modal-title').textContent,'two');assert.equal(select('#modal-error').textContent,'');assert.equal(select('#modal-submit').disabled,true);
  second.resolve();await next;assert.equal(select('#modal-submit').disabled,false);
});
test('closing a form invalidates its write response before old action changes the UI',async()=>{
  const {control,event,select}=dialog();const pending=deferred();const {api}=client(()=>pending.promise,{submission:()=>control.captureSubmission()});let afterWrite=0;
  control.open({title:'old',body:'',action:async()=>{await api('/api/skill-reviews',{method:'POST',body:'{}'});afterWrite++;control.close();}});
  const run=control.submit(event);control.close();control.open({title:'new',body:'',action:()=>{}});pending.resolve(response({saved:true}));await run;
  assert.equal(afterWrite,0);assert.equal(select('#modal-title').textContent,'new');
});
test('native dialog cancel honors locked forms and clears normal actions',async()=>{
  const {control,event,modal}=dialog();let calls=0;
  control.open({title:'required',body:'',locked:true,action:()=>calls++});control.cancel(event);assert.equal(modal.open,true);
  control.open({title:'normal',body:'',action:()=>calls++});control.cancel(event);assert.equal(modal.open,false);await control.submit(event);assert.equal(calls,0);
});
test('status projections retain unknown and last-confirmed session distinctions',()=>{
  assert.match(badge('outcome_unknown'),/结果未知/);assert.match(sessionStateBadge({state:'active',session_state_basis:'last_confirmed'}),/上次确认有效/);
  assert.match(sessionStateBadge({state:'active',session_state_basis:'check_deferred'}),/登录待核验/);
  assert.match(sessionStateBadge({state:'active',session_state_basis:'real_time'}),/有效/);
  assert.equal(fmtBytes(1024),'1.0 KB');assert.equal(fmtDuration(1000),'1.0 秒');
});
test('pure presentation escapes labels and preserves empty lists',()=>{
  assert.equal(escapeHtml(`<img x="'"> &`),'&lt;img x=&quot;&#39;&quot;&gt; &amp;');
  assert.match(badge('<img onerror=x>'),/&lt;img/);assert.match(table(['x'],[]),/暂无记录/);
  const html=filteredTable(['<script>'],['<tr></tr>'],'<img>', ['unknown']);
  assert.ok(!html.includes('<script>'));assert.ok(html.includes('&lt;img&gt;'));assert.match(html,/结果未知/);
});
test('skill review projection keeps manual and independent evidence separate',()=>{
  assert.match(skillReviewQualityHtml(null),/历史申请/);
  const base={diagnostics:{message:'<img>',checks:[]},diff:[],audience_diff:{added:[],removed:[]},evaluation:null};
  assert.match(skillReviewQualityHtml(base),/不会被标为独立评测通过/);assert.ok(!skillReviewQualityHtml(base).includes('<img>'));
  const text=skillReviewQualityHtml({...base,evaluation:{passed:true,limitations:'synthetic only',scores:{candidate:{passed:1,total:1}},rows:[]}});
  assert.match(text,/语义仍需人工复核/);assert.match(text,/synthetic only/);
});

test('skill review uses the selected modes rather than a mixed report total',()=>{
  const q={diagnostics:{message:'检查',checks:[]},diff:[],audience_diff:{added:[],removed:[]},
    evaluation:{passed:false,limitations:'仅验证所列断言',scores:{candidate:{passed:1,total:2}},rows:[]},
    publication_evidence:{schema:'agentbridge.skill-publication-evidence.v1',shared:{blocked:false,reason:'共用要求通过'},profiles:[
      {profile:'preview',eligible:true,blocked:false,source:'evaluation',evidence:'预览检查通过'},
      {profile:'fill',eligible:false,blocked:true,source:'none',evidence:'填单检查失败'},
    ]}};
  const html=skillReviewQualityHtml(q,['preview']);
  assert.match(html,/本次申请的模式具备发布依据/);
  assert.match(html,/预览检查通过/);
  assert.doesNotMatch(html,/不能批准|manual_quality_reason/);
  assert.match(skillReviewQualityHtml(q,['fill']),/不能批准/);
  q.publication_evidence.shared.blocked=true;
  assert.match(skillReviewQualityHtml(q,['preview']),/不能批准/);
  q.publication_evidence.shared.blocked=false;
  q.publication_evidence.profiles[0].source='sample';
  assert.match(skillReviewQualityHtml(q,['preview']),/manual_quality_reason/);
});

for (const status of [200, 401]) test(`late initial session ${status} cannot clear a newer login`, async () => {
  const pending = deferred();
  const {api, accountScope} = client(() => pending.promise);
  const seen = [];
  const restore = restoreAdminSession({api, accountScope, showLogin:()=>seen.push('login'), showApp:()=>seen.push('app'), showPassword:()=>seen.push('password'), loadView:()=>seen.push('view')});
  accountScope.begin();
  pending.resolve(response({authenticated:false}, status));
  await restore;
  assert.deepEqual(seen, []);
});
test('session restoration handles unauthenticated and required password states', async () => {
  for (const authenticated of [false, true]) {
    const account = {must_change_password:true};
    const {api, accountScope} = client(async()=>response({authenticated,account}));
    const seen=[];
    await restoreAdminSession({api,accountScope,showLogin:()=>seen.push('login'),showApp:a=>{assert.equal(a,account);seen.push('app');},showPassword:()=>seen.push('password'),loadView:()=>seen.push('view')});
    assert.deepEqual(seen, authenticated ? ['app','password'] : ['login']);
  }
});
test('later modal intent rejects an older same-view response even when transport ignores abort', async () => {
  const old = deferred();
  const {api} = client(path=>path==='old'?old.promise:Promise.resolve(response({title:'new'})));
  const intent = createViewScope();
  const first = api('old',{signal:intent.begin().signal});
  const next = await api('new',{signal:intent.begin().signal});
  old.resolve(response({title:'old'}));
  await assert.rejects(first,{name:'AbortError'});
  assert.equal(next.title,'new');
});

test('approval shows frozen human review problems separately without changing automatic publication evidence',()=>{
  const q={diagnostics:{message:'检查',checks:[]},diff:[],audience_diff:{added:[],removed:[]},
    evaluation:{passed:true,limitations:'仅验证断言',scores:{candidate:{passed:1,total:1}},
      cases:[{profile:'preview'}],rows:[{key:'0:0:candidate',variant:'candidate',case:0,prompt:'明天补测试',output:'明天补测试，提升稳定性。',passed:true,model:'frozen-model',checks:[]}],
      reviews:{'0:0:candidate':{status:'problem',note:'<img src=x onerror=alert(1)> 不要补效果。',version:1}}},
    publication_evidence:{schema:'agentbridge.skill-publication-evidence.v1',shared:{blocked:false,reason:''},profiles:[
      {profile:'preview',eligible:true,blocked:false,source:'evaluation',evidence:'所列断言通过'},
    ]}};
  const before=structuredClone(q),html=skillReviewQualityHtml(q,['preview']);
  assert.match(html,/候选版本：1\/1/);
  assert.match(html,/提交时人工复核：0 项可接受，1 项有问题，0 项未复核/);
  assert.match(html,/人工复核：有问题/);
  assert.match(html,/本次申请冻结的输出，不改变自动断言成绩/);
  assert.match(html,/&lt;img src=x onerror=alert\(1\)&gt; 不要补效果。/);
  assert.doesNotMatch(html,/<img|不能批准|name="review_status"|name="review_note"/);
  assert.deepEqual(q,before,'rendering frozen evidence cannot mutate the report or publication decision');
});

test('approval distinguishes old unrecorded human reviews from new unreviewed outputs',()=>{
  const q={diagnostics:{message:'检查',checks:[]},diff:[],audience_diff:{added:[],removed:[]},
    evaluation:{passed:true,limitations:'合成文字',scores:{candidate:{passed:1,total:1}},
      rows:[{key:'0:0:candidate',variant:'candidate',prompt:'测试',output:'完成',passed:true}]}};
  let html=skillReviewQualityHtml(q);
  assert.match(html,/提交时人工复核未记录；不能据此判断是否已人工检查/);
  assert.match(html,/人工复核：未记录/);
  assert.doesNotMatch(html,/人工复核：可接受/);
  q.evaluation.reviews={};html=skillReviewQualityHtml(q);
  assert.match(html,/0 项可接受，0 项有问题，1 项未复核/);
  assert.match(html,/人工复核：未复核/);
  q.evaluation.reviews={'0:0:candidate':{status:'unexpected',note:'缺少明确判断'}};
  html=skillReviewQualityHtml(q);assert.match(html,/1 项未记录/);assert.match(html,/人工复核：未记录/);
});

test('frozen approval shows its report identifier and excludes skipped rows from review',()=>{
  const q={diagnostics:{message:'',checks:[]},diff:[],audience_diff:{added:[],removed:[]},
    evaluation:{job_id:'report-B',passed:true,limitations:'',scores:{},reviews:{'candidate':{status:'acceptable'}},
      cases:[{prompt:'整理成周报',profile:'preview'}],
      rows:[{key:'candidate',case:0,variant:'candidate',output:'明天补测试',passed:true},
        {case:0,variant:'published',passed:false,skipped:'线上版本无此模式'}]}};
  const html=skillReviewQualityHtml(q);
  assert.match(html,/提交时的评测报告：report-B/);
  assert.match(html,/1 项可接受，0 项有问题，0 项未复核，1 项已跳过/);
  assert.match(html,/整理成周报 · 已跳过<\/summary><p>线上版本无此模式/);
});

test('approval renders only server-scoped frozen candidate problems for explicit acceptance',()=>{
  const q={diagnostics:{message:'检查',checks:[]},diff:[],audience_diff:{added:[],removed:[]},
    candidate_problems:[
      {row_key:'0:0:candidate',profile:'preview',kind:'output',case:0,repeat:0,note:'<img>补写了原文没有的效果。'},
      {row_key:'0:2:candidate',profile:'fill',kind:'trigger',case:2,repeat:0,note:'触发范围过宽。'},
    ],evaluation:{passed:true,limitations:'合成文字',scores:{candidate:{passed:3,total:3}},cases:[{profile:'preview'},{profile:'fill'},{profile:'fill'}],
      rows:[
        {key:'0:0:candidate',variant:'candidate',case:0,prompt:'计划修复',output:'<script>计划修复并提高稳定性',passed:true},
        {key:'0:1:candidate',variant:'candidate',case:1,prompt:'填单',output:'未申请模式的输出',passed:true},
        {key:'0:2:candidate',variant:'candidate',case:2,prompt:'查询',output:'true',passed:true},
        {key:'0:0:without_skill',variant:'without_skill',case:0,prompt:'计划修复',output:'基线回答',passed:true},
      ],reviews:Object.fromEntries(['0:0:candidate','0:1:candidate','0:2:candidate','0:0:without_skill'].map(key=>[key,{status:'problem'}]))}};
  const before=structuredClone(q),html=skillReviewQualityHtml(q,['preview'],{canReview:true});
  assert.match(html,/本次申请的候选问题（2 项）/);
  assert.equal((html.match(/name="problem_resolution_/g)||[]).length,2);
  assert.match(html,/共用适用场景判断/);
  assert.match(html,/&lt;img&gt;补写了原文没有的效果/);
  assert.match(html,/&lt;script&gt;计划修复并提高稳定性/);
  assert.ok(html.includes('计划修复\n&lt;script&gt;计划修复并提高稳定性'));
  assert.doesNotMatch(html,/<img>|<script>/);
  assert.deepEqual(q,before,'rendering preserves frozen evidence');
  q.problem_resolutions={'0:0:candidate':'本次接受 <限定> 范围','0:2:candidate':'保留人工选择'};
  const readonly=skillReviewQualityHtml(q,['preview']);
  assert.doesNotMatch(readonly,/name="problem_resolution_/);
  assert.match(readonly,/管理员接受理由/);
  assert.match(readonly,/本次接受 &lt;限定&gt; 范围/);
  assert.match(readonly,/候选版本：3\/3/);
});

test('admin displays a skipped historical control from frozen rows without changing its stored score',()=>{
  const evaluation = {passed:true, scores:{published:{passed:0,total:1}},
    display_scores:{published:{passed:0,total:0,skipped:1}}, cases:[{kind:'trigger',profile:'detail'}],
    rows:[{case:0,variant:'published',passed:false,skipped:'旧版本无此模式'}]};
  const q={evaluation,diagnostics:{checks:[],message:''},diff:[],audience_diff:{added:[],removed:[]}};
  const html=skillReviewQualityHtml(q,['detail']);
  assert.match(html,/未测 · 实测 0 · 已跳过 1/);
  assert.match(html,/原报告汇总 0\/1/);
  assert.match(html,/助手级适用判断/);
  assert.deepEqual(evaluation.scores.published,{passed:0,total:1});
});

test('approval requires every frozen problem reason while return and rejection remain usable',()=>{
  const problems=[{row_key:'0:0:candidate'},{row_key:'0:2:candidate'}];
  const values=new Map([['decision','approve'],['reason','核对完毕'],['reviewed_tests','on'],['problem_resolution_0','  限定范围可接受  ']]);
  assert.throws(()=>skillReviewDecision(values,'request',problems),/第 2 项候选问题/);
  values.set('problem_resolution_1',' '.repeat(20));
  assert.throws(()=>skillReviewDecision(values,'request',problems),/第 2 项候选问题/);
  values.set('problem_resolution_1','x'.repeat(1001));
  assert.throws(()=>skillReviewDecision(values,'request',problems),/1 至 1000 字/);
  values.set('problem_resolution_1','已核对共用范围');
  const result=skillReviewDecision(values,'request',problems);
  assert.deepEqual(result.problem_resolutions,{'0:0:candidate':'限定范围可接受','0:2:candidate':'已核对共用范围'});
  assert.equal(result.reviewed_tests,true);
  assert.equal(result.request_id,'request');
  for(const decision of ['changes_requested','rejected']){
    values.set('decision',decision);values.delete('problem_resolution_1');
    assert.equal(skillReviewDecision(values,'request',problems).problem_resolutions,undefined);
  }
  values.set('decision','approve');
  assert.equal(skillReviewDecision(values,'legacy').problem_resolutions,undefined,'old requests with no known problems remain compatible');
});

test('skill reviews distinguish proposed changes from live assignment conflicts and keep return available',async()=>{
  const {skillAssignmentCheckHtml, skillReviewChoicesHtml}=await import('../agentbridge/admin/static/admin_skill_reviews.mjs');
  const frozen = {diagnostics:{message:'',checks:[]},diff:[],audience_diff:{added:['bob'],removed:[],
    profile_changes:[{subject:'<alice>',before:['preview'],after:['fill','preview']}]}};
  const quality = skillReviewQualityHtml(frozen);
  assert.match(quality,/相对提交时的分配.*bob/);
  assert.match(quality,/拟调整 &lt;alice&gt; 的模式，从 preview 改为 fill、preview/);
  const previous={profiles:['preview','fill'],source_id:'source_a',detail:'standard'};
  const changed={blocked:true,reason:'分配已变化，不能批准',changes:[
    {subject:'<alice>',submitted:previous,current:{profiles:['preview'],source_id:'source_b',detail:'brief'}},
    {subject:'bob',submitted:previous,current:null}]};
  const html = skillAssignmentCheckHtml(changed);
  assert.match(html,/提交时分配.*当前分配/);
  assert.match(html,/&lt;alice&gt;.*preview、fill.*source_a.*标准.*preview.*source_b.*简要/);
  assert.match(html,/bob.*未分配/);
  assert.doesNotMatch(html,/<alice>/);
  const legacy={blocked:true,reason:'旧申请缺少提交时的分配记录',changes:[]};
  assert.match(skillAssignmentCheckHtml(legacy),/旧申请/);
  for(const check of [legacy,changed,undefined]){
    const choices=skillReviewChoicesHtml(check);
    assert.match(choices,/退回修改.*拒绝/s);
    assert.doesNotMatch(choices,/approve|reviewed_tests/);
  }
  assert.equal(skillAssignmentCheckHtml({blocked:false}),"");
  assert.match(skillReviewChoicesHtml({blocked:false}),/通过并发布/);
});

test('release simulations separate untested cases and block approval if the evidence has changed',async()=>{
  const {skillSimulationHtml, skillReviewChoicesHtml}=await import('../agentbridge/admin/static/admin_skill_reviews.mjs');
  const report = {reasons:['shared','business'],version:'1.0.2',profiles:[{profile:'<restricted>',cases:[
    {key:'explicit',status:'untested'}, {key:'unassigned',status:'failed'}, {key:'outdated',status:'passed'}]}]};
  const html=skillSimulationHtml({routing_simulation:report,evaluation:{cases:[{kind:'trigger',expected_trigger:true}]}},'模拟未通过<原因>');
  assert.match(html,/共享、涉及业务 · 目标版本 1.0.2/);
  assert.match(html,/&lt;restricted&gt; · 通过 1 项，未通过 1 项，未测 1 项/);
  assert.match(html,/未分配时拒绝 · 未通过/);
  assert.match(html,/按指定版本和模式选中 · 未测/);
  assert.match(html,/应该触发 1，不应触发 未测/);
  assert.match(html,/未调用下游/);
  assert.match(html,/模拟未通过&lt;原因&gt;/);
  assert.doesNotMatch(html,/<restricted>|<原因>/);
  assert.match(skillSimulationHtml({routing_simulation:null}),/个人纯文字使用/);
  assert.match(skillSimulationHtml({}),/未记录/);
  const choices=skillReviewChoicesHtml({blocked:false},'模拟结果已变化');
  assert.doesNotMatch(choices,/approve|reviewed_tests/);
  assert.match(choices,/退回修改.*拒绝/s);
});

test('skill reviews keep pending visible and history can load further pages and retry failures',async()=>{
  const {renderSkillReviewList}=await import('../agentbridge/admin/static/admin_skill_reviews.mjs');
  const nodes=new Map();
  const content={innerHTML:'',querySelector(key){if(!nodes.has(key))nodes.set(key,{innerHTML:'',textContent:'',hidden:false,disabled:false,setAttribute(){},querySelectorAll(){return [];}});return nodes.get(key);}};
  const calls=[],errors=[];
  const row=(id,state)=>({request_id:id,state,owner_subject:'alice',name:'文字助手',draft_revision:1,audience:['alice'],created_at:'2026-11-07T00:00:00Z'});
  let fail=false;
  const api=async path=>{calls.push(path);const q=new URL(path,'http://fixture').searchParams;
    if(fail)throw Error('暂时无法读取');
    return q.get('state')==='pending'?{items:[row('pending','submitted')]}:q.has('cursor')?{items:[row('old','withdrawn'),row('older','rejected')]}:{items:[row('old','withdrawn')],next_cursor:'next+/='};
  };
  await renderSkillReviewList({content,api,openReview:async()=>{},onError:e=>errors.push(e)});
  assert.match(nodes.get('#review-rows').innerHTML,/待审批/);assert.equal(nodes.get('#review-more').hidden,true);
  await nodes.get('#review-history').onclick();assert.equal(nodes.get('#review-more').hidden,false);
  fail=true;await nodes.get('#review-more').onclick();assert.match(nodes.get('#review-list-status').textContent,/暂时无法/);assert.equal(nodes.get('#review-more').disabled,false);
  fail=false;await nodes.get('#review-more').onclick();
  assert.match(calls.at(-1),/cursor=next%2B%2F%3D/);
  assert.equal(nodes.get('#review-more').hidden,true);assert.match(nodes.get('#review-list-status').textContent,/2 项/);
  assert.equal(errors.length,1);
});

function replaceableSkillReviewContent() {
  const nodes=new Map();let html='';
  return {nodes,get innerHTML(){return html;},set innerHTML(value){
    html=value;nodes.clear();
    if(value.includes('review-pending'))for(const key of ['pending','history','more','rows','list-status','metrics'])
      nodes.set('#review-'+key,{innerHTML:'',textContent:'',hidden:false,disabled:false,setAttribute(){},querySelectorAll(){return [];}});
  },querySelector:key=>nodes.get(key)||null};
}

test('leaving skill reviews while the first read is pending preserves cancellation instead of throwing during cleanup',async()=>{
  const {renderSkillReviewList}=await import('../agentbridge/admin/static/admin_skill_reviews.mjs');
  const pending=deferred(),content=replaceableSkillReviewContent();
  const {api,readScope}=client(()=>pending.promise);
  const run=renderSkillReviewList({content,api,openReview:async()=>{},onError(){}});
  readScope.begin();content.innerHTML='<p>新页面</p>';
  pending.resolve(response({items:[]}));
  await assert.rejects(run,{name:'AbortError'});
  assert.equal(content.innerHTML,'<p>新页面</p>');
});

test('a canceled history page read cannot change controls in a newly rendered review list',async()=>{
  const {renderSkillReviewList}=await import('../agentbridge/admin/static/admin_skill_reviews.mjs');
  const pending=deferred(),content=replaceableSkillReviewContent(),errors=[];
  let reads=0;
  const {api,readScope}=client(()=>++reads===1?Promise.resolve(response({items:[]})):pending.promise);
  await renderSkillReviewList({content,api,openReview:async()=>{},onError:error=>errors.push(error)});
  const loading=content.nodes.get('#review-history').onclick();
  readScope.begin();content.innerHTML='<button id="review-pending">另一个审批视图</button>';
  const replacement=content.nodes.get('#review-pending');replacement.disabled=true;
  const replacementStatus=content.nodes.get('#review-list-status');replacementStatus.textContent='新视图正在加载';
  pending.reject(Error('旧请求网络失败'));
  await loading;
  assert.equal(errors.length,1);assert.equal(errors[0].name,'AbortError');
  assert.equal(replacement.disabled,true);
  assert.equal(replacementStatus.textContent,'新视图正在加载');
});

test('OA diagnostics separate query coverage, unsupported observations and missing nodes', () => {
  const html = pendingCoverageHtml({
    operation_limit: 2048, query_limit: 64, window_hours: 24, query_count: 4,
    complete_count: 2, partial_count: 1, invalid_count: 1, observation_count: 5,
    candidate_count: 0, unknown_count: 0, unsupported_count: 5, unknown_node_count: 5,
    rows: [{template: "采购类", registered_node: "—", observed_node: "未判定",
      outcome: "unsupported", reason: "未匹配模板规则<script>", count: 5, title: "private-title"}]
  });
  assert.match(html, /完整 2 次，未取全 1 次/);
  assert.match(html, /跨查询重复计数。未支持 5 项次/);
  assert.match(html, /实际节点未判定 5 项次/);
  assert.match(html, /采购类.*未判定.*未支持.*未匹配模板规则&lt;script&gt;/);
  assert.doesNotMatch(html, /private-title|<script>/);
  assert.equal(pendingCoverageHtml(undefined), "");
});

test('unified conversation panel renders TTFT P50/P95 columns and displays -- for non-streaming hosts', () => {
  const html = unifiedConversationHtml({
    window_hours: 24,
    total_turns: 4,
    switches_24h: 1,
    by_entry: [
      {
        host: 'pi', channel: 'web', turns: 2, answered: 2, stopped: 0, expired: 0, retries: 0,
        ttft_p50_ms: 420, ttft_p95_ms: 1200, ttft_samples: 2,
        e2e_p50_ms: 1800, e2e_p95_ms: 3000, queue_p95_ms: 80,
      },
      {
        host: 'openclaw', channel: 'web', turns: 2, answered: 2, stopped: 0, expired: 0, retries: 0,
        ttft_p50_ms: null, ttft_p95_ms: null, ttft_samples: 0,
        e2e_p50_ms: 2100, e2e_p95_ms: 2500, queue_p95_ms: 120,
      },
    ],
  });
  assert.match(html, /<th[^>]*>首字 P50<\/th><th[^>]*>首字 P95<\/th>/);
  assert.match(html, /<td>pi<\/td><td>web<\/td>[\s\S]*<td>420 ms<\/td><td>1.2 秒<\/td>/);
  assert.match(html, /<td>openclaw<\/td><td>web<\/td>[\s\S]*<td>--<\/td><td>--<\/td><td>2.1 秒<\/td>/);
});

test('legacy task impact separates expired inputs from live and uncertain tasks', async () => {
  const {taskImpactText, renderSkillUsage} = await import('../agentbridge/admin/static/admin_skill_reviews.mjs');
  const counts = {total: 33, active: 3, waiting: 2, expired: 14, unsubmitted: 13, succeeded: 10, unknown: 1};
  const text = taskImpactText(counts);
  assert.match(text, /等待用户 2 个，执行中 1 个/);
  assert.match(text, /已过期 14 个，结果待核实 1 个/);
  assert.match(text, /其他已结束 5 个/);
  assert.match(text, /13 个任务的核对卡已过期，未提交/);
  assert.doesNotMatch(taskImpactText({...counts, unsubmitted: 0}), /未提交/);
  assert.doesNotMatch(taskImpactText({total: 1, active: 0, unknown: 0}), /undefined|NaN|未提交/);
  assert.equal(taskImpactText(null), '任务统计不可用');
  const usage = renderSkillUsage({loads: 1, groups: [{skill_id:'oa-pending', profile:'single', version:'1.5.2',
    host:'pi', channel:'workspace', loads:1, rejected:0, partial_reads:0, empty_reads:0, optional_reads:0,
    mean_elapsed_ms:null, waiting:2, succeeded:3, failed:4, expired:5, unknown:6, other:7}]});
  assert.match(usage, /2 \/ 3 \/ 5 \/ 6 \/ 4 \/ 7/);
});

test("server task controls show all-history counts, scope and paging even with no rows", async () => {
  const {taskPageControls} = await import("../agentbridge/admin/static/admin_presentation.mjs");
  const page = {matched:311,total:311,offset:0,limit:300,counts:{outcome_unknown:11}};
  const html = taskPageControls(page,"",null);
  assert.match(html,/全部历史任务/);
  assert.match(html,/结果未知（11）/);
  assert.match(html,/data-task-offset="300" >下一页/);
  const last = taskPageControls({...page,offset:300},"",null);
  assert.match(last,/301–311/);
  assert.match(last,/disabled>下一页/);
  const empty = taskPageControls({...page,matched:0},"waiting_user",{skill:"<script>",version:"1",profile:"review"});
  assert.match(empty,/没有匹配任务/);
  assert.match(empty,/waiting_user" selected/);
  assert.doesNotMatch(empty,/<script>/);
});

test("expiry components, unknown review reasons and receipt denominators are read only", async () => {
  const {taskPageControls,taskReason} = await import("../agentbridge/admin/static/admin_presentation.mjs");
  const {renderSkillUsage} = await import("../agentbridge/admin/static/admin_skill_reviews.mjs");
  const page = {matched:3,total:10,offset:0,limit:300,counts:{expired:9},
    expiry:{input_expired:4,created_only:3,other_expired:2}};
  const html = taskPageControls(page,"created_only",null);
  assert.match(html,/已过期（9）/);
  assert.match(html,/value="created_only" selected>过期 · 仅创建任务（3）/);
  assert.match(html,/无法据此判断/);
  assert.match(taskReason({created_only:true}),/未进入业务操作/);
  assert.match(taskReason({review_category:"需人工确认",review_reason:"需恢复登录"}),/需人工确认 · 需恢复登录/);
  const usage = renderSkillUsage({loads:3, tasks:2, first_load:"2026-12-01",last_load:"2026-12-02",
    groups:[{loads:3,presented:1,version:'2.0',rejected:0,tasks:2,mean_elapsed_ms:3000,timed_tasks:1,created_only:1}]});
  assert.match(usage,/最近 3 条加载记录，关联 2 个任务/);
  assert.match(usage,/3 \/ 0 \/ 1/);
  assert.match(usage,/3.0 秒（1 条）/);
  assert.match(usage,/没有凭据时无法判断/);
  assert.doesNotMatch(usage,/undefined|NaN/);
});
