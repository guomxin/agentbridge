import test from 'node:test';
import assert from 'node:assert/strict';
import {mkdtempSync, rmSync} from 'node:fs';
import {tmpdir} from 'node:os';
import {join} from 'node:path';
import {referenceFixture} from './support/reference-reply-fixture.mjs';
import {TimelineLocalStore} from '../lib/timeline-storage.js';
import {businessSkillContext, boundSkillToolGuard, rememberSkillBinding, captureWorkLogDraft, releaseSkillRun} from '../lib/business-skills.js';
import {unavailableRead} from '../lib/telegram-skill-reply.js';

function fixture(t) {
  const home = mkdtempSync(join(tmpdir(), 'private-skill-'));
  const h = referenceFixture(home);
  const diagStore = new TimelineLocalStore(join(home, 'turn-diagnostics'));
  h.stores.push(diagStore);
  h.diagStore = diagStore;
  h.reference.diagnosticsStore = diagStore;
  t.after(() => { h.close(); rmSync(home, {recursive:true, force:true}); });
  const prompt = '请查询本人的合成日志。';
  const ctx = { SessionKey:h.sessionKey, MessageSid:'17', BodyForCommands:prompt, RawBody:prompt,
    From:'telegram:1001', AccountId:'default', ChatType:'direct', OriginatingChannel:'telegram',
    Provider:'telegram', ChatId:'1001', To:'telegram:1001', OriginatingTo:'1001', SenderId:'1001' };
  h.event = { ctx, sessionKey:h.sessionKey, sendPolicy:'allow', sourceReplyDeliveryMode:'message_tool_only',
    suppressUserDelivery:true, runId:'synthetic-run' };
  h.catalog = {items:[], routing:{schema:'agentbridge.skill-routing.v1',kind:'direct',
    log_request:{source_id:'sample',start_date:'2026-10-01',end_date_exclusive:'2026-10-02',owner_id:'7'}}};
  h.extraTool = async (name,args) => name==='agentbridge_skill_catalog' && args.selection_request===prompt ? h.catalog : undefined;
  h.runs=[];
  h.contextRead = {...h.context(),runId:'model-run'};
  h.resolveReply = () => [{role:'assistant',stopReason:'stop',content:[{type:'text',text:'查询摘要 <合成> & 核实'}]}];
  h.start=async()=>{
    const already=await h.hooks.reply_dispatch(h.event,{abortSignal:h.signal});
    if(already?.handled)return already;
    await businessSkillContext(h.router.resolveToolContext(),prompt,{router:h.router,context:h.contextRead});
    if(!h.reference.bindRead(h.contextRead,prompt))return;
    h.runs.push(h.contextRead.runId);
    return true;
  };
  h.end = () => h.reference.finishRead({success:true,messages:h.resolveReply()},h.contextRead);
  h.receive('17',prompt);
  h.fire = async () => (await h.start())===true ? h.end() : undefined;
  return h;
}
test('message-only DM: original scoped runtime, no message tool, one bound receipt, once only', async t=>{
  const h=fixture(t);
  assert.equal(await h.start(),true);
  assert.ok(boundSkillToolGuard(h.router,h.contextRead,h.router.resolveToolContext(),'message',{}));
  await Promise.all([h.end(),h.end()]);
  await h.fire();
  assert.equal(h.runs.length,1);
  assert.equal(h.sends.length,1);
  assert.equal(h.sends[0].to,'1001');
  assert.equal(h.sends[0].replyToId,'17');
  assert.equal(h.sends[0].text,'查询摘要 &lt;合成&gt; &amp; 核实');
  assert.equal(h.projections.length,1);
  assert.equal(h.referenceStore.entries()[0].value.state,'sent');
  assert.equal(h.referenceStore.entries()[0].value.text,undefined);
});
test('finalization cannot consume the wrong turn or a prior model answer',async t=>{
  const h=fixture(t);
  assert.equal(await h.start(),true);
  await h.reference.finishRead({success:true,messages:h.resolveReply()},{...h.contextRead,runId:'other'});
  assert.equal(h.sends.length,0);
  h.resolveReply=()=>[{role:'assistant',stopReason:'stop',content:[{type:'text',text:'old'}]},{role:'toolResult'}];
  await h.end();
  assert.equal(h.sends[0].text,unavailableRead);
});
test('automatic mode stays in the original dispatcher while unverified routes never dump model text',async t=>{
  const h=fixture(t);
  h.event.sourceReplyDeliveryMode='automatic';
  assert.equal(await h.fire(),undefined);
  assert.equal(h.sends.length,0);
  h.contextRead.runId='fresh';
  h.event.sourceReplyDeliveryMode='message_tool_only';
  // Legacy/unverified catalog without agentbridge.skill-routing.v1 must not emit arbitrary model text.
  h.catalog={items:[]};
  assert.equal(await h.fire(),undefined);
  assert.equal(h.runs.length,0); assert.equal(h.sends.length,0);
});
for (const [reason,patch] of Object.entries({
  denied:{sendPolicy:'deny'}, room:{ctx:{InboundEventKind:'room_event'}}, child:{ctx:{ParentSessionKey:'other'}},
  quoted:{ctx:{ReplyToBody:'quoted'}}, different:{ctx:{OriginatingTo:'2002'}}, stale:{ctx:{RawBody:'unrelated'}},
  command:{ctx:{CommandSource:'native'}}, audio:{inboundAudio:true}, tail:{isTailDispatch:true},
  cross:{shouldRouteToOriginating:true, originatingTo:'2002', originatingChannel:'telegram'},
})) test('no private read for '+reason,async t=>{
  const h=fixture(t);h.event={...h.event,...patch,ctx:{...h.event.ctx,...patch.ctx}};
  await h.fire();assert.equal(h.runs.length,0);assert.equal(h.sends.length,0);
});
for(const kind of ['reset','denial','change','abort','superseded']) test('recheck original owner after model '+kind,async t=>{
  const h=fixture(t); const ctrl=new AbortController(); h.signal=ctrl.signal;
  assert.equal(await h.start(),true); { if(kind==='reset')h.sessionId='new';
    if(kind==='change')h.token='changed';
    if(kind==='denial')h.policy='deny';
    if(kind==='abort')ctrl.abort();
    if(kind==='superseded')h.receive('18','下一条');
  }
  await h.end();assert.equal(h.runs.length,1);assert.equal(h.sends.length,0);
});
test('empty or unsafe model finals never become raw messages or invented successes',async t=>{
  for(const invalid of [[],[{role:'toolResult'}],...[{type:'text',text:'NO_REPLY'},
      {type:'toolCall',name:'message'},{type:'thinking',text:'hidden'},{type:'text',text:'MEDIA: secret'}]
      .map(v=>[{role:'assistant',content:[v],stopReason:'stop'}])]){
    const h=fixture(t);h.resolveReply=()=>invalid;
    await h.fire(); assert.equal(h.sends[0].text,unavailableRead);assert.equal(h.runs.length,1);
  }
});
test('lost receipt cannot be reported as delivered or resent',async t=>{
  const h=fixture(t);h.sendBehavior=()=>{throw Error('uncertain');};
  assert.equal(await h.fire(),false);await h.fire();
  assert.equal(h.sends.length,1);assert.equal(h.runs.length,1);assert.equal(h.projections.length,0);
});

for (const mode of ['preview','empty','waiting','unrelated']) {
  test('private work-log delivery requires this run’s authoritative result: '+mode, async t => {
    const h=fixture(t);
    h.catalog.routing={schema:'agentbridge.skill-routing.v1',kind:'ordinary'};
    assert.equal(await h.start(),true);
    const identity=h.router.resolveToolContext();
    const profile=mode==='preview'?'preview':'fill';
    rememberSkillBinding(h.router,h.contextRead,identity,{status:'succeeded',binding_id:'original',skill_id:'oa-work-log',profile});
    const plan={taskId:'t',planId:'p',state:mode==='waiting'?'waiting_user':'succeeded',
      ...(mode==='empty'?{effectOutcome:'no_effect',terminalReason:'no_eligible_source_items',
        emptyWorkLog:{profile,message:'没有可填报事项'}}:{resultProjection:{schemaVersion:'agentbridge.plan-result-projection.v1',
        visibility:'user_private',kind:'private_draft',result:{draft:'核实过的草稿'}}})};
    captureWorkLogDraft(h.router,h.contextRead,identity,mode==='unrelated'?'wrong':'t',{structuredContent:{plan}});
    await h.end(); await h.end();
    assert.equal(h.sends.length, ['preview','empty'].includes(mode)?1:0);
    if(h.sends.length) {
      assert.equal(h.sends[0].replyToId,'17');
      assert.equal(h.sends[0].payload.text,mode==='preview'?'核实过的草稿':'没有可填报事项');
    }
  });
}

test('a new fill receives only the original empty projection, never a model response or a second card', async t=>{
  const h=fixture(t);
  const text='把我在 2026 年 8 月 29 日的 OA 已办和已发填成 1 小时工作日志，先给我填写卡核对，不提交。';
  h.event.ctx.RawBody=h.event.ctx.BodyForCommands=text;
  h.extraTool=async name=>name==='agentbridge_host_task_continuation_resolve'?{status:'new'}:undefined;
  h.receive('17',text);
  assert.equal(await h.hooks.reply_dispatch(h.event,{}),undefined);
  assert.equal(h.reference.bindRead(h.contextRead,text),undefined);
  const identity=h.router.resolveToolContext();
  rememberSkillBinding(h.router,h.contextRead,identity,{status:'succeeded',binding_id:'new',skill_id:'oa-work-log',profile:'fill'});
  const plan={taskId:'t',planId:'p',state:'succeeded',effectOutcome:'no_effect',terminalReason:'no_eligible_source_items',
    emptyWorkLog:{profile:'fill',message:'0 条，未生成填写卡'}};
  captureWorkLogDraft(h.router,h.contextRead,identity,'t',{structuredContent:{plan}});
  await h.end();await h.end();
  assert.equal(h.sends.length,1);assert.equal(h.sends[0].payload.text,'0 条，未生成填写卡');
  assert.equal(h.sends[0].replyToId,'17');
});

for (const effect of ['read','write']) test('text composition delivery requires a verified read preload: '+effect, async t=>{
  const h=fixture(t), args={skill_id:'synthetic-weekly',expected_version:'1.0.0',profile:'use'};
  h.catalog={items:[{id:args.skill_id,assigned:true,version:'1.0.0',profiles:{use:{available:true}}}],
    routing:{schema:'agentbridge.skill-routing.v1',kind:'ordinary',preload:args}};
  const catalog=h.extraTool;
  h.extraTool=async(name,input)=>name==='agentbridge_skill_get'?{status:'succeeded',binding_id:'current',version:'1.0.0',
    skill_id:args.skill_id,profile:'use',loaded_resources:['SKILL.md'],optional_resources:[],content:'本轮周报',
    execution:{effects:[effect],capabilities:[]}}:catalog(name,input);
  await h.fire();
  assert.equal(h.sends.length, effect==='read'?1:0);
  for(const name of ['message','openclawmessage'])
    assert.ok(boundSkillToolGuard(h.router,h.contextRead,h.router.resolveToolContext(),name,{}));
});

for (const kind of ['ordinary', 'direct', 'disabled']) {
  test('message-only DM declares host as unique sender for verified ' + kind + ' turns (Q1/Q3/Q4/Q10/Q14)', async t => {
    const h = fixture(t);
    h.catalog = { items: [], routing: { schema: 'agentbridge.skill-routing.v1', kind, context: '合成路由' } };
    assert.equal(await h.start(), true);
    const block = h.hooks.before_tool_call(
      { toolName: 'message', toolCallId: 'blocked-call-1', sessionKey: h.sessionKey, runId: h.contextRead.runId, params: { action: 'send' } },
      { sessionKey: h.sessionKey, runId: h.contextRead.runId, toolCallId: 'blocked-call-1' },
    );
    assert.equal(block?.block, true);
    // Even if a blocked toolCall appeared in transcript, no real platform call occurred.
    h.resolveReply = () => [
      { role: 'user', content: '请原样复制这句话' },
      { role: 'assistant', stopReason: 'toolUse', content: [{ type: 'toolCall', id: 'blocked-call-1', name: 'message' }] },
      { role: 'toolResult', toolName: 'message', toolCallId: 'blocked-call-1', isError: true, content: [{ type: 'text', text: 'blocked' }] },
      { role: 'assistant', stopReason: 'stop', content: [{ type: 'text', text: '联调已完成，测试还没补。' }] },
    ];
    assert.equal(await h.end(), true);
    assert.equal(await h.end(), undefined);
    // Duplicate reply_dispatch for the same MessageSid never starts a second model turn or send.
    const dup = await h.hooks.reply_dispatch(h.event, { abortSignal: h.signal });
    assert.equal(dup?.handled, true);
    assert.equal(h.sends.length, 1);
    assert.equal(h.sends[0].replyToId, '17');
    assert.equal(h.sends[0].text, '联调已完成，测试还没补。');
    const diag = h.reference.diagnostic(h.sessionKey, '17');
    assert.equal(diag?.deliveryOwner, 'host_direct_dm');
    assert.equal(diag?.deliveryState, 'sent');
    assert.equal(diag?.deliveryReceipt, 501);
    assert.equal(diag?.recoveryAllowed, 'none');
    assert.doesNotMatch(JSON.stringify(diag), /联调已完成/);
  });
}

test('existing unblocked message attempt or external send suppresses host fallback (unknown send never resends)', async t => {
  for (const mode of ['tool_error_unknown', 'tool_success', 'message_sending_unknown', 'message_sent_current']) {
    const h = fixture(t);
    h.catalog = { items: [], routing: { schema: 'agentbridge.skill-routing.v1', kind: 'direct', context: '直查' } };
    assert.equal(await h.start(), true);
    if (mode === 'message_sending_unknown') {
      h.hooks.message_sending({ runId: h.contextRead.runId, to: '1001', content: 'external' },
        { sessionKey: h.sessionKey, channelId: 'telegram', conversationId: '1001', accountId: 'default' });
    } else if (mode === 'message_sent_current') {
      h.hooks.message_sent({ runId: h.contextRead.runId, success: true, messageId: '777', to: '1001', content: 'sent' },
        { sessionKey: h.sessionKey, channelId: 'telegram', conversationId: '1001', accountId: 'default' });
    } else {
      h.resolveReply = () => [
        { role: 'user', content: '查来源' },
        { role: 'assistant', stopReason: 'toolUse', content: [{ type: 'toolCall', id: 'unblocked-msg', name: 'message' }] },
        { role: 'toolResult', toolName: 'message', toolCallId: 'unblocked-msg', isError: mode === 'tool_error_unknown',
          content: [{ type: 'text', text: mode === 'tool_error_unknown' ? 'network lost' : '{"ok":true,"messageId":"777"}' }] },
        { role: 'assistant', stopReason: 'stop', content: [{ type: 'text', text: '不应该补发' }] },
      ];
    }
    await h.end();
    assert.equal(h.sends.length, 0, mode + ' must suppress host send');
    const diag = h.reference.diagnostic(h.sessionKey, '17');
    assert.equal(diag?.recoveryAllowed, 'none');
    assert.ok(['suppressed_message_attempt', 'sent_external'].includes(diag?.deliveryState), mode);
  }
});

test('late receipts from earlier turns never suppress the current DM delivery', async t => {
  const h = fixture(t);
  h.catalog = { items: [], routing: { schema: 'agentbridge.skill-routing.v1', kind: 'ordinary', context: '普通' } };
  assert.equal(await h.start(), true);
  // 1. Late message_sent with prior runId
  h.hooks.message_sent({ runId: 'prior-run', success: true, messageId: '888', to: '1001', content: 'late' },
    { sessionKey: h.sessionKey, channelId: 'telegram', conversationId: '1001', accountId: 'default' });
  // 2. Late message_sent with prior replyToId
  h.hooks.message_sent({ replyToId: '16', success: true, messageId: '889', to: '1001', content: 'late' },
    { sessionKey: h.sessionKey, channelId: 'telegram', conversationId: '1001', accountId: 'default' });
  // 3. Unattributed late message_sent with no message_sending in this host-owned turn
  h.hooks.message_sent({ success: true, messageId: '890', to: '1001', content: 'late' },
    { sessionKey: h.sessionKey, channelId: 'telegram', conversationId: '1001', accountId: 'default' });
  assert.equal(await h.end(), true);
  assert.equal(h.sends.length, 1);
  assert.equal(h.sends[0].replyToId, '17');
});

test('native card delivery or failed model run in direct DM never emits arbitrary model text', async t => {
  const h1 = fixture(t);
  h1.catalog = { items: [], routing: { schema: 'agentbridge.skill-routing.v1', kind: 'ordinary', context: '普通' } };
  assert.equal(await h1.start(), true);
  h1.reference.noteNativeDelivery(h1.sessionKey, { taskId: 'task-card-1' });
  await h1.end();
  assert.equal(h1.sends.length, 0);
  assert.equal(h1.reference.diagnostic(h1.sessionKey, '17')?.deliveryState, 'suppressed_native_card');

  const h2 = fixture(t);
  h2.catalog = { items: [], routing: { schema: 'agentbridge.skill-routing.v1', kind: 'direct', context: '直查' } };
  assert.equal(await h2.start(), true);
  await h2.reference.finishRead({ success: false, error: 'timeout', messages: [] }, h2.contextRead);
  assert.equal(h2.sends.length, 0);
  assert.equal(h2.reference.diagnostic(h2.sessionKey, '17')?.failureCategory, 'model_provider');
});

test('read preload failure delivers authoritative stop once instead of deadlocking (R5 Q17)', async t => {
  const h = fixture(t);
  const args = { skill_id: 'similar-cases', expected_version: '1.0.0', profile: 'search' };
  h.catalog = {
    items: [{ id: args.skill_id, assigned: true, version: '1.0.0', profiles: { search: { available: true } } }],
    routing: { schema: 'agentbridge.skill-routing.v1', kind: 'ordinary', preload: args },
  };
  const baseCatalog = h.extraTool;
  h.extraTool = async (name, input) => name === 'agentbridge_skill_get'
    ? Promise.reject(new Error('transient central error'))
    : baseCatalog(name, input);
  h.resolveReply = () => [{ role: 'assistant', stopReason: 'stop', content: [{ type: 'text', text: '模型自由发挥' }] }];
  assert.equal(await h.fire(), true);
  assert.equal(h.sends.length, 1);
  assert.equal(h.sends[0].replyToId, '17');
  assert.match(h.sends[0].text, /本轮助手加载或必需资料未能核实/);
  assert.doesNotMatch(h.sends[0].text, /模型自由发挥/);
});

test('alternating preloaded skills and ordinary/direct DMs in a long session deliver each reply once to its exact message', async t => {
  const h = fixture(t);
  const turns = [
    { id: '101', text: '只列已办标题', routing: { schema: 'agentbridge.skill-routing.v1', kind: 'direct', context: 'OA直查' }, reply: '已办1' },
    { id: '102', text: '合成日志原文', routing: { schema: 'agentbridge.skill-routing.v1', kind: 'direct',
      log_request: { source_id: 'sample', start_date: '2026-10-01', end_date_exclusive: '2026-10-02', owner_id: '7' }, context: '日志' }, reply: '原文1' },
    { id: '103', text: '请原样复制：联调已完成', routing: { schema: 'agentbridge.skill-routing.v1', kind: 'ordinary', context: '普通' }, reply: '联调已完成' },
    { id: '104', text: '核对未配置日志库', routing: { schema: 'agentbridge.skill-routing.v1', kind: 'direct', context: '核对来源' }, reply: '未配置来源，已停止' },
    { id: '105', text: '再次查日志', routing: { schema: 'agentbridge.skill-routing.v1', kind: 'direct',
      log_request: { source_id: 'sample', start_date: '2026-10-01', end_date_exclusive: '2026-10-02', owner_id: '7' }, context: '日志' }, reply: '原文2' },
    { id: '106', text: '列出待办标题', routing: { schema: 'agentbridge.skill-routing.v1', kind: 'direct', context: '待办' }, reply: '待办列表' },
  ];
  for (let i = 0; i < 18; i++) {
    const spec = turns[i % turns.length];
    const mid = String(200 + i);
    const runId = 'long-run-' + i;
    const text = spec.text + ' #' + i;
    h.catalog = { items: [], routing: spec.routing };
    h.extraTool = async (name, args) => name === 'agentbridge_skill_catalog' && args.selection_request === text ? h.catalog : undefined;
    h.receive(mid, text);
    h.event = { ...h.event, runId: 'disp-' + i, ctx: { ...h.event.ctx, MessageSid: mid, BodyForCommands: text, RawBody: text } };
    h.contextRead = { ...h.context(), runId };
    h.resolveReply = () => [{ role: 'assistant', stopReason: 'stop', content: [{ type: 'text', text: spec.reply + ' #' + i }] }];
    assert.equal(await h.hooks.reply_dispatch(h.event, { abortSignal: h.signal }), undefined, 'dispatch ' + i);
    await businessSkillContext(h.router.resolveToolContext(), text, { router: h.router, context: h.contextRead });
    assert.ok(h.reference.bindRead(h.contextRead, text), 'bind ' + i);
    assert.equal(await h.end(), true, 'end ' + i);
    releaseSkillRun(h.router, h.contextRead);
  }
  assert.equal(h.sends.length, 18);
  for (let i = 0; i < 18; i++) {
    assert.equal(h.sends[i].replyToId, String(200 + i));
    assert.match(h.sends[i].text, new RegExp('#' + i + '$'));
  }
});
